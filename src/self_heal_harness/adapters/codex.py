"""Codex CLI subprocess adapter operating strictly inside an isolated git worktree."""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Callable, List, Optional, Sequence

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult

SubprocessRunner = Callable[..., subprocess.CompletedProcess]


class CodexCLIAdapter:
    """Invokes OpenAI Codex CLI (`codex exec --full-auto <prompt>`) inside the ticket worktree."""

    name = "codex"

    def __init__(
        self,
        *,
        binary: Optional[str] = None,
        extra_args: Sequence[str] = (),
        timeout_seconds: float = 240.0,
        runner: Optional[SubprocessRunner] = None,
    ) -> None:
        self._explicit_binary = binary
        self.extra_args = tuple(str(a) for a in extra_args)
        self.timeout_seconds = float(timeout_seconds)
        self._runner = runner or subprocess.run

    def resolve_binary(self) -> str:
        if self._explicit_binary:
            return self._explicit_binary
        return shutil.which("codex") or ""

    def is_available(self) -> bool:
        return bool(self.resolve_binary())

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

        cmd: List[str] = [binary, "exec", "--full-auto", *self.extra_args, context.prompt]
        timeout = min(self.timeout_seconds, context.timeout_seconds)
        try:
            proc = self._runner(
                cmd,
                cwd=str(context.worktree_path),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            duration_ms = (time.perf_counter() - t0) * 1000.0
            return DispatchResult(
                adapter_name=self.name,
                ok=proc.returncode == 0,
                summary=f"Codex CLI exited with code {proc.returncode}",
                exit_code=proc.returncode,
                duration_ms=duration_ms,
                stdout=(proc.stdout or "")[-4000:],
                stderr=(proc.stderr or "")[-4000:],
                metadata={"binary": binary},
            )
        except subprocess.TimeoutExpired:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Codex CLI timed out after {timeout:.0f}s",
                exit_code=124,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Codex CLI execution error: {exc}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=str(exc),
            )
