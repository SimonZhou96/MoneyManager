"""Freeze the two next-session models from the saved walk-forward checkpoints."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from run_index_next_session_backtest import MARKETS, builders, daily_features
from run_index_premarket_backtest import fit_correction, load_checkpoint
from run_ndx_forward_validation import TRAIN_BEFORE, freeze_artifact, release_times

MODELS = {"SSE": ("梯度提升树", "稳健线性回归"), "HSI": ("梯度提升树", "稳健线性回归")}
POINTS = ("开盘", "直接收盘")


def hsi_training_features(path):
    bars = pd.read_csv(path, parse_dates=["date"], date_format="%Y%m%d").drop_duplicates()
    if bars.duplicated(["date", "contract"]).any():
        raise ValueError("Duplicate HSI futures contract and trade date")
    by_date = {day: block.sort_values("month").set_index("contract") for day, block in bars.groupby("date")}
    calendar = calendars.get_calendar("XHKG")
    features = {}
    for day, current in by_date.items():
        previous = by_date.get(calendar.previous_session(day))
        if previous is None:
            continue
        common = current.join(previous[["settlement"]].rename(columns={"settlement": "prior"}), how="inner")
        valid = common[(common.opening > 0) & (common.prior > 0)]
        if not valid.empty:
            bar = valid.iloc[0]
            features[day] = {"futures_open_change": np.log(bar.opening / bar.prior),
                             "night_close_change": np.log(bar.night / bar.prior) if bar.night > 0 else np.nan}
    return pd.DataFrame.from_dict(features, orient="index").sort_index()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("daily-dir", "vix", "checkpoints", "hsi-futures", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    frames = {}
    for market in MARKETS:
        rows = json.loads((args.daily_dir / f"{market}.json").read_text())["bars"]
        frame = pd.DataFrame(rows).set_index("date")
        frame.index = pd.to_datetime(frame.index)
        frames[market] = frame
    vix = pd.read_csv(args.vix, parse_dates=["Date"], index_col="Date").Close.sort_index()
    releases = release_times(frames)
    models = {}
    correction_features = hsi_training_features(args.hsi_futures)
    for market, methods in MODELS.items():
        frame = frames[market]
        calendar = calendars.get_calendar(MARKETS[market], start=frame.index[0], end=frame.index[-1])
        cutoffs = calendar.schedule.open.reindex(frame.index) - pd.Timedelta(minutes=10)
        daily = daily_features(market, frames, releases, cutoffs, vix).dropna()
        _, estimates, residuals, validation, _ = load_checkpoint(args.checkpoints, market)
        train = daily.loc[daily.index < TRAIN_BEFORE]
        check = daily.loc[estimates.index[estimates.index >= TRAIN_BEFORE]]
        daily_models = {}
        for label, method, price in zip(POINTS, methods, (frame.open, frame.close)):
            target = 100 * np.log(price / frame.close.shift())
            model = builders[method]().fit(train, target.loc[train.index])
            np.testing.assert_allclose(model.predict(check) / 100, estimates.loc[check.index, label], atol=1e-12)
            daily_models[label] = model
        models[market] = {"daily": daily_models,
                          "threshold": float(estimates.loc[validation, "直接收盘"].abs().median())}
        if market == "HSI":
            features = correction_features.reindex(residuals.index)
            features = features[(features.index < TRAIN_BEFORE) & features.futures_open_change.notna()]
            models[market]["correction"] = fit_correction(features, residuals)
            print(f"HSI futures correction trained on {len(features)} completed sessions")
    freeze_artifact(args.output.parent, args.output, {"train_before": str(TRAIN_BEFORE.date()), "markets": models})


if __name__ == "__main__":
    main()
