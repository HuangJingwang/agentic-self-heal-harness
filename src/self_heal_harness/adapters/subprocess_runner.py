"""Managed subprocess execution engine for CLI-based AgentAdapters.

Guarantees:
  - Merges `os.environ` + `extra_env` + `GIT_TERMINAL_PROMPT=0`
  - Prevents non-TTY hangs via explicit `input_text` or `stdin=subprocess.DEVNULL`
  - Cleans up entire process group on timeout (POSIX `start_new_session` + `os.killpg`)
  - Preserves partial stdout/stderr captured prior to timeout
  - Redacts secrets and local home paths through `SecretRedactor`
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

from self_heal_harness.redactor import SecretRedactor

SubprocessRunner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class ManagedSubprocessResult:
    """Normalized, redacted outcome from executing an external CLI adapter subprocess."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: float


def _coerce_text(value: Union[str, bytes, None]) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out subprocess and its entire child process group."""
    if proc.poll() is not None:
        return

    if os.name != "nt":
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None

        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass
    else:  # pragma: no cover - Windows
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass
        try:
            proc.kill()
        except OSError:
            pass


def run_managed_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Union[str, Path],
    timeout: float,
    extra_env: Optional[Mapping[str, str]] = None,
    input_text: Optional[str] = None,
    redactor: Optional[SecretRedactor] = None,
    max_output_chars: int = 4000,
    runner: Optional[SubprocessRunner] = None,
) -> ManagedSubprocessResult:
    """Execute a subprocess safely inside `cwd` with timeout process-group cleanup and redaction."""
    t0 = time.perf_counter()
    active_redactor = redactor or SecretRedactor()

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)

    argv = [str(part) for part in cmd]

    if runner is not None:
        kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "env": env,
            "capture_output": True,
            "text": True,
            "timeout": timeout,
        }
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        try:
            proc = runner(argv, **kwargs)
            duration_ms = (time.perf_counter() - t0) * 1000.0
            stdout = active_redactor.redact_text(_coerce_text(proc.stdout))[-max_output_chars:]
            stderr = active_redactor.redact_text(_coerce_text(proc.stderr))[-max_output_chars:]
            return ManagedSubprocessResult(
                returncode=int(proc.returncode),
                stdout=stdout,
                stderr=stderr,
                timed_out=False,
                duration_ms=duration_ms,
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            stdout = active_redactor.redact_text(_coerce_text(exc.stdout))[-max_output_chars:]
            stderr = active_redactor.redact_text(_coerce_text(exc.stderr))[-max_output_chars:]
            return ManagedSubprocessResult(
                returncode=124,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                duration_ms=duration_ms,
            )

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:  # pragma: no cover - Windows
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    proc_obj = subprocess.Popen(argv, **popen_kwargs)
    try:
        out, err = proc_obj.communicate(input=input_text, timeout=timeout)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ManagedSubprocessResult(
            returncode=int(proc_obj.returncode if proc_obj.returncode is not None else 1),
            stdout=active_redactor.redact_text(_coerce_text(out))[-max_output_chars:],
            stderr=active_redactor.redact_text(_coerce_text(err))[-max_output_chars:],
            timed_out=False,
            duration_ms=duration_ms,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = _coerce_text(exc.stdout)
        partial_err = _coerce_text(exc.stderr)
        _terminate_process_tree(proc_obj)
        try:
            tail_out, tail_err = proc_obj.communicate(timeout=2.0)
            if tail_out:
                partial_out += _coerce_text(tail_out)
            if tail_err:
                partial_err += _coerce_text(tail_err)
        except Exception:
            for stream in (proc_obj.stdin, proc_obj.stdout, proc_obj.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ManagedSubprocessResult(
            returncode=124,
            stdout=active_redactor.redact_text(partial_out)[-max_output_chars:],
            stderr=active_redactor.redact_text(partial_err)[-max_output_chars:],
            timed_out=True,
            duration_ms=duration_ms,
        )
