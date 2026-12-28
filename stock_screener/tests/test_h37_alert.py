import json
from unittest.mock import MagicMock

import pandas as pd
import pytest

from worker import h37_alert as alert


def bars(count=3):
    return pd.DataFrame([dict(open_time=index * alert.BAR, close_time=(index + 1) * alert.BAR - 1,
                              open=100, high=101, low=99) for index in range(count)])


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


def test_timeout_uses_next_open():
    state = position()
    end = (1 + alert.MAX_BARS) * alert.BAR
    alert.check_exit(state, end, 110, 89, 101, end + 100)
    assert state["events"][0]["event"] == "到期"
    assert state["events"][0]["price"] == 101
    assert state["events"][0]["time"] == end


def test_stream_and_delivery_retry(monkeypatch, tmp_path):
    state = position()
    connection = MagicMock()
    connection.__enter__.return_value.recv.return_value = json.dumps(
        {"E": alert.BAR + 5000, "k": {"t": alert.BAR, "h": "105", "l": "99", "o": "100", "x": False}})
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
    assert "止盈" in sender.call_args.args[1]


def test_stale_data_does_not_advance(monkeypatch):
    response = MagicMock()
    response.json.return_value = [[0] * 12]
    monkeypatch.setattr(alert.requests, "get", lambda *args, **kwargs: response)
    with pytest.raises(ValueError, match="K 线缺失"):
        alert.fetch_bars()
