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
    CheckSpec,
    CircuitBreakerConfig,
    DispatchResult,
    GuardrailPolicy,
    HarnessConfig,
    TicketStatus,
)
from self_heal_harness.orchestrator import HarnessOrchestrator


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


if __name__ == "__main__":
    unittest.main()
