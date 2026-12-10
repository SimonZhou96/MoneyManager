"""Tests for the research panel's point-in-time selection and data quality."""
import numpy as np
import pandas as pd

from research.panel_store import clean_bars
from research.universe import eligibility


def sample():
    dates = pd.bdate_range("2020-01-01", periods=270)
    codes = ["000001", "000002", "000003", "000004"]
    raw = pd.DataFrame({
        "date": np.tile(dates, len(codes)), "code": np.repeat(codes, len(dates)),
        "open": 10., "close": 10., "high": 11., "low": 9., "volume": 1_000_000,
        "turnover": np.repeat([60_000_000, 70_000_000, 80_000_000, 90_000_000], len(dates)),
    })
    return dates, codes, raw


def test_panel_quality_and_old_stock_codes():
    dates, codes, raw = sample()
    invalid = raw.iloc[[0]].assign(low=12)
    duplicate = raw.iloc[[1]].assign(close=10.5)
    later = raw.iloc[[2]].assign(date="2026-01-01")
    inputs = pd.concat([raw, invalid, duplicate, later], ignore_index=True)
    bars, quality = clean_bars(inputs, dates, codes)
    assert quality["invalid_rows"] == 2 and quality["duplicate_rows"] == 1
    assert len(bars) == len(raw)
    assert bars.loc[bars.date.eq(dates[1]) & bars.code.eq("000001"), "close"].item() == 10.5


def test_universe_is_point_in_time_and_uses_raw_turnover():
    dates, codes, raw = sample()
    raw.loc[raw.code.eq(codes[1]), ["volume", "turnover"]] = (0, np.nan)
    raw.loc[raw.code.eq(codes[2]), "turnover"] = np.nan
    raw.loc[raw.code.eq(codes[3]), "turnover"] = np.nan
    raw.loc[raw.code.eq(codes[3]), "unadjusted_close"] = 90.
    listings = pd.Series(pd.NaT, index=codes)
    frame = eligibility(raw, dates, listings, "A")
    assert dict(frame.loc[frame.date.eq(dates[-1]), ["code", "reason"]].itertuples(index=False, name=None)) == {
        "000001": "eligible", "000002": "suspended", "000003": "missing_turnover", "000004": "eligible",
    }
    assert frame.loc[frame.date.eq(dates[248]) & frame.code.eq(codes[0]), "reason"].item() == "short_history"
    prefix = eligibility(raw.loc[raw.date <= dates[-2]], dates[:-1], listings, "A")
    pd.testing.assert_frame_equal(frame.loc[frame.date <= dates[-2]].reset_index(drop=True),
                                  prefix.reset_index(drop=True))


def test_a_share_bottom_turnover_filter():
    dates, codes, raw = sample()
    chosen = eligibility(raw, dates, pd.Series(pd.NaT, index=codes), "A")
    last = chosen.loc[chosen.date.eq(dates[-1])].set_index("code")
    assert last.loc[codes[0], "reason"] == "bottom_turnover"
    assert last.loc[codes[1:], "eligible"].all()


def test_snapshot_accepts_mixed_iso_dates_and_timestamps():
    from research.panel_store import session_dates

    result = session_dates(pd.Series(["2024-01-02", "2024-01-03 00:00:00", "invalid"]))
    assert result.iloc[:2].tolist() == [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")]
    assert pd.isna(result.iloc[2])


def test_historical_membership_filters_before_turnover_rank(tmp_path):
    from research.panel_store import read_membership

    dates, codes, bars = sample()
    path = tmp_path / "members.csv"
    path.write_text(
        f"code,index_code,effective_from,effective_to\n"
        f"{codes[0]},INDEX1,{dates[0].date()},{dates[258].date()}\n"
        f"{codes[0]},INDEX2,{dates[255].date()},{dates[260].date()}\n"
        f"{codes[1]},INDEX1,{dates[258].date()},\n"
    )
    membership = read_membership(path, codes)
    for market in ("A", "HK", "US"):
        pool = eligibility(bars, dates, pd.Series(pd.NaT, index=codes), market, membership=membership)
        by_day = pool.set_index(["date", "code"]).reason
        assert by_day.loc[dates[257], codes[1]] == "outside_membership"
        assert by_day.loc[dates[258], codes[0]] == "eligible"
        assert by_day.loc[dates[260], codes[0]] == "outside_membership"
        assert by_day.loc[dates[260], codes[1]] == "eligible"
