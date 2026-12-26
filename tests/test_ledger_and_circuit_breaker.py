"""Tests for HealLedger append-only JSONL, strict FSM transitions, and multi-layer CircuitBreaker."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.ledger import HealLedger, InvalidTransitionError, validate_transition
from self_heal_harness.models import CircuitBreakerConfig, FailureCategory, TicketStatus


class _ManualClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LedgerAndCircuitBreakerTests(unittest.TestCase):
    def test_strict_fsm_validation_blocks_illegal_transitions(self) -> None:
        validate_transition(TicketStatus.QUEUED, TicketStatus.RUNNING)
        validate_transition(TicketStatus.RUNNING, TicketStatus.VERIFYING)
        validate_transition(TicketStatus.VERIFYING, TicketStatus.PENDING_REVIEW)
        validate_transition(TicketStatus.PENDING_REVIEW, TicketStatus.RESOLVED)

        with self.assertRaises(InvalidTransitionError):
            validate_transition(TicketStatus.QUEUED, TicketStatus.PENDING_REVIEW)
        with self.assertRaises(InvalidTransitionError):
            validate_transition(TicketStatus.QUEUED, TicketStatus.VERIFYING)
        with self.assertRaises(InvalidTransitionError):
            validate_transition(TicketStatus.RESOLVED, TicketStatus.RUNNING)

    def test_ticket_deduplication_and_append_only_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            ledger = HealLedger(tmp, clock=clock)
            tk1, created1 = ledger.create_or_update_ticket(
                fingerprint="fp-alpha",
                check_id="unit-tests",
                title="Discount bug",
                category=FailureCategory.CODE_BUG,
                evidence_run_id="run-1",
            )
            self.assertTrue(created1)
            self.assertEqual(tk1.occurrences, 1)

            clock.advance(5)
            tk2, created2 = ledger.create_or_update_ticket(
                fingerprint="fp-alpha",
                check_id="unit-tests",
                title="Discount bug",
                category=FailureCategory.CODE_BUG,
                evidence_run_id="run-2",
            )
            self.assertFalse(created2)
            self.assertEqual(tk2.ticket_id, tk1.ticket_id)
            self.assertEqual(tk2.occurrences, 2)
            self.assertEqual(tk2.evidence_run_ids, ("run-1", "run-2"))
            self.assertEqual(len(ledger.load_events()), 2)

    def test_breaker_per_fingerprint_attempts_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            cfg = CircuitBreakerConfig(
                max_attempts_per_fingerprint=2,
                cooldown_seconds=0.0,
                max_total_dispatches=10,
            )
            ledger = HealLedger(tmp, breaker_config=cfg, clock=clock)
            tk, _ = ledger.create_or_update_ticket(
                fingerprint="fp-loop",
                check_id="c1",
                title="Stubborn failure",
                category=FailureCategory.CODE_BUG,
            )

            self.assertFalse(ledger.evaluate_circuit_breaker("fp-loop").is_open)
            ledger.record_dispatch(tk.ticket_id, adapter_name="demo")
            clock.advance(1)
            self.assertFalse(ledger.evaluate_circuit_breaker("fp-loop").is_open)

            ledger.record_dispatch(tk.ticket_id, adapter_name="demo")
            clock.advance(1)
            br = ledger.evaluate_circuit_breaker("fp-loop", ticket_title=tk.title)
            self.assertTrue(br.is_open)
            self.assertEqual(br.trip_layer, "fingerprint_attempts")
            self.assertIn("Human Decision Required", br.decision_summary)

            tripped = ledger.trip_circuit_breaker(tk.ticket_id, br)
            self.assertEqual(tripped.status, TicketStatus.CIRCUIT_BROKEN)

            # Explicit operator reset appends an audit event and re-queues ticket.
            clock.advance(1)
            ledger.reset_circuit_breaker(fingerprint="fp-loop", actor="operator", note="Fixed root cause")
            self.assertFalse(ledger.evaluate_circuit_breaker("fp-loop").is_open)
            reloaded = ledger.get_ticket(tk.ticket_id)
            assert reloaded is not None
            self.assertEqual(reloaded.status, TicketStatus.QUEUED)

    def test_breaker_cooldown_layer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            cfg = CircuitBreakerConfig(max_attempts_per_fingerprint=5, cooldown_seconds=60.0)
            ledger = HealLedger(tmp, breaker_config=cfg, clock=clock)
            tk, _ = ledger.create_or_update_ticket(
                fingerprint="fp-cool",
                check_id="c1",
                title="Cooldown test",
                category=FailureCategory.CODE_BUG,
            )
            ledger.record_dispatch(tk.ticket_id, adapter_name="demo")

            clock.advance(20.0)
            br = ledger.evaluate_circuit_breaker("fp-cool")
            self.assertTrue(br.is_open)
            self.assertEqual(br.trip_layer, "cooldown")
            self.assertAlmostEqual(br.cooldown_remaining_seconds, 40.0, delta=0.5)

            clock.advance(45.0)
            br_after = ledger.evaluate_circuit_breaker("fp-cool")
            self.assertFalse(br_after.is_open)

    def test_breaker_global_budget_layer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            cfg = CircuitBreakerConfig(
                max_attempts_per_fingerprint=5,
                cooldown_seconds=0.0,
                max_total_dispatches=2,
                budget_window_seconds=3600.0,
            )
            ledger = HealLedger(tmp, breaker_config=cfg, clock=clock)
            t1, _ = ledger.create_or_update_ticket(
                fingerprint="fp-1", check_id="c1", title="Bug 1", category=FailureCategory.CODE_BUG
            )
            t2, _ = ledger.create_or_update_ticket(
                fingerprint="fp-2", check_id="c2", title="Bug 2", category=FailureCategory.CODE_BUG
            )
            ledger.record_dispatch(t1.ticket_id, adapter_name="demo")
            clock.advance(5)
            ledger.record_dispatch(t2.ticket_id, adapter_name="demo")
            clock.advance(5)

            # Brand-new fingerprint is still blocked by global dispatch budget.
            br = ledger.evaluate_circuit_breaker("fp-3")
            self.assertTrue(br.is_open)
            self.assertEqual(br.trip_layer, "global_budget")
            self.assertEqual(br.remaining_global_budget, 0)

            # Advancing beyond budget_window_seconds restores budget naturally.
            clock.advance(4000.0)
            br_later = ledger.evaluate_circuit_breaker("fp-3")
            self.assertFalse(br_later.is_open)
            self.assertEqual(br_later.remaining_global_budget, 2)

    def test_breaker_post_fix_recurrence_layer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            cfg = CircuitBreakerConfig(
                max_attempts_per_fingerprint=5,
                cooldown_seconds=0.0,
                escalate_on_post_fix_recurrence=True,
            )
            ledger = HealLedger(tmp, breaker_config=cfg, clock=clock)
            tk, _ = ledger.create_or_update_ticket(
                fingerprint="fp-recur", check_id="c1", title="Flaky bug", category=FailureCategory.CODE_BUG
            )
            ledger.transition_ticket(tk.ticket_id, TicketStatus.RUNNING)
            ledger.transition_ticket(tk.ticket_id, TicketStatus.VERIFYING)
            clock.advance(2)
            ledger.transition_ticket(tk.ticket_id, TicketStatus.PENDING_REVIEW)

            # Same failure re-observed after fix -> trips post_fix_recurrence layer.
            clock.advance(10)
            ledger.create_or_update_ticket(
                fingerprint="fp-recur",
                check_id="c1",
                title="Flaky bug",
                category=FailureCategory.CODE_BUG,
                evidence_run_id="run-after-fix",
            )
            br = ledger.evaluate_circuit_breaker("fp-recur")
            self.assertTrue(br.is_open)
            self.assertEqual(br.trip_layer, "post_fix_recurrence")


if __name__ == "__main__":
    unittest.main()
