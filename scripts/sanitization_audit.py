#!/usr/bin/env python3
"""Repository sanitization & secret-leakage audit scanner (zero external dependencies).

Scans tracked/source files for:
  - Private keys, cloud/VCS/package/Slack tokens, DB URLs with credentials, JWTs, Bearer/API credentials
  - Local developer machine home paths (/Users/<user>/, /home/<user>/, C:\\Users\\<user>\\)
  - Private RFC1918 IPv4 addresses (10/8, 172.16/12, 192.168/16)
  - Internal corporate/intranet domains (.corp, .internal, .intranet, .lan, .private)
  - Real email addresses outside safe RFC2606 example domains
  - Optional custom forbidden terms supplied via `--deny`, `--blocklist`, or `HARNESS_SANITIZE_DENY`

Per-rule inline exemptions MUST explicitly specify the rule name:
    `# sanitize-allow:<rule_name>` (bare `sanitize-allow` without a rule name is ignored).

Usage:
    python3 scripts/sanitization_audit.py
    python3 scripts/sanitization_audit.py --root . --json
    HARNESS_SANITIZE_DENY="term1,term2" python3 scripts/sanitization_audit.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Pattern, Sequence, Set, Tuple

SKIP_DIRS: Set[str] = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    ".self-heal",
    ".self-heal-studio-demo",
    "dist",
    "build",
    "node_modules",
}

SKIP_SUFFIXES: Set[str] = {
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".whl",
}

SAFE_EMAIL_DOMAINS: Set[str] = {
    "example.com",
    "example.org",
    "example.net",
    "localhost",
    "users.noreply.github.com",
}

SAFE_PLACEHOLDER_USERS: Set[str] = {
    "example",
    "username",
    "user",
    "developer",
    "runner",
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")

# Require explicit rule-scoped exemption comments: `# sanitize-allow:<rule_name>` (or comma-separated rules).
_ALLOW_COMMENT_RE = re.compile(r"(?:#|//|<!--)\s*sanitize-allow:([A-Za-z0-9_,-]+)")

_RULES: Tuple[Tuple[str, Pattern[str], str], ...] = (
    (
        "private_key_header",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Private key block header detected",
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "AWS access key ID pattern detected",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "Google API key ('AIza...') pattern detected",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        "Slack API token ('xox*-...') pattern detected",
    ),
    (
        "pypi_token",
        re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
        "PyPI API token ('pypi-...') pattern detected",
    ),
    (
        "npm_token",
        re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
        "npm access token ('npm_...') pattern detected",
    ),
    (
        "db_url_credentials",
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps)://[^:@/\s]+:[^@/\s]+@[^\s\"']+"
        ),
        "Database/broker URL with embedded credentials detected",
    ),
    (
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "GitHub personal/app token pattern detected",
    ),
    (
        "gitlab_token",
        re.compile(r"\bgl(?:pat|sa)_[A-Za-z0-9_-]{12,}\b"),
        "GitLab token pattern detected",
    ),
    (
        "api_sk_token",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
        "API secret key ('sk-...') pattern detected",
    ),
    (
        "jwt_literal",
        re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"),
        "Hardcoded JWT literal detected",
    ),
    (
        "bearer_literal",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
        "Hardcoded Bearer token detected",
    ),
    (
        "local_home_path",
        re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)([A-Za-z][A-Za-z0-9._-]{1,31})(?:/|\\)"),
        "Local developer home path detected",
    ),
    (
        "private_ipv4",
        re.compile(
            r"\b(?:10\.(?:\d{1,3}\.){2}\d{1,3}|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"
        ),
        "Private RFC1918 IPv4 address detected",
    ),
    (
        "internal_corp_domain",
        re.compile(r"\b[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.(?:corp|internal|intranet|lan|private)\b"),
        "Internal/corporate domain name detected",
    ),
)


@dataclass(frozen=True)
class AuditFinding:
    file: str
    line: int
    rule: str
    message: str
    snippet: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "file": self.file,
            "line": self.line,
            "rule": self.rule,
            "message": self.message,
            "snippet": self.snippet,
        }


def _allowed_rules_for_line(line: str) -> Set[str]:
    allowed: Set[str] = set()
    for match in _ALLOW_COMMENT_RE.finditer(line):
        for token in match.group(1).split(","):
            rule = token.strip()
            if rule:
                allowed.add(rule)
    return allowed


def iter_candidate_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info"))
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in SKIP_SUFFIXES:
                continue
            yield fpath


def _is_binary(sample: bytes) -> bool:
    return b"\x00" in sample


def scan_repository(
    root: Path,
    *,
    deny_terms: Sequence[str] = (),
) -> Tuple[List[AuditFinding], int]:
    """Scan all text files under `root` and return `(findings, files_scanned)`."""
    resolved_root = root.resolve()
    normalized_terms = [t.strip().lower() for t in deny_terms if t and t.strip()]
    findings: List[AuditFinding] = []
    files_scanned = 0

    for fpath in iter_candidate_files(resolved_root):
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if _is_binary(raw[:4096]):
            continue
        files_scanned += 1
        rel = str(fpath.relative_to(resolved_root))
        text = raw.decode("utf-8", errors="replace")

        for line_no, line in enumerate(text.splitlines(), start=1):
            allowed_rules = _allowed_rules_for_line(line)

            for rule_name, rx, msg in _RULES:
                if rule_name in allowed_rules:
                    continue
                match = rx.search(line)
                if not match:
                    continue
                if rule_name == "local_home_path":
                    captured_user = match.group(1).lower()
                    if captured_user in SAFE_PLACEHOLDER_USERS:
                        continue
                findings.append(
                    AuditFinding(
                        file=rel,
                        line=line_no,
                        rule=rule_name,
                        message=msg,
                        snippet=line.strip()[:160],
                    )
                )

            if "non_example_email" not in allowed_rules:
                for em in _EMAIL_RE.finditer(line):
                    domain = em.group(1).lower()
                    if domain not in SAFE_EMAIL_DOMAINS:
                        findings.append(
                            AuditFinding(
                                file=rel,
                                line=line_no,
                                rule="non_example_email",
                                message=f"Email outside safe example domains: @{domain}",
                                snippet=line.strip()[:160],
                            )
                        )

            if normalized_terms and "custom_denylist" not in allowed_rules:
                lower_line = line.lower()
                for term in normalized_terms:
                    if term in lower_line:
                        findings.append(
                            AuditFinding(
                                file=rel,
                                line=line_no,
                                rule="custom_denylist",
                                message="Matched custom denylist term",
                                snippet=line.strip()[:160],
                            )
                        )

    return findings, files_scanned


def _load_deny_terms(args: argparse.Namespace) -> List[str]:
    terms: List[str] = []
    for item in args.deny or ():
        terms.extend(part.strip() for part in str(item).split(",") if part.strip())
    env_raw = os.environ.get("HARNESS_SANITIZE_DENY", "")
    if env_raw:
        terms.extend(part.strip() for part in env_raw.split(",") if part.strip())
    if args.blocklist:
        bf = Path(args.blocklist)
        if bf.is_file():
            for line in bf.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    terms.append(stripped)
    return terms


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit repository for secrets, local paths, private IPs, and forbidden terms.")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parents[1]),
        help="Repository root directory to scan.",
    )
    parser.add_argument(
        "--deny",
        action="append",
        default=[],
        help="Additional comma-separated forbidden term(s) to check.",
    )
    parser.add_argument(
        "--blocklist",
        default="",
        help="Optional newline-delimited external blocklist file (kept outside git).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    deny_terms = _load_deny_terms(args)
    findings, scanned = scan_repository(root, deny_terms=deny_terms)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(findings) == 0,
                    "files_scanned": scanned,
                    "finding_count": len(findings),
                    "findings": [f.to_dict() for f in findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        if not findings:
            print(f"PASS: Sanitization audit scanned {scanned} files with 0 findings.")
        else:
            print(f"FAIL: Sanitization audit found {len(findings)} issue(s) across {scanned} files:")
            for f in findings:
                print(f"  - {f.file}:{f.line} [{f.rule}] {f.message} :: {f.snippet}")

    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
