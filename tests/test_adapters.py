"""Tests for all 5 pluggable AgentAdapters and the managed subprocess runner."""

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
    run_managed_subprocess,
)
from self_heal_harness.models import (
    FailureCategory,
    FailureFingerprint,
    HarnessConfig,
    HealTicket,
    TicketStatus,
    TriageDecision,
)


def _sample_context(worktree: Path, *, timeout_seconds: float = 240.0) -> AdapterContext:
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
        timeout_seconds=timeout_seconds,
        extra_env={"CUSTOM_ADAPTER_FLAG": "1"},
    )


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: List[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += dt


class AdaptersTests(unittest.TestCase):
    def test_antigravity_adapter_reads_env_sends_worktree_and_polls_to_idle(self) -> None:
        calls: List[Dict[str, Any]] = []
        poll_count = {"n": 0}

        def fake_requester(url: str, headers: Dict[str, str], body: bytes, timeout: float) -> Dict[str, Any]:
            parsed = json.loads(body.decode("utf-8"))
            calls.append({"url": url, "headers": headers, "body": parsed, "timeout": timeout})
            if url.endswith("/CreateConversation"):
                return {"conversation": {"id": "conv-123", "state": {"runState": "RUN_STATE_RUNNING"}}}
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return {"conversation": {"id": "conv-123", "state": {"runState": "RUN_STATE_RUNNING"}}}
            return {"conversation": {"id": "conv-123", "state": {"runState": "RUN_STATE_IDLE", "summary": "Patched"}}}

        clock = _FakeClock()
        prev_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        prev_tok = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        try:
            unconfigured = AntigravityAdapter(requester=fake_requester)
            self.assertFalse(unconfigured.is_available())

            os.environ["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:41234"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "ephemeral-csrf-value"
            adapter = AntigravityAdapter(
                model="pro",
                poll_interval_seconds=1.0,
                max_poll_interval_seconds=4.0,
                requester=fake_requester,
                sleep_fn=clock.sleep,
                clock=clock,
            )
            self.assertTrue(adapter.is_available())

            with tempfile.TemporaryDirectory() as tmp:
                wt = Path(tmp).resolve()
                res = adapter.dispatch(_sample_context(wt))
                self.assertTrue(res.ok)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.session_id, "conv-123")
                self.assertEqual(len(calls), 3)  # Create + 2 GetConversation polls
                self.assertEqual(
                    calls[0]["url"],
                    "http://127.0.0.1:41234/product.v1.ConversationService/CreateConversation",
                )
                self.assertEqual(calls[0]["headers"]["Connect-Protocol-Version"], "1")
                self.assertEqual(calls[0]["headers"]["x-antigravity-csrf-token"], "ephemeral-csrf-value")
                self.assertEqual(calls[0]["body"]["model"], "pro")
                self.assertEqual(calls[0]["body"]["worktreePath"], str(wt))
                self.assertEqual(calls[0]["body"]["metadata"]["worktreePath"], str(wt))
                self.assertEqual(calls[1]["url"], "http://127.0.0.1:41234/product.v1.ConversationService/GetConversation")
                # Exponential backoff verified: 1.0s then 2.0s
                self.assertEqual(clock.sleeps, [1.0, 2.0])
        finally:
            if prev_addr is not None:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = prev_addr
            else:
                os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            if prev_tok is not None:
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = prev_tok
            else:
                os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)

    def test_antigravity_adapter_failed_cancelled_timeout_and_non_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp).resolve()

            # 1) FAILED terminal state -> ok=False, exit_code=1
            clock_fail = _FakeClock()

            def req_fail(url: str, _h: Dict[str, str], _b: bytes, _t: float) -> Dict[str, Any]:
                if url.endswith("/CreateConversation"):
                    return {"conversation": {"id": "c-fail", "state": {"runState": "RUN_STATE_RUNNING"}}}
                return {"conversation": {"id": "c-fail", "state": {"runState": "FAILED", "summary": "tool error"}}}

            ad_fail = AntigravityAdapter(
                address="127.0.0.1:41234",
                csrf_token="tok",
                requester=req_fail,
                sleep_fn=clock_fail.sleep,
                clock=clock_fail,
            )
            r_fail = ad_fail.dispatch(_sample_context(wt, timeout_seconds=10.0))
            self.assertFalse(r_fail.ok)
            self.assertEqual(r_fail.exit_code, 1)

            # 2) Never completes before deadline -> exit_code=124
            clock_to = _FakeClock()

            def req_running(_url: str, _h: Dict[str, str], _b: bytes, _t: float) -> Dict[str, Any]:
                return {"conversation": {"id": "c-to", "state": {"runState": "RUN_STATE_RUNNING"}}}

            ad_to = AntigravityAdapter(
                address="127.0.0.1:41234",
                csrf_token="tok",
                poll_interval_seconds=1.0,
                max_poll_interval_seconds=4.0,
                requester=req_running,
                sleep_fn=clock_to.sleep,
                clock=clock_to,
            )
            r_to = ad_to.dispatch(_sample_context(wt, timeout_seconds=5.0))
            self.assertFalse(r_to.ok)
            self.assertEqual(r_to.exit_code, 124)
            self.assertEqual(sum(clock_to.sleeps), 5.0)

            # 3) wait_for_completion=False returns immediately without polling
            seen_urls: List[str] = []

            def req_nowait(url: str, _h: Dict[str, str], _b: bytes, _t: float) -> Dict[str, Any]:
                seen_urls.append(url)
                return {"conversation": {"id": "c-nw", "state": {"runState": "RUN_STATE_RUNNING"}}}

            ad_nw = AntigravityAdapter(
                address="127.0.0.1:41234",
                csrf_token="tok",
                wait_for_completion=False,
                requester=req_nowait,
            )
            r_nw = ad_nw.dispatch(_sample_context(wt))
            self.assertTrue(r_nw.ok)
            self.assertEqual(len(seen_urls), 1)
            self.assertTrue(seen_urls[0].endswith("/CreateConversation"))

    def test_codex_and_claude_cli_adapters_invoke_with_stdin_and_worktree_cwd(self) -> None:
        calls: List[Dict[str, Any]] = []

        def fake_runner(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
            calls.append(
                {
                    "cmd": cmd,
                    "cwd": kwargs.get("cwd"),
                    "input": kwargs.get("input"),
                    "env": kwargs.get("env"),
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="patched", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            ctx = _sample_context(wt)

            codex = CodexCLIAdapter(binary="/opt/fake/codex", runner=fake_runner)
            c_res = codex.dispatch(ctx)
            self.assertTrue(c_res.ok)
            self.assertEqual(
                calls[0]["cmd"],
                [
                    "/opt/fake/codex",
                    "exec",
                    "--sandbox",
                    "workspace-write",
                    "-c",
                    "approval_policy=never",
                    "-",
                ],
            )
            self.assertNotIn("--full-auto", calls[0]["cmd"])
            self.assertEqual(calls[0]["cwd"], str(wt))
            self.assertEqual(calls[0]["input"], ctx.prompt)
            self.assertEqual(calls[0]["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(calls[0]["env"]["CUSTOM_ADAPTER_FLAG"], "1")

            claude = ClaudeCodeAdapter(binary="/opt/fake/claude", runner=fake_runner)
            cl_res = claude.dispatch(ctx)
            self.assertTrue(cl_res.ok)
            self.assertEqual(
                calls[1]["cmd"],
                ["/opt/fake/claude", "-p", "--permission-mode", "acceptEdits", "--max-turns", "15"],
            )
            self.assertEqual(calls[1]["cwd"], str(wt))
            self.assertEqual(calls[1]["input"], ctx.prompt)

    def test_claude_factory_preserves_defaults_and_supports_new_options(self) -> None:
        default_claude = create_adapter("claude")
        assert isinstance(default_claude, ClaudeCodeAdapter)
        self.assertEqual(default_claude.extra_args, ("--permission-mode", "acceptEdits"))
        self.assertEqual(default_claude.max_turns, 15)

        captured_cmd: List[str] = []

        def json_runner(cmd: List[str], **_kwargs: Any) -> subprocess.CompletedProcess:
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"session_id": "sess-99"}), stderr="")

        custom_claude = create_adapter(
            "claude",
            {
                "binary": "/opt/fake/claude",
                "extra_args": ["--permission-mode", "bypassPermissions"],
                "allowed_tools": ["Edit", "Read", "Bash"],
                "max_turns": 8,
                "output_format": "json",
            },
        )
        assert isinstance(custom_claude, ClaudeCodeAdapter)
        custom_claude._runner = json_runner
        with tempfile.TemporaryDirectory() as tmp:
            res = custom_claude.dispatch(_sample_context(Path(tmp)))
            self.assertTrue(res.ok)
            self.assertEqual(res.session_id, "sess-99")
            self.assertIn("--allowedTools", captured_cmd)
            self.assertIn("Edit,Read,Bash", captured_cmd)
            self.assertIn("--max-turns", captured_cmd)
            self.assertIn("8", captured_cmd)
            self.assertIn("--output-format", captured_cmd)
            self.assertIn("json", captured_cmd)

    def test_shell_agent_whitelist_placeholders_and_type_validation(self) -> None:
        with self.assertRaises(TypeError):
            ShellAgentAdapter(command_template="echo hello")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            create_adapter("shell", {"command_template": "echo hello"})

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            marker = wt / "out.txt"
            # Includes non-placeholder braces (`{print $1}` and JSON `{a: 1}`) that must NOT crash!
            script = (
                "import pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]).read_text(); "
                "pathlib.Path(sys.argv[2]).write_text(sys.argv[3] + '|' + sys.argv[4] + '|' + str(len(p)))"
            )
            adapter = ShellAgentAdapter(
                command_template=[
                    sys.executable,
                    "-c",
                    script,
                    "{prompt_file}",
                    str(marker),
                    "{ticket_id}",
                    "awk '{print $1}' {\"k\": 1}",
                ]
            )
            self.assertTrue(adapter.is_available())
            res = adapter.dispatch(_sample_context(wt))
            self.assertTrue(res.ok)
            content = marker.read_text(encoding="utf-8")
            self.assertTrue(content.startswith("TKT-ADAPTER-1|awk '{print $1}' {\"k\": 1}|"))

    def test_rule_based_demo_adapter_applies_matching_rule_and_accepts_dicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            target = wt / "module.py"
            target.write_text("VALUE = 1  # BROKEN\n", encoding="utf-8")

            adapter = create_adapter(
                "demo",
                {
                    "allow_builtin_demo_rules": False,
                    "rules": [
                        {
                            "name": "r1",
                            "file_glob": "*.py",
                            "find_text": "VALUE = 1  # BROKEN",
                            "replace_text": "VALUE = 2",
                            "description": "Fixed value",
                        }
                    ],
                },
            )
            res1 = adapter.dispatch(_sample_context(wt))
            self.assertTrue(res1.ok)
            self.assertEqual(res1.modified_files, ("module.py",))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            res2 = adapter.dispatch(_sample_context(wt))
            self.assertFalse(res2.ok)

    def test_factory_and_status_listing_reflects_config(self) -> None:
        self.assertEqual(create_adapter("demo").name, "demo")
        self.assertEqual(create_adapter("antigravity").name, "antigravity")
        self.assertEqual(create_adapter("codex", {"sandbox_mode": "read-only"}).name, "codex")
        self.assertEqual(create_adapter("claude").name, "claude")
        self.assertEqual(create_adapter("shell", {"command_template": ["echo"]}).name, "shell")
        with self.assertRaises(ValueError):
            create_adapter("does-not-exist")

        default_statuses = list_adapter_statuses()
        self.assertTrue(default_statuses["demo"]["available"])
        self.assertFalse(default_statuses["shell"]["available"])

        cfg = HarnessConfig(
            adapter="shell",
            adapter_config={"command_template": ["echo", "{ticket_id}"]},
        )
        configured_statuses = list_adapter_statuses(cfg)
        self.assertTrue(configured_statuses["shell"]["available"])

    def test_managed_subprocess_timeout_preserves_partial_output_and_redacts(self) -> None:
        secret = "sk-" + "1234567890abcdef12345678"
        script = (
            "import sys, time; "
            f"print('starting with {secret}', flush=True); "
            "time.sleep(10)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = run_managed_subprocess(
                [sys.executable, "-c", script],
                cwd=tmp,
                timeout=1.2,
            )
            self.assertTrue(res.timed_out)
            self.assertEqual(res.returncode, 124)
            self.assertIn("[REDACTED:API_KEY]", res.stdout)
            self.assertNotIn(secret, res.stdout)

    def test_cli_adapters_handle_missing_binary_and_timeout(self) -> None:
        def timeout_runner(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
            raise subprocess.TimeoutExpired(cmd=["codex"], timeout=1.0, output="partial out", stderr="partial err")

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _sample_context(Path(tmp))
            codex_to = CodexCLIAdapter(binary="/opt/fake/codex", timeout_seconds=1.0, runner=timeout_runner)
            res_to = codex_to.dispatch(ctx)
            self.assertFalse(res_to.ok)
            self.assertEqual(res_to.exit_code, 124)
            self.assertEqual(res_to.stdout, "partial out")
            self.assertEqual(res_to.stderr, "partial err")

            claude_to = ClaudeCodeAdapter(binary="/opt/fake/claude", timeout_seconds=1.0, runner=timeout_runner)
            res_cl_to = claude_to.dispatch(ctx)
            self.assertFalse(res_cl_to.ok)
            self.assertEqual(res_cl_to.exit_code, 124)
            self.assertEqual(res_cl_to.stdout, "partial out")

            empty_shell = ShellAgentAdapter(command_template=())
            self.assertFalse(empty_shell.is_available())
            self.assertFalse(empty_shell.dispatch(ctx).ok)


if __name__ == "__main__":
    unittest.main()
