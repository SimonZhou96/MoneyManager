"""Collect new H17 announcement candidates after the frozen research cutoff."""

import argparse
from datetime import date, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from scripts.fetch_round5_purchase_history import read_year
from scripts.run_round5_purchase_returns import read_events

FIRST_DAY = date(2026, 12, 12)


def run(as_of, output):
    current_day = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if as_of > current_day:
        raise ValueError("Cannot collect announcements for a future local date")
    output.mkdir(parents=True, exist_ok=True)
    # Use a separate archive for each cutoff so cached queries keep their window.
    archive = output / "cutoffs" / as_of.isoformat()
    archive.mkdir(parents=True, exist_ok=True)
    data = []
    if as_of >= FIRST_DAY:
        for year in range(FIRST_DAY.year, as_of.year+1):
            start = max(FIRST_DAY, date(year, 1, 1))
            end = min(as_of, date(year, 12, 31))
            data.append(read_year((archive, "shareholder", start.isoformat(), end.isoformat())))
    result = {"first_day": FIRST_DAY.isoformat(), "as_of": as_of.isoformat(),
              "status": "collecting" if as_of >= FIRST_DAY else "before_window",
              "candidate_announcements": 0, "confirmed_events": 0,
              "mature_60_day_returns": 0, "eligible_target_per_group": 200}
    with TemporaryDirectory(dir=archive) as temporary:
        prepared = Path(temporary)
        catalog = prepared / "catalog.json"
        catalog.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if data:
            _, candidates, _ = read_events(catalog)
            candidates.to_csv(prepared / "title-candidates.csv", index=False)
            result["candidate_announcements"] = len(candidates)
        (prepared / "status.json").write_text(json.dumps(result, indent=2) + "\n")
        for source in prepared.iterdir():
            source.replace(archive / source.name)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(**vars(args))))
