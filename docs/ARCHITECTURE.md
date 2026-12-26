# Architecture & Extensibility Guide

This document details the internal design, finite-state-machine guarantees, circuit-breaker mathematics, worktree isolation boundaries, and plugin extension points of **Agentic Self-Heal Harness**.

---

## 1. Six-Stage Closed-Loop Pipeline

`HarnessOrchestrator.run_heal_cycle()` executes six deterministic, auditable stages:

1. **Verify (`verifier.py`)**: Evaluates every configured `CheckSpec` through `VerificationRunner` against the target workspace.
2. **Archive Evidence (`evidence.py`)**: Redacts every check's stdout, stderr, headers, and custom artifacts through `SecretRedactor`, then writes an immutable directory `<state_dir>/evidence/<run_id>/` containing `manifest.json`, `checks.json`, `artifacts/`, and `summary.md`. Refuses to overwrite an existing `run_id`.
3. **Deterministic Triage (`triage.py`)**: Normalizes volatile tokens (ISO timestamps, UUIDs, hex pointers, temp directories, durations, line numbers, localhost ports) into a stable SHA-256 `FailureFingerprint`, classifies the failure into one of five categories (`code_bug`, `contract_drift`, `flaky_env`, `config_error`, `design_escalation`), and checks historical frequency in `HealLedger`.
4. **Circuit Breaker Gate (`ledger.py`)**: Evaluates the append-only audit log (`events.jsonl`) across four independent loop-prevention layers before any AI agent is invoked.
5. **Isolated Git Worktree & Dispatch (`worktree.py` + `adapters/`)**: Provisions a separate `git worktree` on branch `autofix/<ticket_id>` and dispatches the configured `AgentAdapter` with `cwd=worktree_path`.
6. **Re-Verify, Guardrail Check & Ledger Update (`orchestrator.py`)**: Transitions the ticket to `verifying`, re-runs the failing check(s) inside the isolated worktree, inspects the unified `git diff` against `GuardrailPolicy`, optionally commits strictly to `autofix/<ticket_id>`, and records the final transition (`pending_review`, `needs_decision`, `circuit_broken`, or `queued`).

---

## 2. Ticket Finite State Machine (FSM)

All ticket state updates pass through `validate_transition(current, target)` in `ledger.py`. Any undeclared edge raises `InvalidTransitionError`.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: dispatch adapter
    queued --> circuit_broken: breaker open
    queued --> needs_decision: design escalation
    queued --> resolved: resolved externally

    running --> verifying: adapter finished
    running --> needs_decision: runtime abort
    running --> circuit_broken: breaker tripped
    running --> queued: retryable failure

    verifying --> pending_review: re-verify pass + guardrails ok
    verifying --> resolved: auto-resolved
    verifying --> needs_decision: guardrail violation
    verifying --> circuit_broken: max attempts exhausted
    verifying --> queued: failed within budget

    pending_review --> resolved: human approve
    pending_review --> needs_decision: human reject / recurrence
    pending_review --> queued: re-queue

    circuit_broken --> needs_decision: escalate brief
    circuit_broken --> queued: explicit human breaker reset
    circuit_broken --> resolved: manual fix

    needs_decision --> queued: human re-queue
    needs_decision --> resolved: human resolved

    resolved --> needs_decision: post-fix recurrence
```

---

## 3. Multi-Layer Circuit Breaker Mathematics & Boundary Conditions

`CircuitBreaker.evaluate()` is a pure function over the append-only event stream `events.jsonl` and current time $t_{\text{now}}$.

Let $t_{\text{reset,global}}$ be the latest `breaker_reset` event with `reset_global=true`, and $t_{\text{reset,fp}}$ be the latest `breaker_reset` event targeting fingerprint $f$ (or all fingerprints).

1. **Layer 1 — Post-Fix Recurrence Escalation**:
   If `escalate_on_post_fix_recurrence = true` and fingerprint $f$ has at least one `transition` into `resolved` or `pending_review` at timestamp $t_{\text{fix}} \ge t_{\text{reset,fp}}$ followed by a `failure_observed` event at $t_{\text{fail}} > t_{\text{fix}}$, the breaker opens immediately with `trip_layer = "post_fix_recurrence"`.
   *Rationale*: Repeated local patches for a recurring regression indicate an upstream architectural flaw.

2. **Layer 2 — Global Dispatch Budget Window**:
   Let $W = \text{budget\_window\_seconds}$ and $t_{\text{cutoff}} = \max(t_{\text{reset,global}},\, t_{\text{now}} - W)$.
   Let $D_{\text{global}} = |\{e \in \text{events} : e.\text{type} = \text{dispatch} \land e.\text{ts} \ge t_{\text{cutoff}}\}|$.
   If $D_{\text{global}} \ge \text{max\_total\_dispatches}$, the breaker opens with `trip_layer = "global_budget"` and remaining budget $0$.

3. **Layer 3 — Per-Fingerprint Attempt Cap**:
   Let $A_f = |\{e \in \text{events} : e.\text{type} = \text{dispatch} \land e.\text{fingerprint} = f \land e.\text{ts} \ge t_{\text{reset,fp}}\}|$.
   If $A_f \ge \text{max\_attempts\_per\_fingerprint}$, the breaker opens with `trip_layer = "fingerprint_attempts"` and emits a structured `Human Decision Required` summary.

4. **Layer 4 — Per-Fingerprint Cooldown Window**:
   Let $t_{\text{last},f}$ be the timestamp of the most recent dispatch for $f$ since $t_{\text{reset,fp}}$.
   If $\text{cooldown\_seconds} > 0$ and $(t_{\text{now}} - t_{\text{last},f}) < \text{cooldown\_seconds}$, the breaker opens softly with `trip_layer = "cooldown"` and `cooldown_remaining_seconds` $= \text{cooldown\_seconds} - (t_{\text{now}} - t_{\text{last},f})$.
   *Boundary note*: Cooldown skips dispatch without marking the ticket `circuit_broken`, preserving remaining attempt budget for after the window elapses.

**Auditability of Resets**: Calling `reset_circuit_breaker()` never mutates or truncates `events.jsonl`; instead it appends a `breaker_reset` event with timestamp $t_{\text{reset}}$ and operator metadata so every reset remains permanently auditable.

---

## 4. Worktree Isolation & Blast-Radius Guardrails

`WorktreeIsolator` enforces four invariants:

1. **Zero Main-Tree Mutation**: Every fix executes in `<worktree_dir>/<ticket_id>` attached to a new branch `autofix/<ticket_id>`. The base repository's `HEAD`, index, and working directory are never touched.
2. **Untracked File Visibility**: `inspect_diff()` inspects both `git diff` and untracked files (`git status --porcelain`), synthesizing unified diff hunks for newly added files so guardrails cannot be bypassed by creating new files.
3. **Anti-Assertion-Weakening Guardrail**: Counts removed vs. added test assertions (`assert`, `self.assert*`, `expect(`, `assertEqual`, etc.). If $\text{removed} > \text{added} + \text{max\_net\_assertion\_removals}$, the patch is blocked and routed to `needs_decision`.
4. **Protected Path Denylist**: Any touch to `.env*`, `k8s/`, `helm/`, `.github/workflows/`, `.gitlab-ci.yml`, `Jenkinsfile`, `*.pem`, `*.key`, or `scripts/deploy-*` triggers an immediate guardrail violation.

---

## 5. Writing a Custom Checker

Implement the `Checker` protocol and register it on `VerificationRunner`:

```python
from pathlib import Path
from self_heal_harness.models import CheckResult, CheckSpec, CheckStatus
from self_heal_harness.verifier import VerificationRunner


class FileSizeBudgetCheck:
    kind = "file_size_budget"

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        target = workspace / spec.params["path"]
        limit = int(spec.params["max_bytes"])
        size = target.stat().st_size
        ok = size <= limit
        return CheckResult(
            check_id=spec.id,
            kind=self.kind,
            name=spec.name,
            status=CheckStatus.PASS if ok else CheckStatus.FAIL,
            duration_ms=0.5,
            summary=f"{target.name} is {size} bytes (budget <= {limit})",
        )


runner = VerificationRunner()
runner.register("file_size_budget", FileSizeBudgetCheck())
```

---

## 6. Writing a Custom AgentAdapter

Implement `AgentAdapter` (`name`, `is_available()`, `dispatch(context: AdapterContext) -> DispatchResult`) and pass it to `HarnessOrchestrator`:

```python
from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult


class MyCustomAgentAdapter:
    name = "my-agent"

    def is_available(self) -> bool:
        return True

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        # Operate strictly inside `context.worktree_path`!
        return DispatchResult(
            adapter_name=self.name,
            ok=True,
            summary=f"Patched ticket {context.ticket.ticket_id} in isolated worktree",
        )
```
