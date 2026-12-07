"""Walk-forward comparison of direct and decomposed index close forecasts."""
import argparse
import json
from pathlib import Path

import exchange_calendars as xc
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import HuberRegressor, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

VAL_START = pd.Timestamp("2023-01-01")
TEST_START = pd.Timestamp("2025-01-01")
TEST_END = pd.Timestamp("2026-12-04")

MARKETS = {"SSE": "XSHG", "HSI": "XHKG", "NDX": "XNYS"}

def local_history(frame):
    close_return = np.log(frame.close).diff()
    gap = np.log(frame.open / frame.close.shift())
    day = np.log(frame.close / frame.open)
    daily_range = np.log(frame.high / frame.low)
    x = pd.DataFrame({"gap": gap, "day": day, "net": close_return, "range": daily_range,
                      "position": (frame.close - frame.low) / (frame.high - frame.low)}, index=frame.index)
    for n in (3, 5, 20):
        x[f"net_{n}"] = close_return.rolling(n).sum()
        x[f"day_{n}"] = day.rolling(n).sum()
        x[f"vol_{n}"] = close_return.rolling(n).std()
    return x

def align(features, released, cutoffs, prefix):
    right = features.add_prefix(prefix).assign(release=released.astype("datetime64[ns, UTC]")).sort_values("release")
    assert not right.release.isna().any()
    left = cutoffs.rename("cutoff").to_frame()
    result = pd.merge_asof(left, right, left_on="cutoff", right_on="release", direction="backward",
                           allow_exact_matches=False, tolerance=pd.Timedelta(days=14))
    assert (result.release.dropna() < result.cutoff[result.release.notna()]).all()
    result.index = cutoffs.index
    return result.drop(columns=["cutoff", "release"])

builders = {
    "岭回归": lambda: make_pipeline(StandardScaler(), Ridge(alpha=100)),
    "稳健线性回归": lambda: make_pipeline(StandardScaler(), HuberRegressor(alpha=1., epsilon=1.35, max_iter=1000)),
    "梯度提升树": lambda: HistGradientBoostingRegressor(loss="absolute_error", max_iter=55, max_leaf_nodes=7,
                                                       min_samples_leaf=45, l2_regularization=3.),
}

def scores(actual, estimate, threshold=0, *, base_side):
    sign = np.sign(actual)
    call = (np.abs(estimate) >= threshold) & (estimate != 0)
    p = np.sign(estimate)
    correct = call & (p == sign)
    classes = [(int((correct & (sign == s)).sum()), int((call & (sign == s)).sum())) for s in (1, -1)]
    ba = np.mean([a / b for a, b in classes]) if all(b for _, b in classes) else None
    return {"called": int(call.sum()), "hit": int(correct.sum()), "classes": classes,
            "ba": ba, "matched_majority_hits": int((call & (sign == base_side)).sum()),
            "actual_flat": int((sign == 0).sum())}

def mean_absolute_error(price, estimate):
    return float(np.abs(price - estimate).mean())

def improvement_interval(actual, candidate, benchmark):
    delta = np.abs(actual - benchmark) - np.abs(actual - candidate)
    n = len(delta)
    generator = np.random.default_rng(225)
    start = generator.integers(0, n, size=(4000, (n + 9)//10))
    positions = ((start[:, :, None] + np.arange(10)) % n).reshape(len(start), -1)[:, :n]
    return [float(v) for v in np.quantile(delta[positions].mean(axis=1), [.025, .975])]

def daily_features(name, frames, releases, cutoffs, vix):
    vix_features = pd.DataFrame({"level": np.log(vix), "change": np.log(vix).diff(),
                                 "five_day_change": np.log(vix).diff(5)})
    vix_time = (vix.index + pd.Timedelta(hours=18)).tz_localize("America/New_York").tz_convert("UTC")
    vix_release = pd.Series(vix_time, index=vix.index)
    features = {name: local_history(frame) for name, frame in frames.items()}
    x = align(features[name], releases[name], cutoffs, "local_")
    for foreign in MARKETS:
        if foreign != name:
            x = x.join(align(features[foreign][["net", "day", "net_5", "vol_20"]],
                             releases[foreign], cutoffs, foreign + "_"))
    x = x.join(align(vix_features, vix_release, cutoffs, "vix_"))
    x["weekday_sin"] = np.sin(x.index.dayofweek * 2 * np.pi / 5)
    x["weekday_cos"] = np.cos(x.index.dayofweek * 2 * np.pi / 5)
    return x


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-dir", type=Path, required=True, help="Directory with SSE.json, HSI.json and NDX.json")
    parser.add_argument("--vix", type=Path, required=True, help="VIX close CSV with Date and Close columns")
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory for per-index predictions")
    parser.add_argument("--include-validation", action="store_true", help="Export the 2023–2024 forecasts used for selection")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    frames, releases, opens = {}, {}, {}
    for name, calendar_name in MARKETS.items():
        snapshot = json.loads((args.daily_dir / f"{name}.json").read_text())
        frame = pd.DataFrame(snapshot["bars"]).set_index("date")
        frame.index = pd.to_datetime(frame.index)
        assert frame.index.is_unique and frame.index.is_monotonic_increasing
        calendar = xc.get_calendar(calendar_name, start="2016-01-01", end="2026-12-31")
        timing = calendar.schedule.loc[frame.index]
        opens[name] = timing.open
        releases[name] = timing.close + pd.Timedelta(minutes=15 if name == "HSI" else 5)
        frames[name] = frame

    vix = pd.read_csv(args.vix, parse_dates=["Date"], index_col="Date").Close.sort_index()
    assert vix.index.max() == TEST_END
    for name, frame in frames.items():
        cutoffs = opens[name] - pd.Timedelta(minutes=10)
        x = daily_features(name, frames, releases, cutoffs, vix)
        x = x.dropna()
        assert x.loc[VAL_START:].index.equals(frame.loc[VAL_START:].index)
        previous = frame.close.shift()
        # Log returns add exactly; multiply by yesterday's price to recover point forecasts.
        targets = pd.DataFrame({"open": np.log(frame.open / previous),
                                "intraday": np.log(frame.close / frame.open),
                                "direct": np.log(frame.close / previous)}).loc[x.index]
        np.testing.assert_allclose(targets["direct"], targets["open"] + targets["intraday"], atol=1e-12)
        predictions = {kind: pd.DataFrame(index=x.loc[VAL_START:].index, columns=builders, dtype=float) for kind in targets}

        dates = x.index[x.index >= VAL_START]
        for month, block in x.loc[dates].groupby(dates.to_period("M")):
            train = x.index < month.start_time
            # UTC timestamps of the last observed label precede this month's first issuance.
            assert releases[name].loc[x.index[train][-1]] < cutoffs.loc[block.index[0]]
            for method, build in builders.items():
                for kind in targets:
                    model = build()
                    model.fit(x.loc[train], targets.loc[train, kind] * 100)
                    predictions[kind].loc[block.index, method] = model.predict(block) / 100
        validation = dates[dates < TEST_START]
        test = dates[(dates >= TEST_START) & (dates <= TEST_END)]

        def points(day, returns):
            return previous.loc[day].to_numpy() * np.exp(np.asarray(returns))

        choose_open = min(builders, key=lambda m: mean_absolute_error(frame.loc[validation,"open"],
                                                                       points(validation, predictions["open"].loc[validation, m])))
        open_prediction = predictions["open"][choose_open]
        choose_direct = min(builders, key=lambda m: mean_absolute_error(frame.loc[validation,"close"],
                                                                         points(validation, predictions["direct"].loc[validation, m])))
        choose_split = min(builders, key=lambda m: mean_absolute_error(frame.loc[validation,"close"], points(
            validation, open_prediction.loc[validation] + predictions["intraday"].loc[validation, m])))
        model_scores = {"开盘": open_prediction, "直接收盘": predictions["direct"][choose_direct],
                        "分解收盘": open_prediction + predictions["intraday"][choose_split]}
        print("MODEL", name, len(validation), len(test), choose_open, choose_direct, choose_split, flush=True)
        result = pd.DataFrame({"yesterday": previous.loc[test], "actual_open": frame.open.loc[test],
                               "actual_close": frame.close.loc[test]}, index=test)
        prev = result.yesterday.to_numpy()
        for name_model, returns in model_scores.items():
            kind = "open" if name_model == "开盘" else "direct"
            field = "open" if name_model == "开盘" else "close"
            actual_price = frame.loc[test, field].to_numpy()
            actual_returns = targets.loc[test, kind].to_numpy()
            estimated_returns = returns.loc[test].to_numpy()
            estimated_price = points(test, estimated_returns)
            result[name_model] = estimated_price
            threshold = float(np.median(np.abs(returns.loc[validation])))
            score_baseline_direction = 1 if (targets.loc[validation, kind] > 0).sum() >= (targets.loc[validation, kind] < 0).sum() else -1
            majority_coverage = scores(actual_returns, np.full(len(test), score_baseline_direction), base_side=score_baseline_direction)
            # Decisions use full precision. Zero return is a point-only forecast without an up/down call.
            all_days = scores(actual_returns, estimated_returns, base_side=score_baseline_direction)
            filtered = scores(actual_returns, estimated_returns, threshold, base_side=score_baseline_direction)
            delta = mean_absolute_error(actual_price, prev) - mean_absolute_error(actual_price, estimated_price)
            interval = improvement_interval(actual_price, estimated_price, prev)
            mae_pct = float(np.mean(np.abs((actual_price - estimated_price) / prev)) * 100)
            base_pct = float(np.mean(np.abs((actual_price - prev) / prev)) * 100)
            year_details = {int(year): [float(np.abs(g[field] - g["point"]).mean()),
                                        float(np.abs(g[field] - g["prev"]).mean()),
                                        scores(g["actual_ret"].to_numpy(), g["pred_ret"].to_numpy(), base_side=score_baseline_direction)]
                            for year, g in pd.DataFrame({field: actual_price, "point": estimated_price, "prev": prev,
                                                         "actual_ret": actual_returns, "pred_ret": estimated_returns},
                                                        index=test).groupby(test.year)}
            print("RESULT", name, name_model,
                  json.dumps({"n":len(test),"mae":mean_absolute_error(actual_price, estimated_price),
                              "base_mae":mean_absolute_error(actual_price, prev),"mae_pct":mae_pct,"base_pct":base_pct,
                              "delta":delta,"paired_ci":interval,"full":all_days,"filtered":filtered,
                              "threshold":threshold, "majority":majority_coverage, "majority_side":score_baseline_direction,
                              "year":year_details}, ensure_ascii=False), flush=True)
        result.to_csv(args.output_dir / f"{name}-predictions.csv")
        if args.include_validation:
            dev = pd.DataFrame({"yesterday": previous.loc[validation], "actual_open": frame.open.loc[validation],
                                "actual_close": frame.close.loc[validation]}, index=validation)
            for field, returns in model_scores.items():
                dev[field] = points(validation, returns.loc[validation])
            dev.to_csv(args.output_dir / f"{name}-validation.csv")


if __name__ == "__main__":
    main()
