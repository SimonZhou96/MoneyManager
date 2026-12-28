import pandas as pd

from scripts.run_h37_btc_atr_oi import filters, payoff_stats


def test_atr_boundary_oi_veto_and_missing():
    signals = pd.DataFrame(
        {
            "a6": [False, False, True, True, False, True],
            "distance": [0.5, 0.499, -1, -1, 2, 2],
            "oi": pd.array([False, False, False, True, True, None], dtype="boolean"),
        }
    )
    masks = filters(signals)
    assert masks["base"].tolist() == [True] * 5 + [False]
    assert masks["atr"].tolist() == [True, False, True, True, True, False]
    assert masks["atr_oi"].tolist() == [True, False, True, False, False, False]


def test_payoff_stats_use_mean_returns_and_count_flat_trades():
    result = payoff_stats(pd.Series([0.125, 0.375, -0.25, 0.0]))
    assert result == {
        "avg_win": 0.25,
        "avg_loss": -0.125,
        "payoff": 2.0,
        "breakeven_win": 1 / 3,
    }
    assert pd.isna(payoff_stats(pd.Series([0.1]))["payoff"])
