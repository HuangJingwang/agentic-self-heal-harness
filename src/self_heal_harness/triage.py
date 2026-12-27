"""Deterministic failure normalization, fingerprinting, classification, and escalation triage."""

from __future__ import annotations

import hashlib
import re
from typing import Dict, List, Optional, Protocol, Tuple

from self_heal_harness.models import (
    CheckResult,
    FailureCategory,
    FailureFingerprint,
    TriageDecision,
)

# Patterns stripped during signature normalization so identical bugs hash identically across runs.
_VOLATILE_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TS>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b0x[0-9a-fA-F]{4,}\b"), "<HEX>"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"':]+\\AppData\\Local\\Temp\\[^\s\"':]+", re.IGNORECASE), "<TMP>"),
    (re.compile(r"[A-Za-z]:\\Windows\\Temp\\[^\s\"':]+", re.IGNORECASE), "<TMP>"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"':]+\\"), "<HOME>/"),
    (re.compile(r"/var/folders/[^\s\"':]+"), "<TMP>"),
    (re.compile(r"/tmp/[^\s\"':]+"), "<TMP>"),
    (re.compile(r"/private/tmp/[^\s\"':]+"), "<TMP>"),
    (re.compile(r"/Users/[^/\s\"':]+/"), "<HOME>/"),
    (re.compile(r"/home/[^/\s\"':]+/"), "<HOME>/"),
    (re.compile(r"\bline \d+\b", re.IGNORECASE), "line <N>"),
    (re.compile(r"(\.[a-zA-Z0-9]+):\d+(?::\d+)?"), r"\1:<N>"),
    (re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", re.IGNORECASE), "<DUR>"),
    (re.compile(r"(localhost|127\.0\.0\.1):\d{2,5}"), r"\1:<PORT>"),
    (re.compile(r"\brun-\d{8}-\d{6}-[0-9a-f]{6}\b"), "<RUN_ID>"),
    (re.compile(r"\b[0-9a-f]{12,40}\b"), "<HASH>"),
)

_FILE_PATH_RE = re.compile(
    r"""(?:File\s+["']|at\s+|\b)([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|java|rs|go|yaml|yml|json))"""
)

_DESIGN_HINTS = (
    "design conflict",
    "architecture conflict",
    "invariant violation",
    "policy conflict",
    "unresolvable conflict",
    "irreconcilable",
    "requires human decision",
    "breaking api change",
    "conflicting requirements",
    "contradictory policy",
)

_CONTRACT_HINTS = (
    "contract drift",
    "missing fields",
    "type mismatches",
    "forbidden fields",
    "baseline drift",
    "schema violation",
    "json schema",
    "missing required json key",
)

_FLAKY_ENV_HINTS = (
    "connection refused",
    "timed out",
    "timeout",
    "temporary failure in name resolution",
    "name or service not known",
    "econnreset",
    "econnrefused",
    "http status 502",
    "http status 503",
    "http status 504",
    "address already in use",
    "resource temporarily unavailable",
)

_CONFIG_HINTS = (
    "missing environment variable",
    "missing env",
    "invalid configuration",
    "config error",
    "yaml",
    "permission denied",
    "http status 401",
    "http status 403",
    "keyerror: 'config",
    "filenotfounderror",
    "not found:",
)

_STRONG_CODE_BUG_HINTS = (
    "assertionerror",
    "traceback (most recent call last)",
    "typeerror",
    "valueerror",
    "zerodivisionerror",
    "indexerror",
    "attributeerror",
    "nameerror",
    "keyerror",
    "syntaxerror",
    "importerror",
    "modulenotfounderror",
)

_WEAK_CODE_BUG_HINTS = (
    "fail:",
    "failed",
    "expected ",
    "!= ",
)


class FingerprintHistoryProvider(Protocol):
    """Minimal read interface satisfied by HealLedger for historical frequency queries."""

    def fingerprint_history(self, fingerprint: str) -> Dict[str, int]:
        ...


def normalize_failure_text(raw: str) -> str:
    """Strip volatile tokens (timestamps, UUIDs, line jitter, temp paths, timings) for stable hashing."""
    text = (raw or "").strip()
    if not text:
        return ""
    for pattern, replacement in _VOLATILE_PATTERNS:
        text = pattern.sub(replacement, text)
    # Normalize Windows path separators to POSIX so fingerprints match across OSes.
    text = text.replace("\\", "/")
    # Focus on the most informative lines (assertions, errors, FAIL headers)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    signal_lines = [
        ln
        for ln in lines
        if any(
            token in ln.lower()
            for token in (
                "error",
                "fail",
                "assert",
                "exception",
                "conflict",
                "drift",
                "mismatch",
                "missing",
                "timeout",
                "refused",
                "forbidden",
                "exceeded",
            )
        )
    ]
    chosen = signal_lines[:8] if signal_lines else lines[-6:]
    return " | ".join(chosen).lower()[:600]


def extract_affected_files(text: str) -> Tuple[str, ...]:
    found: List[str] = []
    for match in _FILE_PATH_RE.finditer(text or ""):
        candidate = match.group(1).strip().replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", candidate):
            candidate = candidate[2:]
        if candidate.startswith(("/usr/", "/Library/", "/System/", "/Windows/", "/Program Files/")):
            continue
        if "site-packages" in candidate or "unittest/" in candidate:
            continue
        # Strip leading temp/worktree prefixes if present
        if "/examples/" in candidate:
            candidate = candidate.split("/examples/", 1)[1]
        if candidate not in found:
            found.append(candidate)
        if len(found) >= 8:
            break
    return tuple(found)


class TriageEngine:
    """Deterministic attribution & routing engine converting failed checks into TriageDecisions."""

    def __init__(
        self,
        *,
        escalation_occurrence_threshold: int = 3,
        escalate_on_post_fix_recurrence: bool = True,
    ) -> None:
        self.escalation_occurrence_threshold = max(2, int(escalation_occurrence_threshold))
        self.escalate_on_post_fix_recurrence = bool(escalate_on_post_fix_recurrence)

    def classify(self, result: CheckResult) -> Tuple[FailureCategory, float, str]:
        """Classify a failed CheckResult into one of the 5 deterministic failure categories."""
        blob = "\n".join([result.summary, result.stderr, result.stdout]).lower()

        if any(h in blob for h in _DESIGN_HINTS):
            return (
                FailureCategory.DESIGN_ESCALATION,
                0.92,
                "Detected explicit design/policy/invariant conflict requiring human decision.",
            )

        if result.kind in ("contract", "json_schema") or any(h in blob for h in _CONTRACT_HINTS):
            return (
                FailureCategory.CONTRACT_DRIFT,
                0.90,
                "Response or artifact drifted from declared JSON/contract expectations.",
            )

        # Explicit command timeout exit code (124) or HTTP/network transport errors precede code hints.
        if result.exit_code == 124 or "command timed out after" in blob:
            return (
                FailureCategory.FLAKY_ENV,
                0.85,
                "Execution timed out while running verification check.",
            )

        # Deterministic assertions and Python tracebacks take precedence over generic words like 'timeout'
        # (e.g., `test_timeout_validation` failing with AssertionError is a code bug, not flaky_env).
        if any(h in blob for h in _STRONG_CODE_BUG_HINTS):
            if not any(h in blob for h in ("connection refused", "econnrefused", "econnreset", "temporary failure in name resolution")):
                return (
                    FailureCategory.CODE_BUG,
                    0.88,
                    "Deterministic assertion or runtime exception indicates an application logic bug.",
                )

        if any(h in blob for h in _FLAKY_ENV_HINTS):
            return (
                FailureCategory.FLAKY_ENV,
                0.82,
                "Transient network, timeout, or environment availability symptom detected.",
            )

        if any(h in blob for h in _WEAK_CODE_BUG_HINTS):
            return (
                FailureCategory.CODE_BUG,
                0.82,
                "Deterministic test assertion or failure output indicates an application logic bug.",
            )

        if any(h in blob for h in _CONFIG_HINTS):
            return (
                FailureCategory.CONFIG_ERROR,
                0.80,
                "Missing configuration, invalid syntax, or access/auth error detected.",
            )

        if result.kind == "log_pattern":
            return (
                FailureCategory.CODE_BUG,
                0.72,
                "Error log threshold exceeded during verification.",
            )

        return (
            FailureCategory.CODE_BUG,
            0.65,
            "Verification failed with non-zero status; defaulting to code_bug attribution.",
        )

    def build_fingerprint(self, result: CheckResult, category: FailureCategory) -> FailureFingerprint:
        raw_blob = "\n".join(part for part in (result.summary, result.stderr, result.stdout) if part)
        normalized = normalize_failure_text(raw_blob) or normalize_failure_text(result.check_id)
        material = f"{result.check_id}|{category.value}|{normalized}".encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()[:16]
        sample = (result.summary or result.stderr or result.stdout).strip()[:260]
        return FailureFingerprint(
            digest=digest,
            check_id=result.check_id,
            category=category,
            normalized_signature=normalized,
            sample_excerpt=sample,
        )

    def triage(
        self,
        result: CheckResult,
        history_provider: Optional[FingerprintHistoryProvider] = None,
    ) -> TriageDecision:
        category, confidence, reason = self.classify(result)
        fingerprint = self.build_fingerprint(result, category)
        affected_files = extract_affected_files("\n".join([result.stderr, result.stdout, result.summary]))

        historical_occurrences = 0
        prior_resolved = 0
        if history_provider is not None:
            hist = history_provider.fingerprint_history(fingerprint.digest)
            historical_occurrences = int(hist.get("occurrences", 0))
            prior_resolved = int(hist.get("resolved_count", 0))

        # Historical recurrence overrides automatic patching to prevent whack-a-mole loops.
        if self.escalate_on_post_fix_recurrence and prior_resolved >= 1:
            return TriageDecision(
                fingerprint=fingerprint,
                category=FailureCategory.DESIGN_ESCALATION,
                confidence=0.95,
                should_auto_heal=False,
                recommended_action="escalate_human",
                reason=(
                    f"Failure fingerprint {fingerprint.digest} recurred after {prior_resolved} prior fix(es); "
                    "escalating for root-cause redesign instead of re-patching."
                ),
                historical_occurrences=historical_occurrences,
                prior_resolved_count=prior_resolved,
                affected_files=affected_files,
            )

        if historical_occurrences >= self.escalation_occurrence_threshold:
            return TriageDecision(
                fingerprint=fingerprint,
                category=FailureCategory.DESIGN_ESCALATION,
                confidence=0.90,
                should_auto_heal=False,
                recommended_action="escalate_human",
                reason=(
                    f"Failure fingerprint {fingerprint.digest} already appeared {historical_occurrences} times "
                    f"(threshold {self.escalation_occurrence_threshold}); escalating to human decision."
                ),
                historical_occurrences=historical_occurrences,
                prior_resolved_count=prior_resolved,
                affected_files=affected_files,
            )

        if category == FailureCategory.DESIGN_ESCALATION:
            return TriageDecision(
                fingerprint=fingerprint,
                category=category,
                confidence=confidence,
                should_auto_heal=False,
                recommended_action="escalate_human",
                reason=reason,
                historical_occurrences=historical_occurrences,
                prior_resolved_count=prior_resolved,
                affected_files=affected_files,
            )

        if category == FailureCategory.FLAKY_ENV:
            return TriageDecision(
                fingerprint=fingerprint,
                category=category,
                confidence=confidence,
                should_auto_heal=False,
                recommended_action="retry_verify",
                reason=reason,
                historical_occurrences=historical_occurrences,
                prior_resolved_count=prior_resolved,
                affected_files=affected_files,
            )

        return TriageDecision(
            fingerprint=fingerprint,
            category=category,
            confidence=confidence,
            should_auto_heal=True,
            recommended_action="auto_heal",
            reason=reason,
            historical_occurrences=historical_occurrences,
            prior_resolved_count=prior_resolved,
            affected_files=affected_files,
        )
