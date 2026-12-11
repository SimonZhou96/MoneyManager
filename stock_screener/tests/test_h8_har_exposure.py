import numpy as np
import pandas as pd
import pytest

from scripts.run_h8_har_exposure import rebalance, replay, weekly_excess


def test_rebalance_charges_turnover_and_reaches_after_cost_exposure():
    for before, goal in ((0., .8), (.9, .4)):
        equity, cost = rebalance(before, 1., goal, .0023)
        assert cost == pytest.approx(abs(equity - before) * .0023)
        assert equity / (1 - cost) == pytest.approx(goal)


def test_exact_threshold_and_missing_forecast_do_not_trade():
    days = pd.date_range("2025-01-06", periods=4, freq="B")
    opening = pd.Series(100., index=days)
    sigma = pd.Series([1 / .7, 1 / .8, np.nan, .5], index=days)
    result = replay(opening, sigma, 1., 0.)
    np.testing.assert_allclose(result.strategy_exposure, [.7, .7, .7])
    assert result.strategy_turnover.gt(0).sum() == 1
    assert result.benchmark_turnover.gt(0).sum() == 1


def test_missing_open_carries_nav_marks_and_excludes_incomplete_week():
    days = pd.date_range("2025-01-06", periods=20, freq="B")
    opening = pd.Series(np.arange(100., 120.), index=days)
    opening.iloc[7] = np.nan
    sigma = pd.Series(1., index=days)
    result = replay(opening, sigma, .5, .001)
    skipped = result.loc[result.gap]
    assert list(skipped.index) == [days[6]]
    assert skipped.exit_date.iloc[0] == days[8]
    assert result.benchmark_nav.iloc[-1] == pytest.approx(1 / 1.001 * 1.19)
    assert list(weekly_excess(result).index) == [days[10].to_period("W-FRI")]
