"""Run frozen single-factor diagnostics and the prespecified HK turnover comparisons."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from scipy.stats import norm

from research.xsection import TEST_START, VALIDATION_START, build_factors, daily_ic, normalize, summarize_ic
from research.xsection_portfolio import FEES, prepare_prices, simulate, summarize_portfolio
from scripts.build_research_panel import MARKET_CALENDARS

PERIODS = {"weekly": 52, "fortnightly": 26, "monthly": 12}
HK_CANDIDATES = ("buffer", "fortnightly", "monthly", "top10pct", "top20pct", "cost_gate", "exclude_bottom")


def exclude_bottom(_date, rank, _units):
    return rank[:len(rank) - len(rank) // 5]


def quintiles(frame):
    ranks = frame.groupby("date").score.rank(method="average", pct=True)
    return (np.ceil(ranks * 5) - 1).clip(0, 4).astype(int)


def deflated_sharpe(strategy, benchmark, trials):
    returns = pd.concat([strategy.nav.pct_change(), benchmark.nav.pct_change()], axis=1).dropna()
    excess = returns.iloc[:, 0] - returns.iloc[:, 1]
    count = len(excess)
    if count < 4 or excess.std() <= 0:
        return {"dsr": None, "trials": trials, "observations": count}
    sr = excess.mean() / excess.std()
    if trials > 1:
        maximum = ((1 - np.euler_gamma) * norm.ppf(1 - 1 / trials)
                   + np.euler_gamma * norm.ppf(1 - 1 / (trials * np.e))) / np.sqrt(count - 1)
    else:
        maximum = 0.
    variance = 1 - excess.skew() * sr + (excess.kurt() + 2) * sr ** 2 / 4
    probability = norm.cdf((sr - maximum) * np.sqrt(count - 1) / np.sqrt(variance)) if variance > 0 else np.nan
    return {"dsr": float(probability) if np.isfinite(probability) else None, "trials": trials,
            "observations": count, "unannualized_excess_sharpe": float(sr),
            "null_max_sharpe": float(maximum)}


def score_horizon(frame, fields, sessions, horizon, fixed_directions=None):
    pretest = sessions[sessions < pd.Timestamp(TEST_START)][:-horizon - 1]
    validation = frame[frame.date.ge(VALIDATION_START) & frame.date.isin(pretest)]
    if fixed_directions is None:
        means = {factor: daily_ic(validation, factor, f"return_{horizon}").rank_ic.mean() for factor in fields}
        directions = {factor: int(np.sign(mean)) if np.isfinite(mean) else 0 for factor, mean in means.items()}
    else:
        directions = fixed_directions
    used = [factor for factor in fields if directions[factor]]
    subset = frame.loc[frame.date.ge(VALIDATION_START), ["date", "code", f"return_{horizon}"]].copy()
    subset["score"] = frame.loc[subset.index, used].fillna(0).mul(pd.Series(directions), axis=1)[used].mean(axis=1)
    if not used:
        raise ValueError(f"{horizon} 日标签没有已验证方向")
    return subset, directions, pretest


def cost_gate(expected, threshold):
    forecasts = {date: group.set_index("code").expected.to_dict() for date, group in expected.groupby("date")}

    def choose(date, rank, units):
        held = [code for code in rank if units.get(code, 0) > 0]
        target_size = min(len(rank), 30)
        worth = forecasts[date]
        deliver = set(held[:target_size])
        candidates = rank[:target_size]
        preferred = set(candidates)
        for incoming in candidates:
            if incoming in deliver:
                continue
            if len(deliver) < target_size:
                deliver.add(incoming)
                continue
            replaceable = deliver - preferred
            if not replaceable:
                break
            outgoing = min(replaceable, key=lambda code: (worth.get(code, -np.inf), code))
            if worth.get(incoming, -np.inf) - worth.get(outgoing, -np.inf) > threshold:
                deliver.remove(outgoing)
                deliver.add(incoming)
        return [code for code in rank if code in deliver]

    return choose


def validate_size(frame, path, output, sessions):
    if path is None or not path.exists():
        return {"status": "missing_point_in_time_market_cap", "labeled_rows": 0}
    caps = pd.read_csv(path, dtype={"code": str}, parse_dates=["date"])
    valid = caps.loc[caps.market_cap.gt(0), ["code", "date", "market_cap"]]
    sample = frame.merge(valid, on=["code", "date"], validate="one_to_one")
    sample = sample.loc[sample.groupby("date").code.transform("size") >= 6].sort_values(["date", "market_cap", "code"])
    groups = sample.groupby("date")
    sample["size_group"] = 1 + (3 * groups.cumcount() // groups.code.transform("size"))
    stats = [dict(size_group=int(tier), **summarize_ic(daily_ic(group, "score", "return_5"), sessions, 5))
             for tier, group in sample.groupby("size_group")]
    pd.DataFrame(stats).to_csv(output / "size_ic.csv", index=False)
    return {"status": "evaluated" if stats else "insufficient_rows", "labeled_rows": len(sample), "groups": stats}


def evaluate(market, root, caps_dir):
    base = root / market
    output = base / "portfolio_diagnostics"
    output.mkdir(parents=True, exist_ok=True)
    bars = pd.read_parquet(base / "panel" / f"{market}.parquet")
    eligible = pd.read_parquet(base / "panel" / f"{market}-universe.parquet").query("eligible")[["date", "code"]]
    original = json.loads((base / "xsection/summary.json").read_text())
    directions = original["directions"]
    sessions = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max()).sessions
    test_sessions = sessions[sessions >= pd.Timestamp(TEST_START)]
    features = build_factors(bars, sessions).merge(eligible, on=["date", "code"], validate="one_to_one")
    fields = list(directions)
    features[fields] = normalize(features, fields)
    archived_columns = ["date", "code", *fields, *(name for name in features if name.startswith("return_"))]
    features[archived_columns].to_parquet(output / "factor_matrix.parquet", index=False)
    test = features.loc[features.date.ge(TEST_START)]
    prices = prepare_prices(bars.loc[bars.date.ge(test_sessions[0])], test_sessions, market)
    benchmark = simulate(None, test.assign(score=0.), test_sessions, market, None, prepared_prices=prices)
    factors = []
    for field, direction in directions.items():
        if direction == 0:
            factors.append({"factor": field, "direction": direction, "mean_turnover": None})
            continue
        factor_score = test[field] * direction
        scored = test.loc[factor_score.notna(), ["date", "code", "return_5"]].assign(score=factor_score.dropna())
        portfolio = simulate(None, scored, test_sessions, market, 30, prepared_prices=prices)
        stats = summarize_ic(daily_ic(scored, "score", "return_5"), test_sessions, 5)
        factors.append({"factor": field, "direction": direction, **stats,
                        "mean_turnover": float(portfolio.turnover.mean()) if len(portfolio) else None})
    pd.DataFrame(factors).to_csv(output / "individual_factors.csv", index=False)
    base_scores, _, pretest = score_horizon(features, fields, sessions, 5, directions)
    test_scores = base_scores[base_scores.date.ge(TEST_START)]
    caps = caps_dir / f"{market}.csv" if caps_dir is not None else None
    score_rows = test_scores
    size = validate_size(score_rows, caps, output, test_sessions)
    baseline_ranked = simulate(None, test_scores, test_sessions, market, 30, prepared_prices=prices)
    scores = {"baseline": summarize_portfolio(baseline_ranked, benchmark)}
    comparisons = {}
    weekly = {"top30": baseline_ranked, "weekly_broad": benchmark}

    if market == "HK":
        fit = base_scores.loc[base_scores.date.isin(pretest)].dropna(subset=["return_5"]).copy()
        fit["bucket"] = quintiles(fit)
        fit["excess"] = fit.return_5 - fit.groupby("date").return_5.transform("mean")
        curve = fit.groupby("bucket").excess.mean()
        curve.to_csv(output / "validation_cost_buckets.csv")
        expected = test_scores.assign(expected=quintiles(test_scores).map(curve))
        alternatives = {
            "buffer": ("weekly", test_scores, 36, None),
            "top10pct": ("weekly", test_scores, None, lambda _, rank, __: rank[:int(np.ceil(len(rank) * .1))]),
            "top20pct": ("weekly", test_scores, None, lambda _, rank, __: rank[:int(np.ceil(len(rank) * .2))]),
            "cost_gate": ("weekly", test_scores, None, cost_gate(expected, sum(FEES[market]))),
            "exclude_bottom": ("weekly", test_scores, None, exclude_bottom),
        }
        for cadence, horizon in [("fortnightly", 10), ("monthly", 20)]:
            scored, selected, _ = score_horizon(features, fields, sessions, horizon)
            alternatives[cadence] = (cadence, scored[scored.date.ge(TEST_START)], None, None)
            scores[f"{cadence}_directions"] = selected
        for name in HK_CANDIDATES:
            frequency, predictions, buffer, selector = alternatives[name]
            broad = benchmark if frequency == "weekly" else simulate(
                None, predictions, test_sessions, market, None, frequency=frequency, prepared_prices=prices)
            model = simulate(None, predictions, test_sessions, market, 30, retain_rank=buffer,
                             frequency=frequency, target_selector=selector, prepared_prices=prices)
            comparisons[name] = {**summarize_portfolio(model, broad, PERIODS[frequency]),
                                 **deflated_sharpe(model, broad, 1 + len(HK_CANDIDATES)),
                                 "frequency": frequency}
            weekly[name] = model
            weekly[f"{frequency}_broad"] = broad
    pd.concat([r.add_prefix(f"{name}_") for name, r in weekly.items()], axis=1).to_csv(output / "equity.csv")
    result = {"market": market, **scores, "size": size, "comparisons": comparisons,
              "baseline_dsr": deflated_sharpe(baseline_ranked, benchmark,
                                              1 + len(HK_CANDIDATES) if market == "HK" else 2)}
    (output / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--market-cap-dir", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.market, args.root, args.market_cap_dir), ensure_ascii=False))
