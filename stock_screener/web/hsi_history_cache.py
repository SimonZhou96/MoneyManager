"""Maintain the closed HSI sessions required by the HAR forecast."""

import json
from fcntl import LOCK_EX, flock
from math import isfinite
from tempfile import NamedTemporaryFile
from pathlib import Path

import exchange_calendars as calendars

from .config import artifact_dir
from .index_range_shadow import PREFERRED_HISTORY


PRICE_FIELDS = ("open", "high", "low", "close")


def extend_hsi_history(recent, through):
    path = artifact_dir() / "index-history" / "HSI.json"
    if not path.is_file():
        raise ValueError("HSI history cache has not been seeded")
    with path.with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)
        cached = json.loads(path.read_text())["bars"]
        old = {row["date"]: row for row in cached}
        incoming = {row["date"]: row for row in recent if row["date"] <= through}
        overlap = sorted(old.keys() & incoming.keys())[-5:]
        if not overlap or any(
            abs(incoming[day][field] / old[day][field] - 1) >= 0.0001
            for day in overlap for field in PRICE_FIELDS
        ):
            raise ValueError("HSI sources do not reconcile")
        merged = {**incoming, **old}
        merged.update({day: row for day, row in incoming.items() if day > max(old)})
        days = sorted(day for day in merged if day <= through)[-PREFERRED_HISTORY:]
        if len(days) < PREFERRED_HISTORY or days[-1] != through:
            raise ValueError("HSI cache lacks the required closed history")
        calendar = calendars.get_calendar("XHKG")
        if list(calendar.sessions_in_range(days[0], through).strftime("%Y-%m-%d")) != days:
            raise ValueError("HSI cache has missing trading sessions")
        bars = [merged[day] for day in days]
        if any(not isfinite(row[field]) or row[field] <= 0 for row in bars for field in PRICE_FIELDS):
            raise ValueError("HSI cache contains invalid prices")
        if through > max(old):
            with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
            try:
                temporary.write_text(json.dumps({"bars": bars}, separators=(",", ":")) + "\n")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return bars
