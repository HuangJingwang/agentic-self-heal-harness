"""Pluggable AgentAdapter protocol, context contract, and built-in adapter registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Protocol, Tuple, Union

from self_heal_harness.models import (
    CheckSpec,
    DispatchResult,
    GuardrailPolicy,
    HarnessConfig,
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
from self_heal_harness.adapters.subprocess_runner import (  # noqa: E402
    ManagedSubprocessResult,
    run_managed_subprocess,
)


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
            wait_for_completion=bool(cfg.get("wait_for_completion", True)),
            poll_interval_seconds=float(cfg.get("poll_interval_seconds", 1.0)),
            max_poll_interval_seconds=float(cfg.get("max_poll_interval_seconds", 10.0)),
        )
    if key in ("codex", "codex_cli", "codex-cli"):
        return CodexCLIAdapter(
            binary=cfg.get("binary"),
            sandbox_mode=str(cfg.get("sandbox_mode", "workspace-write")),
            approval_policy=str(cfg.get("approval_policy", "never")),
            extra_args=tuple(cfg.get("extra_args") or ()),
            timeout_seconds=float(cfg.get("timeout_seconds", 240.0)),
        )
    if key in ("claude", "claude_code", "claude-code"):
        kwargs: Dict[str, Any] = {
            "binary": cfg.get("binary"),
            "allowed_tools": cfg.get("allowed_tools"),
            "output_format": cfg.get("output_format"),
            "timeout_seconds": float(cfg.get("timeout_seconds", 240.0)),
        }
        # Only override Claude's default ("--permission-mode", "acceptEdits") when explicitly configured.
        if "extra_args" in cfg and cfg["extra_args"] is not None:
            kwargs["extra_args"] = tuple(cfg["extra_args"])
        if "max_turns" in cfg:
            kwargs["max_turns"] = cfg["max_turns"]
        return ClaudeCodeAdapter(**kwargs)
    if key in ("shell", "shell_agent", "shell-agent"):
        template = cfg.get("command_template") if "command_template" in cfg else cfg.get("command", ())
        if template is None:
            template = ()
        return ShellAgentAdapter(
            command_template=template,
            timeout_seconds=float(cfg.get("timeout_seconds", 240.0)),
        )
    raise ValueError(
        f"Unknown adapter {name!r}. Supported built-ins: demo, antigravity, codex, claude, shell"
    )


def list_adapter_statuses(
    config: Optional[Union[HarnessConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Inspect runtime availability of all built-in adapters without executing them.

    Pass a `HarnessConfig` (or adapter config mapping) so configured adapters such as
    `shell` (`command_template`), custom `binary` paths, or `antigravity` credentials
    reflect their true runtime availability.
    """
    selected_adapter = ""
    adapter_cfg: Dict[str, Any] = {}
    if isinstance(config, HarnessConfig):
        selected_adapter = (config.adapter or "").strip().lower()
        adapter_cfg = dict(config.adapter_config or {})
    elif isinstance(config, Mapping):
        adapter_cfg = dict(config)

    def _cfg_for(names: Tuple[str, ...]) -> Dict[str, Any]:
        if selected_adapter in names:
            return adapter_cfg
        for n in names:
            if isinstance(adapter_cfg.get(n), Mapping):
                return dict(adapter_cfg[n])
        return {}

    shell_cfg = _cfg_for(("shell", "shell_agent", "shell-agent"))
    if not shell_cfg and ("command_template" in adapter_cfg or "command" in adapter_cfg):
        shell_cfg = adapter_cfg

    shell_template = shell_cfg.get("command_template") if "command_template" in shell_cfg else shell_cfg.get("command", ())
    try:
        shell_adapter = ShellAgentAdapter(command_template=shell_template or ())
    except TypeError:
        shell_adapter = ShellAgentAdapter(command_template=())

    ag_cfg = _cfg_for(("antigravity",))
    codex_cfg = _cfg_for(("codex", "codex_cli", "codex-cli"))
    claude_cfg = _cfg_for(("claude", "claude_code", "claude-code"))

    adapters: Tuple[AgentAdapter, ...] = (
        RuleBasedDemoAdapter(),
        AntigravityAdapter(
            address=ag_cfg.get("address"),
            csrf_token=ag_cfg.get("csrf_token"),
            project_id=ag_cfg.get("project_id"),
        ),
        CodexCLIAdapter(binary=codex_cfg.get("binary")),
        ClaudeCodeAdapter(binary=claude_cfg.get("binary")),
        shell_adapter,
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
    "ManagedSubprocessResult",
    "RuleBasedDemoAdapter",
    "ShellAgentAdapter",
    "create_adapter",
    "list_adapter_statuses",
    "run_managed_subprocess",
]
