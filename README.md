# Agentic Self-Heal Harness

> **Zero-dependency engineering harness for safe, auditable AI self-healing:**  
> **Verify → Archive Immutable Evidence → Deterministic Triage → Isolated `git worktree` Dispatch → Re-Verify → Ledger Circuit Breaker.**

[![CI](https://github.com/HuangJingwang/agentic-self-heal-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/HuangJingwang/agentic-self-heal-harness/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/HuangJingwang/agentic-self-heal-harness?color=2d56c8)](https://github.com/HuangJingwang/agentic-self-heal-harness/releases/latest)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#60-second-quickstart)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen.svg)](#why-agentic-self-heal-harness)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

English | [简体中文](README.zh-CN.md) · [Architecture Deep Dive (Blog)](https://www.asterh.me/posts/agentic-self-heal-harness-design)

![Agentic Self-Heal Harness Studio Console](docs/assets/studio-preview.png)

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
- **Real Git Worktree Isolation (`worktree.py`)**: spawns a dedicated `autofix/<ticket_id>` branch inside an isolated `git worktree` (with optional `worktree_bootstrap` dependency symlinks & setup commands), inspects full `-uall` untracked files against blast-radius guardrails, and **never touches `main`**.
- **Append-Only Audit Ledger & Multi-Layer Circuit Breaker (`ledger.py`)**: strict FSM (`queued → running → verifying → pending_review | resolved | needs_decision | circuit_broken`) protected by cross-process file locks (`flock`/`msvcrt`) + `fsync` atomic writes, with per-fingerprint attempt caps, cooldown windows, global dispatch budgets, and post-fix recurrence escalation.
- **Reflexion Retry Critique & Anti-Skip Guardrail (`orchestrator.py` + `worktree.py`)**: injects sanitized prior-attempt failure critiques into retry prompts (`attempt >= 2`) and rejects patches that weaken tests via net assertion removal or `@unittest.skip` / `@pytest.mark.skip` / `xfail` / `.skip(` / `#[ignore]` bypasses.
- **Zero-Dependency Studio Web Console & OTel GenAI Export (`server.py` + `web/`)**: warm editorial Studio UI (light/dark dual themes, strict `script-src 'self'` CSP), 30-run health timeline, run-to-run regression diff (`/api/runs/<id>/compare?base=<id>`), OpenTelemetry GenAI span tree export (`/api/runs/<id>/otel`), per-file unified diff review, and hardened CSRF/DNS-rebinding protection.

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
heal-harness breaker reset --fingerprint <fp> --note "Root cause fixed"
heal-harness worktree cleanup
```

`heal-harness heal` exits with deterministic CI-friendly codes: `0` (all green or verified patch ready for review), `2` (circuit breaker tripped or human decision required), and `1` (unresolved failure or runtime error).

---

## Built-In Agent Adapters

All adapters implement the minimal `AgentAdapter` protocol, execute inside the isolated ticket `git worktree`, and run CLI subprocesses through `run_managed_subprocess` (process-group timeout cleanup, non-TTY stdin handling, `GIT_TERMINAL_PROMPT=0`, and secret redaction):

| Adapter | Transport | Required Configuration | Best For |
| :--- | :--- | :--- | :--- |
| `AntigravityAdapter` | HTTP+JSON (`ConversationService`) with `worktreePath` & backoff polling | `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN` | Native multi-turn Antigravity orchestration |
| `CodexCLIAdapter` | Subprocess (`codex exec --sandbox workspace-write -c approval_policy=never -`) | `codex` on `PATH` | Headless Codex CLI automation via stdin |
| `ClaudeCodeAdapter` | Subprocess (`claude -p --permission-mode acceptEdits --max-turns 15`) | `claude` on `PATH` | Headless Claude Code CLI automation via stdin |
| `ShellAgentAdapter` | Subprocess command template (whitelist `{worktree}`, `{prompt_file}` substitution) | `command_template` argv list | Custom internal or cloud coding agents |
| `RuleBasedDemoAdapter` | In-process deterministic rules (`FixRule` or YAML dict list) | None (offline) | Reproducible CI, testing, and live demos |

---

## Safety Model

1. **Main Checkout Immutability & Dirty-Tree Guard**: `WorktreeIsolator` creates a separate `git worktree` on `autofix/<ticket_id>`, rejects dirty main workspaces by default (`allow_dirty: false`) to prevent empty-diff false passes, and never runs `git checkout`, `git reset`, or `git commit` in your main repository checkout. Automated `git push` is intentionally absent from the core harness.
2. **Blast-Radius Guardrails (`-uall`)**: Every automated patch is audited with `git -c core.quotepath=false status --porcelain -uall` and rejected before commit if it produces 0 changed files, exceeds `max_files` / `max_changed_lines`, touches forbidden paths (`.env*`, `k8s/`, `helm/`, CI workflows, `*secret*`, `credentials.*`, keys/certificates), or deletes test assertions (`max_net_assertion_removals`).
3. **Cross-Process Multi-Layer Loop Prevention**: `HealLedger` wraps reads, writes, and atomic breaker-evaluation + slot reservation in OS file locks (`fcntl.flock` / `msvcrt.locking`) with `fsync`, enforcing 4 layers — post-fix recurrence, global dispatch budget window, per-fingerprint attempt limit, and per-fingerprint cooldown.
4. **Hardened Local Studio Server**: Demo fault-injection/reset endpoints return `403` unless launched in `--demo-mode`; all `POST` endpoints enforce `Host` allowlisting, `Origin`/`Sec-Fetch-Site` same-origin checks, and `Content-Type: application/json` + `X-Harness-Client` (or `--api-token`).
5. **Automatic Secret Redaction & Strict Config Parsing**: `EvidenceStore`, adapter outputs, and server 500 errors pass through `SecretRedactor`. `config.py` uses optional `PyYAML` when available and otherwise runs a strict zero-dependency YAML subset parser that raises line-numbered `ConfigParseError` rather than silently truncating unsupported syntax.
6. **CI Sanitization Audit**: `scripts/sanitization_audit.py` enforces zero credential, DB URL, private IP, internal domain, or local user path leakage on every commit across Linux, macOS, and Windows.

---

## Documentation

- [Architecture Deep Dive & Plugin Authoring Guide](docs/ARCHITECTURE.md)
- [Real E2E Demo Verification Report](docs/DEMO_VERIFICATION.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
- [Changelog](CHANGELOG.md)

---

## Roadmap

- [x] OpenTelemetry GenAI trace export (`GET /api/runs/<id>/otel`) & run-to-run regression diff (`GET /api/runs/<id>/compare`)
- [ ] Optional GitHub PR / GitLab MR exporter plugin (strictly opt-in, draft-only by default)
- [ ] Pluggable SARIF / JUnit XML report importers for `VerificationRunner`
- [ ] Multi-repository workspace graph profiles for cross-service verification

## License

Released under the [MIT License](LICENSE).
