"""Convert a reviewed A-share production snapshot to H2 observation inputs."""

import argparse
from collections import Counter
from datetime import date
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from scripts.observe_pivot_q1 import _instant

PRICE_FIELDS = ["open", "high", "low", "close", "volume"]


def convert(snapshot_path, output, reviewed_sources):
    raw = snapshot_path.read_bytes()
    snapshot = json.loads(gzip.decompress(raw))
    if snapshot["version"] != 1 or snapshot["market"] != "A":
        raise ValueError("Expected a v1 A-share snapshot")
    day = pd.Timestamp(date.fromisoformat(snapshot["date"]))
    calendar = calendars.get_calendar("XSHG")
    if not calendar.is_session(day):
        raise ValueError("Snapshot date must be a trading session")

    captured = _instant(snapshot["captured_at"])
    pool = snapshot["pool_codes"]
    quotes = snapshot["quotes"]
    top = snapshot["top20_codes"]
    if len(pool) < 5 or len(set(pool)) != len(pool) or quotes.keys() != set(pool):
        raise ValueError("Snapshot requires quotes for exactly the complete pool")
    if len(top) > 20 or len(set(top)) != len(top) or not set(top) <= set(pool):
        raise ValueError("Invalid Top20 list")

    frames = []
    stamps = []
    sources = Counter()
    market_close = calendar.session_close(day)
    for code in pool:
        quote = quotes[code]
        source = quote["source"]
        stamp = _instant(quote["available_at"])
        if source not in reviewed_sources:
            raise ValueError(f"{code}: unreviewed price source {source}")
        if not market_close <= stamp <= captured or pd.Timestamp(stamp).tz_convert("Asia/Shanghai").date() != day.date():
            raise ValueError(f"{code}: quote is outside the signal-day close window")
        bars = pd.DataFrame(quote["bars"], columns=["date", *PRICE_FIELDS])
        bars["date"] = pd.to_datetime(bars["date"]).dt.normalize()
        bars[PRICE_FIELDS] = bars[PRICE_FIELDS].apply(pd.to_numeric, errors="raise")
        if (bars.date.isna().any() or bars.date.duplicated().any() or bars.date.gt(day).any()):
            raise ValueError(f"{code}: invalid, duplicated or future bar date")
        today = bars.loc[bars.date.eq(day), PRICE_FIELDS].to_numpy(dtype=float)
        if len(today) != 1 or not np.isfinite(today).all() or not (today > 0).all():
            raise ValueError(f"{code}: missing valid signal-day bar")
        frames.append(bars.assign(code=code))
        stamps.append(stamp)
        sources[source] += 1

    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        prepared = Path(temporary) / "inputs"
        prepared.mkdir()
        panel = prepared / "daily.parquet"
        pd.concat(frames, ignore_index=True).to_parquet(panel, index=False)
        with panel.open("rb") as handle:
            bars_checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        task = {
            "market": "A", "task_id": snapshot["task_id"], "date": snapshot["date"],
            "completed_at": captured.isoformat(), "eligible_codes": pool,
            "bars_available_at": max(stamps).isoformat(), "bars_sha256": bars_checksum,
            "snapshot_sha256": hashlib.sha256(raw).hexdigest(), "quote_sources": dict(sources),
            "pool_types": snapshot["pool_types"],
        }
        candidates = {"task_id": task["task_id"], "codes": top}
        for name, payload in (("task", task), ("candidates", candidates)):
            (prepared / f"{name}.json").write_text(json.dumps(payload, indent=2) + "\n")
        prepared.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviewed-source", action="append", required=True)
    args = parser.parse_args()
    convert(args.snapshot, args.output, set(args.reviewed_source))
