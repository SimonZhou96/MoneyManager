"""Publish captured forecasts as shared, searchable index reports."""
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as calendars
import pandas as pd

from db import MarketDatabase
from report_store import MySqlReportRepository, PUBLISHED_INDEX_FORECAST
from .config import mysql_config_from_env
from .index_outlook import session_dates

MARKETS = {
    "SSE": ("000001.SS", "上证综指", "CN", "Asia/Shanghai", "XSHG"),
    "HSI": ("^HSI", "恒生指数", "HK", "Asia/Hong_Kong", "XHKG"),
    "NDX": ("^NDX", "纳指100", "US", "America/New_York", "XNYS"),
}
logger = logging.getLogger(__name__)


def report_id(market, session):
    return f"index-forecast-{market.lower()}-{session}"


def latest_forecasts(store, instant):
    rows = []
    for market, (symbol, name, _, zone, _) in MARKETS.items():
        _, sessions, _, offset = session_dates(zone, instant)
        session = instant.astimezone(ZoneInfo(zone)).date().isoformat() if offset else sessions[0]
        report = store.get(report_id(market, session))
        forecast = report["content"].get("index_forecast") if report else None
        rows.append({"symbol": symbol, "name": name, "session": session,
                     "report_id": report["report_id"] if forecast else None,
                     "forecast": forecast})
    return rows


def read_forecast(market, path, status, now):
    raw = json.loads(path.read_text(encoding="utf-8"))
    session = path.stem
    calendar = calendars.get_calendar(MARKETS[market][4])
    if not calendar.is_session(session) or raw["session"] != session:
        raise ValueError("invalid target trading session")
    previous = calendar.previous_session(session).date().isoformat()
    cutoff = calendar.session_open(session) - pd.Timedelta(minutes=10)
    captured = pd.Timestamp(raw["captured_at"])
    if pd.Timestamp(raw["cutoff"]) != cutoff or not captured < cutoff or captured > now:
        raise ValueError("invalid premarket capture time")
    window = 1 if market == "NDX" else 5
    if status == "ready" and captured < cutoff - pd.Timedelta(minutes=window):
        raise ValueError("capture outside the premarket window")
    if market == "NDX":
        if raw["daily_context"]["NDX"] != previous:
            raise ValueError("invalid NDX reference date")
        points = raw.get("nq_only") or raw["old"]
        model = "nq" if raw.get("nq_only") else "daily"
        base, opening, closing = (float(value) for value in (raw["yesterday"], points["开盘"], points["直接收盘"]))
        signal = raw["signal"]["直接收盘"]
    else:
        if raw["market"] != market or raw["base_date"] != previous:
            raise ValueError("invalid reference market or date")
        base, opening, closing = (float(raw[key]) for key in ("previous_close", "open", "close"))
        model, signal = raw["model"], raw["close_signal"]
        if model not in {"daily", "hsi_futures"} or (model == "hsi_futures" and (market != "HSI" or status != "ready")):
            raise ValueError("invalid Asia forecasting method")
    if type(signal) is not bool or not all(math.isfinite(value) and value > 0 for value in (base, opening, closing)):
        raise ValueError("invalid forecast points or signal")
    direction = "涨" if closing > base else "跌" if closing < base else "持平"
    return {"session": session, "status": status, "model": model, "base_date": previous,
            "previous_close": base, "open": round(opening, 2), "close": round(closing, 2),
            "close_direction": direction, "close_change_pct": round((closing / base - 1) * 100, 2),
            "close_signal": signal, "captured_at": captured.isoformat()}


def publish(store, now):
    asia = os.environ.get("ASIA_NEXT_SESSION_DIR")
    ndx = os.environ.get("NDX_FORWARD_FORECAST_DIR")
    seen = set()
    for market, (symbol, name, region, zone, _) in MARKETS.items():
        if market == "NDX":
            directories = [(Path(ndx), "ready")] if ndx else []
        else:
            directories = [(Path(asia) / phase / market, status)
                           for phase, status in (("forecasts", "ready"), ("references", "reference"))] if asia else []
        local_day = now.astimezone(ZoneInfo(zone)).date()
        _, upcoming, _, _ = session_dates(zone, now)
        sessions = [(local_day - timedelta(days=offset)).isoformat() for offset in range(5)]
        sessions.append(upcoming[0])
        for directory, status in directories:
            # Reconcile a small window after a restart while preserving valid issued forecasts.
            for day in sessions:
                path = directory / f"{day}.json"
                key = report_id(market, day)
                if key in seen or not path.is_file():
                    continue
                try:
                    forecast = read_forecast(market, path, status, now)
                except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                    logger.warning("Skipping invalid forecast %s: %s", path, exc)
                    continue
                seen.add(key)
                existing = store.get(key)
                if existing:
                    saved = existing["content"].get("index_forecast")
                    if saved == forecast or (saved and saved["status"] == "ready" and status == "reference"):
                        continue
                title = f"{name} · 次日预测 · {day}"
                summary = (f"预计开盘 {forecast['open']:,.2f}，收盘 {forecast['close']:,.2f} 点，"
                           f"较昨收{forecast['close_direction']} {abs(forecast['close_change_pct']):.2f}%。")
                store.save({"report_id": key, "task_id": key, "task_type": "index_outlook",
                            "chain_key": PUBLISHED_INDEX_FORECAST, "title": title, "summary": summary,
                            "task_date": day, "timeframe": "1 个交易日", "generated_at": now,
                            "markets": [region], "codes": [symbol],
                            "names": [name, "纳斯达克100"] if market == "NDX" else [name],
                            "content": {"schema_version": 1, "index_forecast": forecast}})
                print(f"Published {key} ({status}, {forecast['model']})")


def main():
    db = MarketDatabase(mysql_config_from_env())
    try:
        publish(MySqlReportRepository(db), datetime.now(timezone.utc))
    finally:
        db.close()


if __name__ == "__main__":
    main()
