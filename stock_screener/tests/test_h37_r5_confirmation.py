"""R5 confirmation semantics tested with read-only synthetic rows and valid API calls."""
import json
import unittest

import test_h37_alert_reliability as fixtures
from worker.h37_alert_recovery import _verify_deliveries


PROOF = {"approval": "offline reviewer", "ref": "fixture evidence",
         "query": "queried", "receipts": ["original"]}


class MemoryAuditInput:
    """Read-only unit input for the two queries used by the semantic verifier."""

    def __init__(self, audits, outbox):
        self.audits = audits
        self.outbox = outbox

    def execute(self, query):
        if query == "SELECT * FROM delivery_audit ORDER BY sequence":
            return iter(self.audits)
        if query == "SELECT * FROM outbox":
            return iter(self.outbox)
        raise AssertionError(f"Unexpected unit query: {query}")


def confirmation_input(*, receipt="original", confirmed_proof=None, include_query=True,
                       query_ref="local-delivery", query_ms=123, query_proof=None,
                       prior_status="unknown"):
    queue = {"delivery_key": "local-delivery", "event_key": "local-event", "target": "fixture",
             "created_ms": 0, "expires_ms": 100, "eligible_ms": 0, "lease_until": None,
             "generation": 0, "receipt": None, "status": "pending"}
    claim = {**queue, "status": "in_flight", "generation": 1, "lease_until": 25}
    unknown = {**claim, "status": "unknown", "lease_until": None}
    confirmed = {**unknown, "status": "confirmed", "receipt": receipt}
    evidence = {"receipt": "original", **PROOF} if confirmed_proof is None else confirmed_proof
    audits = []

    def audit(action, at_ms, data, *, reference=queue["delivery_key"]):
        audits.append({"sequence": len(audits) + 1, "at_ms": at_ms, "reference": reference,
                       "action": action, "evidence": json.dumps(data)})

    audit("queued", 0, {"outbox_state": queue})
    audit("claimed", 5, {"outbox_state": claim})
    audit("unknown", 25, {"outbox_state": unknown})
    if prior_status == "quarantined_unknown":
        audit("quarantined_unknown", 101, {"outbox_state": {**unknown, "status": prior_status}})
    if include_query:
        audit("reconciliation", query_ms, PROOF if query_proof is None else query_proof, reference=query_ref)
    audit("confirmed", 123, {**evidence, "outbox_state": confirmed})
    return MemoryAuditInput(audits, [confirmed])


class R5ConfirmationTests(unittest.TestCase):
    def test_r5_rejects_stored_receipt_that_disagrees_with_unique_query(self):
        with self.assertRaisesRegex(ValueError, "receipt"):
            _verify_deliveries(confirmation_input(receipt="different"))

    def test_r5_rejects_confirmation_without_reconciliation_chain(self):
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            _verify_deliveries(confirmation_input(include_query=False, confirmed_proof={"receipt": "original"}))

    def test_r5_rejects_proof_not_bound_to_the_same_action(self):
        cases = [
            {"query_ref": "another-delivery"},
            {"query_ms": 122},
            {"query_proof": {**PROOF, "approval": "another reviewer"}},
            {"query_proof": {**PROOF, "ref": "another source"}},
            {"query_proof": {**PROOF, "query": "unavailable"}},
            {"query_proof": {**PROOF, "receipts": ["original", "second"]}},
            {"confirmed_proof": {"receipt": "original", **PROOF, "approval": " "},
             "query_proof": {**PROOF, "approval": " "}},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "reconciliation"):
                _verify_deliveries(confirmation_input(**case))

    def test_r5_accepts_consistent_unique_confirmation_from_either_unknown_state(self):
        for prior in ("unknown", "quarantined_unknown"):
            with self.subTest(prior=prior):
                _verify_deliveries(confirmation_input(prior_status=prior))

    def test_r5_valid_successor_publishes_held_with_no_delivery(self):
        fx = fixtures.ReliabilityTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.enter()
        token = fx.claim()
        self.assertIsNone(fx.claim(fx.now + 10))
        base = fixtures.recovery.backup(fx.path, fx.directory / "unknown.sqlite")
        self.assertTrue(fixtures.delivery.reconcile(
            fx.path, token.delivery_key, now_ms=fx.now + 11, approval_ref="offline reviewer",
            evidence_ref="local receipt reference", receipts=["original"], query_status="queried",
        ))
        successor = fixtures.recovery.backup(fx.path, fx.directory / "confirmed.sqlite")
        originals = [item.path.read_bytes() for item in (base, successor)]
        restored = fixtures.recovery.restore(
            base, fx.directory / "shadow.sqlite", now_ms=fx.now + 12, approval_ref="offline reviewer",
            evidence_ref="verified local successor", successor=successor,
        )
        self.assertEqual(fx.rows(
            "SELECT status,receipt,held FROM outbox CROSS JOIN delivery_control", restored.path
        ), [("confirmed", "original", 1)])
        self.assertIsNone(fx.claim(fx.now + 13, path=restored.path))
        self.assertEqual(fx.inbox.deliveries, [])
        self.assertEqual([item.path.read_bytes() for item in (base, successor)], originals)
