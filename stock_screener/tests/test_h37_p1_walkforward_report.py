"""Reporting boundary regressions for the frozen H37-P1-WR methodology."""
import pandas as pd
import pytest

from scripts import report_h37_p1_walkforward as report
from scripts import run_h37_p1_walkforward as wf


def test_appended_segment_uses_intraday_frozen_equity_as_its_anchor():
    close = pd.to_datetime([
        "2026-12-28 03:59:59.999", "2026-12-28 07:59:59.999",
        "2026-12-28 23:59:59.999", "2026-12-29 23:59:59.999",
    ], utc=True)
    result = wf.Replay(pd.Series([1.2, 1.3, 1.1, 1.21], index=close, name="nav"), [], None, None)
    start = pd.Timestamp("2026-12-28 04:00", tz="UTC")
    end = pd.Timestamp("2026-12-30", tz="UTC")
    stats, daily = report.metrics(result, start, end)

    assert stats["anchor_nav"] == 1.2
    assert stats["cumulative_return"] == pytest.approx(1.21 / 1.2 - 1)
    assert list(daily["day_return"]) == pytest.approx([1.1 / 1.2 - 1, 1.21 / 1.1 - 1])
    assert stats["max_drawdown_daily"] == pytest.approx(1.1 / 1.2 - 1)
    assert stats["max_drawdown_4h"] == pytest.approx(1.1 / 1.3 - 1)
    assert stats["incomplete_days"] == 2


def test_cross_boundary_exit_is_not_an_entry_year_label_for_decay():
    index = pd.to_datetime(["2021-12-31 23:59:59.999", "2022-01-01 23:59:59.999"], utc=True)
    fill = pd.Timestamp("2022-01-01", tz="UTC")
    entered = pd.Timestamp("2021-12-31 20:00", tz="UTC")
    position = wf.Position(wf.EntryOrder(0, entered - pd.Timedelta(milliseconds=1), "old"), entered, 100)
    trade = wf.Trade(position, index[0], fill, 101, "SMA20_next_open", 0.01 - wf.COST)
    result = wf.Replay(pd.Series([1.0, 1.0074], index=index, name="nav"), [trade], None, None)
    stats, _ = report.metrics(result, fill, pd.Timestamp("2023-01-01", tz="UTC"))

    assert stats["exit_trades"] == stats["carry_in_closed_trades"] == 1
    assert stats["settled_entry_trades"] == 0
    assert stats["settled_entry_mean_net"] is None
    assert stats["daily_sharpe_365"] is None
    assert stats["cumulative_return"] == pytest.approx(0.0074)
