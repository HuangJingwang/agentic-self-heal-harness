"""Codex CLI subprocess adapter operating strictly inside an isolated git worktree."""

from __future__ import annotations

import shutil
import time
from typing import List, Optional, Sequence

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.adapters.subprocess_runner import SubprocessRunner, run_managed_subprocess
from self_heal_harness.models import DispatchResult
from self_heal_harness.redactor import SecretRedactor


class CodexCLIAdapter:
    """Invokes OpenAI Codex CLI (`codex exec ... -`) inside the ticket worktree via stdin."""

    name = "codex"

    def __init__(
        self,
        *,
        binary: Optional[str] = None,
        sandbox_mode: str = "workspace-write",
        approval_policy: str = "never",
        extra_args: Sequence[str] = (),
        timeout_seconds: float = 240.0,
        runner: Optional[SubprocessRunner] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self._explicit_binary = binary
        self.sandbox_mode = str(sandbox_mode).strip()
        self.approval_policy = str(approval_policy).strip()
        self.extra_args = tuple(str(a) for a in extra_args)
        self.timeout_seconds = float(timeout_seconds)
        self._runner = runner
        self._redactor = redactor or SecretRedactor()

    def resolve_binary(self) -> str:
        if self._explicit_binary:
            return self._explicit_binary
        return shutil.which("codex") or ""

    def is_available(self) -> bool:
        return bool(self.resolve_binary())

    def build_command(self, binary: str) -> List[str]:
        cmd: List[str] = [binary, "exec"]
        if self.sandbox_mode:
            cmd.extend(["--sandbox", self.sandbox_mode])
        if self.approval_policy:
            cmd.extend(["-c", f"approval_policy={self.approval_policy}"])
        cmd.extend(self.extra_args)
        # Read prompt strictly from stdin to prevent non-TTY hangs and argv length/dash issues.
        cmd.append("-")
        return cmd

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        t0 = time.perf_counter()
        binary = self.resolve_binary()
        if not binary:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary="Codex CLI binary ('codex') not found on PATH.",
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
                    summary=f"Codex CLI timed out after {timeout:.0f}s",
                    exit_code=124,
                    duration_ms=res.duration_ms,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    metadata={
                        "binary": binary,
                        "sandbox_mode": self.sandbox_mode,
                        "approval_policy": self.approval_policy,
                        "timed_out": True,
                    },
                )
            return DispatchResult(
                adapter_name=self.name,
                ok=res.returncode == 0,
                summary=f"Codex CLI exited with code {res.returncode}",
                exit_code=res.returncode,
                duration_ms=res.duration_ms,
                stdout=res.stdout,
                stderr=res.stderr,
                metadata={
                    "binary": binary,
                    "sandbox_mode": self.sandbox_mode,
                    "approval_policy": self.approval_policy,
                },
            )
        except Exception as exc:
            redacted_err = self._redactor.redact_text(str(exc))
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Codex CLI execution error: {redacted_err}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=redacted_err[-4000:],
            )
