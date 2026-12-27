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

from self_heal_harness.demo_sandbox import DEMO_TEMPLATES_DIR, materialize_demo_repo
from self_heal_harness.models import GuardrailPolicy, WorktreeBootstrapConfig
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

    def test_untracked_subdirectory_cannot_bypass_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            policy = GuardrailPolicy(max_files=2, max_changed_lines=100)
            isolator = WorktreeIsolator(repo, root / "worktrees", guardrails=policy)
            handle = isolator.create("TKT-UALL")

            nested = handle.worktree_path / "new_pkg" / "deep"
            nested.mkdir(parents=True, exist_ok=True)
            (nested / "a.py").write_text("A = 1\n", encoding="utf-8")
            (nested / "b.py").write_text("B = 2\n", encoding="utf-8")
            (nested / "server.pem").write_text("CERT\n", encoding="utf-8")

            diff = isolator.inspect_diff(handle.worktree_path)
            self.assertFalse(diff.guardrail_passed)
            self.assertEqual(diff.file_count, 3)
            self.assertIn("new_pkg/deep/server.pem", diff.files)
            joined = " | ".join(diff.violations)
            self.assertIn("max_files", joined)
            self.assertIn("new_pkg/deep/server.pem", joined)

    def test_worktree_bootstrap_symlinks_excluded_from_diff_and_reuse_cleans_junk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            # Create gitignored .venv in main repo
            venv_dir = repo / ".venv"
            venv_dir.mkdir()
            (venv_dir / "marker.txt").write_text("deps-ready\n", encoding="utf-8")
            (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.self-heal/\n.venv/\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", ".gitignore"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "ignore venv"], check=True, capture_output=True)

            setup_marker = "bootstrap_ok.tmp"
            bootstrap = WorktreeBootstrapConfig(
                symlink_paths=(".venv",),
                setup_commands=(
                    (
                        "{python}",
                        "-c",
                        f"import pathlib; assert pathlib.Path('.venv/marker.txt').exists(); pathlib.Path('{setup_marker}').write_text('ok')",
                    ),
                ),
            )
            isolator = WorktreeIsolator(repo, root / "worktrees", bootstrap=bootstrap)
            h1 = isolator.create("TKT-BOOT")
            self.assertTrue((h1.worktree_path / ".venv" / "marker.txt").is_file())
            self.assertTrue((h1.worktree_path / setup_marker).is_file())
            (h1.worktree_path / setup_marker).unlink()

            # Diff must completely ignore the bootstrapped .venv symlink
            diff_clean = isolator.inspect_diff(h1.worktree_path)
            self.assertEqual(diff_clean.file_count, 0)

            # Leave dirty edits & untracked junk in worktree, then reuse -> must clean junk & keep base_sha
            (h1.worktree_path / "stale_junk.txt").write_text("junk\n", encoding="utf-8")
            calc = h1.worktree_path / "billing_service" / "calculator.py"
            calc.write_text(calc.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")

            h2 = isolator.create("TKT-BOOT", base_sha=h1.base_sha)
            self.assertTrue(h2.reused)
            self.assertEqual(h2.base_sha, h1.base_sha)
            self.assertFalse((h2.worktree_path / "stale_junk.txt").exists())
            self.assertTrue((h2.worktree_path / ".venv" / "marker.txt").is_file())
            self.assertEqual(isolator.inspect_diff(h2.worktree_path).file_count, 0)

    def test_dirty_repo_detection_ignores_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            isolator = WorktreeIsolator(repo, repo / ".self-heal" / "worktrees")
            (repo / ".self-heal" / "ledger").mkdir(parents=True, exist_ok=True)
            (repo / ".self-heal" / "ledger" / "index.json").write_text("{}\n", encoding="utf-8")
            self.assertFalse(isolator.is_repo_dirty(ignore_paths=(repo / ".self-heal",)))

            (repo / "uncommitted.py").write_text("x = 1\n", encoding="utf-8")
            self.assertTrue(isolator.is_repo_dirty(ignore_paths=(repo / ".self-heal",)))

    def test_demo_templates_match_examples_byte_for_byte(self) -> None:
        examples_dir = Path(__file__).resolve().parents[1] / "examples" / "demo_service"
        template_files = sorted(
            p.relative_to(DEMO_TEMPLATES_DIR)
            for p in DEMO_TEMPLATES_DIR.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        example_files = sorted(
            p.relative_to(examples_dir)
            for p in examples_dir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        self.assertEqual(template_files, example_files)
        for rel in template_files:
            self.assertEqual(
                (DEMO_TEMPLATES_DIR / rel).read_bytes(),
                (examples_dir / rel).read_bytes(),
                msg=f"Drift detected in demo template: {rel}",
            )

    def test_guardrail_blocks_test_skip_bypass_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = materialize_demo_repo(root / "repo")
            policy = GuardrailPolicy(max_net_assertion_removals=0)
            isolator = WorktreeIsolator(repo, root / "worktrees", guardrails=policy)
            handle = isolator.create("TKT-SKIP")

            test_file = handle.worktree_path / "tests" / "test_billing_service.py"
            orig = test_file.read_text(encoding="utf-8")
            test_file.write_text(
                orig.replace("    def test_", "    @unittest.skip('flaky')\n    def test_", 1),
                encoding="utf-8",
            )
            diff = isolator.inspect_diff(handle.worktree_path)
            self.assertFalse(diff.guardrail_passed)
            self.assertTrue(
                any("skip" in v.lower() or "bypass" in v.lower() for v in diff.violations),
                f"Expected skip-bypass guardrail violation, got: {diff.violations}",
            )


if __name__ == "__main__":
    unittest.main()
