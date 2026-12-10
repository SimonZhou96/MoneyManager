"""Walk-forward daily volatility forecasts and jointly calibrated price ranges."""
import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression

from research.vol_estimators import daily_variance

FLOOR = 1e-10
QUANTILES = (.1, .5, .9)
LOOKBACK = 250
COVERAGE = .8
MIN_TRAIN = 120


def baseline_points(bars):
    previous_close = bars.close.shift()
    ratios = bars[["low", "high"]].div(previous_close, axis=0).dropna()
    levels = ratios.rolling(60).median().reindex(bars.index).ffill().shift()
    return levels.mul(previous_close, axis=0).round(2)


def monthly_forecast(features, variance, cutoff, release):
    """Fit using only outcomes settled by the first prediction of the month."""
    features = features.dropna()
    estimate = pd.Series(np.nan, index=variance.index)
    log_sigma = np.log(variance.clip(lower=FLOOR)) / 2
    for _, block in features.groupby(features.index.to_period("M")):
        observed = release.loc[features.index] < cutoff.loc[block.index[0]]
        train = features.loc[observed & log_sigma.loc[features.index].notna()]
        if len(train) >= MIN_TRAIN:
            model = LinearRegression().fit(train, log_sigma.loc[train.index])
            estimate.loc[block.index] = np.exp(model.predict(block)).clip(min=np.sqrt(FLOOR))
    return estimate


def historical_quantiles(actual, anchor, sigma):
    standardized = np.log(actual / anchor) / sigma
    return {
        f"q{round(q * 100)}": anchor * np.exp(sigma * standardized.dropna()
                                             .rolling(LOOKBACK).quantile(q)
                                             .reindex(anchor.index).ffill().shift())
        for q in QUANTILES
    }


def calibrated_interval(raw_low, raw_high, actual_low, actual_high, anchor):
    """Use earlier issued intervals with completed outcomes for joint calibration."""
    score = pd.concat([(raw_low - actual_low) / anchor,
                       (actual_high - raw_high) / anchor], axis=1).max(axis=1, skipna=False)
    rank = int(np.ceil(COVERAGE * (LOOKBACK + 1)))
    adjustment = (score.dropna().rolling(LOOKBACK)
                  .apply(lambda values: np.partition(values, rank - 1)[rank - 1], raw=True)
                  .reindex(anchor.index).ffill().shift().clip(lower=0)) * anchor
    return raw_low - adjustment, raw_high + adjustment


def replay_ranges(bars, cutoff, release, external=None):
    variance = daily_variance(bars).parkinson
    sigma = np.sqrt(variance.clip(lower=FLOOR))
    features = pd.DataFrame({f"log_sigma_{window}": np.log(sigma.rolling(window).mean()).shift()
                             for window in (1, 5, 22)})
    if external is not None:
        features = features.join(external)
    anchor = bars.close.shift()
    output = pd.DataFrame({"cutoff": cutoff, "anchor": anchor, "actual_low": bars.low,
                           "actual_high": bars.high, "actual_variance": variance,
                           "baseline_variance": variance.shift(),
                           "sigma_forecast": monthly_forecast(features, variance, cutoff, release)})
    points = baseline_points(bars)
    output["baseline_low"], output["baseline_high"] = points.low, points.high
    for field in ("low", "high"):
        for quantile, price in historical_quantiles(bars[field], anchor, output.sigma_forecast).items():
            output[f"{field}_{quantile}"] = price
    for name, low, high in (("baseline", points.low, points.high),
                            ("model", output.low_q10, output.high_q90)):
        ordered = low <= high
        output[f"{name}_interval_low"], output[f"{name}_interval_high"] = calibrated_interval(
            low.where(ordered), high.where(ordered), bars.low, bars.high, anchor)
    return output
