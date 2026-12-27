"""Tests for deterministic TriageEngine normalization, fingerprinting, and classification."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Dict

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.models import CheckResult, CheckStatus, FailureCategory
from self_heal_harness.triage import TriageEngine, extract_affected_files, normalize_failure_text


class _StubHistory:
    def __init__(self, data: Dict[str, Dict[str, int]]) -> None:
        self._data = data

    def fingerprint_history(self, fingerprint: str) -> Dict[str, int]:
        return self._data.get(fingerprint, {"occurrences": 0, "dispatches": 0, "resolved_count": 0})


class TriageEngineTests(unittest.TestCase):
    def test_fingerprint_is_stable_across_volatile_noise(self) -> None:
        engine = TriageEngine()
        r1 = CheckResult(
            check_id="unit-tests",
            kind="shell",
            name="Unit",
            status=CheckStatus.FAIL,
            duration_ms=25.0,
            summary="Failed in 0.041s",
            stderr=(
                "2026-12-26T10:00:01Z req=11111111-2222-3333-4444-555555555555 "
                'File "/tmp/run-aaa/billing_service/calculator.py", line 42\n'
                "AssertionError: 33.0 != 27.0 at 0x7f9a12345678 on 127.0.0.1:54321"
            ),
        )
        r2 = CheckResult(
            check_id="unit-tests",
            kind="shell",
            name="Unit",
            status=CheckStatus.FAIL,
            duration_ms=99.0,
            summary="Failed in 1.250s",
            stderr=(
                "2026-12-27T18:55:19Z req=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee "
                'File "/tmp/run-zzz/billing_service/calculator.py", line 47\n'
                "AssertionError: 33.0 != 27.0 at 0x7f11deadbeef on 127.0.0.1:61002"
            ),
        )
        d1 = engine.triage(r1)
        d2 = engine.triage(r2)
        self.assertEqual(d1.fingerprint.digest, d2.fingerprint.digest)
        self.assertEqual(d1.category, FailureCategory.CODE_BUG)
        self.assertTrue(d1.should_auto_heal)

    def test_classify_all_five_categories(self) -> None:
        engine = TriageEngine()

        cases = [
            (
                CheckResult("c1", "shell", "Bug", CheckStatus.FAIL, 1.0, "AssertionError: 5 != 6"),
                FailureCategory.CODE_BUG,
                True,
                "auto_heal",
            ),
            (
                CheckResult("c2", "contract", "Schema", CheckStatus.FAIL, 1.0, "Contract drift detected: missing fields: currency"),
                FailureCategory.CONTRACT_DRIFT,
                True,
                "auto_heal",
            ),
            (
                CheckResult("c3", "http", "Health", CheckStatus.FAIL, 1.0, "HTTP probe failed: Connection refused"),
                FailureCategory.FLAKY_ENV,
                False,
                "retry_verify",
            ),
            (
                CheckResult("c4", "shell", "Config", CheckStatus.FAIL, 1.0, "Invalid configuration: missing environment variable DB_URL"),
                FailureCategory.CONFIG_ERROR,
                True,
                "auto_heal",
            ),
            (
                CheckResult("c5", "shell", "Policy", CheckStatus.FAIL, 1.0, "Unresolvable conflict: policy conflict requires human decision"),
                FailureCategory.DESIGN_ESCALATION,
                False,
                "escalate_human",
            ),
        ]
        for result, exp_cat, exp_auto, exp_action in cases:
            decision = engine.triage(result)
            self.assertEqual(decision.category, exp_cat, msg=result.check_id)
            self.assertEqual(decision.should_auto_heal, exp_auto, msg=result.check_id)
            self.assertEqual(decision.recommended_action, exp_action, msg=result.check_id)

    def test_post_fix_recurrence_escalates_to_design_escalation(self) -> None:
        engine = TriageEngine(escalate_on_post_fix_recurrence=True)
        fail = CheckResult("c1", "shell", "Bug", CheckStatus.FAIL, 1.0, "AssertionError: total mismatch")
        fp = engine.triage(fail).fingerprint.digest

        hist = _StubHistory({fp: {"occurrences": 2, "dispatches": 1, "resolved_count": 1}})
        decision = engine.triage(fail, history_provider=hist)
        self.assertEqual(decision.category, FailureCategory.DESIGN_ESCALATION)
        self.assertFalse(decision.should_auto_heal)
        self.assertEqual(decision.recommended_action, "escalate_human")

    def test_high_historical_occurrence_escalates(self) -> None:
        engine = TriageEngine(escalation_occurrence_threshold=3)
        fail = CheckResult("c1", "shell", "Bug", CheckStatus.FAIL, 1.0, "ValueError: bad rate")
        fp = engine.triage(fail).fingerprint.digest

        hist = _StubHistory({fp: {"occurrences": 3, "dispatches": 2, "resolved_count": 0}})
        decision = engine.triage(fail, history_provider=hist)
        self.assertEqual(decision.category, FailureCategory.DESIGN_ESCALATION)
        self.assertFalse(decision.should_auto_heal)

    def test_extract_affected_files_and_normalization_helpers(self) -> None:
        trace = 'Traceback:\n  File "billing_service/calculator.py", line 38\n  at src/worker.ts:12'
        files = extract_affected_files(trace)
        self.assertIn("billing_service/calculator.py", files)
        self.assertIn("src/worker.ts", files)
        self.assertNotIn("38", normalize_failure_text("Error on line 38 at 2026-01-01T12:00:00Z"))

    def test_assertion_error_mentioning_timeout_is_classified_as_code_bug(self) -> None:
        engine = TriageEngine()
        res = CheckResult(
            check_id="unit-tests",
            kind="shell",
            name="Timeout Config Test",
            status=CheckStatus.FAIL,
            duration_ms=15.0,
            exit_code=1,
            summary="FAIL: test_timeout_validation",
            stderr="Traceback (most recent call last):\n  File 'tests/test_cfg.py', line 12\nAssertionError: timeout 5 != 10",
        )
        decision = engine.triage(res)
        self.assertEqual(decision.category, FailureCategory.CODE_BUG)
        self.assertTrue(decision.should_auto_heal)

    def test_windows_paths_normalize_to_same_fingerprint_as_posix(self) -> None:
        engine = TriageEngine()
        posix_path = "/Users/" + "alice" + "/repo/billing_service/calculator.py"
        win_path = "C:\\Users\\" + "bob" + "\\repo\\billing_service\\calculator.py"
        posix_res = CheckResult(
            check_id="unit-tests",
            kind="shell",
            name="Unit",
            status=CheckStatus.FAIL,
            duration_ms=10.0,
            stderr=f'File "{posix_path}", line 42\nAssertionError: 1 != 2',
        )
        win_res = CheckResult(
            check_id="unit-tests",
            kind="shell",
            name="Unit",
            status=CheckStatus.FAIL,
            duration_ms=10.0,
            stderr=f'File "{win_path}", line 42\nAssertionError: 1 != 2',
        )
        self.assertEqual(
            engine.triage(posix_res).fingerprint.digest,
            engine.triage(win_res).fingerprint.digest,
        )
        files = extract_affected_files(win_res.stderr)
        self.assertTrue(any(f.endswith("billing_service/calculator.py") for f in files))


if __name__ == "__main__":
    unittest.main()
