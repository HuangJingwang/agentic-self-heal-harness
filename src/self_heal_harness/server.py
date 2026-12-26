"""Zero-dependency HTTP API and Studio Web Console server for Agentic Self-Heal Harness."""

from __future__ import annotations

import json
import mimetypes
import shutil
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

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
from self_heal_harness.models import HarnessConfig
from self_heal_harness.orchestrator import HarnessOrchestrator

WEB_DIR = Path(__file__).resolve().parent / "web"


class HarnessController:
    """Thread-safe service controller backing the Studio Web Console API."""

    def __init__(
        self,
        *,
        repo_root: Optional[Union[str, Path]] = None,
        config_path: Optional[Union[str, Path]] = None,
        state_dir: Optional[Union[str, Path]] = None,
        demo_mode: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.demo_mode = bool(demo_mode)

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

    def _ensure_demo_orchestrator(self) -> HarnessOrchestrator:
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
        with self._lock:
            runs = self.orchestrator.evidence_store.list_runs(limit=100)
            passed_runs = sum(1 for r in runs if r.get("status") == "passed")
            pass_rate = round((passed_runs / len(runs)) * 100.0, 1) if runs else 100.0
            ledger_stats = self.orchestrator.ledger.stats_summary()
            return {
                "project_name": self.config.project_name,
                "demo_mode": self.demo_mode,
                "adapter": self.orchestrator.adapter.name,
                "adapters": list_adapter_statuses(),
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
                "breaker_config": self.orchestrator.ledger.breaker.config.to_dict(),
                "guardrails": self.config.guardrails.to_dict(),
            }

    def list_runs(self, limit: int = 30) -> Dict[str, Any]:
        with self._lock:
            runs = self.orchestrator.evidence_store.list_runs(limit=max(1, min(limit, 100)))
            return {"runs": runs, "count": len(runs)}

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            bundle = self.orchestrator.evidence_store.get_bundle(run_id)
            if bundle is None:
                return None
            data = bundle.to_dict()
            # Never expose raw local machine path in API responses.
            data.pop("bundle_dir", None)
            summary_md = self.orchestrator.evidence_store.read_artifact(run_id, "summary.md") or ""
            data["summary_markdown"] = summary_md
            return data

    def list_tickets(self, status: str = "all") -> Dict[str, Any]:
        with self._lock:
            tickets = [self._sanitize_ticket_dict(t.to_dict()) for t in self.orchestrator.ledger.list_tickets(status=status)]
            return {"tickets": tickets, "count": len(tickets)}

    def get_ticket(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            tk = self.orchestrator.ledger.get_ticket(ticket_id)
            if tk is None:
                return None
            data = self._sanitize_ticket_dict(tk.to_dict())
            data["breaker"] = self.orchestrator.ledger.evaluate_circuit_breaker(
                tk.fingerprint, ticket_title=tk.title
            ).to_dict()
            events = [
                e.to_dict()
                for e in self.orchestrator.ledger.load_events()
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
        with self._lock:
            events = [e.to_dict() for e in self.orchestrator.ledger.load_events(limit=max(1, min(limit, 200)))]
            events.reverse()
            return {"events": events, "count": len(events)}

    def trigger_verify(self) -> Dict[str, Any]:
        with self._lock:
            bundle = self.orchestrator.run_verify(metadata={"trigger": "web_console"})
            data = bundle.to_dict()
            data.pop("bundle_dir", None)
            return {"ok": True, "bundle": data}

    def trigger_heal(self) -> Dict[str, Any]:
        with self._lock:
            report = self.orchestrator.run_heal_cycle(metadata={"trigger": "web_console"})
            return {"ok": True, "report": self._sanitize_cycle_report(report.to_dict())}

    def review_ticket(self, ticket_id: str, action: str, note: str = "") -> Dict[str, Any]:
        with self._lock:
            act = (action or "").strip().lower()
            if act == "approve":
                tk = self.orchestrator.approve_ticket(ticket_id, note=note)
            elif act == "reject":
                tk = self.orchestrator.reject_ticket(ticket_id, note=note)
            elif act == "escalate":
                tk = self.orchestrator.escalate_ticket(ticket_id, reason=note)
            else:
                raise ValueError(f"Unsupported review action: {action!r}")
            return {"ok": True, "ticket": self._sanitize_ticket_dict(tk.to_dict())}

    def reset_breaker(self, fingerprint: str = "", reset_global: bool = False, note: str = "") -> Dict[str, Any]:
        with self._lock:
            res = self.orchestrator.reset_circuit_breaker(
                fingerprint=fingerprint,
                reset_global=reset_global,
                note=note or "Operator reset from Studio Web Console",
            )
            return {"ok": True, **res}

    def demo_inject_fixable(self) -> Dict[str, Any]:
        """Inject a real fixable logic bug into the isolated demo repo and execute all 6 stages."""
        with self._lock:
            demo_orch = self._ensure_demo_orchestrator()
            restore_clean_calculator(self._demo_repo_dir)
            inject_fixable_bug(self._demo_repo_dir)
            report = demo_orch.run_heal_cycle(metadata={"demo_scenario": "inject_fixable_bug"})
            # Restore baseline main afterwards so user can run clean verifications again if desired.
            restore_clean_calculator(self._demo_repo_dir)
            return {
                "ok": True,
                "scenario": "inject_fixable_bug",
                "report": self._sanitize_cycle_report(report.to_dict()),
            }

    def demo_inject_stubborn(self) -> Dict[str, Any]:
        """Inject a stubborn unfixable conflict and iterate until the Circuit Breaker trips."""
        with self._lock:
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
        with self._lock:
            for sub in ("evidence", "ledger", "worktrees", "demo_sandbox_repo"):
                target = self.state_dir / sub
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
            self._demo_orchestrator = None
            if self.demo_mode:
                materialize_demo_repo(self._demo_repo_dir)
                self.orchestrator = HarnessOrchestrator(
                    config=build_demo_config(state_dir=str(self.state_dir)),
                    repo_root=self._demo_repo_dir,
                    state_dir=self.state_dir,
                    adapter=RuleBasedDemoAdapter(),
                )
                self._demo_orchestrator = self.orchestrator
                self.orchestrator.run_verify(metadata={"demo_scenario": "clean_baseline"})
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


def make_request_handler(controller: HarnessController) -> type:
    """Create a stdlib HTTPRequestHandler bound to a HarnessController."""

    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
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
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 1024 * 1024))
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok"})
                    return
                if path == "/api/overview":
                    self._send_json(HTTPStatus.OK, controller.get_overview())
                    return
                if path == "/api/runs":
                    limit = int((qs.get("limit") or ["30"])[0])
                    self._send_json(HTTPStatus.OK, controller.list_runs(limit=limit))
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
                    limit = int((qs.get("limit") or ["50"])[0])
                    self._send_json(HTTPStatus.OK, controller.list_ledger(limit=limit))
                    return

                self._send_static(path)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            try:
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
            except (KeyError, FileNotFoundError) as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except (ValueError, InvalidTransitionError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return StudioHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8792,
    controller: Optional[HarnessController] = None,
) -> Tuple[ThreadingHTTPServer, HarnessController]:
    """Instantiate the ThreadingHTTPServer without starting its blocking loop."""
    ctrl = controller or HarnessController(demo_mode=True)
    server = ThreadingHTTPServer((host, port), make_request_handler(ctrl))
    return server, ctrl
