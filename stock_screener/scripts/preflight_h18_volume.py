"""Compare a vectorized historical volume rule with the current rule helper."""

import argparse
import json
from pathlib import Path
from time import monotonic

import duckdb

from strategy import compute_daily_volume_vs_prior3_and_pct_change


def run(database):
    started = monotonic()
    with duckdb.connect(str(database), read_only=True) as db:
        data = db.sql("""
            SELECT security_id, trade_date AS date, open, high, low, close, preclose, volume, tradestatus
            FROM bars WHERE adjustflag='3' AND trade_date BETWEEN DATE '2023-12-15' AND DATE '2024-03-31'
            ORDER BY security_id, trade_date
        """).df()
    load_seconds = monotonic() - started
    series = data.groupby("security_id", sort=False)
    eligible = data.volume.gt(0) & data.tradestatus.eq(1)
    signal = eligible.copy()
    for lag in (1, 2, 3):
        prior_volume = series.volume.shift(lag)
        eligible &= prior_volume.gt(0) & series.tradestatus.shift(lag).eq(1)
        signal &= data.volume.gt(prior_volume)
    data["eligible"] = eligible
    data["signal"] = signal & eligible
    quarter = data[data.date.between("2024-01-01", "2024-03-31")]

    matches = 0
    for row in quarter[quarter.eligible].sample(120, random_state=42).itertuples():
        window = data.iloc[row.Index - 3:row.Index + 1].copy()
        if window.security_id.nunique() != 1:
            raise ValueError("Sample window overlaps securities")
        today, prior, *_ = compute_daily_volume_vs_prior3_and_pct_change(window, check_date=row.date.date())
        matches += int((today is not None and prior is not None and today > prior) == row.signal)

    return {
        "rows": len(quarter), "securities": int(quarter.security_id.nunique()),
        "sessions": int(quarter.date.nunique()), "eligible": int(quarter.eligible.sum()),
        "signals": int(quarter.signal.sum()),
        "eligible_with_positive_preclose": int((quarter.eligible & quarter.preclose.gt(0)).sum()),
        "checked": 120, "matched": matches, "load_seconds": round(load_seconds, 3),
        "elapsed_seconds": round(monotonic() - started, 3),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.database)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    if result["matched"] != result["checked"]:
        raise SystemExit("Volume rule events do not match")
