"""Regression tests for causal range research and the production v1 benchmark."""
import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal

from research.range_eval import coverage_tests, loss_vectors
from research.range_models import baseline_points, calibrated_interval, replay_ranges
from research.vol_estimators import daily_variance
from scripts.run_index_range_backtest import external_features
from web.index_outlook import estimate_next_range


def make_bars(size):
    dates = pd.bdate_range("2020-01-01", periods=size)
    rng = np.random.default_rng(11)
    close = 100 * np.exp(np.cumsum(rng.normal(0, .01, size)))
    opening = close * np.exp(rng.normal(0, .003, size))
    return pd.DataFrame({
        "open": opening, "close": close,
        "high": np.maximum(close, opening) * np.exp(rng.uniform(0, .02, size)),
        "low": np.minimum(close, opening) * np.exp(-rng.uniform(0, .02, size)),
    }, index=dates)


def test_variance_and_interval_score_hand_calculation():
    bars = pd.DataFrame({"open": [100], "high": [110], "low": [90], "close": [105]})
    assert np.isclose(daily_variance(bars).parkinson.iloc[0], np.log(110 / 90) ** 2 / (4 * np.log(2)))
    values = pd.DataFrame({
        "anchor": [100., 100.], "actual_low": [98., 94.], "actual_high": [102., 106.],
        "model_interval_low": [95., 95.], "model_interval_high": [105., 105.],
        "actual_variance": [.04, .04], "sigma_forecast": [.2, .2],
        "low_q50": [97., 95.], "high_q50": [103., 105.],
    })
    loss, covered = loss_vectors(values)
    np.testing.assert_allclose(loss["interval_score"], [.1, .3])
    np.testing.assert_allclose(loss["qlike"], 0, atol=1e-12)
    assert covered.tolist() == [True, False]
    assert coverage_tests(np.array([True] * 80 + [False] * 20))["kupiec_p"] == 1


def test_v1_baseline_matches_production():
    import exchange_calendars as calendars

    bars = make_bars(260)
    sessions = calendars.get_calendar("XNYS").sessions_in_range("2020-01-02", "2021-04-01")
    bars.index = sessions[:len(bars)]
    # Simulate one missing published bar and retain the session in the research index.
    bars.iloc[-4] = np.nan
    raw = bars.iloc[:-1].dropna().rename_axis("date").reset_index()
    raw["date"] = raw.date.dt.strftime("%Y-%m-%d")
    result = estimate_next_range(raw.to_dict("records"), str(bars.index[-1].date()), "XNYS")["range_forecast"]
    assert baseline_points(bars).iloc[-1].to_dict() == {key: result[key] for key in ("low", "high")}


def test_future_suffix_does_not_change_issued_forecasts():
    bars = make_bars(760)
    dates = bars.index.tz_localize("UTC")
    cutoff = pd.Series(dates + pd.Timedelta(hours=9), index=bars.index)
    release = pd.Series(dates + pd.Timedelta(hours=17), index=bars.index)
    target = bars.index[700]
    full = replay_ranges(bars, cutoff, release)
    truncated = replay_ranges(bars.loc[:target], cutoff.loc[:target], release.loc[:target])
    columns = ["sigma_forecast", "high_q50", "low_q50", "model_interval_low", "model_interval_high"]
    assert full.loc[target, columns].notna().all()
    assert_frame_equal(full.loc[:target, columns], truncated[columns])


def test_calibration_never_uses_current_day_outcome():
    days = pd.bdate_range("2020-01-01", periods=251)
    anchor = pd.Series(100., index=days)
    lo, hi = anchor - 1, anchor + 1
    observed_low = lo - 1
    observed_low.iloc[-1] = 1
    lower, upper = calibrated_interval(lo, hi, observed_low, hi, anchor)
    assert (lower.iloc[-1], upper.iloc[-1]) == (98, 102)


def test_external_market_cutoff_excludes_same_timestamp():
    dates = pd.DatetimeIndex(["2025-01-02", "2025-01-03", "2025-01-06"])
    local_cutoff = pd.Series(pd.to_datetime(["2025-01-02T04:00Z", "2025-01-03T04:00Z", "2025-01-06T04:00Z"]),
                             index=dates)
    others_release = local_cutoff.copy()
    other = pd.DataFrame({"close": [100., 200., 800.]}, index=dates)
    vix = pd.Series([10., 11., 12.], index=dates)
    made = external_features("SSE", {"SSE": other, "NDX": other}, {"SSE": local_cutoff},
                             {"NDX": others_release}, vix)
    assert np.isnan(made.loc[dates[1], "NDX_abs_return"])
    assert np.isclose(made.loc[dates[2], "NDX_abs_return"], np.log(2))
