import pandas as pd

from scripts import run_h37_short_pressure as pressure


def test_snapshots_exclude_entry_and_require_full_window(monkeypatch):
    signal = pd.Timestamp("2026-01-02 04:00")
    stamps = pd.date_range(end=signal - pd.Timedelta(minutes=5), periods=4, freq="4h")
    data = pd.DataFrame(
        {"oi": [1, 2, 3, 4, 1], "ls": [3, 2, 1, 0.5, 4]}, index=[*stamps, signal]
    )
    monkeypatch.setattr(pressure, "archive", lambda key, fetch: data.loc[key[1]])
    t = pd.DataFrame({"symbol": ["BTCUSDT"], "signal": [signal]})
    result = pressure.attach(t.copy(), False)
    assert result.both.iloc[0] and result.oi0.iloc[0] == 4
    data.loc[stamps[1], "oi"] = 1
    assert not pressure.attach(t.copy(), False).oi.iloc[0]
    data.loc[stamps[1], "oi"] = None
    result = pressure.attach(t.copy(), False)
    assert result.short.iloc[0] and pd.isna(result.both.iloc[0])


def test_exclude_missing_from_control():
    t = pd.DataFrame({"fake": [True, False, True], "net": [-0.03, 0.02, -0.01]})
    for k in ["oi", "short", "both"]:
        t[k] = pd.array([True, False, None], dtype="boolean")
    r = pressure.compare(t)
    assert (r["diff"] == 1).all() and (r.missing == 1).all()
    assert (r.holm == 1).all()
