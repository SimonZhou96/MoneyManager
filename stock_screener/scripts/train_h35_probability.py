"""Fit and evaluate one market's H35 model from factor and execution exports."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit

from scripts.run_stock_avoidance import MARKET_CALENDARS, timestamp

PENALTIES = (.001, .01, .1, 1.0)


def design(rows, fields):
    columns = [np.ones(len(rows))]
    for field in fields:
        values = np.asarray([row[field] for row in rows], dtype=float)
        columns.append(-values if field in ("R", "R_flag") else values)
    return np.column_stack(columns)


def logistic(x, y, penalty):
    if len(np.unique(y)) != 2:
        raise ValueError("Both outcomes must be present for fitting and calibration")

    def objective(w):
        linear = x @ w
        loss = np.mean(np.logaddexp(0, linear) - y * linear) + penalty * (w[1:] @ w[1:]) / 2
        gradient = x.T @ (expit(linear) - y) / len(y)
        gradient[1:] += penalty * w[1:]
        return loss, gradient

    fit = minimize(objective, np.zeros(x.shape[1]), jac=True, method="L-BFGS-B",
                   bounds=[(None, None)] + [(0, None)] * (x.shape[1] - 1))
    if not fit.success:
        raise ValueError(f"Logistic model fit failed: {fit.message}")
    return fit.x


def predict(model, rows):
    linear = design(rows, model["fields"]) @ model["weights"]
    intercept, slope = model["calibration"]
    return expit(intercept + slope * linear)


def fit_model(train, calibration, fields, penalty):
    weights = logistic(design(train, fields), outcomes(train), penalty)
    logits = design(calibration, fields) @ weights
    scaling = logistic(np.column_stack([np.ones(len(logits)), logits]), outcomes(calibration), 1e-5)
    return {"fields": fields, "weights": weights.tolist(), "calibration": scaling.tolist(),
            "penalty": penalty}


def outcomes(rows):
    return np.asarray([row["outcome"] for row in rows])


def select(train, families):
    days = sorted({row["date"] for row in train})
    folds = np.array_split(days, 4)
    if any(len(fold) == 0 for fold in folds):
        raise ValueError("Insufficient training dates")
    losses = {}
    for fields in families:
        for penalty in PENALTIES:
            errors = []
            for validation in folds[1:]:
                start = validation[0]
                validation_days = set(validation)
                past = [row for row in train if row["settled"] < start]
                check = [row for row in train if row["date"] in validation_days]
                if len({row["outcome"] for row in past}) < 2:
                    continue
                weights = logistic(design(past, fields), outcomes(past), penalty)
                errors.extend((expit(design(check, fields) @ weights) - outcomes(check)) ** 2)
            if errors:
                losses[(fields, penalty)] = float(np.mean(errors))
    if not losses:
        raise ValueError("No usable rolling training folds")
    return min(losses, key=losses.get)


def probability_bin(probability):
    return min(100, int(np.floor(probability * 10 + .5)) * 10)


def interval(days, dates, values):
    totals = np.zeros(len(days))
    counts = np.zeros(len(days))
    indices = days.get_indexer(dates)
    np.add.at(totals, indices, values)
    np.add.at(counts, indices, 1)
    width = 20
    if sum(counts[i:i + width].sum() > 0 for i in range(0, len(days), width)) < 4:
        return None
    starts = np.random.default_rng(42).integers(0, len(days) - width + 1,
                                               size=(2000, int(np.ceil(len(days) / width))))
    draws = (starts[:, :, None] + np.arange(width)).reshape(2000, -1)[:, :len(days)]
    numerator, denominator = totals[draws].sum(axis=1), counts[draws].sum(axis=1)
    valid = denominator > 0
    if valid.sum() < 1900:
        return None
    return np.quantile(numerator[valid] / denominator[valid], [.025, .975]).tolist()


def prepare(reports, execution, config, calendar):
    trades = {}
    for trade in execution:
        key = (trade["task_id"], trade["code"])
        if key in trades:
            raise ValueError(f"Duplicate execution row: {key}")
        if trade["status"] not in ("settled", "unfilled", "unsettled"):
            raise ValueError(f"Unknown execution status: {trade['status']}")
        trades[key] = trade
    rows, counts, seen = [], {}, set()
    for report in reports:
        if report["market"] != config["market"] or report["strategy_version"] != config["strategy_version"]:
            raise ValueError("Mixed market or strategy version")
        day = pd.Timestamp(report["signal_date"])
        cutoff = timestamp(report["task_available_at"])
        if not calendar.session_close(day) <= cutoff < calendar.session_open(calendar.next_session(day)):
            raise ValueError("Task must be available between signal close and next open")
        for factors in report["rows"]:
            key = (report["task_id"], factors["code"])
            if key in seen:
                raise ValueError(f"Duplicate factor row: {key}")
            seen.add(key)
            trade = trades.get(key)
            status = trade["status"] if trade else "missing_execution"
            if status == "settled":
                if trade.get("benchmark") != report["benchmark"]:
                    raise ValueError("Benchmark mismatch")
                entry, exit_day = (pd.Timestamp(trade[key]) for key in ("entry_date", "exit_date"))
                settled = timestamp(trade["settled_at"])
                if (entry != calendar.next_session(day)
                        or exit_day < calendar.session_offset(entry, 20)
                        or settled < calendar.session_open(exit_day)):
                    raise ValueError("Execution dates violate the H35 holding rules")
                net, benchmark = trade["net_return"], trade["benchmark_return"]
                if not np.isfinite([net, benchmark]).all():
                    raise ValueError("Non-finite execution returns")
                values = [factors[k] for k in ("R", "R_flag", "F", "B")]
                if not all(value is not None and 0 <= value <= 1 for value in values):
                    status = "missing_factors"
                else:
                    rows.append({**factors, "date": day, "settled": pd.Timestamp(settled).tz_convert(
                        calendar.tz).tz_localize(None), "outcome": int(net > 0 and net > benchmark)})
            counts[status] = counts.get(status, 0) + 1
    return rows, counts


def train(reports, executions, config, now, locked=None, freeze_only=False):
    if config["sample_type"] not in ("independent_forward", "historical_diagnostic"):
        raise ValueError("Unknown sample type")
    calendar = calendars.get_calendar(MARKET_CALENDARS[config["market"]])
    split, holdout, end = (pd.Timestamp(config[key]) for key in
                           ("calibration_start", "holdout_start", "holdout_end"))
    frozen = timestamp(config["frozen_at"])
    local_freeze = pd.Timestamp(frozen).tz_convert(calendar.tz).tz_localize(None)
    local_now = pd.Timestamp(now).tz_convert(calendar.tz).tz_localize(None)
    if not split < local_freeze < holdout <= end or (not freeze_only and end >= local_now):
        raise ValueError("Expected chronological calibration, freeze and holdout dates")
    rows, coverage = prepare(reports, executions, config, calendar)
    training_cutoff = min(local_freeze, local_now)
    training = [r for r in rows if r["date"] < split and r["settled"] < split]
    calibration = [r for r in rows if split <= r["date"] and r["settled"] <= training_cutoff]
    test = [r for r in rows if holdout <= r["date"] <= end and r["settled"] <= local_now]
    if not training or not calibration:
        raise ValueError("Mature training and calibration rows are required")
    if not freeze_only and any(r["settled"] > local_now for r in rows if holdout <= r["date"] <= end):
        raise ValueError("Holdout contains labels unavailable at the evaluation cutoff")
    if freeze_only or config["sample_type"] == "historical_diagnostic":
        families = (("R",), ("R_flag",))
        models = [fit_model(training, calibration, *select(training, family)) for family in (
            families, tuple(f + ("F",) for f in families), tuple(f + ("F", "B") for f in families)
        )]
        baseline = float(outcomes(training).mean())
        if freeze_only:
            if now > frozen or config["sample_type"] != "independent_forward":
                raise ValueError("Freeze the independent models by the declared freeze time")
            return {"config": config, "locked_at": now.isoformat(), "models": models,
                    "baseline": baseline, "train_n": len(training), "calibration_n": len(calibration)}
    else:
        if (locked is None or locked["config"] != config
                or timestamp(locked["locked_at"]) > frozen):
            raise ValueError("A matching model bundle locked before holdout is required")
        models, baseline = locked["models"], locked["baseline"]
    if not test:
        raise ValueError("Mature holdout rows are required")
    y = outcomes(test)
    dates = pd.DatetimeIndex([r["date"] for r in test])
    days = calendar.sessions_in_range(holdout, end)
    predictions = [np.full(len(y), baseline)] + [predict(m, test) for m in models]
    losses = [(p - y) ** 2 for p in predictions]
    differences = [interval(days, dates, losses[-1] - baseline) for baseline in losses[:2]]
    bins = {}
    assigned = np.array([probability_bin(p) for p in predictions[-1]])
    for bucket in sorted(set(assigned)):
        mask = assigned == bucket
        actual, estimated = float(y[mask].mean()), float(predictions[-1][mask].mean())
        bounds = interval(days, dates[mask], y[mask])
        bins[str(bucket)] = {"n": int(mask.sum()), "actual": actual, "predicted": estimated, "interval": bounds,
                             "passed": bool(bounds and (bounds[1] - bounds[0]) / 2 <= .10
                                            and abs(actual - estimated) <= .05)}
    passed = (config["sample_type"] == "independent_forward"
              and all(bounds and bounds[1] < 0 for bounds in differences)
              and any(bucket["passed"] for bucket in bins.values()))
    yearly = {}
    for year in sorted(set(dates.year)):
        mask = dates.year == year
        yearly[str(year)] = {"n": int(mask.sum()), "signal_days": int(dates[mask].nunique()),
                             "actual": float(y[mask].mean()), "predicted": float(predictions[-1][mask].mean()),
                             "brier": float(losses[-1][mask].mean())}
    return {"market": config["market"], "strategy_version": config["strategy_version"],
            "available_at": now.isoformat(), "config": config, "passed": passed, "model": models[-1],
            "train_n": len(training), "calibration_n": len(calibration), "holdout_n": len(test),
            "coverage": coverage, "bins": bins, "yearly": yearly,
            "brier": dict(zip(("historical_rate", "R", "R_F", "R_F_B"),
                              (float(loss.mean()) for loss in losses), strict=True)),
            "brier_difference_intervals": dict(zip(("historical_rate", "R"), differences, strict=True))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("reports", "executions", "config", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--freeze-only", action="store_true")
    mode.add_argument("--locked-model", type=Path)
    args = parser.parse_args()
    inputs = {name: getattr(args, name).read_bytes() for name in ("reports", "executions", "config")}
    lock_bytes = args.locked_model.read_bytes() if args.locked_model else None
    result = train(*(json.loads(data) for data in inputs.values()), datetime.now(timezone.utc),
                   locked=json.loads(lock_bytes) if lock_bytes else None, freeze_only=args.freeze_only)
    if lock_bytes:
        inputs["locked_model"] = lock_bytes
    result["input_sha256"] = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    with args.output.open("x") as output:
        json.dump(result, output, indent=2, allow_nan=False)
        output.write("\n")


if __name__ == "__main__":
    main()
