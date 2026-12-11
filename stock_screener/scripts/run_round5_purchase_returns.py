"""Measure H12 announcement returns and replay funded 60-session portfolios."""

import argparse
import hashlib
import json
import re
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from scipy.stats import t as student_t

from research.event_study import WINDOWS, clustered_spread, market_adjusted_returns
from research.xsection_portfolio import FEES
from scripts.audit_round5_purchase_announcements import classify
from scripts.run_pivot_slow_and_cost import bootstrap_ir, ir

BOUNDARY = pd.Timestamp("2025-08-22")
PERIODS = {"2019_2023": ("2019-01-01", "2023-12-31"), "2024_2026": ("2024-01-01", "2026-09-24")}
HORIZON = 60


def read_events(catalog):
    batches = json.loads(catalog.read_text())
    rows = []
    for batch in batches:
        kind = batch["kind"]
        keyword = "回购" if kind == "repurchase" else "增持"
        for item in batch["items"]:
            code = item["secCode"]
            title = re.sub(r"<[^>]*>|\s+", "", item["announcementTitle"])
            category = classify(title, keyword) if keyword in title else "other"
            if not re.fullmatch(r"(?:[036]\d{5})", code) or not item.get("adjunctUrl"):
                continue
            announce = pd.Timestamp(item["announcementTime"], unit="ms", tz="UTC").tz_convert("Asia/Shanghai").date()
            rows.append((kind, code, pd.Timestamp(announce), item["announcementId"], title, category, item["adjunctUrl"]))
    announcements = pd.DataFrame(rows, columns=["kind", "code", "announce_date", "event_id", "title", "category", "path"])
    announcements = announcements.drop_duplicates(["kind", "event_id"])
    plans = announcements.loc[announcements.category.eq("plan")].copy()
    plans["is_report"] = plans.title.str.contains("报告书")
    plans = plans.sort_values(["announce_date", "code", "is_report", "event_id"])
    plans = plans.drop_duplicates(["kind", "code", "announce_date"])
    # A report which shortly follows a proposal is commonly the same scheme.
    previous = plans.groupby(["kind", "code"]).announce_date.diff().dt.days
    plans = plans.loc[~(plans.is_report & previous.le(30))].drop(columns="is_report")
    return announcements, plans, [{key: value for key, value in batch.items() if key != "items"} for batch in batches]


def load_market(original, extension):
    fields = ["date", "code", "open", "close", "volume"]
    bars = pd.read_parquet(extension / "A.parquet", columns=fields)
    universe = pd.concat([
        pd.read_parquet(original / "A-universe.parquet", columns=["date", "code", "eligible"]).query("date <= @BOUNDARY"),
        pd.read_parquet(extension / "A-universe.parquet", columns=["date", "code", "eligible"]).query("date > @BOUNDARY"),
    ], ignore_index=True)
    sessions = calendars.get_calendar("XSHG", start=bars.date.min(), end=bars.date.max()).sessions
    prices = bars.pivot(index="date", columns="code", values=["open", "close", "volume"]).reindex(sessions)
    eligibility = (universe.pivot(index="date", columns="code", values="eligible")
                   .reindex(index=sessions, columns=prices.open.columns).fillna(False).astype(bool))
    _, excess = market_adjusted_returns(bars, universe, sessions)
    opening = prices.open.where(prices.volume.gt(0) & prices.open.gt(0))
    previous = prices.close.shift()
    mark = opening.combine_first(prices.close.ffill().shift())
    active = opening.notna() & previous.gt(0)
    growth = np.array(opening.columns.str.startswith(("688", "689")))
    chinext = np.array(opening.columns.str.startswith(("300", "301")))
    wide = growth[None, :] | (np.asarray(sessions >= "2020-08-24")[:, None] & chinext[None, :])
    limits = np.where(wide, .198, .098)
    change = opening / previous - 1
    return sessions, opening, prices.close, mark, eligibility, excess, active & change.lt(limits), active & change.gt(-limits)


def calculate_cars(plans, market):
    sessions, opening, close, _, eligibility, excess, _, _ = market
    preceding = close / close.shift(20) - 1
    median = preceding.where(eligibility).median(axis=1)
    records, curves = [], []
    priced_codes = opening.columns
    drops = {"outside_market": 0, "outside_pool": 0, "incomplete_lookback": 0, "no_entry_open": 0}
    for event in plans.itertuples(index=False):
        entry = sessions.searchsorted(event.announce_date, side="right")
        prior = sessions.searchsorted(event.announce_date, side="left") - 1
        if prior < 0 or entry >= len(sessions) or event.code not in priced_codes:
            drops["outside_market"] += 1
            continue
        if not eligibility.at[sessions[prior], event.code]:
            drops["outside_pool"] += 1
            continue
        lookup = preceding.at[sessions[prior], event.code]
        if not np.isfinite(lookup) or not np.isfinite(median.iloc[prior]):
            drops["incomplete_lookback"] += 1
            continue
        low = lookup < median.iloc[prior]
        row = {**event._asdict(), "entry": sessions[entry], "group": "low" if low else "other", "quintile": 5 if low else 1}
        returns = excess[event.code].iloc[entry:entry + HORIZON]
        if not np.isfinite(opening.at[sessions[entry], event.code]):
            drops["no_entry_open"] += 1
        cumulative = returns.cumsum(skipna=False)
        for horizon in WINDOWS:
            row[f"car_{horizon}"] = float(cumulative.iloc[horizon - 1]) if len(cumulative) >= horizon else np.nan
        curves.extend((event.event_id, day, value) for day, value in enumerate(cumulative, 1) if pd.notna(value))
        records.append(row)
    return pd.DataFrame(records), pd.DataFrame(curves, columns=["event_id", "day", "car"]), drops


def clustered_mean(events, field):
    sample = events.dropna(subset=[field])
    count = len(sample)
    if not count:
        return {"events": 0, "mean": None, "t_stat": None, "ci95": None}
    values = sample[field]
    mean = float(values.mean())
    contributions = (values - mean).groupby(sample.announce_date).sum() / count
    clusters = len(contributions)
    se = float(np.sqrt(contributions.pow(2).sum() * clusters / (clusters - 1))) if clusters > 1 else 0.
    critical = float(student_t.ppf(.975, clusters - 1)) if se else 0.
    return {"events": count, "mean": mean, "t_stat": mean / se if se else None,
            "ci95": [mean - critical * se, mean + critical * se] if se else None}


def funded_portfolio(events, market, start, end):
    sessions, opening, _, mark, eligibility, _, can_buy, can_sell = market
    period = sessions.slice_indexer(start, end)
    days = sessions[period]
    open_values = opening.loc[days].to_numpy()
    marks = mark.loc[days].fillna(0.).to_numpy()
    buying = can_buy.loc[days].to_numpy()
    selling = can_sell.loc[days].to_numpy()
    allowed = eligibility.shift(fill_value=False).loc[days].to_numpy()
    plan = {day: opening.columns.get_indexer(group.code.unique()) for day, group in events.groupby("entry")}
    buy_fee, sell_fee = FEES["A"]
    cash = np.full((2, HORIZON), 1 / HORIZON)
    units = np.zeros((2, HORIZON, len(opening.columns)))
    maturity = np.full(HORIZON, np.iinfo(np.int64).max)
    nav, costs, entry_count, entry_names = [], np.zeros(2), 0, 0
    for offset, day in enumerate(days):
        quote = open_values[offset]
        for sleeve in np.flatnonzero(maturity <= offset):
            sold = units[:, sleeve, selling[offset]] * quote[selling[offset]]
            proceeds = sold.sum(axis=1)
            cash[:, sleeve] += proceeds * (1 - sell_fee)
            costs += proceeds * sell_fee
            units[:, sleeve, selling[offset]] = 0.
            if not units[:, sleeve, :].any():
                maturity[sleeve] = np.iinfo(np.int64).max
        sleeve = offset % HORIZON
        if day in plan and not units[:, sleeve, :].any() and offset + HORIZON < len(days):
            candidates = plan[day]
            chosen = candidates[buying[offset, candidates]]
            benchmark = np.flatnonzero(allowed[offset] & buying[offset])
            if len(chosen) and len(benchmark):
                for book, names in enumerate((chosen, benchmark)):
                    invested = cash[book, sleeve] / (1 + buy_fee)
                    units[book, sleeve, names] = invested / len(names) / quote[names]
                    costs[book] += invested * buy_fee
                    cash[book, sleeve] = 0.
                maturity[sleeve] = offset + HORIZON
                entry_count += 1
                entry_names += len(chosen)
        holdings = units.sum(axis=1) @ marks[offset]
        nav.append(cash.sum(axis=1) + holdings)
    frame = pd.DataFrame(nav, index=days, columns=["strategy", "benchmark"])
    weekly = frame.groupby(days.to_period("W-FRI")).last().pct_change().dropna()
    difference = weekly.strategy - weekly.benchmark
    total = frame.iloc[-1] - 1
    drawdown = (frame / frame.cummax().clip(lower=1.) - 1).min()
    return frame, {"entry_batches": entry_count, "positions_bought": entry_names, "weekly_samples": len(weekly),
                   "strategy_return": float(total.strategy), "benchmark_return": float(total.benchmark),
                   "net_excess": float(total.strategy - total.benchmark), "net_ir": ir(difference),
                   "net_ir_ci95": bootstrap_ir([difference]), "max_drawdown": float(drawdown.strategy),
                   "benchmark_drawdown": float(drawdown.benchmark), "paid_cost_fraction_initial_nav": costs.tolist(),
                   "value_still_held_fraction_initial_nav": holdings.tolist()}


def run(catalog, original, extension, output):
    announcements, plans, coverage = read_events(catalog)
    market = load_market(original, extension)
    events, curves, drops = calculate_cars(plans, market)
    output.mkdir(parents=True, exist_ok=True)
    announcements.to_csv(output / "catalog_typed.csv", index=False)
    events.to_csv(output / "events.csv", index=False)
    summary = {"catalog": coverage, "title_categories": announcements.groupby(["kind", "category"]).size().unstack(fill_value=0).to_dict("index"),
               "candidate_plans": len(plans), "drops": drops, "periods": {}}
    grouped_rows = []
    for period, (start, end) in PERIODS.items():
        result_period = {}
        for kind in ("repurchase", "shareholder"):
            selected = events.loc[events.kind.eq(kind) & events.entry.between(start, end)].copy()
            for horizon in WINDOWS:
                boundary = market[0].searchsorted(end, side="right") - 1 - horizon
                selected.loc[selected.entry.gt(market[0][boundary]), f"car_{horizon}"] = np.nan
            perf = {}
            for group in ("all", "low", "other"):
                subset = selected if group == "all" else selected.loc[selected.group.eq(group)]
                for horizon in WINDOWS:
                    grouped_rows.append({"period": period, "kind": kind, "group": group, "horizon": horizon,
                                         **clustered_mean(subset, f"car_{horizon}")})
                if group in ("all", "low"):
                    nav, perf[group] = funded_portfolio(subset, market, start, end)
                    nav.to_csv(output / f"equity-{period}-{kind}-{group}.csv", index_label="date")
            result_period[kind] = {"portfolio": perf, "low_minus_other": {str(h): clustered_spread(selected, f"car_{h}")
                                                                         for h in WINDOWS}}
        summary["periods"][period] = result_period
    pd.DataFrame(grouped_rows).to_csv(output / "car_by_group.csv", index=False)
    curves = curves.merge(events[["event_id", "kind", "group", "entry"]], on="event_id", validate="many_to_one")
    curves.groupby(["kind", "group", "day"]).car.agg(["count", "mean"]).to_csv(output / "car_curve.csv")
    summary["input_sha256"] = {}
    for file in (catalog, original / "A-universe.parquet", extension / "A.parquet", extension / "A-universe.parquet"):
        with file.open("rb") as handle:
            summary["input_sha256"][str(file)] = hashlib.file_digest(handle, "sha256").hexdigest()
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("catalog", "original", "extension", "output"):
        parser.add_argument(f"--{field}", type=Path, required=True)
    args = parser.parse_args()
    run(args.catalog, args.original, args.extension, args.output)
