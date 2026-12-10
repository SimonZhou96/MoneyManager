"""Calculate date-specific research eligibility using only accrued observations."""
import numpy as np
import pandas as pd

MIN_MEDIAN_TURNOVER = {"A": 50_000_000, "US": 5_000_000, "HK": 20_000_000}
MIN_HISTORY = 250
TURNOVER_WINDOW = 20


def eligibility(bars, sessions, listings, market, membership=None):
    blocks = []
    periods_by_code = {} if membership is None else dict(tuple(membership.groupby("code")))
    for code, history in bars.groupby("code"):
        use_sessions = sessions[sessions >= history.date.iloc[0]]
        data = history.set_index("date").reindex(use_sessions)
        missing = pd.Series(np.nan, index=data.index)
        turnover = data.get("turnover", missing)
        close = data.get("unadjusted_close", missing)
        fallback = (close * data.volume).where(np.isfinite(close) & close.gt(0))
        turnover = turnover.where(np.isfinite(turnover) & turnover.gt(0), fallback)
        turnover = turnover.mask(data.volume.eq(0), 0)
        liquid = turnover.rolling(TURNOVER_WINDOW).median()
        listed = listings.get(code, pd.NaT)
        if pd.isna(listed):
            history_length = data.close.notna().cumsum()
        else:
            history_length = pd.Series(
                pd.Index(sessions).searchsorted(data.index, side="right") - sessions.searchsorted(listed),
                index=data.index,
            ).clip(lower=0)
        mature = history_length >= MIN_HISTORY
        reason = np.select(
            [data.close.isna(), data.volume.eq(0), ~mature, liquid.isna(), liquid < MIN_MEDIAN_TURNOVER[market]],
            ["missing_bar", "suspended", "short_history", "missing_turnover", "low_turnover"],
            default="eligible",
        )
        if membership is not None:
            active = np.zeros(len(data), dtype=bool)
            periods = periods_by_code.get(code)
            if periods is not None:
                for period in periods.itertuples(index=False):
                    in_period = data.index >= period.effective_from
                    if pd.notna(period.effective_to):
                        in_period &= data.index < period.effective_to
                    active |= in_period
            reason = np.where(active, reason, "outside_membership")
        blocks.append(pd.DataFrame({
            "date": data.index, "code": code, "history_sessions": history_length.to_numpy(),
            "median_turnover_20": liquid.to_numpy(), "reason": reason,
        }))
    universe = pd.concat(blocks, ignore_index=True)
    if market == "A":
        qualified = universe.loc[universe.reason.eq("eligible")].sort_values(
            ["date", "median_turnover_20", "code"]
        )
        days = qualified.groupby("date")
        bottom = days.cumcount() < np.floor(days.code.transform("size") * .3)
        universe.loc[qualified.index[bottom], "reason"] = "bottom_turnover"
    universe["eligible"] = universe.reason.eq("eligible")
    return universe.sort_values(["date", "code"])
