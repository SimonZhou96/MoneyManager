"""Study price-based earnings announcement returns and subsequent drift."""
import numpy as np
import pandas as pd
from scipy.stats import t as student_t

WINDOWS = (20, 40, 60)


def market_adjusted_returns(bars, universe, sessions):
    prices = bars.pivot(index="date", columns="code", values=["open", "close", "volume"]).reindex(sessions)
    opening = prices.open.where(prices.volume.gt(0))
    closing = prices.close
    allowed = (universe.pivot(index="date", columns="code", values="eligible")
               .reindex(index=sessions, columns=closing.columns).fillna(False).astype(bool))
    intraperiod = opening.shift(-1) / opening - 1
    close_change = closing.pct_change(fill_method=None)
    close_benchmark = close_change.where(allowed.shift(1, fill_value=False)).mean(axis=1)
    open_benchmark = intraperiod.where(allowed.shift(1, fill_value=False)).mean(axis=1)
    return close_change.sub(close_benchmark, axis=0), intraperiod.sub(open_benchmark, axis=0)


def replay_events(events, close_excess, open_excess):
    sessions = close_excess.index
    results, curves = [], []
    for event in events.itertuples(index=False):
        if event.code not in close_excess or pd.isna(event.announce_date):
            continue
        side = "left" if event.announce_session == "premarket" else "right"
        anchor = int(sessions.searchsorted(event.announce_date, side=side))
        entry = anchor + 2
        if anchor < 1 or entry >= len(sessions):
            continue
        window = close_excess[event.code].iloc[anchor - 1:entry]
        if window.isna().any():
            continue
        returns = open_excess[event.code].iloc[entry:entry + max(WINDOWS)]
        cumulative = returns.cumsum(skipna=False)
        event_id = getattr(event, "event_id", event.period_end)
        row = {"code": event.code, "event_id": event_id,
               "period_end": event.period_end, "announce_date": event.announce_date,
               "anchor": sessions[anchor], "entry": sessions[entry], "ear": float(window.sum())}
        for days in WINDOWS:
            row[f"car_{days}"] = cumulative.iloc[days - 1] if len(cumulative) >= days else np.nan
        for day, value in enumerate(cumulative, 1):
            if pd.notna(value):
                curves.append({"code": event.code, "event_id": event_id, "period_end": event.period_end,
                               "entry": sessions[entry], "day": day, "car": float(value)})
        results.append(row)
    return pd.DataFrame(results), pd.DataFrame(curves)


def clustered_spread(rows, field):
    tails = rows.loc[rows.quintile.isin([1, 5])].dropna(subset=[field])
    treated = tails.quintile.eq(5).to_numpy()
    counts = {str(group): int(rows.loc[rows.quintile.eq(group), field].count()) for group in range(1, 6)}
    result = {"group_counts": counts, "spread": None, "t_stat": None, "p_value": None}
    if not treated.any() or treated.all():
        return result
    actual = tails[field].to_numpy()
    spread = actual[treated].mean() - actual[~treated].mean()
    result["spread"] = float(spread)
    scores = np.where(treated, (actual - actual[treated].mean()) / treated.sum(),
                      -(actual - actual[~treated].mean()) / (~treated).sum())
    cluster = pd.Series(scores, index=tails.index).groupby(tails.announce_date).sum()
    clusters = len(cluster)
    if clusters > 1 and len(tails) > 2:
        se = np.sqrt((cluster ** 2).sum() * clusters / (clusters - 1) * (len(tails) - 1) / (len(tails) - 2))
        if se > 0:
            result["t_stat"] = float(spread / se)
            result["p_value"] = float(2 * student_t.sf(abs(spread / se), clusters - 1))
    return result
