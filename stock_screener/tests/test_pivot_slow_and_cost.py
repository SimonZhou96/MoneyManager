import pandas as pd
import pytest

from research.xsection_portfolio import simulate
from scripts.run_pivot_slow_and_cost import hysteresis_targets


def test_extra_open_valuations_leave_monthly_trades_unchanged():
    sessions = pd.bdate_range("2025-01-27", "2025-02-11")
    prices = pd.DataFrame({"000001": [10 + i for i in range(len(sessions))]}, index=sessions)
    predictions = pd.DataFrame({"date": sessions, "code": "000001", "score": 1.})
    prepared = (prices, prices, prices, prices)
    kwargs = dict(frequency="monthly", prepared_prices=prepared, fees=(.001, .001))
    trades = simulate(None, predictions, sessions, "US", 1, **kwargs)
    trade_date = pd.Timestamp("2025-02-03")
    mark_date = pd.Timestamp("2025-02-07")
    marked = simulate(None, predictions, sessions, "US", 1,
                      valuation_sessions=[trade_date, mark_date], **kwargs)
    pd.testing.assert_frame_equal(marked.loc[trades.index], trades, check_dtype=False)
    assert marked.at[mark_date, "nav"] == pytest.approx(
        trades.at[trade_date, "nav"] * prices.at[mark_date, "000001"] / prices.at[trade_date, "000001"]
    )
    assert marked.at[mark_date, "cost"] == 0
    assert pd.isna(marked.at[mark_date, "eligible"])


def test_hysteresis_holds_exclusion_through_neutral_band():
    rank = list("abcdefghijklmnopqrst")
    choose = hysteresis_targets()
    assert choose(None, rank, {}) == rank[:16]
    mid = rank.copy()
    mid.insert(14, mid.pop(mid.index("q")))
    assert "q" not in choose(None, mid, {})
    top = mid.copy()
    top.insert(9, top.pop(top.index("q")))
    assert "q" in choose(None, top, {})
