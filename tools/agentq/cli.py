"""CLI entrypoint for `python -m tools.agentq` (stdlib argparse only)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .engine import (
    accept_assigned_card,
    approve_card,
    cancel_card,
    claim_next_card,
    close_card,
    decline_assigned_card,
    draft_card,
    handoff_info,
    reject_card,
    release_card,
    resolve_actor,
    roster_report,
    salvage_worktree,
    set_roster_status,
    status_report,
    submit_card,
)
from .git_ops import repo_root
from .hooks import install_hooks
from .store import AgentQError, init_governance


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentq", description="Multi-Agent Governance Queue CLI")
    parser.add_argument("--repo", default=None, help="Git repository path (default: current repo)")
    parser.add_argument("--remote", default=None, help="Git remote name (default: AGENTQ_REMOTE or origin)")
    parser.add_argument("--actor", default=None, help="Actor identity (default: AGENTQ_ACTOR or git config)")
    parser.add_argument("--now", default=None, help="Override UTC ISO timestamp for deterministic testing")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize orphan governance branch")
    p_init.add_argument("--human", default="joker")
    p_init.add_argument("--no-push", action="store_true")

    p_draft = sub.add_parser("draft", help="Create a draft card")
    p_draft.add_argument("--id", required=True)
    p_draft.add_argument("--title", required=True)
    p_draft.add_argument("--touches", nargs="*", default=[])
    p_draft.add_argument("--accept", default="")
    p_draft.add_argument("--bounty", type=int, default=5)
    p_draft.add_argument("--kind", default="code", choices=["plan", "code", "review"])
    p_draft.add_argument("--ref", default="")
    p_draft.add_argument("--depends-on", nargs="*", default=[])
    p_draft.add_argument("--assignee", default=None)
    p_draft.add_argument("--summary", default="")

    p_approve = sub.add_parser("approve", help="Approve a draft card (human only)")
    p_approve.add_argument("card_id")

    p_next = sub.add_parser("next", help="Claim the highest-priority eligible bounty card")
    p_next.add_argument("--agent", required=True)
    p_next.add_argument("--no-branch", action="store_true")

    p_accept = sub.add_parser("accept", help="Accept an assigned card")
    p_accept.add_argument("card_id")
    p_accept.add_argument("--agent", required=True)
    p_accept.add_argument("--no-branch", action="store_true")

    p_decline = sub.add_parser("decline", help="Decline an assigned card")
    p_decline.add_argument("card_id")
    p_decline.add_argument("--agent", required=True)
    p_decline.add_argument("--reason", default="declined")

    p_submit = sub.add_parser("submit", help="Submit an in_progress card for review")
    p_submit.add_argument("card_id")
    p_submit.add_argument("--out-of-scope-reason", default=None)

    p_reject = sub.add_parser("reject", help="Reject an in_review card")
    p_reject.add_argument("card_id")
    p_reject.add_argument("--reason", required=True)

    p_close = sub.add_parser("close", help="Close an in_review card after Gate passes (human only)")
    p_close.add_argument("card_id")
    p_close.add_argument("--gate-json", required=True, help="JSON string or path to GateRecord JSON")
    p_close.add_argument("--keep-branch", action="store_true", help="Keep the local card branch after closing; an agent that closes for the user always sets this (PRD D-57 (8))")

    p_cancel = sub.add_parser("cancel", help="Cancel an open/active card (human only)")
    p_cancel.add_argument("card_id")
    p_cancel.add_argument("--reason", required=True)

    p_release = sub.add_parser("release", help="Release an in_progress card for reassignment (human only)")
    p_release.add_argument("card_id")
    p_release.add_argument("--confirm", action="store_true")
    p_release.add_argument("--reason", default="human_release")

    p_salvage = sub.add_parser("salvage", help="Commit uncommitted changes from previous agent as wip")
    p_salvage.add_argument("card_id")
    p_salvage.add_argument("--from-agent", required=True)
    p_salvage.add_argument("--next", dest="next_hint", default="Continue from salvaged work")

    p_handoff = sub.add_parser("handoff", help="Show last Card commit and Next: handoff line")
    p_handoff.add_argument("card_id")

    p_status = sub.add_parser("status", help="Read-only queue status")
    p_status.add_argument("--brief", action="store_true")

    p_roster = sub.add_parser("roster", help="Inspect or update agent roster")
    roster_sub = p_roster.add_subparsers(dest="roster_cmd", required=True)
    roster_sub.add_parser("show")
    p_rset = roster_sub.add_parser("set")
    p_rset.add_argument("agent_id")
    p_rset.add_argument("--exhausted-until", default=None)
    p_rset.add_argument("--available", action="store_true")
    p_rset.add_argument("--roles", nargs="*", default=None)

    p_hooks = sub.add_parser("hooks", help="Manage shared git hooks")
    hooks_sub = p_hooks.add_subparsers(dest="hooks_cmd", required=True)
    p_hinst = hooks_sub.add_parser("install")
    p_hinst.add_argument("--mode", choices=["warn", "block"], default="warn")

    return parser


def _tolerate_unprintable_characters() -> None:
    """Print characters the console cannot encode as \\uXXXX escapes instead of failing.

    On a cp950 console, a title such as "≤ 1 s" raised UnicodeEncodeError after the
    command had already succeeded and pushed, so a success was reported as rc=1.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


def _emit_branch_cleanup_stderr(cleanup: dict | None) -> None:
    if not isinstance(cleanup, dict):
        return
    message = str(cleanup.get("message") or "").strip()
    if message:
        sys.stderr.write(f"[branch_cleanup] {message}\n")
    for hint in cleanup.get("hints") or []:
        text = str(hint).strip()
        if text:
            sys.stderr.write(f"  -> {text}\n")


def main(argv: list[str] | None = None) -> int:
    _tolerate_unprintable_characters()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        repo = repo_root(Path(args.repo) if args.repo else None)
        if args.command == "init":
            res = init_governance(repo, human=args.human, remote=args.remote, push=not args.no_push, commit_date=args.now)
        elif args.command == "draft":
            res = draft_card(
                repo,
                card_id=args.id,
                title=args.title,
                actor=resolve_actor(repo, args.actor),
                touches=args.touches,
                accept=args.accept,
                bounty=args.bounty,
                kind=args.kind,
                ref=args.ref,
                depends_on=args.depends_on,
                assignee=args.assignee,
                summary=args.summary,
                remote=args.remote,
                now_override=args.now,
            )
        elif args.command == "approve":
            res = approve_card(repo, card_id=args.card_id, actor=resolve_actor(repo, args.actor), remote=args.remote, now_override=args.now)
        elif args.command == "next":
            res = claim_next_card(repo, agent_id=args.agent, remote=args.remote, now_override=args.now, create_branch=not args.no_branch)
        elif args.command == "accept":
            res = accept_assigned_card(repo, card_id=args.card_id, agent_id=args.agent, remote=args.remote, now_override=args.now, create_branch=not args.no_branch)
        elif args.command == "decline":
            res = decline_assigned_card(repo, card_id=args.card_id, agent_id=args.agent, reason=args.reason, remote=args.remote, now_override=args.now)
        elif args.command == "submit":
            res = submit_card(repo, card_id=args.card_id, actor=resolve_actor(repo, args.actor), out_of_scope_reason=args.out_of_scope_reason, remote=args.remote, now_override=args.now)
        elif args.command == "reject":
            res = reject_card(repo, card_id=args.card_id, actor=resolve_actor(repo, args.actor), reason=args.reason, remote=args.remote, now_override=args.now)
        elif args.command == "close":
            raw_gate = args.gate_json
            gate = json.loads(Path(raw_gate).read_text(encoding="utf-8")) if Path(raw_gate).is_file() else json.loads(raw_gate)
            res = close_card(
                repo,
                card_id=args.card_id,
                actor=resolve_actor(repo, args.actor),
                gate_record=gate,
                keep_branch=args.keep_branch,
                remote=args.remote,
                now_override=args.now,
            )
            _emit_branch_cleanup_stderr(res.get("branch_cleanup"))
        elif args.command == "cancel":
            res = cancel_card(repo, card_id=args.card_id, actor=resolve_actor(repo, args.actor), reason=args.reason, remote=args.remote, now_override=args.now)
        elif args.command == "release":
            res = release_card(repo, card_id=args.card_id, actor=resolve_actor(repo, args.actor), confirm=args.confirm, reason=args.reason, remote=args.remote, now_override=args.now)
        elif args.command == "salvage":
            res = salvage_worktree(repo, card_id=args.card_id, from_agent=args.from_agent, actor=resolve_actor(repo, args.actor), next_hint=args.next_hint)
        elif args.command == "handoff":
            res = handoff_info(repo, card_id=args.card_id, remote=args.remote)
        elif args.command == "status":
            res = status_report(repo, remote=args.remote, now_override=args.now)
            if not args.as_json:
                if args.brief and res["attention"]:
                    print("待人類處理：" + " | ".join(res["attention"]))
                if res["from_local_cache"]:
                    print("[注意] 讀取本機快取（可能不是最新狀態）")
                print(f"Counts: {res['counts']}")
                if res["bottleneck"]:
                    print(f"瓶頸：{res['bottleneck']}")
                for row in res["cards"]:
                    flag_str = f" [{' '.join(row['flags'])}]" if row["flags"] else ""
                    print(f"  - {row['id']} ({row['status']}, bounty={row['bounty']}, owner={row['owner']}){flag_str} {row['title']}")
                return 0
        elif args.command == "roster":
            if args.roster_cmd == "show":
                res = roster_report(repo, remote=args.remote)
            else:
                res = set_roster_status(
                    repo,
                    agent_id=args.agent_id,
                    exhausted_until=args.exhausted_until,
                    available=args.available,
                    roles=args.roles,
                    remote=args.remote,
                    now_override=args.now,
                )
        elif args.command == "hooks":
            res = install_hooks(repo, mode=args.mode)
        else:
            parser.error("Unknown command")
            return 2

        _print_json(res)
        return 0
    except (AgentQError, ValueError, OSError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1
