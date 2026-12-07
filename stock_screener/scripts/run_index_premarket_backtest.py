"""Evaluate a time-aligned futures and FX correction to daily index forecasts."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.impute import SimpleImputer
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

MARKETS = {"SSE": "XSHG", "HSI": "XHKG", "NDX": "XNYS"}
FORECASTS = {"开盘": "actual_open", "直接收盘": "actual_close", "分解收盘": "actual_close"}
QUOTES = {"NQ": ("NQ-close.csv", "close", 1), "CNH": ("CNH-yahoo.csv", "Close", 60),
          "HKD": ("HKD-yahoo.csv", "Close", 60), "EURUSD": ("EURUSD-yahoo.csv", "Close", 60)}


def load_quotes(directory):
    series = {}
    for instrument, (filename, column, minutes) in QUOTES.items():
        raw = pd.read_csv(directory / filename, index_col=0)[column].dropna()
        known = pd.to_datetime(raw.index, utc=True, format="mixed") + pd.Timedelta(minutes=minutes)
        price = pd.Series(raw.to_numpy(), index=known).sort_index()
        if not price.index.is_unique or not np.isfinite(price).all() or (price <= 0).any():
            raise ValueError(f"Invalid quotes for {instrument}")
        series[instrument] = price, pd.Timedelta(minutes=15 if minutes == 1 else 90)
    return series


def known_price(price, time, tolerance):
    # Subtract one nanosecond to keep only bars completed strictly before the cutoff.
    before = pd.DatetimeIndex(time) - pd.Timedelta(nanoseconds=1)
    values = price.reindex(before, method="ffill", tolerance=tolerance)
    return pd.Series(values.to_numpy(), index=time.index)


def market_features(calendar_name, dates, quotes):
    year_end = f"{dates.max().year}-12-31"
    cal = calendars.get_calendar(calendar_name, start="2022-12-01", end=year_end)
    cutoff = cal.schedule.open.loc[dates] - pd.Timedelta(minutes=10)
    auction_buffer = pd.Timedelta(minutes=15 if calendar_name == "XHKG" else 5)
    previous_close = (cal.schedule.close + auction_buffer).shift().loc[dates]
    columns = {}
    for name, (price, tolerance) in quotes.items():
        current = known_price(price, cutoff, tolerance)
        old_close = known_price(price, previous_close, tolerance)
        earlier = known_price(price, cutoff - pd.Timedelta(hours=2), tolerance)
        columns[name + "_since_cash_close"] = np.log(current / old_close)
        columns[name + "_recent"] = np.log(current / earlier)
    return pd.DataFrame(columns, index=dates)


def load_checkpoint(directory, market):
    validation = pd.read_csv(directory / f"{market}-validation.csv", index_col=0, parse_dates=True)
    test = pd.read_csv(directory / f"{market}-predictions.csv", index_col=0, parse_dates=True)
    old = pd.concat([validation, test])
    returns = np.log(old[list(FORECASTS)].div(old.yesterday, axis="index"))
    actual = pd.DataFrame({key: np.log(old[column] / old.yesterday) for key, column in FORECASTS.items()})
    residuals = actual - returns
    residuals["日内"] = residuals["分解收盘"] - residuals["开盘"]
    return old, returns, residuals, validation.index, test.index


def fit_residual_model(features, residuals):
    nq_cols = [column for column in features if column.startswith("NQ_")]
    fx_cols = [column for column in features if column not in nq_cols]
    eligible_train = features[nq_cols].notna().any(axis=1) & features[fx_cols].notna().any(axis=1)
    return fit_correction(features.loc[eligible_train], residuals)


def fit_correction(train, residuals):
    if len(train) < 120:
        raise ValueError(f"Only {len(train)} completed sessions to train on")
    model = make_pipeline(SimpleImputer(strategy="constant", fill_value=0, add_indicator=True,
                                         keep_empty_features=True), StandardScaler(), Ridge(alpha=100))
    return model.fit(train, residuals.loc[train.index, ["开盘", "直接收盘", "日内"]] * 100)


def predict_residuals(features, residuals, dates):
    corrections = pd.DataFrame(index=dates, columns=["开盘", "直接收盘", "日内"], dtype=float)
    for month, group in features.loc[dates].groupby(dates.to_period("M")):
        model = fit_residual_model(features.loc[features.index < month.start_time], residuals)
        corrections.loc[group.index] = model.predict(group) / 100
        corrections.loc[group.index[group.isna().all(axis=1)]] = 0
    corrections["分解收盘"] = corrections["开盘"] + corrections["日内"]
    return corrections


def direction_stats(observed, forecast, eligible):
    observed_sign = np.sign(observed[eligible])
    predicted_sign = np.sign(forecast[eligible])
    hits = predicted_sign == observed_sign
    called = predicted_sign != 0
    return {"coverage": int(called.sum()), "hits": int((hits & called).sum()),
            "up": [int((hits & (observed_sign == 1)).sum()), int((observed_sign == 1).sum())],
            "down": [int((hits & (observed_sign == -1)).sum()), int((observed_sign == -1).sum())]}


def block_interval(difference, mask, confidence=.95):
    n = len(difference)
    rng = np.random.default_rng(519)
    starts = rng.integers(n, size=(4000, (n + 9) // 10))
    sampled = ((starts[:, :, None] + np.arange(10)) % n).reshape(len(starts), -1)[:, :n]
    numerator = (difference * mask)[sampled].sum(axis=1)
    denominator = mask[sampled].sum(axis=1)
    valid = denominator > 0
    if not valid.any():
        return None
    tail = (1 - confidence) / 2
    return np.quantile(numerator[valid] / denominator[valid], [tail, 1 - tail]).tolist()


def compare(directory, output_dir, market, calendar_name, quotes, complete_only):
    old, returns, residuals, validation, test = load_checkpoint(directory, market)
    features = market_features(calendar_name, old.index, quotes)
    print("QUOTES", market, {k: int(v) for k, v in features.loc[test].notna().sum().items()},
          "complete", int(features.loc[test].notna().all(axis=1).sum()), flush=True)
    if complete_only:
        features = features.dropna()
    common = test.intersection(features.index)
    correction = predict_residuals(features, residuals, common)
    results = old.loc[common].copy()
    thresholds = returns.loc[validation].abs().median()
    print("SAMPLE", market, len(common), len(test), common[0].date(), common[-1].date(), flush=True)
    for target, label in FORECASTS.items():
        observed = (results[label] - results.yesterday).to_numpy()
        old_returns = returns.loc[common, target]
        # Both models must call on exactly the same dates selected by the checkpoint gate.
        issued = old_returns.abs().to_numpy() >= thresholds[target]
        all_days = np.ones(len(common), dtype=bool)
        old_prediction = (results[target] - results.yesterday).to_numpy()
        updated = results.yesterday * np.exp(old_returns + correction[target])
        new_prediction = (updated - results.yesterday).to_numpy()
        assert np.count_nonzero(old_prediction) == np.count_nonzero(new_prediction) == len(common)
        results[target + "_期汇"] = updated
        results[target + "_发信号"] = issued
        new_error = np.abs(new_prediction - observed)
        old_error = np.abs(old_prediction - observed)
        old_hit = (np.sign(old_prediction) == np.sign(observed)).astype(int)
        new_hit = (np.sign(new_prediction) == np.sign(observed)).astype(int)
        counts = {"n": len(common), "mae": [float(v.mean()) for v in (np.abs(observed), old_error, new_error)],
                  "all": [direction_stats(observed, p, all_days) for p in (old_prediction, new_prediction)],
                  "selected": [direction_stats(observed, p, issued) for p in (old_prediction, new_prediction)],
                  "ci_mae_improvement": block_interval(old_error - new_error, all_days),
                  "ci_down_recall_improvement": block_interval(new_hit - old_hit, (observed < 0) & issued)}
        print("RESULT", market, target, json.dumps(counts), flush=True)
    results.to_csv(output_dir / f"{market}-premarket-predictions.csv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--quote-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--complete-only", action="store_true", help="Require every intraday feature")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    quotes = load_quotes(args.quote_dir)
    for market, calendar_name in MARKETS.items():
        compare(args.checkpoint_dir, args.output_dir, market, calendar_name, quotes, args.complete_only)


if __name__ == "__main__":
    main()
