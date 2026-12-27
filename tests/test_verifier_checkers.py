"""Tests for pluggable VerificationRunner and all 4 built-in checkers."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.models import CheckResult, CheckSpec, CheckStatus
from self_heal_harness.verifier import (
    ContractCheck,
    HttpCheck,
    JsonSchemaCheck,
    LogPatternCheck,
    ShellCheck,
    VerificationRunner,
)


class _SampleHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            payload = json.dumps({"status": "ok", "meta": {"version": 2, "ready": True}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path == "/slow":
            time.sleep(0.12)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        self.send_response(500)
        self.end_headers()
        self.wfile.write(b'{"error":"boom"}')


class VerifierCheckersTests(unittest.TestCase):
    def test_shell_check_pass_fail_and_timeout(self) -> None:
        checker = ShellCheck()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ok_spec = CheckSpec(
                id="sh-ok",
                kind="shell",
                name="Echo OK",
                params={"command": [sys.executable, "-c", "print('hello-world')"], "expect_stdout_contains": "hello"},
            )
            ok_res = checker.run(ok_spec, ws)
            self.assertEqual(ok_res.status, CheckStatus.PASS)
            self.assertEqual(ok_res.exit_code, 0)

            fail_spec = CheckSpec(
                id="sh-fail",
                kind="shell",
                name="Exit 2",
                params={"command": [sys.executable, "-c", "import sys; sys.exit(2)"]},
            )
            fail_res = checker.run(fail_spec, ws)
            self.assertEqual(fail_res.status, CheckStatus.FAIL)
            self.assertEqual(fail_res.exit_code, 2)

            to_spec = CheckSpec(
                id="sh-timeout",
                kind="shell",
                name="Timeout",
                timeout_seconds=0.15,
                params={"command": [sys.executable, "-c", "import time; time.sleep(2)"]},
            )
            to_res = checker.run(to_spec, ws)
            self.assertEqual(to_res.status, CheckStatus.FAIL)
            self.assertEqual(to_res.exit_code, 124)

    def test_http_check_status_json_assertions_and_latency(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SampleHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            checker = HttpCheck()
            ws = Path(".")

            pass_spec = CheckSpec(
                id="http-ok",
                kind="http",
                name="Health Probe",
                params={
                    "url": f"http://127.0.0.1:{port}/health",
                    "expected_status": 200,
                    "max_latency_ms": 2000,
                    "required_json_keys": ["status", "meta.version"],
                    "json_assertions": {"status": "ok", "meta.version": 2, "meta.ready": True},
                },
            )
            self.assertEqual(checker.run(pass_spec, ws).status, CheckStatus.PASS)

            mismatch_spec = CheckSpec(
                id="http-bad-assert",
                kind="http",
                name="Wrong Version",
                params={
                    "url": f"http://127.0.0.1:{port}/health",
                    "json_assertions": {"meta.version": 999},
                },
            )
            mismatch_res = checker.run(mismatch_spec, ws)
            self.assertEqual(mismatch_res.status, CheckStatus.FAIL)
            self.assertIn("meta.version", mismatch_res.summary)

            status_fail = CheckSpec(
                id="http-500",
                kind="http",
                name="Server Error",
                params={"url": f"http://127.0.0.1:{port}/fail", "expected_status": 200},
            )
            self.assertEqual(checker.run(status_fail, ws).status, CheckStatus.FAIL)

            slow_fail = CheckSpec(
                id="http-slow",
                kind="http",
                name="Latency Cap",
                params={"url": f"http://127.0.0.1:{port}/slow", "max_latency_ms": 20},
            )
            slow_res = checker.run(slow_fail, ws)
            self.assertEqual(slow_res.status, CheckStatus.FAIL)
            self.assertIn("latency", slow_res.summary.lower())
        finally:
            server.shutdown()
            server.server_close()

    def test_contract_and_json_schema_check_drift_detection(self) -> None:
        self.assertIs(JsonSchemaCheck, ContractCheck)
        checker = ContractCheck()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            baseline = ws / "golden.json"
            baseline.write_text(json.dumps({"id": "1", "count": 5, "active": True}), encoding="utf-8")

            good_spec = CheckSpec(
                id="contract-ok",
                kind="contract",
                name="Valid Contract",
                params={
                    "inline_payload": {"id": "abc", "count": 10, "active": True, "nested": {"tier": "pro"}},
                    "required_fields": ["id", "nested.tier"],
                    "field_types": {"id": "string", "count": "integer", "active": "boolean"},
                    "exact_values": {"nested.tier": "pro"},
                    "forbidden_fields": ["internal_secret"],
                    "baseline_file": "golden.json",
                },
            )
            self.assertEqual(checker.run(good_spec, ws).status, CheckStatus.PASS)

            # Boolean is NOT an integer; forbidden field present; baseline field removed.
            drift_spec = CheckSpec(
                id="contract-drift",
                kind="json_schema",
                name="Drifted Contract",
                params={
                    "inline_payload": {"id": "abc", "count": True, "internal_secret": "oops"},
                    "required_fields": ["id", "currency"],
                    "field_types": {"count": "integer"},
                    "forbidden_fields": ["internal_secret"],
                    "baseline_file": "golden.json",
                },
            )
            drift_res = checker.run(drift_spec, ws)
            self.assertEqual(drift_res.status, CheckStatus.FAIL)
            self.assertIn("currency", drift_res.details["missing_fields"])
            self.assertTrue(any("count" in m for m in drift_res.details["type_mismatches"]))
            self.assertIn("internal_secret", drift_res.details["forbidden_present"])
            self.assertTrue(any("active" in d for d in drift_res.details["baseline_drifts"]))

    def test_log_pattern_check_thresholds_and_excludes(self) -> None:
        checker = LogPatternCheck()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            log_file = ws / "service.log"
            log_file.write_text(
                "\n".join([
                    "INFO startup complete",
                    "ERROR ignored known noise",
                    "ERROR database connection dropped",
                    "FATAL panic in worker",
                ]) + "\n",
                encoding="utf-8",
            )

            fail_spec = CheckSpec(
                id="log-err",
                kind="log_pattern",
                name="Error Log Scan",
                params={
                    "path": "service.log",
                    "patterns": [r"\bERROR\b", r"\bFATAL\b"],
                    "exclude_patterns": ["known noise"],
                    "max_matches": 1,
                },
            )
            res = checker.run(fail_spec, ws)
            self.assertEqual(res.status, CheckStatus.FAIL)
            self.assertEqual(res.details["match_count"], 2)

            pass_spec = CheckSpec(
                id="log-ok",
                kind="log_pattern",
                name="Threshold OK",
                params={
                    "path": "service.log",
                    "patterns": [r"\bFATAL\b"],
                    "max_matches": 1,
                },
            )
            self.assertEqual(checker.run(pass_spec, ws).status, CheckStatus.PASS)

            missing_skip = CheckSpec(
                id="log-missing",
                kind="log_pattern",
                name="Optional Log",
                params={"path": "nope.log", "patterns": ["ERROR"], "fail_if_missing": False},
            )
            self.assertEqual(checker.run(missing_skip, ws).status, CheckStatus.SKIP)

    def test_custom_checker_registration_and_unknown_kind(self) -> None:
        class AlwaysWarnChecker:
            kind = "custom_warn"

            def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
                return CheckResult(spec.id, self.kind, spec.name, CheckStatus.WARN, 0.2, "advisory warning")

        runner = VerificationRunner()
        runner.register("custom_warn", AlwaysWarnChecker())
        self.assertIn("custom_warn", runner.registered_kinds())

        results = runner.run_all(
            (
                CheckSpec("w1", "custom_warn", "Advisory"),
                CheckSpec("u1", "nonexistent_kind", "Bad Kind"),
            ),
            ".",
        )
        self.assertEqual(results[0].status, CheckStatus.WARN)
        self.assertTrue(results[0].passed)
        self.assertEqual(results[1].status, CheckStatus.ERROR)
        self.assertTrue(results[1].failed)

    def test_contract_check_file_and_command_sources(self) -> None:
        checker = ContractCheck()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            data_file = ws / "payload.json"
            data_file.write_text(json.dumps({"version": "1.0", "ok": True}), encoding="utf-8")

            file_spec = CheckSpec(
                id="contract-file",
                kind="contract",
                name="File Contract",
                params={
                    "source_file": "payload.json",
                    "required_fields": ["version", "ok"],
                    "field_types": {"version": "string", "ok": "boolean"},
                },
            )
            self.assertEqual(checker.run(file_spec, ws).status, CheckStatus.PASS)

            cmd_spec = CheckSpec(
                id="contract-cmd",
                kind="contract",
                name="Command Contract",
                params={
                    "command": ["{python}", "-c", 'import json; print(json.dumps({"total": 12.5}))'],
                    "field_types": {"total": "number"},
                },
            )
            self.assertEqual(checker.run(cmd_spec, ws).status, CheckStatus.PASS)

    def test_shell_check_blocks_cwd_escaping_workspace(self) -> None:
        checker = ShellCheck()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            spec_rel = CheckSpec(
                id="escape-rel",
                kind="shell",
                name="Escape Relative",
                params={"command": [sys.executable, "-c", "print('ok')"], "cwd": ".."},
            )
            res = checker.run(spec_rel, ws)
            self.assertEqual(res.status, CheckStatus.ERROR)
            self.assertIn("escapes workspace", res.summary)

    def test_http_check_expected_status_string_and_csv(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SampleHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            checker = HttpCheck()
            spec_str = CheckSpec(
                id="http-str-status",
                kind="http",
                name="String Status",
                params={"url": f"http://127.0.0.1:{port}/health", "expected_status": "200"},
            )
            self.assertEqual(checker.run(spec_str, Path(".")).status, CheckStatus.PASS)

            spec_csv = CheckSpec(
                id="http-csv-status",
                kind="http",
                name="CSV Status",
                params={"url": f"http://127.0.0.1:{port}/health", "expected_status": "200, 201"},
            )
            self.assertEqual(checker.run(spec_csv, Path(".")).status, CheckStatus.PASS)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
