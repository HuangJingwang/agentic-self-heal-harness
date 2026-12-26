"""Tests for all 5 pluggable AgentAdapters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.adapters import (
    AdapterContext,
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexCLIAdapter,
    FixRule,
    RuleBasedDemoAdapter,
    ShellAgentAdapter,
    create_adapter,
    list_adapter_statuses,
)
from self_heal_harness.models import (
    FailureCategory,
    FailureFingerprint,
    HealTicket,
    TicketStatus,
    TriageDecision,
)


def _sample_context(worktree: Path) -> AdapterContext:
    fp = FailureFingerprint("fp-test", "unit-tests", FailureCategory.CODE_BUG, "sig", "AssertionError")
    triage = TriageDecision(fp, FailureCategory.CODE_BUG, 0.9, True, "auto_heal", "bug")
    ticket = HealTicket(
        ticket_id="TKT-ADAPTER-1",
        fingerprint="fp-test",
        check_id="unit-tests",
        title="Unit test failed",
        category=FailureCategory.CODE_BUG,
        status=TicketStatus.RUNNING,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        branch_name="autofix/tkt-adapter-1",
    )
    return AdapterContext(
        ticket=ticket,
        triage=triage,
        worktree_path=worktree,
        prompt="Fix the bug inside this isolated worktree.",
    )


class AdaptersTests(unittest.TestCase):
    def test_antigravity_adapter_reads_env_and_calls_connect_rpc(self) -> None:
        captured: Dict[str, Any] = {}

        def fake_requester(url: str, headers: Dict[str, str], body: bytes, timeout: float) -> Dict[str, Any]:
            captured["url"] = url
            captured["headers"] = headers
            captured["body"] = json.loads(body.decode("utf-8"))
            captured["timeout"] = timeout
            if url.endswith("/CreateConversation"):
                return {"conversation": {"id": "conv-123", "state": {"runState": "RUN_STATE_RUNNING"}}}
            return {"conversation": {"id": "conv-123", "state": {"runState": "RUN_STATE_IDLE", "summary": "Done"}}}

        prev_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        prev_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        try:
            unconfigured = AntigravityAdapter(requester=fake_requester)
            self.assertFalse(unconfigured.is_available())

            os.environ["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:41234"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "ephemeral-csrf-value"
            adapter = AntigravityAdapter(model="pro", requester=fake_requester)
            self.assertTrue(adapter.is_available())

            with tempfile.TemporaryDirectory() as tmp:
                res = adapter.dispatch(_sample_context(Path(tmp)))
                self.assertTrue(res.ok)
                self.assertEqual(res.session_id, "conv-123")
                self.assertEqual(captured["url"], "http://127.0.0.1:41234/product.v1.ConversationService/CreateConversation")
                self.assertEqual(captured["headers"]["Connect-Protocol-Version"], "1")
                self.assertEqual(captured["headers"]["x-antigravity-csrf-token"], "ephemeral-csrf-value")
                self.assertEqual(captured["body"]["model"], "pro")

                status = adapter.get_conversation_status("conv-123")
                self.assertEqual(status["run_state"], "RUN_STATE_IDLE")
        finally:
            if prev_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = prev_addr
            else:
                os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            if prev_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = prev_tok
            else:
                os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)

    def test_codex_and_claude_cli_adapters_invoke_with_worktree_cwd(self) -> None:
        calls: List[Dict[str, Any]] = []

        def fake_runner(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
            calls.append({"cmd": cmd, "cwd": kwargs.get("cwd")})
            return subprocess.CompletedProcess(cmd, 0, stdout="patched", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            ctx = _sample_context(wt)

            codex = CodexCLIAdapter(binary="/opt/fake/codex", runner=fake_runner)
            c_res = codex.dispatch(ctx)
            self.assertTrue(c_res.ok)
            self.assertEqual(calls[0]["cmd"][:3], ["/opt/fake/codex", "exec", "--full-auto"])
            self.assertEqual(calls[0]["cwd"], str(wt))

            claude = ClaudeCodeAdapter(binary="/opt/fake/claude", runner=fake_runner)
            cl_res = claude.dispatch(ctx)
            self.assertTrue(cl_res.ok)
            self.assertEqual(calls[1]["cmd"][:2], ["/opt/fake/claude", "-p"])
            self.assertEqual(calls[1]["cwd"], str(wt))

    def test_shell_agent_adapter_substitutes_placeholders_and_cleans_prompt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            marker = wt / "out.txt"
            script = (
                "import pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]).read_text(); "
                "pathlib.Path(sys.argv[2]).write_text(sys.argv[3] + ':' + str(len(p)))"
            )
            adapter = ShellAgentAdapter(
                command_template=[sys.executable, "-c", script, "{prompt_file}", str(marker), "{ticket_id}"]
            )
            self.assertTrue(adapter.is_available())
            res = adapter.dispatch(_sample_context(wt))
            self.assertTrue(res.ok)
            self.assertTrue(marker.read_text(encoding="utf-8").startswith("TKT-ADAPTER-1:"))

    def test_rule_based_demo_adapter_applies_matching_rule_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            target = wt / "module.py"
            target.write_text("VALUE = 1  # BROKEN\n", encoding="utf-8")

            adapter = RuleBasedDemoAdapter(
                rules=(FixRule("r1", "*.py", "VALUE = 1  # BROKEN", "VALUE = 2", "Fixed value"),),
                allow_builtin_demo_rules=False,
            )
            res1 = adapter.dispatch(_sample_context(wt))
            self.assertTrue(res1.ok)
            self.assertEqual(res1.modified_files, ("module.py",))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            # Second dispatch has no matching broken marker -> reports failure cleanly
            res2 = adapter.dispatch(_sample_context(wt))
            self.assertFalse(res2.ok)

    def test_factory_and_status_listing(self) -> None:
        self.assertEqual(create_adapter("demo").name, "demo")
        self.assertEqual(create_adapter("antigravity").name, "antigravity")
        self.assertEqual(create_adapter("codex").name, "codex")
        self.assertEqual(create_adapter("claude").name, "claude")
        self.assertEqual(create_adapter("shell", {"command_template": ["echo"]}).name, "shell")
        with self.assertRaises(ValueError):
            create_adapter("does-not-exist")
        statuses = list_adapter_statuses()
        self.assertTrue(statuses["demo"]["available"])
        self.assertIn("antigravity", statuses)

    def test_cli_adapters_handle_missing_binary_and_timeout(self) -> None:
        def timeout_runner(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
            raise subprocess.TimeoutExpired(cmd=["codex"], timeout=1.0)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _sample_context(Path(tmp))
            codex_to = CodexCLIAdapter(binary="/opt/fake/codex", timeout_seconds=1.0, runner=timeout_runner)
            res_to = codex_to.dispatch(ctx)
            self.assertFalse(res_to.ok)
            self.assertEqual(res_to.exit_code, 124)

            claude_to = ClaudeCodeAdapter(binary="/opt/fake/claude", timeout_seconds=1.0, runner=timeout_runner)
            res_cl_to = claude_to.dispatch(ctx)
            self.assertFalse(res_cl_to.ok)
            self.assertEqual(res_cl_to.exit_code, 124)

            empty_shell = ShellAgentAdapter(command_template=())
            self.assertFalse(empty_shell.is_available())
            self.assertFalse(empty_shell.dispatch(ctx).ok)


if __name__ == "__main__":
    unittest.main()
