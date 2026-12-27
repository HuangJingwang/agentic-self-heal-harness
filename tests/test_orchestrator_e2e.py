"""End-to-end Orchestrator integration tests using real git repositories and worktrees."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.adapters import AdapterContext, RuleBasedDemoAdapter
from self_heal_harness.demo_sandbox import (
    build_demo_config,
    inject_fixable_bug,
    inject_stubborn_conflict,
    materialize_demo_repo,
    run_two_scenario_e2e_demo,
)
from self_heal_harness.models import (
    CheckResult,
    CheckSpec,
    CheckStatus,
    CircuitBreakerConfig,
    DispatchResult,
    GuardrailPolicy,
    HarnessConfig,
    TicketStatus,
)
from self_heal_harness.orchestrator import DirtyWorkspaceError, HarnessOrchestrator


class _GuardrailViolatingAdapter:
    name = "rogue-test-adapter"

    def is_available(self) -> bool:
        return True

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        # Fixes the bug AND illegally edits a forbidden `.env` file.
        calc = context.worktree_path / "billing_service" / "calculator.py"
        calc.write_text(
            calc.read_text(encoding="utf-8").replace(
                "discounted = subtotal * (1.0 + discount_rate)  # BUG: wrong sign",
                "discounted = subtotal * (1.0 - discount_rate)",
            ),
            encoding="utf-8",
        )
        (context.worktree_path / ".env").write_text("LEAK=1\n", encoding="utf-8")
        return DispatchResult(adapter_name=self.name, ok=True, summary="Touched forbidden file")


class OrchestratorE2ETests(unittest.TestCase):
    def test_full_six_stage_fixable_bug_and_human_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            main_sha_before = inject_fixable_bug(repo)

            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state)),
                repo_root=repo,
                state_dir=state,
                adapter=RuleBasedDemoAdapter(),
            )
            report = orch.run_heal_cycle()
            self.assertEqual(report.bundle.status, "failed")
            self.assertEqual(len(report.outcomes), 1)
            oc = report.outcomes[0]
            self.assertEqual(oc.action_taken, "healed_pending_review")
            self.assertEqual(oc.ticket.status, TicketStatus.PENDING_REVIEW)
            self.assertTrue(oc.ticket.reverify_passed)
            self.assertTrue(bool(oc.ticket.fix_commit))
            self.assertIsNotNone(oc.ticket.diff_stats)
            assert oc.ticket.diff_stats is not None
            self.assertIn("-    discounted = subtotal * (1.0 + discount_rate)", oc.ticket.diff_stats.unified_diff)
            self.assertIn("+    discounted = subtotal * (1.0 - discount_rate)", oc.ticket.diff_stats.unified_diff)

            # Main branch remained untouched!
            main_sha_after = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--short=10", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(main_sha_before, main_sha_after)

            # Human approves -> resolved
            approved = orch.approve_ticket(oc.ticket.ticket_id, note="Looks clean, ready to merge")
            self.assertEqual(approved.status, TicketStatus.RESOLVED)

    def test_stubborn_conflict_trips_circuit_breaker_and_stops_dispatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            inject_stubborn_conflict(repo)

            orch = HarnessOrchestrator(
                config=build_demo_config(
                    state_dir=str(state),
                    max_attempts_per_fingerprint=2,
                    cooldown_seconds=0.0,
                ),
                repo_root=repo,
                state_dir=state,
                adapter=RuleBasedDemoAdapter(),
            )

            c1 = orch.run_heal_cycle()
            self.assertEqual(c1.outcomes[0].action_taken, "dispatch_failed")
            self.assertEqual(c1.outcomes[0].ticket.attempts, 1)

            c2 = orch.run_heal_cycle()
            self.assertEqual(c2.outcomes[0].action_taken, "circuit_broken")
            self.assertEqual(c2.outcomes[0].ticket.status, TicketStatus.CIRCUIT_BROKEN)
            self.assertEqual(c2.outcomes[0].ticket.attempts, 2)
            self.assertIn("Human Decision Required", c2.outcomes[0].ticket.decision_summary)

            # Third run must burn ZERO additional dispatch attempts.
            c3 = orch.run_heal_cycle()
            self.assertEqual(c3.outcomes[0].action_taken, "circuit_broken")
            self.assertEqual(c3.outcomes[0].ticket.attempts, 2)

            # Operator resets breaker -> ticket returns to queued
            orch.reset_circuit_breaker(fingerprint=c3.outcomes[0].ticket.fingerprint, note="Operator intervened")
            reloaded = orch.ledger.get_ticket(c3.outcomes[0].ticket.ticket_id)
            assert reloaded is not None
            self.assertEqual(reloaded.status, TicketStatus.QUEUED)

    def test_guardrail_violation_blocks_commit_and_routes_to_needs_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            inject_fixable_bug(repo)

            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state)),
                repo_root=repo,
                state_dir=state,
                adapter=_GuardrailViolatingAdapter(),
            )
            rep = orch.run_heal_cycle()
            oc = rep.outcomes[0]
            self.assertEqual(oc.action_taken, "needs_decision")
            self.assertEqual(oc.ticket.status, TicketStatus.NEEDS_DECISION)
            self.assertEqual(oc.ticket.fix_commit, "")
            self.assertIn(".env", oc.ticket.decision_summary)

    def test_design_escalation_check_skips_agent_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            cfg = HarnessConfig(
                project_name="design-check",
                state_dir=str(state),
                worktree_dir=str(state / "worktrees"),
                guardrails=GuardrailPolicy(),
                circuit_breaker=CircuitBreakerConfig(),
                checks=(
                    CheckSpec(
                        id="arch-policy",
                        kind="shell",
                        name="Policy Invariant",
                        params={
                            "command": [
                                "{python}",
                                "-c",
                                "import sys; print('Unresolvable conflict: policy conflict requires human decision', file=sys.stderr); sys.exit(1)",
                            ]
                        },
                    ),
                ),
            )
            orch = HarnessOrchestrator(config=cfg, repo_root=repo, state_dir=state)
            rep = orch.run_heal_cycle()
            oc = rep.outcomes[0]
            self.assertEqual(oc.action_taken, "needs_decision")
            self.assertEqual(oc.ticket.attempts, 0)
            self.assertEqual(oc.ticket.status, TicketStatus.NEEDS_DECISION)

    def test_two_scenario_e2e_demo_function_invariants(self) -> None:
        result = run_two_scenario_e2e_demo()
        self.assertEqual(result["baseline"]["status"], "passed")
        self.assertEqual(result["scenario_1"]["ticket_status"], "pending_review")
        self.assertTrue(result["scenario_1"]["reverify_passed"])
        self.assertTrue(result["scenario_1"]["main_branch_untouched"])
        self.assertEqual(result["scenario_2"]["attempt_2_status"], "circuit_broken")
        self.assertTrue(result["scenario_2"]["post_trip_attempts_unchanged"])
        self.assertTrue(result["scenario_2"]["main_branch_untouched"])

    def test_dirty_main_workspace_blocked_by_default_and_warns_when_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            (repo / "dirty_uncommitted.txt").write_text("wip\n", encoding="utf-8")

            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state)),
                repo_root=repo,
                state_dir=state,
                adapter=RuleBasedDemoAdapter(),
            )
            with self.assertRaises(DirtyWorkspaceError):
                orch.run_heal_cycle()

            report = orch.run_heal_cycle(allow_dirty=True)
            self.assertEqual(report.bundle.status, "passed")
            self.assertTrue(len(report.warnings) == 1)
            self.assertIn("dirty_uncommitted.txt", report.warnings[0])

    def test_zero_diff_reverify_pass_is_refused(self) -> None:
        class _NoOpAdapter:
            name = "noop"

            def is_available(self) -> bool:
                return True

            def dispatch(self, context: AdapterContext) -> DispatchResult:
                return DispatchResult(adapter_name=self.name, ok=True, summary="Did nothing")

        class _FlakyOnceVerifier:
            def __init__(self) -> None:
                self.calls = 0

            def run_all(self, specs, workspace):
                self.calls += 1
                spec = list(specs)[0]
                if self.calls == 1:
                    return (
                        CheckResult(
                            check_id=spec.id,
                            kind=spec.kind,
                            name=spec.name,
                            status=CheckStatus.FAIL,
                            duration_ms=5.0,
                            summary="AssertionError: transient mismatch",
                        ),
                    )
                return (
                    CheckResult(
                        check_id=spec.id,
                        kind=spec.kind,
                        name=spec.name,
                        status=CheckStatus.PASS,
                        duration_ms=5.0,
                        summary="Passed without edits",
                    ),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            cfg = build_demo_config(state_dir=str(state), max_attempts_per_fingerprint=3)
            orch = HarnessOrchestrator(
                config=cfg,
                repo_root=repo,
                state_dir=state,
                verifier=_FlakyOnceVerifier(),  # type: ignore[arg-type]
                adapter=_NoOpAdapter(),
            )
            rep = orch.run_heal_cycle()
            oc = rep.outcomes[0]
            self.assertEqual(oc.action_taken, "dispatch_failed")
            self.assertEqual(oc.ticket.status, TicketStatus.QUEUED)
            self.assertIn("0 changed files", oc.ticket.last_error)

    def test_regression_reverify_catches_broken_other_required_check(self) -> None:
        class _RegressingAdapter:
            name = "regressing"

            def is_available(self) -> bool:
                return True

            def dispatch(self, context: AdapterContext) -> DispatchResult:
                # Fix discount sign (so unit-tests PASS) BUT drop required `plan_id` (breaks quote-contract)!
                calc = context.worktree_path / "billing_service" / "calculator.py"
                calc.write_text(
                    calc.read_text(encoding="utf-8").replace(
                        "discounted = subtotal * (1.0 + discount_rate)  # BUG: wrong sign",
                        "discounted = subtotal * (1.0 - discount_rate)",
                    ),
                    encoding="utf-8",
                )
                app = context.worktree_path / "billing_service" / "app.py"
                app.write_text(
                    app.read_text(encoding="utf-8").replace('        "plan_id": quote.plan_id,\n', ""),
                    encoding="utf-8",
                )
                return DispatchResult(adapter_name=self.name, ok=True, summary="Fixed discount, broke contract")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            inject_fixable_bug(repo)
            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state), max_attempts_per_fingerprint=3),
                repo_root=repo,
                state_dir=state,
                adapter=_RegressingAdapter(),
            )
            rep = orch.run_heal_cycle()
            oc = rep.outcomes[0]
            self.assertEqual(oc.action_taken, "dispatch_failed")
            self.assertEqual(oc.ticket.status, TicketStatus.QUEUED)
            self.assertEqual(len(oc.reverify_results), 2)
            self.assertFalse(all(r.passed for r in oc.reverify_results))

    def test_stage5_exception_rolls_back_ticket_and_redacts_secrets_and_injects_worktree_prompt(self) -> None:
        secret = "sk-" + "999988887777666655554444"
        seen_prompts = []

        class _CrashingAdapter:
            name = "crashing"

            def is_available(self) -> bool:
                return True

            def dispatch(self, context: AdapterContext) -> DispatchResult:
                seen_prompts.append((context.prompt, str(context.worktree_path.resolve())))
                raise RuntimeError(f"upstream error with {secret}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            inject_fixable_bug(repo)
            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state), max_attempts_per_fingerprint=3),
                repo_root=repo,
                state_dir=state,
                adapter=_CrashingAdapter(),
            )
            rep = orch.run_heal_cycle()
            oc = rep.outcomes[0]
            self.assertEqual(oc.action_taken, "dispatch_failed")
            # Must NEVER remain stuck in RUNNING!
            self.assertEqual(oc.ticket.status, TicketStatus.QUEUED)
            self.assertNotIn(secret, oc.ticket.last_error)
            self.assertIn("[REDACTED:API_KEY]", oc.ticket.last_error)
            self.assertEqual(len(seen_prompts), 1)
            prompt_text, wt_str = seen_prompts[0]
            self.assertIn(f"Working Directory (Isolated Worktree): {wt_str}", prompt_text)

    def test_reflexion_prior_attempt_critique_injected_on_retry(self) -> None:
        seen_prompts = []

        class _FailOnceThenFixAdapter:
            name = "fail-once"

            def is_available(self) -> bool:
                return True

            def dispatch(self, context: AdapterContext) -> DispatchResult:
                seen_prompts.append(context.prompt)
                if len(seen_prompts) == 1:
                    return DispatchResult(
                        adapter_name=self.name,
                        ok=False,
                        summary="first attempt missed discount formula sign",
                    )
                calc = context.worktree_path / "billing_service" / "calculator.py"
                calc.write_text(
                    calc.read_text(encoding="utf-8").replace(
                        "discounted = subtotal * (1.0 + discount_rate)  # BUG: wrong sign",
                        "discounted = subtotal * (1.0 - discount_rate)",
                    ),
                    encoding="utf-8",
                )
                return DispatchResult(adapter_name=self.name, ok=True, summary="fixed on retry")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            inject_fixable_bug(repo)
            orch = HarnessOrchestrator(
                config=build_demo_config(state_dir=str(state), max_attempts_per_fingerprint=3),
                repo_root=repo,
                state_dir=state,
                adapter=_FailOnceThenFixAdapter(),
            )
            rep1 = orch.run_heal_cycle()
            self.assertEqual(rep1.outcomes[0].ticket.status, TicketStatus.QUEUED)
            rep2 = orch.run_heal_cycle()
            self.assertEqual(rep2.outcomes[0].ticket.status, TicketStatus.PENDING_REVIEW)
            self.assertEqual(len(seen_prompts), 2)
            self.assertNotIn("Prior Attempt Critique", seen_prompts[0])
            self.assertIn("Prior Attempt Critique (Attempt #1 Failed", seen_prompts[1])
            self.assertIn("Re-verification failed", seen_prompts[1])


if __name__ == "__main__":
    unittest.main()
