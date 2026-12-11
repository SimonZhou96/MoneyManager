import pandas as pd

from scripts.run_round5_turnover import observed_opening_eligibility


def test_chinext_opening_limit_changes_on_reform_date():
    opening = pd.Series({"300001": 11., "688001": 12.})
    previous = pd.Series(10., index=opening.index)
    status = pd.Series(0, index=opening.index)

    before, _ = observed_opening_eligibility(pd.Timestamp("2020-08-21"), opening, previous, status)
    after, _ = observed_opening_eligibility(pd.Timestamp("2020-08-24"), opening, previous, status)

    assert before.to_dict() == {"300001": False, "688001": False}
    assert after.to_dict() == {"300001": True, "688001": False}


def test_opening_limit_uses_st_effective_date_and_rounded_prices():
    opening = pd.Series({"600001": 10.5, "000001": 9.5, "000002": 11.06, "600002": 11.})
    previous = pd.Series({"600001": 10., "000001": 10., "000002": 10.05, "600002": 10.})
    status = pd.Series({"600001": 1, "000001": 1, "000002": 0, "600002": float("nan")})

    before_buy, before_sell = observed_opening_eligibility(
        pd.Timestamp("2026-07-03"), opening, previous, status)
    after_buy, after_sell = observed_opening_eligibility(
        pd.Timestamp("2026-07-06"), opening, previous, status)

    assert before_buy.to_dict() == {"600001": False, "000001": True, "000002": False, "600002": False}
    assert before_sell.to_dict() == {"600001": True, "000001": False, "000002": True, "600002": False}
    assert after_buy.to_dict() == {"600001": True, "000001": True, "000002": False, "600002": False}
    assert after_sell.to_dict() == {"600001": True, "000001": True, "000002": True, "600002": False}
