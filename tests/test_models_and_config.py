"""Tests for immutable domain models and zero-dependency YAML/JSON config loader."""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.config import init_workspace_config, load_config, parse_simple_yaml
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
)


class ModelsAndConfigTests(unittest.TestCase):
    def test_models_are_immutable(self) -> None:
        spec = CheckSpec(id="c1", kind="shell", name="Unit Tests")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.name = "Mutated"  # type: ignore[misc]

        ticket = HealTicket(
            ticket_id="TKT-1",
            fingerprint="abc123",
            check_id="c1",
            title="Test fail",
            category=FailureCategory.CODE_BUG,
            status=TicketStatus.QUEUED,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ticket.status = TicketStatus.RESOLVED  # type: ignore[misc]

    def test_round_trip_serialization_for_all_contracts(self) -> None:
        spec = CheckSpec(id="chk-1", kind="shell", name="Unit", params={"command": ["echo", "ok"]}, tags=("fast",))
        self.assertEqual(CheckSpec.from_dict(spec.to_dict()), spec)

        res = CheckResult(
            check_id="chk-1",
            kind="shell",
            name="Unit",
            status=CheckStatus.PASS,
            duration_ms=12.5,
            summary="ok",
            exit_code=0,
            stdout="ok\n",
        )
        self.assertEqual(CheckResult.from_dict(res.to_dict()), res)

        bundle = EvidenceBundle(
            run_id="run-1",
            created_at="2026-01-01T00:00:00Z",
            status="passed",
            total_checks=1,
            passed_checks=1,
            failed_checks=0,
            skipped_checks=0,
            duration_ms=12.5,
            checks=(res,),
            content_digest="deadbeef",
        )
        self.assertEqual(EvidenceBundle.from_dict(bundle.to_dict()), bundle)

        fp = FailureFingerprint("fp1", "chk-1", FailureCategory.CODE_BUG, "sig", "sample")
        td = TriageDecision(fp, FailureCategory.CODE_BUG, 0.9, True, "auto_heal", "looks like bug", 1, 0, ("a.py",))
        self.assertEqual(TriageDecision.from_dict(td.to_dict()), td)

        diff = DiffStats(files=("a.py",), lines_added=2, lines_removed=1, guardrail_passed=True, unified_diff="+x")
        tk = HealTicket(
            ticket_id="TKT-1",
            fingerprint="fp1",
            check_id="chk-1",
            title="Bug",
            category=FailureCategory.CODE_BUG,
            status=TicketStatus.PENDING_REVIEW,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:01Z",
            diff_stats=diff,
        )
        self.assertEqual(HealTicket.from_dict(tk.to_dict()), tk)

        ev = LedgerEvent("evt-1", "2026-01-01T00:00:00Z", 100.0, "transition", "TKT-1", "fp1", "queued", "running")
        self.assertEqual(LedgerEvent.from_dict(ev.to_dict()), ev)

        cb_state = CircuitBreakerState(is_open=True, trip_layer="global_budget", reason="exhausted", remaining_global_budget=0)
        self.assertEqual(CircuitBreakerState.from_dict(cb_state.to_dict()), cb_state)

        disp = DispatchResult(adapter_name="demo", ok=True, summary="fixed", modified_files=("a.py",))
        self.assertEqual(DispatchResult.from_dict(disp.to_dict()), disp)

        cfg = HarnessConfig(
            project_name="svc",
            checks=(spec,),
            guardrails=GuardrailPolicy(max_files=3),
            circuit_breaker=CircuitBreakerConfig(max_attempts_per_fingerprint=2),
        )
        self.assertEqual(HarnessConfig.from_dict(cfg.to_dict()), cfg)

    def test_parse_simple_yaml_nested_structures(self) -> None:
        raw = """
        # Comment line
        project_name: payment-api
        keep_worktree_for_review: true
        circuit_breaker:
          max_attempts_per_fingerprint: 3
          cooldown_seconds: 15.5
        checks:
          - id: unit-tests
            kind: shell
            name: "Run Unit Tests"
            params:
              command: ["python3", "-m", "unittest"]
              env: {CI: "1"}
          - id: api-contract
            kind: contract
            name: Contract Check
            params:
              required_fields:
                - status
                - version
        """
        parsed = parse_simple_yaml(raw)
        self.assertEqual(parsed["project_name"], "payment-api")
        self.assertTrue(parsed["keep_worktree_for_review"])
        self.assertEqual(parsed["circuit_breaker"]["max_attempts_per_fingerprint"], 3)
        self.assertEqual(parsed["circuit_breaker"]["cooldown_seconds"], 15.5)
        self.assertEqual(len(parsed["checks"]), 2)
        self.assertEqual(parsed["checks"][0]["params"]["command"], ["python3", "-m", "unittest"])
        self.assertEqual(parsed["checks"][1]["params"]["required_fields"], ["status", "version"])

    def test_load_demo_service_yaml_config(self) -> None:
        demo_cfg = Path(__file__).resolve().parents[1] / "examples" / "demo_service" / "harness.yaml"
        cfg = load_config(demo_cfg)
        self.assertEqual(cfg.project_name, "billing-demo-service")
        self.assertEqual(len(cfg.checks), 2)
        self.assertEqual(cfg.checks[0].id, "unit-tests")
        self.assertEqual(cfg.checks[1].kind, "contract")
        self.assertEqual(cfg.circuit_breaker.max_attempts_per_fingerprint, 2)

    def test_load_json_config_and_init_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = init_workspace_config(root, project_name="alpha-svc")
            self.assertTrue(cfg_path.is_file())
            self.assertTrue((root / ".self-heal").is_dir())
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.project_name, "alpha-svc")

            json_path = root / "harness.json"
            json_path.write_text(json.dumps({"project_name": "beta-svc", "checks": []}), encoding="utf-8")
            self.assertEqual(load_config(json_path).project_name, "beta-svc")


if __name__ == "__main__":
    unittest.main()
