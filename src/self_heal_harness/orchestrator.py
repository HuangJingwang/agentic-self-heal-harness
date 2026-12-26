"""6-stage closed-loop HarnessOrchestrator.

Pipeline:
  1. Verify           -> execute pluggable checkers against target workspace
  2. Archive Evidence -> persist immutable, redacted EvidenceBundle on disk
  3. Triage           -> normalize failure fingerprint, classify root cause, check recurrence history
  4. Circuit Breaker  -> enforce per-fingerprint attempts, cooldown, global budget & recurrence gates
  5. Isolate & Heal   -> create isolated git worktree (`autofix/<ticket_id>`) & dispatch AgentAdapter
  6. Re-verify & Log  -> re-run checks in worktree, enforce blast-radius guardrails, commit & update ledger
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from self_heal_harness.adapters import AdapterContext, AgentAdapter, create_adapter
from self_heal_harness.evidence import EvidenceStore
from self_heal_harness.ledger import HealLedger
from self_heal_harness.models import (
    CheckResult,
    CheckSpec,
    CircuitBreakerState,
    DispatchResult,
    EvidenceBundle,
    HarnessConfig,
    HealTicket,
    TicketStatus,
    TriageDecision,
)
from self_heal_harness.triage import TriageEngine
from self_heal_harness.verifier import VerificationRunner
from self_heal_harness.worktree import WorktreeIsolator


@dataclass(frozen=True)
class TicketOutcome:
    """Outcome for a single failing check handled during a heal cycle."""

    ticket: HealTicket
    triage: TriageDecision
    breaker_state: CircuitBreakerState
    action_taken: str  # healed_pending_review | circuit_broken | needs_decision | cooldown_skipped | retry_deferred | dispatch_failed
    dispatch_result: Optional[DispatchResult] = None
    reverify_results: Tuple[CheckResult, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket": self.ticket.to_dict(),
            "triage": self.triage.to_dict(),
            "breaker_state": self.breaker_state.to_dict(),
            "action_taken": self.action_taken,
            "dispatch_result": self.dispatch_result.to_dict() if self.dispatch_result else None,
            "reverify_results": [r.to_dict() for r in self.reverify_results],
        }


@dataclass(frozen=True)
class CycleReport:
    """Complete structured report for one Verify -> Heal orchestrator cycle."""

    bundle: EvidenceBundle
    outcomes: Tuple[TicketOutcome, ...] = ()
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bundle": self.bundle.to_dict(),
            "outcomes": [o.to_dict() for o in self.outcomes],
            "summary": self.summary,
        }


class HarnessOrchestrator:
    """Coordinates all 6 self-healing stages and human review actions."""

    def __init__(
        self,
        config: HarnessConfig,
        repo_root: Union[str, Path],
        *,
        state_dir: Optional[Union[str, Path]] = None,
        verifier: Optional[VerificationRunner] = None,
        evidence_store: Optional[EvidenceStore] = None,
        triage_engine: Optional[TriageEngine] = None,
        ledger: Optional[HealLedger] = None,
        worktree_isolator: Optional[WorktreeIsolator] = None,
        adapter: Optional[AgentAdapter] = None,
    ) -> None:
        self.config = config
        self.repo_root = Path(repo_root).resolve()

        resolved_state = Path(state_dir) if state_dir is not None else (self.repo_root / config.state_dir)
        self.state_dir = resolved_state.resolve()

        raw_wt = Path(config.worktree_dir)
        resolved_wt = raw_wt if raw_wt.is_absolute() else (self.repo_root / raw_wt)
        self.worktree_dir = resolved_wt.resolve()

        self.verifier = verifier or VerificationRunner()
        self.evidence_store = evidence_store or EvidenceStore(self.state_dir)
        self.ledger = ledger or HealLedger(
            self.state_dir,
            breaker_config=config.circuit_breaker,
        )
        self.triage_engine = triage_engine or TriageEngine(
            escalation_occurrence_threshold=config.circuit_breaker.recurrence_escalation_threshold,
            escalate_on_post_fix_recurrence=config.circuit_breaker.escalate_on_post_fix_recurrence,
        )
        self.worktree_isolator = worktree_isolator or WorktreeIsolator(
            repo_root=self.repo_root,
            worktrees_root=self.worktree_dir,
            guardrails=config.guardrails,
        )
        self.adapter = adapter or create_adapter(config.adapter, config.adapter_config)

    def render_prompt(
        self,
        ticket: HealTicket,
        triage: TriageDecision,
        failed_result: CheckResult,
        checks: Sequence[CheckSpec],
    ) -> str:
        """Render a concise, bounded self-healing brief for any AgentAdapter."""
        check_lines = [f"- `{c.id}` ({c.kind}): {c.name}" for c in checks]
        files_hint = ", ".join(triage.affected_files) if triage.affected_files else "(determine from failing check)"
        excerpt = (failed_result.stderr or failed_result.stdout or failed_result.summary)[:2400]
        g = self.config.guardrails
        return "\n".join(
            [
                f"# Automated Self-Heal Ticket: {ticket.ticket_id}",
                "",
                "You are operating inside an **isolated git worktree** on a dedicated branch.",
                "Do NOT modify the main workspace and do NOT run `git push`.",
                "",
                "## Failure Context",
                f"- **Ticket ID**: `{ticket.ticket_id}`",
                f"- **Fingerprint**: `{ticket.fingerprint}`",
                f"- **Category**: `{triage.category.value}` (confidence {triage.confidence:.2f})",
                f"- **Check**: `{failed_result.check_id}` — {failed_result.name}",
                f"- **Branch**: `{ticket.branch_name}`",
                f"- **Likely Files**: {files_hint}",
                f"- **Triage Note**: {triage.reason}",
                "",
                "## Redacted Failure Output",
                "```text",
                excerpt or "(no output captured)",
                "```",
                "",
                "## Re-verification Checks",
                *(check_lines or ["- (none)"]),
                "",
                "## Guardrails (Strictly Enforced)",
                f"1. Modify at most **{g.max_files} files** and **{g.max_changed_lines} changed lines**.",
                "2. Never touch `.env`, CI pipelines, deployment manifests, or credential files.",
                "3. Never weaken or delete test assertions to force green builds.",
                "",
            ]
        )

    def run_verify(
        self,
        checks: Optional[Sequence[CheckSpec]] = None,
        *,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> EvidenceBundle:
        """Stages 1 & 2: Execute checks and archive an immutable, redacted EvidenceBundle."""
        specs = tuple(checks) if checks is not None else self.config.checks
        results = self.verifier.run_all(specs, self.repo_root)
        meta = {"project_name": self.config.project_name, **(metadata or {})}
        return self.evidence_store.archive(results, workspace=self.repo_root, metadata=meta)

    def run_heal_cycle(
        self,
        checks: Optional[Sequence[CheckSpec]] = None,
        *,
        max_dispatches: int = 3,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> CycleReport:
        """Execute all 6 stages end-to-end: Verify -> Archive -> Triage -> Breaker -> Worktree Heal -> Re-verify."""
        specs = tuple(checks) if checks is not None else self.config.checks
        spec_by_id = {s.id: s for s in specs}

        # Stages 1 & 2: Verify + Archive Evidence
        bundle = self.run_verify(specs, metadata=metadata)
        failed_results = bundle.failed_results
        if not failed_results:
            return CycleReport(
                bundle=bundle,
                outcomes=(),
                summary=f"Run {bundle.run_id} passed ({bundle.passed_checks}/{bundle.total_checks} checks); no healing required.",
            )

        outcomes: List[TicketOutcome] = []
        dispatches_used = 0

        for failed in failed_results:
            # Stage 3: Triage & deterministic fingerprinting
            triage = self.triage_engine.triage(failed, history_provider=self.ledger)
            fp = triage.fingerprint.digest
            ticket, _ = self.ledger.create_or_update_ticket(
                fingerprint=fp,
                check_id=failed.check_id,
                title=f"[{failed.check_id}] {failed.name}",
                category=triage.category,
                evidence_run_id=bundle.run_id,
                triage_reason=triage.reason,
            )

            # If an existing ticket is already pending human review and failed again, escalate!
            if ticket.status == TicketStatus.PENDING_REVIEW:
                decision_brief = (
                    f"Human Decision Required [recurrence_while_pending_review] | Ticket: {ticket.title}\n"
                    f"- Fingerprint {fp} failed again in {bundle.run_id} while awaiting review.\n"
                    f"- Inspect the isolated branch `{ticket.branch_name}` before merging."
                )
                ticket = self.ledger.transition_ticket(
                    ticket.ticket_id,
                    TicketStatus.NEEDS_DECISION,
                    summary=decision_brief,
                    updates={"decision_summary": decision_brief},
                )
                breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
                outcomes.append(
                    TicketOutcome(
                        ticket=ticket,
                        triage=triage,
                        breaker_state=breaker,
                        action_taken="needs_decision",
                    )
                )
                continue

            # If already escalated or circuit-broken, do not burn more tokens.
            if ticket.status in (TicketStatus.CIRCUIT_BROKEN, TicketStatus.NEEDS_DECISION):
                breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
                action = "circuit_broken" if ticket.status == TicketStatus.CIRCUIT_BROKEN else "needs_decision"
                outcomes.append(
                    TicketOutcome(
                        ticket=ticket,
                        triage=triage,
                        breaker_state=breaker,
                        action_taken=action,
                    )
                )
                continue

            # Non-auto-heal triage routing (design escalation vs transient flaky environment)
            if not triage.should_auto_heal:
                breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
                if triage.recommended_action == "escalate_human":
                    brief = (
                        f"Human Decision Required [triage:{triage.category.value}] | Ticket: {ticket.title}\n"
                        f"- Fingerprint: {fp}\n"
                        f"- Reason: {triage.reason}\n"
                        f"- Evidence Run: {bundle.run_id}"
                    )
                    ticket = self.ledger.transition_ticket(
                        ticket.ticket_id,
                        TicketStatus.NEEDS_DECISION,
                        summary=triage.reason,
                        updates={"decision_summary": brief, "last_error": triage.reason},
                    )
                    outcomes.append(
                        TicketOutcome(
                            ticket=ticket,
                            triage=triage,
                            breaker_state=breaker,
                            action_taken="needs_decision",
                        )
                    )
                else:
                    outcomes.append(
                        TicketOutcome(
                            ticket=ticket,
                            triage=triage,
                            breaker_state=breaker,
                            action_taken="retry_deferred",
                        )
                    )
                continue

            # Stage 4: Circuit Breaker Gate
            breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
            if breaker.is_open:
                if breaker.trip_layer == "cooldown":
                    outcomes.append(
                        TicketOutcome(
                            ticket=ticket,
                            triage=triage,
                            breaker_state=breaker,
                            action_taken="cooldown_skipped",
                        )
                    )
                else:
                    ticket = self.ledger.trip_circuit_breaker(ticket.ticket_id, breaker)
                    outcomes.append(
                        TicketOutcome(
                            ticket=ticket,
                            triage=triage,
                            breaker_state=breaker,
                            action_taken="circuit_broken",
                        )
                    )
                continue

            if dispatches_used >= max_dispatches:
                outcomes.append(
                    TicketOutcome(
                        ticket=ticket,
                        triage=triage,
                        breaker_state=breaker,
                        action_taken="retry_deferred",
                    )
                )
                continue

            # Stage 5: Create Isolated Git Worktree & Dispatch AgentAdapter
            wt_handle = self.worktree_isolator.create(
                ticket.ticket_id,
                branch_name=ticket.branch_name,
                base_ref=self.config.base_ref,
            )
            ticket = self.ledger.transition_ticket(
                ticket.ticket_id,
                TicketStatus.RUNNING,
                actor=self.adapter.name,
                summary=f"Isolated worktree prepared on branch {wt_handle.branch_name}; dispatching {self.adapter.name}.",
                updates={
                    "branch_name": wt_handle.branch_name,
                    "base_ref": wt_handle.base_sha or wt_handle.base_ref,
                    "worktree_path": str(wt_handle.worktree_path),
                },
            )
            ticket = self.ledger.record_dispatch(
                ticket.ticket_id,
                adapter_name=self.adapter.name,
                worktree_path=str(wt_handle.worktree_path),
                base_ref=wt_handle.base_sha or wt_handle.base_ref,
                summary=f"Dispatched attempt #{ticket.attempts + 1} via {self.adapter.name}",
            )
            dispatches_used += 1

            target_spec = spec_by_id.get(failed.check_id)
            reverify_specs = (target_spec,) if target_spec is not None else specs
            prompt = self.render_prompt(ticket, triage, failed, reverify_specs)
            ctx = AdapterContext(
                ticket=ticket,
                triage=triage,
                worktree_path=wt_handle.worktree_path,
                prompt=prompt,
                verify_checks=reverify_specs,
                guardrails=self.config.guardrails,
                attempt_number=ticket.attempts,
            )
            dispatch_res = self.adapter.dispatch(ctx)

            # Stage 6: Re-verify in Isolated Worktree + Enforce Guardrails + Update Ledger
            ticket = self.ledger.transition_ticket(
                ticket.ticket_id,
                TicketStatus.VERIFYING,
                actor="verifier",
                summary=f"Re-verifying {len(reverify_specs)} check(s) in isolated worktree.",
                updates={"adapter_session_id": dispatch_res.session_id or ticket.adapter_session_id},
            )

            reverify_results = self.verifier.run_all(reverify_specs, wt_handle.worktree_path)
            reverify_ok = all(r.passed for r in reverify_results)
            diff_stats = self.worktree_isolator.inspect_diff(
                wt_handle.worktree_path,
                base_ref=wt_handle.base_sha or None,
            )

            if reverify_ok and diff_stats.guardrail_passed:
                fix_commit = ""
                if self.config.commit_verified_fix and diff_stats.file_count > 0:
                    commit_msg = f"fix({failed.check_id}): autofix {ticket.ticket_id}"
                    fix_commit = self.worktree_isolator.commit_changes(
                        wt_handle.worktree_path,
                        commit_msg,
                        files=diff_stats.files,
                    )
                    # Recompute diff against base_sha so unified diff stays preserved after commit.
                    diff_stats = self.worktree_isolator.inspect_diff(
                        wt_handle.worktree_path,
                        base_ref=wt_handle.base_sha or None,
                    )
                fix_summary = (
                    dispatch_res.summary
                    or f"Verified patch across {diff_stats.file_count} file(s) on {wt_handle.branch_name}."
                )
                reverify_summary = (
                    f"Re-verification passed ({len(reverify_results)}/{len(reverify_results)}) "
                    f"on branch {wt_handle.branch_name}; +{diff_stats.lines_added}/-{diff_stats.lines_removed} lines."
                )
                ticket = self.ledger.record_reverify(
                    ticket.ticket_id,
                    passed=True,
                    summary=reverify_summary,
                    diff_stats=diff_stats,
                    fix_commit=fix_commit,
                    fix_summary=fix_summary,
                    last_error="",
                )
                ticket = self.ledger.transition_ticket(
                    ticket.ticket_id,
                    TicketStatus.PENDING_REVIEW,
                    actor="verifier",
                    summary=reverify_summary,
                )
                if not self.config.keep_worktree_for_review:
                    self.worktree_isolator.cleanup(wt_handle.worktree_path, delete_branch=False)
                post_breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
                outcomes.append(
                    TicketOutcome(
                        ticket=ticket,
                        triage=triage,
                        breaker_state=post_breaker,
                        action_taken="healed_pending_review",
                        dispatch_result=dispatch_res,
                        reverify_results=reverify_results,
                    )
                )
                continue

            # Failure path: guardrail violation OR re-verification still red
            if not diff_stats.guardrail_passed:
                err_msg = "Guardrail violation: " + "; ".join(diff_stats.violations)
                ticket = self.ledger.record_reverify(
                    ticket.ticket_id,
                    passed=False,
                    summary=err_msg,
                    diff_stats=diff_stats,
                    last_error=err_msg,
                )
                brief = (
                    f"Human Decision Required [guardrail_violation] | Ticket: {ticket.title}\n"
                    f"- Violations: {'; '.join(diff_stats.violations)}\n"
                    f"- Branch: {wt_handle.branch_name} (uncommitted)"
                )
                ticket = self.ledger.transition_ticket(
                    ticket.ticket_id,
                    TicketStatus.NEEDS_DECISION,
                    actor="guardrails",
                    summary=err_msg,
                    updates={"decision_summary": brief},
                )
                post_breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
                outcomes.append(
                    TicketOutcome(
                        ticket=ticket,
                        triage=triage,
                        breaker_state=post_breaker,
                        action_taken="needs_decision",
                        dispatch_result=dispatch_res,
                        reverify_results=reverify_results,
                    )
                )
                continue

            fail_summaries = [r.summary for r in reverify_results if r.failed]
            err_msg = "; ".join(fail_summaries) or dispatch_res.summary or "Re-verification failed in worktree."
            ticket = self.ledger.record_reverify(
                ticket.ticket_id,
                passed=False,
                summary=f"Re-verification failed: {err_msg}",
                diff_stats=diff_stats,
                last_error=err_msg,
            )

            # Check if this failed attempt just exhausted the circuit breaker threshold.
            post_breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
            if post_breaker.is_open and post_breaker.trip_layer != "cooldown":
                ticket = self.ledger.trip_circuit_breaker(ticket.ticket_id, post_breaker)
                action_taken = "circuit_broken"
            else:
                ticket = self.ledger.transition_ticket(
                    ticket.ticket_id,
                    TicketStatus.QUEUED,
                    actor="verifier",
                    summary=f"Attempt #{ticket.attempts} failed re-verification; re-queued within attempt budget.",
                )
                action_taken = "dispatch_failed"

            outcomes.append(
                TicketOutcome(
                    ticket=ticket,
                    triage=triage,
                    breaker_state=post_breaker,
                    action_taken=action_taken,
                    dispatch_result=dispatch_res,
                    reverify_results=reverify_results,
                )
            )

        summary_bits = [f"{o.ticket.ticket_id}:{o.action_taken}" for o in outcomes]
        return CycleReport(
            bundle=bundle,
            outcomes=tuple(outcomes),
            summary=f"Run {bundle.run_id} failed ({bundle.failed_checks} check(s)) -> " + ", ".join(summary_bits),
        )

    def approve_ticket(self, ticket_id: str, note: str = "", actor: str = "human") -> HealTicket:
        """Approve a verified ticket (pending_review -> resolved)."""
        return self.ledger.transition_ticket(
            ticket_id,
            TicketStatus.RESOLVED,
            actor=actor,
            summary=note or "Human reviewer approved isolated fix.",
            updates={"reviewer_note": note or "Approved"},
        )

    def reject_ticket(self, ticket_id: str, note: str = "", actor: str = "human") -> HealTicket:
        """Reject a proposed fix and route to needs_decision for manual guidance."""
        return self.ledger.transition_ticket(
            ticket_id,
            TicketStatus.NEEDS_DECISION,
            actor=actor,
            summary=note or "Human reviewer rejected automated patch.",
            updates={
                "reviewer_note": note or "Rejected",
                "decision_summary": note or "Patch rejected during review; manual intervention required.",
            },
        )

    def escalate_ticket(self, ticket_id: str, reason: str = "", actor: str = "human") -> HealTicket:
        """Escalate any active or circuit-broken ticket to needs_decision."""
        text = reason or "Escalated for architectural / human review."
        return self.ledger.transition_ticket(
            ticket_id,
            TicketStatus.NEEDS_DECISION,
            actor=actor,
            summary=text,
            updates={"decision_summary": text, "reviewer_note": text},
        )

    def reset_circuit_breaker(
        self,
        *,
        fingerprint: str = "",
        reset_global: bool = False,
        note: str = "",
        actor: str = "human",
    ) -> Dict[str, Any]:
        ev = self.ledger.reset_circuit_breaker(
            fingerprint=fingerprint,
            reset_global=reset_global,
            reset_all_fingerprints=not bool(fingerprint),
            actor=actor,
            note=note,
        )
        return {
            "event": ev.to_dict(),
            "breaker": self.ledger.evaluate_circuit_breaker(fingerprint).to_dict(),
        }
