"""Import a daily OHLCV snapshot and build a local research universe."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import exchange_calendars as calendars
import pandas as pd

from research.panel_store import BAR_FIELDS, clean_bars, read_membership, session_dates
from research.universe import MIN_HISTORY, MIN_MEDIAN_TURNOVER, TURNOVER_WINDOW, eligibility

MARKET_CALENDARS = {"A": "XSHG", "US": "XNYS", "HK": "XHKG"}


def run(market, bars_path, universe_path, market_source, output_dir, start, membership_path=None):
    if bars_path.suffix == ".parquet":
        raw = pd.read_parquet(bars_path)
        if "code" in raw:
            raw["code"] = raw.code.astype("string")
    else:
        raw = pd.read_csv(bars_path, dtype={"code": str})
    snapshot = pd.read_csv(universe_path, dtype={"code": str})
    if not {"date", "code", *BAR_FIELDS}.issubset(raw.columns) or "code" not in snapshot:
        raise ValueError("快照缺少必填列")
    snapshot["code"] = snapshot.code.str.strip()
    if snapshot.empty or snapshot.code.isna().any() or snapshot.code.eq("").any() or not snapshot.code.is_unique:
        raise ValueError("股票池为空或代码缺失、重复")
    listing_dates = pd.to_datetime(snapshot.get("listing_date", pd.Series(pd.NaT, index=snapshot.index)),
                                   errors="coerce").dt.normalize()
    listings = pd.Series(listing_dates.array, index=snapshot.code)
    last = session_dates(raw.date).max()
    if pd.isna(last) or last < start:
        raise ValueError("行情日期范围为空")
    calendar_name = MARKET_CALENDARS[market]
    calendar_start = start - pd.DateOffset(years=2)
    bound = calendars.get_calendar(calendar_name).bound_min()
    if bound is not None:
        calendar_start = max(calendar_start, bound)
    calendar = calendars.get_calendar(calendar_name, start=calendar_start, end=last.normalize())
    sessions = calendar.sessions
    bars, quality = clean_bars(raw, sessions[sessions >= start], snapshot.code.tolist())
    if bars.empty:
        raise ValueError("没有有效日线可导入")
    membership = read_membership(membership_path, snapshot.code) if membership_path is not None else None
    pool = eligibility(bars, sessions, listings, market, membership=membership)
    inputs = {"bars": bars_path, "universe": universe_path}
    if membership_path is not None:
        inputs["membership"] = membership_path
    meta = {"market": market, "source": market_source, "from": str(bars.date.min().date()),
            "through": str(bars.date.max().date()), "current_constituents_snapshot": membership is None,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "input_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in
                             inputs.items()},
            "min_history_sessions": MIN_HISTORY, "turnover_window": TURNOVER_WINDOW,
            "turnover_floor": MIN_MEDIAN_TURNOVER[market], "calendars": MARKET_CALENDARS[market],
            "universe_reason_counts": pool.reason.value_counts().to_dict(), **quality}
    if membership is not None:
        meta["membership_codes_without_bars"] = sorted(set(membership.code) - set(bars.code))
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir) as stage:
        staged = Path(stage)
        bars.to_parquet(staged / f"{market}.parquet", index=False)
        pool.to_parquet(staged / f"{market}-universe.parquet", index=False)
        (staged / "panel_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        for name in (f"{market}.parquet", f"{market}-universe.parquet", "panel_meta.json"):
            (staged / name).replace(output_dir / name)
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--bars", type=Path, required=True, help="OHLCV CSV 或 Parquet")
    parser.add_argument("--universe", type=Path, required=True)
    parser.add_argument("--membership", type=Path)
    parser.add_argument("--source", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--start", type=pd.Timestamp, default=pd.Timestamp("2019-01-01"))
    args = parser.parse_args()
    try:
        meta = run(args.market, args.bars, args.universe, args.source, args.output_dir, args.start,
                   membership_path=args.membership)
    except (ValueError, ImportError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps({key: meta[key] for key in ("market", "accepted_rows", "universe_reason_counts")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
