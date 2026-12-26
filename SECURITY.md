# Security Policy

## Threat Model & Built-In Controls

**Agentic Self-Heal Harness** executes automated verification commands and dispatches AI coding agents on local repositories. Its security architecture rests on five safeguards:

1. **Strict Worktree Isolation**: Agents execute inside isolated `git worktree` sandboxes (`autofix/<ticket_id>`), leaving your main working tree untouched and prohibiting automated `git push`.
2. **Blast-Radius Guardrails**: Patches touching `.env*`, Kubernetes/Helm manifests, CI/CD workflow files, key/certificate files, or exceeding file/line caps are rejected prior to commit.
3. **No `shell=True` Injection by Default**: `ShellCheck` and `ShellAgentAdapter` default to explicit argument arrays (`argv`) rather than shell string interpolation.
4. **Automatic Redaction Before Persistence**: `SecretRedactor` scrubs private keys, JWTs, Bearer tokens, API keys, URL credentials, and local home paths before evidence bundles are written to disk.
5. **Loopback-Only Web Console Default**: `heal-harness serve` binds to `127.0.0.1` by default and strips absolute filesystem paths from API responses.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report security concerns privately to the maintainers via GitHub Security Advisories (or the maintainer security contact configured on the repository). Please include:
- A minimal reproduction scenario
- Affected version / commit SHA
- Potential impact and suggested mitigation

We aim to acknowledge reports within 48 hours and publish a fix promptly upon verification.
