"""Historical prefixes for repository-default bullish H18 technical rules."""

import numpy as np
import pandas as pd

from strategy import (
    TECHNICAL_PATTERN_DEFINITIONS, calculate_atr, calculate_bollinger_bands,
    calculate_ema, calculate_kdj, calculate_macd, calculate_rsi, calculate_sma, calculate_vwap,
)

RULES = (
    "volume_spike_prior3", "ema_breakout", "daily_rise_4_45", "rsi_oversold",
    "bullish_engulfing", "three_white_soldiers", "bullish_marubozu", "hammer_reversal",
    "morning_star", "piercing_line", "sma_golden_cross", "ema_golden_cross",
    "macd_bullish_cross", "vwap_bullish_reclaim", "atr_up_breakout", "kdj_bullish_cross",
    "kdj_low_bullish_cross", "volume_price_breakout", "rsi_bullish_rebound",
    "bollinger_lower_rebound", "zuoyi_bullish_signal",
)


def crossed(left, right):
    return left.shift().le(right.shift()) & left.gt(right)


def zuoyi(frame):
    high, low, close = (frame[column].to_numpy() for column in ("high", "low", "close"))
    active = np.zeros(len(frame), dtype=bool)
    if not len(frame):
        return active
    lowest = low[0]
    best_high = high[0]
    for i in range(1, len(frame)):
        if not (low[i] < lowest or (low[i] == lowest and high[i] > best_high)):
            continue
        lowest, best_high = low[i], high[i]
        left = i - 1
        while left >= 0 and ((high[left] >= high[i] and low[left] <= low[i])
                             or (high[i] >= high[left] and low[i] <= low[left])):
            left -= 1
        if left >= 0:
            for breakout in range(i + 1, min(i + 16, len(frame))):
                if close[breakout] > high[left]:
                    active[breakout:breakout + 15] = True
    return active


def technical_flags(frame):
    o, h, l, c, v = (frame[column] for column in ("open", "high", "low", "close", "volume"))
    bullish = c.gt(o)
    bearish = c.lt(o)
    body = (c-o).abs()
    spread = (h-l).clip(lower=1e-9)
    upper = h - np.maximum(o, c)
    lower = np.minimum(o, c) - l
    strong = bullish & body.div(spread).ge(.45)
    macd, line, _ = calculate_macd(c)
    k, d, _ = calculate_kdj(frame)
    rsi = calculate_rsi(c)
    _, _, band = calculate_bollinger_bands(c)
    atr = calculate_atr(frame)
    ema_up = crossed(calculate_ema(c, 10), calculate_ema(c, 150))
    result = {
        "ema_breakout": ema_up | ema_up.shift(fill_value=False),
        "daily_rise_4_45": ((c-c.shift()) / c.shift() * 100).between(4, 4.5),
        "rsi_oversold": rsi.le(30),
        "bullish_engulfing": bearish.shift(fill_value=False) & bullish & o.le(c.shift()) & c.ge(o.shift()),
        "three_white_soldiers": strong & strong.shift(fill_value=False) & strong.shift(2, fill_value=False)
                               & c.gt(c.shift()) & c.shift().gt(c.shift(2)),
        "bullish_marubozu": bullish & body.ge(.8*spread) & upper.le(.1*spread) & lower.le(.1*spread),
        "hammer_reversal": lower.ge(2*body.clip(lower=1e-9)) & upper.le(.6*body.clip(lower=1e-9))
                           & np.maximum(o,c).ge(l+.6*spread),
        "morning_star": bearish.shift(2, fill_value=False) & body.shift().le(.55*body.shift(2).clip(lower=1e-9))
                        & bullish & c.gt((o.shift(2)+c.shift(2))/2),
        "piercing_line": bearish.shift(fill_value=False) & bullish & o.lt(c.shift())
                         & c.gt((o.shift()+c.shift())/2) & c.lt(o.shift()),
        "sma_golden_cross": crossed(calculate_sma(c, 20), calculate_sma(c, 50)),
        "ema_golden_cross": crossed(calculate_ema(c, 20), calculate_ema(c, 50)),
        "macd_bullish_cross": crossed(macd, line),
        "vwap_bullish_reclaim": crossed(c, calculate_vwap(frame)),
        "atr_up_breakout": c.gt(h.shift().rolling(14).max()) & (c-c.shift()).ge(atr) & atr.gt(0),
        "kdj_bullish_cross": crossed(k,d),
        "kdj_low_bullish_cross": crossed(k,d) & np.minimum(np.minimum(k,d),np.minimum(k.shift(),d.shift())).le(30),
        "volume_price_breakout": c.gt(h.shift().rolling(20).max()) & v.ge(1.5*v.shift().rolling(20).mean()),
        "rsi_bullish_rebound": rsi.shift().le(30) & rsi.gt(30),
        "bollinger_lower_rebound": c.shift().le(band.shift()) & c.gt(band) & c.gt(c.shift()),
        "zuoyi_bullish_signal": pd.Series(zuoyi(frame), index=frame.index),
    }
    minima = {"ema_breakout": 152, "daily_rise_4_45": 4, "rsi_oversold": 15, "zuoyi_bullish_signal": 3}
    for name, values in result.items():
        minimum = minima.get(name) or TECHNICAL_PATTERN_DEFINITIONS[name]["min_rows"]
        result[name] = values.fillna(False) & (np.arange(len(frame)) >= minimum-1)
    return result
