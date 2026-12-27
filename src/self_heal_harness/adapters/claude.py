"""Claude Code CLI subprocess adapter operating strictly inside an isolated git worktree."""

from __future__ import annotations

import json
import shutil
import time
from typing import List, Optional, Sequence, Tuple, Union

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.adapters.subprocess_runner import SubprocessRunner, run_managed_subprocess
from self_heal_harness.models import DispatchResult
from self_heal_harness.redactor import SecretRedactor

DEFAULT_CLAUDE_EXTRA_ARGS: Tuple[str, ...] = ("--permission-mode", "acceptEdits")


class ClaudeCodeAdapter:
    """Invokes Claude Code CLI (`claude -p`) inside the isolated ticket worktree via stdin."""

    name = "claude"

    def __init__(
        self,
        *,
        binary: Optional[str] = None,
        extra_args: Optional[Sequence[str]] = None,
        allowed_tools: Optional[Union[str, Sequence[str]]] = None,
        max_turns: Optional[int] = 15,
        output_format: Optional[str] = None,
        timeout_seconds: float = 240.0,
        runner: Optional[SubprocessRunner] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self._explicit_binary = binary
        self.extra_args = (
            DEFAULT_CLAUDE_EXTRA_ARGS
            if extra_args is None
            else tuple(str(a) for a in extra_args)
        )
        if allowed_tools is None:
            self.allowed_tools: Tuple[str, ...] = ()
        elif isinstance(allowed_tools, str):
            self.allowed_tools = tuple(t.strip() for t in allowed_tools.split(",") if t.strip())
        else:
            self.allowed_tools = tuple(str(t).strip() for t in allowed_tools if str(t).strip())
        self.max_turns = int(max_turns) if max_turns is not None else None
        self.output_format = (output_format or "").strip() or None
        self.timeout_seconds = float(timeout_seconds)
        self._runner = runner
        self._redactor = redactor or SecretRedactor()

    def resolve_binary(self) -> str:
        if self._explicit_binary:
            return self._explicit_binary
        return shutil.which("claude") or ""

    def is_available(self) -> bool:
        return bool(self.resolve_binary())

    def build_command(self, binary: str) -> List[str]:
        cmd: List[str] = [binary, "-p", *self.extra_args]
        if self.allowed_tools:
            cmd.extend(["--allowedTools", ",".join(self.allowed_tools)])
        if self.max_turns is not None and self.max_turns > 0:
            cmd.extend(["--max-turns", str(self.max_turns)])
        if self.output_format:
            cmd.extend(["--output-format", self.output_format])
        return cmd

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        t0 = time.perf_counter()
        binary = self.resolve_binary()
        if not binary:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary="Claude Code CLI binary ('claude') not found on PATH.",
                exit_code=127,
                duration_ms=0.0,
            )

        cmd = self.build_command(binary)
        timeout = min(self.timeout_seconds, context.timeout_seconds)
        try:
            res = run_managed_subprocess(
                cmd,
                cwd=context.worktree_path,
                timeout=timeout,
                extra_env=context.extra_env,
                input_text=context.prompt,
                redactor=self._redactor,
                runner=self._runner,
            )
            if res.timed_out:
                return DispatchResult(
                    adapter_name=self.name,
                    ok=False,
                    summary=f"Claude Code CLI timed out after {timeout:.0f}s",
                    exit_code=124,
                    duration_ms=res.duration_ms,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    metadata={"binary": binary, "timed_out": True},
                )

            session_id = ""
            if self.output_format == "json" and res.stdout.strip():
                try:
                    parsed = json.loads(res.stdout)
                    if isinstance(parsed, dict):
                        session_id = str(parsed.get("session_id") or "")
                except json.JSONDecodeError:
                    pass

            return DispatchResult(
                adapter_name=self.name,
                ok=res.returncode == 0,
                summary=f"Claude Code CLI exited with code {res.returncode}",
                session_id=session_id,
                exit_code=res.returncode,
                duration_ms=res.duration_ms,
                stdout=res.stdout,
                stderr=res.stderr,
                metadata={
                    "binary": binary,
                    "max_turns": self.max_turns,
                    "output_format": self.output_format or "text",
                },
            )
        except Exception as exc:
            redacted_err = self._redactor.redact_text(str(exc))
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Claude Code CLI execution error: {redacted_err}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=redacted_err[-4000:],
            )
