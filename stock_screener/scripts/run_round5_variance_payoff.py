"""Compute the H15 20-session variance payoff proxy in variance points."""

import argparse
import json
from pathlib import Path

import pandas as pd

from scripts.run_pivot_models import block_interval


def summarize(series):
    return {"samples": len(series), "average_variance_points": float(series.mean()),
            "median_variance_points": float(series.median()), "positive_fraction": float(series.gt(0).mean()),
            "mean_ci95": block_interval(series, 20), "bottom_5pct_variance_points": float(series.quantile(.05))}


def run(archive):
    data = pd.read_csv(archive / "spread_daily.csv", parse_dates=["date"])
    rows = data.dropna(subset=["implied_annual", "realized_vol_20d"]).sort_values("date").copy()
    rows["variance_payoff_points"] = 10_000 * (rows.implied_annual.pow(2) - rows.realized_vol_20d.pow(2))
    result = {}
    for market, group in rows.groupby("market"):
        result[market] = {"all": summarize(group.variance_payoff_points),
                          "groups": {int(number): summarize(subset.variance_payoff_points)
                                     for number, subset in group.groupby("group")}}
    rows[["date", "market", "group", "variance_payoff_points"]].to_csv(archive / "variance-payoff.csv", index=False)
    (archive / "variance-payoff.json").write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.archive)))
