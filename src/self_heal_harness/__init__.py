"""Agentic Self-Heal Harness: zero-dependency verification, evidence, triage, worktree isolation, and circuit-breaker framework."""

from __future__ import annotations

from self_heal_harness.models import (
    CheckResult,
    CheckSpec,
    CheckStatus,
    CircuitBreakerConfig,
    CircuitBreakerState,
    DiffStats,
    DispatchResult,
    EvidenceBundle,
    FailureCategory,
    FailureFingerprint,
    GuardrailPolicy,
    HarnessConfig,
    HealTicket,
    LedgerEvent,
    TicketStatus,
    TriageDecision,
    WorktreeBootstrapConfig,
)

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "CheckResult",
    "CheckSpec",
    "CheckStatus",
    "CircuitBreakerConfig",
    "CircuitBreakerState",
    "DiffStats",
    "DispatchResult",
    "EvidenceBundle",
    "FailureCategory",
    "FailureFingerprint",
    "GuardrailPolicy",
    "HarnessConfig",
    "HealTicket",
    "LedgerEvent",
    "TicketStatus",
    "TriageDecision",
    "WorktreeBootstrapConfig",
]
