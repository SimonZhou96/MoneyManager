"""Archive the latest dated HKEX Southbound CCASS holdings snapshot."""

import argparse
import csv
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import exchange_calendars
import requests

URL = "https://www3.hkexnews.hk/sdw/search/mutualmarket.aspx?t=hk"
FIELDS = ("date", "code", "name", "ccass_shares", "issued_shares_pct")


def parse_snapshot(content, expected_date):
    page = BeautifulSoup(content, "html.parser")
    date_field = page.select_one("#txtShareholdingDate")
    if not date_field or date.fromisoformat(date_field["value"].replace("/", "-")) != expected_date:
        raise ValueError(f"HKEX page does not show expected holdings date {expected_date}")

    rows = []
    codes = set()
    for row in page.select("#pnlResult tbody tr"):
        cells = [cell.get_text(strip=True) for cell in row.select("td .mobile-list-body")]
        if len(cells) != 4:
            raise ValueError(f"Unexpected HKEX holding row with {len(cells)} fields")
        code, name, shares, percent = cells
        code = code.zfill(5)
        if len(code) != 5 or not code.isascii() or not code.isdigit() or code in codes:
            raise ValueError(f"Invalid or duplicate HKEX security code {code}")
        codes.add(code)
        percent = percent.removesuffix("%").replace(",", "")
        holding_pct = None if percent in ("", "-", "N/A") else Decimal(percent)
        if holding_pct is not None and not 0 <= holding_pct <= 100:
            raise ValueError(f"Invalid holding percentage for {code}")
        rows.append((expected_date.isoformat(), code, name, int(shares.replace(",", "")), holding_pct))
    if not rows:
        raise ValueError("HKEX returned no holdings")
    return rows


def archive(output):
    now = datetime.now(ZoneInfo("Asia/Hong_Kong"))
    calendar = exchange_calendars.get_calendar("XHKG")
    session = calendar.date_to_session(now.date().isoformat(), direction="previous")
    if now < calendar.session_close(session).to_pydatetime():
        session = calendar.previous_session(session)
    expected_date = session.date()
    target = output / expected_date.isoformat()
    if target.is_dir():
        return json.loads((target / "source_manifest.json").read_text())

    response = requests.get(URL, timeout=30)
    response.raise_for_status()
    rows = parse_snapshot(response.content, expected_date)
    manifest = {
        "url": response.url,
        "retrieved_at": now.isoformat(),
        "status": response.status_code,
        "holding_date": expected_date.isoformat(),
        "sha256": sha256(response.content).hexdigest(),
        "rows": len(rows),
        "missing_percentage": sum(row[-1] is None for row in rows),
    }
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as temporary:
        prepared = Path(temporary) / "snapshot"
        prepared.mkdir()
        (prepared / "source.html").write_bytes(response.content)
        with (prepared / "holdings.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(FIELDS)
            writer.writerows(rows)
        (prepared / "source_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        try:
            prepared.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            return json.loads((target / "source_manifest.json").read_text())
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(archive(parser.parse_args().output)))
