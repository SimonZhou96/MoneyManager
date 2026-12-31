"""Drive the unmodified H37 worker with local inputs inside replay.sh's sandbox."""
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import socket
import statistics
import sys


class HarnessError(BaseException):
    """Keep substitute contract failures out of the worker retry loop."""


def require(condition, reason):
    if not condition:
        raise HarnessError(reason)


def kernel_denies(action):
    try:
        action()
    except PermissionError:
        return True
    raise AssertionError("System sandbox permitted a forbidden action")


stage, outside = (Path(arg).resolve() for arg in sys.argv[1:])
require(Path.home() == stage / "home" and Path.cwd() == stage, "Unisolated HOME or cwd")
require(set(os.environ) == {
    "HOME", "TMPDIR", "TZ", "PATH", "LC_ALL", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
}, "Unexpected inherited environment")
with socket.socket() as probe:
    # Bind attempts no connection or transmission.
    bind_blocked = kernel_denies(lambda: probe.bind(("127.0.0.1", 0)))
isolation = {
    "kernel_loopback_bind_denied": bind_blocked,
    "kernel_outside_canary_read_denied": kernel_denies((outside / "outside-read").read_bytes),
    "kernel_outside_canary_write_denied": kernel_denies(lambda: (outside / "outside-write").touch()),
    "sanitized_environment_and_temporary_home": True,
}
guard_hits = []


def guard(event, args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.posix_spawn")) or event in {
        "os.system", "os.fork", "pty.spawn",
    }:
        guard_hits.append(event)
        raise PermissionError("Offline guard")


sys.addaudithook(guard)
require(kernel_denies(socket.socket), "Python socket guard")
require(kernel_denies(lambda: os.system("false")), "Python child-process guard")
isolation["python_guard_self_test"] = list(guard_hits)
guard_hits.clear()
sys.path.insert(0, str(stage / "code"))

import pandas as pd
from worker import h37_alert as alert

# urllib3 probes IPv6 by opening a socket at import. The guard rejects creation,
# before it can bind. Keep import probes distinct from worker activity.
require(all(event == "socket.__new__" for event in guard_hits), "Unexpected import-side operation")
isolation["blocked_import_socket_probes"] = list(guard_hits)
guard_hits.clear()


BAR = alert.BAR
LOG = logging.getLogger()
LOG.setLevel(logging.INFO)
EXPECTED_DIGESTS = {
    "btc.csv": "4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983",
    "baseline.csv": "1d9023ed10f5e705fae502f4c796a96edc2594e85dc8b8b143f75b991c8ad97a",
}
ORIGINAL_PREFIX = "0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569"


def utc(ms):
    return pd.Timestamp(int(ms), unit="ms", tz="UTC").isoformat()


class PauseRun(BaseException):
    """Stop a worker loop at the next test-controlled yield."""


class FixtureClock:
    now = 0
    after_sleep = None

    def time(self):
        return self.now / 1000

    def sleep(self, delay):
        sleeps.append(delay)
        if self.after_sleep is None:
            raise PauseRun
        resume = self.after_sleep
        self.after_sleep = None
        self.now += int(delay * 1_000)
        resume()


class LocalResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return [list(row) for row in rows]


class LocalStream:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def recv(self, timeout):
        require(timeout == 20, "Unexpected WebSocket timeout")
        if not stream_frames:
            raise PauseRun
        return json.dumps(stream_frames.pop(0))


def get(url, *, params, timeout):
    require(url == alert.API and params == {"symbol": "BTCUSDT", "interval": "4h", "limit": 1000},
            "Unexpected request from the worker")
    require(timeout == (5, 15), "Unexpected REST timeout")
    rest_calls.append({
        "served_at_utc": utc(clock.now), "row_count": len(rows),
        "first_open_utc": utc(rows[0][0]), "last_open_utc": utc(rows[-1][0]),
        "missing_open_intervals": sum(b[0] - a[0] != BAR for a, b in zip(rows, rows[1:])),
    })
    return LocalResponse()


def connect(url, **kwargs):
    require(url == alert.STREAM and kwargs == {"proxy": True, "open_timeout": 10, "close_timeout": 2},
            "Unexpected WebSocket connection")
    stream_calls.append("local WebSocket")
    return LocalStream()


def webhook(endpoint, body):
    require(endpoint == "https://example.invalid/h37-offline", "Unexpected notification config")
    outbox.append(body)
    if failures:
        return failures.pop(0)
    return True


def reject_chat(*_args, **_kwargs):
    raise HarnessError("Unexpected app-bot path")


clock = FixtureClock()
rows, stream_frames, outbox, failures, sleeps, rest_calls, stream_calls = ([] for _ in range(7))
alert.time = clock
alert.requests.get, alert.connect = get, connect
alert.getproxies = dict
alert.send_feishu_text, alert.send_text_to_chat = webhook, reject_chat
require(alert.ROOT.is_relative_to(stage / "home"), "Default worker state escaped the synthetic home")
alert._load_dotenv()
require(alert.channel() == "Webhook", "Synthetic config did not load")

# Verify all three substitutes with synthetic inputs before opening any historical fixture.
clock.now = 999 * BAR + 5_000
rows.extend([[i * BAR, 100, 100, 100, 100, 1, (i + 1) * BAR - 1, 100, 1, .5, 50]
             for i in range(1000)])
require(len(alert.fetch_bars()) == 1000, "REST fixture self-test")
require(alert.send("synthetic webhook self-test") and outbox == ["synthetic webhook self-test"],
        "Webhook fixture self-test")
stream_frames.append({"synthetic": True})
with alert.connect(alert.STREAM, proxy=True, open_timeout=10, close_timeout=2) as stream:
    require(json.loads(stream.recv(timeout=20)) == {"synthetic": True}, "WebSocket fixture self-test")
isolation["local_substitute_self_test"] = {"REST": len(rest_calls), "webhook": len(outbox), "WebSocket": len(stream_calls)}
print("Isolation and three local substitutes passed", flush=True)
for buffer in (rows, outbox, rest_calls, stream_calls):
    buffer.clear()

digests = {path: hashlib.sha256((stage / "data" / path).read_bytes()).hexdigest()
           for path in EXPECTED_DIGESTS}
require(digests == EXPECTED_DIGESTS, "Frozen input checksum changed")
prefix = b"".join((stage / "data/btc.csv").read_bytes().splitlines(keepends=True)[:20505])
require(hashlib.sha256(prefix).hexdigest() == ORIGINAL_PREFIX, "Original D40 prefix checksum changed")
bars = pd.read_csv(stage / "data/btc.csv")
expected = pd.read_csv(stage / "data/baseline.csv")
delta = bars.open_time.diff().dropna()
require(len(bars) == 20522 and delta.gt(0).all() and bars.open_time.mod(BAR).eq(0).all()
        and bars.close_time.ge(bars.open_time).all(), "Unexpected historical data shape")
nonstandard_closes = bars[bars.close_time.ne(bars.open_time + BAR - 1)]
data = {
    "sha256": digests, "d40_prefix_sha256": ORIGINAL_PREFIX, "rows": len(bars),
    "first_open_utc": utc(bars.open_time.iat[0]), "last_open_utc": utc(bars.open_time.iat[-1]),
    "last_close_utc": utc(bars.close_time.iat[-1]), "duplicates": int(bars.open_time.duplicated().sum()),
    "gap_intervals": int(delta.ne(BAR).sum()), "missing_bars": int((delta // BAR - 1).sum()),
    "baseline_closed_trades": int(expected.closed.sum()),
    "nonstandard_close_times": [
        {"open_utc": utc(row.open_time), "archived_close_utc": utc(row.close_time),
         "difference_ms": int(row.close_time - row.open_time - BAR + 1)}
        for row in nonstandard_closes.itertuples()
    ],
}
print(f"Frozen offline data verified: {data['rows']} rows, {data['missing_bars']} historical gaps in bars", flush=True)


def choose(name, saved=None):
    alert.ROOT = stage / "home" / name
    alert.STATE = alert.ROOT / "live.json"
    outbox.clear()
    failures.clear()
    stream_frames.clear()
    if saved is not None:
        alert.ROOT.mkdir()
        alert.save(saved)


def flat(last=None):
    state = {"position": None, "events": []}
    if last is not None:
        state["last"] = last
    return state


def feed(end, *, missing=False, stale=False):
    """Serve exactly 1000 observations, retaining only current-open information."""
    clock.now = int(bars.open_time.iat[end]) + 5_000
    last = end - int(stale)
    start = last - 999 - int(missing)
    section = bars.iloc[start:last + 1].copy()
    if missing:
        section = section.drop(section.index[-3])
    require(section.iloc[:-1].close_time.lt(clock.now).all(), "Future data in the closed window")
    require(section.close_time.eq(section.open_time + BAR - 1).all(), "Fixture crossed a nonstandard close time")
    if not stale:
        section.loc[last, ["high", "low", "close"]] = section.loc[last, "open"]
        section.loc[last, ["volume", "quote_volume", "trades", "taker_base", "taker_quote"]] = 0
    rows[:] = list(section.itertuples(index=False, name=None))


def run(label):
    log = io.StringIO()
    handler = logging.StreamHandler(log)
    LOG.addHandler(handler)
    counts = len(outbox), len(rest_calls), len(stream_calls), len(sleeps)
    start_clock = clock.now
    try:
        alert.run()
    except PauseRun:
        pass
    finally:
        LOG.removeHandler(handler)
    state = json.loads(alert.STATE.read_text()) if alert.STATE.exists() else None
    trace.append({
        "case": label, "clock_utc": utc(start_clock), "end_clock_utc": utc(clock.now),
        "logs": log.getvalue().splitlines(),
        "local_notifications": outbox[counts[0]:], "local_rest_requests": rest_calls[counts[1]:],
        "local_stream_connections": len(stream_calls) - counts[2], "sleep_seconds": sleeps[counts[3]:],
        "state": state,
    })
    return state


def row_at(entry):
    selected = expected[expected.entry_time == entry + "+00:00"]
    require(len(selected) == 1, "Historical trade fixture is not unique")
    return next(selected.itertuples(index=False))


def check_pair(base, state, *, ws_time=None):
    buy, sell = state["events"]
    entry_signal = int(bars.open_time.iat[base.p])
    kind = {"均线买盘": "A1", "三重底": "A6"}[buy["kind"]]
    require(buy["event"] == "入场" and kind == base.kind
            and buy["time"] - BAR == entry_signal
            and utc(buy["time"]) == pd.Timestamp(base.entry_time).isoformat(), "Mismatch at buy")
    require(math.isclose(buy["price"], base.entry_price, abs_tol=1e-10, rel_tol=0), "Entry price mismatch")
    stop = base.exit_reason == "8%止损"
    exit_expected = int(bars.close_time.iat[base.q] if stop else bars.open_time.iat[base.q + 1])
    exit_trigger = int(bars.open_time.iat[base.q])
    require(utc(exit_expected) == pd.Timestamp(base.exit_time).isoformat(), "Baseline exit record mismatch")
    require(sell["event"] == ("止损" if stop else "均线离场")
            and sell["time"] == (exit_expected if ws_time is None else ws_time)
            and sell["time"] // BAR * BAR == (exit_expected // BAR * BAR),
            "Exit calculation or execution candle mismatch")
    require(math.isclose(sell["price"], base.exit_price, abs_tol=1e-10, rel_tol=0), "Exit price mismatch")
    require(math.isclose(sell["net"], base.net, abs_tol=1e-12, rel_tol=0), "Net return mismatch")
    require(all(event["sent"] for event in (buy, sell)) and state["position"] is None, "Delivery or exit incomplete")
    comparisons.append({
        "kind": kind, "entry_signal_open_utc": utc(entry_signal),
        "entry_exec_utc": utc(buy["time"]), "entry_reference_price": buy["price"],
        "exit": sell["event"], "exit_trigger_bar_open_utc": utc(exit_trigger),
        "backtest_exit_exec_utc": utc(exit_expected), "worker_exit_event_utc": utc(sell["time"]),
        "exit_reference_price": sell["price"], "net_return": sell["net"], "baseline_net_return": base.net,
        "event_source": "synthetic WebSocket exchange event time" if ws_time else "local REST replay",
    })


trace, comparisons = [], []
heartbeat_end = len(bars) - 1
choose("heartbeat")
feed(heartbeat_end)
heartbeat = run("no_signal_heartbeat")
require(heartbeat["events"] == [] and heartbeat["position"] is None and not outbox
        and any("已检查至北京时间" in line for line in trace[-1]["logs"]), "Heartbeat mismatch")
heartbeat_duplicate = run("no_signal_repeat_same_bar")
require(heartbeat_duplicate == heartbeat and not outbox, "Heartbeat repeat modified events")

a6 = row_at("2026-11-14T20:00:00")
choose("a6", flat(int(bars.open_time.iat[a6.p - 1])))
feed(a6.b)
entry = run("A6_entry")
require(len(entry["events"]) == len(outbox) == 1 and entry["position"], "Expected one A6 entry")
require(run("A6_restart_same_bar") == entry and len(outbox) == 1, "A6 entry repeated after reloading state")
feed(a6.q)
before_exit = run("A6_exit_signal_candle_still_open")
require(len(before_exit["events"]) == 1 and before_exit["position"], "Exposed an unclosed sell signal")
feed(a6.q + 1)
closed = run("A6_SMA20_exit")
check_pair(a6, closed)
require(run("A6_restart_after_exit") == closed and len(outbox) == 2, "A6 exit repeated after reloading state")

a1 = row_at("2026-12-21T20:00:00")
choose("a1-catchup", flat(int(bars.open_time.iat[a1.p - 1])))
feed(a1.q + 1)
closed = run("A1_catchup_with_complete_bars")
check_pair(a1, closed)
require(len(outbox) == 2, "Catch-up duplicated or dropped an event")

stop = row_at("2025-03-07T20:00:00")
choose("stop-rest", flat(int(bars.open_time.iat[stop.p - 1])))
feed(stop.q + 1)
check_pair(stop, run("A1_historical_REST_stop_catchup"))

choose("stop-ws", flat(int(bars.open_time.iat[stop.p - 1])))
feed(stop.b)
run("A1_entry_before_WebSocket_stop")
feed(stop.q)
# No historical intrabar ticks are available. Deliver a synthetic event carrying a
# threshold-crossing low and a synthetic timestamp within the known stop candle.
ws_time = clock.now
stream_frames.append({"E": ws_time, "k": {
    "t": int(bars.open_time.iat[stop.q]), "l": str(stop.exit_price), "x": False,
}})
check_pair(stop, run("A1_synthetic_WebSocket_stop"), ws_time=ws_time)

choose("gap", flat(int(bars.open_time.iat[a1.p - 1])))
seed = json.loads(alert.STATE.read_text())
feed(a1.q + 1, missing=True)
require(run("true_source_gap") == seed and not outbox
        and any("ValueError" in line for line in trace[-1]["logs"])
        and trace[-1]["sleep_seconds"] == [60], "Gap handling mismatch")
feed(a1.q + 1, stale=True)
require(run("stale_current_candle") == seed and not outbox
        and any("ValueError" in line for line in trace[-1]["logs"]), "Stale handling mismatch")
feed(a1.q + 1)
restored = run("gap_restored_on_next_run")
require(restored == closed, "Restored source did not recover the same events")

choose("gap-retry", flat(int(bars.open_time.iat[a1.p - 1])))
feed(a1.q + 1, missing=True)


def restore_feed():
    retry_time = clock.now
    feed(a1.q + 1)
    clock.now = retry_time


clock.after_sleep = restore_feed
retried = run("gap_restored_within_same_worker_loop")
require(retried == restored and len(outbox) == 2
        and trace[-1]["sleep_seconds"][0] == 60
        and len(trace[-1]["local_rest_requests"]) == 2, "Continuous worker did not recover after retry")

choose("too-old", flat(int(bars.open_time.iat[a1.q + 1 - 700])))
feed(a1.q + 1)
seed = json.loads(alert.STATE.read_text())
require(run("saved_cursor_outside_usable_window") == seed and not outbox
        and any("ValueError" in line for line in trace[-1]["logs"]), "Old cursor handling mismatch")

choose("delivery", flat(int(bars.open_time.iat[a6.p - 1])))
feed(a6.b)
failures.append(False)
unsent = run("local_delivery_failure")
require(len(outbox) == 1 and not unsent["events"][0]["sent"]
        and any("飞书待发" in line for line in trace[-1]["logs"]), "Failure was not persisted")
delivered = run("delivery_retry_after_state_reload")
require(len(outbox) == 2 and delivered["events"][0]["sent"] and outbox[0] == outbox[1], "Pending delivery did not retry")
require(run("delivered_state_reload") == delivered and len(outbox) == 2, "Acknowledged event was sent again")
# Recreate the pre-acknowledgement state after the same payload was locally accepted.
alert.save(unsent)
require(run("accepted_but_sent_flag_not_persisted") == delivered and len(outbox) == 3
        and outbox[2] == outbox[1], "Expected duplicate under uncertain acknowledgement")

choose("bad-state")
alert.ROOT.mkdir()
alert.STATE.write_text("{invalid JSON")
try:
    run("invalid_state")
except json.JSONDecodeError as exc:
    trace.append({"case": "invalid_state", "exception": type(exc).__name__, "escaped_worker_retry_loop": True})
else:
    raise AssertionError("Corrupt state did not fail outside the retry loop")


def sharpe(daily):
    if len(daily) < 2 or statistics.stdev(daily) == 0:
        return None
    return statistics.mean(daily) / statistics.stdev(daily) * math.sqrt(365)


SIMULATED_START = pd.Timestamp("2030-01-15T04:00:00Z")
ANNIVERSARY = SIMULATED_START + pd.DateOffset(months=12)


def review(label, closed_returns, months, strategy_daily, holding_daily, *, open_positions=0):
    at = SIMULATED_START + pd.DateOffset(months=months)
    reached = []
    if len(closed_returns) >= 30:
        reached.append("30 trades")
    if at >= ANNIVERSARY:
        reached.append("12 months")
    mean = statistics.mean(closed_returns) if closed_returns else None
    strategy = sharpe(strategy_daily)
    hold = sharpe(holding_daily)
    comparable = None not in (mean, strategy, hold)
    return {
        "case": label, "closed_trades": len(closed_returns), "open_positions": open_positions,
        "synthetic_observation_at_utc": at.isoformat(), "synthetic_anniversary_utc": ANNIVERSARY.isoformat(),
        "completed_months": months,
        "thresholds_reached": reached, "trade_net_mean": mean, "strategy_utc_daily_sharpe": strategy,
        "holding_utc_daily_sharpe": hold,
        "frozen_numeric_test": (mean > 0 and strategy >= hold) if reached and comparable else None,
        "production_decision": None,
    }


edge_cases = [
    review("below_both_thresholds_29_closed_1_open", [.01] * 29, 11,
           [.03, -.01, .02], [.025, -.02, .018], open_positions=1),
    review("30th_trade_first", [.01] * 30, 11, [.03, -.01, .02], [.025, -.02, .018]),
    review("12_months_first", [-.01] * 29, 12, [.03, -.01, .02], [.025, -.02, .018]),
    review("thresholds_same_time", [.01] * 30, 12, [.03, -.01, .02], [.025, -.02, .018]),
    review("zero_trades_at_12_months", [], 12, [0, 0, 0], [.025, -.02, .018]),
    review("zero_strategy_volatility", [.01] * 30, 11, [0, 0, 0], [.025, -.02, .018]),
    review("zero_hold_volatility", [.01] * 30, 11, [.03, -.01, .02], [0, 0, 0]),
    review("insufficient_daily_samples", [.01] * 30, 11, [.01], [.025, -.02, .018]),
    review("mean_exactly_zero", [0] * 30, 11, [.03, -.01, .02], [.025, -.02, .018]),
    review("sharpe_below_hold", [.01] * 30, 11, [.025, -.02, .018], [.03, -.01, .02]),
    review("sharpe_exactly_equal", [.01] * 30, 11, [.03, -.01, .02], [.03, -.01, .02]),
]
require([case["frozen_numeric_test"] for case in edge_cases] ==
        [None, True, False, True, None, None, None, None, False, False, True], "Boundary scenario mismatch")
require(not guard_hits, f"Replay attempted a forbidden socket or process operation: {guard_hits}")

result = {
    "scope": "Offline drill with historical data and synthetic fault injection",
    "versions": {"python": sys.version.split()[0], "pandas": pd.__version__},
    "production_sources_sha256": {str(path.relative_to(stage / "code")): hashlib.sha256(path.read_bytes()).hexdigest()
                                  for path in sorted((stage / "code").rglob("*.py")) if path.name != "replay.py"},
    "isolation": isolation, "data": data, "comparisons": comparisons, "run_trace": trace,
    "review_boundaries": edge_cases, "guard_hits_during_replay": guard_hits,
    "real_forward_events_added": 0, "real_forward_trades_added": 0,
}
(stage / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
print("Historical matches, fault paths and synthetic review boundaries verified", flush=True)
