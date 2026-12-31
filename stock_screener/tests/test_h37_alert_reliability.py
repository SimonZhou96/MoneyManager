"""R1–R9 checks using independent SQLite connections and local substitutes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_h37_alert_p0 import BAR, CURSOR, LocalFeed, candle, clock
from worker import h37_alert_delivery as delivery
from worker import h37_alert_monitor as monitor
from worker import h37_alert_p0 as p0
from worker import h37_alert_recovery as recovery


SCENARIOS = {}
FORK = os.fork
TARGET = "synthetic-local-inbox"
POLICY = p0.CatchupPolicy(4, 1, BAR * 2)


class LocalInbox:
    def __init__(self):
        self.deliveries = []

    def accept(self, claim):
        receipt = f"local-receipt-{len(self.deliveries) + 1}"
        self.deliveries.append((claim.delivery_key, receipt))
        return receipt


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "worker.sqlite"
        self.first = CURSOR + 1
        self.now = clock(self.first)
        self.inbox = LocalInbox()
        self.initialize(self.path)

    def initialize(self, path):
        p0.initialize(path, [candle(i) for i in range(1, CURSOR + 1)], None, now_ms=clock(CURSOR))

    def rows(self, query, path=None):
        with closing(delivery.connect(path or self.path, "ro")) as db:
            return [tuple(row) for row in db.execute(query)]

    def enter(self, *, max_age=BAR * 2):
        def transition(history, _, now):
            start = history[-1].open_time
            return {"time": start, "price": 100, "kind": "均线买盘"}, [
                {"event": "入场", "time": start, "price": 100}
            ]
        p0.tick(self.path, LocalFeed([candle(self.first)]), now_ms=self.now,
                policy=replace(POLICY, current_notice_max_age_ms=max_age),
                offline_current=True, offline_target=TARGET, transition=transition)

    def claim(self, now=None, lease=10, path=None):
        return delivery.claim(path or self.path, target=TARGET, now_ms=self.now if now is None else now,
                              lease_ms=lease)

    def confirm(self, token, now=None):
        receipt = self.inbox.accept(token)
        self.assertTrue(delivery.record_result(self.path, token, now_ms=self.now if now is None else now,
                                               outcome="confirmed", evidence_ref="local ack", receipt=receipt))
        return receipt

    def observe(self, at):
        return monitor.observe(
            self.path, self.directory / "incidents.sqlite", now_ms=at,
            heartbeat_max_age_ms=100, close_grace_ms=0, position_max_age_ms=100, delivery_max_age_ms=100,
        )

    def test_r1_distinct_faults_and_single_incident_recovery(self):
        self.enter()
        monitor.record_position_observation(self.path, now_ms=self.now)
        self.assertEqual(self.observe(self.now)["opened"], [])
        later = self.now + BAR
        opened = self.observe(later)["opened"]
        self.assertEqual(opened, ["closed_cursor_lagging", "delivery_stalled", "heartbeat_stale",
                                  "position_monitor_stale"])
        self.assertEqual(self.observe(later)["opened"], [])
        p0.tick(self.path, LocalFeed([candle(self.first + 1)]), now_ms=later, policy=POLICY,
                offline_current=False, transition=lambda _, pos, now: (pos, []))
        monitor.record_position_observation(self.path, now_ms=later)
        self.confirm(self.claim(later), later)
        recovered = self.observe(later)["recovered"]
        self.assertEqual(recovered, opened)
        self.assertEqual(self.observe(later)["recovered"], [])
        SCENARIOS["R1"] = {"opened_once": opened, "recovered_once": recovered}

    def test_r2_paged_and_clock_by_clock_reference_have_same_events_and_keys(self):
        reference = self.directory / "reference.sqlite"
        self.initialize(reference)
        length = 9

        def transition(history, pos, _):
            start = history[-1].open_time
            if start in (self.first * BAR, (self.first + 4) * BAR):
                return {"time": start}, [{"event": "入场", "time": start, "price": 100}]
            if start in ((self.first + 2) * BAR, (self.first + 6) * BAR):
                return None, [{"event": "均线离场", "time": start, "price": 105, "net": .0474}]
            return pos, []

        bars = [candle(i) for i in range(self.first, self.first + length)]
        feed = LocalFeed(bars)
        end = clock(self.first + length - 1)
        for _ in range(length):
            p0.tick(self.path, feed, now_ms=end, policy=p0.CatchupPolicy(1, 1, None),
                    offline_current=False, transition=transition)
        for row in bars:
            p0.tick(reference, LocalFeed([row]), now_ms=row.close_time + 1, policy=POLICY,
                    offline_current=False, transition=transition)
        for query in ("SELECT cursor,position FROM progress",
                      "SELECT event_key,position_open,kind FROM event_identity ORDER BY bar_open,ordinal",
                      "SELECT bar_open,event,disposition FROM events ORDER BY bar_open,ordinal"):
            self.assertEqual(self.rows(query), self.rows(query, reference))
        self.assertEqual(self.rows("SELECT count(*) FROM outbox"), [(0,)])
        SCENARIOS["R2"] = {"compared_early_and_paged": length, "identical_event_keys": 4}

    def test_r3_multi_gap_bound_and_shadow_digest_must_match(self):
        future = self.first + 2
        now = clock(future)
        feed = LocalFeed([candle(future)])
        p0.tick(self.path, feed, now_ms=now, policy=POLICY, offline_current=False)
        health = p0.inspect_health(self.path, now_ms=now, heartbeat_max_age_ms=100, close_grace_ms=0)
        self.assertEqual((health["fault_open_ms"], health["gap_end_open_exclusive_ms"]),
                         (self.first * BAR, future * BAR))
        feed.rows.insert(0, candle(self.first))
        with self.assertRaisesRegex(ValueError, "shadow evidence"):
            p0.authorize_gap_recovery(self.path, feed, now_ms=now, approval_ref="local approval",
                                      evidence_ref="independent fixture capture", verified_row_sha256="wrong")
        self.assertEqual(self.rows("SELECT status FROM progress"), [("paused",)])
        p0.authorize_gap_recovery(self.path, feed, now_ms=now, approval_ref="local approval",
                                  evidence_ref="independent fixture capture",
                                  verified_row_sha256=p0.verified_candle_digest(candle(self.first), now_ms=now))
        p0.tick(self.path, feed, now_ms=now, policy=POLICY, offline_current=False)
        self.assertEqual(self.rows("SELECT cursor,status,fault_open FROM progress"),
                         [(self.first * BAR, "paused", (self.first + 1) * BAR)])
        SCENARIOS["R3"] = {"gap_start_ms": health["fault_open_ms"],
                           "gap_end_exclusive_ms": health["gap_end_open_exclusive_ms"],
                           "remained_paused_after_first_repair": True}

    def test_r3_rate_limit_wait_is_persisted_across_restarts(self):
        def limited(*_):
            raise p0.SourceRateLimited(10)

        p0.tick(self.path, limited, now_ms=self.now, policy=POLICY, offline_current=False)
        feed = LocalFeed([candle(self.first)])
        p0.tick(self.path, feed, now_ms=self.now + 9, policy=POLICY, offline_current=False)
        self.assertEqual(feed.requests, [])
        self.assertEqual(self.rows("SELECT fault,retry_not_before_ms FROM progress"),
                         [("source_rate_limited", self.now + 10)])
        p0.tick(self.path, feed, now_ms=self.now + 10, policy=POLICY, offline_current=False,
                transition=lambda *_: (None, []))
        self.assertEqual(len(feed.requests), 1)
        self.assertEqual(self.rows("SELECT cursor,retry_not_before_ms FROM progress"),
                         [(self.first * BAR, None)])

    def test_r4_pending_expiration_and_old_notified_position_exit_need_review(self):
        self.enter(max_age=BAR)
        self.confirm(self.claim())
        next_bar = candle(self.first + 1)
        now = clock(self.first + 1)

        def exit_trade(*_):
            return None, [{"event": "均线离场", "time": next_bar.open_time, "price": 105, "net": 0.0474}]

        p0.tick(self.path, LocalFeed([next_bar]), now_ms=now, policy=POLICY, offline_current=False,
                offline_target=TARGET, transition=exit_trade)
        self.assertEqual(self.rows("SELECT action FROM delivery_audit WHERE action='manual_delayed_exit'"),
                         [("manual_delayed_exit",)])
        self.assertEqual(self.rows("SELECT count(*) FROM outbox"), [(1,)])
        pending = self.directory / "pending.sqlite"
        self.initialize(pending)
        original, self.path = self.path, pending
        self.enter(max_age=BAR)
        self.assertIsNone(self.claim(self.now + 1))
        self.assertEqual(self.rows("SELECT status FROM outbox"), [("quarantined",)])
        self.path = original
        SCENARIOS["R4"] = {"expired_pending_not_claimed": True, "delayed_exit_requires_human_review": True}

    def test_r5_restore_verified_successor_without_erasing_confirmed_receipt(self):
        self.enter()
        snapshot = recovery.backup(self.path, self.directory / "base.sqlite")
        receipt = self.confirm(self.claim())
        successor = recovery.backup(self.path, self.directory / "successor.sqlite")
        restored = recovery.restore(snapshot, self.directory / "shadow.sqlite", now_ms=self.now + 1,
                                    approval_ref="local approval", evidence_ref="pinned snapshot and receipt",
                                    successor=successor)
        self.assertEqual(restored.cursor, self.first * BAR)
        self.assertEqual(self.rows("SELECT status,receipt FROM outbox", restored.path), [("confirmed", receipt)])
        self.assertEqual(self.rows("SELECT position FROM progress", restored.path),
                         self.rows("SELECT position FROM progress"))
        self.assertEqual(self.rows("SELECT delivery_key FROM outbox", restored.path),
                         self.rows("SELECT delivery_key FROM outbox"))
        self.assertIsNone(self.claim(self.now + 1, path=restored.path))
        self.assertEqual(self.rows("SELECT held FROM delivery_control", restored.path), [(1,)])
        SCENARIOS["R5"] = {"confirmed_receipt_survives_restore": True, "restored_dispatch_held": True}

    def test_r5_corruption_and_wal_sidecar_cannot_be_promoted(self):
        self.enter()
        snapshot = recovery.backup(self.path, self.directory / "checkpoint.sqlite")
        damaged = self.directory / "damaged.sqlite"
        damaged.write_bytes(snapshot.path.read_bytes()[:256])
        shadow = self.directory / "shadow.sqlite"
        with self.assertRaisesRegex(ValueError, "checksum"):
            recovery.restore(replace(snapshot, path=damaged), shadow, now_ms=self.now,
                             approval_ref="fixture", evidence_ref="bad")
        with self.assertRaises(sqlite3.DatabaseError):
            recovery.backup(damaged, self.directory / "from-bad.sqlite")
        self.assertFalse(shadow.exists())
        sidecar = Path(str(snapshot.path) + "-wal")
        sidecar.write_bytes(b"synthetic corrupt WAL")
        with self.assertRaisesRegex(ValueError, "standalone"):
            recovery.restore(snapshot, shadow, now_ms=self.now, approval_ref="fixture", evidence_ref="wal")
        self.assertTrue(sidecar.exists())
        self.assertTrue(damaged.exists())

    def test_r5_power_loss_before_and_after_commit(self):
        active = self.path
        self.enter()
        for committed in (False, True):
            pid = FORK()
            if pid == 0:
                try:
                    db = delivery.connect(active)
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE progress SET status=?", ("committed-fixture",))
                    db.execute("UPDATE outbox SET status=?", ("fixture",))
                    if committed:
                        db.commit()
                    os._exit(41)
                except BaseException:
                    os._exit(42)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 41)
            expect = ("committed-fixture", "fixture") if committed else ("ready", "pending")
            self.assertEqual(self.rows("SELECT p.status,o.status FROM progress p CROSS JOIN outbox o"),
                             [expect])

    def test_r5_disk_full_and_read_only_fail_without_half_commit(self):
        self.enter()
        with closing(delivery.connect(self.path)) as db:
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={pages}")
            with self.assertRaisesRegex(sqlite3.OperationalError, "full"):
                with db:
                    db.execute("UPDATE progress SET status='attempted'")
                    db.execute("UPDATE events SET event=?", ("x" * 1_000_000,))
        with closing(delivery.connect(self.path, "ro")) as db:
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("UPDATE progress SET status='attempted'")
        self.assertEqual(self.rows("SELECT status FROM progress"), [("ready",)])

    def test_r6_event_and_outbox_failure_roll_back_every_column(self):
        for table in ("events", "outbox", "progress"):
            trigger = ("UPDATE ON progress WHEN NEW.cursor<>OLD.cursor" if table == "progress"
                       else f"INSERT ON {table}")
            with closing(delivery.connect(self.path)) as db, db:
                db.execute(f"""CREATE TRIGGER rollback_fixture BEFORE {trigger}
                               BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
            self.enter()
            self.assertEqual(self.rows("SELECT cursor,position FROM progress"), [(CURSOR * BAR, "null")])
            for table_to_check in ("events", "event_identity", "outbox", "delivery_audit"):
                self.assertEqual(self.rows(f"SELECT count(*) FROM {table_to_check}"), [(0,)])
            with closing(delivery.connect(self.path)) as db, db:
                db.execute("DROP TRIGGER rollback_fixture")
                db.execute("UPDATE progress SET status='ready'")
        self.enter()
        self.enter()
        self.assertEqual(self.rows("SELECT count(*) FROM outbox"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(1,)])
        SCENARIOS["R6"] = {"injected_failures": ["events", "outbox", "progress"], "committed_retry_rows": 1}

    def test_r6_double_signal_keeps_existing_priority_in_one_entry(self):
        from unittest.mock import patch
        import pandas as pd

        with patch("worker.h37_alert.build_entries", return_value=pd.DataFrame({
            "A1": [False] * (p0.CONTEXT - 1) + [True],
            "A6": [False] * (p0.CONTEXT - 1) + [True],
        })):
            p0.tick(self.path, LocalFeed([candle(self.first)]), now_ms=self.now,
                    policy=POLICY, offline_current=True, offline_target=TARGET)
        events = self.rows("SELECT event FROM events")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0][0])["kind"], "三重底")
        self.assertEqual(self.rows("SELECT count(*) FROM outbox"), [(1,)])

    def test_r6_local_rest_and_stream_stop_sightings_share_one_delivery_identity(self):
        self.enter()
        target_bar = candle(self.first + 1)
        model = {"event": "止损", "price": 92, "net": -.0826, "position_open": self.first * BAR}
        rest = {**model, "time": target_bar.close_time, "model_time_source": "closed_bar_end_proxy"}
        stream = {**model, "time": target_bar.open_time + 100, "model_time_source": "fixture_stream"}
        p0.tick(self.path, LocalFeed([target_bar]), now_ms=target_bar.close_time + 1,
                policy=POLICY, offline_current=True, offline_target=TARGET,
                transition=lambda *_: (None, [stream, rest]))
        stop_keys = self.rows("""SELECT e.event_key,o.delivery_key FROM event_identity e
                                 JOIN outbox o USING(event_key) WHERE e.kind='止损'""")
        expected = delivery.event_key("止损", self.first * BAR, target_bar.open_time)
        self.assertEqual(stop_keys, [(expected, delivery.key(expected, TARGET))])
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(2,)])
        SCENARIOS["R6_stop_identity"] = {"local_source_sightings": 2, "unique_stop_deliveries": 1}

    def test_r7_confirmation_lost_after_local_acceptance_never_resends(self):
        self.enter()
        token = self.claim()
        receipt = self.inbox.accept(token)
        self.assertIsNone(self.claim(self.now + 10))
        self.assertEqual(self.rows("SELECT status FROM outbox"), [("unknown",)])
        for query in ("unavailable", "queried"):
            self.assertFalse(delivery.reconcile(
                self.path, token.delivery_key, now_ms=self.now + 10, approval_ref="local reviewer",
                evidence_ref="no evidence of non-delivery", receipts=[], query_status=query,
            ))
            self.assertIsNone(self.claim(self.now + 10))
        self.assertFalse(delivery.reconcile(
            self.path, token.delivery_key, now_ms=self.now + 11, approval_ref="local reviewer",
            evidence_ref="ambiguous list", receipts=[receipt, "another"], query_status="queried",
        ))
        self.assertTrue(delivery.reconcile(
            self.path, token.delivery_key, now_ms=self.now + 12, approval_ref="local reviewer",
            evidence_ref="unique matching local receipt", receipts=[receipt], query_status="queried",
        ))
        self.assertEqual(self.rows("SELECT status,receipt FROM outbox"), [("confirmed", receipt)])
        self.assertEqual(len(self.inbox.deliveries), 1)
        SCENARIOS["R7"] = {"local_accepted": 1, "duplicate_attempts": 0,
                           "reconciled": "confirmed", "receipt": receipt}

    def test_r7_definite_failure_retries_same_key_but_with_new_lease_generation(self):
        self.enter()
        first = self.claim()
        self.assertTrue(delivery.record_result(
            self.path, first, now_ms=self.now + 1, outcome="definite_failure",
            evidence_ref="local rejection before acceptance", retry_delay_ms=20,
        ))
        self.assertIsNone(self.claim(self.now + 20))
        second = self.claim(self.now + 21)
        self.assertEqual(second.delivery_key, first.delivery_key)
        self.assertEqual(second.generation, first.generation + 1)
        self.assertFalse(delivery.record_result(self.path, first, now_ms=self.now + 22, outcome="unknown",
                                                evidence_ref="obsolete local generation"))
        self.confirm(second, self.now + 22)
        self.assertEqual(self.rows("SELECT status FROM outbox"), [("confirmed",)])

    def test_r7_unknown_past_expiry_still_accepts_positive_reconciliation(self):
        self.enter(max_age=BAR + 10)
        token = self.claim()
        receipt = self.inbox.accept(token)
        self.assertIsNone(self.claim(self.now + 11))
        self.assertEqual(self.rows("SELECT status FROM outbox"), [("quarantined_unknown",)])
        self.assertTrue(delivery.reconcile(
            self.path, token.delivery_key, now_ms=self.now + 12, approval_ref="local reviewer",
            evidence_ref="late local confirmation", receipts=[receipt], query_status="queried",
        ))
        self.assertIsNone(self.claim(self.now + 13))

    def test_r7_only_proven_non_delivery_can_release_an_ambiguous_retry(self):
        self.enter()
        token = self.claim()
        delivery.record_result(self.path, token, now_ms=self.now + 1,
                               outcome="unknown", evidence_ref="local transport timeout")
        evidence = {"approval_ref": "local reviewer", "receipts": [], "authorize_retry_after_ms": 5}
        self.assertFalse(delivery.reconcile(
            self.path, token.delivery_key, now_ms=self.now + 2, evidence_ref="not found",
            query_status="queried", **evidence,
        ))
        self.assertIsNone(self.claim(self.now + 2))
        self.assertFalse(delivery.reconcile(
            self.path, token.delivery_key, now_ms=self.now + 3, evidence_ref="local negative proof",
            query_status="proved_not_delivered", **evidence,
        ))
        self.assertIsNone(self.claim(self.now + 7))
        retry = self.claim(self.now + 8)
        self.assertEqual((retry.delivery_key, retry.generation), (token.delivery_key, token.generation + 1))

    def test_r8_process_exclusion_and_atomic_competing_claims(self):
        self.enter()
        with recovery.writer(self.path):
            pid = FORK()
            if pid == 0:
                try:
                    with recovery.writer(self.path):
                        os._exit(41)
                except recovery.WriterBusy:
                    os._exit(42)
                except BaseException:
                    os._exit(43)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 42)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: self.claim(), range(2)))
        self.assertEqual(sum(item is not None for item in claims), 1)
        self.assertIsNotNone(json.loads(self.rows("SELECT position FROM progress")[0][0]))
        self.assertIsNone(self.claim(self.now + 10))
        self.assertEqual(self.rows("SELECT status,generation FROM outbox"), [("unknown", 1)])
        SCENARIOS["R8"] = {"second_writer_process_rejected": True, "competing_claim_winners": 1,
                           "expired_claim_state": "unknown", "position_survived": True}

    def test_r9_local_hold_preserves_pending_confirmed_and_unknown_evidence(self):
        self.enter()
        receipt = self.confirm(self.claim())
        transition_now = clock(self.first + 1)
        target_bar = candle(self.first + 1)

        def replace_position(history, position, now):
            start = history[-1].open_time
            return {"time": start}, [
                {"event": "均线离场", "time": start, "price": 105, "net": .0474},
                {"event": "入场", "time": start, "price": 100},
            ]

        p0.tick(self.path, LocalFeed([target_bar]), now_ms=transition_now, policy=POLICY,
                offline_current=True, offline_target=TARGET, transition=replace_position)
        token = self.claim(transition_now)
        delivery.suspend_delivery(self.path, now_ms=transition_now + 1, reason="synthetic rollback gate")
        self.assertFalse(delivery.record_result(self.path, token, now_ms=transition_now + 2,
                                                outcome="confirmed", evidence_ref="late fixture",
                                                receipt="late-local-receipt"))
        self.assertIsNone(self.claim(transition_now + 2))
        self.assertEqual(self.rows("SELECT status,receipt FROM outbox ORDER BY status"),
                         [("confirmed", receipt), ("pending", None), ("unknown", None)])
        self.assertEqual(self.rows("SELECT action FROM delivery_audit ORDER BY sequence DESC LIMIT 3"),
                         [("late_result_ignored",), ("held",), ("unknown",)])
        SCENARIOS["R9"] = {"local_hold_fenced_stale_claim": True, "production_rollout": False,
                           "retained_states": ["confirmed", "pending", "unknown"]}
