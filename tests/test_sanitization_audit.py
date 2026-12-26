"""Tests for scripts/sanitization_audit.py including live self-audit of the entire repository."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_AUDIT_PATH = _REPO_ROOT / "scripts" / "sanitization_audit.py"
_SPEC = importlib.util.spec_from_file_location("sanitization_audit", str(_AUDIT_PATH))
assert _SPEC is not None and _SPEC.loader is not None
_AUDIT = importlib.util.module_from_spec(_SPEC)
sys.modules["sanitization_audit"] = _AUDIT
_SPEC.loader.exec_module(_AUDIT)


class SanitizationAuditTests(unittest.TestCase):
    def test_repository_has_zero_sanitization_findings(self) -> None:
        findings, scanned = _AUDIT.scan_repository(_REPO_ROOT)
        self.assertGreater(scanned, 15)
        self.assertEqual(
            findings,
            [],
            msg="Unexpected sanitization findings:\n" + "\n".join(str(f) for f in findings),
        )

    def test_detects_secrets_home_paths_private_ips_and_internal_domains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dirty = root / "leaked.txt"
            dirty.write_text(
                "\n".join([
                    "key=" + "sk-" + "1234567890abcdefghij1234",
                    "path=" + "/Users/" + "alicecorp" + "/secret/app.py",
                    "host=http://service.acme." + "internal/api",
                    "ip=" + "10." + "24.55.88",
                    "contact=" + "engineer@" + "acmecorp.io",
                    "custom=proprietary_codename_xyz",
                ]) + "\n",
                encoding="utf-8",
            )
            findings, scanned = _AUDIT.scan_repository(root, deny_terms=["proprietary_codename_xyz"])
            self.assertEqual(scanned, 1)
            rules = {f.rule for f in findings}
            self.assertIn("api_sk_token", rules)
            self.assertIn("local_home_path", rules)
            self.assertIn("internal_corp_domain", rules)
            self.assertIn("private_ipv4", rules)
            self.assertIn("non_example_email", rules)
            self.assertIn("custom_denylist", rules)

    def test_safe_placeholder_email_and_loopback_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean = root / "clean.txt"
            clean.write_text(
                "url=http://127.0.0.1:8792\nemail=maintainers@example.com\npath=/Users/example/project\n",
                encoding="utf-8",
            )
            findings, _ = _AUDIT.scan_repository(root)
            self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
