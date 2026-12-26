"""Pluggable AgentAdapter protocol, context contract, and built-in adapter registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Protocol, Tuple

from self_heal_harness.models import (
    CheckSpec,
    DispatchResult,
    GuardrailPolicy,
    HealTicket,
    TriageDecision,
)


@dataclass(frozen=True)
class AdapterContext:
    """Self-contained execution context passed to an AgentAdapter inside an isolated worktree."""

    ticket: HealTicket
    triage: TriageDecision
    worktree_path: Path
    prompt: str
    verify_checks: Tuple[CheckSpec, ...] = ()
    guardrails: GuardrailPolicy = field(default_factory=GuardrailPolicy)
    attempt_number: int = 1
    timeout_seconds: float = 240.0
    extra_env: Dict[str, str] = field(default_factory=dict)


class AgentAdapter(Protocol):
    """Protocol implemented by all AI self-healing dispatch adapters."""

    name: str

    def is_available(self) -> bool:
        ...

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        ...


from self_heal_harness.adapters.antigravity import AntigravityAdapter  # noqa: E402
from self_heal_harness.adapters.claude import ClaudeCodeAdapter  # noqa: E402
from self_heal_harness.adapters.codex import CodexCLIAdapter  # noqa: E402
from self_heal_harness.adapters.demo_adapter import FixRule, RuleBasedDemoAdapter  # noqa: E402
from self_heal_harness.adapters.shell_agent import ShellAgentAdapter  # noqa: E402


def create_adapter(name: str, config: Optional[Mapping[str, Any]] = None) -> AgentAdapter:
    """Instantiate a built-in AgentAdapter by name."""
    key = (name or "demo").strip().lower()
    cfg = dict(config or {})
    if key in ("demo", "rule_based_demo", "rule-based-demo"):
        return RuleBasedDemoAdapter(
            rules=cfg.get("rules"),
            allow_builtin_demo_rules=bool(cfg.get("allow_builtin_demo_rules", True)),
        )
    if key == "antigravity":
        return AntigravityAdapter(
            address=cfg.get("address"),
            csrf_token=cfg.get("csrf_token"),
            project_id=cfg.get("project_id"),
            model=str(cfg.get("model") or "pro"),
            timeout_seconds=float(cfg.get("timeout_seconds", 20.0)),
        )
    if key in ("codex", "codex_cli", "codex-cli"):
        return CodexCLIAdapter(
            binary=cfg.get("binary"),
            extra_args=tuple(cfg.get("extra_args") or ()),
            timeout_seconds=float(cfg.get("timeout_seconds", 240.0)),
        )
    if key in ("claude", "claude_code", "claude-code"):
        return ClaudeCodeAdapter(
            binary=cfg.get("binary"),
            extra_args=tuple(cfg.get("extra_args") or ()),
            timeout_seconds=float(cfg.get("timeout_seconds", 240.0)),
        )
    if key in ("shell", "shell_agent", "shell-agent"):
        template = cfg.get("command_template") or cfg.get("command") or ()
        return ShellAgentAdapter(
            command_template=tuple(str(x) for x in template),
            timeout_seconds=float(cfg.get("timeout_seconds", 240.0)),
        )
    raise ValueError(
        f"Unknown adapter {name!r}. Supported built-ins: demo, antigravity, codex, claude, shell"
    )


def list_adapter_statuses() -> Dict[str, Dict[str, Any]]:
    """Inspect runtime availability of all built-in adapters without executing them."""
    adapters: Tuple[AgentAdapter, ...] = (
        RuleBasedDemoAdapter(),
        AntigravityAdapter(),
        CodexCLIAdapter(),
        ClaudeCodeAdapter(),
        ShellAgentAdapter(command_template=()),
    )
    return {
        ad.name: {
            "name": ad.name,
            "available": bool(ad.is_available()),
        }
        for ad in adapters
    }


__all__ = [
    "AdapterContext",
    "AgentAdapter",
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "CodexCLIAdapter",
    "FixRule",
    "RuleBasedDemoAdapter",
    "ShellAgentAdapter",
    "create_adapter",
    "list_adapter_statuses",
]
