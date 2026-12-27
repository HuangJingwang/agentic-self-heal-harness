"""Unified CLI (`heal-harness` / `python3 -m self_heal_harness`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from self_heal_harness.adapters import create_adapter
from self_heal_harness.config import init_workspace_config, load_config
from self_heal_harness.demo_sandbox import run_two_scenario_e2e_demo
from self_heal_harness.models import TicketStatus
from self_heal_harness.orchestrator import CycleReport, HarnessOrchestrator
from self_heal_harness.server import HarnessController, create_http_server


def _build_orchestrator(args: argparse.Namespace) -> HarnessOrchestrator:
    cfg_path = Path(args.config).resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Config file not found: {cfg_path}. Run `heal-harness init` to generate a starter harness.yaml."
        )
    config = load_config(cfg_path)
    repo_root = Path(args.repo).resolve() if getattr(args, "repo", None) else cfg_path.parent
    adapter_name = getattr(args, "adapter", None) or config.adapter
    adapter = create_adapter(adapter_name, config.adapter_config)
    return HarnessOrchestrator(config=config, repo_root=repo_root, adapter=adapter)


def _heal_exit_code(report: CycleReport) -> int:
    """Return deterministic CLI exit codes for `heal-harness heal`.

    0: All checks passed OR every failed check produced a verified patch (`healed_pending_review`).
    2: Circuit breaker tripped (`circuit_broken`) or human decision required (`needs_decision`).
    1: Healing did not converge (`dispatch_failed`, `cooldown_skipped`, `retry_deferred`, etc.).
    """
    if not report.outcomes:
        return 0 if report.bundle.status == "passed" else 1
    actions = {oc.action_taken for oc in report.outcomes}
    if actions & {"circuit_broken", "needs_decision"}:
        return 2
    if actions == {"healed_pending_review"}:
        return 0
    return 1


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_path = init_workspace_config(args.dir, project_name=args.name or "")
    print(f"Initialized self-heal harness configuration at: {cfg_path}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    bundle = orch.run_verify()
    if args.json:
        print(json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"[{bundle.status.upper()}] {bundle.run_id} "
            f"({bundle.passed_checks}/{bundle.total_checks} passed, {bundle.duration_ms:.1f}ms)"
        )
        for chk in bundle.checks:
            print(f"  - {chk.check_id:<20} {chk.status.value.upper():<5} {chk.summary}")
    return 0 if bundle.status == "passed" else 1


def _cmd_heal(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    allow_dirty = True if args.allow_dirty else None
    report = orch.run_heal_cycle(max_dispatches=args.max_dispatches, allow_dirty=allow_dirty)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for warn in report.warnings:
            print(f"warning: {warn}", file=sys.stderr)
        print(report.summary)
        for oc in report.outcomes:
            tk = oc.ticket
            print(
                f"  - {tk.ticket_id} [{tk.status.value}] action={oc.action_taken} "
                f"fp={tk.fingerprint} branch={tk.branch_name} attempts={tk.attempts}"
            )
            if tk.decision_summary:
                print(f"    decision: {tk.decision_summary.splitlines()[0]}")
    return _heal_exit_code(report)


def _cmd_ledger(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    events = orch.ledger.load_events(limit=args.limit)
    stats = orch.ledger.stats_summary()
    if args.json:
        print(json.dumps({"stats": stats, "events": [e.to_dict() for e in events]}, ensure_ascii=False, indent=2))
    else:
        br = stats["global_breaker"]
        print(
            f"Ledger events: {stats['total_events']} | Breaker: "
            f"{'OPEN (' + br['trip_layer'] + ')' if br['is_open'] else 'CLOSED'} | "
            f"Budget: {br['total_dispatches_in_window']}/{br['max_total_dispatches']}"
        )
        for ev in events:
            print(f"  {ev.timestamp}  {ev.event_type:<16} {ev.ticket_id or 'global':<24} {ev.summary}")
    return 0


def _cmd_tickets(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    tickets = orch.ledger.list_tickets(status=args.status)
    if args.json:
        print(json.dumps([t.to_dict() for t in tickets], ensure_ascii=False, indent=2))
    else:
        if not tickets:
            print("No tickets found.")
            return 0
        for tk in tickets:
            print(
                f"{tk.ticket_id}  {tk.status.value:<14}  {tk.category.value:<17}  "
                f"fp={tk.fingerprint}  attempts={tk.attempts}  branch={tk.branch_name}"
            )
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    tid = args.ticket_id
    if args.approve:
        tk = orch.approve_ticket(tid, note=args.note or "Approved via CLI")
    elif args.reject:
        tk = orch.reject_ticket(tid, note=args.note or "Rejected via CLI")
    elif args.escalate:
        tk = orch.escalate_ticket(tid, reason=args.note or "Escalated via CLI")
    else:
        tk = orch.ledger.get_ticket(tid)
        if tk is None:
            raise KeyError(f"Ticket not found: {tid}")

    if args.json:
        print(json.dumps(tk.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"Ticket: {tk.ticket_id} ({tk.status.value})")
        print(f"Title : {tk.title}")
        print(f"Branch: {tk.branch_name} @ {tk.fix_commit or '(uncommitted)'}")
        if tk.fix_summary:
            print(f"Fix   : {tk.fix_summary}")
        if tk.decision_summary:
            print(f"Brief :\n{tk.decision_summary}")
        if args.show_diff and tk.diff_stats and tk.diff_stats.unified_diff:
            print("\n--- Unified Diff ---")
            print(tk.diff_stats.unified_diff)
    return 0


def _cmd_breaker_reset(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    res = orch.reset_circuit_breaker(
        fingerprint=args.fingerprint or "",
        reset_global=bool(args.reset_global),
        note=args.note or "Operator reset via CLI",
        actor="cli",
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        br = res["breaker"]
        print(
            f"Circuit breaker reset recorded ({res['event']['event_id']}): "
            f"status={'OPEN (' + br['trip_layer'] + ')' if br['is_open'] else 'CLOSED'}, "
            f"remaining_budget={br['remaining_global_budget']}/{br['max_total_dispatches']}"
        )
    return 0


def _cmd_worktree_cleanup(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args)
    removed: List[str] = []
    if args.ticket_id:
        tk = orch.ledger.get_ticket(args.ticket_id)
        if tk is not None and tk.worktree_path:
            wt = Path(tk.worktree_path)
            orch.worktree_isolator.cleanup(
                wt,
                branch_name=tk.branch_name,
                delete_branch=bool(args.delete_branches),
            )
            removed.append(wt.name)
        else:
            candidate = orch.worktree_dir / args.ticket_id
            if candidate.exists():
                orch.worktree_isolator.cleanup(
                    candidate,
                    branch_name=f"autofix/{args.ticket_id.lower()}",
                    delete_branch=bool(args.delete_branches),
                )
                removed.append(candidate.name)
    else:
        keep_paths: List[Path] = []
        if not args.all:
            # By default keep worktrees for unresolved pending_review tickets unless --all is specified.
            for tk in orch.ledger.list_tickets():
                if tk.status == TicketStatus.PENDING_REVIEW and tk.worktree_path:
                    keep_paths.append(Path(tk.worktree_path))
        removed = orch.worktree_isolator.cleanup_all(
            delete_branches=bool(args.delete_branches),
            keep_paths=keep_paths,
        )

    payload = {
        "ok": True,
        "removed_worktrees": removed,
        "count": len(removed),
        "deleted_branches": bool(args.delete_branches),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if removed:
            print(f"Cleaned up {len(removed)} isolated worktree(s): {', '.join(removed)}")
        else:
            print("No worktrees eligible for cleanup.")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    if args.demo_action != "run":
        raise ValueError(f"Unknown demo command: {args.demo_action}")
    res = run_two_scenario_e2e_demo()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        s1 = res["scenario_1"]
        s2 = res["scenario_2"]
        print("=== Agentic Self-Heal Harness: 2-Scenario E2E Demo ===")
        print(
            f"[Scenario 1] {s1['ticket_id']} -> {s1['ticket_status']} "
            f"(branch={s1['autofix_branch']}, reverify={s1['reverify_passed']}, main_untouched={s1['main_branch_untouched']})"
        )
        print(
            f"[Scenario 2] {s2['ticket_id']} -> {s2['attempt_2_status']} "
            f"(breaker_open={s2['breaker_is_open']}, layer={s2['breaker_trip_layer']}, zero_extra_tokens={s2['post_trip_attempts_unchanged']})"
        )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    ctrl = HarnessController(
        repo_root=args.repo,
        config_path=args.config if args.config else None,
        state_dir=args.state_dir if args.state_dir else None,
        demo_mode=args.demo_mode,
        api_token=args.api_token or "",
    )
    server, _ = create_http_server(host=args.host, port=args.port, controller=ctrl)
    print(f"Agentic Self-Heal Harness Studio Console listening at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heal-harness",
        description="Agentic Self-Heal Harness — verify, archive evidence, triage, isolate fixes in git worktrees, and prevent infinite loops.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold harness.yaml and .self-heal/ state directory.")
    p_init.add_argument("--dir", default=".", help="Target project directory.")
    p_init.add_argument("--name", default="", help="Project name override.")
    p_init.set_defaults(func=_cmd_init)

    p_ver = sub.add_parser("verify", help="Run configured checks and archive an immutable EvidenceBundle.")
    p_ver.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_ver.add_argument("--repo", default="", help="Optional repository root directory.")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ver.set_defaults(func=_cmd_verify)

    p_heal = sub.add_parser("heal", help="Execute full 6-stage Verify -> Triage -> Worktree Self-Heal cycle.")
    p_heal.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_heal.add_argument("--repo", default="", help="Optional repository root directory.")
    p_heal.add_argument("--adapter", default="", help="Override configured adapter (demo|antigravity|codex|claude|shell).")
    p_heal.add_argument("--max-dispatches", type=int, default=3, help="Max agent dispatches in this cycle.")
    p_heal.add_argument("--allow-dirty", action="store_true", help="Permit running on a dirty main workspace with a warning.")
    p_heal.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_heal.set_defaults(func=_cmd_heal)

    p_led = sub.add_parser("ledger", help="Inspect append-only audit ledger events and circuit breaker state.")
    p_led.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_led.add_argument("--repo", default="", help="Optional repository root directory.")
    p_led.add_argument("--limit", type=int, default=30, help="Number of recent events to show.")
    p_led.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_led.set_defaults(func=_cmd_ledger)

    p_tkt = sub.add_parser("tickets", help="List self-healing tickets.")
    p_tkt.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_tkt.add_argument("--repo", default="", help="Optional repository root directory.")
    p_tkt.add_argument("--status", default="all", help="Filter by TicketStatus (or 'all').")
    p_tkt.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_tkt.set_defaults(func=_cmd_tickets)

    p_rev = sub.add_parser("review", help="Inspect or record a human review decision on a ticket.")
    p_rev.add_argument("ticket_id", help="Ticket ID (e.g. TKT-...).")
    p_rev.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_rev.add_argument("--repo", default="", help="Optional repository root directory.")
    grp = p_rev.add_mutually_exclusive_group()
    grp.add_argument("--approve", action="store_true", help="Approve verified fix -> resolved.")
    grp.add_argument("--reject", action="store_true", help="Reject automated patch -> needs_decision.")
    grp.add_argument("--escalate", action="store_true", help="Escalate ticket -> needs_decision.")
    p_rev.add_argument("--note", default="", help="Reviewer comment or escalation reason.")
    p_rev.add_argument("--show-diff", action="store_true", help="Display captured unified git diff.")
    p_rev.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rev.set_defaults(func=_cmd_review)

    p_brk = sub.add_parser("breaker", help="Manage the append-only Circuit Breaker.")
    brk_sub = p_brk.add_subparsers(dest="breaker_action", required=True)
    p_brk_rst = brk_sub.add_parser("reset", help="Append a breaker_reset audit event and re-queue halted tickets.")
    p_brk_rst.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_brk_rst.add_argument("--repo", default="", help="Optional repository root directory.")
    p_brk_rst.add_argument("--fingerprint", default="", help="Specific failure fingerprint to reset (omit for all).")
    p_brk_rst.add_argument("--global", dest="reset_global", action="store_true", help="Also reset global dispatch budget window.")
    p_brk_rst.add_argument("--note", default="", help="Operator audit note.")
    p_brk_rst.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_brk_rst.set_defaults(func=_cmd_breaker_reset)

    p_wt = sub.add_parser("worktree", help="Manage isolated autofix git worktrees.")
    wt_sub = p_wt.add_subparsers(dest="worktree_action", required=True)
    p_wt_cln = wt_sub.add_parser("cleanup", help="Prune isolated worktree directories (preserves pending_review unless --all).")
    p_wt_cln.add_argument("--config", default="harness.yaml", help="Path to harness.yaml or harness.json.")
    p_wt_cln.add_argument("--repo", default="", help="Optional repository root directory.")
    p_wt_cln.add_argument("--ticket-id", default="", help="Clean up worktree for a specific ticket ID.")
    p_wt_cln.add_argument("--all", action="store_true", help="Remove all managed worktrees including pending_review.")
    p_wt_cln.add_argument("--delete-branches", action="store_true", help="Also delete associated autofix/* git branches.")
    p_wt_cln.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_wt_cln.set_defaults(func=_cmd_worktree_cleanup)

    p_demo = sub.add_parser("demo", help="Run the built-in 2-scenario E2E git worktree demo.")
    p_demo.add_argument("demo_action", choices=["run"], help="Demo subcommand.")
    p_demo.add_argument("--json", action="store_true", help="Emit structured JSON summary.")
    p_demo.set_defaults(func=_cmd_demo)

    p_srv = sub.add_parser("serve", help="Start the zero-dependency Studio Web Console.")
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1).")
    p_srv.add_argument("--port", type=int, default=8792, help="Bind port (default 8792).")
    p_srv.add_argument("--config", default="", help="Optional path to harness.yaml.")
    p_srv.add_argument("--repo", default="", help="Optional repository root directory.")
    p_srv.add_argument("--state-dir", default="", help="Optional state directory override.")
    p_srv.add_argument("--demo-mode", action="store_true", help="Launch in isolated interactive demo sandbox mode.")
    p_srv.add_argument("--api-token", default="", help="Optional token required via X-Harness-Token on POST API requests.")
    p_srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
