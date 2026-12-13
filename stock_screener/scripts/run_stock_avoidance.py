"""Recompute the latest completed market month-end stock avoidance screen."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

import duckdb
import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.full_pool_snapshot import mark_abnormal_turnover
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_round5_turnover import read_h11_candidates

RESEARCH_DATA = Path(__file__).resolve().parents[1] / "data/research"
DEFAULT_DATABASE = RESEARCH_DATA / "constituents/2026-12-10-backfill/raw/ashare_pit.duckdb"
DEFAULT_SNAPSHOTS = RESEARCH_DATA / "archives/stock-avoidance/snapshots"
MARKET_CALENDARS = {"A": "XSHG", "HK": "XHKG", "US": "XNYS"}


def timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Timestamp must have a timezone offset")
    return instant


def normalize_code(market, code):
    code = code.strip().upper()
    if market == "A" and re.fullmatch(r"[0-9]{6}", code):
        return code
    if market == "HK" and re.fullmatch(r"[0-9]{1,5}(\.HK)?", code):
        return code.removesuffix(".HK").zfill(5)
    if market == "US" and re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*", code):
        return code
    raise ValueError(f"Invalid {market} security code: {code}")


def month_end(calendar, month):
    sessions = calendar.sessions[calendar.sessions.to_period("M") == month]
    if sessions.empty:
        raise ValueError(f"No trading sessions for {month}")
    return sessions[-1]


def china_coverage(db, session):
    row = db.execute("""
        SELECT COUNT(*), COUNT(DISTINCT s.security_id), COUNT(DISTINCT s.symbol),
            COUNT(DISTINCT s.exchange),
            COUNT(*) FILTER (WHERE b.tradestatus=0 OR
                (b.tradestatus=1 AND b.isST IN (0,1) AND b.volume>0 AND b.close>0
                 AND isfinite(b.close) AND b.turn>=0 AND isfinite(b.turn)))
        FROM security_master s LEFT JOIN bars b
            ON s.security_id=b.security_id AND b.trade_date=? AND b.adjustflag='3'
        WHERE s.exchange IN ('SSE','SZSE') AND s.list_date<=?
          AND (s.delist_date IS NULL OR s.delist_date>=?)
    """, [session] * 3).fetchone()
    rows, securities, symbols, exchanges, complete = row
    if exchanges != 2 or not rows == securities == symbols == complete:
        raise ValueError(f"Incomplete or duplicate Shanghai/Shenzhen coverage on {session.date()}: "
                         f"{complete} valid records, {securities} active securities")
    trading_day = db.execute("""
        SELECT is_trading_day FROM trade_calendar WHERE calendar_date=?
    """, [session]).fetchall()
    if trading_day != [(1,)]:
        raise ValueError(f"Archive trading calendar does not confirm {session.date()}")


def ranked_turnover(ratios, candidates):
    codes = list(ratios)
    ranked = sorted(codes, key=lambda code: (ratios[code], code), reverse=True)
    ranks = {code: i for i, code in enumerate(ranked, 1)}
    marks = mark_abnormal_turnover(
        {"pool_codes": codes, "top20_codes": candidates}, codes, ratios
    )
    return [
        {"code": item["code"], "ratio": ratios.get(item["code"]),
         "rank_highest_first": ranks.get(item["code"]), "abnormal_turnover": item["h11"]}
        for item in marks
    ]


def heat_codes(db, pool, signal):
    db.register("heat_pool", pool[["security_id", "code"]])
    features = db.execute("""
        WITH latest AS (
            SELECT security_id,
                CASE WHEN tradestatus=1 AND preclose>0 AND close>0 THEN close/preclose-1 END AS daily,
                CASE WHEN tradestatus=1 AND preclose>0 AND high>=low AND low>0 THEN (high-low)/preclose END AS amplitude
            FROM bars JOIN heat_pool USING (security_id)
            WHERE adjustflag='3' AND trade_date<=?
            QUALIFY row_number() OVER (PARTITION BY security_id ORDER BY trade_date DESC)<=20
        )
        SELECT security_id, stddev_samp(daily) AS volatility, avg(amplitude) AS amplitude
        FROM latest GROUP BY security_id
    """, [signal]).df()
    heat = pool.merge(features, on="security_id", validate="one_to_one")
    if len(heat) != len(pool):
        raise ValueError("Incomplete same-pool H21 features")
    heat["ratio"] = -heat.score
    heat["heat"] = heat[["ratio", "volatility", "amplitude"]].rank(pct=True).fillna(.5).mean(axis=1)
    size = len(heat) // 5
    return set(heat.sort_values(["heat", "code"]).tail(size).code)


def compute_china(database, signal, previous, candidates, report):
    report["source"] = str(database)
    if not database.is_file():
        raise ValueError(f"A-share database missing: {database}")
    # Check freshness before reading the archive in full to verify its digest.
    with duckdb.connect(str(database), read_only=True) as db:
        latest = db.execute("SELECT MAX(trade_date) FROM bars WHERE adjustflag='3'").fetchone()[0]
    report["source_through"] = latest.isoformat() if latest else None
    if latest is None or latest < signal.date():
        raise ValueError(f"A-share archive ends at {latest}; expected {signal.date()}")
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        china_coverage(db, signal)
        try:
            china_coverage(db, previous)
        except ValueError as error:
            report["h19_pending_reason"] = str(error)
        dates = [signal] if "h19_pending_reason" in report else [previous, signal]
        db.register("signals", pd.DataFrame({"date": dates}))
        pools = read_h11_candidates(db)
        current = pools.loc[pools.date.eq(signal)]
        ratios = dict(zip(current.code, -current.score, strict=True))
        rows = ranked_turnover(ratios, candidates or sorted(ratios))
        heat = heat_codes(db, current, signal)
        prior = pools.loc[pools.date.eq(previous)]
        if len(prior) >= 5:
            prior_ratios = dict(zip(prior.code, -prior.score, strict=True))
            prior_rows = ranked_turnover(prior_ratios, prior.code.tolist())
            prior_flags = {row["code"]: row["abnormal_turnover"] for row in prior_rows}
        else:
            prior_flags = {}
            report.setdefault("h19_pending_reason", "Previous month lacks an eligible pool")
    for row in rows:
        code = row["code"]
        marked = row["abnormal_turnover"]
        row.update(
            h11=marked, h21=code in heat if marked is not None else None,
            h19_new_h11=bool(marked and prior_flags.get(code) is False)
            if marked is not None and prior_flags else None,
            h2=None,
            decision="pending" if marked is None else "avoid" if marked else "not_flagged",
        )
    report.update(eligible_count=len(ratios), flagged_count=len(ratios) // 5, rows=rows,
                  h2_pending_reason="Requires a verified same-task H2 observation")


def verify_file(path, expected):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"Snapshot checksum mismatch: {path.name}")


def compute_regional(snapshot, market, calendar, signal, as_of, candidates, report):
    report["source"] = str(snapshot)
    manifest_path = snapshot / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"No {market} snapshot manifest for {signal.date()}: {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    available = timestamp(manifest["available_at"])
    source = manifest["source"]
    if (manifest["market"] != market or manifest["signal_date"] != str(signal.date())
            or not isinstance(source, str) or not source.strip()
            or not calendar.session_close(signal) <= available <= as_of):
        raise ValueError("Snapshot market, signal date, source or availability does not match the request")
    universe_path, bars_path = snapshot / "universe.csv", snapshot / "turnover.csv"
    verify_file(universe_path, manifest["universe_sha256"])
    verify_file(bars_path, manifest["turnover_sha256"])
    universe = pd.read_csv(universe_path, usecols=["code"], dtype={"code": str})
    codes = universe.code.fillna("").map(lambda code: normalize_code(market, code))
    if len(codes) < 5 or codes.duplicated().any():
        raise ValueError("Expected at least five distinct eligible securities in the snapshot")
    bars = pd.read_csv(bars_path, usecols=["date", "code", "turnover"], dtype={"code": str, "date": str})
    bars["code"] = bars.code.fillna("").map(lambda code: normalize_code(market, code))
    last = calendar.sessions.get_loc(signal)
    if last < 249:
        raise ValueError("Trading calendar does not cover 250 sessions before the signal")
    dates = calendar.sessions[last - 249:last + 1].strftime("%Y-%m-%d")
    turnover = pd.to_numeric(bars.turnover, errors="coerce")
    if (len(bars) != len(codes) * len(dates) or not bars.code.isin(codes).all()
            or not bars.date.isin(dates).all() or bars.duplicated(["code", "date"]).any()
            or not np.isfinite(turnover).all() or turnover.lt(0).any()):
        raise ValueError("Expected one finite, nonnegative turnover row per security per session")
    bars["turnover"] = turnover
    traded = bars.loc[bars.turnover.gt(0)]
    today = traded.loc[traded.date.eq(str(signal.date())), "code"]
    monthly = traded.loc[traded.date.ge(dates[-20])].groupby("code").turnover.mean()
    long = traded.groupby("code").turnover.mean()
    ratios = monthly.div(long).loc[today].to_dict()
    rows = ranked_turnover(ratios, candidates or sorted(codes))
    for row in rows:
        marked = row["abnormal_turnover"]
        row.update(h11=None, h21=None, h19_new_h11=None, h2=None,
                   decision="pending" if marked is None else "observe" if marked else "not_flagged")
    report.update(provider=source, available_at=available.isoformat(), source_through=str(signal.date()),
                  input_pool_count=len(codes), eligible_count=len(ratios),
                  flagged_count=len(ratios) // 5, rows=rows)


def run(market, codes, as_of, historical_month_end, database, snapshots):
    candidates = list(dict.fromkeys(normalize_code(market, code) for code in codes))
    report = {
        "market": market, "as_of": as_of.isoformat(), "expected_signal_date": None,
        "actual_signal_date": None, "state": "pending", "research_only": market != "A",
        "rows": [{"code": code, "decision": "pending"} for code in candidates],
    }
    try:
        calendar_name = MARKET_CALENDARS[market]
        market_tz = calendars.get_calendar(calendar_name).tz
        local_month = pd.Timestamp(as_of.astimezone(market_tz).date()).to_period("M")
        historical = (pd.Timestamp(datetime.strptime(historical_month_end, "%Y-%m-%d").date())
                      if historical_month_end else None)
        month = historical.to_period("M") if historical is not None else local_month
        calendar = calendars.get_calendar(calendar_name,
                                          start=(month - 18).start_time,
                                          end=month.end_time.normalize())
        if historical is not None:
            signal = historical
            if signal != month_end(calendar, month) or calendar.session_close(signal) > as_of:
                raise ValueError("Historical date must be a completed market month-end session")
        else:
            signal = month_end(calendar, local_month)
            if calendar.session_close(signal) > as_of:
                signal = month_end(calendar, local_month - 1)
        report["expected_signal_date"] = str(signal.date())
        if market == "A":
            previous = month_end(calendar, signal.to_period("M") - 1)
            compute_china(database, signal, previous, candidates, report)
        else:
            compute_regional(snapshots / market / str(signal.date()), market, calendar,
                             signal, as_of, candidates, report)
    except (OSError, KeyError, TypeError, ValueError, duckdb.Error) as error:
        report["pending_reason"] = str(error)
    else:
        report["actual_signal_date"] = str(signal.date())
        report["state"] = "historical" if historical_month_end else "current"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=MARKET_CALENDARS)
    parser.add_argument("--codes", nargs="+", default=[])
    parser.add_argument("--as-of", type=timestamp)
    parser.add_argument("--month-end", help="Explicit historical session in YYYY-MM-DD")
    parser.add_argument("--database", type=Path,
                        default=os.environ.get("STOCK_AVOIDANCE_A_DATABASE", DEFAULT_DATABASE))
    parser.add_argument("--snapshot-root", type=Path,
                        default=os.environ.get("STOCK_AVOIDANCE_SNAPSHOT_ROOT", DEFAULT_SNAPSHOTS))
    args = parser.parse_args()
    try:
        report = run(args.market, args.codes, args.as_of or datetime.now(timezone.utc),
                     args.month_end, args.database, args.snapshot_root)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return 2 if report["state"] == "pending" else 0


if __name__ == "__main__":
    raise SystemExit(main())
