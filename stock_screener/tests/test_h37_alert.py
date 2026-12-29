import json
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from scripts.run_h37_fakeout import prepare, run_trades
from worker import h37_alert as alert


@pytest.fixture(autouse=True)
def short_history(monkeypatch):
    monkeypatch.setattr(alert, "WARMUP", 0)
    monkeypatch.setattr(alert, "LIVE_START", 0)


def bars(count=3):
    return pd.DataFrame([dict(open_time=index * alert.BAR, close_time=(index + 1) * alert.BAR - 1,
                              open=100.0, high=101.0, low=99.0, close=100.0) for index in range(count)])


def position():
    return {"position": {"time": alert.BAR, "price": 100, "kind": "均线买盘"}, "events": [], "last": alert.BAR}


def test_closed_only_and_restart(monkeypatch):
    source = bars()
    signals = MagicMock(return_value=pd.DataFrame({"A1": [False, True], "A6": [False, False]}))
    monkeypatch.setattr(alert, "build_entries", signals)
    state = {"position": None, "events": []}
    alert.advance(state, source)
    assert len(signals.call_args.args[0]) == 2
    assert state["position"]["time"] == 2 * alert.BAR
    restored = json.loads(json.dumps(state))
    alert.advance(restored, source)
    assert restored == state


def test_catchup_and_single_position(monkeypatch):
    source = bars(5)
    source.loc[2, ["high", "low"]] = [106, 90]
    monkeypatch.setattr(alert, "build_entries", lambda frame: pd.DataFrame(
        {"A1": [False, True, False, False], "A6": [False, False, False, True]}))
    state = position()
    alert.advance(state, source)
    assert [event["event"] for event in state["events"]] == ["止损", "入场"]
    assert state["events"][0]["net"] == pytest.approx(-0.08 - alert.COST)
    assert state["position"]["kind"] == "三重底"
    assert state["position"]["time"] == 4 * alert.BAR


def test_sma_exit_uses_next_open(monkeypatch):
    source = bars(26)
    source.loc[23, "close"] = 99.5
    source.loc[24, "open"] = 99
    monkeypatch.setattr(alert, "build_entries", lambda frame: pd.DataFrame(
        {"A1": [False] * len(frame), "A6": [False] * len(frame)}))
    state = position()
    alert.advance(state, source)
    event = state["events"][0]
    assert (event["event"], event["price"], event["time"]) == ("均线离场", 99, 24 * alert.BAR)
    assert event["net"] == pytest.approx(-0.01 - alert.COST)
    assert state["position"] is None


@pytest.mark.parametrize("seed", range(5))
def test_matches_backtest(monkeypatch, seed):
    monkeypatch.setattr(alert, "WARMUP", 300)
    rng = np.random.default_rng(seed)
    count = 1000
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.012, count)))
    opening = np.r_[100, close[:-1]]
    volume = rng.uniform(1, 2, count)
    source = pd.DataFrame({
        "open_time": np.arange(count) * alert.BAR, "close_time": (np.arange(count) + 1) * alert.BAR - 1,
        "open": opening, "high": np.maximum(opening, close) * (1 + rng.uniform(0, 0.01, count)),
        "low": np.minimum(opening, close) * (1 - rng.uniform(0, 0.01, count)), "close": close,
        "volume": volume, "taker_base": volume * rng.uniform(0.35, 0.65, count)})
    expected, _ = run_trades(prepare(source.iloc[:-1]), "E0")
    state = {"position": None, "events": []}
    alert.advance(state, source)
    buys = [event for event in state["events"] if event["event"] == "入场"]
    sells = [event for event in state["events"] if event["event"] != "入场"]
    assert len(expected) >= 3
    assert [buy["time"] // alert.BAR - 1 for buy in buys[:len(expected)]] == expected.p.tolist()
    np.testing.assert_allclose([sell["net"] for sell in sells[:len(expected)]], expected.net, rtol=0, atol=1e-12)
    assert len(buys) - len(expected) <= 1


def test_stream_and_delivery_retry(monkeypatch, tmp_path):
    state = position()
    connection = MagicMock()
    connection.__enter__.return_value.recv.return_value = json.dumps(
        {"E": alert.BAR + 5000, "k": {"t": alert.BAR, "h": "105", "l": "92", "o": "100", "x": False}})
    monkeypatch.setattr(alert, "connect", lambda *args, **kwargs: connection)
    monkeypatch.setattr(alert, "STATE", tmp_path / "state.json")
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://example.invalid/test")
    sender = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(alert, "send_feishu_text", sender)
    alert.monitor(state, alert.time.time() + 60)
    assert state["position"] is None
    assert not json.loads(alert.STATE.read_text())["events"][0]["sent"]
    alert.deliver(state)
    alert.deliver(json.loads(alert.STATE.read_text()))
    assert sender.call_count == 2
    assert "止损" in sender.call_args.args[1]


def test_stale_data_does_not_advance(monkeypatch):
    response = MagicMock()
    response.json.return_value = [[0] * 12]
    monkeypatch.setattr(alert.requests, "get", lambda *args, **kwargs: response)
    with pytest.raises(ValueError, match="K 线缺失"):
        alert.fetch_bars()
