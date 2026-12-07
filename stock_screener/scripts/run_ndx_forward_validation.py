"""Preserve pre-open NDX forecasts and score them against the regular-session OHLC."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import time

import exchange_calendars as xc
import joblib
import numpy as np
import pandas as pd
import requests
import yfinance as yf

from run_index_next_session_backtest import MARKETS, builders, daily_features
from run_index_premarket_backtest import (
    FORECASTS, direction_stats, fit_correction,
    load_checkpoint, load_quotes, market_features,
)

SYMBOLS = {"SSE": "000001.SS", "HSI": "^HSI", "NDX": "^NDX"}
TRAIN_BEFORE = pd.Timestamp("2026-12-01")
FIRST_FORWARD = pd.Timestamp("2026-12-07")
CHECKPOINT = "63a9981"
NY = "America/New_York"
NQ_API = "https://nasdaqbtc.abacusai.app/api/nq-data"
MODEL_FILE = "ndx-frozen.joblib"
NQ_MODEL_FILE = "ndx-nq-only-frozen.joblib"


def now():
    return pd.Timestamp.now(tz="UTC")


def history(raw):
    frame = raw[["Open", "High", "Low", "Close"]].rename(columns=str.lower).dropna()
    frame.index = pd.DatetimeIndex(frame.index.date)
    frame = frame[(frame > 0).all(axis=1)]
    return frame.loc[~frame.index.duplicated(keep="last")].sort_index()


def daily_frame(symbol):
    data = yf.Ticker(symbol).history(period="3mo", interval="1d", auto_adjust=False, timeout=10)
    if data.empty:
        raise ValueError(f"No daily bars for {symbol}")
    return history(data)


def release_times(frames):
    releases = {}
    for market, frame in frames.items():
        cal = xc.get_calendar(MARKETS[market], start=frame.index.min(), end=frame.index.max())
        close = cal.schedule.close.reindex(frame.index)
        if close.isna().any():
            # The feed can contain an in-session partial row, but must never include off-calendar data.
            raise ValueError(f"Off-calendar daily bar for {market}")
        releases[market] = close + pd.Timedelta(minutes=15 if market == "HSI" else 5)
    return releases


def freeze(state, daily_dir, vix_path, checkpoint_dir):
    target = state / MODEL_FILE
    if target.exists():
        raise FileExistsError(target)
    frames = {}
    for name in SYMBOLS:
        saved = json.loads((daily_dir / f"{name}.json").read_text())
        frames[name] = pd.DataFrame(saved["bars"]).set_index("date")
        frames[name].index = pd.to_datetime(frames[name].index)
    vix = pd.read_csv(vix_path, parse_dates=["Date"], index_col="Date").Close.sort_index()
    cal = xc.get_calendar("XNYS", start=frames["NDX"].index.min(), end=frames["NDX"].index.max())
    cutoffs = cal.schedule.open.loc[frames["NDX"].index] - pd.Timedelta(minutes=10)
    data = daily_features("NDX", frames, release_times(frames), cutoffs, vix).dropna()
    ndx = frames["NDX"]
    previous = ndx.close.shift()
    outcomes = {"开盘": np.log(ndx.open / previous), "直接收盘": np.log(ndx.close / previous),
                "日内": np.log(ndx.close / ndx.open)}
    names = {"开盘": "梯度提升树", "直接收盘": "梯度提升树", "日内": "稳健线性回归"}
    train = data.loc[data.index < TRAIN_BEFORE]
    old_models = {key: builders[name]().fit(train, outcomes[key].loc[train.index] * 100)
                  for key, name in names.items()}
    archived, returns, _, validation, _ = load_checkpoint(checkpoint_dir, "NDX")
    check_dates = archived.index[archived.index >= TRAIN_BEFORE]
    original = {key: old_models[key].predict(data.loc[check_dates]) / 100 for key in names}
    original["分解收盘"] = original["开盘"] + original["日内"]
    for key in FORECASTS:
        np.testing.assert_allclose(original[key], returns.loc[check_dates, key], atol=1e-12)
    freeze_artifact(state, target, {"checkpoint": CHECKPOINT, "train_before": TRAIN_BEFORE,
                                    "old": old_models,
                                    "thresholds": returns.loc[validation].abs().median().to_dict()})
    print(f"Frozen {CHECKPOINT} with exclusive training cutoff {TRAIN_BEFORE.date()} at {target}")


def freeze_artifact(state, target, artifact):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=state) as tmp:
        joblib.dump(artifact, tmp)
        tmp.flush()
        os.link(tmp.name, target)


def freeze_nq(state, checkpoint_dir, quote_dir):
    target = state / NQ_MODEL_FILE
    base = joblib.load(state / MODEL_FILE)
    archived, _, residuals, _, _ = load_checkpoint(checkpoint_dir, "NDX")
    features = market_features("XNYS", archived.index, load_quotes(quote_dir))
    nq = [column for column in features if column.startswith("NQ_")]
    both_present = features[nq].notna().any(axis=1) & features.drop(columns=nq).notna().any(axis=1)
    training = features.loc[both_present & (features.index < base["train_before"]), nq]
    model = fit_correction(training, residuals)
    freeze_artifact(state, target, {"checkpoint": base["checkpoint"], "train_before": base["train_before"],
                                    "correction": model})
    print(f"Frozen NQ-only correction with {len(training)} training sessions at {target}")


def nq_bars(start, observed):
    response = requests.get(NQ_API, params={"ticker": "NQ1", "interval": "1", "from": int(start.timestamp()),
                                          "to": int(observed.timestamp()), "order": "asc", "limit": 12000}, timeout=8)
    response.raise_for_status()
    candles = response.json()["candles"]
    index = pd.to_datetime([bar["time"] for bar in candles], unit="s", utc=True) + pd.Timedelta(minutes=1)
    return pd.Series([float(bar["close"]) for bar in candles], index=index, dtype=float).sort_index()


def daily_input(day, cutoff, previous_day):
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {key: pool.submit(daily_frame, symbol) for key, symbol in {**SYMBOLS, "VIX": "^VIX"}.items()}
        vix = pending.pop("VIX").result().close
        frames = {key: future.result() for key, future in pending.items()}
    released = release_times(frames)
    frames = {key: frame.loc[released[key] < cutoff] for key, frame in frames.items()}
    vix = vix.loc[vix.index < day]
    if any(len(frame) < 21 for frame in frames.values()) or len(vix) < 6:
        raise ValueError("Incomplete daily index history")
    if frames["NDX"].index[-1] != previous_day or vix.index[-1] != previous_day:
        raise ValueError("Previous NDX or VIX session is unavailable")
    features = daily_features("NDX", frames, release_times(frames), pd.Series([cutoff], index=[day]), vix)
    if not np.isfinite(features.to_numpy()).all():
        raise ValueError("Incomplete baseline features at the cutoff")
    return float(frames["NDX"].iloc[-1].close), features, {key: str(frame.index[-1].date()) for key, frame in frames.items()}


def publish_once(path, data, deadline=None):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8") as tmp:
        json.dump(data, tmp, ensure_ascii=False, allow_nan=False, indent=2)
        tmp.write("\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        if deadline is not None and now() >= deadline:
            raise TimeoutError("The prospective capture deadline passed before publication")
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            return False
    return True


def collect_quotes(cal, previous, cutoff, observed):
    start = cal.session_close(previous) - pd.Timedelta(hours=2)
    try:
        data = nq_bars(start, observed)
        data = data.loc[(data.index < min(cutoff, observed)) & (data > 0)]
        data = data.loc[~data.index.duplicated(keep="last")]
        metadata = {"latest_completed": data.index[-1].isoformat() if len(data) else None}
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        data = pd.Series([], index=pd.DatetimeIndex([], tz="UTC"), dtype=float)
        metadata = {"latest_completed": None, "error": type(exc).__name__}
    return {"NQ": (data, pd.Timedelta(minutes=15))}, {"NQ": metadata}


def corrected_points(model, features, prior_close, old):
    opening, direct, intraday_move = model.predict(features)[0] / 100
    return {"开盘": prior_close * np.exp(old["开盘"] + opening),
            "直接收盘": prior_close * np.exp(old["直接收盘"] + direct),
            "分解收盘": prior_close * np.exp(old["分解收盘"] + opening + intraday_move)}


def nq_forecast(state, original, features, prior_close, old):
    path = state / NQ_MODEL_FILE
    if not path.exists() or pd.isna(features.iloc[0]["NQ_since_cash_close"]):
        return None
    artifact = joblib.load(path)
    if (artifact["checkpoint"], artifact["train_before"]) != (original["checkpoint"], original["train_before"]):
        raise ValueError("NQ-only model does not match the forecast checkpoint")
    model = artifact["correction"]
    return corrected_points(model, features[list(model.feature_names_in_)], prior_close, old)


def capture(state, cal, smoke=False):
    started = now()
    day = pd.Timestamp(started.tz_convert(NY).date())
    if day < FIRST_FORWARD or not cal.is_session(day):
        print("No forward-validation session today")
        return
    cutoff = cal.session_open(day) - pd.Timedelta(minutes=10)
    path = state / "forecasts" / f"{day.date()}.json"
    if not smoke and path.exists():
        print(f"Already captured {day.date()}")
        return
    if not smoke and cutoff <= started < cal.session_open(day):
        raise TimeoutError(f"Missed capture deadline for {day.date()} at {cutoff.isoformat()}")
    if not smoke and not cutoff - pd.Timedelta(minutes=10) <= started < cutoff:
        print(f"Outside capture window for {day.date()}. Cutoff {cutoff.isoformat()}")
        return
    if started >= cutoff:
        raise ValueError("Smoke check must run before the regular-session cutoff")
    artifact = joblib.load(state / MODEL_FILE)
    previous = cal.previous_session(day)
    prior_close, daily, context = daily_input(day, cutoff, previous)
    old = {key: float(model.predict(daily)[0] / 100) for key, model in artifact["old"].items()}
    old["分解收盘"] = old["开盘"] + old["日内"]
    if not smoke:
        collect_at = cutoff - pd.Timedelta(seconds=35)
        while now() < collect_at:
            time.sleep(max(0, min(30, (collect_at - now()).total_seconds())))
    observed = now()
    if observed >= cutoff:
        raise TimeoutError("Missed the cutoff before requesting quotes")
    quotes, metadata = collect_quotes(cal, previous, cutoff, observed)
    intraday = market_features("XNYS", pd.DatetimeIndex([day]), quotes)
    nq_only, nq_error = None, None
    try:
        nq_only = nq_forecast(state, artifact, intraday, prior_close, old)
    except (OSError, ValueError, KeyError) as exc:
        nq_error = f"{type(exc).__name__}: {exc}"
    finished = now()
    row = {"session": str(day.date()), "cutoff": cutoff.isoformat(), "quote_request": observed.isoformat(),
           "captured_at": finished.isoformat(), "checkpoint": artifact["checkpoint"],
           "training_cutoff": str(artifact["train_before"].date()),
           "yesterday": prior_close, "daily_context": context, "quote_sources": metadata,
           "features": {key: (float(value) if np.isfinite(value) else None) for key, value in intraday.iloc[0].items()},
           "old": {key: float(prior_close * np.exp(old[key])) for key in FORECASTS},
           "nq_only": nq_only, "nq_only_error": nq_error,
           "signal": {key: bool(abs(old[key]) >= artifact["thresholds"][key]) for key in FORECASTS}}
    if smoke:
        print(json.dumps({"smoke": True, "eligible": nq_only is not None, "session": row["session"], "quote_sources": metadata}, ensure_ascii=False))
        return
    if finished >= cutoff:
        raise TimeoutError(f"Cutoff {cutoff.isoformat()} passed before capture completed")
    saved = publish_once(path, row, deadline=cutoff)
    print(f"{'Captured' if saved else 'Already captured'} {day.date()}, "
          f"NQ-only={nq_only is not None}, {finished.isoformat()}")
    if nq_error:
        raise ValueError(f"Original forecast was preserved. NQ-only forecast failed: {nq_error}")


def score(state, cal):
    run_at = now()
    pending = []
    for path in sorted((state / "forecasts").glob("*.json")):
        day = pd.Timestamp(path.stem)
        score_path = state / "scores" / path.name
        if not score_path.exists() and run_at >= cal.session_close(day) + pd.Timedelta(minutes=15):
            pending.append((day, path, score_path))
    if not pending:
        print("No captured and closed session pending scoring")
        return
    actuals = daily_frame("^NDX")
    missing = []
    for day, forecast_path, score_path in pending:
        if day not in actuals.index:
            missing.append(str(day.date()))
            continue
        observed = actuals.loc[day]
        forecast = json.loads(forecast_path.read_text())
        if not pd.Timestamp(forecast["captured_at"]) < pd.Timestamp(forecast["cutoff"]):
            raise ValueError(f"Invalid issuance timestamp for {day.date()}")
        prior = forecast["yesterday"]
        actual = {"actual_open": float(observed.open), "actual_close": float(observed.close)}
        references = {"last_close": dict.fromkeys(FORECASTS, prior), "old": forecast["old"],
                      "nq_only": forecast.get("nq_only")}
        errors = {
            version: {key: abs(points[key] - actual[field]) for key, field in FORECASTS.items()}
            for version, points in references.items() if points is not None
        }
        publish_once(score_path, {"session": forecast["session"], "scored_at": run_at.isoformat(),
                                 **actual, "absolute_point_errors": errors})
    report(state)
    if missing:
        raise ValueError(f"Missing closed NDX bars for {', '.join(missing)}; next score run can retry")


def report(state):
    pairs = []
    for path in sorted((state / "scores").glob("*.json")):
        forecast = json.loads((state / "forecasts" / path.name).read_text())
        pairs.append({**forecast, **json.loads(path.read_text())})
    matched = [row for row in pairs if row.get("nq_only") is not None]
    cal = xc.get_calendar("XNYS", start="2026-12-01", end="2029-12-31")
    expected = cal.schedule.loc[FIRST_FORWARD:, "open"] - pd.Timedelta(minutes=10) <= now()
    captured = len(list((state / "forecasts").glob("*.json")))
    print(f"Due {int(expected.sum())}; captured {captured}; scored {len(pairs)}; matched {len(matched)}")
    if not matched:
        return
    prior = np.array([row["yesterday"] for row in matched])
    for key, actual_field in FORECASTS.items():
        actual = np.array([row[actual_field] for row in matched])
        eligible = np.array([row["signal"][key] for row in matched], dtype=bool)
        select = int(np.count_nonzero(eligible))
        print(key, json.dumps({"n": len(prior), "matched_signals": select,
                               "coverage": select / len(prior), "last_close_mae": float(np.abs(prior - actual).mean())},
                              ensure_ascii=False))
        for version in ("old", "nq_only"):
            forecast = np.array([row[version][key] for row in matched])
            scores = direction_stats(actual - prior, forecast - prior, eligible)
            print(version, json.dumps({"mae": float(np.abs(forecast - actual).mean()), "same_days": scores,
                                        "all_days": direction_stats(actual - prior, forecast - prior,
                                                                    np.ones(len(prior), dtype=bool))}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    tasks = parser.add_subparsers(dest="task", required=True)
    seed = tasks.add_parser("freeze")
    for item in ("daily-dir", "vix", "checkpoint-dir"):
        seed.add_argument("--" + item, required=True, type=Path)
    nq_seed = tasks.add_parser("freeze-nq")
    for item in ("checkpoint-dir", "quote-dir"):
        nq_seed.add_argument("--" + item, required=True, type=Path)
    for item in ("capture", "score", "report", "smoke"):
        tasks.add_parser(item)
    args = parser.parse_args()
    if args.task == "freeze":
        freeze(args.state, args.daily_dir, args.vix, args.checkpoint_dir)
    elif args.task == "freeze-nq":
        freeze_nq(args.state, args.checkpoint_dir, args.quote_dir)
    elif args.task == "report":
        report(args.state)
    else:
        cal = xc.get_calendar("XNYS", start="2026-12-01", end="2029-12-31")
        if args.task in ("capture", "smoke"):
            capture(args.state, cal, smoke=args.task == "smoke")
        else:
            score(args.state, cal)


if __name__ == "__main__":
    main()
