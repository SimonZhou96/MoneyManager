"""H37-REG 大周期识别与分周期信号。

规格见 docs/quant-research-h37-spec.md 的 H37-REG 一节。只用 BTCUSDT 现货
日线与 4 小时线的 MA、EMA、MACD 和 K 线自带的主动买入量，不触碰筛选器和生产。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_regime.py --fetch
    PYTHONPATH=. .venv/bin/python scripts/run_h37_regime.py
"""

import argparse
import json
import time
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd

API = "https://data-api.binance.vision/api/v3/klines"
OUT = Path("data/research/archives/H37/reg")
COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
        "quote_volume", "trades", "taker_base", "taker_quote"]
EVAL_START = pd.Timestamp("2019-01-01")
SPLIT = pd.Timestamp("2023-01-01")
SPOT_COST = 0.0013  # 单边 10bp 费加 3bp 滑点
SHORT_COST = 0.0008  # 空头近似，单边，不含资金费
HORIZONS = {"24h": 24, "72h": 72, "168h": 168}
DROP, RISE = 0.40, 1 / 0.60 - 1  # 事后参照的峰谷阈值
SEED = 37
BULL, BEAR, MID = 1, -1, 0
REGIME_RULES = ["R1", "R2", "R3", "R4", "R5"]
RULES_4H = ["K1", "K2", "K3", "K4", "K5"]


# ---------- 数据 ----------

def fetch(interval: str, pause: float = 0.25) -> pd.DataFrame:
    start = int(pd.Timestamp("2017-08-17").timestamp() * 1000)
    now = int(time.time() * 1000)
    rows = []
    while True:
        url = f"{API}?symbol=BTCUSDT&interval={interval}&limit=1000&startTime={start}"
        # 本机 Python 证书链校验不过，改用系统 curl（走系统证书库）
        raw = subprocess.run(["curl", "-sS", "--fail", "-m", "30", url], check=True, capture_output=True).stdout
        batch = json.loads(raw)
        if not batch:
            break
        rows.extend(batch)
        start = batch[-1][0] + 1
        if len(batch) < 1000:
            break
        time.sleep(pause)
    df = pd.DataFrame([r[:11] for r in rows], columns=COLS)
    df = df[df["close_time"] < now]  # 只留已收盘
    return df.drop_duplicates("open_time")


def load(interval: str) -> pd.DataFrame:
    df = pd.read_csv(OUT / "raw" / f"{interval}.csv")
    df.index = pd.to_datetime(df["open_time"], unit="ms")
    return df[["open", "high", "low", "close", "volume", "taker_base"]].astype(float).sort_index()


# ---------- 指标 ----------

def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def macd(close: pd.Series):
    dif = ema(close, 12) - ema(close, 26)
    dea = dif.ewm(span=9, adjust=False, min_periods=9).mean()
    return dif, dif - dea


# ---------- 第一问：大周期 ----------

def weekly_close(daily: pd.DataFrame) -> pd.Series:
    """周一至周日 UTC 的完整周收盘，索引为周日。"""
    grp = daily["close"].resample("W-SUN")
    wk = grp.last()[grp.count() == 7]
    return wk


def regime_states(daily: pd.DataFrame) -> pd.DataFrame:
    """各规则在每个日线收盘时的状态，次日生效。1 牛、-1 熊、0 过渡、NaN 预热。"""
    c = daily["close"]
    sma50, sma200 = c.rolling(50).mean(), c.rolling(200).mean()
    out = pd.DataFrame(index=daily.index)
    out["R1"] = np.where(c > sma200, BULL, BEAR)
    out.loc[sma200.isna(), "R1"] = np.nan
    out["R2"] = np.where(sma50 > sma200, BULL, BEAR)
    out.loc[sma200.isna(), "R2"] = np.nan
    rising = sma200 > sma200.shift(20)
    falling = sma200 < sma200.shift(20)
    r4 = np.where((c > sma200) & rising, BULL, np.where((c < sma200) & falling, BEAR, MID)).astype(float)
    r4[sma200.shift(20).isna()] = np.nan
    out["R4"] = r4
    wk = weekly_close(daily)
    w50 = wk.rolling(50).mean()
    r3 = pd.Series(np.where(wk > w50, BULL, BEAR), index=wk.index, dtype=float)
    r3[w50.isna()] = np.nan
    out["R3"] = r3.reindex(out.index).ffill()
    dif, _ = macd(wk)
    r5 = pd.Series(np.where(dif > 0, BULL, BEAR), index=wk.index, dtype=float)
    r5[dif.isna()] = np.nan
    out["R5"] = r5.reindex(out.index).ffill()
    return out[REGIME_RULES]


def reference_cycles(close: pd.Series):
    """事后峰谷回标。返回逐日参照状态（作用于当日收盘到次日收盘）和拐点列表。"""
    vals = close.to_numpy()
    direction, ext, ext_i = BULL, vals[0], 0
    turns = []  # (位置, 新状态)
    for i, v in enumerate(vals):
        if direction == BULL:
            if v > ext:
                ext, ext_i = v, i
            elif v <= ext * (1 - DROP):
                turns.append((ext_i, BEAR))
                direction, ext, ext_i = BEAR, v, i
        else:
            if v < ext:
                ext, ext_i = v, i
            elif v >= ext * (1 + RISE):
                turns.append((ext_i, BULL))
                direction, ext, ext_i = BULL, v, i
    ref = np.full(len(vals), float(BULL))
    for k, (pos, state) in enumerate(turns):
        end = turns[k + 1][0] if k + 1 < len(turns) else len(vals)
        ref[pos:end] = state
    return pd.Series(ref, index=close.index), [(close.index[p], s) for p, s in turns], (close.index[ext_i], ext)


def perf(equity: pd.Series) -> dict:
    daily = equity.resample("D").last().dropna()
    r = daily.pct_change().dropna()
    sharpe = r.mean() / r.std() * np.sqrt(365) if r.std() > 0 else np.nan
    dd = (equity / equity.cummax() - 1).min()
    years = (equity.index[-1] - equity.index[0]).days / 365
    total = equity.iloc[-1] / equity.iloc[0] - 1
    return {"net": total, "cagr": (1 + total) ** (1 / years) - 1 if years > 0 else np.nan,
            "sharpe": sharpe, "maxdd": dd}


def regime_states_4h(h4: pd.DataFrame) -> pd.DataFrame:
    """只用 4 小时已收盘柱的大周期状态，柱收盘即生效。"""
    c = h4["close"]
    e50, e200, e676 = ema(c, 50), ema(c, 200), ema(c, 676)
    fast = (ema(c, 144) + ema(c, 169)) / 2
    slow = (ema(c, 576) + e676) / 2
    sma1200 = c.rolling(1200).mean()
    out = pd.DataFrame(index=h4.index)

    def two_state(cond, ready):
        v = np.where(cond, BULL, BEAR).astype(float)
        v[ready.isna().to_numpy()] = np.nan
        return v
    out["K1"] = two_state(c > e200, e200)
    out["K2"] = two_state(e50 > e200, e200)
    out["K3"] = two_state(fast > slow, slow)
    out["K4"] = two_state(c > sma1200, sma1200)
    prev = e676.shift(120)
    k5 = np.where((c > e676) & (e676 > prev), BULL, np.where((c < e676) & (e676 < prev), BEAR, MID)).astype(float)
    k5[prev.isna().to_numpy()] = np.nan
    out["K5"] = k5
    return out


def evaluate_regimes(daily: pd.DataFrame, states: pd.DataFrame, ref: pd.Series, turns, rules=None, ppy: int = 365):
    rules = rules or REGIME_RULES
    c = daily["close"]
    nxt_log = np.log(c.shift(-1) / c)
    nxt = c.shift(-1) / c - 1
    mask = (c.index >= EVAL_START) & nxt.notna().to_numpy()
    years = mask.sum() / ppy
    rows, lag_rows = [], []
    for rule in rules:
        s = states[rule]
        se, re_ = s[mask], ref[mask]
        decided = se != MID
        row = {"rule": rule,
               "agree": float((se[decided] == re_[decided]).mean()),
               "mid_share": float((~decided).mean()),
               "bull_share": float((se == BULL).mean()),
               "switch_per_year": float((se != se.shift()).iloc[1:].sum() / years)}
        ok = True
        for name, part in (("h1", se.index < SPLIT), ("h2", se.index >= SPLIT)):
            for label, state in (("bull", BULL), ("bear", BEAR)):
                val = float(nxt_log[mask][part & (se == state).to_numpy()].mean() * ppy)
                row[f"{label}_ann_{name}"] = val
                ok &= (val > 0) if state == BULL else (val < 0)
        pos = (se == BULL).astype(float)
        ret = pos * nxt[mask] - SPOT_COST * pos.diff().abs().fillna(pos.iloc[0])
        eq = (1 + ret).cumprod()
        row.update({f"timing_{k}": v for k, v in perf(eq).items()})
        row["pass"] = bool(ok and row["agree"] >= 0.75 and row["switch_per_year"] <= 4)
        rows.append(row)
        for when, new_state in turns:
            if when < EVAL_START:
                continue
            after = s[s.index >= when]
            hit = after[after == new_state]
            lag_rows.append({"rule": rule, "turn": when.date(), "to": "bull" if new_state == BULL else "bear",
                             "turn_close": c.get(when, np.nan),
                             "lag_days": (hit.index[0] - when) / pd.Timedelta(days=1) if len(hit) else np.nan,
                             "move_at_detect": c[hit.index[0]] / c.get(when, np.nan) - 1 if len(hit) else np.nan})
    hold = perf((1 + nxt[mask]).cumprod())
    return pd.DataFrame(rows), pd.DataFrame(lag_rows), hold


# ---------- 第二问：信号 ----------

def cross(a: pd.Series, b: pd.Series, up: bool) -> pd.Series:
    if up:
        return (a > b) & (a.shift() <= b.shift())
    return (a < b) & (a.shift() >= b.shift())


def divergences(hist: pd.Series, low: pd.Series, high: pd.Series, bottom: bool):
    """返回 (二重, 三重) 布尔序列，True 位于右侧确认柱。"""
    h = hist.to_numpy()
    sign = -1 if bottom else 1
    x = h * sign  # 统一成找正向峰
    px = (low if bottom else high).to_numpy()
    n = len(h)
    two, three = np.zeros(n, bool), np.zeros(n, bool)
    seg_ext, seg_done2 = [], False  # 当前同号段内已确认的极值 (位置, 柱值, 匹配价)
    for i in range(1, n - 1):
        if not x[i] > 0:  # 含 NaN
            seg_ext, seg_done2 = [], False
            continue
        if x[i] > x[i - 1] and x[i] > x[i + 1]:
            win = px[i - 1:i + 2]
            price = win.min() if bottom else win.max()
            seg_ext.append((i, x[i], price))

            def linked(a, b):
                gap_ok = 3 <= b[0] - a[0] <= 60
                weaker = b[1] < a[1]  # 柱值收敛
                further = b[2] < a[2] if bottom else b[2] > a[2]
                return gap_ok and weaker and further
            if len(seg_ext) >= 2 and linked(seg_ext[-2], seg_ext[-1]):
                if not seg_done2:
                    two[i + 1], seg_done2 = True, True
                if len(seg_ext) >= 3 and linked(seg_ext[-3], seg_ext[-2]):
                    three[i + 1] = True
    return pd.Series(two, index=hist.index), pd.Series(three, index=hist.index)


def build_signals(h4: pd.DataFrame) -> pd.DataFrame:
    c = h4["close"]
    sma20, ema10, ema50, ema150, ema200 = c.rolling(20).mean(), ema(c, 10), ema(c, 50), ema(c, 150), ema(c, 200)
    _, hist = macd(c)
    sig = pd.DataFrame(index=h4.index)
    sig["B1"], sig["S1"] = cross(sma20, ema50, True), cross(sma20, ema50, False)
    sig["B2"], sig["S2"] = cross(ema50, ema200, True), cross(ema50, ema200, False)
    sig["B3"], sig["S3"] = cross(ema10, ema150, True), cross(ema10, ema150, False)
    sig["B4"] = (hist > 0) & (hist.shift() < 0)
    sig["S4"] = (hist < 0) & (hist.shift() > 0)
    sig["B5"], sig["B6"] = divergences(hist, h4["low"], h4["high"], True)
    sig["S5"], sig["S6"] = divergences(hist, h4["low"], h4["high"], False)
    return sig.fillna(False)


SIGNAL_NAMES = {"B1": "SMA20上穿EMA50", "S1": "SMA20下穿EMA50", "B2": "EMA50上穿EMA200", "S2": "EMA50下穿EMA200",
                "B3": "EMA10上穿EMA150", "S3": "EMA10下穿EMA150", "B4": "MACD柱转正", "S4": "MACD柱转负",
                "B5": "二重底背离", "S5": "二重顶背离", "B6": "三重底背离", "S6": "三重顶背离"}


def bar_regime(h4_index: pd.DatetimeIndex, states: pd.DataFrame) -> pd.DataFrame:
    """4h 柱收盘时已生效的日线状态。"""
    close_time = h4_index + pd.Timedelta(hours=4)
    day = close_time.floor("D") - pd.Timedelta(days=1)
    out = states.reindex(day)
    out.index = h4_index
    return out


def forward_returns(h4: pd.DataFrame) -> pd.DataFrame:
    entry_t = h4.index + pd.Timedelta(hours=4)
    entry = h4["open"].reindex(entry_t).to_numpy()
    out = pd.DataFrame(index=h4.index)
    for name, hours in HORIZONS.items():
        exit_ = h4["open"].reindex(entry_t + pd.Timedelta(hours=hours)).to_numpy()
        out[name] = exit_ / entry - 1
    return out


def thin(times: pd.DatetimeIndex, hours: int) -> list:
    kept, last = [], None
    for t in times:
        if last is None or (t - last) >= pd.Timedelta(hours=hours):
            kept.append(t)
            last = t
    return kept


def event_study(h4, sig, regimes, fwd, rule: str, rng) -> pd.DataFrame:
    taker = h4["taker_base"] / h4["volume"]
    live = h4.index >= EVAL_START
    years = (h4.index[-1] - EVAL_START).days / 365
    rows = []
    for key in SIGNAL_NAMES:
        direction = 1 if key.startswith("B") else -1
        for confirm in (False, True):
            fire = sig[key] & live
            if confirm:
                fire &= (taker > 0.5) if direction == 1 else (taker < 0.5)
            for state, state_name in ((BULL, "bull"), (BEAR, "bear")):
                in_state = (regimes[rule] == state).to_numpy()
                for hz, hours in HORIZONS.items():
                    net_all = direction * fwd[hz] - 2 * SPOT_COST
                    base = net_all[live & in_state].dropna()
                    times = thin(h4.index[fire.to_numpy() & in_state], hours)
                    ev = net_all.reindex(times).dropna()
                    n = len(ev)
                    row = {"rule": rule, "regime": state_name, "signal": key, "name": SIGNAL_NAMES[key],
                           "taker_confirm": confirm, "horizon": hz, "n": n, "per_year": n / years,
                           "base_win": float((base > 0).mean()), "base_mean": float(base.mean())}
                    if n:
                        wins, losses = ev[ev > 0], ev[ev <= 0]
                        row.update({
                            "win": float((ev > 0).mean()), "mean": float(ev.mean()), "median": float(ev.median()),
                            "payoff": float(wins.mean() / abs(losses.mean())) if len(wins) and len(losses) and losses.mean() != 0 else np.nan,
                            "excess": float(ev.mean() - base.mean())})
                        halves = []
                        for early in (True, False):
                            part = (ev.index < SPLIT) if early else (ev.index >= SPLIT)
                            bpart = base[(base.index < SPLIT) if early else (base.index >= SPLIT)]
                            halves.append(ev[part].mean() - bpart.mean() if part.any() and len(bpart) else np.nan)
                        row["excess_h1"], row["excess_h2"] = halves
                        if n < len(base):
                            b = base.to_numpy()
                            sims = np.array([rng.choice(b, n, replace=False).mean() for _ in range(5000)])
                            row["p"] = float((sims >= ev.mean()).mean())
                            wsims = np.array([(rng.choice(b, n, replace=False) > 0).mean() for _ in range(2000)])
                            row["p_win"] = float((wsims >= row["win"]).mean())
                    rows.append(row)
    out = pd.DataFrame(rows)
    main = out[(out["horizon"] == "168h") & out["p"].notna()].sort_values("p")
    m = len(out[out["horizon"] == "168h"])
    adj, running = {}, 0.0
    for rank, (idx, p) in enumerate(main["p"].items()):
        running = max(running, min(1.0, p * (m - rank)))
        adj[idx] = running
    out["p_holm"] = pd.Series(adj)
    same = np.sign(out["excess_h1"]) == np.sign(out["excess_h2"])
    out["usable"] = (out["n"] >= 20) & (out["mean"] > 0) & (out["win"] > 0.5) & (out["excess"] > 0) & (out["p"] < 0.05) & same
    return out


# ---------- 策略对照 ----------

def simulate(h4: pd.DataFrame, target: pd.Series, start, end) -> pd.Series:
    """target 为各柱收盘后的目标方向，次根开盘执行。返回 4h 收盘净值。"""
    win = h4[(h4.index >= start) & (h4.index < end)]
    tgt = target.shift().reindex(win.index).fillna(0).to_numpy()
    opens, closes = win["open"].to_numpy(), win["close"].to_numpy()
    cash, pos, qty, entry = 1.0, 0, 0.0, 0.0
    eq = np.empty(len(win))

    def close_out(price):
        nonlocal cash, pos, qty
        if pos == 1:
            cash = qty * price * (1 - SPOT_COST)
        elif pos == -1:
            cash = cash + qty * (entry - price) - qty * price * SHORT_COST
        pos, qty = 0, 0.0

    for i in range(len(win)):
        if tgt[i] != pos:
            close_out(opens[i])
            if tgt[i] == 1:
                qty, pos = cash * (1 - SPOT_COST) / opens[i], 1
            elif tgt[i] == -1:
                cash *= 1 - SHORT_COST
                qty, pos, entry = cash / opens[i], -1, opens[i]
        if i == len(win) - 1:
            close_out(closes[i])
        eq[i] = qty * closes[i] if pos == 1 else cash + (qty * (entry - closes[i]) if pos == -1 else 0)
    return pd.Series(eq, index=win.index)


def strategy_table(h4: pd.DataFrame, regimes: pd.DataFrame, latest, rules=None) -> pd.DataFrame:
    rules = rules or REGIME_RULES
    c = h4["close"]
    raw = np.sign(c.rolling(20).mean() - ema(c, 50)).fillna(0)
    periods = {"2021-2025": ("2021-01-01", "2026-01-01"), "2026前11月": ("2026-01-01", "2026-12-01"),
               "2019至最新": ("2019-01-01", latest + pd.Timedelta(hours=4))}
    rows = []
    for pname, (a, b) in periods.items():
        a, b = pd.Timestamp(a), pd.Timestamp(b)
        variants = {("持有", "-"): pd.Series(1.0, index=h4.index), ("双向不过滤", "-"): raw,
                    ("仅多不过滤", "-"): raw.clip(lower=0)}
        for rule in rules:
            st = regimes[rule]
            variants[("牛多熊空仓", rule)] = raw.clip(lower=0).where(st == BULL, 0)
            variants[("牛多熊空", rule)] = raw.clip(lower=0).where(st == BULL, 0) + raw.clip(upper=0).where(st == BEAR, 0)
        for (vname, rule), tgt in variants.items():
            eq = simulate(h4, tgt, a, b)
            eq = pd.concat([pd.Series([1.0], index=[eq.index[0] - pd.Timedelta(hours=4)]), eq])
            trades = int((tgt.shift().reindex(eq.index[1:]).fillna(0).diff().fillna(0) != 0).sum())
            rows.append({"period": pname, "variant": vname, "rule": rule, "switches": trades, **perf(eq)})
    return pd.DataFrame(rows)


# ---------- 主流程 ----------

def report_signals(h4, sig, fwd, regimes, table, rules, default_rule, out_dir, fmt):
    passed = table[table["pass"]].sort_values("agree", ascending=False)
    primary = passed["rule"].iloc[0] if len(passed) else default_rule
    print(f"\n主表规则 {primary}（通过: {list(passed['rule'])}）")

    rng = np.random.default_rng(SEED)
    studies = pd.concat([event_study(h4, sig, regimes, fwd, rule, rng) for rule in rules])
    studies.to_csv(out_dir / "signal_events.csv", index=False)
    main_tbl = studies[(studies["rule"] == primary) & (studies["horizon"] == "168h")]
    cols = ["regime", "signal", "name", "taker_confirm", "n", "per_year", "win", "base_win", "payoff", "mean", "excess", "excess_h1", "excess_h2", "p", "p_win", "p_holm", "usable"]
    print("\n168h 主表，按胜率、频率、盈亏比排序")
    print(main_tbl.sort_values(["regime", "win", "per_year", "payoff"], ascending=[True, False, False, False])[cols].to_string(index=False, float_format=fmt))
    for hz in ("24h", "72h"):
        t = studies[(studies["rule"] == primary) & (studies["horizon"] == hz) & (~studies["taker_confirm"])]
        print(f"\n{hz} 无确认")
        print(t.sort_values(["regime", "win"], ascending=[True, False])[["regime", "signal", "name", "n", "per_year", "win", "base_win", "payoff", "mean", "excess", "p"]].to_string(index=False, float_format=fmt))

    strat = strategy_table(h4, regimes, h4.index[-1], rules)
    strat.to_csv(out_dir / "strategy.csv", index=False)
    print("\n策略对照\n", strat.to_string(index=False, float_format=fmt))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    args = ap.parse_args()
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    if args.fetch:
        for interval in ("1d", "4h"):
            fetch(interval).to_csv(OUT / "raw" / f"{interval}.csv", index=False)
    daily, h4 = load("1d"), load("4h")
    pd.set_option("display.width", 250, "display.max_columns", 40, "display.max_rows", 200)
    fmt = lambda x: f"{x:.4f}"

    gaps_d = int((daily.index.to_series().diff() > pd.Timedelta(days=1)).sum())
    gaps_4 = h4.index.to_series().diff()
    missing_4 = int((gaps_4[gaps_4 > pd.Timedelta(hours=4)] / pd.Timedelta(hours=4) - 1).sum())
    print(f"日线 {daily.index[0].date()}~{daily.index[-1].date()} {len(daily)} 根 缺口 {gaps_d}；4h {len(h4)} 根 至 {h4.index[-1]} 缺 {missing_4} 根")

    states = regime_states(daily)
    ref, turns, last_ext = reference_cycles(daily["close"])
    table, lags, hold = evaluate_regimes(daily, states, ref, turns)
    table.to_csv(OUT / "regime_rules.csv", index=False)
    lags.to_csv(OUT / "regime_lags.csv", index=False)
    states.assign(ref=ref, close=daily["close"]).to_csv(OUT / "regime_daily.csv")
    print("\n参照拐点:", [(str(t.date()), "牛" if s == BULL else "熊") for t, s in turns])
    print(f"当前参照段极值 {last_ext[0].date()} {last_ext[1]:.2f}，最新收盘 {daily['close'].iloc[-1]:.2f}")
    print("\n规则评估（持有:", {k: round(v, 4) for k, v in hold.items()}, ")")
    print(table.to_string(index=False, float_format=fmt))
    print("\n拐点滞后\n", lags.to_string(index=False, float_format=fmt))
    print("\n滞后中位数\n", lags.groupby(["rule", "to"])[["lag_days", "move_at_detect"]].median().to_string(float_format=fmt))

    c = daily["close"]
    wk = weekly_close(daily)
    dif_w, _ = macd(wk)
    sma200 = c.rolling(200).mean()
    current = {"date": str(daily.index[-1].date()), "close": c.iloc[-1], "sma50": c.rolling(50).mean().iloc[-1],
               "sma200": sma200.iloc[-1], "sma200_20d_ago": sma200.iloc[-21], "week_close": wk.iloc[-1],
               "week_end": str(wk.index[-1].date()), "sma50w": wk.rolling(50).mean().iloc[-1], "weekly_dif": dif_w.iloc[-1]}
    for rule in REGIME_RULES:
        s = states[rule].dropna()
        since = s.index[(s != s.shift()).to_numpy()][-1]
        current[rule] = {BULL: "牛", BEAR: "熊", MID: "过渡"}[int(s.iloc[-1])] + f" 自 {since.date()}"
    print("\n当前状态", json.dumps(current, ensure_ascii=False, indent=1, default=float))
    (OUT / "current.json").write_text(json.dumps(current, ensure_ascii=False, indent=1, default=float))

    sig = build_signals(h4)
    fwd = forward_returns(h4)
    nxt_open = h4["open"].shift(-1)
    hits = sig.index[sig["B6"] & (sig.index >= "2021-01-01")]
    print(f"\nB6 2021 起 {len(hits)} 次，次根开盘:", [(str(t + pd.Timedelta(hours=4)), nxt_open[t]) for t in hits])
    report_signals(h4, sig, fwd, bar_regime(h4.index, states), table, REGIME_RULES, "R1", OUT, fmt)

    print("\n" + "=" * 30 + " 4 小时口径 " + "=" * 30)
    out4 = OUT / "4h"
    out4.mkdir(exist_ok=True)
    st4 = regime_states_4h(h4)
    ref4 = bar_regime(h4.index, ref.to_frame("ref"))["ref"]
    turns4 = [(t + pd.Timedelta(hours=20), s_) for t, s_ in turns]
    table4, lags4, hold4 = evaluate_regimes(h4, st4, ref4, turns4, RULES_4H, 2190)
    table4.to_csv(out4 / "regime_rules.csv", index=False)
    lags4.to_csv(out4 / "regime_lags.csv", index=False)
    print("规则评估（持有:", {k: round(v, 4) for k, v in hold4.items()}, ")")
    print(table4.to_string(index=False, float_format=fmt))
    print("\n拐点滞后\n", lags4.to_string(index=False, float_format=fmt))
    print("\n滞后中位数\n", lags4.groupby(["rule", "to"])[["lag_days", "move_at_detect"]].median().to_string(float_format=fmt))
    c4 = h4["close"]
    cur4 = {"bar_open": str(h4.index[-1]), "close": c4.iloc[-1], "ema50": ema(c4, 50).iloc[-1], "ema200": ema(c4, 200).iloc[-1],
            "vegas_fast": ((ema(c4, 144) + ema(c4, 169)) / 2).iloc[-1], "vegas_slow": ((ema(c4, 576) + ema(c4, 676)) / 2).iloc[-1],
            "ema676": ema(c4, 676).iloc[-1], "ema676_120_ago": ema(c4, 676).iloc[-121], "sma1200": c4.rolling(1200).mean().iloc[-1]}
    for rule in RULES_4H:
        s_ = st4[rule].dropna()
        since = s_.index[(s_ != s_.shift()).to_numpy()][-1]
        cur4[rule] = {BULL: "牛", BEAR: "熊", MID: "过渡"}[int(s_.iloc[-1])] + f" 自 {since}"
    print("\n当前状态", json.dumps(cur4, ensure_ascii=False, indent=1, default=float))
    (out4 / "current.json").write_text(json.dumps(cur4, ensure_ascii=False, indent=1, default=float))
    report_signals(h4, sig, fwd, st4, table4, RULES_4H, "K3", out4, fmt)

    for year, (a, b) in {"2022": ("2022-01-01", "2023-01-01"), "2024": ("2024-01-01", "2025-01-01"), "2026前11月": ("2026-01-01", "2026-12-01")}.items():
        eq = simulate(h4, pd.Series(1.0, index=h4.index), pd.Timestamp(a), pd.Timestamp(b))
        print(f"对账 持有 {year}: {eq.iloc[-1] - 1:+.4%}")


if __name__ == "__main__":
    main()
