"""Normalize a Yahoo earnings snapshot without fabricating fiscal periods or EPS vintages."""

import argparse
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd


def run(raw, output):
    frame = pd.read_csv(raw).rename(columns={"ticker": "code", "earnings_datetime_utc": "reported_at",
                                             "EPS Estimate": "estimate_eps", "Reported EPS": "actual_eps"})
    frame["code"] = frame.code.str.upper().str.replace(".", "-", regex=False)
    frame["reported_at"] = pd.to_datetime(frame.reported_at, utc=True, errors="coerce")
    frame = frame.loc[frame.reported_at.notna()].copy()
    frame["announce_date"] = frame.reported_at.dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    schedule = calendars.get_calendar("XNYS", start=frame.announce_date.min(), end=frame.announce_date.max()).schedule
    opening = frame.announce_date.map(schedule.open)
    closing = frame.announce_date.map(schedule.close)
    frame["announce_session"] = np.select(
        [frame.reported_at.lt(opening), frame.reported_at.ge(closing)], ["premarket", "after_hours"], default="unknown")
    frame = frame[["code", "announce_date", "announce_session", "reported_at", "estimate_eps", "actual_eps"]]
    frame = frame.drop_duplicates()
    frame = frame.loc[~frame.duplicated(["code", "announce_date"], keep=False)]
    frame = frame.assign(market="US", event_type="report", period_end=pd.NaT, estimate_at=pd.NaT,
                         eps_basis_match=pd.NA, point_in_time=False, source="yahoo_public_earnings_snapshot")
    frame.to_parquet(output, index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    run(**vars(parser.parse_args()))
