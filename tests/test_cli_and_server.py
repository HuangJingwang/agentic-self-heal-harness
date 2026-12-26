"""Tests for unified CLI commands and zero-dependency Studio Web Console API."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.cli import main as cli_main
from self_heal_harness.demo_sandbox import inject_fixable_bug, materialize_demo_repo
from self_heal_harness.server import HarnessController, create_http_server


def _http_json(url: str, method: str = "GET", payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


class CliAndServerTests(unittest.TestCase):
    def test_cli_lifecycle_init_verify_heal_tickets_ledger_review(self) -> None:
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
                # Static UI serves index.html
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("Agentic Self-Heal Harness", html)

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

                # Static assets (CSS + JS) are served cleanly
                with urllib.request.urlopen(f"{base}/styles.css", timeout=5) as css_resp:
                    self.assertEqual(css_resp.status, 200)
                    self.assertIn("--accent", css_resp.read().decode("utf-8"))
                with urllib.request.urlopen(f"{base}/app.js", timeout=5) as js_resp:
                    self.assertEqual(js_resp.status, 200)
                    self.assertIn("inject-fixable", js_resp.read().decode("utf-8"))
            finally:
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


if __name__ == "__main__":
    unittest.main()
