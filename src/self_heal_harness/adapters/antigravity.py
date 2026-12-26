"""Antigravity ConversationService HTTP+JSON adapter (zero hardcoded credentials)."""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any, Callable, Dict, Optional

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult

RequesterFn = Callable[[str, Dict[str, str], bytes, float], Dict[str, Any]]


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
        requester: Optional[RequesterFn] = None,
    ) -> None:
        self._explicit_address = (address or "").strip()
        self._explicit_token = (csrf_token or "").strip()
        self._explicit_project_id = (project_id or "").strip()
        self.model = (model or "pro").strip()
        self.timeout_seconds = float(timeout_seconds)
        self._requester = requester or _default_http_requester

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
        t0 = time.perf_counter()
        conn = self._resolve_connection()
        title = f"[Self-Heal] {context.ticket.ticket_id} {context.ticket.title[:60]}"
        body: Dict[str, Any] = {
            "title": title,
            "model": self.model,
            "tags": ["self-heal-harness", context.ticket.category.value, context.ticket.check_id],
            "prompt": [{"text": context.prompt}],
        }
        if conn["project_id"]:
            body["projectId"] = conn["project_id"]

        try:
            resp = self._call_rpc("CreateConversation", body)
            conv = resp.get("conversation") if isinstance(resp, dict) else {}
            conv_id = str((conv or {}).get("id") or (resp.get("id") if isinstance(resp, dict) else "") or "")
            run_state = str(((conv or {}).get("state") or {}).get("runState") or "RUN_STATE_RUNNING")
            return DispatchResult(
                adapter_name=self.name,
                ok=True,
                summary=f"Created Antigravity conversation {conv_id or '(pending)'} ({run_state})",
                session_id=conv_id,
                exit_code=0,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                metadata={"run_state": run_state, "model": self.model, "title": title},
            )
        except Exception as exc:
            return DispatchResult(
                adapter_name=self.name,
                ok=False,
                summary=f"Antigravity dispatch failed: {exc}",
                exit_code=1,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stderr=str(exc),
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
