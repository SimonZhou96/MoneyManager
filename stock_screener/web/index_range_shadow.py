"""Archive comparable one-session HAR forecasts alongside index reports."""

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.range_models import replay_ranges

SHADOW_VERSION = "next-session-har-shadow-v1"
SHADOW_SYMBOLS = {"000001.SS", "^HSI", "^NDX"}
PREFERRED_HISTORY = 750


def estimate_shadow(bars, session):
    result = {"model": SHADOW_VERSION, "date": session.target}
    if session.offset:
        return {**result, "status": "unsupported_lead"}
    if len(bars) < 600:
        return {**result, "status": "insufficient_history"}
    frame = pd.DataFrame(bars).set_index("date")[["open", "high", "low", "close"]].astype(float)
    frame.index = pd.to_datetime(frame.index)
    if (not frame.index.is_unique or not frame.index.is_monotonic_increasing
            or not np.isfinite(frame).all().all() or (frame <= 0).any().any()
            or frame.index[-1] != pd.Timestamp(session.base_date)):
        return {**result, "status": "invalid_history"}
    calendar = calendars.get_calendar(session.calendar, start=frame.index[0], end=session.target)
    schedule = calendar.schedule
    frame = frame.reindex(schedule.index)
    release = schedule.close + pd.Timedelta(minutes=15 if session.calendar == "XHKG" else 5)
    forecast = replay_ranges(frame, schedule.open - pd.Timedelta(minutes=10), release).iloc[-1]
    values = {
        "sigma_forecast": forecast.sigma_forecast,
        "expected_high": forecast.high_q50, "expected_low": forecast.low_q50,
        "low": forecast.model_interval_low, "high": forecast.model_interval_high,
        "baseline_low": forecast.baseline_interval_low, "baseline_high": forecast.baseline_interval_high,
    }
    if not all(np.isfinite(value) for value in values.values()):
        return {**result, "status": "insufficient_history"}
    return {
        **result, "status": "ready", "sigma_forecast": float(values["sigma_forecast"]),
        "expected_high": float(values["expected_high"]), "expected_low": float(values["expected_low"]),
        "interval_80": {key: float(values[key]) for key in ("low", "high")},
        "baseline_interval_80": {key: float(values[f"baseline_{key}"]) for key in ("low", "high")},
    }


def compare_actual(shadow, baseline, actual):
    if not shadow or shadow.get("status") != "ready" or shadow.get("date") != actual.get("date"):
        return None
    high, low = actual["high"], actual["low"]
    interval, baseline_interval = shadow["interval_80"], shadow["baseline_interval_80"]
    return {
        "date": actual["date"], "actual_high": high, "actual_low": low,
        "har_high_error": round(shadow["expected_high"] - high, 2),
        "har_low_error": round(shadow["expected_low"] - low, 2),
        "baseline_high_error": round(baseline["high"] - high, 2),
        "baseline_low_error": round(baseline["low"] - low, 2),
        "har_covered": bool(interval["low"] <= low <= high <= interval["high"]),
        "baseline_covered": bool(baseline_interval["low"] <= low <= high <= baseline_interval["high"]),
        "har_width": round(interval["high"] - interval["low"], 2),
        "baseline_width": round(baseline_interval["high"] - baseline_interval["low"], 2),
    }
