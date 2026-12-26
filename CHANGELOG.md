# Changelog

All notable changes to **Agentic Self-Heal Harness** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-26

### Added
- **Immutable Core Contracts (`models.py`)**: `CheckSpec`, `CheckResult`, `EvidenceBundle`, `FailureFingerprint`, `TriageDecision`, `GuardrailPolicy`, `DiffStats`, `HealTicket`, `TicketStatus`, `LedgerEvent`, `CircuitBreakerConfig`, `CircuitBreakerState`, `DispatchResult`, and `HarnessConfig`.
- **Pluggable Verification Engine (`verifier.py`)**: `ShellCheck`, `HttpCheck`, `ContractCheck` (`JsonSchemaCheck`), and `LogPatternCheck` with `VerificationRunner` plugin registry.
- **Immutable Redacted Evidence Store (`evidence.py` + `redactor.py`)**: atomic `evidence/<run_id>/` archive (`manifest.json`, `checks.json`, `artifacts/`, `summary.md`), history listing, and baseline regression comparison.
- **Deterministic Triage Engine (`triage.py`)**: volatile-token normalization, stable SHA-256 failure fingerprinting, 5-category root-cause classification, and historical recurrence escalation.
- **Append-Only Audit Ledger & Multi-Layer Circuit Breaker (`ledger.py`)**: strict FSM validator, JSONL event log, per-fingerprint attempt cap, cooldown window, global dispatch budget, post-fix recurrence guard, and auditable operator resets.
- **Real Git Worktree Isolation (`worktree.py`)**: `autofix/<ticket_id>` sandboxes, untracked-aware unified diff capture, and blast-radius / anti-assertion-deletion guardrails.
- **5 Built-In Agent Adapters (`adapters/`)**: `AntigravityAdapter`, `CodexCLIAdapter`, `ClaudeCodeAdapter`, `ShellAgentAdapter`, and offline deterministic `RuleBasedDemoAdapter`.
- **6-Stage Orchestrator & Unified CLI (`orchestrator.py` + `cli.py`)**: `init`, `verify`, `heal`, `ledger`, `tickets`, `review`, `demo run`, and `serve`.
- **Zero-Dependency Studio Web Console (`server.py` + `web/`)**: dark/light dual theme, KPI strip, 30-run health timeline, evidence inspector, syntax-highlighted diff review, circuit-breaker monitor, and one-click interactive fault injection.
- **2-Scenario E2E Demo & CI Audit (`examples/`, `scripts/sanitization_audit.py`)**: runnable billing & rate-limiter service demo plus automated sanitization audit and GitHub Actions matrix workflow.
