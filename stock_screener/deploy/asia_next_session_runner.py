"""Capture one-session forecasts before the Shanghai and Hong Kong cash opens."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import re

import exchange_calendars as calendars
import joblib
import numpy as np
import pandas as pd
import requests

from ndx_forward_market_data import daily_frame
from run_index_next_session_backtest import daily_features
from run_ndx_forward_validation import now, publish_once, release_times
from web.index_outlook import session_dates

ZONE = "Asia/Hong_Kong"
FUTURES_URL = "https://www.etnet.com.hk/www/eng/futures/index.php"
CASH = {"SSE": ("000001.SS", "Asia/Shanghai"), "HSI": ("^HSI", ZONE)}
DAILY_SYMBOLS = {**{market: values[0] for market, values in CASH.items()}, "NDX": "^NDX", "VIX": "^VIX"}


def parse_futures(html, month):
    month_label = pd.Timestamp(month + "01").strftime("%m/%Y")
    updated = re.search(r"Futures are real time updated\. Last updated: (\d{2}/\d{2}/\d{4} \d{2}:\d{2})", html)
    if not updated:
        raise ValueError("Missing ET Net futures timestamp")
    timestamp = pd.to_datetime(updated[1], format="%d/%m/%Y %H:%M").tz_localize(ZONE)
    result = {"month": month, "updated_at": timestamp}
    for session, mode in (("regular", "Regular"), ("night", "AT")):
        header = "HSI(" + month_label + ") " + mode
        block = html.partition(header)[2].split("<!-- End Block -->", 1)[0]
        values = re.search(r'FuturesQuoteOthers">C︰([\d,]+)\s+O︰([\d,]+)', block)
        nominal = re.search(r'FuturesQuoteNominal">.*?<span[^>]*>([\d,]+)</span>', block, re.S)
        if values and nominal:
            result[session] = {
                "previous": int(values[1].replace(",", "")),
                "open": int(values[2].replace(",", "")),
                "last": int(nominal[1].replace(",", "")),
            }
    return result


def futures_month(day, calendar):
    month_end = day + pd.offsets.MonthEnd(0)
    expiry = calendar.previous_session(calendar.date_to_session(month_end, direction="previous"))
    return (day if day <= expiry else month_end + pd.Timedelta(days=1)).strftime("%Y%m")


def futures_quote(month):
    response = requests.get(FUTURES_URL, params={"subtype": "HSI", "month": month}, timeout=(4, 8))
    response.raise_for_status()
    return parse_futures(response.content.decode("utf-8"), month)


def capture_night(state, start):
    local = start.tz_convert(ZONE)
    day = pd.Timestamp(local.date())
    calendar = calendars.get_calendar("XHKG")
    previous = day - pd.Timedelta(days=1)
    if local.hour != 3 or not calendar.is_session(previous):
        return
    session = calendar.next_session(previous)
    month = futures_month(session, calendar)
    path = state / "night" / f"{session.date()}.json"
    if path.exists():
        return
    quote = futures_quote(month)
    # Use the closed night session for the preceding trading day, including Friday-to-Monday.
    last = quote.get("night", {}).get("last", 0)
    end = day.tz_localize(ZONE) + pd.Timedelta(hours=3)
    if not end - pd.Timedelta(minutes=30) <= quote["updated_at"] <= now() or last <= 0:
        raise ValueError("No verified completed HSI night quote")
    publish_once(path, {"month": month, "night_close": last, "updated_at": quote["updated_at"].isoformat()})
    print(f"Captured HSI night close for {session.date()}")


def hsi_features(day, cutoff, calendar, night, quote):
    month = futures_month(day, calendar)
    if quote["month"] != month or night["month"] != month:
        raise ValueError("HSI futures contract mismatch")
    futures_open = cutoff - pd.Timedelta(minutes=5)
    if not futures_open <= quote["updated_at"] < cutoff:
        raise ValueError("HSI regular futures quote not current before the cutoff")
    night_end = (calendar.previous_session(day) + pd.Timedelta(days=1)).tz_localize(ZONE) + pd.Timedelta(hours=3)
    if not night_end - pd.Timedelta(minutes=30) <= pd.Timestamp(night["updated_at"]) <= night_end + pd.Timedelta(minutes=20):
        raise ValueError("HSI futures night quote not for the current session")
    regular = quote["regular"]
    opening, previous, night_close = regular["open"], regular["previous"], night["night_close"]
    if min(opening, previous, night_close) <= 0:
        raise ValueError("Invalid HSI futures points")
    return pd.DataFrame({"futures_open_change": [math.log(opening / previous)],
                         "night_close_change": [math.log(night_close / previous)]}, index=[day])


def estimate(market, day, cutoff, base_date, frames, vix, model, features=None):
    frame = frames[market].loc[:base_date]
    if frame.empty or frame.index[-1] != pd.Timestamp(base_date):
        raise ValueError(f"{market} prior cash close unavailable")
    cutoffs = pd.Series([cutoff], index=[day], dtype="datetime64[ns, UTC]")
    daily = daily_features(market, frames, release_times(frames), cutoffs, vix)
    if not np.isfinite(daily.to_numpy()).all():
        raise ValueError(f"{market} incomplete daily inputs")
    opening, closing = [float(model["daily"][label].predict(daily)[0]) / 100 for label in ("开盘", "直接收盘")]
    close_signal = abs(closing) >= model["threshold"]
    previous = float(frame.close.iloc[-1])
    if features is not None:
        open_delta, close_delta, _ = model["correction"].predict(features)[0] / 100
        opening += open_delta
        closing += close_delta
    return {"previous_close": previous, "open": previous * math.exp(opening), "close": previous * math.exp(closing),
            "close_signal": close_signal, "model": "daily" if features is None else "hsi_futures"}


def capture(state, mode, start):
    targets = []
    for market, (_, zone) in CASH.items():
        base_date, sessions, calendar_name, offset = session_dates(zone, start)
        calendar = calendars.get_calendar(calendar_name)
        day = pd.Timestamp(sessions[0])
        cutoff = calendar.session_open(day) - pd.Timedelta(minutes=10)
        phase = "forecasts" if mode == "premarket" else "references"
        path = state / phase / market / f"{day.date()}.json"
        in_window = cutoff - pd.Timedelta(minutes=5) <= start < cutoff
        if offset == 0 and start < cutoff and (in_window if mode == "premarket" else not in_window) and not path.exists():
            targets.append((market, base_date, calendar, day, cutoff, path))
    if not targets:
        print("No eligible Asia next-session capture")
        return
    artifact = joblib.load(state / "models.joblib")
    with ThreadPoolExecutor(max_workers=5) as pool:
        pending = {name: pool.submit(daily_frame, symbol) for name, symbol in DAILY_SYMBOLS.items()}
        quotes = {
            market: pool.submit(futures_quote, futures_month(day, calendar))
            for market, _, calendar, day, _, _ in targets if market == "HSI" and mode == "premarket"
        }
        vix = pending.pop("VIX").result().close
        frames = {market: future.result() for market, future in pending.items()}
        for market, base_date, calendar, day, cutoff, path in targets:
            features = None
            error = None
            if market in quotes:
                try:
                    night = json.loads((state / "night" / f"{day.date()}.json").read_text())
                    quote = quotes[market].result()
                    if quote["updated_at"] > now():
                        raise ValueError("HSI futures quote timestamp is in the future")
                    features = hsi_features(day, cutoff, calendar, night, quote)
                except (OSError, KeyError, ValueError, requests.RequestException) as exc:
                    error = str(exc)
            result = estimate(market, day, min(start, cutoff), base_date, frames, vix,
                              artifact["markets"][market], features)
            captured = now()
            row = {**result, "market": market, "session": str(day.date()), "base_date": base_date,
                   "cutoff": cutoff.isoformat(), "captured_at": captured.isoformat(),
                   "training_cutoff": artifact["train_before"], "futures_error": error}
            saved = publish_once(path, row, deadline=cutoff)
            print(f"{market} {day.date()} {mode}: {result['model']}, saved={saved}, futures={error or '—'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("mode", choices=("night", "reference", "premarket"))
    args = parser.parse_args()
    start = now()
    if args.mode == "night":
        capture_night(args.state, start)
    else:
        capture(args.state, args.mode, start)


if __name__ == "__main__":
    main()
