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

    def test_detects_extended_secret_rules_and_enforces_scoped_exemptions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "secrets_and_exemptions.txt"
            sample.write_text(
                "\n".join(
                    [
                        "google=" + "AIza" + "SyA1234567890abcdef1234567890ABCDEF",
                        "slack=" + "xoxb-" + "1234567890-abcdef123456",
                        "db=" + "postgres://" + "dbadmin:supersecret" + "@" + "example.com:5432/prod",
                        "pypi=" + "pypi-" + "AgEIcHlwaS5vcmcCJD1234567890abcdef",
                        "npm=" + "npm_" + "1234567890abcdefghij1234567890",
                        # Bare sanitize-allow must NOT suppress findings
                        "ip=" + "10." + "1.2.3  # sanitize-allow",
                        # Scoped exemption suppresses ONLY private_ipv4, NOT api_sk_token on same line
                        "ip=" + "10." + "1.2.4 key=" + "sk-" + "1234567890abcdefghij9999  # sanitize-allow:private_ipv4",
                        # Properly scoped exemption suppresses private_ipv4 cleanly
                        "ip=" + "10." + "1.2.5  # sanitize-allow:private_ipv4",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            findings, _ = _AUDIT.scan_repository(root)
            by_line = {}
            for f in findings:
                by_line.setdefault(f.line, set()).add(f.rule)

            self.assertIn("google_api_key", by_line.get(1, set()))
            self.assertIn("slack_token", by_line.get(2, set()))
            self.assertIn("db_url_credentials", by_line.get(3, set()))
            self.assertIn("pypi_token", by_line.get(4, set()))
            self.assertIn("npm_token", by_line.get(5, set()))
            # Line 6 bare sanitize-allow did NOT suppress private_ipv4
            self.assertIn("private_ipv4", by_line.get(6, set()))
            # Line 7 suppressed private_ipv4, still flagged api_sk_token
            self.assertNotIn("private_ipv4", by_line.get(7, set()))
            self.assertIn("api_sk_token", by_line.get(7, set()))
            # Line 8 cleanly exempted
            self.assertNotIn(8, by_line)


if __name__ == "__main__":
    unittest.main()
