"""Append-only audit ledger, strict FSM ticket store, and multi-layer anti-loop CircuitBreaker."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from self_heal_harness.models import (
    CircuitBreakerConfig,
    CircuitBreakerState,
    DiffStats,
    FailureCategory,
    HealTicket,
    LedgerEvent,
    TicketStatus,
)


class InvalidTransitionError(ValueError):
    """Raised when an illegal ticket state machine transition is attempted."""


ALLOWED_TRANSITIONS: Dict[TicketStatus, Set[TicketStatus]] = {
    TicketStatus.QUEUED: {
        TicketStatus.RUNNING,
        TicketStatus.NEEDS_DECISION,
        TicketStatus.CIRCUIT_BROKEN,
        TicketStatus.RESOLVED,
    },
    TicketStatus.RUNNING: {
        TicketStatus.VERIFYING,
        TicketStatus.NEEDS_DECISION,
        TicketStatus.CIRCUIT_BROKEN,
        TicketStatus.QUEUED,
    },
    TicketStatus.VERIFYING: {
        TicketStatus.PENDING_REVIEW,
        TicketStatus.RESOLVED,
        TicketStatus.NEEDS_DECISION,
        TicketStatus.CIRCUIT_BROKEN,
        TicketStatus.QUEUED,
    },
    TicketStatus.PENDING_REVIEW: {
        TicketStatus.RESOLVED,
        TicketStatus.NEEDS_DECISION,
        TicketStatus.QUEUED,
    },
    TicketStatus.NEEDS_DECISION: {
        TicketStatus.QUEUED,
        TicketStatus.RESOLVED,
    },
    TicketStatus.CIRCUIT_BROKEN: {
        TicketStatus.NEEDS_DECISION,
        TicketStatus.QUEUED,
        TicketStatus.RESOLVED,
    },
    TicketStatus.RESOLVED: {
        TicketStatus.NEEDS_DECISION,
    },
}


def validate_transition(current: TicketStatus, target: TicketStatus) -> None:
    if current == target:
        return
    allowed = ALLOWED_TRANSITIONS.get(current, set())
    if target not in allowed:
        allowed_names = ", ".join(sorted(s.value for s in allowed))
        raise InvalidTransitionError(
            f"Illegal ticket transition: {current.value!r} -> {target.value!r} (allowed: {allowed_names})"
        )


def _utc_from_epoch(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


class CircuitBreaker:
    """Multi-layer loop prevention engine evaluated purely from append-only ledger history."""

    def __init__(
        self,
        config: Optional[CircuitBreakerConfig] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or CircuitBreakerConfig()
        self._clock = clock

    def evaluate(
        self,
        events: Sequence[LedgerEvent],
        *,
        fingerprint: str = "",
        now_epoch: Optional[float] = None,
        ticket_title: str = "",
    ) -> CircuitBreakerState:
        now = self._clock() if now_epoch is None else float(now_epoch)
        cfg = self.config

        # Respect explicit human breaker resets recorded in the append-only log.
        global_reset_ts = 0.0
        fp_reset_ts = 0.0
        for ev in events:
            if ev.event_type == "breaker_reset":
                if ev.payload.get("reset_global"):
                    global_reset_ts = max(global_reset_ts, ev.epoch_seconds)
                if fingerprint and (ev.fingerprint == fingerprint or ev.payload.get("reset_all_fingerprints")):
                    fp_reset_ts = max(fp_reset_ts, ev.epoch_seconds)

        budget_cutoff = max(global_reset_ts, now - cfg.budget_window_seconds)
        global_dispatches = [
            ev
            for ev in events
            if ev.event_type == "dispatch" and ev.epoch_seconds >= budget_cutoff
        ]
        total_in_window = len(global_dispatches)
        remaining_budget = max(0, cfg.max_total_dispatches - total_in_window)

        fp_dispatches: List[LedgerEvent] = []
        prior_resolved = 0
        fp_failures_after_fix = 0
        if fingerprint:
            last_fix_ts = 0.0
            for ev in events:
                if ev.fingerprint != fingerprint or ev.epoch_seconds < fp_reset_ts:
                    continue
                if ev.event_type == "dispatch":
                    fp_dispatches.append(ev)
                elif ev.event_type == "transition" and ev.to_status in (
                    TicketStatus.RESOLVED.value,
                    TicketStatus.PENDING_REVIEW.value,
                ):
                    prior_resolved += 1
                    last_fix_ts = max(last_fix_ts, ev.epoch_seconds)
                elif ev.event_type == "failure_observed" and last_fix_ts > 0 and ev.epoch_seconds > last_fix_ts:
                    fp_failures_after_fix += 1

        attempts_for_fp = len(fp_dispatches)
        last_fp_dispatch_ts = max((ev.epoch_seconds for ev in fp_dispatches), default=0.0)
        cooldown_remaining = (
            max(0.0, cfg.cooldown_seconds - (now - last_fp_dispatch_ts))
            if (last_fp_dispatch_ts > 0 and cfg.cooldown_seconds > 0)
            else 0.0
        )

        # Layer 1: Post-fix recurrence guard
        if cfg.escalate_on_post_fix_recurrence and fingerprint and prior_resolved > 0 and fp_failures_after_fix > 0:
            reason = (
                f"Fingerprint {fingerprint} recurred {fp_failures_after_fix} time(s) after "
                f"{prior_resolved} prior verified fix(es)."
            )
            return CircuitBreakerState(
                is_open=True,
                trip_layer="post_fix_recurrence",
                reason=reason,
                fingerprint=fingerprint,
                attempts_for_fingerprint=attempts_for_fp,
                max_attempts_per_fingerprint=cfg.max_attempts_per_fingerprint,
                cooldown_remaining_seconds=cooldown_remaining,
                total_dispatches_in_window=total_in_window,
                max_total_dispatches=cfg.max_total_dispatches,
                remaining_global_budget=remaining_budget,
                decision_summary=self._build_decision_summary(
                    fingerprint, ticket_title, "post_fix_recurrence", reason, attempts_for_fp
                ),
            )

        # Layer 2: Global dispatch budget guard
        if total_in_window >= cfg.max_total_dispatches:
            reason = (
                f"Global self-heal dispatch budget exhausted: "
                f"{total_in_window}/{cfg.max_total_dispatches} dispatches within budget window."
            )
            return CircuitBreakerState(
                is_open=True,
                trip_layer="global_budget",
                reason=reason,
                fingerprint=fingerprint,
                attempts_for_fingerprint=attempts_for_fp,
                max_attempts_per_fingerprint=cfg.max_attempts_per_fingerprint,
                cooldown_remaining_seconds=cooldown_remaining,
                total_dispatches_in_window=total_in_window,
                max_total_dispatches=cfg.max_total_dispatches,
                remaining_global_budget=0,
                decision_summary=self._build_decision_summary(
                    fingerprint, ticket_title, "global_budget", reason, attempts_for_fp
                ),
            )

        # Layer 3: Per-fingerprint maximum attempt guard
        if fingerprint and attempts_for_fp >= cfg.max_attempts_per_fingerprint:
            reason = (
                f"Fingerprint {fingerprint} reached maximum self-heal attempts "
                f"({attempts_for_fp}/{cfg.max_attempts_per_fingerprint}); refusing further agent dispatches."
            )
            return CircuitBreakerState(
                is_open=True,
                trip_layer="fingerprint_attempts",
                reason=reason,
                fingerprint=fingerprint,
                attempts_for_fingerprint=attempts_for_fp,
                max_attempts_per_fingerprint=cfg.max_attempts_per_fingerprint,
                cooldown_remaining_seconds=cooldown_remaining,
                total_dispatches_in_window=total_in_window,
                max_total_dispatches=cfg.max_total_dispatches,
                remaining_global_budget=remaining_budget,
                decision_summary=self._build_decision_summary(
                    fingerprint, ticket_title, "fingerprint_attempts", reason, attempts_for_fp
                ),
            )

        # Layer 4: Per-fingerprint cooldown window
        if fingerprint and cooldown_remaining > 0.0:
            reason = (
                f"Fingerprint {fingerprint} is in cooldown ({cooldown_remaining:.1f}s remaining "
                f"of {cfg.cooldown_seconds:.0f}s window)."
            )
            return CircuitBreakerState(
                is_open=True,
                trip_layer="cooldown",
                reason=reason,
                fingerprint=fingerprint,
                attempts_for_fingerprint=attempts_for_fp,
                max_attempts_per_fingerprint=cfg.max_attempts_per_fingerprint,
                cooldown_remaining_seconds=cooldown_remaining,
                total_dispatches_in_window=total_in_window,
                max_total_dispatches=cfg.max_total_dispatches,
                remaining_global_budget=remaining_budget,
                decision_summary="",
            )

        return CircuitBreakerState(
            is_open=False,
            trip_layer="none",
            reason="Circuit closed; dispatch permitted.",
            fingerprint=fingerprint,
            attempts_for_fingerprint=attempts_for_fp,
            max_attempts_per_fingerprint=cfg.max_attempts_per_fingerprint,
            cooldown_remaining_seconds=0.0,
            total_dispatches_in_window=total_in_window,
            max_total_dispatches=cfg.max_total_dispatches,
            remaining_global_budget=remaining_budget,
            decision_summary="",
        )

    @staticmethod
    def _build_decision_summary(
        fingerprint: str,
        title: str,
        layer: str,
        reason: str,
        attempts: int,
    ) -> str:
        header = f"Human Decision Required [{layer}]"
        subject = f"Ticket: {title}" if title else f"Fingerprint: {fingerprint or 'global'}"
        return (
            f"{header} | {subject}\n"
            f"- Trigger: {reason}\n"
            f"- Recorded attempts: {attempts}\n"
            f"- Recommended next step: Inspect archived evidence and worktree diffs, resolve the "
            f"underlying design/configuration conflict, then either approve/resolve or reset the circuit breaker."
        )


class HealLedger:
    """Append-only JSONL audit log + indexed ticket store + integrated CircuitBreaker."""

    def __init__(
        self,
        state_dir: Union[str, Path],
        breaker_config: Optional[CircuitBreakerConfig] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.ledger_dir = self.state_dir / "ledger"
        self.events_path = self.ledger_dir / "events.jsonl"
        self.index_path = self.ledger_dir / "index.json"
        self.clock = clock
        self.breaker = CircuitBreaker(config=breaker_config, clock=clock)
        self._lock = threading.RLock()

    def _append_event(
        self,
        *,
        event_type: str,
        ticket_id: str = "",
        fingerprint: str = "",
        from_status: str = "",
        to_status: str = "",
        actor: str = "harness",
        summary: str = "",
        payload: Optional[Mapping[str, Any]] = None,
    ) -> LedgerEvent:
        now = self.clock()
        event = LedgerEvent(
            event_id=f"evt-{int(now * 1000)}-{uuid.uuid4().hex[:6]}",
            timestamp=_utc_from_epoch(now),
            epoch_seconds=now,
            event_type=event_type,
            ticket_id=ticket_id,
            fingerprint=fingerprint,
            from_status=from_status,
            to_status=to_status,
            actor=actor,
            summary=summary,
            payload=dict(payload or {}),
        )
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        return event

    def load_events(self, limit: Optional[int] = None) -> List[LedgerEvent]:
        with self._lock:
            if not self.events_path.is_file():
                return []
            rows: List[LedgerEvent] = []
            with self.events_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        rows.append(LedgerEvent.from_dict(json.loads(stripped)))
                    except (json.JSONDecodeError, KeyError, ValueError):
                        continue
            if limit is not None and limit > 0:
                return rows[-limit:]
            return rows

    def _load_index_raw(self) -> Dict[str, Any]:
        if not self.index_path.is_file():
            return {"schema_version": "self-heal-ledger/v1", "tickets": {}}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tickets"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"schema_version": "self-heal-ledger/v1", "tickets": {}}

    def _save_index_raw(self, data: Dict[str, Any]) -> None:
        data["updated_at"] = _utc_from_epoch(self.clock())
        _atomic_write_json(self.index_path, data)

    def get_ticket(self, ticket_id: str) -> Optional[HealTicket]:
        with self._lock:
            raw = self._load_index_raw()["tickets"].get(ticket_id)
            return HealTicket.from_dict(raw) if isinstance(raw, Mapping) else None

    def find_active_ticket_by_fingerprint(self, fingerprint: str) -> Optional[HealTicket]:
        with self._lock:
            tickets = self.list_tickets()
            for tk in tickets:
                if tk.fingerprint == fingerprint and tk.status != TicketStatus.RESOLVED:
                    return tk
            return None

    def list_tickets(self, status: Optional[str] = None) -> List[HealTicket]:
        with self._lock:
            raw_tickets = self._load_index_raw()["tickets"]
            items = [HealTicket.from_dict(v) for v in raw_tickets.values() if isinstance(v, Mapping)]
            if status and status.lower() != "all":
                want = status.lower()
                items = [tk for tk in items if tk.status.value == want]
            items.sort(key=lambda tk: (tk.updated_at, tk.ticket_id), reverse=True)
            return items

    def fingerprint_history(self, fingerprint: str) -> Dict[str, int]:
        events = self.load_events()
        reset_ts = 0.0
        for ev in events:
            if ev.event_type == "breaker_reset" and (
                ev.fingerprint == fingerprint or ev.payload.get("reset_all_fingerprints")
            ):
                reset_ts = max(reset_ts, ev.epoch_seconds)

        occurrences = 0
        dispatches = 0
        resolved_count = 0
        for ev in events:
            if ev.fingerprint != fingerprint or ev.epoch_seconds < reset_ts:
                continue
            if ev.event_type in ("ticket_created", "failure_observed"):
                occurrences += 1
            elif ev.event_type == "dispatch":
                dispatches += 1
            elif ev.event_type == "transition" and ev.to_status == TicketStatus.RESOLVED.value:
                resolved_count += 1
        return {
            "occurrences": occurrences,
            "dispatches": dispatches,
            "resolved_count": resolved_count,
        }

    def create_or_update_ticket(
        self,
        *,
        fingerprint: str,
        check_id: str,
        title: str,
        category: FailureCategory,
        evidence_run_id: str = "",
        triage_reason: str = "",
    ) -> Tuple[HealTicket, bool]:
        """Create a new ticket or merge a recurring observation into an existing active ticket."""
        with self._lock:
            index = self._load_index_raw()
            now_str = _utc_from_epoch(self.clock())

            # Look for an existing non-resolved ticket with the same fingerprint.
            for existing_raw in index["tickets"].values():
                if not isinstance(existing_raw, Mapping):
                    continue
                if existing_raw.get("fingerprint") == fingerprint and existing_raw.get("status") != TicketStatus.RESOLVED.value:
                    existing = HealTicket.from_dict(existing_raw)
                    run_ids = list(existing.evidence_run_ids)
                    if evidence_run_id and evidence_run_id not in run_ids:
                        run_ids.append(evidence_run_id)
                    updated = existing.evolve(
                        occurrences=existing.occurrences + 1,
                        evidence_run_ids=tuple(run_ids),
                        updated_at=now_str,
                        triage_reason=triage_reason or existing.triage_reason,
                    )
                    index["tickets"][updated.ticket_id] = updated.to_dict()
                    self._save_index_raw(index)
                    self._append_event(
                        event_type="failure_observed",
                        ticket_id=updated.ticket_id,
                        fingerprint=fingerprint,
                        summary=f"Observed recurrence #{updated.occurrences} for {check_id}",
                        payload={"evidence_run_id": evidence_run_id, "occurrences": updated.occurrences},
                    )
                    return updated, False

            tid = f"TKT-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(self.clock()))}-{uuid.uuid4().hex[:6]}"
            ticket = HealTicket(
                ticket_id=tid,
                fingerprint=fingerprint,
                check_id=check_id,
                title=title,
                category=category,
                status=TicketStatus.QUEUED,
                created_at=now_str,
                updated_at=now_str,
                evidence_run_ids=(evidence_run_id,) if evidence_run_id else (),
                branch_name=f"autofix/{tid.lower()}",
                triage_reason=triage_reason,
            )
            index["tickets"][tid] = ticket.to_dict()
            self._save_index_raw(index)
            self._append_event(
                event_type="ticket_created",
                ticket_id=tid,
                fingerprint=fingerprint,
                to_status=TicketStatus.QUEUED.value,
                summary=f"Created heal ticket for {check_id}: {title}",
                payload={"category": category.value, "evidence_run_id": evidence_run_id},
            )
            return ticket, True

    def transition_ticket(
        self,
        ticket_id: str,
        target_status: TicketStatus,
        *,
        actor: str = "harness",
        summary: str = "",
        updates: Optional[Mapping[str, Any]] = None,
    ) -> HealTicket:
        with self._lock:
            index = self._load_index_raw()
            raw = index["tickets"].get(ticket_id)
            if not isinstance(raw, Mapping):
                raise KeyError(f"Unknown ticket_id: {ticket_id!r}")
            current = HealTicket.from_dict(raw)
            validate_transition(current.status, target_status)

            changes = dict(updates or {})
            changes["status"] = target_status
            changes["updated_at"] = _utc_from_epoch(self.clock())
            updated = current.evolve(**changes)
            index["tickets"][ticket_id] = updated.to_dict()
            self._save_index_raw(index)
            self._append_event(
                event_type="transition",
                ticket_id=ticket_id,
                fingerprint=updated.fingerprint,
                from_status=current.status.value,
                to_status=target_status.value,
                actor=actor,
                summary=summary or f"{current.status.value} -> {target_status.value}",
            )
            return updated

    def record_dispatch(
        self,
        ticket_id: str,
        *,
        adapter_name: str,
        session_id: str = "",
        worktree_path: str = "",
        base_ref: str = "",
        summary: str = "",
    ) -> HealTicket:
        with self._lock:
            index = self._load_index_raw()
            raw = index["tickets"].get(ticket_id)
            if not isinstance(raw, Mapping):
                raise KeyError(f"Unknown ticket_id: {ticket_id!r}")
            current = HealTicket.from_dict(raw)
            updated = current.evolve(
                attempts=current.attempts + 1,
                adapter_name=adapter_name,
                adapter_session_id=session_id or current.adapter_session_id,
                worktree_path=worktree_path or current.worktree_path,
                base_ref=base_ref or current.base_ref,
                updated_at=_utc_from_epoch(self.clock()),
            )
            index["tickets"][ticket_id] = updated.to_dict()
            self._save_index_raw(index)
            self._append_event(
                event_type="dispatch",
                ticket_id=ticket_id,
                fingerprint=updated.fingerprint,
                actor=adapter_name,
                summary=summary or f"Dispatched attempt #{updated.attempts} via {adapter_name}",
                payload={"attempt": updated.attempts, "session_id": session_id},
            )
            return updated

    def record_reverify(
        self,
        ticket_id: str,
        *,
        passed: bool,
        summary: str,
        diff_stats: Optional[DiffStats] = None,
        fix_commit: str = "",
        fix_summary: str = "",
        last_error: str = "",
    ) -> HealTicket:
        with self._lock:
            index = self._load_index_raw()
            raw = index["tickets"].get(ticket_id)
            if not isinstance(raw, Mapping):
                raise KeyError(f"Unknown ticket_id: {ticket_id!r}")
            current = HealTicket.from_dict(raw)
            updated = current.evolve(
                reverify_passed=passed,
                reverify_summary=summary,
                diff_stats=diff_stats if diff_stats is not None else current.diff_stats,
                fix_commit=fix_commit or current.fix_commit,
                fix_summary=fix_summary or current.fix_summary,
                last_error=last_error,
                updated_at=_utc_from_epoch(self.clock()),
            )
            index["tickets"][ticket_id] = updated.to_dict()
            self._save_index_raw(index)
            self._append_event(
                event_type="reverify",
                ticket_id=ticket_id,
                fingerprint=updated.fingerprint,
                summary=summary,
                payload={
                    "passed": passed,
                    "fix_commit": fix_commit,
                    "guardrail_passed": diff_stats.guardrail_passed if diff_stats else True,
                },
            )
            return updated

    def evaluate_circuit_breaker(
        self,
        fingerprint: str = "",
        *,
        ticket_title: str = "",
    ) -> CircuitBreakerState:
        with self._lock:
            events = self.load_events()
            return self.breaker.evaluate(
                events,
                fingerprint=fingerprint,
                ticket_title=ticket_title,
            )

    def trip_circuit_breaker(
        self,
        ticket_id: str,
        breaker_state: CircuitBreakerState,
    ) -> HealTicket:
        with self._lock:
            self._append_event(
                event_type="breaker_tripped",
                ticket_id=ticket_id,
                fingerprint=breaker_state.fingerprint,
                summary=breaker_state.reason,
                payload=breaker_state.to_dict(),
            )
            return self.transition_ticket(
                ticket_id,
                TicketStatus.CIRCUIT_BROKEN,
                actor="circuit_breaker",
                summary=breaker_state.reason,
                updates={
                    "decision_summary": breaker_state.decision_summary or breaker_state.reason,
                    "last_error": breaker_state.reason,
                },
            )

    def reset_circuit_breaker(
        self,
        *,
        fingerprint: str = "",
        reset_global: bool = False,
        reset_all_fingerprints: bool = False,
        actor: str = "human",
        note: str = "",
    ) -> LedgerEvent:
        with self._lock:
            ev = self._append_event(
                event_type="breaker_reset",
                fingerprint=fingerprint,
                actor=actor,
                summary=note or f"Reset circuit breaker (fingerprint={fingerprint or 'all'}, global={reset_global})",
                payload={
                    "reset_global": bool(reset_global),
                    "reset_all_fingerprints": bool(reset_all_fingerprints or not fingerprint),
                },
            )
            # Re-queue circuit_broken tickets matching reset scope so operators can re-run if desired.
            index = self._load_index_raw()
            changed = False
            for tid, raw in list(index["tickets"].items()):
                tk = HealTicket.from_dict(raw)
                if tk.status != TicketStatus.CIRCUIT_BROKEN:
                    continue
                if reset_all_fingerprints or not fingerprint or tk.fingerprint == fingerprint:
                    updated = tk.evolve(
                        status=TicketStatus.QUEUED,
                        reviewer_note=note or "Breaker reset by operator",
                        updated_at=_utc_from_epoch(self.clock()),
                    )
                    index["tickets"][tid] = updated.to_dict()
                    changed = True
            if changed:
                self._save_index_raw(index)
            return ev

    def stats_summary(self) -> Dict[str, Any]:
        with self._lock:
            tickets = self.list_tickets()
            counts = {s.value: 0 for s in TicketStatus}
            for tk in tickets:
                counts[tk.status.value] = counts.get(tk.status.value, 0) + 1
            global_breaker = self.evaluate_circuit_breaker()
            events = self.load_events()
            breaker_trips = sum(1 for e in events if e.event_type == "breaker_tripped")
            return {
                "total_tickets": len(tickets),
                "by_status": counts,
                "active_tickets": counts["queued"] + counts["running"] + counts["verifying"],
                "pending_review": counts["pending_review"],
                "needs_decision": counts["needs_decision"],
                "circuit_broken": counts["circuit_broken"],
                "resolved": counts["resolved"],
                "total_breaker_trips": breaker_trips,
                "total_events": len(events),
                "global_breaker": global_breaker.to_dict(),
            }
