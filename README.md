# Agentic Self-Heal Harness

> **Zero-dependency engineering harness for safe, auditable AI self-healing:**  
> **Verify → Archive Immutable Evidence → Deterministic Triage → Isolated `git worktree` Dispatch → Re-Verify → Ledger Circuit Breaker.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#60-second-quickstart)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen.svg)](#why-zero-dependencies)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

English | [简体中文](README.zh-CN.md)

---

## Why Agentic Self-Heal Harness?

Wiring an AI coding agent directly to CI failures without guardrails fails in three predictable ways:
1. **Workspace pollution** — agents mutate your active checkout or push half-baked patches to `main`.
2. **Infinite retry & token-burn loops** — an unfixable design conflict causes an agent to retry endlessly without realizing the root cause requires a human decision.
3. **Missing forensic traceability** — once a run finishes, raw logs, redacted payloads, diffs, and state transitions vanish.

**Agentic Self-Heal Harness** wraps *any* coding agent behind a deterministic 6-stage control plane built purely on the Python standard library:

- **Pluggable Verification Engine (`verifier.py`)**: built-in `ShellCheck`, `HttpCheck`, `ContractCheck` (`JsonSchemaCheck`), and `LogPatternCheck`.
- **Immutable Evidence Store (`evidence.py`)**: archives every run into `evidence/<run_id>/` (`manifest.json`, `checks.json`, redacted `artifacts/`, `summary.md`) with run-to-run regression diffing.
- **Deterministic Triage & Fingerprinting (`triage.py`)**: strips timestamps, UUIDs, temp paths, and line jitter to compute stable failure fingerprints, classifying failures into `code_bug`, `contract_drift`, `flaky_env`, `config_error`, or `design_escalation`.
- **Real Git Worktree Isolation (`worktree.py`)**: spawns a dedicated `autofix/<ticket_id>` branch inside an isolated `git worktree`, enforces blast-radius guardrails (max files, max lines, forbidden paths, anti-assertion-deletion check), and **never touches `main`**.
- **Append-Only Audit Ledger & Multi-Layer Circuit Breaker (`ledger.py`)**: strict FSM (`queued → running → verifying → pending_review | resolved | needs_decision | circuit_broken`) with per-fingerprint attempt caps, cooldown windows, global dispatch budgets, and post-fix recurrence escalation.
- **Zero-Dependency Studio Web Console (`server.py` + `web/`)**: dark/light dual-theme UI with a 30-run health timeline, redacted evidence inspector, unified diff review, circuit-breaker budget monitor, and one-click interactive fault injection.

---

## Architecture

```mermaid
flowchart LR
    A["1. Verify\nShell / HTTP / Contract / Log"] --> B["2. Archive Evidence\nImmutable & Redacted Bundle"]
    B -->|All Green| Z["Archive & Exit 0"]
    B -->|Failure| C["3. Deterministic Triage\nNormalize -> Fingerprint -> Classify"]
    C -->|design_escalation / recurrence| H["Needs Human Decision\nDecision Brief"]
    C -->|auto_heal| D["4. Circuit Breaker Gate\nAttempts / Cooldown / Global Budget"]
    D -->|Breaker Open| CB["Circuit Broken\nStop Token Burn"]
    D -->|Circuit Closed| E["5. Isolated Git Worktree\nautofix/<ticket_id> + AgentAdapter"]
    E --> F["6. Re-Verify & Guardrails\nChecks + Diff Blast Radius"]
    F -->|Green & Safe| PR["Commit in Worktree\nPending Human Review"]
    F -->|Fail / Violation| L["Append-Only Ledger\nTrip Breaker or Escalate"]
```

---

## 60-Second Quickstart

### 1. Clone and Run the Real 2-Scenario Git Worktree E2E Demo

No external packages required — runs straight from Python stdlib:

```bash
git clone https://github.com/HuangJingwang/agentic-self-heal-harness.git
cd agentic-self-heal-harness

# Run Scenario 1 (auto-fixable bug -> worktree patch -> re-verify green -> pending_review)
# AND Scenario 2 (stubborn conflict -> repeated failure -> Circuit Breaker trips!)
python3 examples/run_e2e_demo.py
```

### 2. Launch the Interactive Studio Web Console

```bash
# Install CLI entry point (optional, zero dependencies)
pip install --no-deps -e .

# Start Studio Console in safe isolated demo mode
heal-harness serve --port 8792 --demo-mode
# Or without installing:
PYTHONPATH=src python3 -m self_heal_harness serve --port 8792 --demo-mode
```

Open `http://127.0.0.1:8792` and click **Inject Bug & Auto-Heal** or **Trip Circuit Breaker** to experience the full closed loop live in your browser.

### 3. Use in Your Own Repository

```bash
heal-harness init --dir /path/to/your-repo
heal-harness verify --config harness.yaml
heal-harness heal --config harness.yaml --adapter codex
heal-harness tickets
heal-harness review <ticket_id> --show-diff --approve
```

---

## Built-In Agent Adapters

All adapters implement the minimal `AgentAdapter` protocol and run strictly inside the isolated ticket `git worktree`:

| Adapter | Transport | Required Configuration | Best For |
| :--- | :--- | :--- | :--- |
| `AntigravityAdapter` | HTTP+JSON (`ConversationService`) | `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN` | Native multi-turn Antigravity orchestration |
| `CodexCLIAdapter` | Subprocess (`codex exec --full-auto`) | `codex` on `PATH` | Headless Codex CLI automation |
| `ClaudeCodeAdapter` | Subprocess (`claude -p`) | `claude` on `PATH` | Headless Claude Code CLI automation |
| `ShellAgentAdapter` | Subprocess command template | `command_template` with `{worktree}`, `{prompt_file}` | Custom internal or cloud coding agents |
| `RuleBasedDemoAdapter` | In-process deterministic rules | None (offline) | Reproducible CI, testing, and live demos |

---

## Safety Model

1. **Main Checkout Immutability**: `WorktreeIsolator` creates a separate `git worktree` on `autofix/<ticket_id>` and never runs `git checkout`, `git reset`, or `git commit` in your main repository checkout. Automated `git push` is intentionally absent from the core harness.
2. **Blast-Radius Guardrails**: Every automated patch is rejected before commit if it exceeds `max_files`, `max_changed_lines`, touches forbidden paths (`.env`, `k8s/`, `helm/`, CI workflows, keys/certificates), or deletes test assertions (`max_net_assertion_removals`).
3. **Multi-Layer Loop Prevention**: `CircuitBreaker` evaluates append-only ledger history across 4 independent layers — post-fix recurrence, global dispatch budget window, per-fingerprint attempt limit, and per-fingerprint cooldown — refusing further AI calls when tripped.
4. **Automatic Secret & Path Redaction**: `EvidenceStore` passes every stdout/stderr log, header, and artifact through `SecretRedactor` before writing to disk.
5. **CI Sanitization Audit**: `scripts/sanitization_audit.py` enforces zero credential, private IP, internal domain, or local user path leakage on every commit.

---

## Documentation

- [Architecture Deep Dive & Plugin Authoring Guide](docs/ARCHITECTURE.md)
- [Real E2E Demo Verification Report](docs/DEMO_VERIFICATION.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
- [Changelog](CHANGELOG.md)

---

## Roadmap

- [ ] Optional GitHub PR / GitLab MR exporter plugin (strictly opt-in, draft-only by default)
- [ ] Pluggable SARIF / JUnit XML report importers for `VerificationRunner`
- [ ] Multi-repository workspace graph profiles for cross-service verification
- [ ] OpenTelemetry trace correlation hooks for `EvidenceBundle`

## License

Released under the [MIT License](LICENSE).
