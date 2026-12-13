import json

import exchange_calendars as calendars
import pandas as pd

from scripts.run_h35_probability import run
from scripts.run_stock_avoidance import timestamp
from scripts.train_h35_probability import train


def test_candidate_cutoff_and_partial_factors(tmp_path, monkeypatch):
    market, day = "HK", "2026-11-30"
    task = tmp_path / market / day
    task.mkdir(parents=True)
    (task / "task.json").write_text(json.dumps({
        "market": market, "signal_date": day, "available_at": f"{day}T17:00:00+08:00",
        "task_id": "hk-1", "strategy_version": "v1", "codes": ["00001"],
    }))
    calendar = calendars.get_calendar("XHKG")
    last = calendar.sessions.get_loc(pd.Timestamp(day))
    sessions = calendar.sessions[last - 30:last + 1]
    pd.DataFrame([{"code": "00001", "date": str(d.date()),
                   "available_at": f"{d.date()}T16:30:00+08:00", "close": 100 - i}
                  for i, d in enumerate(sessions)]).to_csv(task / "prices.csv", index=False)
    base = [{"code": f"{i:05d}", "industry": "test", "financial": False,
             "available_at": "2026-10-30T18:00:00+08:00", "report_period": "2026-09-30",
             "net_income": i, "average_equity": 100, "operating_cash_flow": i,
             "average_assets": 100, "cash": i, "short_debt": 100}
            for i in range(1, 11)]
    revised = dict(base[0], net_income=500, available_at=f"{day}T18:00:00+08:00")
    pd.DataFrame([*base, revised]).to_csv(task / "fundamentals.csv", index=False)
    result = run(market, ["00001", "00002"], timestamp(f"{day}T19:00:00+08:00"),
                 tmp_path, tmp_path, tmp_path)
    assert result["state"] == "pending"
    candidate, outside = result["rows"]
    assert candidate["B"] == 1 and candidate["F"] == 0
    assert candidate["fundamentals"]["peer_count"] == 10
    assert candidate["R"] is None and candidate["probability"] is None
    assert outside["probability_detail"] == "outside_candidate_task"


    def unexpected_read(*args, **kwargs):
        raise AssertionError("Single-factor query should not read unrelated inputs")

    with monkeypatch.context() as patch:
        patch.setattr("scripts.run_h35_probability.price_scores", unexpected_read)
        patch.setattr("scripts.run_h35_probability.avoidance.run", unexpected_read)
        single = run(market, [], timestamp(f"{day}T19:00:00+08:00"),
                     tmp_path, tmp_path, tmp_path, factor="F")
    assert single["state"] == "ready"
    assert single["task_id"] == result["task_id"]
    assert single["rows"] == [{"code": "00001", "score": candidate["F"], "reason": None,
                               "fundamentals": candidate["fundamentals"]}]


def test_training_calibration_and_holdout_on_constructed_outcomes():
    calendar = calendars.get_calendar("XNYS")
    reports, trades = [], []
    for day in calendar.sessions_in_range("2023-01-03", "2025-08-29")[::2]:
        task_id = str(day.date())
        entry = calendar.next_session(day)
        exit_day = calendar.session_offset(entry, 20)
        reports.append({"market": "US", "strategy_version": "v1", "signal_date": task_id,
                        "task_available_at": calendar.session_close(day).isoformat(),
                        "task_id": task_id, "benchmark": "SPY",
                        "rows": [{"code": code, "R": .5, "R_flag": 0, "F": .5, "B": trigger}
                                 for trigger, code in enumerate(("AAA", "BBB"))]})
        for trigger, code in enumerate(("AAA", "BBB")):
            trades.append({"task_id": task_id, "code": code, "status": "settled", "benchmark": "SPY",
                           "entry_date": str(entry.date()), "exit_date": str(exit_day.date()),
                           "settled_at": calendar.session_close(exit_day).isoformat(),
                           "net_return": .03 if trigger else -.03, "benchmark_return": .01})
    config = {
        "market": "US", "strategy_version": "v1", "calibration_start": "2024-04-01",
        "holdout_start": "2025-01-02", "holdout_end": "2025-08-29",
        "frozen_at": "2024-12-31T22:00:00Z", "sample_type": "historical_diagnostic",
    }
    evaluated = timestamp("2025-11-15T00:00:00Z")
    model = train(reports, trades, config, evaluated)
    assert model["brier"]["R_F_B"] < model["brier"]["R"]
    assert model["brier_difference_intervals"]["R"][1] < 0
    assert model["bins"]["100"]["passed"]
    assert model["passed"] is False

    forward_config = dict(config, sample_type="independent_forward")
    lock = train(reports, trades, forward_config, timestamp(config["frozen_at"]), freeze_only=True)
    forward = train(reports, trades, forward_config, evaluated, locked=lock)
    assert forward["passed"] is True
    assert forward["model"] == lock["models"][-1]
