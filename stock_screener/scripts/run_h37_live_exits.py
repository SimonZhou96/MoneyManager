"""H37-LIVE-E3：三条替换离场规则的完整 D40 账户重放。

规格与结果见 docs/quant-research-h37-exits.md。只读 D40，不改线上规则。

用法（在 stock_screener 下）：
    PYTHONPATH=. python3 scripts/run_h37_live_exits.py \
        --archive-root /path/to/MoneyManager/stock_screener/data/research/archives/H37/reg
"""

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import run_h37_regime as regime
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_fakeout import load_h4, prepare, run_trades
from scripts.run_h37_ma_exit import cross_below
from scripts.run_h37_regime import ema

END = "2026-12-28 00:00"
WARMUP = 300
COST = 0.0026
HALF_COST = 0.0013
STOP = 0.08
START_2022 = pd.Timestamp("2022-01-01 00:00:00")
OUT = Path(__file__).resolve().parents[2] / "docs/h37-exits"


def json_clean(value):
    if isinstance(value, dict):
        return {k: json_clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_clean(v) for v in value]
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def basic_stats(t: pd.DataFrame) -> dict:
    r = t["net"].to_numpy()
    if len(r) == 0:
        return {"n_closed": 0, "wins": 0, "losses": 0, "win_rate": np.nan, "avg_win": np.nan,
                "avg_loss": np.nan, "payoff": np.nan, "mean_net": np.nan, "closed_compound": np.nan}
    wins, losses = r[r > 0], r[r <= 0]
    return {
        "n_closed": len(r),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(r),
        "avg_win": wins.mean() if len(wins) else np.nan,
        "avg_loss": losses.mean() if len(losses) else np.nan,
        "payoff": wins.mean() / abs(losses.mean()) if len(wins) and len(losses) else np.nan,
        "mean_net": r.mean(),
        "closed_compound": np.prod(1 + r) - 1,
    }


def account_stats(path: np.ndarray, index: pd.DatetimeIndex, start=None) -> dict:
    curve = pd.Series(np.asarray(path), index=index).ffill().fillna(1.0)
    curve = curve.loc[start:] if start is not None else curve.iloc[WARMUP:]
    daily = curve.resample("D").last().dropna().pct_change().dropna()
    return {
        "account_return": float(curve.iloc[-1] - 1),
        "sharpe": float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else np.nan,
        "max_drawdown": float((curve / curve.cummax() - 1).min()),
    }


def simulate(d_sim: dict, p: int, *, signal_low: bool, reason: str):
    """p 是信号柱索引，返回 (净收益, 触发/离场柱, 退出类型, 是否已平仓)。"""
    o, l, c = d_sim["o"], d_sim["l"], d_sim["c"]
    n = len(o)
    b = p + 1
    entry = o[b]
    stop = entry * (1 - STOP)
    for q in range(b, n - 1):
        if l[q] <= stop:
            return stop / entry - 1 - COST, q, "8%止损", True
        if signal_low:
            if c[q] < d_sim["signal_low"][p]:
                return o[q + 1] / entry - 1 - COST, q, reason, True
        elif d_sim["ma"][q]:
            return o[q + 1] / entry - 1 - COST, q, reason, True
    return None


def replay(d_sim: dict, *, signal_low: bool, reason: str) -> tuple[pd.DataFrame, np.ndarray]:
    o, l, c = d_sim["o"], d_sim["l"], d_sim["c"]
    n = len(o)
    busy = -1
    rows = []
    path = np.full(n, np.nan)
    eq = 1.0
    for p in np.flatnonzero(d_sim["flags"]):
        if p + 1 <= busy or p + 1 >= n:
            continue
        b = p + 1
        entry = o[b]
        res = simulate(d_sim, int(p), signal_low=signal_low, reason=reason)
        if res is None:
            # 到数据末端仍未触发规则：按最后收盘盯市，并计卖出边成本后列示为未平仓。
            last = n - 1
            path[b:last] = eq * (c[b:last] / entry - HALF_COST)
            path[last] = eq * (c[last] / entry - COST)
            rows.append({
                "p": int(p), "entry_bar": b, "exit_trigger_bar": last, "bars": last - int(p),
                "net": float(c[last] / entry - 1 - COST), "closed": False,
                "exit_reason": "期末未平（最后收盘估值）", "entry_price": entry,
                "exit_price": float(c[last]),
            })
            break
        net, q, exit_reason, closed = res
        path[b:q] = eq * (c[b:q] / entry - HALF_COST)
        eq *= 1 + net
        path[q] = eq
        rows.append({
            "p": int(p), "entry_bar": b, "exit_trigger_bar": int(q), "bars": int(q - p),
            "net": float(net), "closed": closed, "exit_reason": exit_reason,
            "entry_price": entry, "exit_price": float(entry * (1 - STOP) if exit_reason == "8%止损" else o[q + 1]),
        })
        busy = int(q)
    t = pd.DataFrame(rows)
    return t, path


def enrich_trades(t: pd.DataFrame, h: pd.DataFrame, entries: pd.DataFrame, rule: str) -> pd.DataFrame:
    out = t.copy()
    out.insert(0, "rule", rule)
    p = out["p"].to_numpy()
    out.insert(1, "signal_time", h.index[p])
    out.insert(2, "entry_time", h.index[p + 1])
    is_stop = out["exit_reason"].to_numpy() == "8%止损"
    is_open = ~out["closed"].to_numpy()
    exit_time = []
    for row, stop, opened in zip(out.itertuples(index=False), is_stop, is_open):
        if opened:
            exit_time.append(h.index[-1])
        elif stop:
            exit_time.append(h.index[row.exit_trigger_bar])
        else:
            exit_time.append(h.index[row.exit_trigger_bar + 1])
    out.insert(out.columns.get_loc("exit_reason") + 1, "exit_time", exit_time)
    out["kind"] = np.where(entries["A6"].to_numpy()[p], "A6", "A1")
    out["win"] = out["closed"] & (out["net"] > 0)
    out["loss"] = out["closed"] & (out["net"] <= 0)
    return out


def summarize(t: pd.DataFrame, path: np.ndarray, h: pd.DataFrame, *, start=None) -> dict:
    closed = t.loc[t["closed"]]
    opened = t.loc[~t["closed"]]
    row = basic_stats(closed)
    row.update(account_stats(path, h.index, start=start))
    row["open_n"] = len(opened)
    row["open_bars_at_end"] = float(opened["bars"].iloc[-1]) if len(opened) else 0.0
    row["open_mtm_net"] = float(opened["net"].iloc[-1]) if len(opened) else np.nan
    row["avg_bars_closed"] = float(closed["bars"].mean()) if len(closed) else np.nan
    row["avg_days_closed"] = float(closed["bars"].mean() / 6) if len(closed) else np.nan
    return row


def comparison(base: pd.DataFrame, rule: pd.DataFrame, h: pd.DataFrame, entries: pd.DataFrame,
               scope: str, rule_name: str) -> tuple[dict, pd.DataFrame]:
    base_p = set(base["p"].astype(int))
    rule_idx = {int(r.p): r for r in rule.itertuples(index=False)}
    rule_p = set(rule_idx)
    new = sorted(rule_p - base_p)
    disappeared = sorted(base_p - rule_p)
    common = sorted(base_p & rule_p)
    changed = []
    for p in common:
        b = base.loc[base["p"] == p].iloc[0]
        r = rule_idx[p]
        if (not np.isclose(b["net"], r.net, atol=1e-12)) or int(b["bars"]) != int(r.bars) or b["exit_reason"] != r.exit_reason:
            changed.append(p)
    blocked = 0
    for p in disappeared:
        entry_bar = p + 1
        if any(int(r.entry_bar) < entry_bar <= int(r.exit_trigger_bar) for r in rule.itertuples(index=False)):
            blocked += 1
    summary = {
        "scope": scope, "rule": rule_name, "baseline_n": len(base), "rule_n": len(rule),
        "new_entries": len(new), "disappeared_entries": len(disappeared), "blocked_entries": blocked,
        "common_entries": len(common), "exit_changed": len(changed), "replaced_entries": len(new),
        "common_unchanged": len(common) - len(changed),
    }
    rows = []
    for p in sorted(base_p | rule_p):
        if p in new:
            status = "new"
        elif p in disappeared:
            status = "disappeared"
        elif p in changed:
            status = "common_exit_changed"
        else:
            status = "common_unchanged"
        b = base.loc[base["p"] == p]
        r = rule_idx.get(p)
        rows.append({
            "scope": scope, "rule": rule_name, "p": p,
            "entry_time": h.index[p + 1] if p + 1 < len(h) else pd.NaT,
            "signal_time": h.index[p], "kind": "A6" if entries["A6"].iloc[p] else "A1",
            "status": status,
            "baseline_exit": b["exit_reason"].iloc[0] if len(b) else "",
            "baseline_bars": int(b["bars"].iloc[0]) if len(b) else np.nan,
            "baseline_net": float(b["net"].iloc[0]) if len(b) else np.nan,
            "rule_exit": r.exit_reason if r is not None else "",
            "rule_bars": int(r.bars) if r is not None else np.nan,
            "rule_net": float(r.net) if r is not None else np.nan,
            "rule_closed": bool(r.closed) if r is not None else False,
        })
    return summary, pd.DataFrame(rows)


def yearly_rows(all_trades: pd.DataFrame, paths: dict[str, np.ndarray], h: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for rule, t in all_trades.groupby("rule", sort=False):
        closed = t.loc[t["closed"]]
        curve = pd.Series(np.asarray(paths[rule]), index=h.index).ffill().fillna(1.0).iloc[WARMUP:]
        for year in range(2018, 2027):
            yt = closed.loc[closed["entry_time"].dt.year == year]
            yo = t.loc[(~t["closed"]) & (t["entry_time"].dt.year == year)]
            row = {"rule": rule, "year": year, **basic_stats(yt)}
            row["open_n"] = len(yo)
            row["open_bars_at_end"] = float(yo["bars"].iloc[0]) if len(yo) else 0.0
            row["open_mtm_net"] = float(yo["net"].iloc[0]) if len(yo) else np.nan
            row["avg_bars_closed"] = float(yt["bars"].mean()) if len(yt) else np.nan
            row["avg_days_closed"] = float(yt["bars"].mean() / 6) if len(yt) else np.nan
            yc = curve.loc[str(year)]
            yd = yc.resample("D").last().dropna().pct_change().dropna()
            row["calendar_return"] = float(yc.iloc[-1] / yc.iloc[0] - 1) if len(yc) else np.nan
            row["calendar_sharpe"] = float(yd.mean() / yd.std() * np.sqrt(365)) if yd.std() > 0 else np.nan
            row["calendar_max_drawdown"] = float((yc / yc.cummax() - 1).min()) if len(yc) else np.nan
            rows.append(row)
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-root", default="data/research/archives/H37/reg")
    args = ap.parse_args()
    regime.OUT = Path(args.archive_root)
    h = load_h4("BTCUSDT").loc[:END].copy()
    if len(h) != 20504 or h.index.min() != pd.Timestamp("2017-08-17 04:00:00") or h.index.max() != pd.Timestamp(END):
        raise ValueError(f"D40 与已登记规格不一致：{len(h)} 行，{h.index.min()} 至 {h.index.max()}")
    d = prepare(h)
    entries = build_entries(h)
    assert d["flags"].sum() == 103

    c, sma20, e50 = h["close"], h["close"].rolling(20).mean(), ema(h["close"], 50)
    cross20 = pd.Series(cross_below(c, sma20), index=h.index)
    cross50 = pd.Series(cross_below(c, e50), index=h.index)
    below20 = c < sma20
    two_below = below20 & cross20.shift(1, fill_value=False)

    d_base = dict(d)
    d_rule1 = dict(d); d_rule1["ma"] = two_below.fillna(False).to_numpy()
    d_rule2 = dict(d); d_rule2["ma"] = cross50.fillna(False).to_numpy()
    d_rule3 = dict(d); d_rule3["signal_low"] = h["low"].to_numpy()

    # 复用仓库已有引擎来核对基准和 H37-LIVE-X 第 1 条旧结果。
    base_old, _ = run_trades(d_base, "E0")
    rule1_old, rule1_old_path = run_trades(d_rule1, "E0")
    rule2_old, _ = run_trades(d_rule2, "E0")
    base_basic = basic_stats(base_old)
    assert len(base_old) == 103 and base_basic["wins"] == 45
    assert np.isclose(base_basic["mean_net"], 0.015843727064750946, atol=1e-9)
    assert len(rule1_old) == 99 and int((rule1_old["net"] > 0).sum()) == 43
    assert len(rule2_old) == 99

    legacy_curve = pd.Series(np.asarray(rule1_old_path), index=h.index).ffill().fillna(1.0).iloc[WARMUP:]
    legacy = {
        "rule": "rule1_two_below_X6_closed_only", **basic_stats(rule1_old),
        **account_stats(rule1_old_path, h.index),
        "avg_bars": float(rule1_old["bars"].mean()), "avg_days": float(rule1_old["bars"].mean() / 6),
        "old_record_n": 99, "old_record_win_rate": 43.4, "old_record_payoff": 2.90,
        "old_record_mean": 1.52, "old_record_compound": 271.0, "old_record_sharpe": 0.80,
        "old_record_maxdd": 23.2, "old_record_avg_days": 3.2,
    }

    specs = [
        ("baseline", d_base, False, "收盘跌破SMA20"),
        ("rule1_two_closes_below_sma20", d_rule1, False, "连续2根收盘跌破SMA20"),
        ("rule2_close_below_ema50", d_rule2, False, "收盘跌破EMA50"),
        ("rule3_close_below_signal_low", d_rule3, True, "收盘跌破信号柱最低价"),
    ]
    full_trades, full_paths, full_rows = {}, {}, []
    for name, ds, siglow, reason in specs:
        t, path = replay(ds, signal_low=siglow, reason=reason)
        t = enrich_trades(t, h, entries, name)
        full_trades[name] = t
        full_paths[name] = path
        full_rows.append({"rule": name, **summarize(t, path, h)})
        if name in {"baseline", "rule2_close_below_ema50"}:
            closed = t.loc[t["closed"]]
            assert len(closed) == (103 if name == "baseline" else 99)
    full_summary = pd.DataFrame(full_rows)

    entry_times = h.index.to_series().shift(-1)
    in_2022 = (entry_times >= START_2022).to_numpy()
    seg_trades, seg_paths, seg_rows = {}, {}, []
    for name, ds, siglow, reason in specs:
        d_seg = dict(ds)
        d_seg["flags"] = ds["flags"] & in_2022
        t, path = replay(d_seg, signal_low=siglow, reason=reason)
        t = enrich_trades(t, h, entries, name)
        seg_trades[name] = t
        seg_paths[name] = path
        row = {"rule": name, **summarize(t, path, h, start=START_2022)}
        row["cq_pass"] = bool(row["sharpe"] > 1.0 and row["max_drawdown"] >= -0.18)
        seg_rows.append(row)
    seg_summary = pd.DataFrame(seg_rows)

    diff_rows, detail_rows = [], []
    for name in [s[0] for s in specs[1:]]:
        row, detail = comparison(full_trades["baseline"], full_trades[name], h, entries, "full", name)
        diff_rows.append(row); detail_rows.append(detail)
    for name in [s[0] for s in specs[1:]]:
        row, detail = comparison(seg_trades["baseline"], seg_trades[name], h, entries, "2022_2026", name)
        diff_rows.append(row); detail_rows.append(detail)
    difference_summary = pd.DataFrame(diff_rows)
    differences = pd.concat(detail_rows, ignore_index=True)

    all_trades = pd.concat(full_trades.values(), ignore_index=True)
    seg_all = pd.concat(seg_trades.values(), ignore_index=True)
    yearly = yearly_rows(all_trades, full_paths, h)
    open_positions = all_trades.loc[~all_trades["closed"]].copy()
    seg_open_positions = seg_all.loc[~seg_all["closed"]].copy()

    OUT.mkdir(parents=True, exist_ok=True)
    all_trades.to_csv(OUT / "trades_all.csv", index=False)
    seg_all.to_csv(OUT / "segment_trades_all.csv", index=False)
    full_summary.to_csv(OUT / "summary_full.csv", index=False)
    seg_summary.to_csv(OUT / "summary_2022_2026.csv", index=False)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    difference_summary.to_csv(OUT / "difference_summary.csv", index=False)
    differences.to_csv(OUT / "differences.csv", index=False)
    open_positions.to_csv(OUT / "open_positions.csv", index=False)
    seg_open_positions.to_csv(OUT / "segment_open_positions.csv", index=False)
    pd.DataFrame([legacy]).to_csv(OUT / "legacy_rule1_replication.csv", index=False)

    summary = {
        "status": "审核版、历史事后探索、未验证、不改线上",
        "data_rows": len(h), "data_start": str(h.index.min()), "data_end": str(h.index.max()),
        "baseline_raw_signals": int(d["flags"].sum()),
        "legacy_rule1": legacy,
        "full": full_summary.to_dict("records"),
        "segment_2022_2026": seg_summary.to_dict("records"),
        "differences": difference_summary.to_dict("records"),
    }
    (OUT / "summary.json").write_text(
        json.dumps(json_clean(summary), ensure_ascii=False, indent=2, default=float, allow_nan=False),
        encoding="utf-8",
    )

    pd.set_option("display.width", 280)
    pd.set_option("display.max_columns", 40)
    print("LEGACY RULE1", {k: round(float(v), 4) if isinstance(v, (int, float, np.floating)) else v for k, v in legacy.items()})
    print("\nFULL")
    print(full_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\n2022_2026")
    print(seg_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nDIFFERENCES")
    print(difference_summary.to_string(index=False))
    print("\nOPEN", open_positions[["rule", "signal_time", "entry_time", "bars", "net", "exit_reason"]].to_string(index=False))


if __name__ == "__main__":
    main()
