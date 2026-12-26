"""Real Git Worktree isolation manager with blast-radius guardrails and structured diffs.

Guarantees that automated self-healing edits NEVER touch the user's main working tree
or checkout branch. Every ticket receives its own isolated branch (`autofix/<ticket_id>`)
and separate `git worktree` directory.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

from self_heal_harness.models import DiffStats, GuardrailPolicy

_ASSERT_LINE_RE = re.compile(
    r"\b(assert\b|expect\(|self\.assert|assertEqual|assertTrue|assertFalse|assertRaises|assertThrows)"
)


@dataclass(frozen=True)
class WorktreeHandle:
    """Descriptor for an active isolated git worktree."""

    ticket_id: str
    branch_name: str
    base_ref: str
    base_sha: str
    worktree_path: Path
    reused: bool = False


class WorktreeError(RuntimeError):
    """Raised when git worktree operations fail."""


class WorktreeIsolator:
    """Creates, inspects, commits, and cleans up isolated git worktrees safely."""

    def __init__(
        self,
        repo_root: Union[str, Path],
        worktrees_root: Union[str, Path],
        guardrails: Optional[GuardrailPolicy] = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktrees_root = Path(worktrees_root).resolve()
        self.guardrails = guardrails or GuardrailPolicy()
        self._forbidden_regexes = tuple(
            re.compile(pat, re.IGNORECASE) for pat in self.guardrails.forbidden_path_patterns
        )

    @staticmethod
    def _run_git(cwd: Path, args: Sequence[str], timeout: int = 30, env: Optional[dict] = None) -> subprocess.CompletedProcess:
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=run_env,
        )

    def ensure_git_repo(self) -> None:
        chk = self._run_git(self.repo_root, ["rev-parse", "--is-inside-work-tree"])
        if chk.returncode != 0 or chk.stdout.strip() != "true":
            raise WorktreeError(f"Not a valid git repository: {self.repo_root}")

    def create(
        self,
        ticket_id: str,
        *,
        branch_name: Optional[str] = None,
        base_ref: str = "HEAD",
    ) -> WorktreeHandle:
        """Create (or reuse) an isolated git worktree on `autofix/<ticket_id>` without touching repo_root."""
        self.ensure_git_repo()
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", ticket_id.strip())
        branch = branch_name or f"autofix/{safe_id.lower()}"
        wt_path = self.worktrees_root / safe_id

        if wt_path.is_dir() and (wt_path / ".git").exists():
            sha_proc = self._run_git(wt_path, ["rev-parse", "--short=10", "HEAD"])
            return WorktreeHandle(
                ticket_id=ticket_id,
                branch_name=branch,
                base_ref=base_ref,
                base_sha=sha_proc.stdout.strip() if sha_proc.returncode == 0 else "",
                worktree_path=wt_path,
                reused=True,
            )

        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self._run_git(self.repo_root, ["worktree", "prune"])

        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)

        branch_exists = self._run_git(self.repo_root, ["rev-parse", "--verify", branch]).returncode == 0
        if branch_exists:
            cmd = ["worktree", "add", str(wt_path), branch]
        else:
            cmd = ["worktree", "add", "-b", branch, str(wt_path), base_ref]

        proc = self._run_git(self.repo_root, cmd, timeout=60)
        if proc.returncode != 0:
            raise WorktreeError(
                f"Failed to create isolated worktree for {ticket_id}: {(proc.stderr or proc.stdout).strip()}"
            )

        sha_proc = self._run_git(wt_path, ["rev-parse", "--short=10", "HEAD"])
        base_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""
        return WorktreeHandle(
            ticket_id=ticket_id,
            branch_name=branch,
            base_ref=base_ref,
            base_sha=base_sha,
            worktree_path=wt_path,
            reused=False,
        )

    def inspect_diff(
        self,
        worktree_path: Union[str, Path],
        *,
        policy: Optional[GuardrailPolicy] = None,
        base_ref: Optional[str] = None,
    ) -> DiffStats:
        """Compute changed files, unified diff, and blast-radius guardrail compliance."""
        wt = Path(worktree_path).resolve()
        active_policy = policy or self.guardrails
        forbidden_rxs = (
            tuple(re.compile(pat, re.IGNORECASE) for pat in active_policy.forbidden_path_patterns)
            if policy is not None
            else self._forbidden_regexes
        )

        changed_files: List[str] = []
        untracked_files: List[str] = []

        if base_ref:
            # Include committed changes since base_ref plus working tree changes.
            names_proc = self._run_git(wt, ["diff", "--name-only", base_ref])
            for ln in (names_proc.stdout or "").splitlines():
                rel = ln.strip()
                if rel and rel not in changed_files:
                    changed_files.append(rel)

        status_proc = self._run_git(wt, ["status", "--porcelain"])
        for line in (status_proc.stdout or "").splitlines():
            if len(line) < 4:
                continue
            code = line[:2]
            rel = line[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if not rel or rel.startswith(("node_modules/", ".venv/", "__pycache__/")):
                continue
            if rel not in changed_files:
                changed_files.append(rel)
            if code == "??":
                untracked_files.append(rel)

        diff_args = ["diff", "--unified=3", base_ref] if base_ref else ["diff", "--unified=3", "HEAD"]
        diff_proc = self._run_git(wt, diff_args)
        diff_chunks: List[str] = [diff_proc.stdout or ""]

        # Append synthetic unified diff for untracked files so they are audited & displayed.
        for ufile in untracked_files:
            full = wt / ufile
            if full.is_file():
                try:
                    lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                chunk = [
                    f"diff --git a/{ufile} b/{ufile}",
                    "new file mode 100644",
                    "--- /dev/null",
                    f"+++ b/{ufile}",
                    f"@@ -0,0 +1,{len(lines)} @@",
                    *[f"+{ln}" for ln in lines],
                ]
                diff_chunks.append("\n".join(chunk) + "\n")

        unified_diff = "\n".join(c for c in diff_chunks if c.strip())

        added = 0
        removed = 0
        asserts_added = 0
        asserts_removed = 0
        for line in unified_diff.splitlines():
            if line.startswith(("+++", "---", "@@", "diff --git", "index ", "new file", "deleted file")):
                continue
            if line.startswith("+"):
                added += 1
                if _ASSERT_LINE_RE.search(line[1:]):
                    asserts_added += 1
            elif line.startswith("-"):
                removed += 1
                if _ASSERT_LINE_RE.search(line[1:]):
                    asserts_removed += 1

        violations: List[str] = []
        if len(changed_files) > active_policy.max_files:
            violations.append(
                f"Changed file count ({len(changed_files)}) exceeds max_files ({active_policy.max_files})"
            )
        if (added + removed) > active_policy.max_changed_lines:
            violations.append(
                f"Total changed lines ({added + removed}) exceeds max_changed_lines ({active_policy.max_changed_lines})"
            )
        for fpath in changed_files:
            for rx in forbidden_rxs:
                if rx.search(fpath):
                    violations.append(f"Modified forbidden protected path: {fpath}")
                    break
        if asserts_removed > asserts_added + active_policy.max_net_assertion_removals:
            violations.append(
                f"Net assertion removals detected (removed {asserts_removed}, added {asserts_added}); "
                "weakening tests to force green builds is prohibited"
            )

        return DiffStats(
            files=tuple(changed_files),
            lines_added=added,
            lines_removed=removed,
            asserts_added=asserts_added,
            asserts_removed=asserts_removed,
            guardrail_passed=len(violations) == 0,
            violations=tuple(violations),
            unified_diff=unified_diff[:16000],
        )

    def commit_changes(
        self,
        worktree_path: Union[str, Path],
        message: str,
        *,
        files: Optional[Sequence[str]] = None,
        author_name: str = "Self-Heal Harness Bot",
        author_email: str = "self-heal-bot@example.com",
    ) -> str:
        """Stage and commit verified changes strictly inside the isolated worktree branch."""
        wt = Path(worktree_path).resolve()
        if files:
            add_proc = self._run_git(wt, ["add", "--", *files])
        else:
            add_proc = self._run_git(wt, ["add", "-A"])
        if add_proc.returncode != 0:
            raise WorktreeError(f"git add failed in worktree: {(add_proc.stderr or add_proc.stdout).strip()}")

        staged = self._run_git(wt, ["diff", "--cached", "--name-only"])
        if not (staged.stdout or "").strip():
            return ""

        git_env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        commit_proc = self._run_git(wt, ["commit", "-m", message], env=git_env)
        if commit_proc.returncode != 0:
            raise WorktreeError(
                f"git commit failed in worktree: {(commit_proc.stderr or commit_proc.stdout).strip()}"
            )
        sha_proc = self._run_git(wt, ["rev-parse", "--short=10", "HEAD"])
        return sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""

    def cleanup(
        self,
        worktree_path: Union[str, Path],
        *,
        branch_name: str = "",
        delete_branch: bool = False,
    ) -> None:
        """Remove an isolated worktree directory cleanly; optionally remove its autofix branch."""
        wt = Path(worktree_path).resolve()
        if wt.exists():
            self._run_git(self.repo_root, ["worktree", "remove", "--force", str(wt)])
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        self._run_git(self.repo_root, ["worktree", "prune"])
        if delete_branch and branch_name:
            self._run_git(self.repo_root, ["branch", "-D", branch_name])

    def list_worktrees(self) -> List[str]:
        proc = self._run_git(self.repo_root, ["worktree", "list", "--porcelain"])
        if proc.returncode != 0:
            return []
        paths: List[str] = []
        for line in (proc.stdout or "").splitlines():
            if line.startswith("worktree "):
                paths.append(line[len("worktree ") :].strip())
        return paths
