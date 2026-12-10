"""Build reproducible three-market diagnostic panels from the constituent backfill."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd

from scripts.build_research_panel import MARKET_CALENDARS, run as build_panel

END = pd.Timestamp("2025-08-22")
START = pd.Timestamp("2018-01-01")
OHLC = ["open", "high", "low", "close"]
FIELDS = ["date", "code", *OHLC, "volume", "turnover", "unadjusted_close"]
MEMBERSHIP = ["code", "index_code", "effective_from", "effective_to"]


def csv(path):
    return pd.read_csv(path, dtype={"code": str, "index_code": str, "symbol": str})


def adjusted_a(bars, market_root, end=END):
    factors = pd.read_parquet(market_root / "baostock_adjustment_factors.parquet")
    factors = factors.loc[factors.ex_date.le(end)].sort_values(["ex_date", "code"])
    if factors.duplicated(["code", "ex_date"]).any() or not factors.back_factor.gt(0).all():
        raise ValueError("BaoStock 复权因子非正或生效键重复")
    terminal = factors.groupby("code").back_factor.last()
    mapped = pd.merge_asof(bars.sort_values(["date", "code"]), factors, by="code",
                           left_on="date", right_on="ex_date", direction="backward")
    adjustment = mapped.back_factor.fillna(1) / mapped.code.map(terminal).fillna(1)
    mapped[OHLC] = mapped[OHLC].mul(adjustment, axis=0)
    mapped["unadjusted_close"] = mapped.as_traded_close
    return mapped


def consistent_adjusted(bars):
    price_bases = {"split_and_dividend_adjusted", "split_dividend_adjusted"}
    adjusted = bars.loc[bars.price_basis.isin(price_bases)].copy()
    adjusted["unadjusted_close"] = adjusted.as_traded_close
    split_basis = adjusted.volume_basis.eq("yahoo_split_adjusted_shares")
    adjusted.loc[split_basis, "unadjusted_close"] = adjusted.loc[split_basis, "reference_close"]
    # A populated, consistently based turnover is necessary for the liquidity filter.
    trade_value_known = adjusted.turnover.gt(0) | adjusted.unadjusted_close.gt(0)
    adjusted = adjusted.loc[trade_value_known]
    counts = (adjusted.groupby(["code", "source"]).size().rename("bars").reset_index()
              .sort_values(["code", "bars", "source"], ascending=[True, False, True]))
    preferred = counts.drop_duplicates("code")[["code", "source"]]
    return adjusted.merge(preferred, on=["code", "source"], validate="many_to_one")


def known_hk_membership(market_root):
    dated = csv(market_root / "snapshot_price_check.csv")
    dated = dated[["code", "index_code", "date"]]
    dated["date"] = pd.to_datetime(dated.date)
    observed = pd.read_parquet(market_root / "hsi_observed_membership_days.parquet")
    confirmed_dates = dated.loc[dated.index_code.eq("HSI"), "date"]
    combined = pd.concat([dated, observed.loc[~observed.date.isin(confirmed_dates), dated.columns]])
    combined = combined.loc[combined.date.between(START, END)].drop_duplicates()
    sessions = calendars.get_calendar("XHKG", start=START, end=END).sessions
    combined = combined.loc[combined.date.isin(sessions)].sort_values(["code", "index_code", "date"])
    ordinal = pd.Series(range(len(sessions)), index=sessions)
    consecutive = combined.date.map(ordinal)
    same_constituent = combined[["code", "index_code"]].eq(combined[["code", "index_code"]].shift()).all(axis=1)
    segment = (~(same_constituent & consecutive.diff().eq(1))).cumsum()
    blocks = (combined.groupby(["code", "index_code", segment.to_numpy()], sort=False).date
              .agg(effective_from="min", effective_to="max").reset_index())
    blocks["effective_to"] += pd.Timedelta(days=1)
    return blocks[MEMBERSHIP]


def read_inputs(market, backfill, prior, end=END):
    market_root = backfill / market
    sourced = pd.read_parquet(market_root / "bars.parquet")
    sourced = sourced.loc[sourced.date.between(START, end)]
    universe = csv(market_root / "universe.csv")
    if market == "A":
        securities = csv(market_root / "security_master.csv").rename(columns={"symbol": "code"})
        universe = universe.merge(securities[["code", "list_date"]], on="code", how="left")
        universe = universe.rename(columns={"list_date": "listing_date"})
        membership = csv(prior / market / "membership.csv").merge(
            securities[["code", "list_date", "delist_date"]], on="code", how="left")
        for column in ["effective_from", "effective_to", "list_date", "delist_date"]:
            membership[column] = pd.to_datetime(membership[column])
        membership["effective_from"] = membership[["effective_from", "list_date"]].max(axis=1)
        last = membership.delist_date + pd.Timedelta(days=1)
        membership["effective_to"] = membership.effective_to.where(last.isna() | membership.effective_to.le(last), last)
        membership = membership.loc[membership.effective_to.gt(membership.effective_from), MEMBERSHIP]
        prepared = adjusted_a(sourced, market_root, end)
    elif market == "HK":
        membership = known_hk_membership(market_root)
        prepared = consistent_adjusted(sourced)
    else:
        sp500 = csv(market_root / "sp500_release_membership.csv")
        ndx = csv(market_root / "tracker_membership.csv").query("index_code == 'NDX'")
        membership = pd.concat([sp500, ndx], ignore_index=True)
        prepared = consistent_adjusted(sourced)
    return prepared, universe, membership


def run(market, backfill, prior, out):
    market_out = out / market
    market_out.mkdir(parents=True, exist_ok=True)
    prices, universe, membership = read_inputs(market, backfill, prior)
    membership["effective_from"] = pd.to_datetime(membership.effective_from)
    membership["effective_to"] = pd.to_datetime(membership.effective_to).clip(upper=END + pd.Timedelta(days=1))
    membership = membership.loc[membership.effective_to.gt(membership.effective_from), MEMBERSHIP]
    membership.to_csv(market_out / "membership.csv", index=False)
    universe.to_csv(market_out / "universe.csv", index=False)
    prices[FIELDS].to_parquet(market_out / "adjusted-bars.parquet", index=False)
    audit = {"market": market, "source_counts": prices.source.value_counts().to_dict(),
             "membership_intervals": len(membership), "membership_codes": membership.code.nunique(),
             "codes_without_admitted_prices": sorted(set(membership.code) - set(prices.code)),
             "study_end": str(END.date()), "status": "expanded_diagnostic"}
    (market_out / "inputs-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n")
    return build_panel(market, market_out / "adjusted-bars.parquet", market_out / "universe.csv",
                       "backfill_expanded_diagnostic", market_out / "panel", START,
                       membership_path=market_out / "membership.csv")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--backfill", type=Path, required=True)
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.market, args.backfill, args.prior, args.out)
    print(json.dumps({"accepted_rows": result["accepted_rows"], "eligibility": result["universe_reason_counts"]}))
