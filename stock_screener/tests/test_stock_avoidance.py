import hashlib
import json

import duckdb
import exchange_calendars as calendars
import pandas as pd
import pytest

from scripts.run_stock_avoidance import MARKET_CALENDARS, china_coverage, run, timestamp


def test_current_signal_changes_at_early_close_and_never_falls_back_for_missing_data(tmp_path):
    before, after = (run("US", ["AAPL"], timestamp(instant), None, tmp_path, tmp_path)
                     for instant in ("2024-11-29T12:59:59-05:00", "2024-11-29T13:00:00-05:00"))
    assert before["expected_signal_date"] == "2024-10-31"
    assert after["expected_signal_date"] == "2024-11-29"
    assert after["state"] == "pending"
    assert after["actual_signal_date"] is None
    assert after["rows"] == [{"code": "AAPL", "decision": "pending"}]


@pytest.mark.parametrize(("market", "codes"), [
    ("HK", ["00001", "00002", "00003", "00004", "00005", "00006"]),
    ("US", ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]),
])
def test_recompute_verified_snapshot_and_reject_missing_session(tmp_path, market, codes):
    signal = "2026-11-30"
    calendar = calendars.get_calendar(MARKET_CALENDARS[market])
    dates = calendar.sessions[calendar.sessions <= signal][-250:].strftime("%Y-%m-%d")
    snapshot = tmp_path / market / signal
    snapshot.mkdir(parents=True)
    universe_path = snapshot / "universe.csv"
    bars_path = snapshot / "turnover.csv"
    pd.DataFrame({"code": codes}).to_csv(universe_path, index=False)
    bars = pd.MultiIndex.from_product([codes, dates], names=["code", "date"]).to_frame(index=False)
    bars["turnover"] = 1.0
    bars.loc[bars.code.eq(codes[-1]) & bars.date.eq(signal), "turnover"] = 0

    def publish(frame):
        frame.to_csv(bars_path, index=False)
        (snapshot / "manifest.json").write_text(json.dumps({
            "market": market, "signal_date": signal,
            "source": "Synthetic test fixture only", "available_at": "2026-12-01T00:00:00Z",
            "universe_sha256": hashlib.sha256(universe_path.read_bytes()).hexdigest(),
            "turnover_sha256": hashlib.sha256(bars_path.read_bytes()).hexdigest(),
        }))

    def report(instant="2026-12-13T12:00:00+08:00"):
        return run(market, [codes[0], codes[4], codes[5]], timestamp(instant), None, tmp_path, tmp_path)

    publish(bars)
    first = report()
    assert first["state"] == "current", first
    assert first["research_only"] is True
    assert first["actual_signal_date"] == signal
    assert first["eligible_count"] == 5
    assert [row["decision"] for row in first["rows"]] == ["not_flagged", "observe", "pending"]
    assert all(row["h11"] is None for row in first["rows"])
    assert report("2026-11-30T23:00:00Z")["state"] == "pending"

    bars.loc[bars.code.eq(codes[0]) & bars.date.isin(dates[-20:]), "turnover"] = 4
    publish(bars)
    updated = report()
    assert updated["rows"][0]["decision"] == "observe"
    assert updated["rows"][0]["ratio"] == pytest.approx(4 / (310 / 250))

    bars.iloc[:-1].to_csv(bars_path, index=False)
    assert "checksum mismatch" in report()["pending_reason"]
    publish(bars.iloc[:-1])
    assert "one finite" in report()["pending_reason"]


def test_a_share_coverage_distinguishes_suspension_from_missing_bar():
    signal = pd.Timestamp("2026-11-30")
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE security_master AS SELECT * FROM (VALUES
                ('SH', 'SSE', '600001', DATE '2020-01-01', NULL::DATE),
                ('SZ', 'SZSE', '000001', DATE '2020-01-01', NULL::DATE)
            ) AS t(security_id, exchange, symbol, list_date, delist_date);
            CREATE TABLE trade_calendar AS SELECT DATE '2026-11-30' AS calendar_date, 1 AS is_trading_day;
            CREATE TABLE bars AS SELECT * FROM (VALUES
                ('SH', DATE '2026-11-30', '3', 1, 0, 100, 10.0, 1.0),
                ('SZ', DATE '2026-11-30', '3', 0, 0, 0, 0.0, 0.0)
            ) AS t(security_id, trade_date, adjustflag, tradestatus, isST, volume, close, turn);
        """)
        china_coverage(db, signal)
        db.execute("DELETE FROM bars WHERE security_id='SZ'")
        with pytest.raises(ValueError, match="1 valid records, 2 active securities"):
            china_coverage(db, signal)
