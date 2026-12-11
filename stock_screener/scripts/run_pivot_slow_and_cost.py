"""Run the prespecified A-share slow-factor and cost-gate diagnostics."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import HORIZONS, TEST_START, VALIDATION_START, daily_ic, grouped_returns, summarize_ic
from research.xsection_portfolio import FEES, prepare_prices, select_targets, signal_days, simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_portfolio_diagnostics import cost_gate, deflated_sharpe, quintiles, score_horizon

FEATURES = "A/model_diagnostics/feature_matrix.parquet"
LABELS = "A/portfolio_diagnostics/factor_matrix.parquet"
BARS = "A/panel/A.parquet"
DIRECTIONS = "A/xsection/summary.json"
SLOW_FIELDS = ("volatility_20", "momentum_252_21", "distance_to_high_252", "amihud_20", "downside_volatility_20")


def slow_factor_decay(features, sessions):
    validation_days = sessions[(sessions >= pd.Timestamp(VALIDATION_START)) &
                               (sessions < pd.Timestamp(TEST_START))][:-21]
    validation = features[features.date.isin(validation_days)].copy()
    rows, selected = [], {}
    for factor in SLOW_FIELDS:
        raw = daily_ic(validation, factor, "return_5").rank_ic.mean()
        direction = int(np.sign(raw)) if np.isfinite(raw) else 0
        validation["signed"] = validation[factor] * direction
        by_horizon = {}
        for horizon in HORIZONS:
            stats = summarize_ic(daily_ic(validation, "signed", f"return_{horizon}"), validation_days, horizon)
            by_horizon[horizon] = stats
            rows.append({"factor": factor, "direction": direction, "horizon": horizon, **stats})
        long = by_horizon[20]
        if (direction and long["rank_ic"] is not None and long["t_stat"] is not None
                and long["rank_ic"] >= by_horizon[5]["rank_ic"] / 2 and long["t_stat"] > 2):
            selected[factor] = direction
    return pd.DataFrame(rows), selected


def monthly_targets(_date, rank, units):
    size = len(rank)
    return select_targets(rank, units, (size + 9) // 10, (size + 4) // 5)


def hysteresis_targets():
    excluded = set()

    def choose(_date, rank, _units):
        nonlocal excluded
        size = len(rank)
        bottom = set(rank[size - size // 5:])
        buffer = set(rank[size - 35 * size // 100:])
        excluded = (excluded & buffer) | bottom
        return [code for code in rank if code not in excluded]

    return choose


def ir(values):
    if len(values) < 2:
        return None
    sd = np.std(values, ddof=1)
    return float(np.sqrt(52) * np.mean(values) / sd) if sd > 0 else None


def bootstrap_ir(segments, draws=2000, block=4):
    arrays = [np.asarray(segment, dtype=float) for segment in segments]
    if any(len(values) < 2 * block for values in arrays):
        return None
    rng = np.random.default_rng(42)
    blocks = []
    for values in arrays:
        n = len(values)
        starts = rng.integers(0, n, (draws, (n + block - 1) // block, 1))
        index = ((starts + np.arange(block)) % n).reshape(draws, -1)[:, :n]
        blocks.append(values[index])
    results = [value for row in np.concatenate(blocks, axis=1) if (value := ir(row)) is not None]
    return np.quantile(results, [0.025, 0.975]).tolist() if results else None


def aligned_nav(strategy, benchmark, valuation_sessions):
    pair = pd.concat({"strategy": strategy.nav, "baseline": benchmark.nav}, axis=1)
    weekly = pair.reindex(valuation_sessions).dropna()
    # Compare only weekly changes between consistently marked opens.
    return weekly, weekly.pct_change().dropna().eval("strategy - baseline")


def run_pair(bars, scored, dates, frequency, select, fees=None):
    predictions = scored[scored.date.isin(dates)]
    trade_days = signal_days(dates, frequency)
    trade_days = trade_days[trade_days.isin(predictions.date) & trade_days.ne(dates[-1])]
    first_entry = dates[dates.get_loc(trade_days.iloc[0]) + 1]
    valuation_days = signal_days(dates, "weekly")
    valuation_days = pd.DatetimeIndex(valuation_days[valuation_days.ge(first_entry)])
    prices = prepare_prices(bars[bars.date.isin(dates)], dates, "A")
    common = dict(frequency=frequency, prepared_prices=prices, valuation_sessions=valuation_days, fees=fees)
    strategy = simulate(None, predictions, dates, "A", None, target_selector=select, **common)
    baseline = simulate(None, predictions, dates, "A", None, **common)
    weekly, excess = aligned_nav(strategy, baseline, valuation_days)
    return strategy, baseline, weekly, excess


def result_metrics(strategy, benchmark, weekly, excess, validation_tracking_error):
    weeks = len(excess)
    detectable = 2.802 * np.sqrt(52 / weeks) if weeks else None
    tracking_error = validation_tracking_error
    trade = strategy[strategy.eligible.notna()]
    baseline_trade = benchmark[benchmark.eligible.notna()]
    paired_strategy = pd.DataFrame({"nav": weekly.strategy})
    paired_baseline = pd.DataFrame({"nav": weekly.baseline})
    return {
        "strategy_return": float(strategy.nav.iloc[-1] - 1),
        "benchmark_return": float(benchmark.nav.iloc[-1] - 1),
        "net_ir": ir(excess),
        "weeks": weeks,
        "net_ir_ci95": bootstrap_ir([excess]),
        "cumulative_net_excess": float(strategy.nav.iloc[-1] - benchmark.nav.iloc[-1]),
        "mean_turnover": float(trade.turnover.mean()),
        "benchmark_mean_turnover": float(baseline_trade.turnover.mean()),
        "cost": float(trade.cost.sum()),
        "benchmark_cost": float(baseline_trade.cost.sum()),
        "minimum_detectable_ir_estimate": detectable,
        "minimum_weekly_excess_bp_estimate": float(detectable * tracking_error * 10000 / np.sqrt(52))
        if detectable is not None and tracking_error is not None else None,
        **deflated_sharpe(paired_strategy, paired_baseline, 1),
    }


def load_slow(archive, fields):
    horizons = [f"return_{horizon}" for horizon in HORIZONS]
    labels = pd.read_parquet(archive / LABELS, columns=["date", "code", *(field for field in fields if field not in SLOW_FIELDS), *horizons])
    factors = pd.read_parquet(archive / FEATURES, columns=["date", "code", *SLOW_FIELDS])
    return labels.merge(factors, on=["date", "code"], validate="one_to_one", how="left")


def portfolio_run(name, output, bars, sessions, scored, cadence, factory):
    periods = {
        "validation": sessions[(sessions >= pd.Timestamp(VALIDATION_START)) & (sessions < pd.Timestamp(TEST_START))],
        "historical_test": sessions[sessions >= pd.Timestamp(TEST_START)],
    }
    summary, excesses = {}, []
    tracking_error = None
    for period, dates in periods.items():
        strategy, baseline, weekly, excess = run_pair(bars, scored, dates, cadence, factory())
        if period == "validation":
            tracking_error = float(excess.std()) if len(excess) >= 2 and excess.std() > 0 else None
        summary[period] = result_metrics(strategy, baseline, weekly, excess, tracking_error)
        pd.concat({"strategy": strategy, "baseline": baseline}, axis=1).to_csv(output / f"{name}-{period}-nav.csv")
        weekly.assign(net_excess=excess).to_csv(output / f"{name}-{period}-weekly.csv")
        excesses.append(excess)
    summary["combined_historical"] = {
        "weeks": sum(map(len, excesses)), "net_ir": ir(pd.concat(excesses)),
        "net_ir_ci95": bootstrap_ir(excesses),
        "cumulative_net_excess": float(np.prod([1 + summary[key]["strategy_return"] for key in periods])
                                      - np.prod([1 + summary[key]["benchmark_return"] for key in periods])),
    }
    summary["independent_holdout"] = {"status": "unavailable", "from": "2026-09-25"}
    return summary


def h7_scores(features, directions, sessions):
    scores, _, pretest = score_horizon(features, list(directions), sessions, 5, directions)
    fit = scores.loc[scores.date.isin(pretest)].dropna(subset=["return_5"]).copy()
    fit["bucket"] = quintiles(fit)
    fit["excess"] = fit.return_5 - fit.groupby("date").return_5.transform("mean")
    curve = fit.groupby("bucket").excess.mean()
    if len(curve) != 5:
        raise ValueError("H7 validation requires all five forecast buckets")
    return scores.assign(expected=quintiles(scores).map(curve)), curve


def h1_history(scored, sessions):
    dates = sessions[sessions >= pd.Timestamp(TEST_START)]
    sample = scored[scored.date.isin(dates)]
    stats = summarize_ic(daily_ic(sample, "score", "return_20"), dates, 20)
    quintile = grouped_returns(sample, "score", "return_20").groupby("group").return_20.mean()
    stats["group_return_means"] = quintile.to_dict()
    stats["monotonic"] = len(quintile) == 5 and quintile.is_monotonic_increasing
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("--output must be outside the frozen archive")
    verify_inputs(args.archive, (FEATURES, LABELS, BARS, DIRECTIONS))
    directions = json.loads((args.archive / DIRECTIONS).read_text())["directions"]
    features = load_slow(args.archive, list(directions))
    bars = pd.read_parquet(args.archive / BARS)
    sessions = calendars.get_calendar(MARKET_CALENDARS["A"], start=bars.date.min(), end=bars.date.max()).sessions
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    decay, selected = slow_factor_decay(features, sessions)
    decay.to_csv(output / "h1-ic-decay.csv", index=False)
    h7, curve = h7_scores(features, directions, sessions)
    curve.to_csv(output / "h7-validation-quintiles.csv", header=["expected"])
    fee = sum(FEES["A"])
    span = float(curve.max() - curve.min())
    results = {
        "H1": {"selected": selected},
        "H3": {"status": "H1_volatility_prefilter_unmet"},
        "H7": {
            "threshold": fee, "maximum_expected_difference": span, "gate_replacements_possible": span > fee,
            **portfolio_run("h7", output, bars, sessions, h7, "weekly", lambda: cost_gate(h7, fee)),
        },
    }
    if selected:
        h1, _, _ = score_horizon(features, list(selected), sessions, 20, selected)
        results["H1"].update(portfolio_run("h1", output, bars, sessions, h1, "monthly", lambda: monthly_targets))
        results["H1"]["rank_diagnostic"] = h1_history(h1, sessions)
        dates = sessions[sessions >= pd.Timestamp(TEST_START)]
        strategy, benchmark, _, _ = run_pair(bars, h1, dates, "monthly", monthly_targets, fees=(0., 0.))
        gross = float(strategy.nav.iloc[-1] - benchmark.nav.iloc[-1])
        net = results["H1"]["historical_test"]["cumulative_net_excess"]
        # A two-point estimate when relative cost increases with the fee scale.
        scale = gross / (gross - net) if gross >= 0 and gross > net else None
        results["H1"]["break_even_estimate"] = {
            "zero_fee_excess": gross, "fee_scale": scale,
            "buy_bp": scale * FEES["A"][0] * 10000 if scale is not None else None,
            "sell_bp": scale * FEES["A"][1] * 10000 if scale is not None else None,
        }
    if "volatility_20" in selected:
        h3, _, _ = score_horizon(features, ["volatility_20"], sessions, 20, selected)
        results["H3"] = portfolio_run("h3", output, bars, sessions, h3, "weekly", hysteresis_targets)
    payload = json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False)
    (output / "summary.json").write_text(payload + "\n")
    print(payload)


if __name__ == "__main__":
    main()
