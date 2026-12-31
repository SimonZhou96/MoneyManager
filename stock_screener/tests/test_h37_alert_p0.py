"""Offline tests for the opt-in reminder catch-up and read-only monitor."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from worker import h37_alert_p0 as p0


BAR = p0.BAR
CURSOR = p0.CONTEXT
SMALL = p0.CatchupPolicy(4, 1, BAR)
SCENARIO_EVIDENCE = {}


def candle(i):
    return p0.Candle(i * BAR, (i + 1) * BAR - 1, 100.0, 102.0, 99.0, 101.0, 20.0, 11.0)


def clock(last_closed):
    return (last_closed + 1) * BAR


class LocalFeed:
    def __init__(self, rows):
        self.rows = list(rows)
        self.requests = []

    def __call__(self, start, end, limit):
        self.requests.append((start, end, limit))
        return [row for row in self.rows if start <= row.open_time < end][:limit]


class P0Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "p0.sqlite"
        self.now = clock(CURSOR)
        p0.initialize(self.path, [candle(i) for i in range(1, CURSOR + 1)],
                      None, now_ms=self.now)

    def run_tick(self, feed, end, *, policy=SMALL, current=True, transition=None):
        kwargs = {"transition": transition} if transition is not None else {}
        return p0.tick(self.path, feed, now_ms=clock(end), policy=policy, offline_current=current, **kwargs)

    def health(self, now=None, *, max_age=100, grace=0):
        return p0.inspect_health(self.path, now_ms=self.now if now is None else now,
                                 heartbeat_max_age_ms=max_age, close_grace_ms=grace)

    def read(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    def test_no_signal_health_read_only_and_missing_snapshot(self):
        self.assertEqual(self.run_tick(LocalFeed([candle(CURSOR + 1)]), CURSOR + 1), [])
        before = self.path.read_bytes()
        health = self.health(clock(CURSOR + 1))
        self.assertEqual(health["issues"], [])
        self.assertEqual(health["last_closed_open_ms"], (CURSOR + 1) * BAR)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.read("SELECT count(*) FROM events"), [(0,)])
        missing = self.path.parent / "no.sqlite"
        self.assertEqual(p0.inspect_health(missing, now_ms=self.now,
                                          heartbeat_max_age_ms=100, close_grace_ms=0)["issues"],
                         ["health_snapshot_unavailable"])
        self.assertFalse(missing.exists())

    def test_independent_heartbeat_detects_frozen_process_and_fresh_but_lagging_cursor(self):
        observed = clock(CURSOR + 1)
        frozen = self.health(observed)
        self.assertEqual(frozen["issues"], ["heartbeat_stale", "closed_cursor_lagging"])
        self.assertEqual(self.health(observed, grace=1)["expected_closed_open_ms"], CURSOR * BAR)
        self.run_tick(LocalFeed([]), CURSOR + 1)
        responsive = self.health(observed)
        self.assertEqual(responsive["issues"], ["closed_cursor_lagging", "waiting"])
        self.assertEqual(responsive["fault"], "no_new_closed_candle")
        SCENARIO_EVIDENCE["independent_heartbeat"] = {"frozen": frozen, "responsive": responsive}

    def test_processes_1040_old_candles_in_bounded_pages_and_resumes_at_committed_cursor(self):
        end = CURSOR + 1040
        feed = LocalFeed(candle(i) for i in range(CURSOR + 1, end + 2))
        processed = []

        def transition(history, position, now):
            target = history[-1]
            self.assertEqual(len(history), 1000)
            self.assertEqual(history[0].open_time, target.open_time - 999 * BAR)
            self.assertLess(target.close_time, now)
            processed.append(target.open_time)
            # Old last bar of the catch-up must remain quarantined after a restart.
            return position, [{"event": "入场", "time": target.open_time}] if target.open_time == end * BAR else []

        policy = p0.CatchupPolicy(13, 1, BAR)
        for _ in range(80):  # Each call opens the persisted state again.
            self.assertEqual(self.run_tick(feed, end, policy=policy, transition=transition), [])
        self.assertEqual(processed, [i * BAR for i in range(CURSOR + 1, end + 1)])
        self.assertEqual(len(feed.requests), 80)
        self.assertEqual(feed.requests[1][0], (CURSOR + 14) * BAR)
        self.assertEqual(feed.requests[-1][1], (end + 1) * BAR)
        self.assertEqual(self.read("SELECT disposition FROM events"), [("quarantine_replay",)])
        before = len(feed.requests)
        self.run_tick(feed, end, policy=policy, transition=transition)
        self.assertEqual(len(feed.requests), before)
        SCENARIO_EVIDENCE["long_catchup"] = {
            "candles_committed": len(processed), "pages": before, "page_limit": policy.page_size,
            "last_state": self.health(clock(end)), "real_forward_events": 0,
        }

    def test_last_replay_candle_stays_quarantined_across_single_bar_restart(self):
        end = CURSOR + 2
        feed = LocalFeed(candle(i) for i in range(CURSOR + 1, end + 1))
        transition = lambda history, position, now: (position, [{"event": "入场", "time": history[-1].open_time}])
        policy = p0.CatchupPolicy(1, 1, BAR)
        for _ in range(2):
            self.assertEqual(self.run_tick(feed, end, policy=policy, transition=transition), [])
        self.assertEqual(self.read("SELECT disposition FROM events"), [("quarantine_replay",)] * 2)

    def test_verified_record_after_a_gap_pauses_and_requires_explicit_recovery(self):
        end = CURSOR + 3
        feed = LocalFeed([candle(CURSOR + 1), candle(CURSOR + 3)])
        state_before = {"time": CURSOR * BAR, "price": 100.0, "kind": "均线买盘"}
        self.path = self.path.parent / "position.sqlite"
        p0.initialize(self.path, [candle(i) for i in range(1, CURSOR + 1)],
                      state_before, now_ms=self.now)
        self.run_tick(feed, end)
        paused = self.health(clock(end))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["last_closed_open_ms"], (CURSOR + 1) * BAR)
        self.assertEqual(paused["fault_open_ms"], (CURSOR + 2) * BAR)
        before = len(feed.requests)
        self.assertEqual(json.loads(self.read("SELECT position FROM progress")[0][0]), state_before)
        feed.rows.insert(1, candle(CURSOR + 2))
        self.assertEqual(self.run_tick(feed, end), [])
        self.assertEqual(len(feed.requests), before)
        with self.assertRaisesRegex(ValueError, "approval"):
            p0.authorize_gap_recovery(self.path, feed, now_ms=clock(end), approval_ref="", evidence_ref="fixture", verified_row_sha256="fixture")
        with self.assertRaisesRegex(ValueError, "verified closed"):
            p0.authorize_gap_recovery(self.path, LocalFeed([]), now_ms=clock(end),
                                      approval_ref="fixture approval", evidence_ref="fixture evidence",
                                      verified_row_sha256="fixture")
        p0.authorize_gap_recovery(self.path, feed, now_ms=clock(end),
                                  approval_ref="fixture approval", evidence_ref="fixture evidence",
                                  verified_row_sha256=p0.verified_candle_digest(feed.rows[1], now_ms=clock(end)))
        self.run_tick(feed, end)
        self.assertEqual(self.health(clock(end))["status"], "ready")
        self.assertEqual(self.read("SELECT approval_ref, evidence_ref FROM recovery_approvals"),
                         [("fixture approval", "fixture evidence")])
        SCENARIO_EVIDENCE["gap_and_authorized_recovery"] = {
            "paused": paused, "after_approval": self.health(clock(end)),
            "approval_entries": 1, "position_preserved": True,
        }

    def test_approved_candle_must_match_the_candle_replayed(self):
        end = CURSOR + 2
        feed = LocalFeed([candle(end)])
        self.run_tick(feed, end)
        feed.rows.insert(0, candle(end - 1))
        p0.authorize_gap_recovery(self.path, feed, now_ms=clock(end),
                                  approval_ref="fixture", evidence_ref="checked source",
                                  verified_row_sha256=p0.verified_candle_digest(feed.rows[0], now_ms=clock(end)))
        feed.rows[0] = replace(feed.rows[0], close=100.5)
        self.run_tick(feed, end)
        health = self.health(clock(end))
        self.assertEqual(health["last_closed_open_ms"], CURSOR * BAR)
        self.assertEqual(health["fault"], "approved_recovery_row_changed")

    def test_source_timeout_waits_then_retries_from_same_cursor(self):
        end = CURSOR + 1

        def timeout(*_):
            raise TimeoutError("synthetic")

        self.run_tick(timeout, end)
        self.assertEqual(self.health(clock(end))["fault"], "source_TimeoutError")
        self.assertEqual(self.health(clock(end))["last_closed_open_ms"], CURSOR * BAR)
        self.run_tick(LocalFeed([candle(end)]), end)
        self.assertEqual(self.health(clock(end))["status"], "ready")

    def test_transition_failure_does_not_commit_candle_position_or_event(self):
        end = CURSOR + 2
        feed = LocalFeed([candle(end - 1), candle(end)])

        def transition(history, position, now):
            if history[-1].open_time == end * BAR:
                raise RuntimeError("synthetic")
            return {"time": (end - 1) * BAR}, [{"event": "入场", "time": (end - 1) * BAR}]

        self.run_tick(feed, end, transition=transition)
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [((end - 1) * BAR,)])
        self.assertEqual(self.read("SELECT count(*) FROM events"), [(1,)])
        self.assertEqual(self.health(clock(end))["fault"], "transition_RuntimeError")
        self.run_tick(feed, end, transition=lambda _, position, now: (position, []))
        self.assertEqual(feed.requests[1][0], end * BAR)
        self.assertEqual(self.read("SELECT count(*) FROM events"), [(1,)])

    def test_failed_event_insert_rolls_back_candle_and_position(self):
        end = CURSOR + 1
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                          BEGIN SELECT RAISE(ABORT, 'synthetic constraint'); END""")
        candidates = self.run_tick(
            LocalFeed([candle(end)]), end,
            transition=lambda *_: ({"time": end * BAR}, [{"event": "入场", "time": end * BAR}]),
        )
        self.assertEqual(candidates, [])
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [(CURSOR * BAR,)])
        self.assertEqual(self.read("SELECT cursor, position FROM progress"), [(CURSOR * BAR, "null")])
        self.assertEqual(self.read("SELECT count(*) FROM events"), [(0,)])
        self.assertEqual(self.health(clock(end))["fault"], "storage_constraint")

    def test_matching_overlap_and_duplicate_do_not_replay_candle(self):
        end = CURSOR + 1
        rows = [candle(CURSOR), candle(end), candle(end)]
        self.run_tick(lambda *_: rows, end)
        self.assertEqual(self.read("SELECT count(*) FROM candles"), [(p0.CONTEXT + 1,)])
        self.assertEqual(self.health(clock(end))["status"], "ready")

    def test_conflicting_overlap_pauses(self):
        end = CURSOR + 1
        self.run_tick(lambda *_: [replace(candle(CURSOR), close=100.5), candle(end)], end)
        self.assertEqual(self.health(clock(end))["fault"], "conflicting_overlap")
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [(CURSOR * BAR,)])

    def test_out_of_order_does_not_advance(self):
        end = CURSOR + 2
        self.run_tick(lambda *_: [candle(end), candle(end - 1)], end)
        self.assertEqual(self.health(clock(end))["fault"], "page_out_of_order")
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [(CURSOR * BAR,)])

    def test_current_open_candle_in_response_is_rejected(self):
        end = CURSOR + 1
        self.run_tick(lambda *_: [candle(end), candle(end + 1)], end)
        self.assertEqual(self.health(clock(end))["fault"], "invalid_closed_candle")
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [(CURSOR * BAR,)])

    def test_bad_payload_is_an_observable_fault(self):
        end = CURSOR + 1
        self.run_tick(lambda *_: [replace(candle(end), volume=None)], end)
        self.assertEqual(self.health(clock(end))["fault"], "invalid_closed_candle")
        self.assertEqual(self.read("SELECT max(open_time) FROM candles"), [(CURSOR * BAR,)])

    def test_age_boundary_sends_only_fresh_mock_candidates(self):
        end = CURSOR + 1
        target = candle(end)
        sink = []
        now = clock(end)

        def transition(history, position, observed):
            self.assertEqual(observed, now)
            return None, [{"event": kind, "time": when} for kind, when in [
                ("入场", now - BAR + 1), ("均线离场", now - BAR),
                ("止损", now - BAR - 1), ("入场", now + 1),
            ]]

        candidates = self.run_tick(LocalFeed([target]), end, transition=transition)
        sink.extend(candidates)
        self.assertEqual([event["event"] for event in sink], ["入场", "均线离场"])
        dispositions = self.read("SELECT disposition FROM events ORDER BY ordinal")
        self.assertEqual(dispositions, [
            ("offline_current_candidate",), ("offline_current_candidate",),
            ("quarantine_expired",), ("quarantine_future_time",),
        ])
        self.assertEqual(self.run_tick(LocalFeed([target]), end, transition=transition), [])
        SCENARIO_EVIDENCE["freshness_boundary"] = {
            "virtual_threshold_ms": BAR, "local_substitute_messages": len(sink),
            "dispositions": [row[0] for row in dispositions], "external_send_count": 0,
        }

    def test_unset_policy_is_fail_closed(self):
        end = CURSOR + 1
        policy = p0.CatchupPolicy(1, 1, None)
        events = self.run_tick(LocalFeed([candle(end)]), end, policy=policy,
                               transition=lambda *_: (None, [{"event": "入场", "time": end * BAR}]))
        self.assertEqual(events, [])
        self.assertEqual(self.read("SELECT disposition FROM events"), [("quarantine_policy_unset",)])

    def test_real_archived_a1_uses_closed_context_and_keeps_cost_and_models(self):
        import pandas as pd

        file = Path("data/btc.csv")
        if not file.exists():
            self.skipTest("This fixture is staged by the sandbox launcher")
        raw = file.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983")
        data = pd.read_csv(file)
        signal, buy, sell = 20465, 20466, 20503
        columns = list(p0.Candle.__dataclass_fields__)
        bars = [p0.Candle(*row) for row in data.loc[signal - p0.CONTEXT:sell, columns]
                .itertuples(index=False, name=None)]
        start, tail = bars[:p0.CONTEXT], bars[p0.CONTEXT:]
        self.path = self.path.parent / "archived.sqlite"
        p0.initialize(self.path, start, None, now_ms=tail[0].open_time)
        feed = LocalFeed(tail)
        candidates = p0.tick(self.path, feed, now_ms=tail[-1].close_time + 1,
                             policy=p0.CatchupPolicy(7, 6, BAR), offline_current=False)
        self.assertEqual(candidates, [])
        events = self.read("SELECT event, disposition FROM events ORDER BY bar_open, ordinal")
        buy_event, sell_event = [json.loads(row[0]) for row in events]
        self.assertEqual((buy_event["event"], buy_event["time"], buy_event["price"]),
                         ("入场", int(data.open_time.iat[buy]), 44814.72))
        self.assertEqual((sell_event["event"], sell_event["time"], sell_event["price"]),
                         ("均线离场", int(data.open_time.iat[sell]), 49282.2))
        self.assertAlmostEqual(sell_event["net"], 0.09708778115761955, places=12)
        self.assertTrue(all(row[1] == "quarantine_replay" for row in events))
        SCENARIO_EVIDENCE["archived_a1"] = {
            "events": [buy_event, sell_event], "requests": len(feed.requests),
            "cursor": self.health(tail[-1].close_time + 1)["last_closed_open_ms"],
            "disposition": "quarantine_replay",
        }
