"""Audit automatically issued HAR forecasts against later archived settlements."""

import argparse
from collections import Counter
from datetime import timezone
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.range_eval import evaluate
from scripts.build_research_panel import MARKET_CALENDARS
from web.index_range_shadow import SHADOW_VERSION

KEYS = {"A": "sse", "HK": "hsi", "US": "ndx"}


def export_reports():
    from db import MarketDatabase
    from report_store import PUBLISHED_INDEX_FORECAST
    from web.config import mysql_config_from_env

    db = MarketDatabase(mysql_config_from_env())
    try:
        with db.conn.cursor() as cursor:
            cursor.execute(
                "SELECT report_id, generated_at, content_json FROM screening_reports WHERE chain_key=%s",
                (PUBLISHED_INDEX_FORECAST,),
            )
            for identifier, issued, payload in cursor.fetchall():
                content = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
                forecast = content.get("index_forecast")
                for key in KEYS.values():
                    if forecast and identifier == f"index-range-forecast-{key}-{forecast.get('session')}":
                        yield {"market_key": key, "issued": issued.replace(tzinfo=timezone.utc).isoformat(),
                               "forecast": forecast}
    finally:
        db.close()


def pair_market(market, reports):
    reports = [item for item in reports if item["market_key"] == KEYS[market]]
    counts = Counter()
    if not reports:
        return counts, pd.DataFrame()
    dates = pd.to_datetime([item["forecast"]["session"] for item in reports])
    calendar = calendars.get_calendar(MARKET_CALENDARS[market],
                                      start=dates.min() - pd.Timedelta(days=14), end=dates.max())
    observations, ready = {}, {}
    for item in sorted(reports, key=lambda row: row["issued"]):
        forecast = item["forecast"]
        day = pd.Timestamp(forecast["session"])
        issued = pd.to_datetime(item["issued"], utc=True)
        if not calendar.is_session(day) or issued >= calendar.session_open(day):
            counts["invalid_or_late"] += 1
            continue
        counts["preopen_reports"] += 1
        shadow = forecast.get("range_shadow") or {}
        counts["shadow_" + shadow.get("status", "missing")] += 1
        if shadow.get("model") == SHADOW_VERSION and shadow.get("status") == "ready" and shadow.get("date") == forecast["session"]:
            ready.setdefault(day, forecast)
        review = forecast.get("range_shadow_review")
        if review and review.get("date") == forecast.get("base_date"):
            actual_day = pd.Timestamp(review["date"])
            if calendar.is_session(actual_day) and issued > calendar.session_close(actual_day):
                observations.setdefault(actual_day, review)
    pairs = []
    for day, forecast in sorted(ready.items()):
        previous_day = calendar.previous_session(day)
        if day not in observations or previous_day not in observations:
            counts["missing_actual_or_previous_variance"] += 1
            continue
        actual, previous = observations[day], observations[previous_day]
        shadow = forecast["range_shadow"]
        interval, baseline = shadow["interval_80"], shadow["baseline_interval_80"]
        if not (actual["actual_high"] >= actual["actual_low"] > 0 and
                previous["actual_high"] >= previous["actual_low"] > 0):
            counts["invalid_actual_prices"] += 1
            continue
        pair = {"date": day, "actual_low": actual["actual_low"], "actual_high": actual["actual_high"],
                "anchor": forecast["previous_close"], "sigma_forecast": shadow["sigma_forecast"],
                "high_q50": shadow["expected_high"], "low_q50": shadow["expected_low"],
                "baseline_high": forecast["high"], "baseline_low": forecast["low"],
                "model_interval_low": interval["low"], "model_interval_high": interval["high"],
                "baseline_interval_low": baseline["low"], "baseline_interval_high": baseline["high"]}
        for field, values in (("actual_variance", actual), ("baseline_variance", previous)):
            pair[field] = np.log(values["actual_high"] / values["actual_low"]) ** 2 / (4 * np.log(2))
        numeric = [value for key, value in pair.items() if key != "date"]
        if not np.isfinite(numeric).all() or pair["anchor"] <= 0 or pair["sigma_forecast"] <= 0:
            counts["invalid_numeric"] += 1
            continue
        pairs.append(pair)
    counts["ready_unique_days"] = len(ready)
    counts["settled_unique_days"] = len(ready.keys() & observations.keys())
    frame = pd.DataFrame(pairs).set_index("date") if pairs else pd.DataFrame()
    return counts, frame


def run(reports, output):
    output.mkdir(parents=True, exist_ok=True)
    result = {}
    for market in KEYS:
        counts, paired = pair_market(market, reports)
        paired.to_csv(output / f"{market}-pairs.csv")
        metrics = evaluate(paired) if len(paired) >= 20 else {"sessions": len(paired), "gate": "insufficient_data"}
        result[market] = {"audit": dict(counts), "metrics": metrics}
    (output / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--from-db", action="store_true")
    group.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.from_db:
        reports = list(export_reports())
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "forecasts.json").write_text(json.dumps(reports, indent=2) + "\n")
    else:
        reports = json.loads(args.input.read_text())
    print(json.dumps(run(reports, args.output)))
