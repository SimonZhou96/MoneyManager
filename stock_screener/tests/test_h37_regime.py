"""H37-REG：大周期规则、事后峰谷参照和信号无未来信息。"""

import numpy as np
import pandas as pd

from scripts.run_h37_regime import BEAR, BULL, build_signals, reference_cycles, regime_states


def _daily(close):
    idx = pd.date_range("2020-01-01", periods=len(close), freq="D")
    return pd.DataFrame({"close": close}, index=idx)


def test_regime_rules_follow_trend():
    close = np.concatenate([np.linspace(100, 400, 500), np.linspace(400, 100, 500)])
    states = regime_states(_daily(close))
    assert (states.iloc[450:500] == BULL).all().all()
    assert (states.iloc[950:] == BEAR).all().all()
    assert states["R1"].iloc[:199].isna().all()


def test_reference_cycles_marks_real_peak_and_trough():
    close = np.concatenate([np.linspace(100, 200, 50), np.linspace(200, 110, 50), np.linspace(110, 200, 50)])
    ref, turns, _ = reference_cycles(_daily(close)["close"])
    assert [(t.dayofyear - 1, s) for t, s in turns] == [(49, BEAR), (99, BULL)]
    assert ref.iloc[48] == BULL and ref.iloc[49] == BEAR and ref.iloc[98] == BEAR and ref.iloc[99] == BULL


def test_signals_do_not_change_when_future_bars_are_appended():
    rng = np.random.default_rng(7)
    n = 1500
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    idx = pd.date_range("2022-01-01", periods=n, freq="4h")
    h4 = pd.DataFrame({"open": close, "high": close * 1.004, "low": close * 0.996, "close": close}, index=idx)
    full = build_signals(h4)
    assert full[["B5", "S5"]].any().all()
    for cut in (900, 1200):
        pd.testing.assert_frame_equal(build_signals(h4.iloc[:cut]), full.iloc[:cut])


def test_bear_trade_exit_rules():
    from scripts.run_h37_bear import COST, rsi, trade

    o = np.full(60, 100.0)
    h, l = o.copy(), o.copy()
    h[3], l[3] = 103.0, 95.0  # 同一根同时触及，按止损计
    assert trade(o, h, l, 1, 1, 42, 0.02, 0.04) == (-0.04 - COST, 3)
    assert trade(o, h, l, 1, 1, 42, 0.02, None) == (0.02 - COST, 3)
    assert trade(o, h, l, 1, -1, 42, 0.04, 0.02) == (-0.02 - COST, 3)
    assert trade(o, h, l, 30, 1, 42, None, None) is None
    up = pd.Series(np.linspace(100, 200, 60))
    assert rsi(up).iloc[-1] == 100


def test_bottom_first_confirmation_after_setup():
    from scripts.run_h37_bottom import first_after, within

    setup = pd.Series([0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0], dtype=bool)
    confirm = pd.Series([1, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0], dtype=bool)
    assert list(np.flatnonzero(first_after(setup, confirm, 3))) == [3]
    assert list(np.flatnonzero(first_after(setup, confirm, 1))) == []
    assert list(within(setup, 2)) == [False, True, True, True, False, False, False, False, False, True, True, True]
