"""Replay H13 original BaoStock forecast amounts against version-aware reports."""

import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.event_study import WINDOWS, clustered_spread
from scripts.audit_round5_forecast_source import bounds
from scripts.run_round5_purchase_returns import clustered_mean, funded_portfolio, load_market


def date_value(value):
    return pd.to_datetime(value, errors="coerce")


def original_events(cache, sampled, disclosures):
    history = {path.stem: json.loads(path.read_text()) for path in sorted(cache.glob("[0-9]*.json"))}
    pilot = json.loads(sampled.read_text())["requests"]
    for code, source in pilot.items():
        data = history.setdefault(code, {})
        if "forecast" not in data or data["forecast"]["error_code"] != "0":
            data["forecast"] = source
    accounting = pd.read_parquet(disclosures, columns=["code", "event_type", "period_end", "announce_date",
                                                        "profit", "provider_update"])
    for column in ("period_end", "announce_date", "provider_update"):
        accounting[column] = pd.to_datetime(accounting[column], errors="coerce")
    flashes = accounting.loc[accounting.event_type.eq("flash") & accounting.profit.notna()
                             & accounting.announce_date.eq(accounting.provider_update)]
    flash_values = flashes.groupby(["code", "period_end", "announce_date"]).profit.agg(["min", "max"])
    reports = accounting.loc[accounting.event_type.eq("report") & accounting.profit.notna()].copy()
    reports["available"] = reports[["announce_date", "provider_update"]].max(axis=1)
    records, coverage = [], Counter()
    for code, items in history.items():
        for kind in ("forecast", "flash"):
            source = items.get(kind, {})
            if source.get("error_code") != "0":
                continue
            coverage[f"successful_{kind}_codes"] += 1
            rows = source.get("rows", [])
            if not rows:
                continue
            if kind == "forecast":
                pub, stat = "profitForcastExpPubDate", "profitForcastExpStatDate"
            else:
                pub, stat = "performanceExpPubDate", "performanceExpStatDate"
            frame = pd.DataFrame(rows).sort_values(pub).drop_duplicates(stat, keep="first")
            coverage[f"candidate_{kind}"] += len(frame)
            for _, row in frame.iterrows():
                published, period = date_value(row[pub]), date_value(row[stat])
                if pd.isna(published) or pd.isna(period):
                    continue
                if kind == "forecast":
                    amount = bounds(row["profitForcastAbstract"])
                    if amount is None:
                        continue
                    profit = float(sum(amount) / 2)
                else:
                    update = date_value(row.get("performanceExpUpdateDate"))
                    if pd.notna(update) and update != published:
                        continue
                    key = (code, period, published)
                    if key not in flash_values.index:
                        continue
                    pair = flash_values.loc[key]
                    if pair['min'] != pair['max']:
                        continue
                    profit = float(pair['min'])
                records.append({"code": code, "kind": kind, "announce_date": published,
                                "period_end": period, "profit": profit,
                                "event_id": f"{kind}:{code}:{period:%Y%m%d}"})
                coverage[f"amount_{kind}"] += 1
    return pd.DataFrame(records), reports, dict(coverage)


def score_events(events, reports):
    scored = []
    reports = reports.assign(quarter=reports.period_end.dt.to_period("Q"))
    ledgers = dict(tuple(reports.groupby("code")))
    for row in events.itertuples(index=False):
        if row.code not in ledgers:
            continue
        source = ledgers[row.code]
        quarter = row.period_end.to_period("Q")
        prior_reports = source.loc[source.announce_date.le(row.announce_date) & source.quarter.eq(quarter)]
        if not prior_reports.empty:
            continue
        known = source.loc[source.available.lt(row.announce_date)].sort_values("available")
        values = known.drop_duplicates("quarter", keep="last").set_index("quarter").profit.to_dict()

        def seasonal(period, cumulative=None):
            amount = values.get(period, np.nan) if cumulative is None else cumulative
            return amount if period.quarter == 1 else amount - values.get(period - 1, np.nan)

        change = np.array([seasonal(quarter - lag) - seasonal(quarter - lag - 4) for lag in range(1, 9)])
        surprise = seasonal(quarter, row.profit) - seasonal(quarter - 4)
        if not np.isfinite(change).all() or not np.isfinite(surprise):
            continue
        scale = change.std(ddof=1)
        if scale > 0:
            scored.append({**row._asdict(), "surprise": surprise / scale})
    return pd.DataFrame(scored)


def realized_events(events, market):
    days, opening, _, _, eligible, excess, _, _ = market
    rows = []
    for event in events.itertuples(index=False):
        start = days.searchsorted(event.announce_date, side="right")
        if not 1 <= start < len(days) or event.code not in opening or not eligible.at[days[start - 1], event.code]:
            continue
        cumulative = excess[event.code].iloc[start:start + max(WINDOWS)].cumsum(skipna=False)
        observed = {f"car_{horizon}": cumulative.iloc[horizon - 1] if len(cumulative) >= horizon else np.nan
                    for horizon in WINDOWS}
        rows.append({**event._asdict(), "entry": days[start], **observed})
    return pd.DataFrame(rows)


def archived_events(path):
    data = pd.read_parquet(path)
    data = data.assign(period_end=pd.to_datetime(data.period_end), announce_date=pd.to_datetime(data.announce_date))
    reports = data.loc[data.event_type.eq("report") & data.profit.notna()].copy()
    reports["available"] = reports.announce_date
    events = data.loc[data.event_type.isin(["forecast", "flash"]) & data.announce_date.notna()].copy()
    forecast = events.event_type.eq("forecast")
    events.loc[forecast, "profit"] = (events.loc[forecast, "forecast_low"] + events.loc[forecast, "forecast_high"]) / 2
    events = events.dropna(subset=["profit", "period_end"]).sort_values("announce_date")
    events = events.drop_duplicates(["code", "event_type", "period_end"])
    events["event_id"] = events.event_type + ":" + events.code + ":" + events.period_end.dt.strftime("%Y%m%d")
    return events.rename(columns={"event_type": "kind"})[["code", "kind", "announce_date", "period_end", "profit", "event_id"]], reports


def run(cache, sampled, disclosures, original, extension, output, exploratory_archive=False):
    output.mkdir(parents=True, exist_ok=True)
    if exploratory_archive:
        events, reports = archived_events(disclosures)
        coverage = {"archived_events": len(events), "archived_reports": len(reports)}
    else:
        events, reports, coverage = original_events(cache, sampled, disclosures)
    scored = score_events(events, reports)
    market = load_market(original, extension)
    realized = realized_events(scored, market) if not scored.empty else scored
    scored.to_csv(output / "scores.csv", index=False)
    status = {"exploratory_archive": exploratory_archive, "source": coverage, "scored": len(scored),
              "events_in_research_pool": len(realized), "branches": {}}
    output_rows = []
    if not realized.empty:
        for kind, frame in realized.groupby("kind"):
            training = frame.loc[frame.entry.lt("2022-01-01")]
            cutoff = "2022-01-01"
            if len(training) < 25:
                training = frame.loc[frame.entry.between("2022-01-01", "2023-12-31")]
                cutoff = "2024-01-01"
            evaluation = frame.loc[frame.entry.ge(cutoff)].copy()
            row = {"training": len(training), "evaluation": len(evaluation), "from": cutoff}
            if len(training) >= 25 and not evaluation.empty:
                thresholds = training.surprise.quantile([.2, .4, .6, .8]).to_numpy()
                evaluation["quintile"] = np.searchsorted(thresholds, evaluation.surprise, side="right") + 1
                for group, sample in evaluation.groupby("quintile"):
                    for horizon in WINDOWS:
                        output_rows.append({"kind": kind, "quintile": int(group), "horizon": horizon,
                                            **clustered_mean(sample, f"car_{horizon}")})
                row["high_minus_low"] = {str(h): clustered_spread(evaluation, f"car_{h}") for h in WINDOWS}
                row["portfolio"] = {}
                for group in (1, 5):
                    equity, stats = funded_portfolio(evaluation.loc[evaluation.quintile.eq(group)], market, cutoff, "2026-09-24")
                    row["portfolio"][group] = stats
                    equity.to_csv(output / f"equity-{kind}-{group}.csv", index_label="date")
                evaluation.to_csv(output / f"events-{kind}.csv", index=False)
            status["branches"][kind] = row
    pd.DataFrame(output_rows).to_csv(output / "car_by_quintile.csv", index=False)
    (output / "summary.json").write_text(json.dumps(status, indent=2, allow_nan=False) + "\n")
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("cache", "sampled", "disclosures", "original", "extension", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--exploratory-archive", action="store_true")
    print(json.dumps(run(**vars(parser.parse_args()))))
