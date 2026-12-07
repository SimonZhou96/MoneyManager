import json

import pytest

from web.ndx_premarket import apply_ndx_premarket


@pytest.fixture
def outlook(tmp_path, monkeypatch):
    monkeypatch.setenv("NDX_FORWARD_FORECAST_DIR", str(tmp_path))
    day = "2026-12-07"
    data = {
        "sessions": [day, "2026-12-08"], "base_date": "2026-12-04", "base_close": 27000,
        "calendar": "XNYS", "forecast_offset_sessions": 0,
        "daily_forecasts": [{"date": day, "open": 27000, "close": 27010, "direction": "涨"},
                            {"date": "2026-12-08", "open": 27020, "close": 27040, "direction": "涨"}],
    }
    row = {
        "session": day, "checkpoint": "63a9981",
        "cutoff": "2026-12-07T14:20:00+00:00", "captured_at": "2026-12-07T14:19:42+00:00",
        "daily_context": {"NDX": "2026-12-04"}, "yesterday": 27000,
        "nq_only": {"开盘": 26850, "直接收盘": 26920, "分解收盘": 27100},
        "enhanced": {"开盘": 27120, "直接收盘": 27300},
        "signal": {"直接收盘": False},
    }
    return data, row, tmp_path / f"{day}.json"


def test_uses_only_nq_for_the_first_session(outlook):
    data, row, path = outlook
    path.write_text(json.dumps(row))
    original_second_day = data["daily_forecasts"][1].copy()

    cache_input = apply_ndx_premarket(data)

    assert cache_input["open"] == 26850 and cache_input["close"] == 26920
    assert data["daily_forecasts"][0]["direction"] == "涨"
    assert data["ndx_premarket"]["close_direction"] == "跌"
    assert data["ndx_premarket"]["close_change_pct"] == -.30
    assert data["ndx_premarket"]["close_signal"] is False
    assert data["daily_forecasts"][1] == original_second_day


@pytest.mark.parametrize("invalid", [
    {"captured_at": "2026-12-07T14:20:00+00:00"},
    {"captured_at": "2026-12-07T14:18:59+00:00"},
    {"daily_context": {"NDX": "2026-12-03"}},
    {"nq_only": None},
    {"yesterday": 26000},
])
def test_keeps_daily_forecast_when_snapshot_cannot_be_used(outlook, invalid):
    data, row, path = outlook
    path.write_text(json.dumps({**row, **invalid}))

    assert apply_ndx_premarket(data) is None
    assert data["daily_forecasts"][0]["close"] == 27010
    assert "ndx_premarket" not in data
