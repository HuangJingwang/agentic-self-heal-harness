"""Generic command-template adapter for integrating any local or cloud coding agent."""

from __future__ import annotations

import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.adapters.subprocess_runner import SubprocessRunner, run_managed_subprocess
from self_heal_harness.models import DispatchResult
from self_heal_harness.redactor import SecretRedactor

_PLACEHOLDER_RE = re.compile(r"\{(worktree|prompt_file|ticket_id|branch|fingerprint|check_id)\}")


def _validate_command_template(command_template: Sequence[str]) -> tuple[str, ...]:
    if isinstance(command_template, (str, bytes, bytearray, Mapping)) or not isinstance(
        command_template, Iterable
    ):
        raise TypeError(
            "command_template must be a sequence of argv strings (e.g. ['my-agent', '{prompt_file}']), "
            f"got {type(command_template).__name__}"
        )
    parts: List[str] = []
    for item in command_template:
        if not isinstance(item, str):
            raise TypeError(
                f"Each element of command_template must be a str, got {type(item).__name__}"
            )
        parts.append(item)
    return tuple(parts)


class ShellAgentAdapter:
    """Dispatches any custom agent command template with safe whitelist placeholder substitution.

    Supported placeholders in `command_template` items (other `{...}` tokens such as
    awk `{print $1}` or inline JSON are left untouched):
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
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.command_template = _validate_command_template(command_template)
        self.timeout_seconds = float(timeout_seconds)
        self._runner = runner
        self._redactor = redactor or SecretRedactor()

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

            mapping: Dict[str, str] = {
                "worktree": str(context.worktree_path),
                "prompt_file": str(prompt_file),
                "ticket_id": context.ticket.ticket_id,
                "branch": context.ticket.branch_name,
                "fingerprint": context.ticket.fingerprint,
                "check_id": context.ticket.check_id,
            }
            cmd: List[str] = [
                _PLACEHOLDER_RE.sub(lambda m: mapping[m.group(1)], part)
                for part in self.command_template
            ]
            extra_env = dict(context.extra_env)
            extra_env.update(
                {
                    "SELF_HEAL_WORKTREE": str(context.worktree_path),
                    "SELF_HEAL_TICKET_ID": context.ticket.ticket_id,
                    "SELF_HEAL_PROMPT_FILE": str(prompt_file),
                    "SELF_HEAL_BRANCH": context.ticket.branch_name,
                    "SELF_HEAL_FINGERPRINT": context.ticket.fingerprint,
                    "SELF_HEAL_CHECK_ID": context.ticket.check_id,
                }
            )

            timeout = min(self.timeout_seconds, context.timeout_seconds)
            res = run_managed_subprocess(
                cmd,
                cwd=context.worktree_path,
                timeout=timeout,
                extra_env=extra_env,
                input_text=None,
                redactor=self._redactor,
                runner=self._runner,
            )
            if res.timed_out:
                return DispatchResult(
                    adapter_name=self.name,
                    ok=False,
                    summary=f"ShellAgent command timed out after {timeout:.0f}s",
                    exit_code=124,
                    duration_ms=res.duration_ms,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    metadata={"command": [self._redactor.redact_text(p) for p in cmd], "timed_out": True},
                )
            return DispatchResult(
                adapter_name=self.name,
                ok=res.returncode == 0,
                summary=f"ShellAgent command exited with code {res.returncode}",
                exit_code=res.returncode,
                duration_ms=res.duration_ms,
                stdout=res.stdout,
                stderr=res.stderr,
                metadata={"command": [self._redactor.redact_text(p) for p in cmd]},
            )
        except Exception as exc:
            redacted_err = self._redactor.redact_text(str(exc))
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"ShellAgent execution error: {redacted_err}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=redacted_err[-4000:],
            )
        finally:
            if prompt_file is not None:
                try:
                    prompt_file.unlink()
                except OSError:
                    pass
