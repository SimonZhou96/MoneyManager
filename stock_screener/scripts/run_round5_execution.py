"""Diagnose A-share overnight pricing from frozen H16 panels."""

import argparse
import hashlib
import json
from math import sqrt
from pathlib import Path

import duckdb
import exchange_calendars as calendars
import pandas as pd

from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_pivot_models import block_interval

PANELS = ("A.parquet", "A-universe.parquet")
FIELDS = ["date", "code", "open", "close", "volume"]


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def paired(panel, start, end):
    bars = pd.read_parquet(panel / PANELS[0], columns=FIELDS)
    bars = bars.loc[bars.open.gt(0) & bars.close.gt(0) & bars.volume.gt(0)]
    pool = pd.read_parquet(panel / PANELS[1], columns=["date", "code", "eligible"]).query("eligible")
    sessions = calendars.get_calendar("XSHG", start=bars.date.min(), end=bars.date.max()).sessions
    calendar = pd.Series(sessions[1:], index=sessions[:-1])
    prior = pool[["date", "code"]].merge(bars[["date", "code", "close"]], on=["date", "code"],
                                         validate="one_to_one")
    prior = prior.rename(columns={"date": "signal_date", "close": "prior_close"})
    prior["date"] = prior.signal_date.map(calendar)
    prior = prior.loc[prior.date.between(start, end)]
    sample = prior.merge(bars[["date", "code", "open", "close"]], on=["date", "code"], validate="one_to_one")
    sample["overnight"] = sample.open / sample.prior_close - 1
    sample["intraday"] = sample.close / sample.open - 1
    sample["execution_proxy"] = sample.prior_close / sample.open - 1
    return sample, len(prior) - len(sample)


def summary(frame, period, group, year=None):
    stats = {"period": period, "group": group, "year": year, "security_days": len(frame)}
    daily = frame.groupby("date")[["overnight", "intraday", "execution_proxy"]].mean()
    stats["days"] = len(daily)
    for name, series in daily.items():
        stats[name + "_bp"] = float(series.mean() * 10_000) if len(series) else None
        deviation = series.std()
        stats[name + "_t_iid"] = float(series.mean() * sqrt(len(series)) / deviation) if deviation > 0 else None
        interval = block_interval(series, 10)
        stats[name + "_ci_bp"] = [v * 10_000 for v in interval] if interval else None
    return stats


def check_reference_close(database, sample):
    with duckdb.connect(str(database), read_only=True) as connection:
        connection.register("pairs", sample[["date", "code", "overnight"]])
        matched = connection.sql("""
            SELECT p.date, p.code, p.overnight, b.open / b.preclose - 1 AS raw_return
            FROM pairs p JOIN security_master s ON p.code=s.symbol
            JOIN bars b ON s.security_id=b.security_id AND p.date=b.trade_date
            WHERE b.adjustflag='3' AND b.tradestatus=1 AND b.open>0 AND b.preclose>0
        """).df()
    if matched.duplicated(["date", "code"]).any():
        raise ValueError("Duplicate reference-close quote")
    daily = matched.groupby("date")[["overnight", "raw_return"]].mean().mul(10_000)
    return {"matched": len(matched), "sample": len(sample), "matched_panel_bp": float(daily.overnight.mean()),
            "reference_close_bp": float(daily.raw_return.mean()),
            "reference_close_ci_bp": block_interval(daily.raw_return, 10)}


def run(archive, holdout, output, database=None):
    caps_path = "pit_metadata/A.csv"
    verify_inputs(archive, tuple(f"A/panel/{name}" for name in PANELS) + (caps_path,))
    if database is not None:
        verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    caps = pd.read_csv(archive / caps_path, dtype={"code": str}, parse_dates=["date"],
                       usecols=["code", "date", "market_cap"])
    caps = caps.loc[caps.market_cap.gt(0)].rename(columns={"date": "signal_date"})
    windows = {
        "validation": (archive / "A/panel", "2022-01-01", "2023-12-31"),
        "viewed_test": (archive / "A/panel", "2024-01-01", "2025-08-22"),
        "viewed_holdout": (holdout, "2025-08-25", "2026-09-24"),
    }
    totals, groups, missing, cap_missing = {}, [], {}, {}
    price_checks = {}
    for name, (panel, start, end) in windows.items():
        sample, missing[name] = paired(panel, start, end)
        if database is not None:
            price_checks[name] = check_reference_close(database, sample)
        totals[name] = summary(sample, name, "all")
        for year, rows in sample.groupby(sample.date.dt.year):
            groups.append(summary(rows, name, "all", year))
        sized = sample.merge(caps, on=["signal_date", "code"], how="inner", validate="many_to_one")
        cap_missing[name] = len(sample) - len(sized)
        sized = sized.sort_values(["date", "market_cap", "code"]).copy()
        by_day = sized.groupby("date")
        sized["size"] = (by_day.cumcount() * 3 // by_day.code.transform("size")).map(
            {0: "small", 1: "middle", 2: "large"})
        if cap_missing[name] == 0:
            groups.extend(summary(rows, name, group) for group, rows in sized.groupby("size"))
            groups.extend(summary(rows, name, group, year)
                          for (year, group), rows in sized.groupby([sized.date.dt.year, "size"]))
    validation = totals["validation"]["overnight_ci_bp"]
    passed = bool(validation and validation[1] < 0 and all(totals[name]["overnight_bp"] < 0 for name in
                                                            ("viewed_test", "viewed_holdout")))
    result = {"status": "historical_diagnostic", "trial_count": 1, "passes_direction": passed, "periods": totals,
              "missing_next_open": missing, "missing_cap": cap_missing,
              "holdout_sha256": {name: digest(holdout / name) for name in PANELS}}
    output.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([*totals.values(), *groups]).to_csv(output / "overnight_by_year.csv", index=False)
    (output / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    if price_checks:
        (output / "price-check.json").write_text(json.dumps(price_checks, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "holdout", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--database", type=Path)
    args = parser.parse_args()
    if any(args.output.resolve().is_relative_to(root.resolve()) for root in (args.archive, args.holdout)):
        parser.error("--output must be outside the input archives")
    print(json.dumps(run(args.archive, args.holdout, args.output, args.database), ensure_ascii=False))
