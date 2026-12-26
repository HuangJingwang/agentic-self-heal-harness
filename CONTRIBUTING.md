# Contributing to Agentic Self-Heal Harness

Thank you for considering contributing to **Agentic Self-Heal Harness**!

## Design Principles

1. **Zero Third-Party Core Dependencies**: Keep everything in `src/self_heal_harness/` strictly Python 3.10+ standard library only.
2. **Immutable Contracts**: Core domain models in `models.py` remain frozen dataclasses with deterministic JSON round-trip serialization.
3. **Never Pollute Main**: All worktree and adapter behaviors must isolate edits inside `autofix/*` worktrees and never perform automated `git push`.
4. **Zero-Leakage Discipline**: Never commit credentials, private IPs, internal hostnames, or local developer paths.

## Local Development Workflow

```bash
# 1. Run sanitization & secret-leakage audit
python3 scripts/sanitization_audit.py

# 2. Run the full test suite (unit, integration, worktree E2E, web API)
python3 -m unittest discover -s tests -v

# 3. Verify the real 2-scenario Git Worktree E2E Demo
python3 examples/run_e2e_demo.py
```

## Commit & Pull Request Guidelines

- Follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`).
- Include unit or integration tests for every new checker, adapter, circuit-breaker rule, or CLI subcommand.
- Ensure `scripts/sanitization_audit.py` exits with `0` findings before opening a pull request.
