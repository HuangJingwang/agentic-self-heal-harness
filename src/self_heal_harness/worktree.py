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
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

from self_heal_harness.models import DiffStats, GuardrailPolicy, WorktreeBootstrapConfig

_ASSERT_LINE_RE = re.compile(
    r"\b(assert\b|expect\(|self\.assert|assertEqual|assertTrue|assertFalse|assertRaises|assertThrows)"
)
_SKIP_BYPASS_RE = re.compile(
    r"(@\s*(?:unittest\.skip\w*|pytest\.mark\.(?:skip\w*|xfail))\b|\b(?:it|test|describe)\.skip\s*\(|#\[\s*ignore\b)"
)
_DIFF_MAX_CHARS = 16000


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


def _normalize_rel_posix(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _unquote_git_path(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    return text.replace("\\", "/")


class WorktreeIsolator:
    """Creates, bootstraps, inspects, commits, and cleans up isolated git worktrees safely."""

    def __init__(
        self,
        repo_root: Union[str, Path],
        worktrees_root: Union[str, Path],
        guardrails: Optional[GuardrailPolicy] = None,
        bootstrap: Optional[WorktreeBootstrapConfig] = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktrees_root = Path(worktrees_root).resolve()
        self.guardrails = guardrails or GuardrailPolicy()
        self.bootstrap = bootstrap or WorktreeBootstrapConfig()
        self._forbidden_regexes = tuple(
            re.compile(pat, re.IGNORECASE) for pat in self.guardrails.forbidden_path_patterns
        )
        self._symlink_rel_paths = tuple(
            p
            for p in (_normalize_rel_posix(raw) for raw in self.bootstrap.symlink_paths)
            if p and not Path(p).is_absolute() and ".." not in Path(p).parts
        )

    @staticmethod
    def _run_git(
        cwd: Path,
        args: Sequence[str],
        timeout: int = 30,
        env: Optional[dict] = None,
    ) -> subprocess.CompletedProcess:
        run_env = os.environ.copy()
        run_env["GIT_TERMINAL_PROMPT"] = "0"
        if env:
            run_env.update(env)
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=run_env,
        )

    def ensure_git_repo(self) -> None:
        chk = self._run_git(self.repo_root, ["rev-parse", "--is-inside-work-tree"])
        if chk.returncode != 0 or chk.stdout.strip() != "true":
            raise WorktreeError(f"Not a valid git repository: {self.repo_root}")

    def _is_bootstrap_symlink_path(self, rel_posix: str) -> bool:
        norm = _normalize_rel_posix(rel_posix)
        for sp in self._symlink_rel_paths:
            if norm == sp or norm.startswith(sp + "/"):
                return True
        return False

    @staticmethod
    def _is_link_or_junction(path: Path) -> bool:
        if path.is_symlink():
            return True
        if os.name == "nt":  # pragma: no cover - Windows
            try:
                st = os.lstat(str(path))
                return bool(getattr(st, "st_reparse_tag", 0))
            except OSError:
                return False
        return False

    def _remove_managed_symlinks(self, wt_path: Path) -> None:
        for sp in self._symlink_rel_paths:
            dst = wt_path / sp
            if not self._is_link_or_junction(dst):
                continue
            try:
                if os.name == "nt" and not dst.is_symlink() and dst.is_dir():  # pragma: no cover - Windows
                    os.rmdir(str(dst))
                else:
                    dst.unlink()
            except OSError:
                pass

    def _apply_bootstrap(self, wt_path: Path, *, run_setup_commands: bool) -> None:
        for sp in self._symlink_rel_paths:
            src = (self.repo_root / sp).resolve()
            dst = wt_path / sp
            if not src.exists():
                continue
            if self._is_link_or_junction(dst) or dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(src, dst, target_is_directory=src.is_dir())
            except OSError:
                # Best-effort fallback on Windows without symlink privileges: NTFS junction for dirs.
                if os.name == "nt" and src.is_dir():  # pragma: no cover - Windows
                    subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=15,
                    )

        if not run_setup_commands:
            return

        for cmd_tuple in self.bootstrap.setup_commands:
            cmd = [sys.executable if part in ("{python}", "PYTHON") else str(part) for part in cmd_tuple]
            proc = subprocess.run(
                cmd,
                cwd=str(wt_path),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:300]
                raise WorktreeError(
                    f"Worktree bootstrap setup command failed (exit {proc.returncode}): {' '.join(cmd)} | {detail}"
                )

    def get_dirty_files(self, *, ignore_paths: Sequence[Union[str, Path]] = ()) -> List[str]:
        """Return uncommitted or untracked paths in `repo_root`, ignoring harness state paths."""
        self.ensure_git_repo()
        ignore_prefixes: List[str] = [".self-heal", ".self-heal-studio-demo"]
        for raw_path in ignore_paths:
            p = Path(raw_path)
            if p.is_absolute():
                try:
                    rel = p.resolve().relative_to(self.repo_root)
                    norm = _normalize_rel_posix(str(rel))
                    if norm:
                        ignore_prefixes.append(norm)
                except ValueError:
                    continue
            else:
                norm = _normalize_rel_posix(str(p))
                if norm:
                    ignore_prefixes.append(norm)

        proc = self._run_git(
            self.repo_root,
            ["-c", "core.quotepath=false", "status", "--porcelain", "-uall"],
        )
        if proc.returncode != 0:
            raise WorktreeError(f"Failed to inspect git status: {(proc.stderr or proc.stdout).strip()}")

        dirty: List[str] = []
        for raw_line in (proc.stdout or "").splitlines():
            if len(raw_line) < 4:
                continue
            rel = raw_line[3:]
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1]
            rel = _normalize_rel_posix(_unquote_git_path(rel))
            if not rel:
                continue
            if any(rel == pref or rel.startswith(pref + "/") for pref in ignore_prefixes):
                continue
            if rel not in dirty:
                dirty.append(rel)
        return dirty

    def is_repo_dirty(self, *, ignore_paths: Sequence[Union[str, Path]] = ()) -> bool:
        return bool(self.get_dirty_files(ignore_paths=ignore_paths))

    def create(
        self,
        ticket_id: str,
        *,
        branch_name: Optional[str] = None,
        base_ref: str = "HEAD",
        base_sha: Optional[str] = None,
    ) -> WorktreeHandle:
        """Create (or cleanly reuse) an isolated git worktree on `autofix/<ticket_id>` without touching repo_root."""
        self.ensure_git_repo()
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", ticket_id.strip())
        branch = branch_name or f"autofix/{safe_id.lower()}"
        wt_path = self.worktrees_root / safe_id

        if wt_path.is_dir() and (wt_path / ".git").exists():
            # Clean stale dirty modifications and untracked leftovers before reusing worktree.
            self._remove_managed_symlinks(wt_path)
            self._run_git(wt_path, ["reset", "--hard", "HEAD"])
            self._run_git(wt_path, ["clean", "-fd"])
            self._apply_bootstrap(wt_path, run_setup_commands=False)

            resolved_base_sha = (base_sha or "").strip()
            if not resolved_base_sha:
                sha_proc = self._run_git(wt_path, ["rev-parse", "--short=10", "HEAD"])
                resolved_base_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""
            return WorktreeHandle(
                ticket_id=ticket_id,
                branch_name=branch,
                base_ref=base_ref,
                base_sha=resolved_base_sha,
                worktree_path=wt_path,
                reused=True,
            )

        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self._run_git(self.repo_root, ["worktree", "prune"])

        if wt_path.exists():
            self._remove_managed_symlinks(wt_path)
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

        self._apply_bootstrap(wt_path, run_setup_commands=True)

        resolved_base_sha = (base_sha or "").strip()
        if not resolved_base_sha:
            sha_proc = self._run_git(wt_path, ["rev-parse", "--short=10", "HEAD"])
            resolved_base_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""
        return WorktreeHandle(
            ticket_id=ticket_id,
            branch_name=branch,
            base_ref=base_ref,
            base_sha=resolved_base_sha,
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
            names_proc = self._run_git(wt, ["-c", "core.quotepath=false", "diff", "--name-only", base_ref])
            for ln in (names_proc.stdout or "").splitlines():
                rel = _normalize_rel_posix(_unquote_git_path(ln))
                if not rel or self._is_bootstrap_symlink_path(rel):
                    continue
                if rel not in changed_files:
                    changed_files.append(rel)

        # `-uall` expands untracked subdirectories into individual files so agents cannot
        # bypass file-count, line-count, or forbidden-path guardrails via new directories.
        status_proc = self._run_git(
            wt,
            ["-c", "core.quotepath=false", "status", "--porcelain", "-uall"],
        )
        for line in (status_proc.stdout or "").splitlines():
            if len(line) < 4:
                continue
            code = line[:2]
            rel = line[3:]
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1]
            rel = _normalize_rel_posix(_unquote_git_path(rel))
            if not rel:
                continue
            if self._is_bootstrap_symlink_path(rel):
                continue
            if rel.startswith(("__pycache__/",)) or "/__pycache__/" in rel or rel.endswith(".pyc"):
                continue
            if rel not in changed_files:
                changed_files.append(rel)
            if code == "??":
                untracked_files.append(rel)

        diff_args = (
            ["-c", "core.quotepath=false", "diff", "--unified=3", base_ref]
            if base_ref
            else ["-c", "core.quotepath=false", "diff", "--unified=3", "HEAD"]
        )
        diff_proc = self._run_git(wt, diff_args)
        diff_chunks: List[str] = [diff_proc.stdout or ""]

        # Append synthetic unified diff for untracked files so they are audited & displayed.
        for ufile in untracked_files:
            full = wt / ufile
            if self._is_link_or_junction(full) and self._is_bootstrap_symlink_path(ufile):
                continue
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
        skip_bypasses_added = 0
        for line in unified_diff.splitlines():
            if line.startswith(("+++", "---", "@@", "diff --git", "index ", "new file", "deleted file")):
                continue
            if line.startswith("+"):
                added += 1
                if _ASSERT_LINE_RE.search(line[1:]):
                    asserts_added += 1
                if _SKIP_BYPASS_RE.search(line[1:]):
                    skip_bypasses_added += 1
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
        if active_policy.max_net_assertion_removals == 0 and skip_bypasses_added > 0:
            violations.append(
                f"Test-skip bypass detected ({skip_bypasses_added} added skip/xfail/ignore marker(s)); "
                "skipping failing tests to force green builds is prohibited"
            )

        diff_truncated = len(unified_diff) > _DIFF_MAX_CHARS
        return DiffStats(
            files=tuple(changed_files),
            lines_added=added,
            lines_removed=removed,
            asserts_added=asserts_added,
            asserts_removed=asserts_removed,
            guardrail_passed=len(violations) == 0,
            violations=tuple(violations),
            unified_diff=unified_diff[:_DIFF_MAX_CHARS],
            diff_truncated=diff_truncated,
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
        safe_files = [
            f for f in (files or ()) if not self._is_bootstrap_symlink_path(f)
        ]
        if files is not None:
            if not safe_files:
                return ""
            add_proc = self._run_git(wt, ["add", "--", *safe_files])
        else:
            # Never stage bootstrapped symlinks
            status_files = self.inspect_diff(wt).files
            if not status_files:
                return ""
            add_proc = self._run_git(wt, ["add", "--", *status_files])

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
            self._remove_managed_symlinks(wt)
            self._run_git(self.repo_root, ["worktree", "remove", "--force", str(wt)])
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        self._run_git(self.repo_root, ["worktree", "prune"])
        if delete_branch and branch_name:
            self._run_git(self.repo_root, ["branch", "-D", branch_name])

    def cleanup_all(
        self,
        *,
        delete_branches: bool = False,
        keep_paths: Sequence[Union[str, Path]] = (),
    ) -> List[str]:
        """Remove all managed worktrees under `worktrees_root` except any in `keep_paths`."""
        keep_resolved = {Path(p).resolve() for p in keep_paths}
        removed: List[str] = []
        if self.worktrees_root.is_dir():
            for child in sorted(self.worktrees_root.iterdir()):
                resolved = child.resolve()
                if resolved in keep_resolved:
                    continue
                branch_name = ""
                if (resolved / ".git").exists():
                    br = self._run_git(resolved, ["rev-parse", "--abbrev-ref", "HEAD"])
                    if br.returncode == 0:
                        candidate = br.stdout.strip()
                        if candidate.startswith("autofix/"):
                            branch_name = candidate
                self.cleanup(resolved, branch_name=branch_name, delete_branch=delete_branches)
                removed.append(child.name)
        self._run_git(self.repo_root, ["worktree", "prune"])
        return removed

    def list_worktrees(self) -> List[str]:
        proc = self._run_git(self.repo_root, ["worktree", "list", "--porcelain"])
        if proc.returncode != 0:
            return []
        paths: List[str] = []
        for line in (proc.stdout or "").splitlines():
            if line.startswith("worktree "):
                paths.append(line[len("worktree ") :].strip())
        return paths
