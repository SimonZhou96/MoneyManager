"""Point-in-time daily factors, forward open returns, and rank diagnostics."""
import numpy as np
import pandas as pd

HORIZONS = (1, 5, 10, 20)
VALIDATION_START = "2022-01-01"
TEST_START = "2024-01-01"


def build_factors(bars, sessions):
    blocks = []
    for code, history in bars.groupby("code"):
        price = history.set_index("date").reindex(sessions)
        log_return = np.log(price.close).diff()
        opens = price.open.where(price.volume.gt(0))
        spread = price.high - price.low
        average_volume = price.volume.rolling(20).mean()
        values = pd.DataFrame({
            "momentum_20": price.close.pct_change(20, fill_method=None),
            "momentum_60": price.close.pct_change(60, fill_method=None),
            "reversal_1": -price.close.pct_change(fill_method=None),
            "reversal_5": -price.close.pct_change(5, fill_method=None),
            "volatility_20": log_return.rolling(20).std(),
            "range": np.log(price.high / price.low),
            "close_location": (price.close - price.low) / spread.where(spread.gt(0)),
            "volume_ratio_20": price.volume / average_volume.where(average_volume.gt(0)),
            "overnight_gap": np.log(price.open / price.close.shift()),
            "intraday_return": np.log(price.close / price.open),
        }, index=sessions)
        for horizon in HORIZONS:
            values[f"return_{horizon}"] = opens.shift(-1 - horizon) / opens.shift(-1) - 1
        observed = price.close.notna()
        blocks.append(values.loc[observed].assign(code=code).rename_axis("date").reset_index())
    return pd.concat(blocks, ignore_index=True)


def normalize(frame, fields):
    by_day = frame.groupby("date")[fields]
    low = by_day.transform("quantile", .01)
    high = by_day.transform("quantile", .99)
    clipped = frame[fields].clip(lower=low, upper=high)
    groups = clipped.groupby(frame.date)
    return (groups.rank() - 1) / (groups.transform("count") - 1).replace(0, np.nan) - .5


def daily_ic(frame, field, target):
    paired = frame.dropna(subset=[field, target])
    dates = frame.groupby("date").size().index
    by_date = paired.groupby("date")
    ranks = by_date[[field, target]].rank()
    centered = ranks - ranks.groupby(paired.date).transform("mean")
    squared = centered.pow(2).groupby(paired.date).sum()
    cross = (centered[field] * centered[target]).groupby(paired.date).sum()
    denominator = np.sqrt(squared[field] * squared[target])
    return pd.DataFrame({
        "rank_ic": (cross / denominator.where(denominator.gt(0))).reindex(dates),
        "pairs": by_date.size().reindex(dates, fill_value=0),
    }).reset_index()


def summarize_ic(daily, sessions, horizon):
    aligned = daily.set_index("date").rank_ic.reindex(sessions).to_numpy()
    count = int(np.isfinite(aligned).sum())
    if count < 2:
        return {"days": count, "rank_ic": None, "icir": None, "t_stat": None}
    mean = np.nanmean(aligned)
    sd = np.nanstd(aligned, ddof=1)
    centered = np.nan_to_num(aligned - mean, nan=0.)
    long_variance = centered @ centered / count
    for lag in range(1, horizon):
        long_variance += 2 * (1 - lag / horizon) * (centered[lag:] @ centered[:-lag]) / count
    return {"days": count, "rank_ic": float(mean), "icir": float(mean / sd) if sd > 0 else None,
            "t_stat": float(mean / np.sqrt(long_variance / count)) if long_variance > 0 else None}


def grouped_returns(frame, field, target):
    eligible = frame.dropna(subset=[field, target]).sort_values(["date", field, "code"])
    eligible = eligible.loc[eligible.groupby("date")[target].transform("size") >= 5].copy()
    groups = eligible.groupby("date")
    eligible["group"] = groups.cumcount() * 5 // groups[target].transform("size") + 1
    return eligible.groupby(["date", "group"], as_index=False)[target].mean()
