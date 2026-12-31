import numpy as np
import pandas as pd
import pytest

from scripts.run_h37_fakeout import COST, SL, run_trades, simulate


def market():
    return {
        "o": np.array([100.0, 100.0, 106.0, 108.0, 102.0, 102.0, 99.0]),
        "h": np.array([101.0, 107.0, 112.0, 108.0, 108.0, 104.0, 101.0]),
        "l": np.array([99.0, 99.0, 102.0, 101.0, 101.0, 98.0, 98.0]),
        "c": np.array([100.0, 106.0, 110.0, 102.0, 107.0, 99.0, 99.0]),
        "flags": np.array([True, False, False, False, False, False, False]),
        "ma": np.array([False, False, True, False, False, False, False]),
    }


@pytest.mark.parametrize(
    ("start", "expected_daily"),
    [
        ("2026-12-27 12:00", [1.10 - COST / 2, 1.08 - COST]),
        ("2026-12-27 00:00", [1.08 - COST, 1.08 - COST]),
    ],
    ids=["crosses-utc-midnight", "same-utc-day"],
)
def test_sma_exit_realizes_at_next_open(start, expected_daily):
    data = market()
    trades, path = run_trades(data, "E0")
    assert simulate(data, 1, "E0") == (pytest.approx(0.08 - COST), 2)
    assert trades.iloc[0].tolist() == [0, 2, pytest.approx(0.08 - COST)]
    np.testing.assert_allclose(path, [1, 1.06 - COST / 2, 1.10 - COST / 2, *([1.08 - COST] * 4)])
    path.index = pd.date_range(start, periods=len(path), freq="4h", tz="UTC")
    np.testing.assert_allclose(path.resample("D").last(), expected_daily)


def test_same_bar_stop_wins_and_realizes_on_the_trigger_bar():
    data = market()
    data["l"][2] = 91.0
    trades, path = run_trades(data, "E0")
    assert trades.iloc[0].tolist() == [0, 2, pytest.approx(-SL - COST)]
    np.testing.assert_allclose(path, [1, 1.06 - COST / 2, *([1 - SL - COST] * 5)])


def test_next_open_exit_can_share_the_open_with_another_entry():
    data = market()
    data["flags"][2] = True
    data["ma"][5] = True
    data["l"][5], data["c"][5] = 100.0, 101.0
    trades, path = run_trades(data, "E0")
    first_exit_equity = 1.08 - COST
    # Buy at 108 on the previous position's exit open, then mark its close at 102.
    assert trades["p"].tolist() == [0, 2]
    assert trades["bars"].tolist() == [2, 3]
    assert path.iloc[3] == pytest.approx(first_exit_equity * (102 / 108 - COST / 2))
    assert path.iloc[5] == pytest.approx(first_exit_equity * (101 / 108 - COST / 2))
    assert path.iloc[6] == pytest.approx(first_exit_equity * (99 / 108 - COST))


def test_review_only_modes_keep_their_legacy_valuation():
    data = market()
    data["E1"] = np.zeros(7, dtype=bool)
    _, path = run_trades(data, "E1")
    assert path.iloc[2] == pytest.approx(1.08 - COST)
