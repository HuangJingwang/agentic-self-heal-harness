"""Tests for real Git Worktree isolation and blast-radius guardrails."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from self_heal_harness.demo_sandbox import materialize_demo_repo
from self_heal_harness.models import GuardrailPolicy
from self_heal_harness.worktree import WorktreeIsolator


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


class WorktreeIsolatorTests(unittest.TestCase):
    def test_create_edit_commit_and_cleanup_never_pollutes_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            main_sha_before = _git_out(repo, "rev-parse", "HEAD")

            isolator = WorktreeIsolator(repo, root / "worktrees")
            handle = isolator.create("TKT-101")
            self.assertEqual(handle.branch_name, "autofix/tkt-101")
            self.assertTrue(handle.worktree_path.is_dir())

            # Modify file inside worktree only
            calc = handle.worktree_path / "billing_service" / "calculator.py"
            calc.write_text(calc.read_text(encoding="utf-8") + "\n# isolated edit\n", encoding="utf-8")

            # Also add an untracked file to verify untracked diff visibility
            (handle.worktree_path / "notes.txt").write_text("diagnostic note\n", encoding="utf-8")

            diff = isolator.inspect_diff(handle.worktree_path)
            self.assertTrue(diff.guardrail_passed)
            self.assertEqual(diff.file_count, 2)
            self.assertIn("notes.txt", diff.files)
            self.assertIn("+diagnostic note", diff.unified_diff)

            commit_sha = isolator.commit_changes(handle.worktree_path, "fix: isolated patch")
            self.assertTrue(bool(commit_sha))

            # Main branch and working tree remain 100% untouched!
            self.assertEqual(_git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
            self.assertEqual(_git_out(repo, "rev-parse", "HEAD"), main_sha_before)
            self.assertEqual(_git_out(repo, "status", "--porcelain"), "")
            self.assertFalse((repo / "notes.txt").exists())

            # Cleanup removes directory but preserves autofix branch for merge
            isolator.cleanup(handle.worktree_path, branch_name=handle.branch_name, delete_branch=False)
            self.assertFalse(handle.worktree_path.exists())
            branches = _git_out(repo, "branch", "--list", "autofix/tkt-101")
            self.assertIn("autofix/tkt-101", branches)

    def test_guardrails_block_forbidden_paths_and_excess_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            policy = GuardrailPolicy(max_files=1, max_changed_lines=10, max_net_assertion_removals=0)
            isolator = WorktreeIsolator(repo, root / "worktrees", guardrails=policy)
            handle = isolator.create("TKT-202")

            # Violate forbidden path + max_files + max_changed_lines simultaneously
            (handle.worktree_path / ".env.production").write_text("MODE=prod\n", encoding="utf-8")
            (handle.worktree_path / "extra.py").write_text("\n".join(f"x_{i} = {i}" for i in range(15)) + "\n", encoding="utf-8")

            diff = isolator.inspect_diff(handle.worktree_path)
            self.assertFalse(diff.guardrail_passed)
            joined = " | ".join(diff.violations)
            self.assertIn("max_files", joined)
            self.assertIn("max_changed_lines", joined)
            self.assertIn(".env.production", joined)

    def test_guardrails_block_test_assertion_weakening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            policy = GuardrailPolicy(max_files=4, max_changed_lines=100, max_net_assertion_removals=0)
            isolator = WorktreeIsolator(repo, root / "worktrees", guardrails=policy)
            handle = isolator.create("TKT-303")

            test_file = handle.worktree_path / "tests" / "test_billing_service.py"
            lines = [ln for ln in test_file.read_text(encoding="utf-8").splitlines() if "assertEqual" not in ln]
            test_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            diff = isolator.inspect_diff(handle.worktree_path)
            self.assertFalse(diff.guardrail_passed)
            self.assertGreater(diff.asserts_removed, 0)
            self.assertTrue(any("assertion" in v.lower() for v in diff.violations))


if __name__ == "__main__":
    unittest.main()
