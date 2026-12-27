"""Secret, credential, and local-path redaction for evidence artifacts and logs."""

from __future__ import annotations

import re
from typing import Any, Iterable, Pattern, Tuple

REDACTED_TOKEN = "[REDACTED]"

DEFAULT_REDACTION_PATTERNS: Tuple[Tuple[str, Pattern[str], str], ...] = (
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.MULTILINE,
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
        r"\1[REDACTED:TOKEN]",
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "[REDACTED:GH_TOKEN]",
    ),
    (
        "gitlab_token",
        re.compile(r"\bgl(?:pat|sa)_[A-Za-z0-9_-]{12,}\b"),
        "[REDACTED:GL_TOKEN]",
    ),
    (
        "openai_like_key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED:API_KEY]",
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_KEY]",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "[REDACTED:GOOGLE_KEY]",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        "[REDACTED:SLACK_TOKEN]",
    ),
    (
        "pypi_token",
        re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED:PYPI_TOKEN]",
    ),
    (
        "npm_token",
        re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
        "[REDACTED:NPM_TOKEN]",
    ),
    (
        "kv_secret",
        re.compile(
            r"""(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|csrf[_-]?token|password|passwd|private[_-]?token|x-antigravity-csrf-token)\b(\s*[:=]\s*["']?)([^\s"',;}{]{6,})(["']?)"""
        ),
        r"\1\2[REDACTED]\4",
    ),
    (
        "url_userinfo",
        re.compile(
            r"((?:https?|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps)://)([^:@\s/]+):([^@\s/]+)@"
        ),
        r"\1[REDACTED:USER]:[REDACTED:PASS]@",
    ),
)

_LOCAL_HOME_PATTERNS: Tuple[Tuple[Pattern[str], str], ...] = (
    (re.compile(r"/Users/[A-Za-z0-9._-]+/"), "<HOME>/"),
    (re.compile(r"/home/[A-Za-z0-9._-]+/"), "<HOME>/"),
    (re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\"), r"<HOME>\\"),
)


class SecretRedactor:
    """Deterministic text and structured-payload secret redactor."""

    def __init__(
        self,
        extra_patterns: Iterable[Tuple[str, str, str]] = (),
        redact_home_paths: bool = True,
    ) -> None:
        compiled = list(DEFAULT_REDACTION_PATTERNS)
        for name, pattern, replacement in extra_patterns:
            compiled.append((name, re.compile(pattern), replacement))
        self._patterns = tuple(compiled)
        self._redact_home_paths = redact_home_paths

    def redact_text(self, text: str) -> str:
        if not text:
            return ""
        out = str(text)
        for _, regex, repl in self._patterns:
            out = regex.sub(repl, out)
        if self._redact_home_paths:
            for regex, repl in _LOCAL_HOME_PATTERNS:
                out = regex.sub(repl, out)
        return out

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_value(item) for item in value)
        if isinstance(value, dict):
            redacted: dict[str, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                if re.search(
                    r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|cookie|private[_-]?key)",
                    key_str,
                ) and isinstance(v, str) and v and not v.startswith("[REDACTED"):
                    redacted[key_str] = REDACTED_TOKEN
                else:
                    redacted[key_str] = self.redact_value(v)
            return redacted
        return value
