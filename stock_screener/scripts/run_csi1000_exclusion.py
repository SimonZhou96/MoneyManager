"""Run the fixed CSI 1000 exclusion diagnostic from month-lagged snapshots."""

import argparse
import hashlib
import json
from pathlib import Path

import duckdb
import exchange_calendars as calendars
import pandas as pd

from research.xsection import build_factors, normalize
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.build_research_panel import MARKET_CALENDARS, run as build_panel
from scripts.prepare_pivot_replay import FIELDS, START, adjusted_a
from scripts.run_a_exclusion_diagnostic import DIRECTIONS, replay_period
from scripts.run_a_exclusion_holdout import FIRST, LAST
from scripts.run_pivot_portfolio_diagnostics import score_horizon

FEES = (.00175, .00225)
MONTHS = pd.period_range("2025-07", "2026-08", freq="M")


def read_snapshots(monthly, sessions):
    tables, checksums = [], {}
    for month in MONTHS:
        path = monthly / f"{month}.csv"
        checksums[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        symbols = pd.read_csv(path)["Symbol"]
        codes = symbols.str.extract(r"^([0-9]{6})\.(?:SH|SS|SZ|BJ)$", expand=False)
        if len(codes) != 1000 or codes.isna().any() or not codes.is_unique:
            raise ValueError(f"{month}: expected 1,000 unique mainland codes")
        start = sessions[sessions.searchsorted((month + 1).start_time)]
        tables.append(pd.DataFrame({"code": codes, "index_code": "000852", "effective_from": start,
                                    "effective_to": (month + 2).start_time, "snapshot_month": str(month)}))
    return pd.concat(tables, ignore_index=True), checksums


def apply_june_notice(membership, notice):
    changes = pd.read_csv(notice, dtype=str)
    removed, added = set(changes.removed), set(changes.added)
    if len(changes) != 100 or len(removed) != 100 or len(added) != 100 or removed & added:
        raise ValueError("June notice must contain 100 distinct additions and removals")
    effective = pd.Timestamp("2026-06-15")
    before = membership.loc[membership.effective_from.lt(effective)].copy()
    before["effective_to"] = before.effective_to.clip(upper=effective)
    after = membership.loc[membership.effective_to.gt(effective)].copy()
    after["effective_from"] = after.effective_from.clip(lower=effective)
    blocks = [before]
    for _, rows in after.groupby("effective_from"):
        if not removed <= set(rows.code) or added & set(rows.code):
            raise ValueError("June notice conflicts with a post-June monthly snapshot")
        incoming = pd.DataFrame({"code": sorted(added), "index_code": "000852",
                                 "effective_from": rows.effective_from.iat[0],
                                 "effective_to": rows.effective_to.iat[0],
                                 "snapshot_month": rows.snapshot_month.iat[0]})
        blocks.extend((rows.loc[~rows.code.isin(removed)], incoming))
    return pd.concat(blocks, ignore_index=True)


def extract(database, codes):
    with duckdb.connect(str(database), read_only=True) as db:
        db.register("codes", codes.to_frame("symbol"))
        securities = db.sql("select * from security_master join codes using (symbol)").df()
        if not securities.symbol.is_unique or set(securities.symbol) != set(codes):
            raise ValueError("Snapshot securities are missing from the master or have ambiguous identities")
        db.register("target", securities[["security_id", "symbol", "list_date", "delist_date"]])
        quotes = db.sql("""
            select b.trade_date as date, t.symbol as code, b.open, b.high, b.low, b.close,
                   b.close as as_traded_close, b.volume, b.amount as turnover, b.tradestatus
            from bars b join target t using (security_id)
            where b.trade_date between date '2018-01-01' and date '2026-09-24'
              and b.adjustflag = '3'
              and (t.list_date is null or b.trade_date >= t.list_date)
              and (t.delist_date is null or b.trade_date <= t.delist_date)
        """).df()
        factors = db.sql("""
            select t.symbol as code, f.ex_date, f.back_factor
            from adj_factors f join target t using (security_id)
            where f.ex_date <= date '2026-09-24'
        """).df()
    if quotes.duplicated(["date", "code"]).any() or quotes.date.max() != LAST:
        raise ValueError("BaoStock bars have duplicate keys or lack the fixed end date")
    quotes[["volume", "turnover"]] = quotes[["volume", "turnover"]].astype("float64")
    return quotes, factors, securities


def run(archive, monthly, database, output, june_notice=None):
    verify_inputs(archive, (DIRECTIONS,))
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    calendar = calendars.get_calendar(MARKET_CALENDARS["A"], start=START, end=LAST)
    sessions = calendar.sessions
    dates = sessions[sessions >= FIRST]
    membership, digests = read_snapshots(monthly, sessions)
    if june_notice is not None:
        membership = apply_june_notice(membership, june_notice)
    quotes, factors, securities = extract(database, membership.code.drop_duplicates())
    member_days = pd.concat([
        snapshot[["code"]].merge(pd.DataFrame({"date": dates[(dates >= start) & (dates < end)]}), how="cross")
        for (start, end), snapshot in membership.groupby(["effective_from", "effective_to"])
    ], ignore_index=True)
    if not member_days.groupby("date").size().reindex(dates).eq(1000).all():
        raise ValueError("Snapshot proxy must cover every holdout session with 1,000 codes")
    coverage = member_days.merge(quotes[["date", "code", "tradestatus", "volume"]],
                                 on=["date", "code"], how="left", validate="one_to_one")
    missing = coverage.loc[~(coverage.tradestatus.eq(0) | coverage.volume.gt(0))]
    delisted = securities.loc[pd.to_datetime(securities.delist_date).between(FIRST, LAST)]

    output.mkdir(parents=True, exist_ok=True)
    missing.to_csv(output / "unexplained-member-days.csv", index=False)
    membership.to_csv(output / "membership.csv", index=False)
    securities.rename(columns={"symbol": "code", "list_date": "listing_date"}).to_csv(output / "universe.csv", index=False)
    factors.to_parquet(output / "baostock_adjustment_factors.parquet", index=False)
    bars = adjusted_a(quotes.loc[quotes.tradestatus.eq(1)], output, LAST)
    bars[FIELDS].to_parquet(output / "adjusted-bars.parquet", index=False)
    panel = output / "panel"
    build_panel("A", output / "adjusted-bars.parquet", output / "universe.csv", "csi1000_monthly_proxy",
                panel, START, membership_path=output / "membership.csv")
    prices = pd.read_parquet(panel / "A.parquet")
    pool = pd.read_parquet(panel / "A-universe.parquet").query("eligible")[["date", "code"]]
    features = build_factors(prices, sessions).merge(pool, on=["date", "code"], validate="one_to_one")
    directions = json.loads((archive / DIRECTIONS).read_text())["directions"]
    fields = list(directions)
    features[fields] = normalize(features, fields)
    scored, _, _ = score_horizon(features, fields, sessions, 5, directions)
    metrics, equity = replay_period(prices, scored, dates, "CSI 1000", fees=FEES)
    equity.to_csv(output / "holdout-equity.csv")
    return {
        "status": "monthly_membership_diagnostic",
        "window": [str(FIRST.date()), str(LAST.date())],
        "june_notice_sha256": hashlib.sha256(june_notice.read_bytes()).hexdigest() if june_notice else None,
        "buy_fee": FEES[0],
        "sell_fee": FEES[1],
        "snapshot_sha256": digests,
        "distinct_codes": int(membership.code.nunique()),
        "member_days": len(member_days),
        "suspended_member_days": int(coverage.tradestatus.eq(0).sum()),
        "unexplained_member_days": len(missing),
        "delisted_snapshot_codes": sorted(delisted.symbol.tolist()),
        "metrics": metrics,
        "meets_return_thresholds": metrics["net_ir"] is not None and
        metrics["net_ir"] >= .5 and metrics["cumulative_net_excess"] > 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--monthly", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--june-notice", type=Path)
    args = parser.parse_args()
    if any(args.output.resolve().is_relative_to(root.resolve()) for root in (args.archive, args.monthly)):
        parser.error("--output must be outside the input archives")
    result = run(args.archive, args.monthly, args.database, args.output, args.june_notice)
    payload = json.dumps(result, indent=2, allow_nan=False)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)
