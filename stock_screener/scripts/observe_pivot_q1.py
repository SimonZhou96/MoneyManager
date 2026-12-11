"""Annotate an archived Top20 from a complete contemporaneous full-pool score snapshot."""

import argparse
from datetime import date, datetime
import hashlib
import json
from math import isfinite
from pathlib import Path


def _instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Timestamps must include a UTC offset")
    return stamp


def observe(task, scores, candidates):
    day = date.fromisoformat(task["date"])
    if task["market"] != "A" or day.isoformat() != scores["date"] or task["task_id"] != candidates["task_id"]:
        raise ValueError("Task, market or snapshot date mismatch")
    if _instant(scores["available_at"]) > _instant(task["completed_at"]):
        raise ValueError("Score snapshot became available after screening")
    if scores["score_version"] != "equal-weight-v1":
        raise ValueError("Unexpected score version")
    pool = task["eligible_codes"]
    values = {item["code"]: item["score"] for item in scores["rows"]}
    top = candidates["codes"][:20]
    if (len(pool) < 5 or len(set(pool)) != len(pool) or
            len(values) != len(scores["rows"]) or values.keys() != set(pool) or
            any(isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
                for value in values.values())):
        raise ValueError("Expected a complete, finite score for every eligible security")
    if len(top) != len(set(top)) or not set(top) <= values.keys():
        raise ValueError("Top20 contains duplicate or ineligible securities")
    ranked = sorted(pool, key=lambda code: (values[code], code))
    buckets = {code: 1 + rank * 5 // len(ranked) for rank, code in enumerate(ranked)}
    return {
        "task_id": task["task_id"], "market": "A", "date": task["date"],
        "completed_at": task["completed_at"], "available_at": scores["available_at"],
        "score_version": scores["score_version"], "eligible_count": len(ranked),
        "top20": [{"code": code, "score": values[code], "quintile": buckets[code], "q1": buckets[code] == 1}
                  for code in top],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("task", "scores", "candidates", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    inputs = {name: getattr(args, name).read_bytes() for name in ("task", "scores", "candidates")}
    if args.output.resolve() in {getattr(args, name).resolve() for name in inputs}:
        parser.error("--output must be separate from all inputs")
    try:
        result = observe(**{name: json.loads(payload) for name, payload in inputs.items()})
    except (KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    result["inputs_sha256"] = {name: hashlib.sha256(payload).hexdigest() for name, payload in inputs.items()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
