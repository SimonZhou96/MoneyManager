"""Score an archived H35 Top20 using point-in-time local data."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from scripts import run_stock_avoidance as avoidance
from strategy import calculate_rsi

ROOT = avoidance.RESEARCH_DATA / "archives/h35"
BENCHMARKS = {"A": "510300", "HK": "02800", "US": "SPY"}


def available_rows(path, market, cutoff):
    frame = pd.read_csv(path, dtype={"code": str})
    frame["code"] = frame.code.map(lambda code: avoidance.normalize_code(market, code))
    frame["available_at"] = pd.to_datetime(frame.available_at.map(avoidance.timestamp), utc=True)
    return frame.loc[frame.available_at.le(cutoff)].sort_values("available_at")


def price_scores(path, market, signal, cutoff):
    rows = available_rows(path, market, cutoff)
    rows["date"] = pd.to_datetime(rows.date, format="%Y-%m-%d")
    calendar = calendars.get_calendar(avoidance.MARKET_CALENDARS[market])
    rows = rows.loc[rows.date.le(signal) & rows.date.isin(calendar.sessions)]
    closes = rows.date.map({day: calendar.session_close(day) for day in rows.date.unique()})
    rows = rows.loc[rows.available_at.ge(closes)]
    rows = rows.loc[rows.date.le(signal)].drop_duplicates(["code", "date"], keep="last")
    result = {}
    for code, series in rows.sort_values("date").groupby("code"):
        close = pd.to_numeric(series.close, errors="coerce")
        if (len(close) >= 15 and series.date.iloc[-1] == signal
                and np.isfinite(close).all() and close.gt(0).all()):
            rsi = float(calculate_rsi(close).iloc[-1])
            if np.isfinite(rsi):
                result[code] = (int(rsi <= 30), rsi)
    return result


def fundamental_scores(path, market, signal, cutoff):
    rows = available_rows(path, market, cutoff)
    rows["report_period"] = pd.to_datetime(rows.report_period, format="%Y-%m-%d")
    rows = rows.loc[rows.report_period.le(signal)].sort_values(
        ["report_period", "available_at"]
    ).drop_duplicates("code", keep="last").set_index("code")
    fields = ["net_income", "average_equity", "operating_cash_flow", "average_assets", "cash", "short_debt"]
    numbers = rows[fields].apply(pd.to_numeric, errors="coerce")
    valid = (rows.financial.astype(str).str.lower().eq("false") & rows.industry.notna()
             & np.isfinite(numbers).all(axis=1) & numbers.average_equity.gt(0)
             & numbers.average_assets.gt(0) & numbers.cash.ge(0) & numbers.short_debt.ge(0))
    result = {}
    for _, peers in rows.loc[valid].groupby("industry"):
        if len(peers) < 10:
            continue
        n = numbers.loc[peers.index]
        ratios = pd.DataFrame({
            "roe": n.net_income / n.average_equity,
            "cash_flow": n.operating_cash_flow / n.average_assets,
            "debt_cover": n.cash.div(n.short_debt.where(n.short_debt.gt(0))).fillna(np.inf),
        })
        ranks = (ratios.rank() - 1) / (len(peers) - 1)
        ranks.loc[n.short_debt.eq(0), "debt_cover"] = 1.0
        for code, components in ranks.iterrows():
            result[code] = {"score": float(components.mean()), "components": components.to_dict(),
                            "peer_count": len(peers), "report_period": str(peers.at[code, "report_period"].date()),
                            "available_at": peers.at[code, "available_at"].isoformat()}
    return result


def probability(row, artifact, report, cutoff):
    if any(row[key] is None for key in ("R", "F", "B")):
        return None, "missing_factors"
    if artifact is None or not artifact["passed"]:
        return None, "model_not_validated"
    if (artifact["market"] != report["market"] or artifact["strategy_version"] != report["strategy_version"]
            or avoidance.timestamp(artifact["available_at"]) > cutoff):
        return None, "model_unavailable_for_task"
    from scripts.train_h35_probability import predict, probability_bin

    estimate = float(predict(artifact["model"], [row])[0])
    support = artifact["bins"].get(str(probability_bin(estimate)))
    return (estimate, support) if support and support["passed"] else (None, "unsupported_probability_band")


def run(market, codes, cutoff, root, database, snapshots, *, factor=None):
    calendar = calendars.get_calendar(avoidance.MARKET_CALENDARS[market])
    signal = calendar.date_to_session(cutoff.astimezone(calendar.tz).date(), direction="previous")
    if calendar.session_close(signal) > cutoff:
        signal = calendar.previous_session(signal)
    day = str(signal.date())
    folder = root / market / day
    report = {"market": market, "signal_date": day, "as_of": cutoff.isoformat(),
              "benchmark": BENCHMARKS[market], "horizon_sessions": 20, "rows": []}
    if factor is not None:
        report["factor"] = factor
    errors = (OSError, ValueError, KeyError, TypeError)
    try:
        task = json.loads((folder / "task.json").read_text())
        task_time = avoidance.timestamp(task["available_at"])
        if (task["market"] != market or task["signal_date"] != day or
                not calendar.session_close(signal) <= task_time <= cutoff
                or task_time >= calendar.session_open(calendar.next_session(signal))):
            raise ValueError("candidate task cutoff or market mismatch")
        members = [avoidance.normalize_code(market, code) for code in task["codes"]]
        if not 1 <= len(members) <= 20 or len(set(members)) != len(members):
            raise ValueError("expected 1 to 20 unique candidate codes")
        ready = (avoidance.timestamp(task["risk_available_at"])
                 if factor in (None, "R") and market == "A" and task.get("risk_available_at") else None)
        if not task["task_id"] or not task["strategy_version"]:
            raise ValueError("task identifier and strategy version are required")
        report.update(task_id=task["task_id"], strategy_version=task["strategy_version"],
                      task_available_at=task_time.isoformat())
    except errors as error:
        report.update(state="pending", reason=str(error))
        return report
    score_sets = {}
    for name, loader, filename in (("F", fundamental_scores, "fundamentals.csv"),
                                   ("B", price_scores, "prices.csv")):
        if factor not in (None, name):
            continue
        try:
            score_sets[name] = loader(folder / filename, market, signal, task_time)
        except errors as error:
            score_sets[name] = {}
            report[f"{name}_reason"] = str(error)
    risk = {"rows": [], "actual_signal_date": None}
    if factor in (None, "R"):
        if market == "A" and ready is None:
            risk["pending_reason"] = "missing A-share source availability evidence for this task"
        elif market == "A" and ready > task_time:
            risk["pending_reason"] = "A-share source was not available at task time"
        else:
            risk = avoidance.run(market, members, task_time, None, database, snapshots)
            if market == "A" and risk["actual_signal_date"] and (
                task.get("risk_signal_date") != risk["actual_signal_date"]
                or ready < calendar.session_close(risk["actual_signal_date"])
            ):
                risk = {"rows": [], "actual_signal_date": None,
                        "pending_reason": "A-share source availability does not match the month-end signal"}
        report["turnover_date"] = risk["actual_signal_date"]
        report["R_reason"] = risk.get("pending_reason")
    risk_rows = {row["code"]: row for row in risk["rows"]}
    model = None
    if factor is None:
        versions = root / market / "models"
        artifacts = []
        for path in sorted(versions.glob("*.json")):
            try:
                artifact = json.loads(path.read_text())
                model_ready = avoidance.timestamp(artifact["available_at"])
                if (artifact["passed"] and artifact["market"] == market and model_ready <= task_time
                        and artifact["strategy_version"] == task["strategy_version"]):
                    artifacts.append((model_ready, path.name, artifact))
            except errors:
                continue
        model = max(artifacts, key=lambda item: item[:2]) if artifacts else None
        report["model_version"] = model[1] if model else None
    for code in codes or members:
        row = {"code": code, "R": None, "R_flag": None, "F": None, "B": None, "probability": None}
        if code not in members:
            row["probability_detail"] = "outside_candidate_task"
        else:
            ranked = risk_rows.get(code, {})
            rank = ranked.get("rank_highest_first")
            if rank is not None:
                size = risk["eligible_count"]
                row.update(R=(size - rank) / (size - 1), R_flag=int(ranked["abnormal_turnover"]),
                           turnover_ratio=ranked["ratio"])
            if code in score_sets.get("F", {}):
                detail = score_sets["F"][code]
                row.update(F=detail["score"], fundamentals=detail)
            if code in score_sets.get("B", {}):
                row["B"], row["rsi"] = score_sets["B"][code]
            if factor is None:
                row["probability"], row["probability_detail"] = probability(
                    row, model[2] if model else None, report, task_time
                )
        if factor is not None:
            fields = {"R": ("R_flag", "turnover_ratio"), "F": ("fundamentals",), "B": ("rsi",)}
            detail = {key: row[key] for key in fields[factor] if key in row}
            reason = (row.get("probability_detail") or report.get(f"{factor}_reason")
                      or "factor_unavailable") if row[factor] is None else None
            row = {"code": code, "score": row[factor], "reason": reason, **detail}
        report["rows"].append(row)
    key = "probability" if factor is None else "score"
    report["state"] = "ready" if any(row[key] is not None for row in report["rows"]) else "pending"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=BENCHMARKS, required=True)
    parser.add_argument("--codes", nargs="+", default=[])
    parser.add_argument("--as-of", type=avoidance.timestamp)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--database", type=Path, default=avoidance.DEFAULT_DATABASE)
    parser.add_argument("--snapshots", type=Path, default=avoidance.DEFAULT_SNAPSHOTS)
    args = parser.parse_args()
    codes = list(dict.fromkeys(avoidance.normalize_code(args.market, code) for code in args.codes))
    result = run(args.market, codes, args.as_of or datetime.now(timezone.utc),
                 args.root, args.database, args.snapshots)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
