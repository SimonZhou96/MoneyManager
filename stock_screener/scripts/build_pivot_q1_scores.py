"""Build an H2 full-pool score export from a point-in-time A-share panel."""

import argparse
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import build_factors, normalize
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.observe_pivot_q1 import _instant
from scripts.run_a_exclusion_diagnostic import DIRECTIONS

OHLC = ["open", "high", "low", "close"]


def build_scores(task, bars_path, archive):
    if task["market"] != "A":
        raise ValueError("H2 requires an A-share task")
    day = pd.Timestamp(task["date"])
    pool = task["eligible_codes"]
    if len(pool) < 5 or len(set(pool)) != len(pool):
        raise ValueError("Invalid eligible pool")
    calendar = calendars.get_calendar("XSHG", start=day - pd.Timedelta(days=120), end=day)
    available = _instant(task["bars_available_at"])
    if not calendar.is_session(day) or not (
        calendar.session_close(day) <= available <= _instant(task["completed_at"])
    ):
        raise ValueError("Daily bars must be available after close and by task completion")
    with bars_path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != task["bars_sha256"]:
            raise ValueError("Daily panel checksum mismatch")

    verify_inputs(archive, (DIRECTIONS,))
    directions = pd.Series(json.loads((archive / DIRECTIONS).read_text())["directions"])
    selected = directions[directions.ne(0)]
    if selected.empty:
        raise ValueError("No frozen A-share score directions")

    sessions = calendar.sessions[-61:]
    bars = pd.read_parquet(
        bars_path, columns=["date", "code", *OHLC, "volume"],
        filters=[("date", ">=", sessions[0]), ("date", "<=", day), ("code", "in", pool)],
    )
    today = bars.loc[bars.date.eq(day)]
    if (bars.duplicated(["date", "code"]).any() or set(today.code) != set(pool) or
            not np.isfinite(today[[*OHLC, "volume"]]).all().all() or
            not today[[*OHLC, "volume"]].gt(0).all().all()):
        raise ValueError("Full pool requires one valid, traded bar per security on the signal day")
    raw = build_factors(bars, sessions)
    factors = raw.loc[raw.date.eq(day)].sort_values("code")
    standardized = normalize(factors, selected.index.tolist())
    values = standardized.fillna(0).mul(selected).mean(axis=1)
    return {
        "date": task["date"], "available_at": task["bars_available_at"], "score_version": "equal-weight-v1",
        "bars_sha256": task["bars_sha256"], "rows": [
            {"code": code, "score": score} for code, score in zip(factors.code, values, strict=True)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("task", "bars", "archive", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    if (args.output.resolve() in {args.bars.resolve(), args.task.resolve()} or
            args.output.resolve().is_relative_to(args.archive.resolve())):
        parser.error("--output must be outside the input archive and distinct from the inputs")
    try:
        result = build_scores(json.loads(args.task.read_text()), args.bars, args.archive)
    except (KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
