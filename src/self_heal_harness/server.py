"""Zero-dependency HTTP API and Studio Web Console server for Agentic Self-Heal Harness.

Security model:
  - Demo fault-injection and destructive reset endpoints strictly gated by `demo_mode=True` (HTTP 403 otherwise)
  - 3-layer POST defense against DNS Rebinding and CSRF:
      1. `Host` header allowlist (loopback / configured bind host only)
      2. `Origin` / `Sec-Fetch-Site` / `Referer` same-origin verification
      3. `Content-Type: application/json` + `X-Harness-Client` (or explicit `X-Harness-Token`)
  - Split read vs execution locking: GET reads never block while verify/heal runs; concurrent executions return HTTP 409
  - Strict JSON payload validation (400 / 413), security response headers, and SecretRedactor on 500 errors
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import shutil
import threading
import urllib.parse
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Set, Tuple, Union

from self_heal_harness.adapters import RuleBasedDemoAdapter, list_adapter_statuses
from self_heal_harness.config import load_config
from self_heal_harness.demo_sandbox import (
    build_demo_config,
    inject_fixable_bug,
    inject_stubborn_conflict,
    materialize_demo_repo,
    restore_clean_calculator,
)
from self_heal_harness.ledger import InvalidTransitionError
from self_heal_harness.orchestrator import DirtyWorkspaceError, HarnessOrchestrator
from self_heal_harness.redactor import SecretRedactor

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_JSON_BODY_BYTES = 1024 * 1024  # 1 MiB

_TEXT_CHARSET_TYPES = frozenset(
    {
        "application/json",
        "application/javascript",
        "text/javascript",
        "image/svg+xml",
    }
)


class ExecutionBusyError(RuntimeError):
    """Raised when a mutating verify/heal/demo execution is already running (HTTP 409)."""


class BadRequestError(ValueError):
    """Raised on malformed request payloads or query parameters (HTTP 400)."""


class PayloadTooLargeError(ValueError):
    """Raised when a request payload exceeds MAX_JSON_BODY_BYTES (HTTP 413)."""


class HarnessController:
    """Thread-safe service controller backing the Studio Web Console API."""

    def __init__(
        self,
        *,
        repo_root: Optional[Union[str, Path]] = None,
        config_path: Optional[Union[str, Path]] = None,
        state_dir: Optional[Union[str, Path]] = None,
        demo_mode: bool = False,
        api_token: str = "",
    ) -> None:
        # `_state_lock` guards brief reference swaps; `_exec_lock` serializes long executions
        # without blocking read-only GET endpoints (`/api/overview`, `/api/tickets`, `/api/ledger`).
        self._state_lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self.demo_mode = bool(demo_mode)
        self.api_token = (api_token or "").strip()
        self._redactor = SecretRedactor()

        base_root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
        cfg_file = Path(config_path).resolve() if config_path else (base_root / "harness.yaml")

        if not self.demo_mode and cfg_file.is_file():
            self.config = load_config(cfg_file)
            self.repo_root = base_root
            self.state_dir = (
                Path(state_dir).resolve()
                if state_dir
                else (self.repo_root / self.config.state_dir).resolve()
            )
            self.orchestrator = HarnessOrchestrator(
                config=self.config,
                repo_root=self.repo_root,
                state_dir=self.state_dir,
            )
            self._demo_repo_dir = self.state_dir / "demo_sandbox_repo"
            self._demo_orchestrator: Optional[HarnessOrchestrator] = None
        else:
            self.demo_mode = True
            self.state_dir = (
                Path(state_dir).resolve()
                if state_dir
                else (base_root / ".self-heal-studio-demo").resolve()
            )
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self._demo_repo_dir = self.state_dir / "demo_sandbox_repo"
            if not (self._demo_repo_dir / ".git").exists():
                materialize_demo_repo(self._demo_repo_dir)
            self.config = build_demo_config(state_dir=str(self.state_dir))
            self.repo_root = self._demo_repo_dir
            self.orchestrator = HarnessOrchestrator(
                config=self.config,
                repo_root=self._demo_repo_dir,
                state_dir=self.state_dir,
                adapter=RuleBasedDemoAdapter(),
            )
            self._demo_orchestrator = self.orchestrator

    @contextmanager
    def _acquire_execution(self) -> Iterator[None]:
        if not self._exec_lock.acquire(blocking=False):
            raise ExecutionBusyError(
                "Another verification or self-heal execution is already in progress."
            )
        try:
            yield
        finally:
            self._exec_lock.release()

    def _current_orchestrator(self) -> HarnessOrchestrator:
        with self._state_lock:
            return self.orchestrator

    def _ensure_demo_orchestrator(self) -> HarnessOrchestrator:
        if not self.demo_mode:
            raise PermissionError("demo_endpoints_disabled")
        with self._state_lock:
            if self._demo_orchestrator is not None and (self._demo_repo_dir / ".git").exists():
                return self._demo_orchestrator
            materialize_demo_repo(self._demo_repo_dir)
            demo_cfg = build_demo_config(state_dir=str(self.state_dir))
            self._demo_orchestrator = HarnessOrchestrator(
                config=demo_cfg,
                repo_root=self._demo_repo_dir,
                state_dir=self.state_dir,
                evidence_store=self.orchestrator.evidence_store,
                ledger=self.orchestrator.ledger,
                adapter=RuleBasedDemoAdapter(),
            )
            return self._demo_orchestrator

    def get_overview(self) -> Dict[str, Any]:
        orch = self._current_orchestrator()
        runs = orch.evidence_store.list_runs(limit=100)
        passed_runs = sum(1 for r in runs if r.get("status") == "passed")
        pass_rate = round((passed_runs / len(runs)) * 100.0, 1) if runs else 100.0
        ledger_stats = orch.ledger.stats_summary()
        return {
            "project_name": orch.config.project_name,
            "demo_mode": self.demo_mode,
            "requires_token": bool(self.api_token),
            "busy": self._exec_lock.locked(),
            "adapter": orch.adapter.name,
            "adapters": list_adapter_statuses(orch.config),
            "kpi": {
                "total_runs": len(runs),
                "passed_runs": passed_runs,
                "failed_runs": len(runs) - passed_runs,
                "pass_rate": pass_rate,
                "active_tickets": ledger_stats["active_tickets"],
                "pending_review": ledger_stats["pending_review"],
                "needs_decision": ledger_stats["needs_decision"],
                "circuit_broken": ledger_stats["circuit_broken"],
                "resolved_tickets": ledger_stats["resolved"],
                "breaker_trips": ledger_stats["total_breaker_trips"],
            },
            "breaker": ledger_stats["global_breaker"],
            "breaker_config": orch.ledger.breaker.config.to_dict(),
            "guardrails": orch.config.guardrails.to_dict(),
        }

    def list_runs(self, limit: int = 30) -> Dict[str, Any]:
        orch = self._current_orchestrator()
        runs = orch.evidence_store.list_runs(limit=max(1, min(limit, 100)))
        return {"runs": runs, "count": len(runs)}

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        orch = self._current_orchestrator()
        bundle = orch.evidence_store.get_bundle(run_id)
        if bundle is None:
            return None
        data = bundle.to_dict()
        # Never expose raw local machine path in API responses.
        data.pop("bundle_dir", None)
        summary_md = orch.evidence_store.read_artifact(run_id, "summary.md") or ""
        data["summary_markdown"] = summary_md
        return data

    def get_run_otel(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Export an EvidenceBundle as an OpenTelemetry GenAI Semantic Conventions span tree."""
        orch = self._current_orchestrator()
        bundle = orch.evidence_store.get_bundle(run_id)
        if bundle is None:
            return None
        trace_id = (bundle.content_digest or run_id).replace("-", "")[:32].ljust(32, "0")
        root_span_id = trace_id[:16]
        spans: List[Dict[str, Any]] = [
            {
                "trace_id": trace_id,
                "span_id": root_span_id,
                "parent_span_id": "",
                "name": "invoke_agent self_heal_harness.verify",
                "kind": "INTERNAL",
                "status": "OK" if bundle.status == "passed" else "ERROR",
                "duration_ms": bundle.duration_ms,
                "attributes": {
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.agent.name": "agentic-self-heal-harness",
                    "gen_ai.system": orch.adapter.name,
                    "harness.run_id": bundle.run_id,
                    "harness.project": orch.config.project_name,
                    "harness.git_branch": bundle.git_branch or "",
                    "harness.git_sha": bundle.git_sha or "",
                    "harness.content_digest": bundle.content_digest,
                    "harness.checks.total": bundle.total_checks,
                    "harness.checks.passed": bundle.passed_checks,
                    "harness.checks.failed": bundle.failed_checks,
                },
            }
        ]
        for idx, chk in enumerate(bundle.checks, start=1):
            spans.append(
                {
                    "trace_id": trace_id,
                    "span_id": f"{idx:016x}",
                    "parent_span_id": root_span_id,
                    "name": f"execute_tool {chk.kind}:{chk.check_id}",
                    "kind": "CLIENT",
                    "status": "OK" if chk.passed else "ERROR",
                    "duration_ms": chk.duration_ms,
                    "attributes": {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": chk.check_id,
                        "gen_ai.tool.type": chk.kind,
                        "harness.check.name": chk.name,
                        "harness.check.status": chk.status,
                        "harness.check.exit_code": chk.exit_code if chk.exit_code is not None else -1,
                    },
                }
            )
        return {
            "schema_url": "https://opentelemetry.io/schemas/1.30.0",
            "convention": "opentelemetry.semconv.gen_ai",
            "run_id": bundle.run_id,
            "trace_id": trace_id,
            "spans": spans,
        }

    def compare_runs(self, run_id: str, base_run_id: str) -> Optional[Dict[str, Any]]:
        orch = self._current_orchestrator()
        return orch.evidence_store.compare(base_run_id, run_id)

    def list_tickets(self, status: str = "all") -> Dict[str, Any]:
        orch = self._current_orchestrator()
        tickets = [
            self._sanitize_ticket_dict(t.to_dict())
            for t in orch.ledger.list_tickets(status=status)
        ]
        return {"tickets": tickets, "count": len(tickets)}

    def get_ticket(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        orch = self._current_orchestrator()
        tk = orch.ledger.get_ticket(ticket_id)
        if tk is None:
            return None
        data = self._sanitize_ticket_dict(tk.to_dict())
        data["breaker"] = orch.ledger.evaluate_circuit_breaker(
            tk.fingerprint, ticket_title=tk.title
        ).to_dict()
        events = [
            e.to_dict()
            for e in orch.ledger.load_events()
            if e.ticket_id == ticket_id
        ]
        data["events"] = events[-30:]
        return data

    @staticmethod
    def _sanitize_ticket_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(raw)
        if out.get("worktree_path"):
            out["worktree_name"] = Path(str(out["worktree_path"])).name
            out["worktree_path"] = f"<worktrees>/{Path(str(out['worktree_path'])).name}"
        return out

    def list_ledger(self, limit: int = 50) -> Dict[str, Any]:
        orch = self._current_orchestrator()
        events = [e.to_dict() for e in orch.ledger.load_events(limit=max(1, min(limit, 200)))]
        events.reverse()
        return {"events": events, "count": len(events)}

    def trigger_verify(self) -> Dict[str, Any]:
        with self._acquire_execution():
            orch = self._current_orchestrator()
            bundle = orch.run_verify(metadata={"trigger": "web_console"})
            data = bundle.to_dict()
            data.pop("bundle_dir", None)
            return {"ok": True, "bundle": data}

    def trigger_heal(self) -> Dict[str, Any]:
        with self._acquire_execution():
            orch = self._current_orchestrator()
            report = orch.run_heal_cycle(metadata={"trigger": "web_console"})
            return {"ok": True, "report": self._sanitize_cycle_report(report.to_dict())}

    def review_ticket(self, ticket_id: str, action: str, note: str = "") -> Dict[str, Any]:
        orch = self._current_orchestrator()
        act = (action or "").strip().lower()
        if act == "approve":
            tk = orch.approve_ticket(ticket_id, note=note)
        elif act == "reject":
            tk = orch.reject_ticket(ticket_id, note=note)
        elif act == "escalate":
            tk = orch.escalate_ticket(ticket_id, reason=note)
        else:
            raise ValueError(f"Unsupported review action: {action!r}")
        return {"ok": True, "ticket": self._sanitize_ticket_dict(tk.to_dict())}

    def reset_breaker(self, fingerprint: str = "", reset_global: bool = False, note: str = "") -> Dict[str, Any]:
        orch = self._current_orchestrator()
        res = orch.reset_circuit_breaker(
            fingerprint=fingerprint,
            reset_global=reset_global,
            note=note or "Operator reset from Studio Web Console",
        )
        return {"ok": True, **res}

    def demo_inject_fixable(self) -> Dict[str, Any]:
        """Inject a real fixable logic bug into the isolated demo repo and execute all 6 stages."""
        if not self.demo_mode:
            raise PermissionError("demo_endpoints_disabled")
        with self._acquire_execution():
            demo_orch = self._ensure_demo_orchestrator()
            restore_clean_calculator(self._demo_repo_dir)
            inject_fixable_bug(self._demo_repo_dir)
            report = demo_orch.run_heal_cycle(metadata={"demo_scenario": "inject_fixable_bug"})
            restore_clean_calculator(self._demo_repo_dir)
            return {
                "ok": True,
                "scenario": "inject_fixable_bug",
                "report": self._sanitize_cycle_report(report.to_dict()),
            }

    def demo_inject_stubborn(self) -> Dict[str, Any]:
        """Inject a stubborn unfixable conflict and iterate until the Circuit Breaker trips."""
        if not self.demo_mode:
            raise PermissionError("demo_endpoints_disabled")
        with self._acquire_execution():
            demo_orch = self._ensure_demo_orchestrator()
            restore_clean_calculator(self._demo_repo_dir)
            inject_stubborn_conflict(self._demo_repo_dir)

            reports = []
            max_loops = max(2, demo_orch.ledger.breaker.config.max_attempts_per_fingerprint + 1)
            for idx in range(max_loops):
                rep = demo_orch.run_heal_cycle(metadata={"demo_scenario": f"inject_stubborn_cycle_{idx + 1}"})
                reports.append(self._sanitize_cycle_report(rep.to_dict()))
                if rep.outcomes and rep.outcomes[0].action_taken in ("circuit_broken", "needs_decision"):
                    break

            restore_clean_calculator(self._demo_repo_dir)
            return {
                "ok": True,
                "scenario": "inject_stubborn_conflict",
                "cycles_executed": len(reports),
                "latest_report": reports[-1] if reports else None,
                "reports": reports,
            }

    def demo_reset(self) -> Dict[str, Any]:
        """Reset demo sandbox repo, evidence archive, and ledger for a clean walkthrough."""
        if not self.demo_mode:
            raise PermissionError("demo_endpoints_disabled")
        with self._acquire_execution():
            for sub in ("evidence", "ledger", "worktrees", "demo_sandbox_repo"):
                target = self.state_dir / sub
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
            materialize_demo_repo(self._demo_repo_dir)
            new_cfg = build_demo_config(state_dir=str(self.state_dir))
            new_orch = HarnessOrchestrator(
                config=new_cfg,
                repo_root=self._demo_repo_dir,
                state_dir=self.state_dir,
                adapter=RuleBasedDemoAdapter(),
            )
            with self._state_lock:
                self.config = new_cfg
                self.orchestrator = new_orch
                self._demo_orchestrator = new_orch
            new_orch.run_verify(metadata={"demo_scenario": "clean_baseline"})
            return {"ok": True, "message": "Demo sandbox reset to clean baseline."}

    def _sanitize_cycle_report(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(raw)
        if isinstance(out.get("bundle"), dict):
            out["bundle"].pop("bundle_dir", None)
        cleaned_outcomes = []
        for oc in out.get("outcomes") or []:
            item = dict(oc)
            if isinstance(item.get("ticket"), dict):
                item["ticket"] = self._sanitize_ticket_dict(item["ticket"])
            cleaned_outcomes.append(item)
        out["outcomes"] = cleaned_outcomes
        return out


def _extract_host_only(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    if ":" in raw:
        return raw.split(":", 1)[0]
    return raw


def _parse_url_host_port(url_value: str) -> Tuple[str, str, Optional[int]]:
    parsed = urllib.parse.urlparse(url_value)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return scheme, hostname, port


def make_request_handler(
    controller: HarnessController,
    *,
    allowed_hosts: Optional[Set[str]] = None,
) -> type:
    """Create a hardened stdlib HTTPRequestHandler bound to a HarnessController."""
    host_allowlist: Set[str] = {"127.0.0.1", "localhost", "::1"}
    if allowed_hosts:
        for h in allowed_hosts:
            cleaned = _extract_host_only(h)
            if cleaned and cleaned not in ("0.0.0.0", "::"):
                host_allowlist.add(cleaned)

    redactor = SecretRedactor()

    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _write_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
                "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
            )

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._write_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_static(self, rel_path: str) -> None:
            clean = "index.html" if rel_path in ("", "/") else rel_path.lstrip("/")
            target = (WEB_DIR / clean).resolve()
            try:
                target.relative_to(WEB_DIR.resolve())
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
                return
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            media_type = ctype or "application/octet-stream"
            if media_type.startswith("text/") or media_type in _TEXT_CHARSET_TYPES:
                content_type = f"{media_type}; charset=utf-8"
            else:
                content_type = media_type
            self.send_response(HTTPStatus.OK)
            self._write_security_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _validate_host(self) -> bool:
            host_header = self.headers.get("Host") or ""
            hostname = _extract_host_only(host_header)
            if not hostname or hostname not in host_allowlist:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_host_header"})
                return False
            return True

        def _validate_post_security(self) -> bool:
            # Layer 1: Host allowlist (anti-DNS-Rebinding)
            if not self._validate_host():
                return False

            # Layer 2: Origin / Sec-Fetch-Site / Referer same-origin validation (anti-CSRF)
            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross_origin_forbidden"})
                return False

            server_port = getattr(self.server, "server_port", None)
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                scheme, orig_host, orig_port = _parse_url_host_port(origin)
                if (
                    scheme not in ("http", "https")
                    or orig_host not in host_allowlist
                    or (server_port is not None and orig_port != server_port)
                ):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross_origin_forbidden"})
                    return False
            else:
                referer = (self.headers.get("Referer") or "").strip()
                if referer:
                    scheme, ref_host, ref_port = _parse_url_host_port(referer)
                    if (
                        scheme not in ("http", "https")
                        or ref_host not in host_allowlist
                        or (server_port is not None and ref_port != server_port)
                    ):
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross_origin_forbidden"})
                        return False

            # Layer 3: Strict Content-Type + custom client header (or launch token)
            raw_ctype = (self.headers.get("Content-Type") or "").strip()
            media_type = raw_ctype.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "content_type_must_be_application_json"},
                )
                return False

            if controller.api_token:
                supplied = (self.headers.get("X-Harness-Token") or "").strip()
                if not supplied or not hmac.compare_digest(supplied, controller.api_token):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_or_missing_token"})
                    return False
            else:
                client_hdr = (self.headers.get("X-Harness-Client") or "").strip()
                if not client_hdr:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "missing_client_header"})
                    return False

            return True

        def _read_json_body(self) -> Dict[str, Any]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BadRequestError("Invalid Content-Length header") from exc
            if length < 0:
                raise BadRequestError("Negative Content-Length header")
            if length > MAX_JSON_BODY_BYTES:
                raise PayloadTooLargeError(f"Request payload exceeds {MAX_JSON_BODY_BYTES} byte limit")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise BadRequestError("Request body must be valid UTF-8") from exc
            if not decoded.strip():
                return {}
            try:
                parsed = json.loads(decoded)
            except json.JSONDecodeError as exc:
                raise BadRequestError(f"Malformed JSON request body: {exc.msg}") from exc
            if not isinstance(parsed, dict):
                raise BadRequestError("JSON request body must be a JSON object")
            return parsed

        @staticmethod
        def _parse_int_param(qs: Dict[str, list[str]], key: str, default: int) -> int:
            raw = (qs.get(key) or [str(default)])[0]
            try:
                return int(raw)
            except ValueError as exc:
                raise BadRequestError(f"Query parameter {key!r} must be an integer") from exc

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path.startswith("/api/") and not self._validate_host():
                return

            try:
                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok"})
                    return
                if path == "/api/overview":
                    self._send_json(HTTPStatus.OK, controller.get_overview())
                    return
                if path == "/api/runs":
                    limit = self._parse_int_param(qs, "limit", 30)
                    self._send_json(HTTPStatus.OK, controller.list_runs(limit=limit))
                    return
                if path.startswith("/api/runs/") and path.endswith("/otel"):
                    run_id = urllib.parse.unquote(path[len("/api/runs/") : -len("/otel")])
                    data = controller.get_run_otel(run_id)
                    if data is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "run_not_found"})
                    else:
                        self._send_json(HTTPStatus.OK, data)
                    return
                if path.startswith("/api/runs/") and path.endswith("/compare"):
                    run_id = urllib.parse.unquote(path[len("/api/runs/") : -len("/compare")])
                    base_id = (qs.get("base") or [""])[0].strip()
                    if not base_id:
                        raise BadRequestError("Query parameter 'base' is required")
                    data = controller.compare_runs(run_id, base_id)
                    if data is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "run_not_found"})
                    else:
                        self._send_json(HTTPStatus.OK, data)
                    return
                if path.startswith("/api/runs/"):
                    run_id = urllib.parse.unquote(path[len("/api/runs/") :])
                    data = controller.get_run(run_id)
                    if data is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "run_not_found"})
                    else:
                        self._send_json(HTTPStatus.OK, data)
                    return
                if path == "/api/tickets":
                    status = (qs.get("status") or ["all"])[0]
                    self._send_json(HTTPStatus.OK, controller.list_tickets(status=status))
                    return
                if path.startswith("/api/tickets/"):
                    tid = urllib.parse.unquote(path[len("/api/tickets/") :])
                    data = controller.get_ticket(tid)
                    if data is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "ticket_not_found"})
                    else:
                        self._send_json(HTTPStatus.OK, data)
                    return
                if path == "/api/ledger":
                    limit = self._parse_int_param(qs, "limit", 50)
                    self._send_json(HTTPStatus.OK, controller.list_ledger(limit=limit))
                    return

                self._send_static(path)
            except BadRequestError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": redactor.redact_text(str(exc))},
                )

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if not self._validate_post_security():
                return

            try:
                body = self._read_json_body()

                if path == "/api/verify":
                    self._send_json(HTTPStatus.OK, controller.trigger_verify())
                    return
                if path == "/api/heal":
                    self._send_json(HTTPStatus.OK, controller.trigger_heal())
                    return
                if path.startswith("/api/tickets/") and path.endswith("/review"):
                    tid = urllib.parse.unquote(path[len("/api/tickets/") : -len("/review")])
                    action = str(body.get("action") or "")
                    note = str(body.get("note") or "")
                    self._send_json(HTTPStatus.OK, controller.review_ticket(tid, action, note=note))
                    return
                if path == "/api/breaker/reset":
                    fp = str(body.get("fingerprint") or "")
                    reset_global = bool(body.get("resetGlobal", body.get("reset_global", False)))
                    note = str(body.get("note") or "")
                    self._send_json(
                        HTTPStatus.OK,
                        controller.reset_breaker(fingerprint=fp, reset_global=reset_global, note=note),
                    )
                    return
                if path.startswith("/api/demo/"):
                    if not controller.demo_mode:
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "demo_endpoints_disabled"})
                        return
                    if path == "/api/demo/inject-fixable":
                        self._send_json(HTTPStatus.OK, controller.demo_inject_fixable())
                        return
                    if path == "/api/demo/inject-stubborn":
                        self._send_json(HTTPStatus.OK, controller.demo_inject_stubborn())
                        return
                    if path == "/api/demo/reset":
                        self._send_json(HTTPStatus.OK, controller.demo_reset())
                        return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_endpoint"})
            except PayloadTooLargeError as exc:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            except ExecutionBusyError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "execution_in_progress", "detail": str(exc)},
                )
            except DirtyWorkspaceError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "dirty_workspace", "detail": str(exc)})
            except (KeyError, FileNotFoundError) as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except (BadRequestError, ValueError, InvalidTransitionError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": redactor.redact_text(str(exc))},
                )

    return StudioHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8792,
    controller: Optional[HarnessController] = None,
) -> Tuple[ThreadingHTTPServer, HarnessController]:
    """Instantiate the ThreadingHTTPServer without starting its blocking loop."""
    ctrl = controller or HarnessController(demo_mode=True)
    server = ThreadingHTTPServer(
        (host, port),
        make_request_handler(ctrl, allowed_hosts={host}),
    )
    return server, ctrl
