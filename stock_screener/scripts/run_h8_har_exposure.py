"""Replay the fixed H8 HAR exposure rule against the D9 index snapshots."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess

import numpy as np
import pandas as pd

from research.range_models import replay_ranges
from scripts.run_index_range_backtest import load_daily

FEES = {"SSE": .00125, "HSI": .0023, "NDX": .0005}
THRESHOLD = .10
WINDOWS = {"validation": ("2022-01-01", "2023-12-31"), "historical": ("2025-01-01", "2026-12-04")}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rebalance(equity, nav, target, fee):
    """Solve the trade needed for target exposure measured after transaction cost."""
    difference = target * nav - equity
    trade = difference / (1 + np.sign(difference) * target * fee)
    return equity + trade, abs(trade) * fee


def replay(opening, sigma, target_sigma, fee):
    signals = pd.Series(np.minimum(1, target_sigma / sigma), index=sigma.index)
    opens = opening.dropna()
    records = []
    longs = {"strategy": 0., "benchmark": 0.}
    navs = dict.fromkeys(longs, 1.)
    for date, next_date in zip(opens.index[:-1], opens.index[1:]):
        gross = opens.loc[next_date] / opens.loc[date] - 1
        gap = opening.index.get_loc(next_date) - opening.index.get_loc(date) != 1
        target = signals.get(date, np.nan)
        row = {"date": date, "exit_date": next_date, "gap": gap, "sigma_forecast": sigma.get(date, np.nan)}
        for label in longs:
            nav = navs[label]
            equity = longs[label]
            desired = target if label == "strategy" else 1.
            change = abs(desired - equity / nav) > THRESHOLD + 1e-12 if label == "strategy" else not records
            new_equity, cost = rebalance(equity, nav, desired, fee) if change else (equity, 0.)
            navs[label] = nav - cost + new_equity * gross
            longs[label] = new_equity * (1 + gross)
            row.update({
                f"{label}_exposure": new_equity / (nav - cost),
                f"{label}_return": navs[label] / nav - 1,
                f"{label}_nav": navs[label],
                f"{label}_turnover": abs(new_equity - equity) / nav,
                f"{label}_cost": cost / nav,
            })
        records.append(row)
    if not records:
        raise ValueError("At least two observed opens are required")
    return pd.DataFrame(records).set_index("date")


def risk_ratio(values, annualization, axis=0):
    deviation = np.std(values, axis=axis, ddof=1)
    return np.divide(np.mean(values, axis=axis) * np.sqrt(annualization), deviation,
                     out=np.full_like(deviation, np.nan, dtype=float), where=deviation > 0)


def paired_bootstrap(values, statistic, block, seed, draws, groups=None):
    if groups is None:
        groups = np.zeros(len(values))
    starts = np.flatnonzero(groups[:len(groups) - block + 1] == groups[block - 1:]) if len(groups) >= block else []
    if len(values) < 2 * block or len(starts) == 0:
        return None
    rng = np.random.default_rng(seed)
    start = rng.choice(starts, size=(draws, int(np.ceil(len(values) / block))))
    indices = (start[:, :, None] + np.arange(block)).reshape(draws, -1)[:, :len(values)]
    estimates = statistic(values[indices])
    valid = estimates[np.isfinite(estimates)]
    return np.quantile(valid, [.025, .975]).tolist() if len(valid) else None


def sharpe_difference(values):
    ratios = risk_ratio(values, 252, axis=-2)
    return ratios[..., 0] - ratios[..., 1]


def weekly_excess(frame):
    returns = frame[["strategy_return", "benchmark_return"]]
    weeks = returns.index.to_period("W-FRI")
    totals = (1 + returns).groupby(weeks).prod() - 1
    incomplete = set(weeks[frame.gap]) | {weeks[0], weeks[-1]}
    totals = totals.loc[~totals.index.isin(incomplete)]
    return totals.strategy_return - totals.benchmark_return


def groups_for_weekly(weekly):
    return np.r_[True, np.diff(weekly.index.asi8) != 1].cumsum() if len(weekly) else np.array([])


def weekly_results(weekly, tracking_error, groups=None):
    count = len(weekly)
    net_ir = risk_ratio(weekly.to_numpy(), 52).item() if count >= 2 else np.nan
    def annual_ir(values):
        return risk_ratio(values, 52, axis=-1)
    return {
        "weeks": count, "net_ir": float(net_ir) if np.isfinite(net_ir) else None,
        "net_ir_ci": paired_bootstrap(weekly.to_numpy(), annual_ir, 4, 42, 2000,
                                      groups_for_weekly(weekly) if groups is None else groups),
        "minimum_detectable_annual_ir_estimate": 2.802 * np.sqrt(52 / count) if count else None,
        "minimum_detectable_weekly_excess_bp_estimate": (
            2.802 * tracking_error / np.sqrt(count) * 10_000 if count and np.isfinite(tracking_error) else None
        ),
    }


def summarize(frame, weekly, tracking_error):
    paired = frame.loc[~frame.gap, ["strategy_return", "benchmark_return"]].to_numpy()
    groups = frame.gap.cumsum().loc[~frame.gap].to_numpy()
    interval = paired_bootstrap(paired, sharpe_difference, 10, 225, 4000, groups)
    ratios = risk_ratio(paired, 252)
    result = {
        "first_entry": str(frame.index[0].date()), "last_exit": str(frame.exit_date.iloc[-1].date()),
        "paired_days": len(paired), "gap_intervals": int(frame.gap.sum()),
        "missing_signal_intervals": int(frame.sigma_forecast.isna().sum()),
        "weekly": weekly_results(weekly, tracking_error),
        "annual_sharpe_difference_ci": interval,
    }
    for index, label in enumerate(("strategy", "benchmark")):
        nav = np.r_[1., frame[f"{label}_nav"]]
        result[label] = {
            "net_return": float(nav[-1] - 1),
            "annual_sharpe": float(ratios[index]) if np.isfinite(ratios[index]) else None,
            "max_drawdown": float(1 - np.min(nav / np.maximum.accumulate(nav))),
            "average_exposure": float(frame[f"{label}_exposure"].mean()),
            "trades": int(frame[f"{label}_turnover"].gt(0).sum()),
        }
    result["historical_metrics_pass"] = bool(
        interval and interval[0] > 0 and result["strategy"]["max_drawdown"] <= result["benchmark"]["max_drawdown"]
    )
    return result


def run(root, output):
    if output.resolve().is_relative_to(root.resolve()):
        raise ValueError("Use an output directory outside the frozen D9 archive")
    output.mkdir(parents=True, exist_ok=True)
    revision = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    markets = {}
    for market, fee in FEES.items():
        directory = root / "output" / market
        metrics_path, prices_path, predictions_path = directory / "metrics.json", root / f"{market}.json", directory / "predictions.csv"
        digest = sha256(prices_path)
        if digest != json.loads(metrics_path.read_text())["run"]["input_sha256"][market]:
            raise ValueError(f"{market}: OHLC checksum mismatch")
        prices, cutoff, release, source = load_daily(prices_path, market)
        valid = prices.loc[:WINDOWS["validation"][1]]
        validation = replay_ranges(valid, cutoff.loc[valid.index], release.loc[valid.index]).loc[slice(*WINDOWS["validation"])]
        calibration = validation.sigma_forecast.dropna()
        if calibration.empty or not np.isfinite(calibration).all() or not calibration.gt(0).all():
            raise ValueError(f"{market}: invalid calibration")
        target_sigma = float(calibration.median())

        forecasts = pd.read_csv(predictions_path, index_col="date", parse_dates=["date"])
        har = forecasts.loc[forecasts.model.eq("HAR")]
        if not har.index.is_unique or not har.index.is_monotonic_increasing or not har.index.isin(prices.index).all():
            raise ValueError(f"{market}: invalid forecast calendar")
        if not np.isfinite(har.sigma_forecast).all() or not har.sigma_forecast.gt(0).all():
            raise ValueError(f"{market}: invalid HAR sigma")
        if not pd.to_datetime(har.cutoff, utc=True).eq(cutoff.reindex(har.index)).all():
            raise ValueError(f"{market}: forecast cutoff differs from D9 calendar")

        inputs = {"validation": validation.sigma_forecast, "historical": har.sigma_forecast}
        frames = {label: replay(prices.open.loc[slice(*window)], inputs[label], target_sigma, fee)
                  for label, window in WINDOWS.items()}
        weekly = {label: weekly_excess(frame) for label, frame in frames.items()}
        tracking_error = weekly["validation"].std()
        summaries = {label: summarize(frame, weekly[label], tracking_error) for label, frame in frames.items()}
        combined = pd.concat(weekly.values())
        summaries["combined_weekly_diagnostic"] = weekly_results(combined, tracking_error)
        for label, frame in frames.items():
            frame.to_csv(output / f"{market}-{label}.csv")
        markets[market] = {
            "source": source, "input_sha256": {"OHLC": digest, "predictions": sha256(predictions_path)},
            "fee_each_way": fee, "target_daily_sigma": target_sigma, "validation_predictions": len(calibration),
            "historical_open_gaps": int(prices.open.loc[slice(*WINDOWS["historical"])].isna().sum()),
            "validation_weekly_tracking_error": float(tracking_error),
            "independent_acceptance": "pending_new_data", **summaries,
        }
    summary = {"status": "historical_diagnostic", "git_head": revision.stdout.strip() or None,
               "windows": WINDOWS, "trial_count_per_market": 1, "markets": markets}
    (output / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.archive, args.output)
