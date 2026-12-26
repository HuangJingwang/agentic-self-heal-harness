"""Immutable Evidence Bundle store with automatic secret/path redaction and run diffing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from self_heal_harness.models import CheckResult, CheckStatus, EvidenceBundle
from self_heal_harness.redactor import SecretRedactor

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n")


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip())
    return cleaned.strip("._") or "artifact"


def _detect_git_info(workspace: Optional[Path]) -> Tuple[str, str]:
    if workspace is None or not workspace.is_dir():
        return "", ""
    try:
        br = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        sha = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--short=10", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        branch = br.stdout.strip() if br.returncode == 0 else ""
        commit = sha.stdout.strip() if sha.returncode == 0 else ""
        return branch, commit
    except Exception:
        return "", ""


class EvidenceStore:
    """Immutable on-disk archive for verification runs under `<state_dir>/evidence/<run_id>/`."""

    def __init__(
        self,
        state_dir: Union[str, Path],
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.evidence_root = self.state_dir / "evidence"
        self.redactor = redactor or SecretRedactor()

    def _redact_result(self, result: CheckResult) -> CheckResult:
        return CheckResult(
            check_id=result.check_id,
            kind=result.kind,
            name=result.name,
            status=result.status,
            duration_ms=result.duration_ms,
            summary=self.redactor.redact_text(result.summary),
            exit_code=result.exit_code,
            stdout=self.redactor.redact_text(result.stdout),
            stderr=self.redactor.redact_text(result.stderr),
            details=self.redactor.redact_value(result.details),
            artifacts={k: self.redactor.redact_text(v) for k, v in result.artifacts.items()},
            timestamp=result.timestamp,
        )

    def _render_summary_md(self, bundle: EvidenceBundle) -> str:
        lines: List[str] = [
            f"# Verification Evidence Bundle: `{bundle.run_id}`",
            "",
            f"- **Status**: `{bundle.status.upper()}`",
            f"- **Created At**: `{bundle.created_at}`",
            f"- **Checks**: {bundle.passed_checks} passed / {bundle.failed_checks} failed / {bundle.skipped_checks} skipped (total {bundle.total_checks})",
            f"- **Duration**: {bundle.duration_ms:.1f} ms",
        ]
        if bundle.git_branch or bundle.git_sha:
            lines.append(f"- **Git**: `{bundle.git_branch}` @ `{bundle.git_sha}`")
        lines.extend([
            f"- **Content Digest**: `{bundle.content_digest}`",
            "",
            "## Check Results",
            "",
            "| Check ID | Kind | Status | Duration (ms) | Summary |",
            "| :--- | :--- | :--- | ---: | :--- |",
        ])
        for chk in bundle.checks:
            safe_summary = chk.summary.replace("|", "\\|").replace("\n", " ")[:160]
            lines.append(
                f"| `{chk.check_id}` | `{chk.kind}` | `{chk.status.value}` | {chk.duration_ms:.1f} | {safe_summary} |"
            )

        if bundle.artifact_files:
            lines.extend(["", "## Archived Artifacts", ""])
            for art in bundle.artifact_files:
                lines.append(f"- `{art}`")

        lines.append("")
        return "\n".join(lines)

    def archive(
        self,
        results: Sequence[CheckResult],
        *,
        workspace: Optional[Union[str, Path]] = None,
        run_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> EvidenceBundle:
        """Persist a verification run immutably after redacting all outputs and artifacts."""
        rid = run_id or f"run-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"
        if not _SAFE_SEGMENT_RE.match(rid):
            raise ValueError(f"Unsafe run_id: {rid!r}")

        bundle_dir = self.evidence_root / rid
        if bundle_dir.exists():
            raise FileExistsError(f"Evidence bundle {rid!r} already exists and is immutable")

        redacted_checks = tuple(self._redact_result(r) for r in results)
        artifacts_dir = bundle_dir / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=False)

        written_artifacts: List[str] = []
        for chk in redacted_checks:
            prefix = _safe_filename(chk.check_id)
            if chk.stdout:
                rel = f"artifacts/{prefix}.stdout.txt"
                _atomic_write_text(bundle_dir / rel, chk.stdout)
                written_artifacts.append(rel)
            if chk.stderr:
                rel = f"artifacts/{prefix}.stderr.txt"
                _atomic_write_text(bundle_dir / rel, chk.stderr)
                written_artifacts.append(rel)
            for art_name, art_content in chk.artifacts.items():
                rel = f"artifacts/{prefix}.{_safe_filename(art_name)}"
                _atomic_write_text(bundle_dir / rel, art_content)
                written_artifacts.append(rel)

        passed_cnt = sum(1 for c in redacted_checks if c.status in (CheckStatus.PASS, CheckStatus.WARN))
        failed_cnt = sum(1 for c in redacted_checks if c.failed)
        skipped_cnt = sum(1 for c in redacted_checks if c.status == CheckStatus.SKIP)
        total_ms = sum(c.duration_ms for c in redacted_checks)
        overall_status = "failed" if failed_cnt > 0 else "passed"

        ws_path = Path(workspace) if workspace else None
        git_branch, git_sha = _detect_git_info(ws_path)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        clean_meta = self.redactor.redact_value(dict(metadata or {}))

        checks_payload = [c.to_dict() for c in redacted_checks]
        digest_raw = json.dumps(checks_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        content_digest = hashlib.sha256(digest_raw).hexdigest()[:16]

        bundle = EvidenceBundle(
            run_id=rid,
            created_at=created_at,
            status=overall_status,
            total_checks=len(redacted_checks),
            passed_checks=passed_cnt,
            failed_checks=failed_cnt,
            skipped_checks=skipped_cnt,
            duration_ms=round(total_ms, 2),
            checks=redacted_checks,
            git_branch=git_branch,
            git_sha=git_sha,
            bundle_dir=str(bundle_dir),
            content_digest=content_digest,
            artifact_files=tuple(sorted(written_artifacts)),
            metadata=clean_meta,
        )

        _atomic_write_json(bundle_dir / "checks.json", checks_payload)
        _atomic_write_json(bundle_dir / "manifest.json", bundle.to_manifest_dict())
        _atomic_write_text(bundle_dir / "summary.md", self._render_summary_md(bundle))
        return bundle

    def list_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self.evidence_root.is_dir():
            return []
        entries: List[Dict[str, Any]] = []
        for child in sorted(self.evidence_root.iterdir(), key=lambda p: p.name, reverse=True):
            manifest_path = child / "manifest.json"
            if not child.is_dir() or not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(manifest, dict) and manifest.get("run_id"):
                    entries.append(manifest)
            except (OSError, json.JSONDecodeError):
                continue
            if len(entries) >= limit:
                break
        return entries

    def get_bundle(self, run_id: str) -> Optional[EvidenceBundle]:
        if not _SAFE_SEGMENT_RE.match(run_id or ""):
            return None
        bundle_dir = self.evidence_root / run_id
        manifest_path = bundle_dir / "manifest.json"
        checks_path = bundle_dir / "checks.json"
        if not manifest_path.is_file():
            return None
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            checks = json.loads(checks_path.read_text(encoding="utf-8")) if checks_path.is_file() else []
            manifest["checks"] = checks
            manifest["bundle_dir"] = str(bundle_dir)
            return EvidenceBundle.from_dict(manifest)
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            return None

    def read_artifact(self, run_id: str, rel_path: str) -> Optional[str]:
        if not _SAFE_SEGMENT_RE.match(run_id or ""):
            return None
        bundle_dir = (self.evidence_root / run_id).resolve()
        target = (bundle_dir / rel_path).resolve()
        try:
            target.relative_to(bundle_dir)
        except ValueError:
            return None
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")

    def latest_passed(self, exclude_run_id: str = "") -> Optional[EvidenceBundle]:
        for manifest in self.list_runs(limit=100):
            rid = str(manifest.get("run_id", ""))
            if rid == exclude_run_id:
                continue
            if manifest.get("status") == "passed":
                return self.get_bundle(rid)
        return None

    def compare(self, base_run_id: str, target_run_id: str) -> Dict[str, Any]:
        base = self.get_bundle(base_run_id)
        target = self.get_bundle(target_run_id)
        if base is None or target is None:
            raise FileNotFoundError(f"Cannot compare runs: base={base_run_id!r}, target={target_run_id!r}")

        base_map = {c.check_id: c for c in base.checks}
        target_map = {c.check_id: c for c in target.checks}

        new_failures: List[str] = []
        recovered: List[str] = []
        still_failing: List[str] = []
        for cid, chk in target_map.items():
            prev = base_map.get(cid)
            if chk.failed and (prev is None or not prev.failed):
                new_failures.append(cid)
            elif not chk.failed and prev is not None and prev.failed:
                recovered.append(cid)
            elif chk.failed and prev is not None and prev.failed:
                still_failing.append(cid)

        duration_delta_ms = round(target.duration_ms - base.duration_ms, 2)
        parts: List[str] = []
        if new_failures:
            parts.append(f"{len(new_failures)} new failure(s): {', '.join(new_failures)}")
        if recovered:
            parts.append(f"{len(recovered)} recovered: {', '.join(recovered)}")
        if still_failing:
            parts.append(f"{len(still_failing)} persistent failure(s)")
        if not parts:
            parts.append("no status regressions vs baseline")

        return {
            "base_run_id": base.run_id,
            "target_run_id": target.run_id,
            "new_failures": sorted(new_failures),
            "recovered": sorted(recovered),
            "still_failing": sorted(still_failing),
            "duration_delta_ms": duration_delta_ms,
            "digest_changed": base.content_digest != target.content_digest,
            "summary": "; ".join(parts),
        }
