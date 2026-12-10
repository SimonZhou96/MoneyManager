"""Check that diagnostic labels and event windows respect trading time."""
import numpy as np
import pandas as pd

from research.event_study import replay_events
from research.xsection import build_factors, daily_ic, grouped_returns


def test_forward_label_uses_exchange_sessions_and_tradable_open():
    dates = pd.bdate_range("2025-01-02", periods=10)
    bars = pd.DataFrame({"date": dates, "code": "000001", "open": 100 + np.arange(10),
                         "close": 102, "high": 120, "low": 90, "volume": 100})
    bars.loc[2, "volume"] = 0
    factors = build_factors(bars, dates)
    assert np.isnan(factors.loc[0, "return_1"])
    assert np.isclose(factors.loc[0, "return_5"], 106 / 101 - 1)
    assert np.isnan(factors.loc[5, "return_5"])


def test_daily_rank_ic_and_quintiles_handle_missing_and_constant_inputs():
    dates = pd.to_datetime(["2025-01-02", "2025-01-03"])
    frame = pd.DataFrame({"date": dates.repeat(6), "code": list("abcdef") * 2,
                          "factor": [1, 2, 3, 4, 5, np.nan] + [1] * 6,
                          "label": list(range(6)) + list(range(6))})
    daily = daily_ic(frame, "factor", "label")
    assert daily.pairs.tolist() == [5, 6]
    assert daily.rank_ic.iloc[0] == 1
    assert pd.isna(daily.rank_ic.iloc[1])
    groups = grouped_returns(frame, "factor", "label")
    assert groups.loc[groups.date.eq(dates[0]), "label"].tolist() == list(range(5))


def test_event_windows_conservatively_shift_unknown_disclosure_and_car():
    dates = pd.bdate_range("2025-01-02", periods=90)
    close_excess = pd.DataFrame({"000001": .01}, index=dates)
    open_excess = pd.DataFrame({"000001": .02}, index=dates)
    events = pd.DataFrame({"code": ["000001"], "period_end": [pd.Timestamp("2024-12-31")],
                           "announce_date": [dates[5]], "announce_session": ["unknown"]})
    result, curve = replay_events(events, close_excess, open_excess)
    assert result.anchor.iloc[0] == dates[6]
    assert result.entry.iloc[0] == dates[8]
    assert np.isclose(result.ear.iloc[0], .03)
    assert np.isclose(result.car_20.iloc[0], .4)
    assert np.isclose(curve.loc[curve.day.eq(1), "car"].iloc[0], .02)


def test_rank_buffer_keeps_eligible_holdings_and_respects_target_size():
    from research.xsection_portfolio import select_targets

    ranks = list("abcdef")
    holdings = pd.Series({"d": .1, "f": .1})
    assert select_targets(ranks, holdings, 3) == ["a", "b", "c"]
    assert select_targets(ranks, holdings, 3, retain_rank=4) == ["d", "a", "b"]


def test_break_even_fee_uses_first_bracket_and_handles_no_excess():
    from scripts.run_xsection_portfolio import break_even

    sweep = [{"fee_multiplier": 0, "excess_return": .02},
             {"fee_multiplier": 1, "excess_return": -.02}]
    assert break_even(sweep, (.001, .002)) == {"status": "estimated", "buy_sell_bp": [5., 10.]}
    assert break_even([sweep[1]], (.001, .002)) == {"status": "no_gross_excess"}
    assert break_even([sweep[0]], (.001, .002)) == {"status": "above_tested_range"}
