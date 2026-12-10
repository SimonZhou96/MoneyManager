"""Read the SSE and HSI next-session forecasts captured on ECS."""
import json
import math
import os
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd

SYMBOLS = {"000001.SS": "SSE", "^HSI": "HSI"}


def apply_asia_next_session(symbol, data, now):
    market = SYMBOLS[symbol]
    session = data["sessions"][0]
    cutoff = calendars.get_calendar(data["calendar"]).session_open(session) - pd.Timedelta(minutes=10)
    result = {"market": market, "session": session, "cutoff": cutoff.isoformat(), "status": "pending"}
    data.update(sessions=[session], daily_forecasts=[], asia_next_session=result, calibration=None)
    directory = os.getenv("ASIA_NEXT_SESSION_DIR")
    if not directory or data["forecast_offset_sessions"] != 0:
        return result

    for phase in ("forecasts", "references"):
        try:
            path = Path(directory) / phase / market / f"{session}.json"
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            captured = pd.Timestamp(snapshot["captured_at"])
            if (snapshot["session"] != session or snapshot["market"] != market
                    or snapshot["base_date"] != data["base_date"]
                    or pd.Timestamp(snapshot["cutoff"]) != cutoff
                    or not captured <= pd.Timestamp(now) or captured >= cutoff
                    or (phase == "forecasts" and captured < cutoff - pd.Timedelta(minutes=5))):
                continue
            previous = float(snapshot["previous_close"])
            opening, closing = float(snapshot["open"]), float(snapshot["close"])
            if not all(math.isfinite(value) and value > 0 for value in (previous, opening, closing)):
                continue
            if not math.isclose(previous, data["base_close"], abs_tol=.50, rel_tol=0):
                continue
            model = snapshot["model"]
            if model not in ({"daily", "hsi_futures"} if market == "HSI" else {"daily"}):
                continue
            if type(snapshot["close_signal"]) is not bool:
                continue
            result.update(status="ready" if phase == "forecasts" else "reference",
                          captured_at=captured.isoformat(), model=model, previous_close=previous,
                          close_direction=_direction(closing - previous),
                          close_change_pct=round((closing / previous - 1) * 100, 2),
                          close_signal=snapshot["close_signal"])
            data["daily_forecasts"] = [{"date": session, "open": round(opening, 2), "close": round(closing, 2),
                                        "direction": _direction(closing - opening)}]
            return {**result, "forecast": data["daily_forecasts"][0]}
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
    return result


def _direction(change):
    return "涨" if change > 0 else "跌" if change < 0 else "持平"
