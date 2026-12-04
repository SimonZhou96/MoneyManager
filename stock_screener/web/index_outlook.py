"""Five-session estimates from completed index bars."""
import numpy as np
import pandas as pd
import exchange_calendars as calendars

CALENDARS = {
    "America/New_York": "XNYS", "Asia/Shanghai": "XSHG", "Asia/Hong_Kong": "XHKG",
    "Asia/Tokyo": "XTKS", "Asia/Seoul": "XKRX", "Europe/Berlin": "XETR",
    "Europe/Paris": "XPAR", "Europe/London": "XLON",
}
HORIZON = 5
MIN_HISTORY = 252
MIN_MATCHES = 20
MODEL_VERSION = "index-outlook-v1"


def session_dates(zone, today, past_cutoff):
    calendar_name = CALENDARS[zone]
    calendar = calendars.get_calendar(calendar_name)
    day = pd.Timestamp(today)
    latest = calendar.date_to_session(day, direction="previous")
    if latest == day and not past_cutoff:
        latest = calendar.previous_session(latest)
    future = [calendar.session_offset(latest, i).date().isoformat() for i in range(1, HORIZON + 1)]
    return latest.date().isoformat(), future, calendar_name


def estimate(bars):
    if len(bars) < MIN_HISTORY:
        raise ValueError("可用日线不足 252 条，暂时无法生成展望")
    frame = pd.DataFrame(bars)
    close = frame.close
    ma20, ma60 = close.rolling(20).mean(), close.rolling(60).mean()
    previous = close.shift()
    true_range = pd.concat([frame.high - frame.low, (frame.high - previous).abs(),
                            (frame.low - previous).abs()], axis=1).max(axis=1)
    atr_pct = true_range.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / close
    move5 = close.pct_change(5)
    regime = np.select([(close > ma20) & (ma20 > ma60), (close < ma20) & (ma20 < ma60)],
                       [1, -1], default=0)
    end = len(frame) - 1
    # Five sessions apart prevents the historical outcome windows from overlapping.
    origins = np.arange(end - HORIZON, 58, -HORIZON)
    matching = [
        i for i in origins
        if regime[i] == regime[end]
        and 0.67 <= atr_pct.iloc[i] / atr_pct.iloc[end] <= 1.5
        and abs(move5.iloc[i] - move5.iloc[end]) <= 2 * atr_pct.iloc[end]
    ] if atr_pct.iloc[end] > 0 else []
    use_matches = len(matching) >= MIN_MATCHES
    selected = matching if use_matches else origins
    outcomes = []
    for i in selected:
        window = frame.iloc[i + 1:i + HORIZON + 1]
        base = close.iloc[i]
        outcomes.append([window.close.iloc[-1] / base - 1, window.high.max() / base - 1,
                         window.low.min() / base - 1])
    returns, highs, lows = np.asarray(outcomes).T
    median = float(np.median(returns))
    up_share, down_share = float(np.mean(returns > 0)), float(np.mean(returns < 0))
    direction = "方向不明"
    if use_matches:
        if up_share >= .6 and median > 0:
            direction = "偏涨"
        elif down_share >= .6 and median < 0:
            direction = "偏跌"
    base = float(close.iloc[-1])
    return {
        "direction": direction, "base_close": round(base, 2),
        "reference_close": round(base * (1 + median), 2),
        "upper_level": round(base * (1 + float(np.quantile(highs, .8))), 2),
        "lower_level": round(base * (1 + float(np.quantile(lows, .2))), 2),
        "sample_count": len(selected), "matching_count": len(matching),
        "method": "历史相似行情" if use_matches else "历史全样本",
        "historical_up_share": round(up_share * 100, 1),
        "historical_down_share": round(down_share * 100, 1),
        "ma20": round(float(ma20.iloc[-1]), 2), "ma60": round(float(ma60.iloc[-1]), 2),
        "move5_pct": round(float(move5.iloc[-1]) * 100, 2),
        "atr_pct": round(float(atr_pct.iloc[-1]) * 100, 2),
    }
