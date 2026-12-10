"""Replay the frozen weekly A-share bottom-quintile exclusion rule."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd

from research.xsection import TEST_START, VALIDATION_START
from research.xsection_portfolio import FEES, prepare_prices, simulate, summarize_portfolio
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_portfolio_diagnostics import exclude_bottom, score_horizon

BARS = "A/panel/A.parquet"
FEATURES = "A/model_diagnostics/feature_matrix.parquet"
DIRECTIONS = "A/xsection/summary.json"
ARCHIVED_SCORES = "A/model_diagnostics/scores.parquet"


def replay_period(bars, scored, dates, name, *, fees=None):
    prices = prepare_prices(bars.loc[bars.date.between(dates[0], dates[-1])], dates, "A")
    predictions = scored.loc[scored.date.isin(dates), ["date", "code", "score"]]
    baseline = simulate(None, predictions.assign(score=0), dates, "A", None, prepared_prices=prices, fees=fees)
    strategy = simulate(None, predictions, dates, "A", None, prepared_prices=prices,
                        target_selector=exclude_bottom, fees=fees)
    if len(strategy) < 3 or not strategy.index.equals(baseline.index):
        raise ValueError(f"{name}: insufficient or misaligned rebalances")
    pd.testing.assert_series_equal(strategy.targets, strategy.eligible - strategy.eligible // 5,
                                   check_names=False)
    metrics = summarize_portfolio(strategy, baseline)
    metrics.update(first_entry=str(strategy.index[0].date()), last_entry=str(strategy.index[-1].date()),
                   cumulative_net_excess=float(strategy.nav.iloc[-1] - baseline.nav.iloc[-1]))
    return metrics, strategy.add_prefix("strategy_").join(baseline.add_prefix("baseline_"))


def replay(archive):
    verify_inputs(archive, (BARS, FEATURES, DIRECTIONS, ARCHIVED_SCORES))
    bars = pd.read_parquet(archive / BARS, columns=["date", "code", "open", "close", "unadjusted_close"])
    directions = json.loads((archive / DIRECTIONS).read_text())["directions"]
    fields = list(directions)
    features = pd.read_parquet(archive / FEATURES, columns=["date", "code", "return_5", *fields])
    sessions = calendars.get_calendar(MARKET_CALENDARS["A"], start=bars.date.min(), end=bars.date.max()).sessions
    scored, _, _ = score_horizon(features, fields, sessions, 5, directions)
    archived = pd.read_parquet(archive / ARCHIVED_SCORES, columns=["date", "code", "equal_weight"])
    test = scored.loc[scored.date.ge(TEST_START)].drop(columns="return_5")
    pd.testing.assert_frame_equal(
        test.set_index(["date", "code"]).sort_index(),
        archived.rename(columns={"equal_weight": "score"}).set_index(["date", "code"]).sort_index(),
        check_exact=False, atol=1e-12, rtol=0,
    )

    periods = {
        "validation": sessions[(sessions >= pd.Timestamp(VALIDATION_START)) & (sessions < pd.Timestamp(TEST_START))],
        "viewed_test": sessions[sessions >= pd.Timestamp(TEST_START)],
    }
    result = {"status": "diagnostic", "buy_fee": FEES["A"][0], "sell_fee": FEES["A"][1], "periods": {}}
    equity = {}
    for name, dates in periods.items():
        result["periods"][name], equity[name] = replay_period(bars, scored, dates, name)
    return result, equity


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("--output must be outside the frozen archive")
    result, equity = replay(args.archive)
    args.output.mkdir(parents=True, exist_ok=True)
    for period, frame in equity.items():
        frame.to_csv(args.output / f"{period}-equity.csv")
    payload = json.dumps(result, indent=2, allow_nan=False)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)
