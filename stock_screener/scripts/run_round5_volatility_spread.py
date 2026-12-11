"""Describe fixed H15 volatility-spread groups on matching market data."""

import argparse
import hashlib
import json
from pathlib import Path

import duckdb
import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.range_models import FLOOR, monthly_forecast
from scripts.run_index_range_backtest import load_daily

CALIBRATION_END = "2021-12-31"
EVAL_START = "2022-01-01"
HORIZONS = (5, 20)


def spread_intervals(frame, columns):
    groups = frame.group.to_numpy()
    values = frame[columns].to_numpy()
    count = len(frame)
    block = 20
    anchors = np.random.default_rng(42).integers(0, count, size=(2000, (count + block - 1) // block))
    positions = ((anchors[:, :, None] + np.arange(block)) % count).reshape(len(anchors), -1)[:, :count]
    differences = []
    for index in positions:
        sample = groups[index]
        if (sample == 1).any() and (sample == 5).any():
            differences.append(values[index[sample == 5]].mean(axis=0) - values[index[sample == 1]].mean(axis=0))
    return np.quantile(differences, [.025, .975], axis=0).T.tolist()


def load_etf(database):
    with duckdb.connect(str(database), read_only=True) as db:
        close = db.sql("""
            SELECT trade_date, close FROM etf_daily WHERE symbol='510050' ORDER BY trade_date
        """).df().set_index("trade_date").close
    close.index = pd.DatetimeIndex(close.index)
    schedule = calendars.get_calendar("XSHG", start=close.index.min(), end=close.index.max()).schedule
    return close.reindex(schedule.index), schedule.open - pd.Timedelta(minutes=10), schedule.close


def load_implied(path, date_column, value_column):
    series = pd.read_csv(path, index_col=date_column, parse_dates=[date_column])[value_column].sort_index()
    if not series.index.is_unique or not series.dropna().gt(0).all():
        raise ValueError(f"Invalid implied volatility file: {path}")
    return series / 100


def evaluate(close, cutoff, release, implied):
    if not close.index.is_unique or not close.dropna().gt(0).all():
        raise ValueError("Invalid underlying prices")
    squared = np.log(close).diff().pow(2)
    features = pd.DataFrame({window: np.log(squared.rolling(window).mean().shift().clip(lower=FLOOR))
                             for window in (1, 5, 22)})
    future_variance = {horizon: squared.rolling(horizon).mean().shift(1 - horizon) for horizon in HORIZONS}
    annual = monthly_forecast(features, future_variance[20], cutoff, release.shift(-19)) * np.sqrt(252)
    frame = pd.DataFrame({"implied_annual": implied.reindex(close.index).shift(), "har_annual": annual})
    frame["spread"] = frame.implied_annual - frame.har_annual
    calibration = frame.spread.loc["2015-01-01":CALIBRATION_END].dropna()
    if len(calibration) < 5:
        raise ValueError("Insufficient calibration days")
    quantiles = calibration.quantile([.2, .4, .6, .8]).tolist()
    sample = frame.loc[EVAL_START:].dropna().copy()
    sample["group"] = pd.cut(sample.spread, [-np.inf, *quantiles, np.inf], labels=range(1, 6))
    intervals, details = {}, []
    for horizon in HORIZONS:
        rv = future_variance[horizon].mul(252).pow(.5)
        realized_return = (close.shift(1 - horizon) / close.shift() - 1).where(rv.notna())
        sample[f"realized_vol_{horizon}d"] = rv
        sample[f"price_return_{horizon}d"] = realized_return
        eligible = sample.dropna(subset=[f"realized_vol_{horizon}d", f"price_return_{horizon}d"])
        grouped = eligible.groupby("group", observed=False).agg(
            days=("spread", "size"), spread=("spread", "mean"),
            realized_vol=(f"realized_vol_{horizon}d", "mean"),
            price_return=(f"price_return_{horizon}d", "mean"))
        details.append(grouped.assign(horizon=horizon).reset_index())
        intervals[horizon] = {"days": len(eligible), "through": eligible.index.max().strftime("%Y-%m-%d"),
                              "top_minus_bottom": (grouped.loc[5] - grouped.loc[1]).drop("days").to_dict(),
                              "ci95": dict(zip(("realized_vol", "price_return"), spread_intervals(
                                  eligible, [f"realized_vol_{horizon}d", f"price_return_{horizon}d"]), strict=True))}
    result = {"calibration_days": len(calibration), "calibration_from": calibration.index.min().strftime("%Y-%m-%d"),
              "cutoffs_annual": quantiles, "evaluation_from": sample.index.min().strftime("%Y-%m-%d"),
              "paired_spread_days": len(sample), "implied_annual_mean": float(sample.implied_annual.mean()),
              "har_annual_mean": float(sample.har_annual.mean()), "spread_annual_mean": float(sample.spread.mean()),
              "horizons": intervals}
    return sample, pd.concat(details, ignore_index=True), result


def run(daily, database, output):
    specs = {"A": (output / "ivix.csv", "DateTime", "value", database),
             "HK": (output / "VHSI.csv", "Date", "Close", daily / "HSI.json"),
             "US": (output / "VXN_History.csv", "DATE", "CLOSE", daily / "NDX.json")}
    report, spreads, groups = {}, [], []
    for market, (path, date, value, underlying) in specs.items():
        if not path.is_file():
            report[market] = {"status": "missing_implied_series", "paired_spread_days": 0}
            continue
        if market == "A":
            close, cutoff, release = load_etf(underlying)
        else:
            bars, cutoff, release, _ = load_daily(underlying, {"HK": "HSI", "US": "NDX"}[market])
            close = bars.close
        sample, grouped, summary = evaluate(close, cutoff, release, load_implied(path, date, value))
        summary["input_sha256"] = {}
        for source in (path, underlying):
            with source.open("rb") as handle:
                summary["input_sha256"][source.name] = hashlib.file_digest(handle, "sha256").hexdigest()
        report[market] = summary
        spreads.append(sample.assign(market=market))
        groups.append(grouped.assign(market=market))
    pd.concat(spreads).to_csv(output / "spread_daily.csv", index_label="date")
    pd.concat(groups, ignore_index=True).to_csv(output / "quintile_outcomes.csv", index=False)
    (output / "summary.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("daily", "database", "output"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.daily, args.database, args.output)))
