"""Pluggable verification engine with 4 built-in zero-dependency checkers.

Built-in checkers:
  - ShellCheck: executes arbitrary test/build commands (pytest, unittest, jest, cargo test, etc.)
  - HttpCheck: probes HTTP endpoints for status code, latency threshold, and JSON assertions
  - ContractCheck (alias JsonSchemaCheck): detects schema / contract drift on JSON payloads
  - LogPatternCheck: scans log files for error regexes against configurable thresholds
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, Union

from self_heal_harness.models import CheckResult, CheckSpec, CheckStatus


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _resolve_dot_path(payload: Any, path: str) -> Tuple[bool, Any]:
    """Resolve a dot-separated path (supporting integer list indexes) in a JSON value."""
    if not path:
        return True, payload
    current = payload
    for segment in path.split("."):
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        elif isinstance(current, list):
            try:
                idx = int(segment)
                current = current[idx]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, current


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def _matches_json_type(value: Any, expected: Union[str, Sequence[str]]) -> bool:
    allowed = [expected] if isinstance(expected, str) else list(expected)
    actual = _json_type_name(value)
    for exp in allowed:
        exp_norm = str(exp).strip().lower()
        if exp_norm == actual:
            return True
        if exp_norm == "number" and actual in ("integer", "number"):
            return True
        if exp_norm == "any":
            return True
    return False


class Checker(Protocol):
    """Protocol implemented by all built-in and custom verification checkers."""

    kind: str

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        ...


class ShellCheck:
    """Runs arbitrary shell or executable commands and captures exit code, stdout, stderr, and latency."""

    kind = "shell"

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        t0 = time.perf_counter()
        params = spec.params
        raw_cmd = params.get("command")
        if not raw_cmd:
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=0.0,
                summary="ShellCheck requires params.command",
                timestamp=_utc_now(),
            )

        use_shell = bool(params.get("use_shell", False))
        if isinstance(raw_cmd, str):
            cmd: Union[str, List[str]] = raw_cmd if use_shell else shlex.split(raw_cmd)
        else:
            cmd = [str(part) for part in raw_cmd]

        if isinstance(cmd, list) and cmd:
            if cmd[0] in ("{python}", "PYTHON"):
                cmd[0] = sys.executable

        ws_resolved = workspace.resolve()
        rel_cwd = str(params.get("cwd") or "").strip()
        if rel_cwd:
            run_cwd = (ws_resolved / rel_cwd).resolve()
            try:
                run_cwd.relative_to(ws_resolved)
            except ValueError:
                return CheckResult(
                    check_id=spec.id,
                    kind=self.kind,
                    name=spec.name,
                    status=CheckStatus.ERROR,
                    duration_ms=0.0,
                    summary=f"ShellCheck cwd escapes workspace boundary: {rel_cwd!r}",
                    details={"cwd": rel_cwd, "error": "cwd_escape"},
                    timestamp=_utc_now(),
                )
        else:
            run_cwd = ws_resolved
        expect_code = int(params.get("expect_exit_code", 0))
        expect_stdout = params.get("expect_stdout_contains")
        forbid_stderr_re = params.get("forbid_stderr_regex")

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        extra_env = params.get("env")
        if isinstance(extra_env, Mapping):
            for k, v in extra_env.items():
                env[str(k)] = str(v)

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(run_cwd),
                env=env,
                shell=use_shell,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=spec.timeout_seconds,
            )
            duration_ms = (time.perf_counter() - t0) * 1000.0
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            problems: List[str] = []
            if proc.returncode != expect_code:
                problems.append(f"exit code {proc.returncode} != expected {expect_code}")
            if expect_stdout and str(expect_stdout) not in stdout:
                problems.append(f"stdout missing expected substring: {expect_stdout!r}")
            if forbid_stderr_re and re.search(str(forbid_stderr_re), stderr):
                problems.append(f"stderr matched forbidden regex: {forbid_stderr_re!r}")

            status = CheckStatus.PASS if not problems else CheckStatus.FAIL
            if status == CheckStatus.PASS:
                summary = f"Command exited {proc.returncode} in {duration_ms:.1f}ms"
            else:
                tail_lines = (stdout + "\n" + stderr).strip().splitlines()
                tail = tail_lines[-1] if tail_lines else ""
                summary = "; ".join(problems) + (f" | {tail[:180]}" if tail else "")

            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=status,
                duration_ms=duration_ms,
                summary=summary,
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
                details={
                    "command": cmd if isinstance(cmd, str) else " ".join(cmd),
                    "expected_exit_code": expect_code,
                    "problems": problems,
                },
                timestamp=_utc_now(),
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.FAIL,
                duration_ms=duration_ms,
                summary=f"Command timed out after {spec.timeout_seconds}s",
                exit_code=124,
                stdout=stdout,
                stderr=stderr,
                details={"timeout_seconds": spec.timeout_seconds, "error": "timeout"},
                timestamp=_utc_now(),
            )
        except OSError as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=duration_ms,
                summary=f"Failed to launch command: {exc}",
                exit_code=127,
                stderr=str(exc),
                details={"error": str(exc)},
                timestamp=_utc_now(),
            )


class HttpCheck:
    """Probes an HTTP endpoint for status code, latency threshold, and JSON assertions."""

    kind = "http"

    def __init__(
        self,
        opener: Optional[Callable[[urllib.request.Request, float], Tuple[int, Dict[str, str], bytes]]] = None,
    ) -> None:
        self._opener = opener

    def _perform_request(
        self,
        url: str,
        method: str,
        headers: Dict[str, str],
        body_bytes: Optional[bytes],
        timeout: float,
    ) -> Tuple[int, Dict[str, str], bytes]:
        req = urllib.request.Request(url=url, data=body_bytes, headers=headers, method=method)
        if self._opener is not None:
            return self._opener(req, timeout)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return int(resp.status), dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as err:
            raw = err.read() if err.fp else b""
            return int(err.code), dict(err.headers.items()) if err.headers else {}, raw

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        del workspace
        t0 = time.perf_counter()
        params = spec.params
        url = str(params.get("url") or "").strip()
        if not url:
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=0.0,
                summary="HttpCheck requires params.url",
                timestamp=_utc_now(),
            )

        method = str(params.get("method") or "GET").upper()
        headers = {str(k): str(v) for k, v in (params.get("headers") or {}).items()}
        body = params.get("body")
        body_bytes: Optional[bytes] = None
        if body is not None:
            if isinstance(body, (dict, list)):
                body_bytes = json.dumps(body).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
            else:
                body_bytes = str(body).encode("utf-8")

        raw_expected = params.get("expected_status", 200)
        try:
            if isinstance(raw_expected, bool):
                raise ValueError("expected_status must be an integer or list of integers, not bool")
            if isinstance(raw_expected, int):
                expected_statuses = [raw_expected]
            elif isinstance(raw_expected, str):
                parts = [p.strip() for p in raw_expected.split(",") if p.strip()]
                if not parts:
                    raise ValueError("expected_status string is empty")
                expected_statuses = [int(p) for p in parts]
            else:
                expected_statuses = [int(s) for s in raw_expected]
                if not expected_statuses:
                    raise ValueError("expected_status list is empty")
        except (TypeError, ValueError) as exc:
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=0.0,
                summary=f"Invalid HttpCheck expected_status: {exc}",
                details={"expected_status": raw_expected, "error": str(exc)},
                timestamp=_utc_now(),
            )
        max_latency_ms = params.get("max_latency_ms")
        json_assertions = params.get("json_assertions") or {}
        required_keys = params.get("required_json_keys") or []

        try:
            status_code, resp_headers, raw_body = self._perform_request(
                url, method, headers, body_bytes, spec.timeout_seconds
            )
            duration_ms = (time.perf_counter() - t0) * 1000.0
            body_text = raw_body.decode("utf-8", errors="replace")
            problems: List[str] = []

            if status_code not in expected_statuses:
                problems.append(f"HTTP status {status_code} not in {expected_statuses}")
            if max_latency_ms is not None and duration_ms > float(max_latency_ms):
                problems.append(f"latency {duration_ms:.1f}ms exceeded threshold {float(max_latency_ms):.1f}ms")

            parsed_json: Any = None
            if json_assertions or required_keys:
                try:
                    parsed_json = json.loads(body_text)
                except json.JSONDecodeError as exc:
                    problems.append(f"response body is not valid JSON: {exc}")

            if parsed_json is not None:
                for key_path in required_keys:
                    found, _ = _resolve_dot_path(parsed_json, str(key_path))
                    if not found:
                        problems.append(f"missing required JSON key: {key_path}")
                for key_path, expected_val in json_assertions.items():
                    found, actual_val = _resolve_dot_path(parsed_json, str(key_path))
                    if not found:
                        problems.append(f"missing asserted JSON key: {key_path}")
                    elif actual_val != expected_val:
                        problems.append(f"JSON {key_path}={actual_val!r} != expected {expected_val!r}")

            status = CheckStatus.PASS if not problems else CheckStatus.FAIL
            summary = (
                f"{method} {url} -> HTTP {status_code} in {duration_ms:.1f}ms"
                if not problems
                else "; ".join(problems)
            )
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=status,
                duration_ms=duration_ms,
                summary=summary,
                stdout=body_text[:4000],
                details={
                    "url": url,
                    "method": method,
                    "status_code": status_code,
                    "expected_statuses": expected_statuses,
                    "latency_ms": round(duration_ms, 2),
                    "problems": problems,
                    "response_headers": resp_headers,
                },
                artifacts={"http_response.txt": body_text[:8000]},
                timestamp=_utc_now(),
            )
        except Exception as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.FAIL,
                duration_ms=duration_ms,
                summary=f"HTTP probe failed for {url}: {exc}",
                stderr=str(exc),
                details={"url": url, "method": method, "error": str(exc)},
                timestamp=_utc_now(),
            )


class ContractCheck:
    """Contract / JSON schema drift checker for files, HTTP endpoints, command output, or inline payloads."""

    kind = "contract"

    def _load_payload(self, params: Mapping[str, Any], workspace: Path, timeout: float) -> Tuple[Any, str]:
        if "inline_payload" in params:
            return params["inline_payload"], "inline"
        if params.get("source_file"):
            src = (workspace / str(params["source_file"])).resolve()
            text = src.read_text(encoding="utf-8")
            return json.loads(text), f"file:{params['source_file']}"
        if params.get("command"):
            raw_cmd = params["command"]
            cmd = shlex.split(raw_cmd) if isinstance(raw_cmd, str) else [str(x) for x in raw_cmd]
            if cmd and cmd[0] in ("{python}", "PYTHON"):
                cmd[0] = sys.executable
            proc = subprocess.run(
                cmd,
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Contract command exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"
                )
            return json.loads(proc.stdout), f"command:{' '.join(cmd)}"
        if params.get("url"):
            req = urllib.request.Request(str(params["url"]), method=str(params.get("method") or "GET").upper())
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8")), f"url:{params['url']}"
        raise ValueError("ContractCheck requires one of: source_file, command, url, or inline_payload")

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        t0 = time.perf_counter()
        params = spec.params
        try:
            payload, source_label = self._load_payload(params, workspace, spec.timeout_seconds)
        except Exception as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            return CheckResult(
                check_id=spec.id,
                kind=spec.kind or self.kind,
                name=spec.name,
                status=CheckStatus.FAIL,
                duration_ms=duration_ms,
                summary=f"Contract source error: {exc}",
                stderr=str(exc),
                details={"error": str(exc)},
                timestamp=_utc_now(),
            )

        missing_fields: List[str] = []
        type_mismatches: List[str] = []
        value_mismatches: List[str] = []
        forbidden_present: List[str] = []
        baseline_drifts: List[str] = []

        for field_path in params.get("required_fields") or ():
            found, _ = _resolve_dot_path(payload, str(field_path))
            if not found:
                missing_fields.append(str(field_path))

        for field_path, expected_type in (params.get("field_types") or {}).items():
            found, val = _resolve_dot_path(payload, str(field_path))
            if not found:
                if str(field_path) not in missing_fields:
                    missing_fields.append(str(field_path))
            elif not _matches_json_type(val, expected_type):
                type_mismatches.append(
                    f"{field_path}: expected {expected_type}, got {_json_type_name(val)}"
                )

        for field_path, expected_value in (params.get("exact_values") or {}).items():
            found, val = _resolve_dot_path(payload, str(field_path))
            if not found:
                if str(field_path) not in missing_fields:
                    missing_fields.append(str(field_path))
            elif val != expected_value:
                value_mismatches.append(f"{field_path}: expected {expected_value!r}, got {val!r}")

        for field_path in params.get("forbidden_fields") or ():
            found, _ = _resolve_dot_path(payload, str(field_path))
            if found:
                forbidden_present.append(str(field_path))

        if params.get("baseline_file"):
            base_path = (workspace / str(params["baseline_file"])).resolve()
            if base_path.is_file() and isinstance(payload, Mapping):
                baseline = json.loads(base_path.read_text(encoding="utf-8"))
                if isinstance(baseline, Mapping):
                    removed_keys = sorted(set(baseline.keys()) - set(payload.keys()))
                    for rk in removed_keys:
                        baseline_drifts.append(f"removed baseline field: {rk}")
                    for bk, bv in baseline.items():
                        if bk in payload and _json_type_name(payload[bk]) != _json_type_name(bv):
                            baseline_drifts.append(
                                f"baseline type drift on {bk}: {_json_type_name(bv)} -> {_json_type_name(payload[bk])}"
                            )

        problems: List[str] = []
        if missing_fields:
            problems.append("missing fields: " + ", ".join(missing_fields))
        if type_mismatches:
            problems.append("type mismatches: " + "; ".join(type_mismatches))
        if value_mismatches:
            problems.append("value mismatches: " + "; ".join(value_mismatches))
        if forbidden_present:
            problems.append("forbidden fields present: " + ", ".join(forbidden_present))
        if baseline_drifts:
            problems.append("baseline drift: " + "; ".join(baseline_drifts))

        duration_ms = (time.perf_counter() - t0) * 1000.0
        status = CheckStatus.PASS if not problems else CheckStatus.FAIL
        summary = (
            f"Contract verified cleanly ({source_label})"
            if not problems
            else f"Contract drift detected ({source_label}): " + " | ".join(problems)
        )
        snapshot_text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        return CheckResult(
            check_id=spec.id,
            kind=spec.kind or self.kind,
            name=spec.name,
            status=status,
            duration_ms=duration_ms,
            summary=summary,
            stdout=snapshot_text[:4000],
            stderr="\n".join(problems),
            details={
                "source": source_label,
                "missing_fields": missing_fields,
                "type_mismatches": type_mismatches,
                "value_mismatches": value_mismatches,
                "forbidden_present": forbidden_present,
                "baseline_drifts": baseline_drifts,
            },
            artifacts={"contract_snapshot.json": snapshot_text[:12000]},
            timestamp=_utc_now(),
        )


JsonSchemaCheck = ContractCheck


class LogPatternCheck:
    """Scans one or more log files for forbidden/error regex patterns with configurable threshold."""

    kind = "log_pattern"

    def run(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        t0 = time.perf_counter()
        params = spec.params
        raw_path = str(params.get("path") or "").strip()
        raw_patterns = params.get("patterns") or ()
        if not raw_path or not raw_patterns:
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=0.0,
                summary="LogPatternCheck requires params.path and params.patterns",
                timestamp=_utc_now(),
            )

        compiled = [re.compile(str(p)) for p in raw_patterns]
        excludes = [re.compile(str(p)) for p in (params.get("exclude_patterns") or ())]
        max_matches = int(params.get("max_matches", 0))
        fail_if_missing = bool(params.get("fail_if_missing", True))

        candidate = Path(raw_path)
        if not candidate.is_absolute():
            pattern_str = str(workspace / raw_path)
        else:
            pattern_str = str(candidate)

        matched_files = sorted(glob.glob(pattern_str, recursive=True))
        if not matched_files:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            status = CheckStatus.FAIL if fail_if_missing else CheckStatus.SKIP
            return CheckResult(
                check_id=spec.id,
                kind=self.kind,
                name=spec.name,
                status=status,
                duration_ms=duration_ms,
                summary=f"Log target not found: {raw_path}",
                details={"path": raw_path, "files_scanned": 0},
                timestamp=_utc_now(),
            )

        hits: List[Dict[str, Any]] = []
        for file_str in matched_files:
            fpath = Path(file_str)
            if not fpath.is_file():
                continue
            try:
                rel_label = str(fpath.relative_to(workspace))
            except ValueError:
                rel_label = fpath.name
            with fpath.open("r", encoding="utf-8", errors="replace") as handle:
                for line_no, line in enumerate(handle, start=1):
                    stripped = line.rstrip("\r\n")
                    if any(ex.search(stripped) for ex in excludes):
                        continue
                    for rx in compiled:
                        if rx.search(stripped):
                            hits.append(
                                {
                                    "file": rel_label,
                                    "line": line_no,
                                    "pattern": rx.pattern,
                                    "excerpt": stripped[:300],
                                }
                            )
                            break

        duration_ms = (time.perf_counter() - t0) * 1000.0
        status = CheckStatus.PASS if len(hits) <= max_matches else CheckStatus.FAIL
        excerpt_lines = [f"{h['file']}:{h['line']} [{h['pattern']}] {h['excerpt']}" for h in hits[:50]]
        summary = (
            f"Scanned {len(matched_files)} log file(s): {len(hits)} match(es) (threshold <= {max_matches})"
            if status == CheckStatus.PASS
            else f"Log error threshold exceeded: {len(hits)} match(es) > {max_matches} across {len(matched_files)} file(s)"
        )
        return CheckResult(
            check_id=spec.id,
            kind=self.kind,
            name=spec.name,
            status=status,
            duration_ms=duration_ms,
            summary=summary,
            stderr="\n".join(excerpt_lines),
            details={
                "files_scanned": len(matched_files),
                "match_count": len(hits),
                "max_matches": max_matches,
                "sample_hits": hits[:20],
            },
            artifacts={"log_matches.txt": "\n".join(excerpt_lines)} if excerpt_lines else {},
            timestamp=_utc_now(),
        )


class VerificationRunner:
    """Registry-backed orchestrator for executing pluggable verification checks."""

    def __init__(self, checkers: Optional[Mapping[str, Checker]] = None) -> None:
        self._checkers: Dict[str, Checker] = {
            "shell": ShellCheck(),
            "http": HttpCheck(),
            "contract": ContractCheck(),
            "json_schema": JsonSchemaCheck(),
            "log_pattern": LogPatternCheck(),
        }
        if checkers:
            for kind, checker in checkers.items():
                self._checkers[str(kind).lower()] = checker

    def register(self, kind: str, checker: Checker) -> None:
        self._checkers[str(kind).lower()] = checker

    def registered_kinds(self) -> Tuple[str, ...]:
        return tuple(sorted(self._checkers.keys()))

    def run_check(self, spec: CheckSpec, workspace: Path) -> CheckResult:
        checker = self._checkers.get(spec.kind.lower())
        if checker is None:
            return CheckResult(
                check_id=spec.id,
                kind=spec.kind,
                name=spec.name,
                status=CheckStatus.ERROR,
                duration_ms=0.0,
                summary=f"Unknown checker kind: {spec.kind!r}",
                timestamp=_utc_now(),
            )
        return checker.run(spec, workspace)

    def run_all(self, specs: Iterable[CheckSpec], workspace: Union[str, Path]) -> Tuple[CheckResult, ...]:
        ws = Path(workspace).resolve()
        results: List[CheckResult] = []
        for spec in specs:
            results.append(self.run_check(spec, ws))
        return tuple(results)
