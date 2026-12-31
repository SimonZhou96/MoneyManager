"""H37-LIVE 完整体检：数据核查、同区间基准、归因、bootstrap、稳定性和压力测试。

仅做历史事后研究，不修改生产代码、线上配置、提醒、live.json 或原 D40。
默认读取原 D40 和独立扩展副本，并把结果写到 docs/h37-healthcheck/。

用法（仓库根目录）：
    PYTHONPATH=stock_screener python3 stock_screener/scripts/run_h37_live_healthcheck.py \
      --original /path/to/H37/reg/raw/4h.csv \
      --extended stock_screener/data/research/archives/H37/reg_ext_20261231/raw/4h.csv
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


STOCK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(STOCK_ROOT) not in sys.path:
    sys.path.insert(0, str(STOCK_ROOT))

from scripts.run_h37_bottom import build_entries  # noqa: E402
from scripts.run_h37_fakeout import prepare, run_trades  # noqa: E402
from scripts.run_h37_regime import ema  # noqa: E402


WARMUP = 300
COST = 0.0026
HALF_COST = 0.0013
STOP = 0.08
SEED = 37
BOOTSTRAP_DRAWS = 5000
BOOTSTRAP_BLOCKS = (20, 60)
INITIAL_CAPITAL = 10_000.0
PAIR_COST = 0.0013  # 每边 10bp 手续费 + 3bp 固定滑点


@dataclass
class Trade:
    p: int
    b: int
    q: int
    hold_bars: int
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    kind: str
    exit_reason: str
    net: float
    closed: bool = True


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def iso(ts: pd.Timestamp | datetime | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    else:
        t = t.tz_convert("UTC")
    return t.isoformat()


def cst(ts: pd.Timestamp | datetime | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    return pd.Timestamp(ts).tz_convert("Asia/Shanghai").isoformat()


def json_clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): json_clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if not math.isfinite(float(value)) else float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, pd.Timestamp):
        return iso(value)
    return value


def write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(json_clean(obj), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_h4(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    required = {"open_time", "open", "high", "low", "close", "volume", "close_time", "taker_base"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"{path} 缺少字段: {sorted(missing)}")
    df = df.copy()
    df["open_ts"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df["close_ts"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
    df = df.sort_values("open_ts").drop_duplicates("open_ts", keep="last")
    df = df.set_index("open_ts", drop=False)
    for col in ("open", "high", "low", "close", "volume", "taker_base"):
        df[col] = pd.to_numeric(df[col], errors="raise")
    return df


def gap_stats(index: pd.DatetimeIndex, start_row: int = 0) -> dict[str, Any]:
    t = pd.Series(index)
    d = t.diff().iloc[start_row:]
    gaps = d[d > pd.Timedelta(hours=4)]
    items = []
    for pos, delta in gaps.items():
        missing = int(delta / pd.Timedelta(hours=4) - 1)
        items.append({
            "prev_open_utc": iso(index[pos - 1]),
            "next_open_utc": iso(index[pos]),
            "prev_open_cst": cst(index[pos - 1]),
            "next_open_cst": cst(index[pos]),
            "missing_bars": missing,
        })
    return {
        "n_gaps": len(items),
        "missing_bars": int(sum(x["missing_bars"] for x in items)),
        "max_single_gap": int(max((x["missing_bars"] for x in items), default=0)),
        "gaps": items,
    }


def latest_closed_bar(now: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    # A 4h bar opening at t closes at t+4h (minus 1ms). The latest closed bar's open is
    # the current 4h bucket minus two buckets.
    bucket = now.floor("4h")
    open_ts = bucket - pd.Timedelta(hours=4)
    return open_ts, open_ts + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)


def fetch_to_copy(path: Path, last_open: pd.Timestamp, latest_closed: pd.Timestamp) -> int:
    """Append missing closed bars to an independent copy only (never original D40)."""
    start_ms = int((last_open + pd.Timedelta(hours=4)).timestamp() * 1000)
    end_ms = int((latest_closed + pd.Timedelta(hours=8) - pd.Timedelta(milliseconds=1)).timestamp() * 1000)
    url = "https://data-api.binance.vision/api/v3/klines"
    rows: list[list[Any]] = []
    cursor = start_ms
    while cursor <= end_ms:
        query = f"{url}?symbol=BTCUSDT&interval=4h&startTime={cursor}&endTime={end_ms}&limit=1000"
        raw = subprocess.run(["curl", "-sS", "--fail", "-m", "30", query], check=True, capture_output=True).stdout
        batch = json.loads(raw)
        if not batch:
            break
        rows.extend(batch)
        cursor = int(batch[-1][0]) + 1
        if len(batch) < 1000:
            break
    if not rows:
        return 0
    cols = ["open_time", "open", "high", "low", "close", "volume", "close_time",
            "quote_volume", "trades", "taker_base", "taker_quote"]
    new = pd.DataFrame([r[:11] for r in rows], columns=cols)
    new = new[pd.to_numeric(new["close_time"], errors="coerce") < int(time.time() * 1000)]
    new = new[pd.to_numeric(new["open_time"], errors="coerce") > int(last_open.timestamp() * 1000)]
    new = new.drop_duplicates("open_time").sort_values("open_time")
    if new.empty:
        return 0
    existing = pd.read_csv(path)
    combined = pd.concat([existing, new], ignore_index=True)
    combined.to_csv(path, index=False)
    return len(new)


def audit_data(original_path: Path, extended_path: Path, fetch: bool) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    now = pd.Timestamp.now(tz="UTC")
    latest_open, latest_close = latest_closed_bar(now)
    original_hash_start = sha256(original_path)
    original = load_h4(original_path)
    extended = load_h4(extended_path)
    fetch_performed = 0
    if extended.index[-1] < latest_open:
        if not fetch:
            raise RuntimeError(
                f"扩展副本最后 open={extended.index[-1]} 落后于最新已收盘 {latest_open}；"
                "确认需要更新时加 --fetch，仅更新独立副本。"
            )
        fetch_performed = fetch_to_copy(extended_path, extended.index[-1], latest_open)
        extended = load_h4(extended_path)
    original_hash_end = sha256(original_path)
    if original_hash_start != original_hash_end:
        raise AssertionError("原 D40 在运行中发生变化")
    if extended.index[-1] < latest_open:
        raise AssertionError("扩展副本仍落后于最新已收盘 4h 柱")

    # Original D40 must be an exact observation prefix of the independent extended copy.
    common = extended.reindex(original.index)
    prefix_cols = ["open", "high", "low", "close", "volume", "taker_base"]
    prefix_match = bool(common[prefix_cols].notna().all().all() and np.allclose(
        common[prefix_cols].to_numpy(), original[prefix_cols].to_numpy(), rtol=0, atol=1e-9
    ))
    if not prefix_match:
        raise AssertionError("扩展副本非原 D40 的连续追加副本")

    original_gaps = gap_stats(original.index)
    extended_gaps = gap_stats(extended.index)
    new_part = extended.loc[extended.index > original.index[-1]]
    new_gaps = gap_stats(new_part.index) if len(new_part) > 1 else {"n_gaps": 0, "missing_bars": 0, "max_single_gap": 0, "gaps": []}
    if len(new_part) > 1:
        first_delta = new_part.index[0] - original.index[-1]
        if first_delta != pd.Timedelta(hours=4):
            new_gaps["n_gaps"] += 1
            new_gaps["missing_bars"] += int(first_delta / pd.Timedelta(hours=4) - 1)
            new_gaps["max_single_gap"] = max(new_gaps["max_single_gap"], int(first_delta / pd.Timedelta(hours=4) - 1))

    audit = {
        "checked_at_utc": iso(now),
        "checked_at_cst": cst(now),
        "latest_closed_open_utc": iso(latest_open),
        "latest_closed_open_cst": cst(latest_open),
        "latest_closed_close_utc": iso(latest_close),
        "latest_closed_close_cst": cst(latest_close),
        "original_path": str(original_path),
        "original_sha256_before": original_hash_start,
        "original_sha256_after": original_hash_end,
        "original_unchanged": original_hash_start == original_hash_end,
        "original_rows": len(original),
        "original_last_open_utc": iso(original.index[-1]),
        "extended_path": str(extended_path),
        "extended_sha256": sha256(extended_path),
        "extended_rows": len(extended),
        "extended_first_open_utc": iso(extended.index[0]),
        "extended_last_open_utc": iso(extended.index[-1]),
        "extended_last_open_cst": cst(extended.index[-1]),
        "extended_last_close_utc": iso(extended.iloc[-1]["close_ts"]),
        "extended_last_close_cst": cst(extended.iloc[-1]["close_ts"]),
        "fetch_performed_rows": fetch_performed,
        "freshness_stale_bars": 0,
        "duplicates": int(extended.index.duplicated().sum()),
        "all_open_times_4h_aligned": bool(((extended.index.asi8 % (4 * 3600 * 1_000_000_000)) == 0).all()),
        "original_gap_stats": original_gaps,
        "extended_gap_stats": extended_gaps,
        "original_prefix_matches_extended": prefix_match,
        "extended_rows_after_original_last": len(new_part),
        "added_segment_gap_stats": new_gaps,
        "source": "Binance public klines data-api.binance.vision",
    }

    gaps = pd.DataFrame(extended_gaps["gaps"])
    if not gaps.empty:
        gaps.insert(0, "gap_id", np.arange(1, len(gaps) + 1))
    return original, extended, {"audit": audit, "gaps": gaps}


def cross_below(close: pd.Series, ma: pd.Series) -> np.ndarray:
    below = close < ma
    return (below & ~below.shift(1, fill_value=True) & ma.notna()).to_numpy()


def entries_for(h4: pd.DataFrame, sma_n: int = 20, ema_n: int = 50) -> pd.DataFrame:
    base = build_entries(h4)
    if sma_n == 20 and ema_n == 50:
        return base
    c = h4["close"]
    taker = h4["taker_base"] / h4["volume"]
    sma = c.rolling(sma_n).mean()
    ema_n_series = ema(c, ema_n)
    a1 = (sma > ema_n_series) & (sma.shift() <= ema_n_series.shift()) & (taker > 0.5)
    out = base.copy()
    out["A1"] = a1.fillna(False)
    return out.fillna(False)


def replay(
    h4: pd.DataFrame,
    entries: pd.DataFrame,
    *,
    sma_n: int = 20,
    stop_pct: float = STOP,
    cost: float = COST,
    entry_delay: int = 0,
    stop_on_open_gap: bool = False,
    include_open: bool = True,
) -> tuple[pd.DataFrame, pd.Series]:
    """完整账户重放。entry_delay=0 为次根开盘买入，1 为无条件延后一根。"""
    o = h4["open"].to_numpy(float)
    low = h4["low"].to_numpy(float)
    close = h4["close"].to_numpy(float)
    ma = cross_below(h4["close"], h4["close"].rolling(sma_n).mean())
    flags = (entries["A1"].to_numpy(bool) | entries["A6"].to_numpy(bool)).copy()
    flags[:WARMUP] = False
    a6 = entries["A6"].to_numpy(bool)
    n = len(h4)
    half = cost / 2.0
    busy = -1
    eq = 1.0
    path = np.full(n, np.nan)
    rows: list[Trade] = []

    for p in np.flatnonzero(flags):
        b = int(p) + 1 + entry_delay
        if b <= busy or b >= n - 1:
            continue
        entry = float(o[b])
        stop_price = entry * (1.0 - stop_pct)
        res = None
        for q in range(b, n - 1):
            if low[q] <= stop_price:
                fill = min(float(o[q]), stop_price) if stop_on_open_gap else stop_price
                res = (fill / entry - 1.0 - cost, q, "8%止损", True, fill)
                break
            if ma[q]:
                fill = float(o[q + 1])
                res = (fill / entry - 1.0 - cost, q, "收盘跌破SMA20", True, fill)
                break
        if res is None:
            if not include_open:
                continue
            q = n - 1
            fill = float(close[q])
            res = (fill / entry - 1.0 - cost, q, "期末未平（最后收盘估值）", False, fill)

        net, q, reason, closed, fill = res
        if closed:
            path[b:q] = eq * (close[b:q] / entry - half)
            eq *= 1.0 + net
            path[q] = eq
        else:
            path[b:q] = eq * (close[b:q] / entry - half)
            path[q] = eq * (1.0 + net)
            eq *= 1.0 + net
        busy = q
        exit_ts = h4.iloc[q]["close_ts"] if reason == "8%止损" else h4.index[q + 1] if q + 1 < n else h4.iloc[q]["close_ts"]
        rows.append(Trade(
            p=int(p),
            b=int(b),
            q=int(q),
            hold_bars=int(q - b + 1),
            entry_time=iso(h4.index[b]),
            exit_time=iso(exit_ts),
            entry_price=entry,
            exit_price=float(fill),
            kind="A6" if bool(a6[p]) else "A1",
            exit_reason=reason,
            net=float(net),
            closed=bool(closed),
        ))
        if not closed:
            break
    curve = pd.Series(path, index=h4.index).ffill().fillna(1.0)
    return pd.DataFrame([asdict(x) for x in rows]), curve


def existing_curve_metrics(curve: pd.Series) -> dict[str, float]:
    c = curve.iloc[WARMUP:]
    daily = c.resample("D").last().dropna().pct_change().dropna()
    return {
        "sharpe": float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else np.nan,
        "max_drawdown": float((c / c.cummax() - 1).min()),
        "account_return": float(c.iloc[-1] - 1.0),
    }


def daily_last_positions(index: pd.DatetimeIndex) -> list[int]:
    positions: dict[Any, int] = {}
    for pos, date in enumerate(index[WARMUP:].date, start=WARMUP):
        positions[date] = pos
    return list(positions.values())


def daily_nav_from_curve(curve: pd.Series) -> pd.Series:
    start = pd.Timestamp(curve.index[WARMUP])
    pos = daily_last_positions(curve.index)
    # Use one UTC day-end timestamp for every series.  The 2018-02-08 short bar
    # closes at 00:28, so using close_time here would misalign the benchmark rows.
    end_ts = pd.DatetimeIndex([curve.index[i].normalize() for i in pos]) + pd.Timedelta(hours=23, minutes=59, seconds=59, milliseconds=999)
    end = pd.Series(curve.iloc[pos].to_numpy(float), index=pd.DatetimeIndex(end_ts))
    return pd.concat([pd.Series([float(curve.iloc[WARMUP])], index=pd.DatetimeIndex([start])), end]).sort_index()


def benchmark_navs(h4: pd.DataFrame, h37_curve: pd.Series) -> dict[str, pd.Series]:
    start = pd.Timestamp(h4.index[WARMUP])
    pos = daily_last_positions(h4.index)
    daily_ts = pd.DatetimeIndex([h4.index[i].normalize() for i in pos]) + pd.Timedelta(hours=23, minutes=59, seconds=59, milliseconds=999)
    close_daily = pd.Series(h4["close"].iloc[pos].to_numpy(float), index=daily_ts)
    start_open = float(h4["open"].iloc[WARMUP])
    day_idx = close_daily.index

    # 100% BTC buy-and-hold: buy at performance-start open, sell at final observed daily close.
    hold_daily = (1.0 - HALF_COST) * close_daily / start_open
    hold_daily.iloc[-1] *= 1.0 - HALF_COST
    hold_nav = pd.concat([pd.Series([1.0], index=pd.DatetimeIndex([start])), hold_daily]).sort_index()

    # 25% BTC + 75% cash, daily UTC rebalance at unchanged target weight; 13bp per side on traded notional.
    w = 0.25
    returns = np.r_[float(close_daily.iloc[0] / start_open - 1.0), close_daily.pct_change().dropna().to_numpy()]
    nav = 1.0 - w * HALF_COST  # initial 25% BTC purchase cost
    vals = [1.0]
    for i, r in enumerate(returns):
        nav_pre = nav * (1.0 + w * float(r))
        pre_w = w * (1.0 + float(r)) / (w * (1.0 + float(r)) + (1.0 - w))
        if i == len(returns) - 1:
            # Final liquidation, no point paying to rebalance first.
            nav = nav_pre * (1.0 - pre_w * HALF_COST)
        else:
            turnover = abs(pre_w - w)
            nav = nav_pre * (1.0 - turnover * HALF_COST)
        vals.append(float(nav))
    lowrisk_nav = pd.Series(vals, index=pd.DatetimeIndex([start]).append(day_idx)).sort_index()

    return {
        "H37-LIVE": daily_nav_from_curve(h37_curve),
        "BTC Hold": hold_nav,
        "25% BTC + 75% Cash": lowrisk_nav,
    }


def monthly_returns(nav: pd.Series) -> pd.Series:
    m = nav.resample("ME").last().dropna()
    if m.empty:
        return m
    r = m.pct_change()
    r.iloc[0] = m.iloc[0] / nav.iloc[0] - 1.0
    return r


def drawdown_info(nav: pd.Series) -> dict[str, Any]:
    dd = nav / nav.cummax() - 1.0
    trough_idx = dd.idxmin()
    trough_val = dd.min()
    pre = nav.loc[:trough_idx]
    peak_val = pre.max()
    peak_idx = pre[pre == peak_val].index[-1]
    after = nav.loc[trough_idx:]
    rec = after[after >= peak_val]
    recovery_idx = rec.index[0] if len(rec) else None

    # Longest underwater period: peak date to full recovery or sample end.
    longest_days = 0.0
    longest_start = None
    longest_end = None
    longest_unresolved = False
    running_peak = nav.iloc[0]
    peak_date = nav.index[0]
    underwater = False
    for ts, value in nav.iloc[1:].items():
        if value >= running_peak:
            if underwater:
                days = (ts - peak_date).total_seconds() / 86400.0
                if days > longest_days:
                    longest_days, longest_start, longest_end, longest_unresolved = days, peak_date, ts, False
            running_peak = value
            peak_date = ts
            underwater = False
        else:
            underwater = True
    if underwater:
        days = (nav.index[-1] - peak_date).total_seconds() / 86400.0
        if days > longest_days:
            longest_days, longest_start, longest_end, longest_unresolved = days, peak_date, nav.index[-1], True

    return {
        "max_drawdown": float(trough_val),
        "peak_time": iso(peak_idx),
        "trough_time": iso(trough_idx),
        "recovery_time": iso(recovery_idx) if recovery_idx is not None else None,
        "drawdown_recovered": recovery_idx is not None,
        "longest_underwater_days": float(longest_days),
        "longest_underwater_start": iso(longest_start),
        "longest_underwater_end": iso(longest_end),
        "longest_underwater_unresolved": bool(longest_unresolved),
        "dd_series": dd,
    }


def nav_metrics(nav: pd.Series) -> dict[str, Any]:
    r = nav.pct_change().dropna()
    total = float(nav.iloc[-1] / nav.iloc[0] - 1.0)
    years = (nav.index[-1] - nav.index[0]).total_seconds() / 86400.0 / 365.0
    cagr = float((1.0 + total) ** (1.0 / years) - 1.0) if years > 0 else np.nan
    vol = float(r.std(ddof=1) * np.sqrt(365)) if len(r) > 1 else np.nan
    sh = float(r.mean() / r.std(ddof=1) * np.sqrt(365)) if len(r) > 1 and r.std(ddof=1) > 0 else np.nan
    downside = float(np.sqrt(np.mean(np.minimum(r.to_numpy(), 0.0) ** 2)) * np.sqrt(365)) if len(r) else np.nan
    sortino = float((r.mean() * 365.0) / downside) if downside and downside > 0 else np.nan
    dd = drawdown_info(nav)
    maxdd = dd["max_drawdown"]
    calmar = float(cagr / abs(maxdd)) if maxdd < 0 else np.nan
    mr = monthly_returns(nav)
    pos = mr > 0
    longest_neg = 0
    cur = 0
    for x in mr.to_numpy():
        if x < 0:
            cur += 1
            longest_neg = max(longest_neg, cur)
        else:
            cur = 0
    out = {
        "start": iso(nav.index[0]),
        "end": iso(nav.index[-1]),
        "days_calendar": float(years * 365.0),
        "cumulative_return": total,
        "cagr": cagr,
        "annual_volatility": vol,
        "sharpe": sh,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown": maxdd,
        "max_dd_peak": dd["peak_time"],
        "max_dd_trough": dd["trough_time"],
        "max_dd_recovery": dd["recovery_time"],
        "max_dd_recovered": dd["drawdown_recovered"],
        "recovery_days": (
            (pd.Timestamp(dd["recovery_time"]) - pd.Timestamp(dd["trough_time"])).total_seconds() / 86400.0
            if dd["recovery_time"] else None
        ),
        "max_dd_duration_days": (
            (pd.Timestamp(dd["recovery_time"]) - pd.Timestamp(dd["peak_time"])).total_seconds() / 86400.0
            if dd["recovery_time"] else
            (nav.index[-1] - pd.Timestamp(dd["peak_time"])).total_seconds() / 86400.0
        ),
        "longest_underwater_days": dd["longest_underwater_days"],
        "longest_underwater_start": dd["longest_underwater_start"],
        "longest_underwater_end": dd["longest_underwater_end"],
        "longest_underwater_unresolved": dd["longest_underwater_unresolved"],
        "monthly_win_rate": float(pos.mean()) if len(mr) else np.nan,
        "months": int(len(mr)),
        "positive_months": int(pos.sum()),
        "best_month": float(mr.max()) if len(mr) else np.nan,
        "worst_month": float(mr.min()) if len(mr) else np.nan,
        "longest_monthly_losing_streak": int(longest_neg),
    }
    return out


def trade_metrics(trades: pd.DataFrame) -> dict[str, Any]:
    if trades.empty:
        return {k: np.nan for k in ("n", "wins", "losses", "win_rate", "avg_win", "avg_loss", "payoff",
                                    "net_expectancy", "profit_factor", "simple_sum", "compound_return", "avg_hold_days")}
    net = trades.loc[trades["closed"], "net"].to_numpy(float)
    wins = net[net > 0]
    losses = net[net <= 0]
    return {
        "n": int(len(net)),
        "wins": int(len(wins)),
        "losses": int(len(losses)),
        "win_rate": float(len(wins) / len(net)) if len(net) else np.nan,
        "avg_win": float(wins.mean()) if len(wins) else np.nan,
        "avg_loss": float(losses.mean()) if len(losses) else np.nan,
        "payoff": float(wins.mean() / abs(losses.mean())) if len(wins) and len(losses) else np.nan,
        "net_expectancy": float(net.mean()) if len(net) else np.nan,
        "profit_factor": float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() < 0 else np.nan,
        "simple_sum": float(net.sum()),
        "compound_return": float(np.prod(1.0 + net) - 1.0),
        "avg_hold_days": float(trades.loc[trades["closed"], "hold_bars"].mean() / 6.0) if len(net) else np.nan,
    }


def in_market_stats(trades: pd.DataFrame, h4: pd.DataFrame, nav: pd.Series) -> dict[str, Any]:
    held_dates: set[Any] = set()
    total_hold_bars = 0
    for row in trades.itertuples(index=False):
        total_hold_bars += int(row.hold_bars)
        # A stop is inside bar q; MA exit is at q+1 open. In both cases bar q belongs to holding.
        for i in range(int(row.b), min(int(row.q), len(h4) - 1) + 1):
            held_dates.add(h4.index[i].date())
    total_dates = {pd.Timestamp(x).date() for x in nav.index}
    return {
        "held_calendar_days": int(len(held_dates & total_dates)),
        "total_calendar_days": int(len(total_dates)),
        "in_market_day_ratio": float(len(held_dates & total_dates) / len(total_dates)) if total_dates else np.nan,
        "sum_holding_days": float(total_hold_bars / 6.0),
        "total_holding_days_ratio": float((total_hold_bars / 6.0) / len(total_dates)) if total_dates else np.nan,
    }


def yearly_table(navs: dict[str, pd.Series]) -> pd.DataFrame:
    rows = []
    years = sorted({x.year for nav in navs.values() for x in nav.index})
    for name, nav in navs.items():
        prev = float(nav.iloc[0])
        for year in years:
            part = nav[nav.index.year == year]
            if part.empty:
                continue
            start_ts = pd.Timestamp(f"{year}-01-01T00:00:00Z")
            end_ts = pd.Timestamp(f"{year + 1}-01-01T00:00:00Z")
            end_val = float(part.iloc[-1])
            ret = end_val / prev - 1.0
            # Include prior year-end for the first day's return; the initial partial
            # year has no synthetic flat period before its first observation.
            if year == nav.index[0].year:
                ynav = part.copy()
            else:
                ynav = pd.concat([pd.Series([prev], index=[start_ts]), part])
            r = ynav.pct_change().dropna()
            sh = float(r.mean() / r.std(ddof=1) * np.sqrt(365)) if len(r) > 1 and r.std(ddof=1) > 0 else np.nan
            dd = float((ynav / ynav.cummax() - 1.0).min())
            rows.append({"series": name, "year": int(year), "return": ret, "sharpe_daily": sh, "max_drawdown": dd, "n_days": int(len(part))})
            prev = end_val
    return pd.DataFrame(rows)


def rolling_12m_table(navs: dict[str, pd.Series]) -> pd.DataFrame:
    idx = navs["H37-LIVE"].index
    out = pd.DataFrame(index=idx)
    for name, nav in navs.items():
        left = nav.reindex(idx, method="ffill")
        base = left.reindex(left.index - pd.Timedelta(days=365), method="pad").to_numpy()
        out[name] = left.to_numpy() / base - 1.0
    return out


def regime_states(h4: pd.DataFrame) -> pd.Series:
    daily_close = h4["close"].resample("D").last().dropna()
    high365 = daily_close.rolling(365, min_periods=365).max()
    state = pd.Series("insufficient", index=daily_close.index, dtype=object)
    ready = high365.notna()
    state.loc[ready & (daily_close >= 0.8 * high365)] = "bull"
    state.loc[ready & (daily_close < 0.8 * high365)] = "bear"
    return state


def regime_summary(navs: dict[str, pd.Series], h4: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    states = regime_states(h4)
    # Return on date D is classified by the prior day's close state (no same-day lookahead).
    prior_state = states.shift(1)
    rows = []
    for state in ("bull", "bear"):
        for name, nav in navs.items():
            r = nav.pct_change().dropna()
            dates = pd.DatetimeIndex([pd.Timestamp(x).normalize() for x in r.index])
            st = prior_state.reindex(dates, method="ffill").to_numpy()
            sel = r.iloc[np.where(st == state)[0]]
            cum = float(np.prod(1.0 + sel.to_numpy()) - 1.0) if len(sel) else np.nan
            sh = float(sel.mean() / sel.std(ddof=1) * np.sqrt(365)) if len(sel) > 1 and sel.std(ddof=1) > 0 else np.nan
            rows.append({"regime": state, "series": name, "n_days": int(len(sel)), "cumulative_return": cum, "sharpe": sh})
    # Daily state counts, meaningful on dates with 365 days of history.
    counts = []
    for state in ("insufficient", "bull", "bear"):
        ss = states[states == state]
        counts.append({"regime": state, "n_days": int(len(ss)), "first": iso(ss.index[0]) if len(ss) else None, "last": iso(ss.index[-1]) if len(ss) else None})
    return pd.DataFrame(rows), pd.DataFrame(counts)


def attribution_table(trades: pd.DataFrame) -> pd.DataFrame:
    t = trades[trades["closed"]].copy()
    t["entry_time_ts"] = pd.to_datetime(t["entry_time"], utc=True)
    t["entry_year"] = t["entry_time_ts"].dt.year
    rows = []
    for dim, series in (("kind", t["kind"]), ("entry_year", t["entry_year"])):
        for group, g in t.groupby(series, sort=True):
            net = g["net"].to_numpy(float)
            rows.append({"dimension": dim, "group": str(int(group) if dim == "entry_year" else group),
                         "n": int(len(g)), "wins": int((net > 0).sum()), "losses": int((net <= 0).sum()),
                         "win_rate": float((net > 0).mean()),
                         "simple_net_sum": float(net.sum()), "mean_net": float(net.mean()),
                         "compound_return": float(np.prod(1.0 + net) - 1.0)})
    net = t["net"].to_numpy(float)
    wins = np.sort(net[net > 0])[::-1]
    for k in (1, 5, 10):
        top = wins[:k]
        rows.append({"dimension": "top_winners_simple", "group": f"top{k}", "n": int(k), "wins": int(k), "losses": 0,
                     "win_rate": 1.0, "simple_net_sum": float(top.sum()), "mean_net": float(top.mean()),
                     "compound_return": float(np.prod(1.0 + top) - 1.0)})
    rows.append({"dimension": "total", "group": "closed", "n": int(len(t)),
                 "wins": int((net > 0).sum()), "losses": int((net <= 0).sum()), "win_rate": float((net > 0).mean()),
                 "simple_net_sum": float(net.sum()), "mean_net": float(net.mean()),
                 "compound_return": float(np.prod(1.0 + net) - 1.0)})
    return pd.DataFrame(rows)


def replay_trade_sequence(
    h4: pd.DataFrame,
    trades: list[dict[str, Any]],
    *,
    cost: float = COST,
    stop_pct: float = STOP,
) -> tuple[pd.DataFrame, pd.Series]:
    close = h4["close"].to_numpy(float)
    n = len(h4)
    half = cost / 2.0
    path = np.full(n, np.nan)
    eq = 1.0
    rows = []
    busy = -1
    for tr in sorted(trades, key=lambda x: x["b"]):
        b, q = int(tr["b"]), int(tr["q"])
        if b <= busy or q < b or q >= n:
            continue
        net = float(tr.get("stress_net", tr["net"]))
        entry = float(tr["entry_price"])
        path[b:q] = eq * (close[b:q] / entry - half)
        eq *= 1.0 + net
        path[q] = eq
        busy = q
        nr = dict(tr)
        nr["net"] = net
        rows.append(nr)
    curve = pd.Series(path, index=h4.index).ffill().fillna(1.0)
    return pd.DataFrame(rows), curve


def remove_top_winners(h4: pd.DataFrame, trades: pd.DataFrame, k: int) -> tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    order = trades.sort_values("net", ascending=False).index.to_numpy()
    removed = set(order[:k].tolist())
    kept = trades.loc[~trades.index.isin(removed)].copy()
    keep_dict = kept.to_dict("records")
    tt, curve = replay_trade_sequence(h4, keep_dict)
    return trades.loc[list(removed)].copy(), curve, tt


def block_bootstrap(returns: pd.DataFrame, block_len: int, draws: int, seed: int) -> pd.DataFrame:
    names = list(returns.columns)
    values = returns[names].to_numpy(float)
    n = len(values)
    nblocks = int(math.ceil(n / block_len))
    starts = np.random.default_rng(seed).integers(0, n - block_len + 1, size=(draws, nblocks))
    # Inclusive moving-block windows, then trim to original length.
    windows = np.lib.stride_tricks.sliding_window_view(values, block_len, axis=0)  # (n-L+1, k, L)
    boot = np.empty((draws, len(names)), dtype=float)
    for j in range(len(names)):
        stacked = windows[:, j, :][starts].reshape(draws, nblocks * block_len)[:, :n]
        mu = stacked.mean(axis=1)
        sd = stacked.std(axis=1, ddof=1)
        boot[:, j] = np.where(sd > 0, mu / sd * np.sqrt(365), np.nan)
    point = {}
    for j, name in enumerate(names):
        x = returns[name].to_numpy(float)
        point[name] = float(x.mean() / x.std(ddof=1) * np.sqrt(365)) if x.std(ddof=1) > 0 else np.nan
    rows = []
    for j, name in enumerate(names):
        vals = boot[:, j]
        rows.append({"block_len": block_len, "metric": name, "point": point[name], "boot_mean": float(np.nanmean(vals)),
                     "p2_5": float(np.nanpercentile(vals, 2.5)), "p50": float(np.nanpercentile(vals, 50)),
                     "p97_5": float(np.nanpercentile(vals, 97.5)), "prob_gt_1": float(np.nanmean(vals > 1.0))})
    for other in ("BTC Hold", "25% BTC + 75% Cash"):
        if other in names:
            diff = boot[:, names.index("H37-LIVE")] - boot[:, names.index(other)]
            pt = point["H37-LIVE"] - point[other]
            rows.append({"block_len": block_len, "metric": f"H37-LIVE - {other}", "point": pt,
                         "boot_mean": float(np.nanmean(diff)), "p2_5": float(np.nanpercentile(diff, 2.5)),
                         "p50": float(np.nanpercentile(diff, 50)), "p97_5": float(np.nanpercentile(diff, 97.5)),
                         "prob_gt_0": float(np.nanmean(diff > 0))})
    return pd.DataFrame(rows)


def gap_impact(h4: pd.DataFrame, trades: pd.DataFrame, entries: pd.DataFrame, gaps: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any], pd.Series, pd.DataFrame]:
    o = h4["open"].to_numpy(float)
    c = h4["close"].to_numpy(float)
    idx = h4.index
    diff = pd.Series(idx).diff()
    next_indices = np.flatnonzero((diff > pd.Timedelta(hours=4)).to_numpy())
    a1 = entries["A1"].to_numpy(bool)
    a6 = entries["A6"].to_numpy(bool)
    flags = a1 | a6
    flags[:WARMUP] = False
    signal_pos = np.flatnonzero(flags)

    gap_rows = []
    affected = []
    a1_window_signal_positions: set[int] = set()
    for gap_id, j in enumerate(next_indices, start=1):
        prev = j - 1
        miss = int((idx[j] - idx[prev]) / pd.Timedelta(hours=4) - 1)
        hold_rows = []
        for ti, tr in trades.iterrows():
            b, q = int(tr["b"]), int(tr["q"])
            # Exposure through the unobserved bars: entry at/b before the prior bar and not stopped on that prior bar.
            if b <= prev and (q > prev or (q == prev and tr["exit_reason"] != "8%止损")):
                hold_rows.append(ti)
        # A1 SMA20 window includes both sides of the gap for 20 subsequent bars; EMA50 is recursive.
        a1_sma_window = [int(p) for p in signal_pos if a1[p] and p >= j and p <= j + 19]
        a1_window_signal_positions.update(a1_sma_window)
        sig_after_any_prior = [int(p) for p in signal_pos if p >= j]
        a6_recent = [int(p) for p in signal_pos if a6[p] and p >= j and p <= j + 59]
        gap_rows.append({
            "gap_id": gap_id,
            "prev_open_utc": iso(idx[prev]),
            "next_open_utc": iso(idx[j]),
            "missing_bars": miss,
            "warmup_overlap": bool(prev < WARMUP or j < WARMUP),
            "baseline_trades_holding_across": len(hold_rows),
            "a1_signals_with_sma20_window_spanning_gap": len(a1_sma_window),
            "a6_signals_with_60bar_lookback_spanning_gap": len(a6_recent),
            "signals_after_gap_rows_to_end_signal_count": len(sig_after_any_prior),
        })
        for ti in hold_rows:
            affected.append({"gap_id": gap_id, "trade_index": int(ti), "p": int(trades.loc[ti, "p"]),
                             "b": int(trades.loc[ti, "b"]), "q": int(trades.loc[ti, "q"]),
                             "kind": trades.loc[ti, "kind"], "exit_reason": trades.loc[ti, "exit_reason"],
                             "net": float(trades.loc[ti, "net"]), "gap_next_index": int(j)})

    # Conservative upper-bound scenario: first crossed gap forces a stop at min(stop, post-gap open).
    mod = trades.to_dict("records")
    first_force: dict[int, tuple[int, float]] = {}
    for a in affected:
        ti = a["trade_index"]
        if ti not in first_force:
            tr = trades.loc[ti]
            stop_val = float(tr["entry_price"]) * (1.0 - STOP)
            fill = min(stop_val, float(o[a["gap_next_index"]]))
            first_force[ti] = (a["gap_next_index"], fill)
    for ti, (j, fill) in first_force.items():
        tr = mod[ti]
        tr["original_q"] = tr["q"]
        tr["original_net"] = tr["net"]
        tr["q"] = int(j)
        tr["hold_bars"] = int(j - tr["b"] + 1)
        tr["exit_reason"] = "缺口保守压力: 假定止损"
        tr["exit_time"] = iso(idx[j])
        tr["stress_net"] = float(fill / tr["entry_price"] - 1.0 - COST)
    stress_trades, stress_curve = replay_trade_sequence(h4, mod)

    # Original curve and observations
    original_trades, original_curve = replay_trade_sequence(h4, trades.to_dict("records"))
    summary = {
        "n_gaps": int(len(next_indices)),
        "missing_bars": int(sum((idx[j] - idx[j - 1]) / pd.Timedelta(hours=4) - 1 for j in next_indices)),
        "warmup_end_index": WARMUP - 1,
        "warmup_end_open_utc": iso(idx[WARMUP - 1]),
        "gaps_inside_warmup": int(sum(((j - 1) < WARMUP or j < WARMUP) for j in next_indices)),
        "a1_signals_with_sma20_window_spanning_a_gap": int(len(a1_window_signal_positions)),
        "affected_baseline_trades": int(len(first_force)),
        "affected_closed_trades": int(sum(trades.loc[list(first_force), "closed"])) if first_force else 0,
        "affected_trade_original_net_sum": float(trades.loc[list(first_force), "net"].sum()) if first_force else 0.0,
        "gaps_affecting_any_baseline_trade": int(sum(x["baseline_trades_holding_across"] > 0 for x in gap_rows)),
    }
    return pd.DataFrame(gap_rows), pd.DataFrame(affected), summary, stress_curve, stress_trades


def save_plot(navs: dict[str, pd.Series], out: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.style.use("seaborn-v0_8-whitegrid")
    colors = {"H37-LIVE": "#1f4e79", "BTC Hold": "#c45a2c", "25% BTC + 75% Cash": "#3b7d4f"}
    fig, ax = plt.subplots(figsize=(13, 7))
    for name, nav in navs.items():
        ax.plot(nav.index, nav / nav.iloc[0] * INITIAL_CAPITAL, label=name, color=colors[name], linewidth=1.22)
    ax.set_yscale("log")
    ax.set_ylabel("Portfolio value (USDT, initial 10,000, log scale)")
    ax.set_xlabel("UTC")
    ax.set_title("H37-LIVE and same-period benchmarks, 4h marks at UTC day-end")
    ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(out / "nav_curve.png", dpi=160)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13, 6))
    for name, nav in navs.items():
        dd = nav / nav.cummax() - 1.0
        ax.plot(dd.index, dd * 100.0, label=name, color=colors[name], linewidth=1.05)
    ax.axhline(0, color="#555555", linewidth=0.6)
    ax.set_ylabel("Drawdown (%)")
    ax.set_xlabel("UTC")
    ax.set_title("Underwater curves: daily UTC NAV")
    ax.legend(frameon=False, loc="lower left")
    fig.tight_layout()
    fig.savefig(out / "drawdown_curve.png", dpi=160)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", required=True, type=Path)
    parser.add_argument("--extended", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "docs/h37-healthcheck")
    parser.add_argument("--fetch", action="store_true", help="若扩展副本落后，只向独立副本追加缺失已收盘 K 线")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    original, extended, data_info = audit_data(args.original, args.extended, args.fetch)
    audit = data_info["audit"]
    gaps = data_info["gaps"]
    write_json(args.out / "data_audit.json", audit)
    gaps.to_csv(args.out / "gap_audit.csv", index=False)

    # Verify that the baseline code/result and the new replay are exactly aligned.
    prep_ext = prepare(extended)
    base_t, base_curve_from_fakeout = run_trades(prep_ext, "E0")
    entries_ext = build_entries(extended)
    trades, base_curve = replay(extended, entries_ext)
    if len(trades) != 103 or int((trades["net"] > 0).sum()) != 45 or int((trades["net"] <= 0).sum()) != 58:
        raise AssertionError(f"扩展副本 H37-LIVE 基准未复现 103/45/58，实际 {len(trades)}/{(trades['net']>0).sum()}/{(trades['net']<=0).sum()}")
    # run_trades uses p, bars; map p and net for exact audit.
    assert np.allclose(trades["p"].to_numpy(), base_t["p"].to_numpy(), atol=0)
    assert np.allclose(trades["net"].to_numpy(), base_t["net"].to_numpy(), atol=1e-12)
    assert np.allclose(base_curve.to_numpy(), base_curve_from_fakeout.to_numpy(), equal_nan=False, atol=1e-12)
    if not np.isclose(base_curve.iloc[-1], np.prod(1.0 + trades["net"]), atol=1e-10):
        raise AssertionError("逐笔复利与期末账户净值不一致")

    entries_original = build_entries(original)
    orig_trades, orig_curve = replay(original, entries_original)
    orig_existing = existing_curve_metrics(orig_curve)
    ext_existing = existing_curve_metrics(base_curve)
    repro = {
        "original": {"n": int(len(orig_trades)), "wins": int((orig_trades["net"] > 0).sum()),
                     "losses": int((orig_trades["net"] <= 0).sum()), **orig_existing},
        "extended_existing_convention": {"n": int(len(trades)), "wins": int((trades["net"] > 0).sum()),
                                         "losses": int((trades["net"] <= 0).sum()), **ext_existing},
        "trade_nets_original_vs_extended_equal": bool(np.allclose(orig_trades["net"].to_numpy(), trades["net"].to_numpy(), atol=1e-12)),
        "trade_p_equal_original_vs_extended": bool(np.array_equal(orig_trades["p"].to_numpy(), trades["p"].to_numpy())),
        "product_of_nets": float(np.prod(1.0 + trades["net"].to_numpy()) - 1.0),
        "curve_final_return_extended": float(base_curve.iloc[-1] - 1.0),
        "curve_final_return_original": float(orig_curve.iloc[-1] - 1.0),
        "max_abs_trade_vs_curve_diff_extended": float(abs(base_curve.iloc[-1] - np.prod(1.0 + trades["net"]))),
        "cost_per_side": HALF_COST,
        "cost_round_trip": COST,
        "cost_comment": "COST=0.0026 = 10bp fee + 3bp fixed slippage per side; no extra market-impact or variable slippage",
    }

    # Same-start UTC daily NAVs and benchmark comparison.
    navs = benchmark_navs(extended, base_curve)
    nav_rows = []
    for name, nav in navs.items():
        m = nav_metrics(nav)
        if name == "H37-LIVE":
            tm = trade_metrics(trades)
            im = in_market_stats(trades, extended, nav)
            m.update(tm)
            m.update(im)
        else:
            m.update({k: np.nan for k in ("n", "wins", "losses", "win_rate", "avg_win", "avg_loss", "payoff",
                                          "net_expectancy", "profit_factor", "avg_hold_days")})
            m.update({"held_calendar_days": np.nan, "total_calendar_days": np.nan,
                      "in_market_day_ratio": 1.0, "sum_holding_days": np.nan,
                      "total_holding_days_ratio": 1.0})
            m["trade_metrics_note"] = "N/A: no strategy trades; continuous BTC exposure by construction"
        nav_rows.append({"series": name, **m})
    benchmark = pd.DataFrame(nav_rows)
    benchmark.to_csv(args.out / "benchmark_summary.csv", index=False)

    # Save daily NAV/returns and curves.
    nav_export = pd.DataFrame({name: nav for name, nav in navs.items()})
    nav_export.index.name = "timestamp_utc"
    nav_export.to_csv(args.out / "nav_daily.csv")

    # Year, month and rolling 12-month tables.
    yearly = yearly_table(navs)
    yearly.to_csv(args.out / "yearly_comparison.csv", index=False)
    monthly_rows = []
    all_months = sorted({x for nav in navs.values() for x in monthly_returns(nav).index})
    for name, nav in navs.items():
        mr = monthly_returns(nav).reindex(all_months)
        for month, val in mr.items():
            monthly_rows.append({"series": name, "month": month.strftime("%Y-%m"), "return": float(val) if pd.notna(val) else np.nan})
    monthly_df = pd.DataFrame(monthly_rows)
    monthly_df.to_csv(args.out / "monthly_returns.csv", index=False)
    rolling = rolling_12m_table(navs)
    rolling.index.name = "timestamp_utc"
    rolling.to_csv(args.out / "rolling_12m.csv")
    regime, regime_counts = regime_summary(navs, extended)
    regime.to_csv(args.out / "regime_summary.csv", index=False)
    regime_counts.to_csv(args.out / "regime_counts.csv", index=False)
    save_plot(navs, args.out)

    # Trade returns and attribution.
    trades_out = trades.copy()
    trades_out.drop(columns=[]).to_csv(args.out / "trades_baseline.csv", index=False)
    attr = attribution_table(trades)
    attr.to_csv(args.out / "attribution.csv", index=False)

    remove_rows = []
    navs_tail = {"full": navs["H37-LIVE"]}
    for k in (1, 5, 10):
        removed, curve, kept = remove_top_winners(extended, trades, k)
        dnav = daily_nav_from_curve(curve)
        m = nav_metrics(dnav)
        tm = trade_metrics(kept)
        remove_rows.append({"removed_top_n": k, "removed_simple_net": float(removed["net"].sum()),
                            "removed_min_net": float(removed["net"].min()), "removed_max_net": float(removed["net"].max()),
                            **{f"nav_{kk}": vv for kk, vv in m.items() if not isinstance(vv, pd.Series)},
                            **{f"trade_{kk}": vv for kk, vv in tm.items()}})
        navs_tail[f"remove_top{k}"] = dnav
    tail_df = pd.DataFrame(remove_rows)
    tail_df.to_csv(args.out / "tail_removal.csv", index=False)

    # Concentration arithmetic (simple net sums).
    net_all = trades["net"].to_numpy(float)
    win_sorted = np.sort(net_all[net_all > 0])[::-1]
    concentration = {
        "all_closed_simple_net_sum": float(net_all.sum()),
        "winning_trades_simple_net_sum": float(win_sorted.sum()),
        "top1_winning_simple_net_sum": float(win_sorted[:1].sum()),
        "top5_winning_simple_net_sum": float(win_sorted[:5].sum()),
        "top10_winning_simple_net_sum": float(win_sorted[:10].sum()),
        "top10_share_of_winning_simple_sum": float(win_sorted[:10].sum() / win_sorted.sum()),
        "top10_share_of_all_simple_sum": float(win_sorted[:10].sum() / net_all.sum()),
        "compound_return": float(np.prod(1.0 + net_all) - 1.0),
        "note": "simple sums of per-trade net returns, not compounded attribution",
    }

    # Paired moving/block bootstrap on aligned daily strategy returns.
    ret = pd.DataFrame({name: nav.pct_change().dropna() for name, nav in navs.items()}).dropna()
    boot_frames = []
    for block_len in BOOTSTRAP_BLOCKS:
        boot_frames.append(block_bootstrap(ret, block_len, BOOTSTRAP_DRAWS, SEED))
    bootstrap = pd.concat(boot_frames, ignore_index=True)
    bootstrap.to_csv(args.out / "bootstrap.csv", index=False)

    # Stability: one change at a time, full replay, no selection.
    stability_rows = []
    scenarios = [
        ("base_H37_LIVE", dict(sma_n=20, stop_pct=0.08), dict(sma_n=20, ema_n=50)),
        ("SMA18_replace_all_SMA20", dict(sma_n=18, stop_pct=0.08), dict(sma_n=18, ema_n=50)),
        ("SMA22_replace_all_SMA20", dict(sma_n=22, stop_pct=0.08), dict(sma_n=22, ema_n=50)),
        ("EMA45_replace_A1_EMA50", dict(sma_n=20, stop_pct=0.08), dict(sma_n=20, ema_n=45)),
        ("EMA55_replace_A1_EMA50", dict(sma_n=20, stop_pct=0.08), dict(sma_n=20, ema_n=55)),
        ("stop_loss_7pct", dict(sma_n=20, stop_pct=0.07), dict(sma_n=20, ema_n=50)),
        ("stop_loss_9pct", dict(sma_n=20, stop_pct=0.09), dict(sma_n=20, ema_n=50)),
    ]
    for label, rk, ek in scenarios:
        ent = entries_for(extended, **ek)
        tt, cc = replay(extended, ent, **rk)
        dnav = daily_nav_from_curve(cc)
        nm = nav_metrics(dnav)
        tm = trade_metrics(tt)
        im = in_market_stats(tt, extended, dnav)
        stability_rows.append({"scenario": label, **nm, **tm, **im})
    stability = pd.DataFrame(stability_rows)
    stability.to_csv(args.out / "stability.csv", index=False)

    # Stress: extra costs, delayed entry, gap-through stop, conservative gap stress.
    stress_rows = []
    for extra_bp in (0, 5, 10, 20):
        cost = COST + 2.0 * extra_bp / 10000.0
        tt, cc = replay(extended, entries_ext, cost=cost)
        dnav = daily_nav_from_curve(cc)
        stress_rows.append({"stress": f"extra_cost_{extra_bp}bp_per_side" if extra_bp else "base_H37_LIVE",
                            "parameter": extra_bp, "cost_per_side": cost / 2.0,
                            **nav_metrics(dnav), **trade_metrics(tt)})
    dd_trades, dd_curve = replay(extended, entries_ext, entry_delay=1)
    dnav = daily_nav_from_curve(dd_curve)
    stress_rows.append({"stress": "entry_delay_one_bar", "parameter": 1, "cost_per_side": HALF_COST,
                        **nav_metrics(dnav), **trade_metrics(dd_trades)})
    gapstop_trades, gapstop_curve = replay(extended, entries_ext, stop_on_open_gap=True)
    dnav = daily_nav_from_curve(gapstop_curve)
    stress_rows.append({"stress": "stop_gap_fill_worse_open", "parameter": 1, "cost_per_side": HALF_COST,
                        **nav_metrics(dnav), **trade_metrics(gapstop_trades)})
    stress_df = pd.DataFrame(stress_rows)

    gap_table, affected_trades, gap_summary, gap_stress_curve, gap_stress_trades = gap_impact(extended, trades, entries_ext, gaps)
    gap_table.to_csv(args.out / "gap_impact.csv", index=False)
    affected_trades.to_csv(args.out / "gap_affected_trades.csv", index=False)
    gap_stress_nav = daily_nav_from_curve(gap_stress_curve)
    stress_df = pd.concat([stress_df, pd.DataFrame([{"stress": "conservative_gap_stress", "parameter": 1,
                                                      "cost_per_side": HALF_COST, **nav_metrics(gap_stress_nav),
                                                      **trade_metrics(gap_stress_trades)}])], ignore_index=True)
    stress_df.to_csv(args.out / "stress.csv", index=False)

    # Forward/reminder state: read-only evidence. Never create/modify live.json or service files.
    live_path = Path.home() / "Library/Application Support/MoneyManager/h37/live.json"
    launch_agent = Path.home() / "Library/LaunchAgents/com.moneymanager.h37.plist"
    forward = {
        "effective_bar_open_utc": "2026-12-28T00:00:00+00:00",
        "forward_start_after_buy_utc": "2026-12-28T04:00:00+00:00",
        "extended_last_open_utc": iso(extended.index[-1]),
        "new_raw_signals_after_d40": int(sum((extended.index[p] > original.index[-1]) for p in trades["p"])),
        "raw_signals_after_d40_from_manifest_note": "0 (baseline replay has 103 trades; no signal after D40 last open)",
        "live_json_path": str(live_path),
        "live_json_exists": live_path.exists(),
        "launch_agent_plist_path": str(launch_agent),
        "launch_agent_plist_exists": launch_agent.exists(),
        "status_note": "This worker did not modify reminder/config/live.json; absence here means runtime state cannot be confirmed from this environment.",
    }
    # Count signals/entries strictly after original last open using raw signal flags.
    forward["new_raw_signals_after_d40"] = int(((entries_ext["A1"].to_numpy(bool) | entries_ext["A6"].to_numpy(bool)) & (extended.index > original.index[-1])).sum())
    forward["new_trades_after_d40"] = int((pd.to_datetime(trades["entry_time"], utc=True) > original.index[-1]).sum())
    forward["new_buy_forward_period"] = int((pd.to_datetime(trades["entry_time"], utc=True) > pd.Timestamp("2026-12-28T04:00:00Z")).sum())
    write_json(args.out / "forward_status.json", forward)

    summary = {
        "data_audit": audit,
        "reproduction": repro,
        "baseline_reconciliation": {
            "signal_time_range": [trades["p"].map(lambda p: iso(extended.index[p])).min(),
                                  trades["p"].map(lambda p: iso(extended.index[p])).max()],
            "entry_time_range": [trades["entry_time"].min(), trades["entry_time"].max()],
            "exit_time_range": [trades["exit_time"].min(), trades["exit_time"].max()],
            "warmup_end_open_utc": iso(extended.index[WARMUP - 1]),
            "performance_start_open_utc": iso(extended.index[WARMUP]),
            "initial_capital": INITIAL_CAPITAL,
            "first_trade": trades.iloc[0].to_dict(),
            "last_trade": trades.iloc[-1].to_dict(),
            "all_trades_closed": bool(trades["closed"].all()),
            "replay_matches_run_h37_fakeout_run_trades": True,
            "replay_vs_product_abs_diff": float(abs(base_curve.iloc[-1] - np.prod(1.0 + trades["net"]))),
        },
        "concentration": concentration,
        "gap_summary": gap_summary,
        "forward_status": forward,
        "files": {
            "benchmark_summary": "docs/h37-healthcheck/benchmark_summary.csv",
            "yearly_comparison": "docs/h37-healthcheck/yearly_comparison.csv",
            "monthly_returns": "docs/h37-healthcheck/monthly_returns.csv",
            "rolling_12m": "docs/h37-healthcheck/rolling_12m.csv",
            "regime_summary": "docs/h37-healthcheck/regime_summary.csv",
            "attribution": "docs/h37-healthcheck/attribution.csv",
            "tail_removal": "docs/h37-healthcheck/tail_removal.csv",
            "bootstrap": "docs/h37-healthcheck/bootstrap.csv",
            "stability": "docs/h37-healthcheck/stability.csv",
            "stress": "docs/h37-healthcheck/stress.csv",
            "gap_impact": "docs/h37-healthcheck/gap_impact.csv",
            "nav_curve": "docs/h37-healthcheck/nav_curve.png",
            "drawdown_curve": "docs/h37-healthcheck/drawdown_curve.png",
        },
    }
    write_json(args.out / "summary.json", summary)

    print(f"wrote {args.out}")
    print("baseline reproduction:", repro["original"], repro["extended_existing_convention"])
    print("concentration:", concentration)
    print("gap summary:", gap_summary)
    print("forward status:", forward)
    print(benchmark[["series", "cumulative_return", "cagr", "annual_volatility", "sharpe", "sortino", "calmar", "max_drawdown"]].to_string(index=False))


if __name__ == "__main__":
    main()
