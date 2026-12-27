# Changelog

All notable changes to **Agentic Self-Heal Harness** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-27

### Added
- **OpenTelemetry GenAI Trace Export (`GET /api/runs/<id>/otel`)**: exports verification runs and per-check spans conforming to OpenTelemetry GenAI semantic conventions (`gen_ai.operation.name`, `invoke_agent`, `execute_tool`), with one-click JSON download from the Studio Run Evidence drawer.
- **Run Regression Comparison API (`GET /api/runs/<id>/compare?base=<id>`)**: exposes deterministic baseline-to-target check regressions (`new_failures`, `recovered`, `still_failing`, `digest_changed`) over HTTP.
- **Reflexion Prior-Attempt Critique (`orchestrator.py`)**: automatically injects redacted previous fix/re-verification failure diagnostics into retry prompts on attempt #2+ so agents avoid repeating failed hypotheses.
- **Test-Skip Anti-Bypass Guardrail (`worktree.py`)**: blocks newly added `@unittest.skip`, `@pytest.mark.skip`, `xfail`, `.skip(`, and `#[ignore]` markers when `max_net_assertion_removals == 0`.
- **Warm Editorial Studio Console (`web/`)**: redesigned dual theme (Alabaster Paper light + Ink Obsidian dark), serif hairline KPI strip, external `/theme-init.js` for strict `script-src 'self'` CSP, bottom-right severity toasts, accessible `<dialog>` confirmation and `X-Harness-Token` modals, live adapter health pills, rich Ticket Inspector (`triage_reason`, assertion deltas, collapsible FSM transition history & diff files, `Copy Patch`), `/` search shortcut, and zero-overflow responsive mobile layout.

### Changed
- Expanded test suite to **79 unit, worktree, orchestrator, sanitization, and HTTP API tests** across Linux, macOS, and Windows (Python 3.10–3.12).

## [0.1.1] - 2026-12-27

### Added
- **Managed Subprocess Runner (`adapters/subprocess_runner.py`)**: unified process execution merging `os.environ` + `context.extra_env` + `GIT_TERMINAL_PROMPT=0`, non-TTY `stdin=DEVNULL` or piped `input`, POSIX process-group timeout cleanup (`start_new_session` + `os.killpg`), partial output capture on timeout, and automatic `SecretRedactor` scrubbing.
- **Cross-Process I/O Utilities (`io_utils.py`)**: OS-level cross-process file lock (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) and `fsync`-backed atomic writes shared by `HealLedger` and `EvidenceStore`.
- **Worktree Dependency Bootstrap (`WorktreeBootstrapConfig`)**: optional `symlink_paths` (e.g. `.venv`, `node_modules`, excluded automatically from diffs and commits) and `setup_commands` on provisioned worktrees.
- **CLI Operator Subcommands**: `heal-harness breaker reset` and `heal-harness worktree cleanup`, plus `--allow-dirty` on `heal` and `--api-token` on `serve`.
- **Single-Source Packaged Demo Templates (`demo_templates/`)**: canonical billing service template packaged directly in wheels and verified byte-for-byte against `examples/demo_service/`.
- **Multi-OS CI Matrix**: GitHub Actions verification across `ubuntu-latest`, `macos-latest`, and `windows-latest` on Python 3.10–3.12, plus isolated offline wheel installation smoke testing.

### Fixed
- **`AntigravityAdapter`**: injects explicit `Working Directory (Isolated Worktree)` into prompts, transmits `worktreePath` metadata on `CreateConversation`, and polls `GetConversation` with exponential backoff until terminal state (`RUN_STATE_IDLE` / `COMPLETED` / `FAILED` / `CANCELLED`) or timeout (`exit_code=124`).
- **`ClaudeCodeAdapter` & Factory**: fixed `create_adapter("claude")` clearing default `("--permission-mode", "acceptEdits")` when `extra_args` was omitted; added `allowed_tools`, `max_turns`, `output_format`, and stdin prompt passing.
- **`CodexCLIAdapter`**: replaced deprecated `--full-auto` with configurable `sandbox_mode="workspace-write"` and `approval_policy="never"`, passing prompts via stdin (`codex exec ... -`).
- **`ShellAgentAdapter` & `RuleBasedDemoAdapter`**: replaced `str.format` with whitelist placeholder regex (preventing crashes on `{print $1}` / inline JSON), validated `command_template` types, supported dict lists for `FixRule`, and passed `HarnessConfig` into `list_adapter_statuses()`.
- **Strict YAML Config Loader (`config.py`)**: prefers optional `PyYAML` when installed and otherwise enforces strict built-in parsing with `---`/`...`, same-indent sequences, escaped quotes, plain list strings containing `: `, and line-numbered `ConfigParseError` on unsupported syntax (`|`/`>`, tabs, multiline flow collections, or unconsumed trailing lines).
- **Worktree & Orchestrator Closure (`worktree.py`, `orchestrator.py`)**: enabled `git -c core.quotepath=false status --porcelain -uall` to block untracked-subdirectory guardrail bypasses, cleaned dirty reused worktrees while preserving initial `base_sha`, added dirty main-workspace guard (`allow_dirty`), required `diff_stats.file_count > 0` for `reverify_ok`, ran full required-check regression verification, wrapped Stages 5–6 in rollback `try/except` so tickets never stick in `running`, and redacted `DispatchResult` outputs.
- **Ledger & Layer 1 Circuit Breaker (`ledger.py`)**: serialized concurrent processes with `CrossProcessFileLock` and atomic `try_acquire_dispatch()`, counted both `ticket_created` and `failure_observed` with monotonic event sequence watermarks so post-`RESOLVED` recurrence always trips `post_fix_recurrence`, routed `reset_circuit_breaker()` through `transition_ticket()` (including `needs_decision`), and eliminated redundant disk reads in `stats_summary()`.
- **Studio Server Security & Concurrency (`server.py`)**: gated `/api/demo/*` with `403 demo_endpoints_disabled` outside `--demo-mode`, enforced 3-layer POST defense (`Host` allowlist, `Origin`/`Sec-Fetch-Site` check, `Content-Type: application/json` + `X-Harness-Client` / token), decoupled read endpoints from execution lock (`409 Conflict` on concurrent runs), added 400/413 checks, security headers, conditional `charset=utf-8`, and redacted 500 errors.
- **Cross-Platform, Triage, Verifier & Audit**: inherited `os.environ` in `demo_sandbox.py` for Windows compatibility, refined `triage.py` precedence (`AssertionError`/`Traceback` over generic `"timeout"`) + Windows path normalization, relaxed overly broad `password` path blocking in `GuardrailPolicy`, prevented `ShellCheck.cwd` workspace escape, fixed `HttpCheck` string `expected_status` splitting, and scoped sanitization audit exemptions to `# sanitize-allow:<rule_name>` with `AIza`/`xox*`/`pypi-`/`npm_`/DB-URL rules.
- **Studio Web Console (`web/`)**: hid demo controls and showed `Run Heal Cycle` in non-demo mode, achieved WCAG AA >= 4.5:1 tokenized dark/light palettes, fixed FSM completed-stage highlighting, added file headers / line numbers / `min-width: max-content` / truncation banner / copy `git checkout` to diff review, added `Reject` + reviewer note + destructive confirmations, switched ticket rows to accessible `<button>` with `:focus-visible`, repositioned toast below topbar, and added `<720px` mobile breakpoint with scrollable timeline.
- **CLI Exit Codes & Docs**: aligned `heal-harness heal` exit codes (`0`/`1`/`2`), added `.self-heal-studio-demo/` to `.gitignore`, and fixed broken anchor link in `README.md`.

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
