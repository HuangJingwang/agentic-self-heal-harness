"""6-stage closed-loop HarnessOrchestrator.

Pipeline:
  1. Verify           -> execute pluggable checkers against target workspace
  2. Archive Evidence -> persist immutable, redacted EvidenceBundle on disk
  3. Triage           -> normalize failure fingerprint, classify root cause, check recurrence history
  4. Circuit Breaker  -> atomically enforce per-fingerprint attempts, cooldown, global budget & recurrence gates
  5. Isolate & Heal   -> create isolated git worktree (`autofix/<ticket_id>`) & dispatch AgentAdapter
  6. Re-verify & Log  -> re-run checks in worktree (requiring real diff + required regression checks),
                         enforce blast-radius guardrails, commit & update ledger safely
"""

from __future__ import annotations

from dataclasses import dataclass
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
from self_heal_harness.redactor import SecretRedactor
from self_heal_harness.triage import TriageEngine
from self_heal_harness.verifier import VerificationRunner
from self_heal_harness.worktree import WorktreeHandle, WorktreeIsolator


class DirtyWorkspaceError(RuntimeError):
    """Raised when `run_heal_cycle` is invoked on a dirty main workspace without `allow_dirty=True`."""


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
    warnings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bundle": self.bundle.to_dict(),
            "outcomes": [o.to_dict() for o in self.outcomes],
            "summary": self.summary,
            "warnings": list(self.warnings),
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
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.config = config
        self.repo_root = Path(repo_root).resolve()

        resolved_state = Path(state_dir) if state_dir is not None else (self.repo_root / config.state_dir)
        self.state_dir = resolved_state.resolve()

        raw_wt = Path(config.worktree_dir)
        resolved_wt = raw_wt if raw_wt.is_absolute() else (self.repo_root / raw_wt)
        self.worktree_dir = resolved_wt.resolve()

        self.verifier = verifier or VerificationRunner()
        self.evidence_store = evidence_store or EvidenceStore(self.state_dir, redactor=redactor)
        self.redactor = redactor or self.evidence_store.redactor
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
            bootstrap=config.worktree_bootstrap,
        )
        self.adapter = adapter or create_adapter(config.adapter, config.adapter_config)

    def render_prompt(
        self,
        ticket: HealTicket,
        triage: TriageDecision,
        failed_result: CheckResult,
        checks: Sequence[CheckSpec],
        *,
        worktree_path: Optional[Union[str, Path]] = None,
    ) -> str:
        """Render a concise, bounded self-healing brief for any AgentAdapter."""
        check_lines = [f"- `{c.id}` ({c.kind}): {c.name}" for c in checks]
        files_hint = ", ".join(triage.affected_files) if triage.affected_files else "(determine from failing check)"
        excerpt = self.redactor.redact_text(
            (failed_result.stderr or failed_result.stdout or failed_result.summary)[:2400]
        )
        wt_display = str(Path(worktree_path).resolve()) if worktree_path else (ticket.worktree_path or "(isolated worktree)")
        g = self.config.guardrails
        prior_lines: List[str] = []
        if ticket.attempts > 1 and (ticket.last_error or ticket.reverify_summary or ticket.fix_summary):
            prior_lines = [
                "",
                f"## Prior Attempt Critique (Attempt #{ticket.attempts - 1} Failed — Do Not Repeat)",
                *(
                    [f"- **Previous Fix Summary**: {self.redactor.redact_text(ticket.fix_summary[:400])}"]
                    if ticket.fix_summary
                    else []
                ),
                *(
                    [f"- **Previous Re-verify Outcome**: {self.redactor.redact_text(ticket.reverify_summary[:400])}"]
                    if ticket.reverify_summary
                    else []
                ),
                *(
                    [f"- **Last Error / Guardrail Feedback**: {self.redactor.redact_text(ticket.last_error[:600])}"]
                    if ticket.last_error
                    else []
                ),
                "- Diagnose why the previous hypothesis failed before editing; do NOT re-apply the same patch.",
            ]
        return "\n".join(
            [
                f"# Automated Self-Heal Ticket: {ticket.ticket_id}",
                "",
                "You are operating inside an **isolated git worktree** on a dedicated branch.",
                f"Working Directory (Isolated Worktree): {wt_display}",
                "Apply ALL edits strictly inside this isolated worktree path. Do NOT modify the main workspace and do NOT run `git push`.",
                "",
                "## Failure Context",
                f"- **Ticket ID**: `{ticket.ticket_id}`",
                f"- **Fingerprint**: `{ticket.fingerprint}`",
                f"- **Category**: `{triage.category.value}` (confidence {triage.confidence:.2f})",
                f"- **Check**: `{failed_result.check_id}` — {failed_result.name}",
                f"- **Branch**: `{ticket.branch_name}`",
                f"- **Working Directory (Isolated Worktree)**: `{wt_display}`",
                f"- **Likely Files**: {files_hint}",
                f"- **Triage Note**: {triage.reason}",
                *prior_lines,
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
                "3. Never weaken, skip (`@unittest.skip`/`xfail`), or delete test assertions to force green builds.",
                "",
            ]
        )

    def _redact_dispatch_result(self, result: DispatchResult) -> DispatchResult:
        return DispatchResult(
            adapter_name=result.adapter_name,
            ok=result.ok,
            summary=self.redactor.redact_text(result.summary),
            session_id=result.session_id,
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            stdout=self.redactor.redact_text(result.stdout),
            stderr=self.redactor.redact_text(result.stderr),
            modified_files=result.modified_files,
            metadata=self.redactor.redact_value(result.metadata),
        )

    def _check_main_workspace_dirty(self, *, allow_dirty: Optional[bool] = None) -> List[str]:
        """Inspect main git workspace before healing to prevent empty-diff false passes."""
        effective_allow_dirty = self.config.allow_dirty if allow_dirty is None else bool(allow_dirty)
        dirty_files = self.worktree_isolator.get_dirty_files(
            ignore_paths=(self.state_dir, self.worktree_dir)
        )
        if not dirty_files:
            return []
        sample = ", ".join(dirty_files[:5])
        more = f" (+{len(dirty_files) - 5} more)" if len(dirty_files) > 5 else ""
        if not effective_allow_dirty:
            raise DirtyWorkspaceError(
                f"Main repository has uncommitted changes ({sample}{more}). "
                "Isolated worktrees branch from git HEAD and will not include uncommitted edits. "
                "Commit or stash your changes first, or configure `allow_dirty: true`."
            )
        return [
            f"Warning: main workspace has {len(dirty_files)} uncommitted file(s) ({sample}{more}); "
            "isolated worktrees branch from HEAD and exclude uncommitted main-tree edits."
        ]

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

    def _triage_and_route(
        self,
        failed: CheckResult,
        bundle: EvidenceBundle,
    ) -> Tuple[HealTicket, TriageDecision, Optional[TicketOutcome]]:
        """Stage 3: Deterministic triage, ledger ticket creation, and early non-dispatch routing."""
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
            return ticket, triage, TicketOutcome(
                ticket=ticket,
                triage=triage,
                breaker_state=breaker,
                action_taken="needs_decision",
            )

        # If already escalated or circuit-broken, do not burn more tokens.
        if ticket.status in (TicketStatus.CIRCUIT_BROKEN, TicketStatus.NEEDS_DECISION):
            breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
            action = "circuit_broken" if ticket.status == TicketStatus.CIRCUIT_BROKEN else "needs_decision"
            return ticket, triage, TicketOutcome(
                ticket=ticket,
                triage=triage,
                breaker_state=breaker,
                action_taken=action,
            )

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
                return ticket, triage, TicketOutcome(
                    ticket=ticket,
                    triage=triage,
                    breaker_state=breaker,
                    action_taken="needs_decision",
                )
            return ticket, triage, TicketOutcome(
                ticket=ticket,
                triage=triage,
                breaker_state=breaker,
                action_taken="retry_deferred",
            )

        return ticket, triage, None

    def _acquire_breaker_and_slot(
        self,
        ticket: HealTicket,
        triage: TriageDecision,
        *,
        dispatches_used: int,
        max_dispatches: int,
    ) -> Tuple[Optional[HealTicket], CircuitBreakerState, Optional[TicketOutcome]]:
        """Stage 4: Atomically evaluate circuit breaker and reserve a dispatch slot."""
        fp = triage.fingerprint.digest
        if dispatches_used >= max_dispatches:
            breaker = self.ledger.evaluate_circuit_breaker(fp, ticket_title=ticket.title)
            return None, breaker, TicketOutcome(
                ticket=ticket,
                triage=triage,
                breaker_state=breaker,
                action_taken="retry_deferred",
            )

        acquired, breaker, updated_ticket = self.ledger.try_acquire_dispatch(
            ticket.ticket_id,
            adapter_name=self.adapter.name,
            branch_name=ticket.branch_name,
            summary=f"Circuit closed; reserved attempt slot via {self.adapter.name}.",
        )
        if not acquired:
            action = "cooldown_skipped" if breaker.trip_layer == "cooldown" else "circuit_broken"
            return None, breaker, TicketOutcome(
                ticket=updated_ticket,
                triage=triage,
                breaker_state=breaker,
                action_taken=action,
            )
        return updated_ticket, breaker, None

    def _rollback_on_stage_exception(
        self,
        ticket_id: str,
        triage: TriageDecision,
        exc: Exception,
        *,
        dispatch_result: Optional[DispatchResult] = None,
    ) -> TicketOutcome:
        """Guarantee that exceptions during Stage 5-6 never strand a ticket in RUNNING/VERIFYING."""
        err_msg = self.redactor.redact_text(f"Stage execution error ({type(exc).__name__}): {exc}")
        current = self.ledger.get_ticket(ticket_id)
        fp = triage.fingerprint.digest
        post_breaker = self.ledger.evaluate_circuit_breaker(
            fp,
            ticket_title=current.title if current else ticket_id,
        )

        if current is not None and current.status in (TicketStatus.RUNNING, TicketStatus.VERIFYING):
            if post_breaker.is_open and post_breaker.trip_layer != "cooldown":
                updated = self.ledger.trip_circuit_breaker(ticket_id, post_breaker)
                action_taken = "circuit_broken"
            else:
                updated = self.ledger.transition_ticket(
                    ticket_id,
                    TicketStatus.QUEUED,
                    actor="orchestrator",
                    summary=f"Rolled back after runtime error: {err_msg}",
                    updates={"last_error": err_msg},
                )
                action_taken = "dispatch_failed"
        elif current is not None:
            updated = self.ledger.update_ticket_metadata(ticket_id, last_error=err_msg)
            action_taken = "circuit_broken" if updated.status == TicketStatus.CIRCUIT_BROKEN else "dispatch_failed"
        else:  # pragma: no cover - defensive
            raise exc

        return TicketOutcome(
            ticket=updated,
            triage=triage,
            breaker_state=post_breaker,
            action_taken=action_taken,
            dispatch_result=dispatch_result,
        )

    def _execute_isolated_heal_and_reverify(
        self,
        ticket: HealTicket,
        triage: TriageDecision,
        failed: CheckResult,
        specs: Tuple[CheckSpec, ...],
        spec_by_id: Dict[str, CheckSpec],
    ) -> TicketOutcome:
        """Stages 5 & 6: Provision worktree, dispatch adapter, re-verify + regression checks, enforce guardrails."""
        fp = triage.fingerprint.digest
        dispatch_res: Optional[DispatchResult] = None

        try:
            # Stage 5: Create/reuse isolated git worktree & persist initial base_sha
            wt_handle: WorktreeHandle = self.worktree_isolator.create(
                ticket.ticket_id,
                branch_name=ticket.branch_name,
                base_ref=self.config.base_ref,
                base_sha=ticket.base_sha or None,
            )
            effective_base_sha = ticket.base_sha or wt_handle.base_sha
            ticket = self.ledger.update_ticket_metadata(
                ticket.ticket_id,
                branch_name=wt_handle.branch_name,
                base_ref=effective_base_sha or wt_handle.base_ref,
                base_sha=effective_base_sha,
                worktree_path=str(wt_handle.worktree_path),
            )

            target_spec = spec_by_id.get(failed.check_id)
            target_specs = (target_spec,) if target_spec is not None else specs
            prompt = self.render_prompt(
                ticket,
                triage,
                failed,
                target_specs,
                worktree_path=wt_handle.worktree_path,
            )
            ctx = AdapterContext(
                ticket=ticket,
                triage=triage,
                worktree_path=wt_handle.worktree_path,
                prompt=prompt,
                verify_checks=target_specs,
                guardrails=self.config.guardrails,
                attempt_number=ticket.attempts,
            )
            raw_dispatch = self.adapter.dispatch(ctx)
            dispatch_res = self._redact_dispatch_result(raw_dispatch)

            # Stage 6: Re-verify in isolated worktree + guardrails + regression checks
            ticket = self.ledger.transition_ticket(
                ticket.ticket_id,
                TicketStatus.VERIFYING,
                actor="verifier",
                summary=f"Re-verifying {len(target_specs)} target check(s) in isolated worktree.",
                updates={"adapter_session_id": dispatch_res.session_id or ticket.adapter_session_id},
            )

            target_results = self.verifier.run_all(target_specs, wt_handle.worktree_path)
            target_ok = all(r.passed for r in target_results)
            diff_stats = self.worktree_isolator.inspect_diff(
                wt_handle.worktree_path,
                base_ref=effective_base_sha or None,
            )

            reverify_results = target_results
            empty_diff_failure = False
            if target_ok and diff_stats.file_count == 0:
                empty_diff_failure = True
                reverify_ok = False
            elif target_ok and self.config.reverify_all_required:
                extra_required = tuple(
                    s for s in specs if s.required and s.id != failed.check_id
                )
                if extra_required:
                    reg_results = self.verifier.run_all(extra_required, wt_handle.worktree_path)
                    reverify_results = target_results + reg_results
                reverify_ok = all(r.passed for r in reverify_results) and diff_stats.file_count > 0
            else:
                reverify_ok = target_ok and diff_stats.file_count > 0

            if reverify_ok and diff_stats.guardrail_passed:
                fix_commit = ""
                if self.config.commit_verified_fix and diff_stats.file_count > 0:
                    commit_msg = f"fix({failed.check_id}): autofix {ticket.ticket_id}"
                    fix_commit = self.worktree_isolator.commit_changes(
                        wt_handle.worktree_path,
                        commit_msg,
                        files=diff_stats.files,
                    )
                    # Recompute diff against initial base_sha so unified diff stays preserved after commit.
                    diff_stats = self.worktree_isolator.inspect_diff(
                        wt_handle.worktree_path,
                        base_ref=effective_base_sha or None,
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
                return TicketOutcome(
                    ticket=ticket,
                    triage=triage,
                    breaker_state=post_breaker,
                    action_taken="healed_pending_review",
                    dispatch_result=dispatch_res,
                    reverify_results=reverify_results,
                )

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
                return TicketOutcome(
                    ticket=ticket,
                    triage=triage,
                    breaker_state=post_breaker,
                    action_taken="needs_decision",
                    dispatch_result=dispatch_res,
                    reverify_results=reverify_results,
                )

            if empty_diff_failure:
                err_msg = (
                    "Re-verification passed with 0 changed files in isolated worktree "
                    "(suspected flaky check or uncommitted main-tree edits); refusing empty patch."
                )
            else:
                fail_summaries = [r.summary for r in reverify_results if r.failed]
                err_msg = (
                    "; ".join(fail_summaries)
                    or dispatch_res.summary
                    or "Re-verification failed in worktree."
                )
            err_msg = self.redactor.redact_text(err_msg)
            ticket = self.ledger.record_reverify(
                ticket.ticket_id,
                passed=False,
                summary=f"Re-verification failed: {err_msg}",
                diff_stats=diff_stats,
                last_error=err_msg,
            )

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

            return TicketOutcome(
                ticket=ticket,
                triage=triage,
                breaker_state=post_breaker,
                action_taken=action_taken,
                dispatch_result=dispatch_res,
                reverify_results=reverify_results,
            )
        except Exception as exc:
            return self._rollback_on_stage_exception(
                ticket.ticket_id,
                triage,
                exc,
                dispatch_result=dispatch_res,
            )

    def run_heal_cycle(
        self,
        checks: Optional[Sequence[CheckSpec]] = None,
        *,
        max_dispatches: int = 3,
        allow_dirty: Optional[bool] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> CycleReport:
        """Execute all 6 stages end-to-end: Verify -> Archive -> Triage -> Breaker -> Worktree Heal -> Re-verify."""
        specs = tuple(checks) if checks is not None else self.config.checks
        spec_by_id = {s.id: s for s in specs}

        # Guard against dirty main checkout before spawning worktrees from HEAD.
        warnings = self._check_main_workspace_dirty(allow_dirty=allow_dirty)

        # Stages 1 & 2: Verify + Archive Evidence
        run_meta = dict(metadata or {})
        if warnings:
            run_meta["workspace_warnings"] = warnings
        bundle = self.run_verify(specs, metadata=run_meta)
        failed_results = bundle.failed_results
        if not failed_results:
            warn_suffix = f" ({warnings[0]})" if warnings else ""
            return CycleReport(
                bundle=bundle,
                outcomes=(),
                summary=(
                    f"Run {bundle.run_id} passed ({bundle.passed_checks}/{bundle.total_checks} checks); "
                    f"no healing required.{warn_suffix}"
                ),
                warnings=tuple(warnings),
            )

        outcomes: List[TicketOutcome] = []
        dispatches_used = 0

        for failed in failed_results:
            ticket, triage, early_outcome = self._triage_and_route(failed, bundle)
            if early_outcome is not None:
                outcomes.append(early_outcome)
                continue

            running_ticket, _, gate_outcome = self._acquire_breaker_and_slot(
                ticket,
                triage,
                dispatches_used=dispatches_used,
                max_dispatches=max_dispatches,
            )
            if gate_outcome is not None or running_ticket is None:
                assert gate_outcome is not None
                outcomes.append(gate_outcome)
                continue

            dispatches_used += 1
            outcome = self._execute_isolated_heal_and_reverify(
                running_ticket,
                triage,
                failed,
                specs,
                spec_by_id,
            )
            outcomes.append(outcome)

        summary_bits = [f"{o.ticket.ticket_id}:{o.action_taken}" for o in outcomes]
        return CycleReport(
            bundle=bundle,
            outcomes=tuple(outcomes),
            summary=f"Run {bundle.run_id} failed ({bundle.failed_checks} check(s)) -> " + ", ".join(summary_bits),
            warnings=tuple(warnings),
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
