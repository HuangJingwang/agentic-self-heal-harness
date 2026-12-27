"""Immutable core domain contracts for Agentic Self-Heal Harness.

All records are frozen dataclasses with deterministic JSON serialization
and deserialization helpers, requiring only the Python standard library.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import shlex
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple


class CheckStatus(str, Enum):
    """Outcome of a single verification check."""

    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"
    ERROR = "error"


class FailureCategory(str, Enum):
    """Deterministic root-cause classification emitted by the TriageEngine."""

    CODE_BUG = "code_bug"
    CONTRACT_DRIFT = "contract_drift"
    FLAKY_ENV = "flaky_env"
    CONFIG_ERROR = "config_error"
    DESIGN_ESCALATION = "design_escalation"


class TicketStatus(str, Enum):
    """Strict finite-state-machine states for a self-healing ticket."""

    QUEUED = "queued"
    RUNNING = "running"
    VERIFYING = "verifying"
    PENDING_REVIEW = "pending_review"
    RESOLVED = "resolved"
    NEEDS_DECISION = "needs_decision"
    CIRCUIT_BROKEN = "circuit_broken"


def _freeze_mapping(data: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not data:
        return {}
    return {str(k): v for k, v in data.items()}


def _as_str_tuple(items: Optional[Iterable[Any]]) -> Tuple[str, ...]:
    if not items:
        return ()
    return tuple(str(item) for item in items if item is not None)


@dataclass(frozen=True)
class CheckSpec:
    """Declarative specification for a verification check."""

    id: str
    kind: str  # shell | http | contract | json_schema | log_pattern | custom
    name: str
    params: Dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float = 60.0
    required: bool = True
    tags: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "params": dict(self.params),
            "timeout_seconds": self.timeout_seconds,
            "required": self.required,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CheckSpec:
        return cls(
            id=str(raw["id"]),
            kind=str(raw.get("kind", "shell")),
            name=str(raw.get("name") or raw["id"]),
            params=_freeze_mapping(raw.get("params")),
            timeout_seconds=float(raw.get("timeout_seconds", 60.0)),
            required=bool(raw.get("required", True)),
            tags=_as_str_tuple(raw.get("tags")),
        )


@dataclass(frozen=True)
class CheckResult:
    """Immutable outcome produced by executing a CheckSpec."""

    check_id: str
    kind: str
    name: str
    status: CheckStatus
    duration_ms: float
    summary: str = ""
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    details: Dict[str, Any] = field(default_factory=dict)
    artifacts: Dict[str, str] = field(default_factory=dict)
    timestamp: str = ""

    @property
    def passed(self) -> bool:
        return self.status in (CheckStatus.PASS, CheckStatus.WARN, CheckStatus.SKIP)

    @property
    def failed(self) -> bool:
        return self.status in (CheckStatus.FAIL, CheckStatus.ERROR)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "check_id": self.check_id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status.value,
            "duration_ms": round(self.duration_ms, 2),
            "summary": self.summary,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "details": dict(self.details),
            "artifacts": dict(self.artifacts),
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CheckResult:
        return cls(
            check_id=str(raw["check_id"]),
            kind=str(raw.get("kind", "shell")),
            name=str(raw.get("name") or raw["check_id"]),
            status=CheckStatus(str(raw.get("status", "fail"))),
            duration_ms=float(raw.get("duration_ms", 0.0)),
            summary=str(raw.get("summary", "")),
            exit_code=raw.get("exit_code"),
            stdout=str(raw.get("stdout", "")),
            stderr=str(raw.get("stderr", "")),
            details=_freeze_mapping(raw.get("details")),
            artifacts={str(k): str(v) for k, v in (raw.get("artifacts") or {}).items()},
            timestamp=str(raw.get("timestamp", "")),
        )


@dataclass(frozen=True)
class EvidenceBundle:
    """Immutable archived snapshot of a verification run."""

    run_id: str
    created_at: str
    status: str  # passed | failed
    total_checks: int
    passed_checks: int
    failed_checks: int
    skipped_checks: int
    duration_ms: float
    checks: Tuple[CheckResult, ...]
    git_branch: str = ""
    git_sha: str = ""
    bundle_dir: str = ""
    content_digest: str = ""
    artifact_files: Tuple[str, ...] = ()
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def failed_results(self) -> Tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if c.failed)

    def to_manifest_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "self-heal-evidence/v1",
            "run_id": self.run_id,
            "created_at": self.created_at,
            "status": self.status,
            "total_checks": self.total_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "skipped_checks": self.skipped_checks,
            "duration_ms": round(self.duration_ms, 2),
            "git_branch": self.git_branch,
            "git_sha": self.git_sha,
            "content_digest": self.content_digest,
            "artifact_files": list(self.artifact_files),
            "metadata": dict(self.metadata),
        }

    def to_dict(self) -> Dict[str, Any]:
        data = self.to_manifest_dict()
        data["bundle_dir"] = self.bundle_dir
        data["checks"] = [c.to_dict() for c in self.checks]
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvidenceBundle:
        checks = tuple(CheckResult.from_dict(c) for c in (raw.get("checks") or ()))
        return cls(
            run_id=str(raw["run_id"]),
            created_at=str(raw.get("created_at", "")),
            status=str(raw.get("status", "failed")),
            total_checks=int(raw.get("total_checks", len(checks))),
            passed_checks=int(raw.get("passed_checks", 0)),
            failed_checks=int(raw.get("failed_checks", 0)),
            skipped_checks=int(raw.get("skipped_checks", 0)),
            duration_ms=float(raw.get("duration_ms", 0.0)),
            checks=checks,
            git_branch=str(raw.get("git_branch", "")),
            git_sha=str(raw.get("git_sha", "")),
            bundle_dir=str(raw.get("bundle_dir", "")),
            content_digest=str(raw.get("content_digest", "")),
            artifact_files=_as_str_tuple(raw.get("artifact_files")),
            metadata=_freeze_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class FailureFingerprint:
    """Stable normalized identifier for a failure across repeated runs."""

    digest: str
    check_id: str
    category: FailureCategory
    normalized_signature: str
    sample_excerpt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "digest": self.digest,
            "check_id": self.check_id,
            "category": self.category.value,
            "normalized_signature": self.normalized_signature,
            "sample_excerpt": self.sample_excerpt,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FailureFingerprint:
        return cls(
            digest=str(raw["digest"]),
            check_id=str(raw.get("check_id", "")),
            category=FailureCategory(str(raw.get("category", FailureCategory.CODE_BUG.value))),
            normalized_signature=str(raw.get("normalized_signature", "")),
            sample_excerpt=str(raw.get("sample_excerpt", "")),
        )


@dataclass(frozen=True)
class TriageDecision:
    """Attribution and routing recommendation emitted by TriageEngine."""

    fingerprint: FailureFingerprint
    category: FailureCategory
    confidence: float
    should_auto_heal: bool
    recommended_action: str  # auto_heal | retry_verify | escalate_human
    reason: str
    historical_occurrences: int = 0
    prior_resolved_count: int = 0
    affected_files: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fingerprint": self.fingerprint.to_dict(),
            "category": self.category.value,
            "confidence": round(self.confidence, 3),
            "should_auto_heal": self.should_auto_heal,
            "recommended_action": self.recommended_action,
            "reason": self.reason,
            "historical_occurrences": self.historical_occurrences,
            "prior_resolved_count": self.prior_resolved_count,
            "affected_files": list(self.affected_files),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TriageDecision:
        return cls(
            fingerprint=FailureFingerprint.from_dict(raw["fingerprint"]),
            category=FailureCategory(str(raw.get("category", FailureCategory.CODE_BUG.value))),
            confidence=float(raw.get("confidence", 0.5)),
            should_auto_heal=bool(raw.get("should_auto_heal", False)),
            recommended_action=str(raw.get("recommended_action", "escalate_human")),
            reason=str(raw.get("reason", "")),
            historical_occurrences=int(raw.get("historical_occurrences", 0)),
            prior_resolved_count=int(raw.get("prior_resolved_count", 0)),
            affected_files=_as_str_tuple(raw.get("affected_files")),
        )


@dataclass(frozen=True)
class GuardrailPolicy:
    """Blast-radius guardrails enforced inside isolated git worktrees."""

    max_files: int = 6
    max_changed_lines: int = 400
    max_net_assertion_removals: int = 2
    forbidden_path_patterns: Tuple[str, ...] = (
        r"(^|/)\.env(\.|$)",
        r"(^|/)k8s/",
        r"(^|/)helm/",
        r"(^|/)\.github/workflows/",
        r"(^|/)\.gitlab-ci\.yml$",
        r"(^|/)Jenkinsfile$",
        r"(^|/)secrets?/",
        r"(^|/)[^/]*secret[^/]*$",
        r"(^|/)credentials?\.[^/]+$",
        r"(^|/)(?:id_rsa|id_ed25519|keystore|\.npmrc|\.pypirc)(\.|$)",
        r"\.(?:pfx|p12|pem|key|jks)$",
        r"(^|/)scripts/deploy-",
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_files": self.max_files,
            "max_changed_lines": self.max_changed_lines,
            "max_net_assertion_removals": self.max_net_assertion_removals,
            "forbidden_path_patterns": list(self.forbidden_path_patterns),
        }

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> GuardrailPolicy:
        if not raw:
            return cls()
        defaults = cls()
        return cls(
            max_files=int(raw.get("max_files", defaults.max_files)),
            max_changed_lines=int(raw.get("max_changed_lines", defaults.max_changed_lines)),
            max_net_assertion_removals=int(
                raw.get("max_net_assertion_removals", defaults.max_net_assertion_removals)
            ),
            forbidden_path_patterns=_as_str_tuple(
                raw.get("forbidden_path_patterns", defaults.forbidden_path_patterns)
            ),
        )


@dataclass(frozen=True)
class DiffStats:
    """Structured diff & guardrail evaluation summary for an isolated worktree."""

    files: Tuple[str, ...] = ()
    lines_added: int = 0
    lines_removed: int = 0
    asserts_added: int = 0
    asserts_removed: int = 0
    guardrail_passed: bool = True
    violations: Tuple[str, ...] = ()
    unified_diff: str = ""
    diff_truncated: bool = False

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def total_changed_lines(self) -> int:
        return self.lines_added + self.lines_removed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "files": list(self.files),
            "file_count": self.file_count,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
            "total_changed_lines": self.total_changed_lines,
            "asserts_added": self.asserts_added,
            "asserts_removed": self.asserts_removed,
            "guardrail_passed": self.guardrail_passed,
            "violations": list(self.violations),
            "unified_diff": self.unified_diff,
            "diff_truncated": self.diff_truncated,
        }

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> DiffStats:
        if not raw:
            return cls()
        return cls(
            files=_as_str_tuple(raw.get("files")),
            lines_added=int(raw.get("lines_added", 0)),
            lines_removed=int(raw.get("lines_removed", 0)),
            asserts_added=int(raw.get("asserts_added", 0)),
            asserts_removed=int(raw.get("asserts_removed", 0)),
            guardrail_passed=bool(raw.get("guardrail_passed", True)),
            violations=_as_str_tuple(raw.get("violations")),
            unified_diff=str(raw.get("unified_diff", "")),
            diff_truncated=bool(raw.get("diff_truncated", False)),
        )


@dataclass(frozen=True)
class CircuitBreakerConfig:
    """Configuration thresholds for multi-layer loop prevention."""

    max_attempts_per_fingerprint: int = 2
    cooldown_seconds: float = 30.0
    max_total_dispatches: int = 10
    budget_window_seconds: float = 86400.0
    escalate_on_post_fix_recurrence: bool = True
    recurrence_escalation_threshold: int = 3

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_attempts_per_fingerprint": self.max_attempts_per_fingerprint,
            "cooldown_seconds": self.cooldown_seconds,
            "max_total_dispatches": self.max_total_dispatches,
            "budget_window_seconds": self.budget_window_seconds,
            "escalate_on_post_fix_recurrence": self.escalate_on_post_fix_recurrence,
            "recurrence_escalation_threshold": self.recurrence_escalation_threshold,
        }

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> CircuitBreakerConfig:
        if not raw:
            return cls()
        defaults = cls()
        return cls(
            max_attempts_per_fingerprint=int(
                raw.get("max_attempts_per_fingerprint", defaults.max_attempts_per_fingerprint)
            ),
            cooldown_seconds=float(raw.get("cooldown_seconds", defaults.cooldown_seconds)),
            max_total_dispatches=int(raw.get("max_total_dispatches", defaults.max_total_dispatches)),
            budget_window_seconds=float(
                raw.get("budget_window_seconds", defaults.budget_window_seconds)
            ),
            escalate_on_post_fix_recurrence=bool(
                raw.get("escalate_on_post_fix_recurrence", defaults.escalate_on_post_fix_recurrence)
            ),
            recurrence_escalation_threshold=int(
                raw.get("recurrence_escalation_threshold", defaults.recurrence_escalation_threshold)
            ),
        )


@dataclass(frozen=True)
class CircuitBreakerState:
    """Point-in-time evaluation of the circuit breaker for a fingerprint or global scope."""

    is_open: bool
    trip_layer: str = "none"  # none | fingerprint_attempts | cooldown | global_budget | post_fix_recurrence
    reason: str = ""
    fingerprint: str = ""
    attempts_for_fingerprint: int = 0
    max_attempts_per_fingerprint: int = 2
    cooldown_remaining_seconds: float = 0.0
    total_dispatches_in_window: int = 0
    max_total_dispatches: int = 10
    remaining_global_budget: int = 10
    decision_summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "is_open": self.is_open,
            "trip_layer": self.trip_layer,
            "reason": self.reason,
            "fingerprint": self.fingerprint,
            "attempts_for_fingerprint": self.attempts_for_fingerprint,
            "max_attempts_per_fingerprint": self.max_attempts_per_fingerprint,
            "cooldown_remaining_seconds": round(self.cooldown_remaining_seconds, 2),
            "total_dispatches_in_window": self.total_dispatches_in_window,
            "max_total_dispatches": self.max_total_dispatches,
            "remaining_global_budget": self.remaining_global_budget,
            "decision_summary": self.decision_summary,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CircuitBreakerState:
        return cls(
            is_open=bool(raw.get("is_open", False)),
            trip_layer=str(raw.get("trip_layer", "none")),
            reason=str(raw.get("reason", "")),
            fingerprint=str(raw.get("fingerprint", "")),
            attempts_for_fingerprint=int(raw.get("attempts_for_fingerprint", 0)),
            max_attempts_per_fingerprint=int(raw.get("max_attempts_per_fingerprint", 2)),
            cooldown_remaining_seconds=float(raw.get("cooldown_remaining_seconds", 0.0)),
            total_dispatches_in_window=int(raw.get("total_dispatches_in_window", 0)),
            max_total_dispatches=int(raw.get("max_total_dispatches", 10)),
            remaining_global_budget=int(raw.get("remaining_global_budget", 0)),
            decision_summary=str(raw.get("decision_summary", "")),
        )


@dataclass(frozen=True)
class DispatchResult:
    """Normalized response returned by any AgentAdapter invocation."""

    adapter_name: str
    ok: bool
    summary: str = ""
    session_id: str = ""
    exit_code: Optional[int] = None
    duration_ms: float = 0.0
    stdout: str = ""
    stderr: str = ""
    modified_files: Tuple[str, ...] = ()
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "adapter_name": self.adapter_name,
            "ok": self.ok,
            "summary": self.summary,
            "session_id": self.session_id,
            "exit_code": self.exit_code,
            "duration_ms": round(self.duration_ms, 2),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "modified_files": list(self.modified_files),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DispatchResult:
        return cls(
            adapter_name=str(raw.get("adapter_name", "")),
            ok=bool(raw.get("ok", False)),
            summary=str(raw.get("summary", "")),
            session_id=str(raw.get("session_id", "")),
            exit_code=raw.get("exit_code"),
            duration_ms=float(raw.get("duration_ms", 0.0)),
            stdout=str(raw.get("stdout", "")),
            stderr=str(raw.get("stderr", "")),
            modified_files=_as_str_tuple(raw.get("modified_files")),
            metadata=_freeze_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class HealTicket:
    """Immutable self-healing ticket managed by HealLedger and HarnessOrchestrator."""

    ticket_id: str
    fingerprint: str
    check_id: str
    title: str
    category: FailureCategory
    status: TicketStatus
    created_at: str
    updated_at: str
    evidence_run_ids: Tuple[str, ...] = ()
    attempts: int = 0
    occurrences: int = 1
    branch_name: str = ""
    base_ref: str = ""
    base_sha: str = ""
    worktree_path: str = ""
    fix_commit: str = ""
    adapter_name: str = ""
    adapter_session_id: str = ""
    reverify_passed: Optional[bool] = None
    reverify_summary: str = ""
    diff_stats: Optional[DiffStats] = None
    decision_summary: str = ""
    fix_summary: str = ""
    reviewer_note: str = ""
    last_error: str = ""
    triage_reason: str = ""

    def evolve(self, **changes: Any) -> HealTicket:
        return replace(self, **changes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "fingerprint": self.fingerprint,
            "check_id": self.check_id,
            "title": self.title,
            "category": self.category.value,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "evidence_run_ids": list(self.evidence_run_ids),
            "attempts": self.attempts,
            "occurrences": self.occurrences,
            "branch_name": self.branch_name,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "worktree_path": self.worktree_path,
            "fix_commit": self.fix_commit,
            "adapter_name": self.adapter_name,
            "adapter_session_id": self.adapter_session_id,
            "reverify_passed": self.reverify_passed,
            "reverify_summary": self.reverify_summary,
            "diff_stats": self.diff_stats.to_dict() if self.diff_stats else None,
            "decision_summary": self.decision_summary,
            "fix_summary": self.fix_summary,
            "reviewer_note": self.reviewer_note,
            "last_error": self.last_error,
            "triage_reason": self.triage_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HealTicket:
        diff_raw = raw.get("diff_stats")
        return cls(
            ticket_id=str(raw["ticket_id"]),
            fingerprint=str(raw.get("fingerprint", "")),
            check_id=str(raw.get("check_id", "")),
            title=str(raw.get("title", "")),
            category=FailureCategory(str(raw.get("category", FailureCategory.CODE_BUG.value))),
            status=TicketStatus(str(raw.get("status", TicketStatus.QUEUED.value))),
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
            evidence_run_ids=_as_str_tuple(raw.get("evidence_run_ids")),
            attempts=int(raw.get("attempts", 0)),
            occurrences=int(raw.get("occurrences", 1)),
            branch_name=str(raw.get("branch_name", "")),
            base_ref=str(raw.get("base_ref", "")),
            base_sha=str(raw.get("base_sha", "")),
            worktree_path=str(raw.get("worktree_path", "")),
            fix_commit=str(raw.get("fix_commit", "")),
            adapter_name=str(raw.get("adapter_name", "")),
            adapter_session_id=str(raw.get("adapter_session_id", "")),
            reverify_passed=raw.get("reverify_passed"),
            reverify_summary=str(raw.get("reverify_summary", "")),
            diff_stats=DiffStats.from_dict(diff_raw) if isinstance(diff_raw, Mapping) else None,
            decision_summary=str(raw.get("decision_summary", "")),
            fix_summary=str(raw.get("fix_summary", "")),
            reviewer_note=str(raw.get("reviewer_note", "")),
            last_error=str(raw.get("last_error", "")),
            triage_reason=str(raw.get("triage_reason", "")),
        )


@dataclass(frozen=True)
class LedgerEvent:
    """Append-only audit record stored in the ledger JSONL log."""

    event_id: str
    timestamp: str
    epoch_seconds: float
    event_type: str  # ticket_created | transition | dispatch | reverify | breaker_tripped | breaker_reset | review
    ticket_id: str = ""
    fingerprint: str = ""
    from_status: str = ""
    to_status: str = ""
    actor: str = "harness"
    summary: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "epoch_seconds": self.epoch_seconds,
            "event_type": self.event_type,
            "ticket_id": self.ticket_id,
            "fingerprint": self.fingerprint,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "actor": self.actor,
            "summary": self.summary,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LedgerEvent:
        return cls(
            event_id=str(raw["event_id"]),
            timestamp=str(raw.get("timestamp", "")),
            epoch_seconds=float(raw.get("epoch_seconds", 0.0)),
            event_type=str(raw.get("event_type", "")),
            ticket_id=str(raw.get("ticket_id", "")),
            fingerprint=str(raw.get("fingerprint", "")),
            from_status=str(raw.get("from_status", "")),
            to_status=str(raw.get("to_status", "")),
            actor=str(raw.get("actor", "harness")),
            summary=str(raw.get("summary", "")),
            payload=_freeze_mapping(raw.get("payload")),
        )


@dataclass(frozen=True)
class WorktreeBootstrapConfig:
    """Optional dependency symlinks and setup commands applied to provisioned worktrees."""

    symlink_paths: Tuple[str, ...] = ()
    setup_commands: Tuple[Tuple[str, ...], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symlink_paths": list(self.symlink_paths),
            "setup_commands": [list(cmd) for cmd in self.setup_commands],
        }

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> WorktreeBootstrapConfig:
        if not raw:
            return cls()
        raw_cmds = raw.get("setup_commands") or ()
        parsed_cmds = []
        for item in raw_cmds:
            if isinstance(item, str) and item.strip():
                parsed_cmds.append(tuple(shlex.split(item)))
            elif isinstance(item, (list, tuple)) and item:
                parsed_cmds.append(tuple(str(part) for part in item))
        return cls(
            symlink_paths=_as_str_tuple(raw.get("symlink_paths")),
            setup_commands=tuple(parsed_cmds),
        )


@dataclass(frozen=True)
class HarnessConfig:
    """Top-level configuration loaded from harness.yaml or harness.json."""

    project_name: str = "unnamed-service"
    state_dir: str = ".self-heal"
    worktree_dir: str = ".self-heal/worktrees"
    base_ref: str = "HEAD"
    adapter: str = "demo"
    adapter_config: Dict[str, Any] = field(default_factory=dict)
    checks: Tuple[CheckSpec, ...] = ()
    guardrails: GuardrailPolicy = field(default_factory=GuardrailPolicy)
    circuit_breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    worktree_bootstrap: WorktreeBootstrapConfig = field(default_factory=WorktreeBootstrapConfig)
    keep_worktree_for_review: bool = True
    commit_verified_fix: bool = True
    allow_dirty: bool = False
    reverify_all_required: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_name": self.project_name,
            "state_dir": self.state_dir,
            "worktree_dir": self.worktree_dir,
            "base_ref": self.base_ref,
            "adapter": self.adapter,
            "adapter_config": dict(self.adapter_config),
            "checks": [c.to_dict() for c in self.checks],
            "guardrails": self.guardrails.to_dict(),
            "circuit_breaker": self.circuit_breaker.to_dict(),
            "worktree_bootstrap": self.worktree_bootstrap.to_dict(),
            "keep_worktree_for_review": self.keep_worktree_for_review,
            "commit_verified_fix": self.commit_verified_fix,
            "allow_dirty": self.allow_dirty,
            "reverify_all_required": self.reverify_all_required,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HarnessConfig:
        checks = tuple(CheckSpec.from_dict(c) for c in (raw.get("checks") or ()))
        return cls(
            project_name=str(raw.get("project_name", "unnamed-service")),
            state_dir=str(raw.get("state_dir", ".self-heal")),
            worktree_dir=str(raw.get("worktree_dir", ".self-heal/worktrees")),
            base_ref=str(raw.get("base_ref", "HEAD")),
            adapter=str(raw.get("adapter", "demo")),
            adapter_config=_freeze_mapping(raw.get("adapter_config")),
            checks=checks,
            guardrails=GuardrailPolicy.from_dict(raw.get("guardrails")),
            circuit_breaker=CircuitBreakerConfig.from_dict(raw.get("circuit_breaker")),
            worktree_bootstrap=WorktreeBootstrapConfig.from_dict(raw.get("worktree_bootstrap")),
            keep_worktree_for_review=bool(raw.get("keep_worktree_for_review", True)),
            commit_verified_fix=bool(raw.get("commit_verified_fix", True)),
            allow_dirty=bool(raw.get("allow_dirty", False)),
            reverify_all_required=bool(raw.get("reverify_all_required", True)),
        )
