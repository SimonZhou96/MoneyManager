"""H37-P1-WR timing and accounting regressions on synthetic closed bars."""
import numpy as np
import pandas as pd
import pytest

from scripts import run_h37_p1_walkforward as wf
from scripts.run_h37_fakeout import run_trades as frozen_e0


def bars_from(start, count):
    opens = pd.date_range(start, periods=count, freq="4h", tz="UTC")
    return pd.DataFrame({"close_ts": opens + pd.Timedelta(hours=4, milliseconds=-1)}, index=opens)


def execution_data(n, *, signals=(), exits=()):
    return {
        "flags": np.isin(np.arange(n), signals),
        "ma": np.isin(np.arange(n), exits),
        "o": np.full(n, 100.0),
        "l": np.full(n, 98.0),
        "c": np.full(n, 101.0),
    }


def test_future_bar_changes_do_not_change_training_features_or_selection():
    bars = bars_from("2021-01-01", 2500)
    t = np.arange(len(bars))
    bars["close"] = 100 + 5 * np.sin(t / 7) + 2 * np.cos(t / 17)
    bars["open"] = bars["close"].shift().fillna(bars["close"])
    bars["high"] = bars[["open", "close"]].max(axis=1) + 1
    bars["low"] = bars[["open", "close"]].min(axis=1) - 1
    bars["volume"] = 100.0
    bars["taker_base"] = 55 + 7 * np.cos(t / 15)
    cutoff = pd.Timestamp("2022-01-01", tz="UTC")
    train = bars.loc[bars["close_ts"] < cutoff]
    future = bars.index >= cutoff
    shocked = bars.copy()
    shocked.loc[future, ["open", "high", "low", "close"]] *= 20
    shocked.loc[future, "taker_base"] = 1.0

    expected = wf.select_fold(train, cutoff)
    assert expected.settled_labels >= 20
    assert len(expected.scores) == 28
    assert expected.last_training_close < cutoff and expected.last_label_time < cutoff
    assert wf.select_fold(bars, cutoff) == wf.select_fold(shocked, cutoff) == expected

    prefix, rules_prefix = wf.prepare_market(train)
    full, rules_full = wf.prepare_market(shocked)
    for key in ("flags", "a6", "ma"):
        np.testing.assert_array_equal(full[key][:len(train)], prefix[key])
    for before, after in zip(rules_prefix, rules_full):
        np.testing.assert_array_equal(after["keep"][:len(train)], before["keep"])


def test_training_uses_settled_labels_and_passes_only_pre_cutoff_bars_to_indicators(monkeypatch):
    bars = bars_from("2021-12-31 04:00", 7)
    data = execution_data(7, signals=[0, 2], exits=[1, 4])
    data["o"][2] = 102.0
    data["o"][5] = 141.0
    cutoff = pd.Timestamp("2022-01-01", tz="UTC")

    def prepare_training(history):
        assert history.index.equals(bars.index[:5])
        assert (history["close_ts"] < cutoff).all()
        rules = [{"name": "synthetic", "keep": np.ones(len(history), dtype=bool)}]
        return {key: values[:len(history)] for key, values in data.items()}, rules

    monkeypatch.setattr(wf, "prepare_market", prepare_training)
    selection = wf.select_fold(bars, cutoff)
    assert selection.settled_labels == 1
    assert selection.last_label_time == bars.index[2]
    assert selection.scores[0].mean_net == pytest.approx(0.02 - wf.COST)
    live = wf.replay(bars, data, {}, {})
    assert [trade.exit_time for trade in live.trades] == [bars.index[2], cutoff]


def test_training_excludes_a_bar_with_close_exactly_at_cutoff(monkeypatch):
    bars = bars_from("2021-12-31 16:00", 3)
    cutoff = pd.Timestamp("2022-01-01", tz="UTC")
    bars.loc[bars.index[1], "close_ts"] = cutoff

    def prepare_training(history):
        assert history.index.equals(bars.index[:1])
        return execution_data(1), []

    monkeypatch.setattr(wf, "prepare_market", prepare_training)
    assert wf.select_fold(bars, cutoff).last_training_close == bars["close_ts"].iat[0]


def test_cross_year_pending_entry_position_and_pending_exit_keep_original_rule():
    ts = bars_from("2021-12-31 12:00", 9)
    data = execution_data(9, signals=[2, 3, 5, 6], exits=[4, 7])
    data["o"][5] = 108.0
    data["o"][8] = 95.0
    keep = {"old": np.ones(9, dtype=bool), "new": np.zeros(9, dtype=bool)}
    keep["new"][6] = True
    yearly = {2021: "old", 2022: "new"}

    december = wf.replay(ts.iloc[:3], data, keep, yearly)
    assert december.position is None
    assert december.pending_entry.rule == "old"
    assert december.nav.iat[-1] == 1

    january = wf.replay(ts.iloc[:4], data, keep, yearly)
    assert january.position.order == december.pending_entry
    assert january.position.entry_time == pd.Timestamp("2022-01-01", tz="UTC")
    assert january.nav.iat[-1] == pytest.approx(1.01 - wf.COST / 2)
    assert january.pending_entry is None

    pending_exit = wf.replay(ts.iloc[:5], data, keep, yearly)
    assert pending_exit.position.exit_trigger == ts.close_ts.iat[4]
    assert not pending_exit.trades
    assert pending_exit.nav.iat[-1] == january.nav.iat[-1]

    finished = wf.replay(ts, data, keep, yearly)
    assert [trade.position.order.rule for trade in finished.trades] == ["old", "new"]
    assert [trade.position.order.signal_bar for trade in finished.trades] == [2, 6]
    assert [trade.exit_time for trade in finished.trades] == [ts.index[5], ts.index[8]]
    first_equity = 1.08 - wf.COST
    assert finished.nav.iat[5] == pytest.approx(first_equity)
    assert finished.nav.iat[-1] == pytest.approx(first_equity * (0.95 - wf.COST))


def test_cross_year_position_and_sell_order_roll_without_realizing_previous_day():
    bars = bars_from("2021-12-31 12:00", 5)
    data = execution_data(5, signals=[0], exits=[2])
    data["o"][3] = 110.0
    data["l"][3] = 87.0  # Pending exit already filled at the open, before this low.
    result = wf.replay(bars, data, {}, {2022: "unused"})
    daily = wf.daily_equity(result)
    assert result.trades[0].exit_time == bars.index[3]
    assert result.trades[0].exit_reason == "SMA20_next_open"
    assert result.trades[0].position.entry_time.year == 2021
    previous_close = 1.01 - wf.COST / 2
    assert daily["nav"].iloc[0] == pytest.approx(previous_close)
    assert daily["nav"].iloc[1] == pytest.approx(1.1 - wf.COST)
    assert daily["day_return"].iloc[1] == pytest.approx((1.1 - wf.COST) / previous_close - 1)


def test_final_bar_stop_settles_but_final_signal_stays_pending():
    bars = bars_from("2022-01-01", 2)
    data = execution_data(2, signals=[0, 1], exits=[1])
    data["l"][1] = 91.0
    result = wf.replay(bars, data, {}, {})
    assert result.position is None
    assert result.pending_entry.signal_bar == 1
    assert result.trades[0].exit_reason == "stop"
    assert result.trades[0].exit_time == bars["close_ts"].iat[-1]
    assert result.nav.iat[-1] == pytest.approx(0.92 - wf.COST)


def test_exit_and_new_order_share_the_next_open_across_year_end():
    bars = bars_from("2021-12-31 12:00", 4)
    data = execution_data(4, signals=[0, 2], exits=[2])
    data["o"][3], data["c"][3] = 106.0, 108.0
    keep = {"old": np.ones(4, dtype=bool), "new": np.zeros(4, dtype=bool)}
    yearly = {2021: "old", 2022: "new"}

    december = wf.replay(bars.iloc[:3], data, keep, yearly)
    assert december.position.exit_trigger == december.pending_entry.signal_time
    assert december.pending_entry.rule == "old"
    finished = wf.replay(bars, data, keep, yearly)
    assert finished.trades[0].exit_time == finished.position.entry_time == bars.index[3]
    assert finished.position.order == december.pending_entry
    assert finished.nav.iat[-1] == pytest.approx((1.06 - wf.COST) * (108 / 106 - wf.COST / 2))


def test_closed_trades_match_frozen_e0_equity_and_costs():
    bars = bars_from("2022-01-01", 8)
    data = execution_data(8, signals=[0, 2], exits=[2])
    data["o"][3] = 108.0
    data["l"][3:5] = 104.0
    data["l"][5] = 97.0  # Below the second position's stop price.
    data["h"] = np.full(8, 110.0)
    archived, nav = frozen_e0(data, "E0")
    actual = wf.replay(bars, data, {}, {})
    assert [trade.position.order.signal_bar for trade in actual.trades] == archived["p"].tolist()
    assert [trade.exit_reason for trade in actual.trades] == ["SMA20_next_open", "stop"]
    np.testing.assert_allclose([trade.net for trade in actual.trades], archived["net"], rtol=0, atol=1e-12)
    np.testing.assert_allclose(actual.nav, nav, rtol=0, atol=1e-12)


def test_2017_signals_are_warmup_and_empty_days_carry_last_equity():
    bars = bars_from("2017-12-31 20:00", 20).iloc[[0, 1, 19]]
    result = wf.replay(bars, execution_data(3, signals=[0]), {}, {})
    assert not result.trades and result.pending_entry is None and result.position is None
    daily = wf.daily_equity(result)
    assert daily.index[0] == wf.TRAIN_START
    assert daily["nav"].tolist() == [1, 1, 1, 1]
    assert daily["observed_bars"].tolist() == [1, 0, 0, 1]
    assert daily["last_close_utc"].iloc[1:3].isna().all()


def test_training_rank_ties_inclusive_limits_and_fallback():
    time = pd.Timestamp("2021-01-01", tz="UTC")
    trades = [
        wf.Trade(wf.Position(wf.EntryOrder(i, time, wf.BASELINE), time, 100), time, time, 100, "stop", 0.0)
        for i in range(40)
    ]
    rules = [
        {"name": name, "keep": np.arange(40) < count} for name, count in
        [("exact_20pct", 32), ("exact_5pct", 38), ("same_as_5pct", 38), ("no_filter", 40), ("no_trades", 0)]
    ]
    selected, pool, scores = wf.rank_rules(trades, rules)
    assert (selected, pool) == ("exact_5pct", "eligible")
    assert [score.eligible for score in scores] == [True, True, True, False, False]
    assert [score.rank for score in scores] == [3, 1, 2, 4, None]
    assert wf.rank_rules(trades, rules[-2:])[:2] == ("no_filter", "at_least_20")
    assert wf.rank_rules(trades[:19], rules)[:2] == (wf.BASELINE, "baseline")
