"""Describe the A-share bottom quintile across index states."""

import argparse
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import build_factors, grouped_returns, normalize
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_portfolio_diagnostics import score_horizon
from scripts.run_pivot_slow_and_cost import DIRECTIONS, LABELS


def summarize(frame, column, period):
    rows = []
    length = len(frame)
    if length < 20:
        indexes = None
    else:
        starts = np.random.default_rng(42).integers(0, length, size=(2000, (length + 9) // 10, 1))
        indexes = ((starts + np.arange(10)) % length).reshape(2000, -1)[:, :length]
    for state, group in frame.groupby(column, sort=True):
        values = group.gap.to_numpy()
        n = len(values)
        interval = [None, None]
        if n >= 20 and indexes is not None:
            masked_gaps = frame.gap.where(frame[column].eq(state)).to_numpy()[indexes]
            count = np.isfinite(masked_gaps).sum(axis=1)
            draws = np.nansum(masked_gaps[count > 0], axis=1) / count[count > 0]
            interval = np.quantile(draws, [.025, .975]).tolist()
        rows.append({"period": period, "dimension": column, "state": state, "days": n,
                     "q1_minus_rest": float(values.mean()), "ci_low": interval[0], "ci_high": interval[1]})
    return rows


def daily_gaps(scores):
    groups = grouped_returns(scores, "score", "return_5").pivot(index="date", columns="group", values="return_5")
    valid = groups.reindex(columns=[1, 2, 3, 4, 5]).dropna()
    return (valid[1] - valid[[2, 3, 4, 5]].mean(axis=1)).rename("gap")


def run(archive, holdout, index_dir, output):
    verify_inputs(archive, (DIRECTIONS, LABELS))
    sources = [holdout / "A.parquet", holdout / "A-universe.parquet", index_dir / "SSE.json",
               index_dir / "output/SSE/predictions.csv"]
    digests = {}
    for path in sources:
        with path.open("rb") as handle:
            digests[str(path)] = hashlib.file_digest(handle, "sha256").hexdigest()
    directions = json.loads((archive / DIRECTIONS).read_text())["directions"]
    fields = list(directions)
    prices = pd.read_parquet(holdout / "A.parquet")
    sessions = calendars.get_calendar(MARKET_CALENDARS["A"], start=prices.date.min(), end=prices.date.max()).sessions
    eligible = pd.read_parquet(holdout / "A-universe.parquet").query("eligible")[["date", "code"]]
    features = build_factors(prices, sessions).merge(eligible, on=["date", "code"], validate="one_to_one")
    features[fields] = normalize(features, fields)
    historical = pd.read_parquet(archive / LABELS, columns=["date", "code", *fields, "return_5"])
    historical_scores, _, _ = score_horizon(historical, fields, sessions, 5, directions)
    holdout_scores, _, _ = score_horizon(features, fields, sessions, 5, directions)
    periods = {
        "D2_historical": historical_scores[historical_scores.date.between("2024-01-01", "2025-08-22")],
        "D3_viewed_holdout": holdout_scores[holdout_scores.date.between("2025-08-25", "2026-09-24")],
    }
    close = pd.DataFrame(json.loads((index_dir / "SSE.json").read_text())["bars"]).set_index("date").close
    close.index = pd.to_datetime(close.index)
    above = close.ge(close.rolling(200).mean()).where(close.rolling(200).mean().notna())
    predictions = pd.read_csv(index_dir / "output/SSE/predictions.csv", parse_dates=["date"])
    sigma = predictions[predictions.model.eq("HAR")].set_index("date").sigma_forecast.sort_index()
    if sigma.empty or not sigma.index.is_unique:
        raise ValueError("A unique daily HAR series is required")
    median = sigma.expanding(min_periods=20).median().shift(1)
    high_vol = sigma.ge(median).where(median.notna())
    states = pd.concat({"above_sma200": above, "high_har_vol": high_vol}, axis=1)
    states["joint"] = pd.Series(np.where(states.above_sma200.eq(True), "above", "below"), index=states.index).str.cat(
        pd.Series(np.where(states.high_har_vol.eq(True), "high", "low"), index=states.index), sep="_"
    ).where(states.notna().all(axis=1))
    rows, coverage = [], {}
    for period, scores in periods.items():
        date_set = scores.date.drop_duplicates()
        settled = sessions[sessions <= date_set.max()][:-6]
        gaps = daily_gaps(scores[scores.date.isin(settled)])
        sample = gaps.to_frame().join(states)
        coverage[period] = {"observed": len(sample),
                            **{column: int(sample[column].isna().sum()) for column in states}}
        for column in states:
            rows.extend(summarize(sample, column, period))
    output.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(output / "h6-market-states.csv", index=False)
    (output / "h6-inputs.json").write_text(json.dumps({"sha256": digests, "coverage": coverage}, indent=2) + "\n")
    print(json.dumps(coverage))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--holdout", type=Path, required=True)
    parser.add_argument("--index-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if any(args.output.resolve().is_relative_to(root.resolve()) for root in (args.archive, args.holdout, args.index_dir)):
        parser.error("--output must be outside the input archives")
    run(args.archive, args.holdout, args.index_dir, args.output)


if __name__ == "__main__":
    main()
