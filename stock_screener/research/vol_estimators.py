"""Daily OHLC variance estimators on an exchange-session index."""
import numpy as np
import pandas as pd


def daily_variance(bars, yang_zhang_window=22):
    upper = np.log(bars.high / bars.open)
    lower = np.log(bars.low / bars.open)
    body = np.log(bars.close / bars.open)
    gap = np.log(bars.open / bars.close.shift())
    spread = (upper - lower) ** 2
    rogers_satchell = upper * (upper - body) + lower * (lower - body)
    window = yang_zhang_window
    weight = .34 / (1.34 + (window + 1) / (window - 1))
    return pd.DataFrame({
        "parkinson": spread / (4 * np.log(2)),
        "garman_klass": .5 * spread - (2 * np.log(2) - 1) * body ** 2,
        "rogers_satchell": rogers_satchell,
        "yang_zhang": (gap.rolling(window).var() + weight * body.rolling(window).var()
                      + (1 - weight) * rogers_satchell.rolling(window).mean()),
    })
