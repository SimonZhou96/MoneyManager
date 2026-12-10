"""Audit A-share quintiles from the frozen pivot model archive."""

import argparse
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import TEST_START, VALIDATION_START, grouped_returns
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_models import HORIZON, block_interval

SCORES = ("equal_weight", "ic_weighted")
INPUTS = (
    "A/model_diagnostics/feature_matrix.parquet",
    "A/model_diagnostics/summary.json",
    "A/model_diagnostics/scores.parquet",
    "A/xsection/summary.json",
    "A/xsection/quantile_returns.csv",
)


def verify_inputs(root, inputs=INPUTS, manifest="sha256.txt"):
    checksums = {
        name.removeprefix("./"): digest
        for digest, name in (line.split(maxsplit=1) for line in (root / manifest).read_text().splitlines())
    }
    for name in inputs:
        with (root / name).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != checksums[name]:
                raise ValueError(f"Archive checksum mismatch: {name}")


def audit(root):
    verify_inputs(root)
    features, model_summary, archived, baseline_summary, quantiles = (root / name for name in INPUTS)
    directions = pd.Series(json.loads(baseline_summary.read_text())["directions"])
    weights = pd.Series(json.loads(model_summary.read_text())["weights"])
    fields = directions.index.tolist()
    frame = pd.read_parquet(features, columns=["date", "code", "return_5", "relative", *fields])
    factors = frame[fields].fillna(0)
    selected = directions[directions.ne(0)]
    frame["equal_weight"] = factors[selected.index].mul(selected).mean(axis=1)
    frame["ic_weighted"] = factors[weights.index].mul(weights).sum(axis=1)
    relative = frame.return_5 - frame.groupby("date").return_5.transform("mean")
    np.testing.assert_allclose(frame.relative, relative, atol=1e-12, rtol=0)
    calendar = calendars.get_calendar(MARKET_CALENDARS["A"], start=frame.date.min(), end=frame.date.max())
    validation_days = calendar.sessions[calendar.sessions < pd.Timestamp(TEST_START)][:-HORIZON - 1]
    validation = frame.loc[frame.date.ge(VALIDATION_START) & frame.date.isin(validation_days)]
    test = frame.loc[frame.date.ge(TEST_START)]
    scores = pd.read_parquet(archived, columns=["date", "code", "return_5", *SCORES])
    pd.testing.assert_frame_equal(
        test[scores.columns].set_index(["date", "code"]).sort_index(),
        scores.set_index(["date", "code"]).sort_index(),
        check_exact=False, atol=1e-12, rtol=0,
    )
    expected = pd.read_csv(quantiles, parse_dates=["date"]).query("horizon == 5")
    actual = grouped_returns(test, "equal_weight", "return_5")
    expected["date"] = expected.date.astype(actual.date.dtype)
    pd.testing.assert_frame_equal(
        actual.rename(columns={"return_5": "forward_return"}),
        expected[["date", "group", "forward_return"]].reset_index(drop=True),
        check_exact=False, atol=1e-12, rtol=0,
    )

    rows = []
    for period, sample in (("validation", validation), ("test", test)):
        for score in SCORES:
            daily = grouped_returns(sample, score, "relative").pivot(index="date", columns="group", values="relative")
            for year, block in [("all", daily), *daily.groupby(daily.index.year)]:
                bottom_gap = block[[2, 3, 4, 5]].mean(axis=1) - block[1]
                top_gap = block[5] - block[[2, 3, 4]].mean(axis=1)
                row = {"period": period, "year": year, "score": score, "days": len(block)}
                row.update({f"Q{group}": value for group, value in block.mean().items()})
                for name, gap in (("bottom_gap", bottom_gap), ("top_gap", top_gap),
                                  ("bottom_minus_top", bottom_gap - top_gap)):
                    interval = block_interval(gap, 10)
                    row[name] = gap.mean()
                    row[f"{name}_ci_low"], row[f"{name}_ci_high"] = interval or (None, None)
                rows.append(row)
    return pd.DataFrame(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("--output must be outside the frozen archive")
    result = audit(args.archive)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(args.output, index=False)
