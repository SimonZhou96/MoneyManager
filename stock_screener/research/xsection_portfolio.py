"""Weekly open-to-open, long-only portfolio simulation at explicit costs."""

import numpy as np
import pandas as pd

FEES = {"A": (.00125, .00175), "HK": (.0023, .0023), "US": (.0005, .0005)}


def opening_restrictions(prices, previous_close, market):
    priced = prices.notna() & prices.gt(0)
    if market != "A":
        return priced, priced
    change = prices / previous_close - 1
    thresholds = pd.Series([.198 if str(code).startswith(("300", "688")) else .098
                            for code in prices.index], index=prices.index)
    return priced & change.lt(thresholds), priced & change.gt(-thresholds)


def select_targets(rank, units, top_n, retain_rank=None):
    if top_n is None:
        return rank
    retained = [] if retain_rank is None else [
        code for code in rank[:retain_rank] if units.get(code, 0) > 0
    ][:top_n]
    kept = set(retained)
    return (retained + [code for code in rank if code not in kept])[:top_n]


def prepare_prices(bars, sessions, market):
    prices = bars.pivot(index="date", columns="code", values=["open", "close"]).reindex(sessions)
    opening, closing = prices.open, prices.close
    marks = opening.combine_first(closing.ffill().shift())
    if market == "A":
        prices_raw = bars.assign(raw_open=bars.open * bars.unadjusted_close / bars.close)
        raw = prices_raw.pivot(index="date", columns="code",
                               values=["raw_open", "unadjusted_close"]).reindex(sessions)
        trade_open, trade_prev = raw.raw_open, raw.unadjusted_close.shift()
    else:
        trade_open, trade_prev = opening, closing.shift()
    return opening, marks, trade_open, trade_prev


def signal_days(sessions, frequency):
    weeks = sessions.to_period("W-FRI")
    periods = {"weekly": weeks, "fortnightly": weeks.asi8 // 2, "monthly": sessions.to_period("M")}
    return pd.Series(sessions).groupby(periods[frequency]).last()


def simulate(bars, predictions, sessions, market, top_n, *, retain_rank=None, fees=None,
             frequency="weekly", target_selector=None, prepared_prices=None, valuation_sessions=None,
             opening_eligibility=None):
    opening, marks, trade_open, trade_prev = (
        prepare_prices(bars, sessions, market) if prepared_prices is None else prepared_prices
    )
    signals = signal_days(sessions, frequency)
    direction = {date: group.sort_values(["score", "code"], ascending=[False, True]).code.tolist()
                 for date, group in predictions.groupby("date")}
    cash, units = 1., pd.Series(0., index=opening.columns)
    records = []
    valuations = iter(()) if valuation_sessions is None else iter(sorted(set(valuation_sessions)))
    valuation = next(valuations, None)

    def add_valuations(before):
        nonlocal valuation
        while valuation is not None and (before is None or valuation < before):
            nav = float(cash + (units * marks.loc[valuation].fillna(0)).sum())
            records.append({"entry": valuation, "nav": nav, "cost": 0., "turnover": 0.})
            valuation = next(valuations, None)

    buy_rate, sell_rate = FEES[market] if fees is None else fees
    for signal in signals:
        rank = direction.get(signal)
        if not rank or signal == sessions[-1]:
            continue
        entry = sessions[sessions.get_loc(signal) + 1]
        add_valuations(entry)
        mark = marks.loc[entry].fillna(0)
        price = opening.loc[entry]
        raw_price, reference = trade_open.loc[entry], trade_prev.loc[entry]
        buyable, sellable = (opening_restrictions(raw_price, reference, market) if opening_eligibility is None
                             else opening_eligibility(entry, raw_price, reference))
        buyable &= price.notna()
        sellable &= price.notna()
        positions = units * mark
        wealth = float(cash + positions.sum())
        selected = (select_targets(rank, units, top_n, retain_rank) if target_selector is None
                    else target_selector(signal, rank, units))
        desired = pd.Series(0., index=units.index)
        if len(selected):
            desired.loc[selected] = wealth / len(selected)
        sells = (positions - desired).clip(lower=0).where(sellable, 0.)
        cash += float(sells.sum() * (1 - sell_rate))
        units -= sells.div(price).fillna(0.)
        buys = (desired - positions).clip(lower=0).where(buyable, 0.)
        required = float(buys.sum() * (1 + buy_rate))
        if required > cash and required > 0:
            buys *= max(cash, 0.) / required
        cash = max(cash - float(buys.sum() * (1 + buy_rate)), 0.)
        units += buys.div(price).fillna(0.)
        cost = float(sells.sum() * sell_rate + buys.sum() * buy_rate)
        records.append({"entry": entry, "nav": wealth - cost, "cost": cost,
                        "turnover": float(buys.sum() + sells.sum()) / wealth,
                        "targets": len(selected), "eligible": len(rank)})
        if valuation == entry:
            valuation = next(valuations, None)
    add_valuations(None)
    columns = ["entry", "nav", "cost", "turnover", "targets", "eligible"]
    return pd.DataFrame(records, columns=columns).set_index("entry")


def summarize_portfolio(ranked, broad, periods_per_year=52):
    returns = pd.DataFrame({"strategy": ranked.nav.pct_change(), "baseline": broad.nav.pct_change()}).dropna()
    excess = returns.strategy - returns.baseline
    excess_sd = excess.std()
    result = {"weeks": len(returns), "net_ir": float(np.sqrt(periods_per_year) * excess.mean() / excess_sd)
              if np.isfinite(excess_sd) and excess_sd > 0 else None}
    for name, frame in (("strategy", ranked), ("baseline", broad)):
        result[name] = {
            "total_return": float(frame.nav.iloc[-1] - 1),
            "max_drawdown": float((frame.nav / frame.nav.cummax().clip(lower=1) - 1).min()),
            "mean_targets": float(frame.targets.mean()),
            "mean_turnover": float(frame.turnover.mean()),
        }
    return result
