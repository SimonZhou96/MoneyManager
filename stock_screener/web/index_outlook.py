"""Shared index forecasts and historical evaluation."""
import logging
from math import comb
from typing import NamedTuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import exchange_calendars as calendars
from potential_analysis.macro_timeseries import MacroCache
from .hsi_history_cache import extend_hsi_history
from .index_range_shadow import PREFERRED_HISTORY, SHADOW_SYMBOLS, SHADOW_VERSION, compare_actual, estimate_shadow

CALENDARS = {
    "America/New_York": "XNYS", "Asia/Shanghai": "XSHG", "Asia/Hong_Kong": "XHKG",
    "Asia/Tokyo": "XTKS", "Asia/Seoul": "XKRX", "Europe/Berlin": "XETR",
    "Europe/Paris": "XPAR", "Europe/London": "XLON",
}
HORIZON = 5
MIN_HISTORY = 252
MIN_MATCHES = 20
MODEL_VERSION = "index-outlook-v6"
RANGE_MODEL_VERSION = "next-session-range-v1"
RANGE_LOOKBACK = 60
CALIBRATION_WINDOWS = 26
DIRECTION_WINDOWS = 104
MIN_DIRECTION_CLASS = 5
MAX_DIRECTION_P_VALUE = .05
DIRECTION_LABELS = {1: "涨", -1: "跌", 0: "持平"}
DIRECTION_UNKNOWN = "方向不明"
METHODS = {
    "last_close": "沿用基准收盘",
    "recent_intraday": "近一年典型日内走势",
    "trend": "沿用近五日方向",
    "historical": "历史全样本",
    "similar": "历史相似行情",
}
history_cache = MacroCache()
shadow_cache = MacroCache()
logger = logging.getLogger(__name__)


class ForecastSession(NamedTuple):
    base_date: str
    target: str
    calendar: str
    offset: int

def session_dates(zone, now, *, horizon=HORIZON):
    """Return the completed session, unopened targets, calendar, and skipped sessions."""
    calendar_name = CALENDARS[zone]
    calendar = calendars.get_calendar(calendar_name)
    instant = pd.Timestamp(now).tz_convert("UTC")
    day = pd.Timestamp(instant.tz_convert(ZoneInfo(zone)).date())
    latest = calendar.date_to_session(day, direction="previous")
    if latest == day:
        close = calendar.session_close(day)
        if calendar_name == "XHKG":
            # HKEX's closing auction ends up to ten minutes after continuous trading.
            close += pd.Timedelta(minutes=10)
        if instant < close:
            latest = calendar.previous_session(latest)
    offset = int(latest != day and calendar.is_session(day) and instant >= calendar.session_open(day))
    future = [calendar.session_offset(latest, i).date().isoformat()
              for i in range(1 + offset, horizon + 1 + offset)]
    return latest.date().isoformat(), future, calendar_name, offset


def session_has_opened(calendar_name, day, now):
    return pd.Timestamp(now) >= calendars.get_calendar(calendar_name).session_open(day)


def next_forecast_session(zone, now):
    base, targets, calendar, offset = session_dates(zone, now, horizon=1)
    return ForecastSession(base, targets[0], calendar, offset)


def generate_next_index_forecast(symbol, session, load_bars, *, load_extended=None):
    """Build the quantitative forecast used by both report entry points."""
    def completed_history():
        rows, source = load_bars(symbol, period="10y", through=session.base_date)
        return {"rows": rows, "source": source}

    history = history_cache.get((symbol, session.base_date), completed_history)
    bars = history["rows"]
    result = estimate_next_range(bars, session.target, session.calendar)
    result.update(
        base_date=session.base_date, sessions=[session.target], calendar=session.calendar,
        forecast_offset_sessions=session.offset, method_version=RANGE_MODEL_VERSION,
        history_start=bars[0]["date"], history_source=history["source"],
    )
    if symbol in SHADOW_SYMBOLS:
        def shadow_forecast():
            shadow_bars, source = bars, history["source"]
            if symbol == "^HSI" and not session.offset and len(bars) < PREFERRED_HISTORY:
                try:
                    shadow_bars = extend_hsi_history(bars, session.base_date)
                    source = "恒指长历史缓存"
                except (ValueError, OSError, KeyError, TypeError, ZeroDivisionError) as exc:
                    logger.warning("HSI HAR cache unavailable: %s", exc)
            if load_extended and not session.offset and len(shadow_bars) < PREFERRED_HISTORY:
                try:
                    shadow_bars, source = load_extended(
                        symbol, period="10y", through=session.base_date, min_rows=PREFERRED_HISTORY,
                    )
                except (ValueError, OSError, RuntimeError):
                    logger.warning("Extended HAR history unavailable for %s", symbol, exc_info=True)
            return {**estimate_shadow(shadow_bars, session), "history_source": source}

        try:
            result["range_shadow"] = shadow_cache.get(
                (symbol, session, history["source"], load_extended is not None), shadow_forecast,
            )
        except Exception:
            logger.exception("Index HAR shadow unavailable for %s", symbol)
            result["range_shadow"] = {"model": SHADOW_VERSION, "date": session.target, "status": "error"}
    return result, history


def estimate_next_range(bars, target, calendar_name):
    """Estimate high and low relative to the last completed close at the same lead."""
    if len(bars) <= RANGE_LOOKBACK:
        raise ValueError("可用日线不足，暂时无法生成次日高低价预测")
    prices = pd.DataFrame(bars).set_index("date")[["high", "low", "close"]].astype(float)
    prices.index = pd.to_datetime(prices.index)
    if not prices.index.is_monotonic_increasing or not prices.index.is_unique or prices.index[-1] >= pd.Timestamp(target):
        raise ValueError("可用日线日期重复或顺序错误")
    calendar = calendars.get_calendar(calendar_name)
    lead = len(calendar.sessions_in_range(prices.index[-1], target)) - 1
    known = prices.reindex(calendar.sessions_in_range(prices.index[0], prices.index[-1]))
    values = prices.to_numpy()
    if (not np.isfinite(values).all() or (values <= 0).any()
            or (prices.high < prices.close).any() or (prices.low > prices.close).any()):
        raise ValueError("可用日线包含无效点位")
    endpoints = known[["high", "low"]]
    anchor = known.close.shift(lead)
    ratios = endpoints.div(anchor, axis=0).dropna()
    medians = ratios.rolling(RANGE_LOOKBACK).median().reindex(known.index).ffill()
    latest = medians.iloc[-1]
    if latest.isna().any():
        raise ValueError("可用日线不足，暂时无法生成次日高低价预测")
    base = float(prices.close.iloc[-1])
    errors = (medians.shift(lead).mul(anchor, axis=0) - endpoints).abs().dropna().tail(252)
    close = prices.close
    previous = close.shift()
    true_range = pd.concat([prices.high - prices.low, (prices.high - previous).abs(),
                            (prices.low - previous).abs()], axis=1).max(axis=1)
    result = {
        "base_close": round(base, 2),
        "range_forecast": {
            "date": target, "high": round(float(latest.high) * base, 2),
            "low": round(float(latest.low) * base, 2), "lookback_sessions": RANGE_LOOKBACK,
        },
        "ma20": round(float(close.tail(20).mean()), 2), "ma60": round(float(close.tail(60).mean()), 2),
        "move5_pct": round(float(close.iloc[-1] / close.iloc[-6] - 1) * 100, 2),
        "atr_pct": round(float(true_range.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]) / base * 100, 2),
    }
    if not errors.empty:
        result["range_backtest"] = {
            "sessions": len(errors), "from_date": errors.index[0].date().isoformat(),
            "through_date": errors.index[-1].date().isoformat(),
            "high_mae": round(float(errors.high.mean()), 2), "low_mae": round(float(errors.low.mean()), 2),
        }
    return result


def evaluate_previous_ranges(reports, bars, calendar_name):
    calendar = calendars.get_calendar(calendar_name)
    actual = {bar["date"]: bar for bar in bars if bar.get("high") is not None and bar.get("low") is not None}
    results = {}
    for report in sorted(reports, key=lambda item: str(item.get("generated_at") or "")):
        forecast = report.get("forecast") or {}
        prediction = forecast.get("range_forecast")
        if not prediction or not report.get("generated_at"):
            continue
        day = prediction["date"]
        if day in results or day not in actual or not calendar.is_session(day):
            continue
        if pd.to_datetime(report["generated_at"], utc=True) >= calendar.session_open(day):
            continue
        high, low = actual[day]["high"], actual[day]["low"]
        results[day] = {
            "report_id": report["report_id"], "date": day, "actual_high": high, "actual_low": low,
            "high_error": round(prediction["high"] - high, 2), "low_error": round(prediction["low"] - low, 2),
        }
        shadow_review = compare_actual(forecast.get("range_shadow"), prediction, actual[day])
        if shadow_review:
            results[day]["range_shadow_review"] = shadow_review
    return list(results.values())


def _historical_paths(end, quotes, regime, atr, move, offset=0):
    # Each sample ends within the available history and covers a separate five-session window.
    origins = np.arange(end - HORIZON - offset, 58, -HORIZON)
    indices = origins[:, None] + np.arange(1 + offset, HORIZON + 1 + offset)
    windows = quotes[indices] / quotes[origins, 1][:, None, None]
    matching = (
        (regime[origins] == regime[end])
        & (atr[origins] >= .67 * atr[end])
        & (atr[origins] <= 1.5 * atr[end])
        & (np.abs(move[origins] - move[end]) <= 2 * atr[end])
    ) if atr[end] > 0 else np.zeros(len(origins), dtype=bool)
    count = int(matching.sum())
    similar = windows[matching] if count >= MIN_MATCHES else windows
    base = quotes[end, 1]
    start = max(1, end - 251)
    recent = quotes[start:end + 1]
    gap = np.median(recent[:, 0] / quotes[start - 1:end, 1])
    intraday = np.median(recent[:, 1] / recent[:, 0])
    recent_points = np.around([base * gap, base * gap * intraday], 2)
    trend = np.sign(base - quotes[end - HORIZON, 1])
    intraday_move = np.median(np.abs(recent[:, 1] / recent[:, 0] - 1))
    trend_points = np.around([base * gap, base * gap * (1 + trend * intraday_move)], 2)
    forecasts = {
        "last_close": np.full((HORIZON, 2), round(base, 2)),
        "recent_intraday": np.tile(recent_points, (HORIZON, 1)),
        "trend": np.tile(trend_points, (HORIZON, 1)),
        "historical": np.around(np.median(windows[:, :, :2], axis=0) * base, 2),
        "similar": np.around(np.median(similar[:, :, :2], axis=0) * base, 2),
    }
    return forecasts, windows, similar, count


def direction_metrics(actual, predicted):
    """Measure recall by actual direction, with flat days scored separately."""
    hits = actual == predicted
    by_direction = {}
    for name, sign in (("up", 1), ("down", -1), ("flat", 0)):
        mask = actual == sign
        total = int(mask.sum())
        correct = int((mask & hits).sum())
        by_direction[name] = {
            "hits": correct, "count": total,
            "accuracy_pct": 100 * correct / total if total else None,
        }
    up = by_direction["up"]["accuracy_pct"]
    down = by_direction["down"]["accuracy_pct"]
    return {
        "direction_hits": int(hits.sum()),
        "direction_accuracy_pct": round(float(hits.mean()) * 100, 1),
        "direction_by_class": by_direction,
        "balanced_accuracy_pct": (up + down) / 2 if up is not None and down is not None else None,
    }


def _calibrate(end, quotes, regime, atr, move, eligible, offset=0):
    first = max(MIN_HISTORY - 1, end - CALIBRATION_WINDOWS * HORIZON)
    count = (end - first - offset) // HORIZON
    if count <= 0:
        return None
    origins = range(end - offset - count * HORIZON, end - offset, HORIZON)
    actual = np.stack([quotes[i + 1 + offset:i + HORIZON + 1 + offset, :2] for i in origins])
    actual_directions = np.sign(actual[:, :, 1] - actual[:, :, 0])
    forecasts = [_historical_paths(i, quotes, regime, atr, move, offset)[0] for i in origins]
    metrics = {}
    losses = {}
    for method in METHODS:
        predicted = np.stack([forecast[method] for forecast in forecasts])
        error = predicted - actual
        abs_pct_error = np.abs(error / actual) * 100
        losses[method] = float(abs_pct_error.mean())
        open_mae, close_mae = np.abs(error).mean(axis=(0, 1))
        open_rmse, close_rmse = np.sqrt(np.square(error).mean(axis=(0, 1)))
        predicted_directions = np.sign(predicted[:, :, 1] - predicted[:, :, 0])
        metrics[method] = {
            "label": METHODS[method],
            "eligible": method in eligible,
            "mae_pct": round(losses[method], 4),
            "open_mae": round(float(open_mae), 2),
            "close_mae": round(float(close_mae), 2),
            "open_rmse": round(float(open_rmse), 2),
            "close_rmse": round(float(close_rmse), 2),
            **direction_metrics(actual_directions, predicted_directions),
        }
    has_both_directions = metrics["recent_intraday"]["balanced_accuracy_pct"] is not None
    selected = min(
        eligible,
        key=lambda method: (-round(metrics[method]["balanced_accuracy_pct"], 10), losses[method]),
    ) if has_both_directions else "recent_intraday"
    return {
        "selected_method": selected,
        "selection_rule": "balanced_accuracy" if has_both_directions else "insufficient_directions",
        "window_count": count,
        "session_count": count * HORIZON,
        "candidates": metrics,
    }


def _direction_p_value(actual, predicted):
    """One-sided exact test for a positive association between two directions."""
    directional = (actual != 0) & (predicted != 0)
    actual_up = actual[directional] == 1
    predicted_up = predicted[directional] == 1
    total, up, calls = len(actual_up), int(actual_up.sum()), int(predicted_up.sum())
    if min(up, total - up) < MIN_DIRECTION_CLASS:
        return 1.0
    correct_up = int((actual_up & predicted_up).sum())
    return sum(comb(up, n) * comb(total - up, calls - n)
               for n in range(correct_up, min(up, calls) + 1)) / comb(total, calls)


def _intraday_outlook(quotes, offset):
    """Choose on older windows, then check the frozen rule on newer windows."""
    intraday_return = quotes[:, 1] / quotes[:, 0] - 1
    last_session = np.sign(intraday_return)
    last_week = np.sign(pd.Series(intraday_return).rolling(HORIZON).sum().to_numpy())
    rules = {
        "上一日延续": last_session,
        "上一日反转": -last_session,
        "近五日延续": last_week,
        "近五日反转": -last_week,
    }
    end = len(quotes) - 1
    last_origin = end - offset - HORIZON
    origins = last_origin - np.arange(DIRECTION_WINDOWS) * HORIZON
    origins = origins[origins >= HORIZON - 1][::-1]
    selection, validation = np.split(origins, [len(origins) * 2 // 3])
    forecasts = []
    for lead in range(1 + offset, HORIZON + 1 + offset):
        selected_actual = last_session[selection + lead]
        validated_actual = last_session[validation + lead]
        direction, evidence = DIRECTION_UNKNOWN, None
        if all(np.count_nonzero(actual == sign) >= MIN_DIRECTION_CLASS
               for actual in (selected_actual, validated_actual) for sign in (1, -1)):
            scores = {name: direction_metrics(selected_actual, signals[selection])["balanced_accuracy_pct"]
                      for name, signals in rules.items()}
            method = max(scores, key=scores.__getitem__)
            validated_predictions = rules[method][validation]
            checked = direction_metrics(validated_actual, validated_predictions)
            p_value = _direction_p_value(validated_actual, validated_predictions)
            evidence = {
                "method": method, "validation_sessions": len(validation),
                "balanced_accuracy_pct": checked["balanced_accuracy_pct"],
                "direction_by_class": checked["direction_by_class"],
                "p_value": p_value,
            }
            if (scores[method] > 50 and checked["balanced_accuracy_pct"] > 50
                    and p_value <= MAX_DIRECTION_P_VALUE
                    and rules[method][end] != 0):
                direction = DIRECTION_LABELS[rules[method][end]]
        forecasts.append((direction, evidence))
    return forecasts


def next_intraday_direction(bars, offset):
    """Retain the existing baseline for the separate Nasdaq news trial."""
    quotes = pd.DataFrame(bars)[["open", "close"]].to_numpy(dtype=float)
    return _intraday_outlook(quotes, offset)[0][0]


def estimate(bars, sessions, *, offset=0):
    if len(sessions) != HORIZON:
        raise ValueError("指数展望需要五个交易日")
    if len(bars) < MIN_HISTORY:
        raise ValueError("可用日线不足 252 条，暂时无法生成展望")
    frame = pd.DataFrame(bars)
    quotes = frame[["open", "close", "high", "low"]].to_numpy(dtype=float)
    if not np.isfinite(quotes).all() or (quotes <= 0).any():
        raise ValueError("可用日线包含无效点位")
    close = frame.close
    ma20, ma60 = close.rolling(20).mean(), close.rolling(60).mean()
    previous = close.shift()
    true_range = pd.concat([frame.high - frame.low, (frame.high - previous).abs(),
                            (frame.low - previous).abs()], axis=1).max(axis=1)
    atr_pct = (true_range.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / close).to_numpy()
    move5 = close.pct_change(5).to_numpy()
    regime = np.select([(close > ma20) & (ma20 > ma60), (close < ma20) & (ma20 < ma60)],
                       [1, -1], default=0)
    end = len(frame) - 1
    forecasts, full, similar, matching_count = _historical_paths(end, quotes, regime, atr_pct, move5, offset)
    eligible = [method for method in METHODS if method != "similar" or matching_count >= MIN_MATCHES]
    calibration = _calibrate(end, quotes, regime, atr_pct, move5, eligible, offset)
    method = calibration["selected_method"] if calibration else list(eligible)[-1]
    windows = similar if method == "similar" else full
    returns = windows[:, -1, 1] - 1
    up_share, down_share = float(np.mean(returns > 0)), float(np.mean(returns < 0))
    base = float(close.iloc[-1])
    daily_forecasts = []
    for session, (opening, closing), (signal, evidence) in zip(
        sessions, forecasts[method], _intraday_outlook(quotes, offset), strict=True,
    ):
        op, cp = float(opening), float(closing)
        daily_forecasts.append({
            "date": session, "open": op, "close": cp,
            "direction": signal, "direction_evidence": evidence,
        })
    last_close = daily_forecasts[-1]["close"]
    direction = "方向不明"
    if method == "similar":
        if up_share >= .6 and last_close > round(base, 2):
            direction = "偏涨"
        elif down_share >= .6 and last_close < round(base, 2):
            direction = "偏跌"
    if calibration:
        calibration["from_date"] = bars[end - calibration["session_count"] + 1]["date"]
        calibration["through_date"] = bars[end]["date"]
    return {
        "direction": direction, "base_close": round(base, 2),
        "reference_close": last_close, "daily_forecasts": daily_forecasts,
        "forecast_method": method, "calibration": calibration,
        "upper_level": round(base * float(np.quantile(windows[:, :, 2].max(axis=1), .8)), 2),
        "lower_level": round(base * float(np.quantile(windows[:, :, 3].min(axis=1), .2)), 2),
        "sample_count": len(windows), "matching_count": matching_count,
        "method": "历史相似行情" if method == "similar" else "历史全样本",
        "historical_up_share": round(up_share * 100, 1),
        "historical_down_share": round(down_share * 100, 1),
        "ma20": round(float(ma20.iloc[-1]), 2), "ma60": round(float(ma60.iloc[-1]), 2),
        "move5_pct": round(float(move5[-1]) * 100, 2),
        "atr_pct": round(float(atr_pct[-1]) * 100, 2),
    }


def evaluate_previous_forecasts(reports, bars, calendar_name):
    if not any((report.get("forecast") or {}).get("daily_forecasts") for report in reports):
        return []
    calendar = calendars.get_calendar(calendar_name)
    actual = {bar["date"]: bar for bar in bars if bar.get("open") is not None and bar.get("close") is not None}
    results = {}
    for report in reports:
        forecast = (report.get("forecast") or {}).get("daily_forecasts", [])
        generated_at = report.get("generated_at")
        if not forecast or not generated_at:
            continue
        issued = pd.to_datetime(generated_at, utc=True)
        for prediction in forecast:
            day = prediction["date"]
            key = report["task_date"], day
            if day not in actual or key in results or not calendar.is_session(day):
                continue
            if issued >= calendar.session_open(day):
                continue
            opening, closing = actual[day]["open"], actual[day]["close"]
            direction = "涨" if closing > opening else "跌" if closing < opening else "持平"
            results[key] = {
                "report_id": report["report_id"], "date": day,
                "actual_open": opening, "actual_close": closing, "actual_direction": direction,
                "open_error": round(prediction["open"] - opening, 2),
                "close_error": round(prediction["close"] - closing, 2),
                "direction_hit": (None if prediction["direction"] == DIRECTION_UNKNOWN
                                  else prediction["direction"] == direction),
            }
    return list(results.values())
