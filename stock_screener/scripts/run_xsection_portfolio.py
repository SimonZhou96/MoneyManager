"""Compare net weekly Top 30 and broad portfolios across A, HK and US."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd

from research.xsection_portfolio import FEES, prepare_prices, simulate, summarize_portfolio
from scripts.build_research_panel import MARKET_CALENDARS

FEE_MULTIPLIERS = (0., .5, 1., 2., 4.)
CANDIDATES = {"top30": None, "buffer_30_36": 36}


def break_even(sweep, fees):
    if sweep[0]["excess_return"] <= 0:
        return {"status": "no_gross_excess"}
    for left, right in zip(sweep, sweep[1:]):
        if right["excess_return"] <= 0:
            fraction = left["excess_return"] / (left["excess_return"] - right["excess_return"])
            multiplier = left["fee_multiplier"] + fraction * (right["fee_multiplier"] - left["fee_multiplier"])
            return {"status": "estimated", "buy_sell_bp": [multiplier * fee * 1e4 for fee in fees]}
    return {"status": "above_tested_range"}


def cost_diagnostics(bars, predictions, sessions, market):
    sweeps = {name: [] for name in CANDIDATES}
    weekly = {}
    prices = prepare_prices(bars, sessions, market)
    for multiplier in FEE_MULTIPLIERS:
        rates = tuple(multiplier * fee for fee in FEES[market])
        broad = simulate(bars, predictions, sessions, market, top_n=None, fees=rates, prepared_prices=prices)
        for name, retain_rank in CANDIDATES.items():
            ranked = simulate(bars, predictions, sessions, market, top_n=30, retain_rank=retain_rank, fees=rates,
                              prepared_prices=prices)
            result = summarize_portfolio(ranked, broad)
            excess = result["strategy"]["total_return"] - result["baseline"]["total_return"]
            sweeps[name].append({"fee_multiplier": multiplier, "excess_return": excess, **result})
            if multiplier == 1:
                weekly[name] = ranked
                weekly["equal_weight"] = broad
    return sweeps, weekly


def run(root):
    output = {}
    for market, calendar_name in MARKET_CALENDARS.items():
        base = root / market
        panel = base / "panel" / f"{market}.parquet"
        scored = base / "xsection" / "predictions.csv"
        if not panel.is_file() or not scored.is_file():
            output[market] = {"status": "missing_input"}
            continue
        bars = pd.read_parquet(panel)
        predictions = pd.read_csv(scored, dtype={"code": str}, parse_dates=["date"])
        calendar = calendars.get_calendar(calendar_name, start=bars.date.min(), end=bars.date.max())
        sweeps, weekly = cost_diagnostics(bars, predictions, calendar.sessions, market)
        result = summarize_portfolio(weekly["top30"], weekly["equal_weight"])
        output[market] = {"status": "evaluated", "fees_buy_sell": FEES[market], **result,
                          "sensitivity": sweeps,
                          "break_even": {name: break_even(sweep, FEES[market]) for name, sweep in sweeps.items()}}
        pd.concat([frame.add_prefix(name + "_") for name, frame in weekly.items()], axis=1).to_csv(
            base / "xsection" / "portfolio_equity.csv")
    (root / "portfolio-summary.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    print(json.dumps(run(parser.parse_args().root), ensure_ascii=False))
