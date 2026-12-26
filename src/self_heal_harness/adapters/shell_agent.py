"""Generic command-template adapter for integrating any local or cloud coding agent."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult

SubprocessRunner = Callable[..., subprocess.CompletedProcess]


class ShellAgentAdapter:
    """Dispatches any custom agent command template with safe argv placeholder substitution.

    Supported placeholders in `command_template` items:
      - `{worktree}`: absolute path to the isolated git worktree
      - `{prompt_file}`: temporary Markdown file containing the structured heal brief
      - `{ticket_id}`: ticket identifier
      - `{branch}`: isolated autofix branch name
      - `{fingerprint}`: deterministic failure fingerprint digest
      - `{check_id}`: failing check identifier
    """

    name = "shell"

    def __init__(
        self,
        command_template: Sequence[str],
        *,
        timeout_seconds: float = 240.0,
        runner: Optional[SubprocessRunner] = None,
    ) -> None:
        self.command_template = tuple(str(part) for part in command_template)
        self.timeout_seconds = float(timeout_seconds)
        self._runner = runner or subprocess.run

    def is_available(self) -> bool:
        return len(self.command_template) > 0

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        t0 = time.perf_counter()
        if not self.command_template:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary="ShellAgentAdapter requires a non-empty command_template.",
                exit_code=2,
                duration_ms=0.0,
            )

        prompt_file: Optional[Path] = None
        try:
            # Write prompt outside the worktree so git status stays clean.
            fd, tmp_name = tempfile.mkstemp(prefix="self-heal-prompt-", suffix=".md")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(context.prompt)
            prompt_file = Path(tmp_name)

            mapping = {
                "worktree": str(context.worktree_path),
                "prompt_file": str(prompt_file),
                "ticket_id": context.ticket.ticket_id,
                "branch": context.ticket.branch_name,
                "fingerprint": context.ticket.fingerprint,
                "check_id": context.ticket.check_id,
            }
            cmd: List[str] = [part.format(**mapping) for part in self.command_template]
            env = os.environ.copy()
            env.update(context.extra_env)
            env["SELF_HEAL_WORKTREE"] = str(context.worktree_path)
            env["SELF_HEAL_TICKET_ID"] = context.ticket.ticket_id
            env["SELF_HEAL_PROMPT_FILE"] = str(prompt_file)

            timeout = min(self.timeout_seconds, context.timeout_seconds)
            proc = self._runner(
                cmd,
                cwd=str(context.worktree_path),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return DispatchResult(
                adapter_name=self.name,
                ok=proc.returncode == 0,
                summary=f"ShellAgent command exited with code {proc.returncode}",
                exit_code=proc.returncode,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stdout=(proc.stdout or "")[-4000:],
                stderr=(proc.stderr or "")[-4000:],
                metadata={"command": cmd},
            )
        except subprocess.TimeoutExpired:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"ShellAgent command timed out after {self.timeout_seconds:.0f}s",
                exit_code=124,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"ShellAgent execution error: {exc}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=str(exc),
            )
        finally:
            if prompt_file is not None:
                try:
                    prompt_file.unlink()
                except OSError:
                    pass
