"""Tests for SecretRedactor and immutable EvidenceStore."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.evidence import EvidenceStore
from self_heal_harness.models import CheckResult, CheckStatus
from self_heal_harness.redactor import SecretRedactor


class RedactorAndEvidenceTests(unittest.TestCase):
    def test_secret_redactor_scrubs_tokens_keys_and_home_paths(self) -> None:
        redactor = SecretRedactor()
        fake_sk = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        fake_gh = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
        fake_bearer = "Bearer " + "AbCdEfGhIjKlMnOpQrStUvWx"
        fake_home = "/Users/" + "devperson" + "/workspace/app.py"
        fake_pem = (
            "-----BEGIN RSA " + "PRIVATE KEY-----\n"
            "MIIBOgIBAAJBALeFakeKeyMaterial\n"
            "-----END RSA " + "PRIVATE KEY-----"
        )
        raw = f"auth={fake_bearer}\nkey={fake_sk}\ngh={fake_gh}\npath={fake_home}\n{fake_pem}\n"
        redacted = redactor.redact_text(raw)

        self.assertNotIn(fake_sk, redacted)
        self.assertNotIn(fake_gh, redacted)
        self.assertNotIn("AbCdEfGhIjKlMnOpQrStUvWx", redacted)
        self.assertNotIn("devperson", redacted)
        self.assertNotIn("MIIBOgIBAAJBALeFakeKeyMaterial", redacted)
        self.assertIn("<HOME>/workspace/app.py", redacted)
        self.assertIn("[REDACTED:PRIVATE_KEY]", redacted)

    def test_secret_redactor_scrubs_extended_tokens_and_db_urls(self) -> None:
        redactor = SecretRedactor()
        fake_google = "AIza" + "SyB1234567890abcdef1234567890ABCDEF"
        fake_slack = "xoxb-" + "9876543210-abcdef123456"
        fake_pypi = "pypi-" + "AgEIcHlwaS5vcmcCJD1234567890abcdef"
        fake_npm = "npm_" + "1234567890abcdefghij1234567890"
        fake_pg = "postgres://" + "svcuser:topsecret" + "@" + "example.com:5432/app"
        raw = f"{fake_google}\n{fake_slack}\n{fake_pypi}\n{fake_npm}\n{fake_pg}\n"
        cleaned = redactor.redact_text(raw)
        for token in (fake_google, fake_slack, fake_pypi, fake_npm, "topsecret"):
            self.assertNotIn(token, cleaned)
        self.assertIn("[REDACTED:GOOGLE_KEY]", cleaned)
        self.assertIn("[REDACTED:SLACK_TOKEN]", cleaned)
        self.assertIn("[REDACTED:PYPI_TOKEN]", cleaned)
        self.assertIn("[REDACTED:NPM_TOKEN]", cleaned)
        self.assertIn("[REDACTED:USER]:[REDACTED:PASS]@", cleaned)

    def test_secret_redactor_scrubs_nested_dict_values(self) -> None:
        redactor = SecretRedactor()
        payload = {
            "headers": {"Authorization": "token-value-123456", "Content-Type": "application/json"},
            "nested": {"api_key": "secret-value-999999", "safe": "hello"},
        }
        cleaned = redactor.redact_value(payload)
        self.assertEqual(cleaned["headers"]["Authorization"], "[REDACTED]")
        self.assertEqual(cleaned["headers"]["Content-Type"], "application/json")
        self.assertEqual(cleaned["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["safe"], "hello")

    def test_evidence_store_archives_immutable_redacted_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EvidenceStore(tmp)
            fake_token = "sk-" + "1234567890abcdef12345678"
            results = (
                CheckResult(
                    check_id="unit-tests",
                    kind="shell",
                    name="Unit Tests",
                    status=CheckStatus.FAIL,
                    duration_ms=42.3,
                    summary=f"Failed while using {fake_token}",
                    exit_code=1,
                    stdout=f"token={fake_token}\nAssertionError: 1 != 2",
                    stderr="Traceback at /Users/" + "someone" + "/repo/a.py",
                    artifacts={"trace.txt": f"Bearer {'X' * 24}"},
                ),
            )
            bundle = store.archive(results, run_id="run-test-001")
            bdir = Path(bundle.bundle_dir)

            self.assertEqual(bundle.status, "failed")
            self.assertTrue((bdir / "manifest.json").is_file())
            self.assertTrue((bdir / "checks.json").is_file())
            self.assertTrue((bdir / "summary.md").is_file())
            self.assertTrue((bdir / "artifacts" / "unit-tests.stdout.txt").is_file())

            # Verify redaction happened on disk
            for path in bdir.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="utf-8")
                    self.assertNotIn(fake_token, text)
                    self.assertNotIn("someone", text)
                    self.assertNotIn("X" * 24, text)

            # Immutability check: archiving duplicate run_id must fail
            with self.assertRaises(FileExistsError):
                store.archive(results, run_id="run-test-001")

    def test_evidence_store_history_and_compare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EvidenceStore(tmp)
            r1 = (
                CheckResult("c1", "shell", "C1", CheckStatus.PASS, 10.0, "ok"),
                CheckResult("c2", "http", "C2", CheckStatus.FAIL, 20.0, "500"),
            )
            r2 = (
                CheckResult("c1", "shell", "C1", CheckStatus.FAIL, 15.0, "boom"),
                CheckResult("c2", "http", "C2", CheckStatus.PASS, 18.0, "200"),
            )
            r3 = (
                CheckResult("c1", "shell", "C1", CheckStatus.PASS, 9.0, "ok"),
                CheckResult("c2", "http", "C2", CheckStatus.PASS, 12.0, "ok"),
            )
            store.archive(r1, run_id="run-20260101-000001-aaaaaa")
            store.archive(r2, run_id="run-20260101-000002-bbbbbb")
            store.archive(r3, run_id="run-20260101-000003-cccccc")

            listed = store.list_runs(limit=10)
            self.assertEqual([m["run_id"] for m in listed], [
                "run-20260101-000003-cccccc",
                "run-20260101-000002-bbbbbb",
                "run-20260101-000001-aaaaaa",
            ])
            latest_green = store.latest_passed()
            self.assertIsNotNone(latest_green)
            assert latest_green is not None
            self.assertEqual(latest_green.run_id, "run-20260101-000003-cccccc")

            diff = store.compare("run-20260101-000001-aaaaaa", "run-20260101-000002-bbbbbb")
            self.assertEqual(diff["new_failures"], ["c1"])
            self.assertEqual(diff["recovered"], ["c2"])
            self.assertEqual(diff["duration_delta_ms"], 3.0)

    def test_read_artifact_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EvidenceStore(tmp)
            secret_outside = Path(tmp) / "outside.txt"
            secret_outside.write_text("top-secret", encoding="utf-8")
            store.archive(
                (CheckResult("c1", "shell", "C1", CheckStatus.PASS, 1.0, "ok", stdout="hello"),),
                run_id="run-safe-1",
            )
            self.assertEqual(store.read_artifact("run-safe-1", "artifacts/c1.stdout.txt"), "hello")
            self.assertIsNone(store.read_artifact("run-safe-1", "../../outside.txt"))
            self.assertIsNone(store.get_bundle("../escape"))


if __name__ == "__main__":
    unittest.main()
