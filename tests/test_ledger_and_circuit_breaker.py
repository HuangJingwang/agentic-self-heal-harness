"""Tests for HealLedger append-only JSONL, strict FSM transitions, and multi-layer CircuitBreaker."""

from __future__ import annotations

import subprocess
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

    def test_breaker_post_fix_recurrence_after_resolved_in_same_clock_tick(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Constant clock verifies monotonic event sequence ordering works even within identical timestamps.
            clock = _ManualClock()
            cfg = CircuitBreakerConfig(
                max_attempts_per_fingerprint=5,
                cooldown_seconds=0.0,
                escalate_on_post_fix_recurrence=True,
            )
            ledger = HealLedger(tmp, breaker_config=cfg, clock=clock)
            tk1, created1 = ledger.create_or_update_ticket(
                fingerprint="fp-resolved-recur",
                check_id="c1",
                title="Recurring regression",
                category=FailureCategory.CODE_BUG,
            )
            self.assertTrue(created1)
            ledger.transition_ticket(tk1.ticket_id, TicketStatus.RUNNING)
            ledger.transition_ticket(tk1.ticket_id, TicketStatus.VERIFYING)
            ledger.transition_ticket(tk1.ticket_id, TicketStatus.PENDING_REVIEW)
            ledger.transition_ticket(tk1.ticket_id, TicketStatus.RESOLVED)

            # Bug recurs after RESOLVED -> creates new ticket (ticket_created event) -> MUST trip Layer 1!
            tk2, created2 = ledger.create_or_update_ticket(
                fingerprint="fp-resolved-recur",
                check_id="c1",
                title="Recurring regression",
                category=FailureCategory.CODE_BUG,
                evidence_run_id="run-regression-2",
            )
            self.assertTrue(created2)
            self.assertNotEqual(tk2.ticket_id, tk1.ticket_id)

            br = ledger.evaluate_circuit_breaker("fp-resolved-recur")
            self.assertTrue(br.is_open)
            self.assertEqual(br.trip_layer, "post_fix_recurrence")

            # Reset closes breaker even on identical clock timestamp thanks to monotonic event index.
            ledger.reset_circuit_breaker(fingerprint="fp-resolved-recur", note="Root cause redesigned")
            br_after = ledger.evaluate_circuit_breaker("fp-resolved-recur")
            self.assertFalse(br_after.is_open)

    def test_reset_circuit_breaker_emits_audit_transitions_and_resets_needs_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _ManualClock()
            ledger = HealLedger(tmp, clock=clock)
            tk_cb, _ = ledger.create_or_update_ticket(
                fingerprint="fp-a", check_id="c1", title="Broken", category=FailureCategory.CODE_BUG
            )
            tk_nd, _ = ledger.create_or_update_ticket(
                fingerprint="fp-b", check_id="c2", title="Needs decision", category=FailureCategory.DESIGN_ESCALATION
            )
            ledger.transition_ticket(tk_cb.ticket_id, TicketStatus.CIRCUIT_BROKEN)
            ledger.transition_ticket(tk_nd.ticket_id, TicketStatus.NEEDS_DECISION)

            ledger.reset_circuit_breaker(reset_global=True, reset_all_fingerprints=True, actor="ops", note="Reset all")

            r_cb = ledger.get_ticket(tk_cb.ticket_id)
            r_nd = ledger.get_ticket(tk_nd.ticket_id)
            assert r_cb is not None and r_nd is not None
            self.assertEqual(r_cb.status, TicketStatus.QUEUED)
            self.assertEqual(r_nd.status, TicketStatus.QUEUED)

            events = ledger.load_events()
            reset_transitions = [
                e for e in events if e.event_type == "transition" and e.to_status == TicketStatus.QUEUED.value
            ]
            self.assertEqual({e.ticket_id for e in reset_transitions}, {tk_cb.ticket_id, tk_nd.ticket_id})

    def test_cross_process_file_lock_serializes_concurrent_dispatch_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CircuitBreakerConfig(
                max_attempts_per_fingerprint=5,
                cooldown_seconds=0.0,
                max_total_dispatches=2,
            )
            ledger = HealLedger(tmp, breaker_config=cfg)
            ticket_ids = []
            for idx in range(4):
                tk, _ = ledger.create_or_update_ticket(
                    fingerprint=f"fp-proc-{idx}",
                    check_id=f"c-{idx}",
                    title=f"Worker {idx}",
                    category=FailureCategory.CODE_BUG,
                )
                ticket_ids.append(tk.ticket_id)

            worker_code = (
                "import sys; "
                f"sys.path.insert(0, {repr(_SRC)}); "
                "from self_heal_harness.ledger import HealLedger; "
                "from self_heal_harness.models import CircuitBreakerConfig; "
                "cfg = CircuitBreakerConfig(max_attempts_per_fingerprint=5, cooldown_seconds=0.0, max_total_dispatches=2); "
                "led = HealLedger(sys.argv[1], breaker_config=cfg); "
                "ok, br, _ = led.try_acquire_dispatch(sys.argv[2], adapter_name='demo'); "
                "print('ACQUIRED' if ok else 'BLOCKED:' + br.trip_layer)"
            )
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, tmp, tid],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for tid in ticket_ids
            ]
            outputs = []
            for p in procs:
                out, err = p.communicate(timeout=20)
                self.assertEqual(p.returncode, 0, msg=err)
                outputs.append(out.strip())

            self.assertEqual(outputs.count("ACQUIRED"), 2, msg=f"Unexpected worker outcomes: {outputs}")
            self.assertEqual(sum(1 for o in outputs if o.startswith("BLOCKED:global_budget")), 2)
            dispatch_events = [e for e in ledger.load_events() if e.event_type == "dispatch"]
            self.assertEqual(len(dispatch_events), 2)


if __name__ == "__main__":
    unittest.main()
