import pandas as pd
import pytest

from research.event_study import consensus_surprises, quarterly_surprises, replay_surprises
from scripts.audit_pivot_forward import pair_market
from scripts.run_pivot_neutralization import neutralize


def test_quarterly_sue_ignores_future_amendment():
    quarters = pd.period_range("2018Q1", periods=14, freq="Q")
    quarterly = [number ** 2 + 1 for number in range(14)]
    cumulative = pd.Series(quarterly).groupby([quarter.year for quarter in quarters]).cumsum()
    original = pd.DataFrame({
        "code": "000001", "period_end": quarters.to_timestamp(how="end").normalize(),
        "profit": cumulative, "event_type": "report", "announce_session": "unknown",
    })
    original["announce_date"] = original.period_end + pd.Timedelta(days=30)
    amended = original.iloc[[8]].assign(profit=100_000, announce_date=original.announce_date.max() + pd.Timedelta(days=1))
    scored = quarterly_surprises(pd.concat([original, amended], ignore_index=True))
    assert len(scored) == len(original)
    assert scored.surprise.notna().sum() == 2
    assert scored.iloc[-1].surprise == pytest.approx(88 / pd.Series(range(24, 81, 8)).std())


def test_consensus_rejects_estimate_at_release_and_eps_basis_mismatch():
    events = pd.DataFrame({
        "code": ["A", "B", "C"], "period_end": pd.Timestamp("2024-03-31"), "event_type": "report",
        "announce_date": pd.Timestamp("2024-04-15"), "announce_session": "premarket",
        "actual_eps": -.8, "estimate_eps": -1., "eps_basis_match": [True, True, False],
        "estimate_at": pd.to_datetime(["2024-04-14", "2024-04-15", "2024-04-14"], utc=True),
        "reported_at": pd.Timestamp("2024-04-15", tz="UTC"),
    })
    scored = consensus_surprises(events)
    assert scored.loc[0, "surprise"] == pytest.approx(.2)
    assert scored.surprise.isna().sum() == 2


def test_surprise_uses_only_first_eligible_open():
    periods = pd.bdate_range("2024-06-03", periods=70)
    events = pd.DataFrame({"code": ["A", "B"], "announce_date": periods[0],
                           "surprise": 1., "announce_session": ["premarket", "unknown"]})
    excess = pd.DataFrame({"A": .01, "B": .01}, index=periods)
    replay = replay_surprises(events, {(periods[0], "A")}, excess)
    assert replay.entry.tolist() == list(periods[:2])
    assert replay.eligible.tolist() == [True, False]
    assert replay.car_60.iloc[0] == pytest.approx(.6)


def test_neutral_score_removes_dated_sector_and_size_effect():
    frame = pd.DataFrame({"date": pd.Timestamp("2024-01-01"), "industry": ["X", "X", "Y", "Y"],
                          "market_cap": [1, 2, 1, 2], "feature": [0, 1, 4, 5]})
    assert neutralize(frame, ["feature"]).feature.tolist() == pytest.approx([0, 0, 0, 0])


def test_forward_audit_excludes_issuance_at_open():
    forecast = {"session": "2024-06-03"}
    counts, pairs = pair_market("US", [
        {"market_key": "ndx", "issued": "2024-06-03T13:30:00Z", "forecast": forecast},
        {"market_key": "ndx", "issued": "2024-06-03T13:29:59Z", "forecast": forecast},
    ])
    assert counts["preopen_reports"] == counts["invalid_or_late"] == counts["shadow_missing"] == 1
    assert pairs.empty


def test_forward_audit_pairs_only_reviewed_sessions_with_previous_variance():
    from web.index_range_shadow import SHADOW_VERSION

    def report(day, previous, review):
        f = {"session": day, "base_date": previous, "previous_close": 100, "high": 103, "low": 97,
             "range_shadow": {"model": SHADOW_VERSION, "date": day, "status": "ready", "sigma_forecast": .02,
                              "expected_high": 102, "expected_low": 98, "interval_80": {"low": 96, "high": 104},
                              "baseline_interval_80": {"low": 95, "high": 105}}}
        if review:
            f["range_shadow_review"] = {"date": previous, "actual_high": 103, "actual_low": 99}
        return {"market_key": "ndx", "issued": day + "T13:00:00Z", "forecast": f}

    counts, pairs = pair_market("US", [report("2024-06-03", "2024-05-31", False),
                                       report("2024-06-04", "2024-06-03", True),
                                       report("2024-06-05", "2024-06-04", True)])
    assert counts["ready_unique_days"] == 3
    assert counts["settled_unique_days"] == 2
    assert pairs.index.tolist() == [pd.Timestamp("2024-06-04")]
    assert pairs.iloc[0].actual_variance == pytest.approx(pairs.iloc[0].baseline_variance)


def test_event_overlay_uses_only_latest_available_signal_and_expires():
    from scripts.run_pivot_event_increment import overlay

    dates = pd.bdate_range("2024-01-02", periods=24)
    scores = pd.DataFrame({"date": dates, "code": "600519", "score": .2})
    events = pd.DataFrame({"entry": dates[[1, 3]], "code": "600519", "quintile": [1, 5]})
    result = overlay(scores, events, dates).set_index("date")
    assert result.loc[dates[0], "overlay"] == 1.
    assert result.loc[dates[1], "overlay"] == .9
    assert result.loc[dates[3], "overlay"] == 1.1
    assert result.loc[dates[-1], "overlay"] == 1.


def test_cninfo_keeps_first_original_and_excludes_later_editions():
    from scripts.fetch_a_pivot_originals import first_reports

    events = [
        {"announcementTime": 3, "adjunctUrl": "revised.pdf", "announcementTitle": "2024年年度报告（修订版）"},
        {"announcementTime": 4, "adjunctUrl": "later.pdf", "announcementTitle": "2024年年度报告"},
        {"announcementTime": 1, "adjunctUrl": "abstract.pdf", "announcementTitle": "2024年年度报告摘要"},
        {"announcementTime": 2, "adjunctUrl": "first.pdf", "announcementTitle": "2024年年度报告"},
    ]
    events.extend([
        {"announcementTime": 5, "adjunctUrl": "partial.pdf", "announcementTitle": "2020年第一季度报告正文"},
        {"announcementTime": 6, "adjunctUrl": "full.pdf", "announcementTitle": "2020年一季度报告全文"},
    ])
    selected = first_reports(events, 2018)
    assert list(selected) == ["2024-12-31", "2020-03-31"]
    assert selected["2024-12-31"][1]["adjunctUrl"] == "first.pdf"
    assert selected["2020-03-31"][1]["adjunctUrl"] == "full.pdf"
