"""Compare the frozen cross-sectional baselines with monthly Ridge and HGB."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from threadpoolctl import threadpool_limits

from research.xsection import TEST_START, VALIDATION_START, build_factors, daily_ic, grouped_returns, normalize, summarize_ic
from research.xsection_portfolio import prepare_prices, simulate, summarize_portfolio
from scripts.build_research_panel import MARKET_CALENDARS

SEED = 42
HORIZON = 5
HGB = {"max_depth": 3, "learning_rate": .08, "max_iter": 32, "min_samples_leaf": 50,
       "early_stopping": False, "random_state": SEED}
EXTENDED = ["momentum_252_21", "distance_to_high_252", "amihud_20", "downside_volatility_20"]


def extra_factors(bars, sessions):
    output = []
    for code, rows in bars.groupby("code"):
        data = rows.set_index("date").reindex(sessions)
        change = data.close.pct_change(fill_method=None)
        fallback = data.get("unadjusted_close", pd.Series(np.nan, index=sessions)) * data.volume
        amount = data.get("turnover", fallback).mask(lambda values: ~values.gt(0), fallback)
        features = pd.DataFrame({
            "momentum_252_21": data.close.shift(21) / data.close.shift(252) - 1,
            "distance_to_high_252": data.close / data.high.rolling(252).max() - 1,
            "amihud_20": (change.abs() / amount.where(amount.gt(0))).rolling(20).mean(),
            "downside_volatility_20": change.clip(upper=0).rolling(20).std(),
        }, index=sessions)
        output.append(features.loc[data.close.notna()].assign(code=code).rename_axis("date").reset_index())
    return pd.concat(output, ignore_index=True)


def block_interval(delta, block):
    values = np.asarray(pd.Series(delta).dropna(), dtype=float)
    count = len(values)
    if count < 2 * block:
        return None
    anchors = np.random.default_rng(SEED).integers(0, count, size=(2000, (count + block - 1) // block))
    indices = ((anchors[:, :, None] + np.arange(block)) % count).reshape(len(anchors), -1)[:, :count]
    return np.quantile(values[indices].mean(axis=1), [.025, .975]).tolist()


def predict_months(frame, fields, sessions):
    cut = pd.Timestamp(TEST_START)
    results, details = [], []
    targets = frame.loc[frame.date.ge(cut)]
    positions = pd.Series(np.arange(len(sessions)), index=sessions)
    settled = frame.date.map(positions).add(HORIZON + 1)
    for _, market_month in targets.groupby(targets.date.dt.to_period("M")):
        first_day = market_month.date.min()
        first_index = sessions.get_loc(first_day)
        training = frame.loc[frame.date.ge(first_day - pd.DateOffset(years=3))
                             & settled.lt(first_index) & frame.relative.notna()]
        if training.empty:
            continue
        forecast = market_month[["date", "code", "return_5"]].copy()
        models = [
            ("ridge", Ridge(alpha=10), fields),
            ("hgb", HistGradientBoostingRegressor(**HGB), fields),
            ("ridge_extended", Ridge(alpha=10), fields + EXTENDED),
        ]
        with threadpool_limits(limits=2):
            for name, estimator, columns in models:
                x = training[columns].fillna(0).to_numpy(dtype=np.float32)
                estimator.fit(x, training.relative)
                forecast[name] = estimator.predict(market_month[columns].fillna(0).to_numpy(dtype=np.float32))
        results.append(forecast)
        details.append({
            "first_score": str(first_day.date()), "last_score": str(market_month.date.max().date()),
            "training_first": str(training.date.min().date()), "training_last": str(training.date.max().date()),
            "last_label_exit": str(sessions[int(settled.loc[training.index].max())].date()),
            "training_rows": len(training), "score_rows": len(forecast),
        })
    return pd.concat(results), details


def evaluate(market, root):
    base = root / market
    output = base / "model_diagnostics"
    output.mkdir(parents=True, exist_ok=True)
    bars = pd.read_parquet(base / "panel" / f"{market}.parquet")
    eligible = pd.read_parquet(base / "panel" / f"{market}-universe.parquet").query("eligible")[["date", "code"]]
    baseline = json.loads((base / "xsection/summary.json").read_text())
    directions = baseline["directions"]
    fields = list(directions)
    sessions = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max()).sessions
    test_sessions = sessions[sessions >= pd.Timestamp(TEST_START)]
    features = build_factors(bars, sessions).merge(eligible, on=["date", "code"], validate="one_to_one")
    features = features.merge(extra_factors(bars, sessions), on=["date", "code"], validate="one_to_one")
    features[fields + EXTENDED] = normalize(features, fields + EXTENDED)
    features["relative"] = features.return_5 - features.groupby("date").return_5.transform("mean")
    validation_days = sessions[sessions < pd.Timestamp(TEST_START)][:-HORIZON - 1]
    validation = features.loc[features.date.ge(VALIDATION_START) & features.date.isin(validation_days)]
    weights = pd.Series({factor: daily_ic(validation, factor, "return_5").rank_ic.mean() for factor in fields}).fillna(0)
    if not weights.abs().sum():
        raise ValueError("验证期没有可估计的 IC 权重")
    weights /= weights.abs().sum()
    candidates, windows = predict_months(features, fields, sessions)
    matched = features.loc[candidates.index]
    chosen = [key for key, value in directions.items() if value]
    candidates["equal_weight"] = matched[chosen].fillna(0).mul(pd.Series(directions), axis=1)[chosen].mean(axis=1)
    candidates["ic_weighted"] = matched[fields].fillna(0).mul(weights).sum(axis=1)
    keys = ["equal_weight", "ic_weighted", "ridge", "hgb", "ridge_extended"]
    priced = prepare_prices(bars.loc[bars.date.ge(test_sessions[0])], test_sessions, market)
    broad = simulate(None, candidates.assign(score=0), test_sessions, market, None, prepared_prices=priced)
    daily, portfolios, summaries = {}, {}, {}
    for key in keys:
        scored = candidates[["date", "code", "return_5", key]].rename(columns={key: "score"})
        daily[key] = daily_ic(scored, "score", "return_5").set_index("date").rank_ic
        portfolios[key] = simulate(None, scored, test_sessions, market, 30, prepared_prices=priced)
        info = summarize_ic(daily_ic(scored, "score", "return_5"), test_sessions, HORIZON)
        grouped = grouped_returns(scored, "score", "return_5")
        means = grouped.groupby("group").return_5.mean().reindex(range(1, 6))
        portfolio = summarize_portfolio(portfolios[key], broad)
        raw = pd.concat([portfolios[key].nav.pct_change(), portfolios["equal_weight"].nav.pct_change()],
                        axis=1).dropna().to_numpy()
        daily_delta = daily[key] - daily["equal_weight"]
        weekly_ci = block_interval(raw[:, 0] - raw[:, 1], 4)
        ci = block_interval(daily_delta, 10)
        checks = {"rank_ic": info["rank_ic"] is not None and info["rank_ic"] >= .03,
                  "icir": info["icir"] is not None and info["icir"] >= .25,
                  "t_stat": info["t_stat"] is not None and info["t_stat"] >= 3,
                  "monotonic_groups": not means.isna().any() and means.is_monotonic_increasing,
                  "net_portfolio_ir": portfolio["net_ir"] is not None and portfolio["net_ir"] >= .5}
        if key != "equal_weight":
            checks["positive_paired_improvement"] = bool(ci and ci[0] > 0 and weekly_ci and weekly_ci[0] > 0)
        summaries[key] = {**info, **portfolio, "ic_improvement_ci": ci, "weekly_return_improvement_ci": weekly_ci,
                          "passes_metrics": all(checks.values()), "checks": checks}
    result = {"market": market, "status": "expanded_diagnostic", "neutralization": "missing_pit_industry_and_size",
              "weights": weights.to_dict(), "HGB": HGB, "ridge_alpha": 10, "candidate_count": len(keys) - 1,
              "training_windows": windows, "metrics": summaries}
    features[["date", "code", *fields, *EXTENDED, "return_5", "relative"]].to_parquet(
        output / "feature_matrix.parquet", index=False
    )
    candidates.to_parquet(output / "scores.parquet", index=False)
    pd.DataFrame(daily).to_csv(output / "daily_ic.csv")
    pd.DataFrame({name: table.nav for name, table in portfolios.items()}).to_csv(output / "portfolio_equity.csv")
    (output / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=("A", "HK"), required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.market, args.root)["metrics"], ensure_ascii=False))
