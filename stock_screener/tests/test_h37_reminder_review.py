"""Independent review counterexamples for H37's offline reliability ledger."""
import os
import unittest

import test_h37_alert_reliability as fixtures
from test_h37_alert_reliability import BAR, POLICY, TARGET, LocalFeed, candle, clock, delivery, p0, recovery
from concurrent.futures import ThreadPoolExecutor


SCENARIOS = {}
FORK = os.fork


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.ReliabilityTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def exit_position(self, *, replay):
        fx = self.fx
        bar = candle(fx.first + 1)
        now = bar.close_time + 1
        p0.tick(fx.path, LocalFeed([bar]), now_ms=now, policy=POLICY, offline_current=not replay,
                offline_target=TARGET, transition=lambda *_: (
                    None, [{"event": "均线离场", "time": bar.open_time, "price": 105}],
                ))
        return now

    def test_r4_confirmed_entry_exit_retry_past_expiry_logged_once(self):
        fx = self.fx
        fx.enter()
        fx.confirm(fx.claim())
        now = self.exit_position(replay=False)
        token = fx.claim(now)
        self.assertIsNotNone(token)
        self.assertTrue(delivery.record_result(
            fx.path, token, now_ms=now + 1, outcome="definite_failure",
            evidence_ref="local rejection", retry_delay_ms=BAR,
        ))
        self.assertIsNone(fx.claim(now + BAR + 2))
        self.assertEqual(fx.rows("SELECT action FROM delivery_audit WHERE action='manual_delayed_exit'"),
                         [("manual_delayed_exit",)])
        SCENARIOS["R4_retry_expiry"] = {"manual_reviews": 1, "automatic_retries_after_expiry": 0}

    def test_r4_late_confirmed_entry_links_to_isolated_exit_once(self):
        fx = self.fx
        fx.enter()
        token = fx.claim()
        self.assertIsNone(fx.claim(fx.now + 10))
        now = self.exit_position(replay=True)
        self.assertTrue(delivery.reconcile(
            fx.path, token.delivery_key, now_ms=now + 1, approval_ref="local reviewer",
            evidence_ref="late local receipt", receipts=["local received"], query_status="queried",
        ))
        self.assertEqual(fx.rows("SELECT action FROM delivery_audit WHERE action='manual_delayed_exit'"),
                         [("manual_delayed_exit",)])
        self.assertEqual(fx.rows("SELECT count(*) FROM outbox"), [(1,)])
        SCENARIOS["R4_late_entry_ack"] = {"manual_reviews": 1, "isolated_exit_created_outbox": False}

    def test_r5_same_cursor_successor_cannot_regress_unknown_and_drop_position(self):
        fx = self.fx
        fx.enter()
        fx.claim()
        self.assertIsNone(fx.claim(fx.now + 10))
        base = recovery.backup(fx.path, fx.directory / "base.sqlite")
        with delivery.connect(fx.path) as db:
            db.execute("UPDATE outbox SET status='pending',generation=0")
            db.execute("UPDATE progress SET position='null'")
        successor = recovery.backup(fx.path, fx.directory / "successor.sqlite")
        shadow = fx.directory / "shadow.sqlite"
        with self.assertRaisesRegex(ValueError, "checkpoint|evidence|regress"):
            recovery.restore(base, shadow, now_ms=fx.now + 101, approval_ref="fixture reviewer",
                             evidence_ref="corrupted synthetic successor", successor=successor)
        self.assertFalse(shadow.exists())

    def test_r5_stale_pending_with_correct_position_is_rejected_and_unknown_stays_held(self):
        fx = self.fx
        fx.enter()
        token = fx.claim()
        self.assertIsNone(fx.claim(fx.now + 10))
        base = recovery.backup(fx.path, fx.directory / "base.sqlite")
        shadow = recovery.restore(base, fx.directory / "clean.sqlite", now_ms=fx.now + 11,
                                  approval_ref="review fixture", evidence_ref="complete checked snapshot")
        self.assertEqual(fx.rows("SELECT status,generation,held FROM outbox CROSS JOIN delivery_control",
                                 shadow.path), [("unknown", 1, 1)])
        self.assertEqual(fx.rows("SELECT position FROM progress", shadow.path),
                         fx.rows("SELECT position FROM progress"))
        self.assertIsNone(fx.claim(fx.now + 12, path=shadow.path))
        with delivery.connect(fx.path) as db:
            db.execute("UPDATE outbox SET status='pending',generation=0")
        successor = recovery.backup(fx.path, fx.directory / "stale.sqlite")
        rejected = fx.directory / "rejected.sqlite"
        with self.assertRaisesRegex(ValueError, "final transition evidence"):
            recovery.restore(base, rejected, now_ms=fx.now + 13, approval_ref="fixture",
                             evidence_ref="candidate with unchanged position", successor=successor)
        self.assertFalse(rejected.exists())
        SCENARIOS["R5"] = {"restored_unknown_generation": 1, "position_preserved": True, "held": True,
                           "restored_claim": False, "stale_successor_rejected": True, "key": token.delivery_key}

    def both_on_one_bar(self):
        fx = self.fx
        bar = candle(fx.first)
        target = "local-5"
        p0.tick(fx.path, LocalFeed([bar]), now_ms=fx.now, policy=POLICY, offline_current=True,
                offline_target=target, transition=lambda *_: (
                    None, [{"event": "入场", "time": bar.open_time, "price": 100},
                           {"event": "止损", "time": bar.close_time, "price": 92}],
                ))
        return target

    def test_r6_same_bar_entry_precedes_stop(self):
        fx = self.fx
        target = self.both_on_one_bar()
        first = delivery.claim(fx.path, target=target, now_ms=fx.now, lease_ms=10)
        self.assertEqual(first.event["event"], "入场")
        self.assertTrue(delivery.record_result(
            fx.path, first, now_ms=fx.now + 1, outcome="confirmed",
            evidence_ref="synthetic ack", receipt="entry-ack",
        ))
        self.assertEqual(delivery.claim(fx.path, target=target, now_ms=fx.now + 2,
                                        lease_ms=10).event["event"], "止损")
        SCENARIOS["R6"] = {"claim_order": ["入场", "止损"], "same_candle": True}

    def test_r6_same_bar_stop_waits_even_after_entry_lease_expires(self):
        fx = self.fx
        target = self.both_on_one_bar()
        first = delivery.claim(fx.path, target=target, now_ms=fx.now, lease_ms=10)
        self.assertEqual(first.event["event"], "入场")
        self.assertIsNone(delivery.claim(fx.path, target=target, now_ms=fx.now + 10, lease_ms=10))
        self.assertEqual(fx.rows("SELECT kind,status FROM outbox JOIN event_identity USING(event_key) ORDER BY ordinal"),
                         [("入场", "unknown"), ("止损", "pending")])

    def test_r8_multiple_available_rows_have_at_most_one_active_claim(self):
        fx = self.fx
        bar = candle(fx.first)
        p0.tick(fx.path, LocalFeed([bar]), now_ms=fx.now, policy=POLICY, offline_current=True,
                offline_target=TARGET,
                transition=lambda *_: (
                    {"time": bar.close_time}, [{"event": "入场", "time": bar.open_time, "price": 100},
                                               {"event": "入场", "time": bar.close_time, "price": 101}],
                ))
        self.assertEqual(fx.rows("SELECT count(*) FROM outbox WHERE status='pending'"), [(2,)])
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _: fx.claim(), range(2)))
        self.assertEqual(sum(token is not None for token in tokens), 1)

    def test_r8_two_targets_cannot_send_in_parallel_after_the_first_lease_expires(self):
        fx = self.fx
        fx.enter(max_age=BAR * 3)
        next_bar = candle(fx.first + 1)
        now = clock(fx.first + 1)
        p0.tick(fx.path, LocalFeed([next_bar]), now_ms=now, policy=POLICY, offline_current=True,
                offline_target="local-other", transition=lambda *_: (
                    {"time": next_bar.open_time}, [{"event": "入场", "time": next_bar.open_time, "price": 103}],
                ))
        self.assertEqual(fx.rows("SELECT count(*) FROM outbox WHERE status='pending'"), [(2,)])
        shared_clock = [now]
        receipts = []

        def second_transport(token):
            receipts.append(token.delivery_key)
            return delivery.LocalResult("confirmed", "fixture accepted", receipt="second")

        def first_transport(token):
            receipts.append(token.delivery_key)
            shared_clock[0] += 11
            pid = FORK()
            if pid == 0:
                try:
                    delivery.send_once(fx.path, target="local-other", clock=lambda: shared_clock[0],
                                       lease_ms=10, local_transport=lambda _: os._exit(43))
                except recovery.WriterBusy:
                    os._exit(42)
                except BaseException:
                    os._exit(44)
                os._exit(41)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 42)
            self.assertIsNone(delivery.claim(fx.path, target="local-other", now_ms=shared_clock[0], lease_ms=10))
            return delivery.LocalResult("unknown", "first fixture has no acknowledgement")

        delivery.send_once(fx.path, target=TARGET, clock=lambda: shared_clock[0],
                           lease_ms=10, local_transport=first_transport)
        delivery.send_once(fx.path, target="local-other", clock=lambda: shared_clock[0],
                           lease_ms=10, local_transport=second_transport)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(fx.rows("SELECT status FROM outbox ORDER BY status"), [("confirmed",), ("unknown",)])
        SCENARIOS["R8"] = {"waiting_deliveries_at_start": 2, "target_count": 2,
                           "competing_process_rejected_after_lease_expiry": True,
                           "sequential_local_attempts": len(receipts)}
