"""Tests for unified CLI commands and hardened Studio Web Console API."""

from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Optional

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.cli import main as cli_main
from self_heal_harness.demo_sandbox import (
    inject_fixable_bug,
    inject_stubborn_conflict,
    materialize_demo_repo,
)
from self_heal_harness.server import HarnessController, create_http_server


def _http_json(
    url: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: Dict[str, str] = {"X-Harness-Client": "test-suite"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


class CliAndServerTests(unittest.TestCase):
    def test_cli_lifecycle_init_verify_heal_tickets_ledger_review_breaker_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_dir = root / "scaffold"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["init", "--dir", str(init_dir), "--name", "cli-test"])
            self.assertEqual(rc, 0)
            self.assertTrue((init_dir / "harness.yaml").is_file())

            # Run CLI against materialized demo repo
            repo = materialize_demo_repo(root / "demo_repo")
            cfg = str(repo / "harness.yaml")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_verify_ok = cli_main(["verify", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc_verify_ok, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "passed")

            inject_fixable_bug(repo)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_heal = cli_main(["heal", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc_heal, 0)
            heal_data = json.loads(buf.getvalue())
            tid = heal_data["outcomes"][0]["ticket"]["ticket_id"]

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_tickets = cli_main(["tickets", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc_tickets, 0)
            self.assertEqual(json.loads(buf.getvalue())[0]["ticket_id"], tid)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_ledger = cli_main(["ledger", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc_ledger, 0)
            self.assertGreater(len(json.loads(buf.getvalue())["events"]), 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_rev = cli_main(["review", tid, "--config", cfg, "--repo", str(repo), "--approve", "--json"])
            self.assertEqual(rc_rev, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "resolved")

            # Clean up resolved worktree via `worktree cleanup`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_cln = cli_main(["worktree", "cleanup", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc_cln, 0)
            self.assertEqual(json.loads(buf.getvalue())["count"], 1)

    def test_cli_heal_exit_codes_and_breaker_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = materialize_demo_repo(Path(tmp) / "demo_repo")
            cfg = str(repo / "harness.yaml")
            inject_stubborn_conflict(repo)

            # Attempt 1 fails within budget -> exit code 1
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = cli_main(["heal", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc1, 1)

            # Attempt 2 trips circuit breaker -> exit code 2
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["heal", "--config", cfg, "--repo", str(repo), "--json"])
            self.assertEqual(rc2, 2)
            fp = json.loads(buf2.getvalue())["outcomes"][0]["ticket"]["fingerprint"]

            # `breaker reset` re-opens budget and queues ticket
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc_rst = cli_main(
                    ["breaker", "reset", "--config", cfg, "--repo", str(repo), "--fingerprint", fp, "--global", "--json"]
                )
            self.assertEqual(rc_rst, 0)
            self.assertFalse(json.loads(buf3.getvalue())["breaker"]["is_open"])

    def test_cli_demo_run(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo", "run", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["scenario_1"]["ticket_status"], "pending_review")
        self.assertEqual(data["scenario_2"]["attempt_2_status"], "circuit_broken")

    def test_web_console_http_api_full_interactive_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HarnessController(repo_root=tmp, state_dir=Path(tmp) / "state", demo_mode=True)
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # Static UI serves index.html with security headers
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("default-src 'self'", resp.headers.get("Content-Security-Policy") or "")
                    self.assertIn("Agentic Self-Heal Harness", html)
                    self.assertIn("btnRunHeal", html)

                # Verify clean baseline
                ver = _http_json(f"{base}/api/verify", method="POST", payload={})
                self.assertTrue(ver["ok"])
                self.assertEqual(ver["bundle"]["status"], "passed")
                run_id = ver["bundle"]["run_id"]

                run_detail = _http_json(f"{base}/api/runs/{run_id}")
                self.assertEqual(run_detail["run_id"], run_id)
                self.assertNotIn("bundle_dir", run_detail)

                # One-click inject fixable bug -> auto-heal -> pending_review
                fix_res = _http_json(f"{base}/api/demo/inject-fixable", method="POST", payload={})
                self.assertTrue(fix_res["ok"])
                tkt_id = fix_res["report"]["outcomes"][0]["ticket"]["ticket_id"]
                self.assertEqual(fix_res["report"]["outcomes"][0]["ticket"]["status"], "pending_review")

                tkt_detail = _http_json(f"{base}/api/tickets/{tkt_id}")
                self.assertIn("discounted = subtotal * (1.0 - discount_rate)", tkt_detail["diff_stats"]["unified_diff"])

                # Approve fix via review API
                rev_res = _http_json(
                    f"{base}/api/tickets/{tkt_id}/review",
                    method="POST",
                    payload={"action": "approve", "note": "Ship it"},
                )
                self.assertEqual(rev_res["ticket"]["status"], "resolved")

                # One-click inject stubborn conflict -> trips Circuit Breaker!
                stub_res = _http_json(f"{base}/api/demo/inject-stubborn", method="POST", payload={})
                self.assertTrue(stub_res["ok"])
                latest_oc = stub_res["latest_report"]["outcomes"][0]
                self.assertEqual(latest_oc["ticket"]["status"], "circuit_broken")

                ov = _http_json(f"{base}/api/overview")
                self.assertGreaterEqual(ov["kpi"]["breaker_trips"], 1)
                self.assertGreaterEqual(ov["kpi"]["total_runs"], 3)

                # Reset breaker via API
                reset_res = _http_json(
                    f"{base}/api/breaker/reset",
                    method="POST",
                    payload={"resetGlobal": True, "note": "Reset test"},
                )
                self.assertTrue(reset_res["ok"])
                self.assertFalse(reset_res["breaker"]["is_open"])

                # Reset demo sandbox via API
                demo_reset = _http_json(f"{base}/api/demo/reset", method="POST", payload={})
                self.assertTrue(demo_reset["ok"])

                # Unknown ticket returns HTTP 404
                with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                    _http_json(f"{base}/api/tickets/TKT-DOES-NOT-EXIST")
                self.assertEqual(ctx_404.exception.code, 404)

                # Static assets (CSS + JS) are served cleanly with UI upgrades intact
                with urllib.request.urlopen(f"{base}/styles.css", timeout=5) as css_resp:
                    css_text = css_resp.read().decode("utf-8")
                    self.assertEqual(css_resp.status, 200)
                    self.assertIn("--accent-solid", css_text)
                    self.assertIn("@media (max-width: 720px)", css_text)
                    self.assertIn("min-width: max-content", css_text)
                with urllib.request.urlopen(f"{base}/app.js", timeout=5) as js_resp:
                    js_text = js_resp.read().decode("utf-8")
                    self.assertEqual(js_resp.status, 200)
                    self.assertIn("X-Harness-Client", js_text)
                    self.assertIn("btnRejectTicket", js_text)
                    self.assertIn("btnCopyCheckout", js_text)
            finally:
                server.shutdown()
                server.server_close()

    def test_web_api_security_demo_gate_csrf_dns_rebinding_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = materialize_demo_repo(Path(tmp) / "real_repo")
            # Non-demo mode pointing at a real repo with harness.yaml
            ctrl = HarnessController(
                repo_root=repo,
                config_path=repo / "harness.yaml",
                state_dir=repo / ".self-heal",
                demo_mode=False,
            )
            self.assertFalse(ctrl.demo_mode)
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1) Demo endpoints MUST return 403 demo_endpoints_disabled outside demo_mode!
                for ep in ("/api/demo/reset", "/api/demo/inject-fixable", "/api/demo/inject-stubborn"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_demo:
                        _http_json(f"{base}{ep}", method="POST", payload={})
                    self.assertEqual(ctx_demo.exception.code, 403)
                    err_body = json.loads(ctx_demo.exception.read().decode("utf-8"))
                    self.assertEqual(err_body["error"], "demo_endpoints_disabled")

                # 2) Missing X-Harness-Client header -> 403
                req_no_hdr = urllib.request.Request(
                    f"{base}/api/verify",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_no_hdr:
                    urllib.request.urlopen(req_no_hdr, timeout=5)
                self.assertEqual(ctx_no_hdr.exception.code, 403)

                # 3) Wrong Content-Type -> 415
                req_bad_ct = urllib.request.Request(
                    f"{base}/api/verify",
                    data=b"{}",
                    headers={"Content-Type": "text/plain", "X-Harness-Client": "studio-web"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_ct:
                    urllib.request.urlopen(req_bad_ct, timeout=5)
                self.assertEqual(ctx_ct.exception.code, 415)

                # 4) Cross-origin Origin header -> 403
                with self.assertRaises(urllib.error.HTTPError) as ctx_orig:
                    _http_json(
                        f"{base}/api/verify",
                        method="POST",
                        payload={},
                        extra_headers={"Origin": "https://attacker.example"},
                    )
                self.assertEqual(ctx_orig.exception.code, 403)

                # 5) Sec-Fetch-Site: cross-site -> 403
                with self.assertRaises(urllib.error.HTTPError) as ctx_sfs:
                    _http_json(
                        f"{base}/api/verify",
                        method="POST",
                        payload={},
                        extra_headers={"Sec-Fetch-Site": "cross-site"},
                    )
                self.assertEqual(ctx_sfs.exception.code, 403)

                # 6) Evil Host header (DNS Rebinding) -> 403
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "POST",
                    "/api/verify",
                    body=b"{}",
                    headers={
                        "Host": "evil.example",
                        "Content-Type": "application/json",
                        "X-Harness-Client": "studio-web",
                    },
                )
                rebinding_resp = conn.getresponse()
                self.assertEqual(rebinding_resp.status, 403)
                conn.close()

                # 7) Malformed JSON -> 400
                req_bad_json = urllib.request.Request(
                    f"{base}/api/verify",
                    data=b"{not-json",
                    headers={"Content-Type": "application/json", "X-Harness-Client": "studio-web"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(req_bad_json, timeout=5)
                self.assertEqual(ctx_400.exception.code, 400)

                # 8) Oversized Content-Length (> 1 MiB) -> 413
                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn2.putrequest("POST", "/api/verify")
                conn2.putheader("Host", f"127.0.0.1:{port}")
                conn2.putheader("Content-Type", "application/json")
                conn2.putheader("X-Harness-Client", "studio-web")
                conn2.putheader("Content-Length", str(2 * 1024 * 1024))
                conn2.endheaders()
                resp_413 = conn2.getresponse()
                self.assertEqual(resp_413.status, 413)
                conn2.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_web_api_nonblocking_reads_and_409_during_active_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HarnessController(repo_root=tmp, state_dir=Path(tmp) / "state", demo_mode=True)
            started = threading.Event()
            release = threading.Event()
            orig_run_verify = ctrl.orchestrator.run_verify

            def slow_verify(*args: Any, **kwargs: Any):
                started.set()
                release.wait(timeout=5.0)
                return orig_run_verify(*args, **kwargs)

            ctrl.orchestrator.run_verify = slow_verify  # type: ignore[method-assign]
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                bg_result: Dict[str, Any] = {}

                def run_first() -> None:
                    bg_result["res"] = _http_json(f"{base}/api/verify", method="POST", payload={})

                t1 = threading.Thread(target=run_first)
                t1.start()
                self.assertTrue(started.wait(timeout=3.0))

                # GET /api/overview MUST respond immediately while verify holds _exec_lock!
                t0 = time.perf_counter()
                ov = _http_json(f"{base}/api/overview")
                elapsed = time.perf_counter() - t0
                self.assertTrue(ov["busy"])
                self.assertLess(elapsed, 1.5)

                # Concurrent POST /api/verify MUST return HTTP 409 Conflict!
                with self.assertRaises(urllib.error.HTTPError) as ctx_409:
                    _http_json(f"{base}/api/verify", method="POST", payload={})
                self.assertEqual(ctx_409.exception.code, 409)

                release.set()
                t1.join(timeout=10.0)
                self.assertTrue(bg_result["res"]["ok"])
            finally:
                release.set()
                server.shutdown()
                server.server_close()

    def test_web_api_rejects_invalid_review_action_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HarnessController(repo_root=tmp, state_dir=Path(tmp) / "state", demo_mode=True)
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                fix_res = _http_json(f"{base}/api/demo/inject-fixable", method="POST", payload={})
                tid = fix_res["report"]["outcomes"][0]["ticket"]["ticket_id"]
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    _http_json(
                        f"{base}/api/tickets/{tid}/review",
                        method="POST",
                        payload={"action": "invalid_action"},
                    )
                self.assertEqual(ctx_400.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_web_api_token_mode_and_500_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HarnessController(
                repo_root=tmp,
                state_dir=Path(tmp) / "state",
                demo_mode=True,
                api_token="launch-secret-token-42",
            )
            secret = "sk-" + "1234567890abcdef12345678"

            def exploding_verify() -> Dict[str, Any]:
                raise RuntimeError(f"boom while calling {secret}")

            ctrl.trigger_verify = exploding_verify  # type: ignore[method-assign]
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # Without X-Harness-Token -> 403
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    _http_json(f"{base}/api/verify", method="POST", payload={})
                self.assertEqual(ctx_403.exception.code, 403)

                # With valid X-Harness-Token -> triggers 500 with redacted secret
                with self.assertRaises(urllib.error.HTTPError) as ctx_500:
                    _http_json(
                        f"{base}/api/verify",
                        method="POST",
                        payload={},
                        extra_headers={"X-Harness-Token": "launch-secret-token-42"},
                    )
                self.assertEqual(ctx_500.exception.code, 500)
                body = json.loads(ctx_500.exception.read().decode("utf-8"))
                self.assertNotIn(secret, body["error"])
                self.assertIn("[REDACTED:API_KEY]", body["error"])
            finally:
                server.shutdown()
                server.server_close()

    def test_server_otel_trace_and_run_compare_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            state = root / "state"
            ctrl = HarnessController(repo_root=repo, state_dir=state, demo_mode=True)
            server, _ = create_http_server(host="127.0.0.1", port=0, controller=ctrl)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                ov0 = _http_json(f"{base}/api/overview")
                self.assertIn("requires_token", ov0)
                self.assertFalse(ov0["requires_token"])

                r1 = _http_json(f"{base}/api/verify", method="POST", payload={})
                inject_fixable_bug(ctrl._demo_repo_dir)
                r2 = _http_json(f"{base}/api/verify", method="POST", payload={})
                r1_id = r1["bundle"]["run_id"]
                r2_id = r2["bundle"]["run_id"]

                otel = _http_json(f"{base}/api/runs/{r2_id}/otel")
                self.assertEqual(otel["convention"], "opentelemetry.semconv.gen_ai")
                spans = otel["spans"]
                self.assertGreaterEqual(len(spans), 3)
                self.assertEqual(spans[0]["attributes"]["gen_ai.operation.name"], "invoke_agent")
                self.assertEqual(spans[0]["status"], "ERROR")
                # unit-tests failed after inject_fixable_bug, quote-contract passed -> status OK
                by_tool = {s["attributes"].get("gen_ai.tool.name"): s for s in spans[1:]}
                self.assertEqual(by_tool["unit-tests"]["status"], "ERROR")
                self.assertEqual(by_tool["quote-contract"]["status"], "OK")

                cmp_res = _http_json(f"{base}/api/runs/{r2_id}/compare?base={r1_id}")
                self.assertIn("unit-tests", cmp_res["new_failures"])
                self.assertTrue(cmp_res["digest_changed"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
