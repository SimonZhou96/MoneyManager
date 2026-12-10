"""Compare frozen raw and sector/size-neutral scores on identical A-share rows."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import TEST_START, build_factors, daily_ic, normalize, summarize_ic
from research.xsection_portfolio import prepare_prices, simulate, summarize_portfolio
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_models import block_interval


def neutralize(frame, fields):
    """Remove within-industry means, then the daily common within-industry size slope."""
    groups = [frame.date, frame.industry]
    y = frame[fields]
    demeaned = y - y.groupby(groups).transform("mean")
    size = np.log(frame.market_cap)
    within_size = size - size.groupby(groups).transform("mean")
    covariance = demeaned.mul(within_size, axis=0).groupby(frame.date).transform("sum")
    variance = demeaned.notna().mul(within_size.pow(2), axis=0).groupby(frame.date).transform("sum")
    slope = covariance.div(variance.where(variance.gt(0))).fillna(0)
    return demeaned - slope.mul(within_size, axis=0)


def run(market, root, metadata_path):
    base = root / market
    output = base / "neutralization"
    output.mkdir(parents=True, exist_ok=True)
    bars = pd.read_parquet(base / "panel" / f"{market}.parquet")
    metadata = pd.read_csv(metadata_path, dtype={"code": str}, parse_dates=["date"])
    metadata = metadata.loc[metadata.market_cap.gt(0) & metadata.industry.notna()]
    directions = pd.Series(json.loads((base / "xsection/summary.json").read_text())["directions"])
    fields = directions[directions.ne(0)].index.to_list()
    sessions = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max()).sessions
    features = build_factors(bars, sessions).merge(metadata, on=["date", "code"], validate="one_to_one")
    paired = features.loc[features.date.ge(TEST_START)].copy()
    paired[fields] = normalize(paired, fields)
    test_dates = sessions[sessions >= pd.Timestamp(TEST_START)]
    bars_for_test = prepare_prices(bars.loc[bars.date.ge(test_dates[0])], test_dates, market)
    scores = paired[["date", "code", "return_5"]].copy()
    scores["raw"] = paired[fields].fillna(0).mul(directions[fields], axis=1).mean(axis=1)
    scores["neutral"] = neutralize(paired, fields).fillna(0).mul(directions[fields], axis=1).mean(axis=1)
    broad = simulate(None, scores.assign(score=0), test_dates, market, None, prepared_prices=bars_for_test)
    metrics, ics, portfolios = {}, {}, {}
    for key in ("raw", "neutral"):
        ranked = scores.rename(columns={key: "score"})
        ic = daily_ic(ranked, "score", "return_5")
        ics[key] = ic.set_index("date").rank_ic
        strategy = simulate(None, ranked, test_dates, market, 30, prepared_prices=bars_for_test)
        portfolios[key] = strategy.nav
        metrics[key] = {**summarize_ic(ic, test_dates, 5), **summarize_portfolio(strategy, broad)}
    result = {"market": market, "paired_rows": len(scores), "metrics": metrics,
              "ic_improvement_95": block_interval(ics["neutral"] - ics["raw"], 10),
              "weekly_improvement_95": block_interval(portfolios["neutral"].pct_change()
                                                      - portfolios["raw"].pct_change(), 4)}
    scores.to_parquet(output / "scores.parquet", index=False)
    pd.DataFrame(ics).to_csv(output / "daily_ic.csv")
    pd.DataFrame(portfolios).to_csv(output / "portfolio_equity.csv")
    (output / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--metadata-path", required=True, type=Path)
    print(json.dumps(run(**vars(parser.parse_args()))))
