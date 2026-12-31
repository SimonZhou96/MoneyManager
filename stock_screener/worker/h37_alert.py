"""BTCUSDT 现货 H37-LIVE 线上生效版前向模拟提醒。

规则见 docs/quant-research-h37-spec.md 的 H37-LIVE 一节：A1 或 A6 次根开盘买入，
止损 8%，收盘跌破 SMA20 后次根开盘卖出，不设止盈和到期。
"""
import argparse
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timezone, timedelta
import fcntl
import io
import json
import logging
import os
from pathlib import Path
import time
from urllib.request import getproxies

import pandas as pd
import requests
from websockets.sync.client import connect

from feishu_app_client import _load_dotenv, send_text_to_chat
from feishu_notifier import send_feishu_text
from scripts.run_h37_bottom_yearly import COST, SL, build_entries
from scripts.run_h37_regime import API, COLS

ROOT = Path.home() / "Library/Application Support/MoneyManager/h37"
STATE = ROOT / "live.json"  # 审核版（固定止盈止损）的记录留在 state.json，不混用
STREAM = "wss://data-stream.binance.vision:443/ws/btcusdt@kline_4h"
BAR = 4 * 3600 * 1000
BEIJING = timezone(timedelta(hours=8))
LIVE_START = int(pd.Timestamp("2026-12-28").timestamp() * 1000)  # 生效柱开盘，其后买入才算前向样本
WARMUP = 300  # 与回测一致，前 300 根不出信号


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def fetch_bars():
    response = requests.get(API, params={"symbol": "BTCUSDT", "interval": "4h", "limit": 1000},
                            timeout=(5, 15))
    response.raise_for_status()
    bars = pd.DataFrame([row[:len(COLS)] for row in response.json()], columns=COLS)
    current = int(time.time() // 14400) * BAR
    if len(bars) != 1000 or bars.open_time.iloc[-1] != current or not bars.open_time.diff().iloc[1:].eq(BAR).all():
        raise ValueError("K 线缺失或尚未更新")
    bars.index = pd.to_datetime(bars.open_time, unit="ms")
    return bars.astype(float)


def record(state, event, when, price, kind, net=None):
    state["events"].append(dict(event=event, time=when, price=price, kind=kind, net=net, sent=False))


def check_stop(state, low, when):
    position = state["position"]
    stop = position["price"] * (1 - SL)
    if low <= stop:
        record(state, "止损", when, stop, position["kind"], stop / position["price"] - 1 - COST)
        state["position"] = None


def advance(state, bars, *, observed_at_ms=None):
    """与 run_h37_fakeout.simulate 的 E0 同口径：先按开盘执行均线离场和入场，再查本柱止损。"""
    current = int(bars.open_time.iloc[-1])
    floor = int(bars.open_time.iloc[WARMUP])
    if "last" not in state and LIVE_START < floor:
        logging.warning("生效时点已超出可回补窗口，前向记录从北京时间 %s 起算", timestamp(floor))
    last = state.get("last", max(LIVE_START, floor))
    if last < floor or last > current or last % BAR:
        raise ValueError("进度超出行情范围，请核对本地状态和时间")
    closed = bars.iloc[:-1]
    entries = build_entries(closed)
    average = closed.close.rolling(20).mean()
    below = closed.close < average
    cross = (below & ~below.shift(1, fill_value=True) & average.notna()).to_numpy()
    first = len(bars) - 1 - (current - last) // BAR
    for index in range(first, len(bars)):
        row = bars.iloc[index]
        start = int(row.open_time)
        if start > last:
            position = state["position"]
            if position and position["time"] < start and cross[index - 1]:
                record(state, "均线离场", start, float(row.open), position["kind"],
                       float(row.open) / position["price"] - 1 - COST)
                state["position"] = None
            signal = entries.iloc[index - 1]
            if not state["position"] and (signal.A1 or signal.A6):
                kind = "三重底" if signal.A6 else "均线买盘"
                state["position"] = dict(time=start, price=float(row.open), kind=kind)
                record(state, "入场", start, float(row.open), kind)
        if state["position"]:
            observed = int(time.time() * 1000) if observed_at_ms is None else observed_at_ms
            check_stop(state, float(row.low), min(int(row.close_time), observed))
        state["last"] = start


def message(event):
    price = event["price"]
    lines = [f"H37 线上生效版模拟{event['event']} · BTCUSDT 现货 · {event['kind']}",
             f"北京时间 {timestamp(event['time'])} · 参考价 {price:.2f} USDT"]
    if event["net"] is None:
        lines.append(f"止损 {price * (1 - SL):.2f} · 4 小时收盘跌破 SMA20 后下一根开盘卖出")
    else:
        lines.append(f"模拟扣费收益 {event['net']:+.2%}")
    return "\n".join(lines)


def channel():
    if os.getenv("FEISHU_WEBHOOK_URL", "").strip():
        return "Webhook"
    if all(os.getenv(key, "").strip() for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_CHAT_ID")):
        return "应用机器人"
    return "未配置"


def send(body):
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        if channel() == "Webhook":
            return send_feishu_text(os.environ["FEISHU_WEBHOOK_URL"].strip(), body)
        return channel() == "应用机器人" and send_text_to_chat(body)


def save(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    temp.replace(STATE)


def deliver(state):
    for event in state["events"]:
        if event["sent"]:
            continue
        if channel() == "未配置" or not send(message(event)):
            logging.warning("飞书待发 %s %s", event["event"], timestamp(event["time"]))
            return
        event["sent"] = True
        save(state)
        logging.info("飞书已发 %s %s", event["event"], timestamp(event["time"]))


def monitor(state, deadline):
    proxy = getproxies().get("https", True)
    with connect(STREAM, proxy=proxy, open_timeout=10, close_timeout=2) as stream:
        retry_at = time.time() + 60
        while state["position"] and time.time() < deadline:
            data = json.loads(stream.recv(timeout=20))
            candle = data["k"]
            if candle["t"] != state["last"]:
                return
            check_stop(state, float(candle["l"]), data["E"])
            if not state["position"]:
                save(state)
                deliver(state)
                return
            if candle["x"]:
                return
            if time.time() >= retry_at and channel() != "未配置":
                deliver(state)
                retry_at = time.time() + 60


def run():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(STATE.read_text()) if STATE.exists() else {"position": None, "events": []}
        logging.info("H37 线上生效版启动，飞书%s", channel())
        next_check = 0
        while True:
            try:
                if time.time() >= next_check:
                    bars = fetch_bars()
                    advance(state, bars)
                    save(state)
                    next_check = (state["last"] + BAR) / 1000 + 5
                    logging.info("已检查至北京时间 %s，模拟持仓 %s", timestamp(state["last"]), bool(state["position"]))
                deliver(state)
                pending = any(not event["sent"] for event in state["events"])
                if state["position"]:
                    monitor(state, next_check)
                    next_check = 0
                else:
                    delay = max(1, next_check - time.time())
                    time.sleep(min(60, delay) if pending and channel() != "未配置" else delay)
            except Exception as exc:
                logging.warning("检查异常 %s，60 秒后补查", type(exc).__name__)
                time.sleep(60)
                next_check = 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "test-feishu", "daemon"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    _load_dotenv()
    if args.action == "daemon":
        run()
    elif args.action == "test-feishu":
        if not send("H37 线上生效版 BTCUSDT 模拟行情提醒测试"):
            raise SystemExit(f"发送失败，请检查飞书配置和群权限（{channel()}）")
        print("飞书发送成功")
    else:
        state = {"position": None, "events": []}
        advance(state, fetch_bars())
        print(f"BTCUSDT 4h 已检查至北京时间 {timestamp(state['last'])}，飞书{channel()}")
        print("\n".join(map(message, state["events"])) or "生效以来无入场信号")
        print("当前模拟持仓", state["position"] or "无")


if __name__ == "__main__":
    main()
