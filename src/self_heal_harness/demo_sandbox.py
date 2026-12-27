"""Built-in reproducible Git Worktree E2E Demo Sandbox.

Single source of truth backed by the packaged `self_heal_harness/demo_templates/` directory
(kept byte-for-byte identical with `examples/demo_service/`), guaranteeing cross-platform
behavior on Linux, macOS, and Windows — both from a git clone and from an installed wheel.

Used by:
  1. `examples/run_e2e_demo.py`
  2. `heal-harness demo run`
  3. The Studio Web Console one-click interactive fault-injection buttons
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Union

from self_heal_harness.adapters import RuleBasedDemoAdapter
from self_heal_harness.config import load_config
from self_heal_harness.models import (
    CheckSpec,
    CircuitBreakerConfig,
    GuardrailPolicy,
    HarnessConfig,
)
from self_heal_harness.orchestrator import CycleReport, HarnessOrchestrator

DEMO_TEMPLATES_DIR = Path(__file__).resolve().parent / "demo_templates"


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Demo Sandbox",
            "GIT_AUTHOR_EMAIL": "demo@example.com",
            "GIT_COMMITTER_NAME": "Demo Sandbox",
            "GIT_COMMITTER_EMAIL": "demo@example.com",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        env=env,
    )
    return proc.stdout.strip()


def get_demo_template_dir() -> Path:
    """Return the canonical packaged demo service template directory."""
    if (DEMO_TEMPLATES_DIR / "billing_service" / "calculator.py").is_file():
        return DEMO_TEMPLATES_DIR
    # Fallback for unusual source layouts where only examples/demo_service exists.
    fallback = Path(__file__).resolve().parents[2] / "examples" / "demo_service"
    if (fallback / "billing_service" / "calculator.py").is_file():
        return fallback
    raise FileNotFoundError(
        f"Demo service templates not found at {DEMO_TEMPLATES_DIR} or {fallback}"
    )


def materialize_demo_repo(target_dir: Union[str, Path]) -> Path:
    """Create a fresh initialized git repo containing the demo billing service on `main`."""
    repo = Path(target_dir).resolve()
    if repo.exists():
        shutil.rmtree(repo, ignore_errors=True)
    repo.mkdir(parents=True, exist_ok=True)

    template = get_demo_template_dir()
    shutil.copytree(
        template,
        repo,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".self-heal", ".git"),
    )

    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.self-heal/\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Demo Sandbox")
    _git(repo, "config", "user.email", "demo@example.com")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial clean billing demo service")
    return repo


def build_demo_config(
    *,
    state_dir: str = ".self-heal",
    max_attempts_per_fingerprint: int = 2,
    cooldown_seconds: float = 0.0,
    max_total_dispatches: int = 6,
) -> HarnessConfig:
    """Build deterministic HarnessConfig for the demo billing service."""
    return HarnessConfig(
        project_name="billing-demo-service",
        state_dir=state_dir,
        worktree_dir=f"{state_dir}/worktrees",
        base_ref="HEAD",
        adapter="demo",
        guardrails=GuardrailPolicy(max_files=4, max_changed_lines=120, max_net_assertion_removals=0),
        circuit_breaker=CircuitBreakerConfig(
            max_attempts_per_fingerprint=max_attempts_per_fingerprint,
            cooldown_seconds=cooldown_seconds,
            max_total_dispatches=max_total_dispatches,
            escalate_on_post_fix_recurrence=True,
            recurrence_escalation_threshold=4,
        ),
        checks=(
            CheckSpec(
                id="unit-tests",
                kind="shell",
                name="Billing & Rate-Limiter Unit Suite",
                timeout_seconds=30.0,
                params={"command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]},
            ),
            CheckSpec(
                id="quote-contract",
                kind="contract",
                name="Public Billing Quote JSON Contract",
                timeout_seconds=15.0,
                params={
                    "command": ["{python}", "-m", "billing_service.app"],
                    "required_fields": [
                        "schema_version",
                        "plan_id",
                        "units",
                        "subtotal",
                        "discounted_subtotal",
                        "tax",
                        "total",
                        "currency",
                    ],
                    "field_types": {
                        "schema_version": "string",
                        "units": "integer",
                        "total": "number",
                        "currency": "string",
                    },
                    "exact_values": {"schema_version": "billing-quote/v1", "currency": "USD"},
                },
            ),
        ),
        keep_worktree_for_review=True,
        commit_verified_fix=True,
    )


def inject_fixable_bug(repo: Path) -> str:
    """Inject a real fixable logic bug into `billing_service/calculator.py` and commit on main."""
    calc_path = repo / "billing_service" / "calculator.py"
    text = calc_path.read_text(encoding="utf-8")
    target = "discounted = subtotal * (1.0 - discount_rate)"
    buggy = "discounted = subtotal * (1.0 + discount_rate)  # BUG: wrong sign"
    if target in text:
        calc_path.write_text(text.replace(target, buggy, 1), encoding="utf-8")
    elif buggy not in text:
        raise RuntimeError("Could not locate clean discount line to inject fixable bug")
    _git(repo, "add", "billing_service/calculator.py")
    status = _git(repo, "status", "--porcelain")
    if status:
        _git(repo, "commit", "-m", "feat(billing): accidentally invert discount calculation")
    return _git(repo, "rev-parse", "--short=10", "HEAD")


def restore_clean_calculator(repo: Path) -> str:
    """Restore calculator.py from the canonical demo template and commit on main."""
    canonical_calc = get_demo_template_dir() / "billing_service" / "calculator.py"
    calc_path = repo / "billing_service" / "calculator.py"
    calc_path.write_text(canonical_calc.read_text(encoding="utf-8"), encoding="utf-8")
    _git(repo, "add", "billing_service/calculator.py")
    if _git(repo, "status", "--porcelain"):
        _git(repo, "commit", "-m", "chore(billing): restore clean baseline calculator")
    return _git(repo, "rev-parse", "--short=10", "HEAD")


def inject_stubborn_conflict(repo: Path) -> str:
    """Inject a stubborn tax-policy conflict bug that no automated rule can fix safely."""
    calc_path = repo / "billing_service" / "calculator.py"
    text = calc_path.read_text(encoding="utf-8")
    target = "tax = round(discounted_subtotal * tax_rate, 2)"
    stubborn = "tax = round(discounted_subtotal * (tax_rate + 0.15), 2)  # STUBBORN: unresolvable regional tax surcharge"
    if target in text:
        calc_path.write_text(text.replace(target, stubborn, 1), encoding="utf-8")
    elif stubborn not in text:
        raise RuntimeError("Could not locate clean tax line to inject stubborn conflict")
    _git(repo, "add", "billing_service/calculator.py")
    if _git(repo, "status", "--porcelain"):
        _git(repo, "commit", "-m", "feat(tax): introduce conflicting regional surcharge without policy spec")
    return _git(repo, "rev-parse", "--short=10", "HEAD")


def run_two_scenario_e2e_demo() -> Dict[str, Any]:
    """Run the full 2-scenario E2E git-worktree demonstration in an isolated temp workspace.

    Scenario 1: Inject fixable code bug -> verify catches failure & archives evidence ->
                triage attributes `code_bug` -> isolated `git worktree` on `autofix/...` ->
                adapter repairs bug -> re-verify passes 100% -> ticket enters `pending_review`
                with unified diff while `main` remains untouched.
    Scenario 2: Inject stubborn unfixable conflict -> repeated failures hit
                `max_attempts_per_fingerprint` -> Circuit Breaker trips -> ticket transitions
                to `circuit_broken`, subsequent cycle burns 0 tokens, decision summary generated.
    """
    with tempfile.TemporaryDirectory(prefix="self-heal-e2e-") as tmp_root:
        root = Path(tmp_root)
        repo = materialize_demo_repo(root / "demo_repo")
        state_dir = root / "state"

        # Prefer repo's harness.yaml copied from canonical template, overriding state/breaker settings cleanly.
        cfg_file = repo / "harness.yaml"
        if cfg_file.is_file():
            loaded = load_config(cfg_file)
            config = HarnessConfig(
                project_name=loaded.project_name,
                state_dir=str(state_dir),
                worktree_dir=str(state_dir / "worktrees"),
                base_ref="HEAD",
                adapter="demo",
                checks=loaded.checks,
                guardrails=loaded.guardrails,
                circuit_breaker=CircuitBreakerConfig(
                    max_attempts_per_fingerprint=2,
                    cooldown_seconds=0.0,
                    max_total_dispatches=6,
                    escalate_on_post_fix_recurrence=True,
                    recurrence_escalation_threshold=4,
                ),
                keep_worktree_for_review=True,
                commit_verified_fix=True,
            )
        else:
            config = build_demo_config(state_dir=str(state_dir))

        orchestrator = HarnessOrchestrator(
            config=config,
            repo_root=repo,
            state_dir=state_dir,
            adapter=RuleBasedDemoAdapter(),
        )

        # Baseline green verification
        baseline_bundle = orchestrator.run_verify(metadata={"phase": "baseline_green"})

        # --- SCENARIO 1: Auto-fixable code bug ---
        main_sha_before_s1 = inject_fixable_bug(repo)
        s1_cycle: CycleReport = orchestrator.run_heal_cycle(metadata={"scenario": "1_fixable_code_bug"})
        main_sha_after_s1 = _git(repo, "rev-parse", "--short=10", "HEAD")
        main_branch_after_s1 = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        main_status_after_s1 = _git(repo, "status", "--porcelain")
        s1_outcome = s1_cycle.outcomes[0]
        s1_ticket = s1_outcome.ticket

        # Clean up Scenario 1 bug on main so Scenario 2 isolates the stubborn conflict cleanly.
        restore_clean_calculator(repo)

        # --- SCENARIO 2: Stubborn conflict -> Circuit Breaker trips ---
        main_sha_before_s2 = inject_stubborn_conflict(repo)
        s2_cycle_1 = orchestrator.run_heal_cycle(metadata={"scenario": "2_stubborn_attempt_1"})
        s2_cycle_2 = orchestrator.run_heal_cycle(metadata={"scenario": "2_stubborn_attempt_2"})
        s2_cycle_3 = orchestrator.run_heal_cycle(metadata={"scenario": "2_post_trip_guard"})

        s2_outcome_1 = s2_cycle_1.outcomes[0]
        s2_outcome_2 = s2_cycle_2.outcomes[0]
        s2_outcome_3 = s2_cycle_3.outcomes[0]
        s2_ticket = s2_outcome_3.ticket

        main_sha_after_s2 = _git(repo, "rev-parse", "--short=10", "HEAD")
        main_status_after_s2 = _git(repo, "status", "--porcelain")
        ledger_stats = orchestrator.ledger.stats_summary()
        runs = orchestrator.evidence_store.list_runs(limit=20)

        # Sanitized summary (zero temporary or local user home paths exposed!)
        return {
            "baseline": {
                "run_id": baseline_bundle.run_id,
                "status": baseline_bundle.status,
                "passed_checks": baseline_bundle.passed_checks,
                "total_checks": baseline_bundle.total_checks,
            },
            "scenario_1": {
                "name": "Fixable Logic Bug -> Isolated Worktree Auto-Heal -> Pending Review",
                "run_id": s1_cycle.bundle.run_id,
                "verify_status": s1_cycle.bundle.status,
                "triage_category": s1_outcome.triage.category.value,
                "fingerprint": s1_ticket.fingerprint,
                "ticket_id": s1_ticket.ticket_id,
                "ticket_status": s1_ticket.status.value,
                "action_taken": s1_outcome.action_taken,
                "autofix_branch": s1_ticket.branch_name,
                "fix_commit": s1_ticket.fix_commit,
                "reverify_passed": s1_ticket.reverify_passed,
                "reverify_summary": s1_ticket.reverify_summary,
                "fix_summary": s1_ticket.fix_summary,
                "files_changed": list(s1_ticket.diff_stats.files) if s1_ticket.diff_stats else [],
                "lines_added": s1_ticket.diff_stats.lines_added if s1_ticket.diff_stats else 0,
                "lines_removed": s1_ticket.diff_stats.lines_removed if s1_ticket.diff_stats else 0,
                "guardrail_passed": s1_ticket.diff_stats.guardrail_passed if s1_ticket.diff_stats else False,
                "unified_diff": s1_ticket.diff_stats.unified_diff if s1_ticket.diff_stats else "",
                "main_branch_untouched": (
                    main_branch_after_s1 == "main"
                    and main_sha_before_s1 == main_sha_after_s1
                    and main_status_after_s1 == ""
                ),
            },
            "scenario_2": {
                "name": "Stubborn Policy Conflict -> Circuit Breaker Prevents Infinite Loop",
                "fingerprint": s2_ticket.fingerprint,
                "ticket_id": s2_ticket.ticket_id,
                "attempt_1_action": s2_outcome_1.action_taken,
                "attempt_1_status": s2_outcome_1.ticket.status.value,
                "attempt_1_count": s2_outcome_1.ticket.attempts,
                "attempt_2_action": s2_outcome_2.action_taken,
                "attempt_2_status": s2_outcome_2.ticket.status.value,
                "attempt_2_count": s2_outcome_2.ticket.attempts,
                "post_trip_action": s2_outcome_3.action_taken,
                "post_trip_status": s2_outcome_3.ticket.status.value,
                "post_trip_attempts_unchanged": s2_outcome_3.ticket.attempts == s2_outcome_2.ticket.attempts == 2,
                "breaker_is_open": s2_outcome_2.breaker_state.is_open,
                "breaker_trip_layer": s2_outcome_2.breaker_state.trip_layer,
                "decision_summary": s2_ticket.decision_summary,
                "main_branch_untouched": (
                    main_sha_before_s2 == main_sha_after_s2 and main_status_after_s2 == ""
                ),
            },
            "totals": {
                "evidence_bundles_archived": len(runs),
                "total_tickets": ledger_stats["total_tickets"],
                "pending_review": ledger_stats["pending_review"],
                "circuit_broken": ledger_stats["circuit_broken"],
                "total_breaker_trips": ledger_stats["total_breaker_trips"],
                "total_ledger_events": ledger_stats["total_events"],
            },
        }
