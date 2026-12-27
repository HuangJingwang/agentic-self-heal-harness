"""Antigravity ConversationService HTTP+JSON adapter (zero hardcoded credentials)."""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any, Callable, Dict, Optional

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult
from self_heal_harness.redactor import SecretRedactor

RequesterFn = Callable[[str, Dict[str, str], bytes, float], Dict[str, Any]]

_SUCCESS_TERMINAL_STATES = frozenset(
    {
        "RUN_STATE_IDLE",
        "COMPLETED",
        "RUN_STATE_COMPLETED",
        "DONE",
        "SUCCEEDED",
    }
)

_FAILURE_TERMINAL_STATES = frozenset(
    {
        "FAILED",
        "RUN_STATE_FAILED",
        "CANCELLED",
        "CANCELED",
        "RUN_STATE_CANCELLED",
        "RUN_STATE_CANCELED",
        "ERROR",
        "RUN_STATE_ERROR",
    }
)


def _default_http_requester(
    url: str,
    headers: Dict[str, str],
    body: bytes,
    timeout: float,
) -> Dict[str, Any]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AntigravityAdapter:
    """Dispatches self-healing sessions to Antigravity ConversationService via Connect HTTP+JSON.

    Reads endpoint and CSRF token strictly from environment variables
    (`ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, optional `ANTIGRAVITY_PROJECT_ID`)
    or explicit constructor parameters — never hardcoded.

    When `wait_for_completion=True` (default), polls `GetConversation` with exponential backoff
    until the conversation reaches a terminal state (`RUN_STATE_IDLE`, `COMPLETED`, `FAILED`,
    `CANCELLED`) or `context.timeout_seconds` elapses (`exit_code=124`).
    """

    name = "antigravity"

    def __init__(
        self,
        *,
        address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        project_id: Optional[str] = None,
        model: str = "pro",
        timeout_seconds: float = 20.0,
        wait_for_completion: bool = True,
        poll_interval_seconds: float = 1.0,
        max_poll_interval_seconds: float = 10.0,
        requester: Optional[RequesterFn] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self._explicit_address = (address or "").strip()
        self._explicit_token = (csrf_token or "").strip()
        self._explicit_project_id = (project_id or "").strip()
        self.model = (model or "pro").strip()
        self.timeout_seconds = float(timeout_seconds)
        self.wait_for_completion = bool(wait_for_completion)
        self.poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self.max_poll_interval_seconds = max(self.poll_interval_seconds, float(max_poll_interval_seconds))
        self._requester = requester or _default_http_requester
        self._sleep = sleep_fn
        self._clock = clock
        self._redactor = redactor or SecretRedactor()

    def _resolve_connection(self) -> Dict[str, str]:
        addr = self._explicit_address or (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        token = self._explicit_token or (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        project = self._explicit_project_id or (os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
        return {"address": addr, "csrf_token": token, "project_id": project}

    def is_available(self) -> bool:
        conn = self._resolve_connection()
        return bool(conn["address"] and conn["csrf_token"])

    def _call_rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        conn = self._resolve_connection()
        if not conn["address"] or not conn["csrf_token"]:
            raise RuntimeError(
                "Antigravity ConversationService not configured: set ANTIGRAVITY_LS_ADDRESS "
                "and ANTIGRAVITY_CSRF_TOKEN in the environment."
            )
        base = conn["address"]
        if not base.startswith(("http://", "https://")):
            base = f"http://{base}"
        url = f"{base.rstrip('/')}/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": conn["csrf_token"],
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._requester(url, headers, raw, self.timeout_seconds)

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        t0 = self._clock()
        conn = self._resolve_connection()
        worktree_str = str(context.worktree_path.resolve())
        title = f"[Self-Heal] {context.ticket.ticket_id} {context.ticket.title[:60]}"
        tags = ["self-heal-harness", context.ticket.category.value, context.ticket.check_id]
        for spec in context.verify_checks:
            for tag in spec.tags:
                if tag not in tags:
                    tags.append(tag)

        body: Dict[str, Any] = {
            "title": title,
            "model": self.model,
            "tags": tags,
            "worktreePath": worktree_str,
            "metadata": {
                "worktreePath": worktree_str,
                "ticketId": context.ticket.ticket_id,
                "branchName": context.ticket.branch_name,
                "fingerprint": context.ticket.fingerprint,
            },
            "prompt": [{"text": context.prompt}],
        }
        if conn["project_id"]:
            body["projectId"] = conn["project_id"]

        try:
            resp = self._call_rpc("CreateConversation", body)
            conv = resp.get("conversation") if isinstance(resp, dict) else {}
            conv_id = str((conv or {}).get("id") or (resp.get("id") if isinstance(resp, dict) else "") or "")
            state_obj = (conv or {}).get("state") if isinstance(conv, dict) else {}
            run_state = str((state_obj or {}).get("runState") or "RUN_STATE_RUNNING")
            state_summary = str((state_obj or {}).get("summary") or "")

            if not self.wait_for_completion or not conv_id:
                return DispatchResult(
                    adapter_name=self.name,
                    ok=True,
                    summary=self._redactor.redact_text(
                        f"Created Antigravity conversation {conv_id or '(pending)'} ({run_state})"
                    ),
                    session_id=conv_id,
                    exit_code=0,
                    duration_ms=(self._clock() - t0) * 1000.0,
                    metadata={
                        "run_state": run_state,
                        "model": self.model,
                        "title": title,
                        "worktreePath": worktree_str,
                        "wait_for_completion": self.wait_for_completion,
                        "polls": 0,
                    },
                )

            deadline = t0 + max(0.0, float(context.timeout_seconds))
            interval = self.poll_interval_seconds
            polls = 0

            while True:
                upper_state = run_state.strip().upper()
                if upper_state in _SUCCESS_TERMINAL_STATES:
                    detail = f" — {state_summary}" if state_summary else ""
                    return DispatchResult(
                        adapter_name=self.name,
                        ok=True,
                        summary=self._redactor.redact_text(
                            f"Antigravity conversation {conv_id} finished ({run_state}){detail}"
                        ),
                        session_id=conv_id,
                        exit_code=0,
                        duration_ms=(self._clock() - t0) * 1000.0,
                        stdout=self._redactor.redact_text(state_summary)[-4000:],
                        metadata={
                            "run_state": run_state,
                            "model": self.model,
                            "title": title,
                            "worktreePath": worktree_str,
                            "polls": polls,
                        },
                    )

                if upper_state in _FAILURE_TERMINAL_STATES:
                    detail = state_summary or f"Conversation ended in state {run_state}"
                    return DispatchResult(
                        adapter_name=self.name,
                        ok=False,
                        summary=self._redactor.redact_text(
                            f"Antigravity conversation {conv_id} failed ({run_state})"
                        ),
                        session_id=conv_id,
                        exit_code=1,
                        duration_ms=(self._clock() - t0) * 1000.0,
                        stderr=self._redactor.redact_text(detail)[-4000:],
                        metadata={
                            "run_state": run_state,
                            "model": self.model,
                            "title": title,
                            "worktreePath": worktree_str,
                            "polls": polls,
                        },
                    )

                now = self._clock()
                remaining = deadline - now
                if remaining <= 0.0:
                    return DispatchResult(
                        adapter_name=self.name,
                        ok=False,
                        summary=self._redactor.redact_text(
                            f"Antigravity conversation {conv_id} timed out after "
                            f"{context.timeout_seconds:.0f}s (last state: {run_state})"
                        ),
                        session_id=conv_id,
                        exit_code=124,
                        duration_ms=(now - t0) * 1000.0,
                        stderr=self._redactor.redact_text(state_summary)[-4000:],
                        metadata={
                            "run_state": run_state,
                            "model": self.model,
                            "title": title,
                            "worktreePath": worktree_str,
                            "polls": polls,
                            "timed_out": True,
                        },
                    )

                self._sleep(min(interval, remaining))
                polls += 1
                status = self.get_conversation_status(conv_id)
                run_state = status.get("run_state") or run_state
                state_summary = status.get("summary") or state_summary
                interval = min(self.max_poll_interval_seconds, interval * 2.0)

        except Exception as exc:
            redacted_err = self._redactor.redact_text(str(exc))
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Antigravity dispatch failed: {redacted_err}",
                exit_code=1,
                duration_ms=(self._clock() - t0) * 1000.0,
                stderr=redacted_err[-4000:],
            )

    def get_conversation_status(self, conversation_id: str) -> Dict[str, Any]:
        """Poll ConversationService for live session state."""
        resp = self._call_rpc("GetConversation", {"conversationId": conversation_id})
        conv = resp.get("conversation") if isinstance(resp, dict) and "conversation" in resp else resp
        state = (conv or {}).get("state") if isinstance(conv, dict) else {}
        return {
            "conversation_id": conversation_id,
            "run_state": str((state or {}).get("runState") or ""),
            "summary": str((state or {}).get("summary") or ""),
        }
