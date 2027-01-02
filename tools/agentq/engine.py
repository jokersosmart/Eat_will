"""Core governance state machine, computed flags, dispatch, and relay engine."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .git_ops import (
    changed_files_against,
    git_config_get,
    is_ancestor,
    last_card_commit_info,
    ref_exists,
    run_git,
)
from .models import (
    ASSIGNED_TIMEOUT_HOURS,
    MAX_IN_PROGRESS,
    MAX_IN_REVIEW_FOR_CODING,
    NOT_STARTED_MINUTES,
    REQUIRED_APPROVE_FIELDS,
    STALE_HOURS,
    format_utc,
    normalize_posix_path,
    now_utc,
    parse_utc,
    path_matches_glob,
    slugify_branch_part,
    touches_overlap,
)
from .store import (
    AgentQError,
    GovernanceState,
    load_governance_state,
    mutate_governance,
    resolve_remote,
)


def resolve_actor(repo: Path, explicit: str | None = None) -> str:
    actor = (explicit or os.environ.get("AGENTQ_ACTOR") or git_config_get(repo, "agentq.actor") or "").strip()
    if not actor:
        raise AgentQError("請提供操作者身分（--actor、AGENTQ_ACTOR 或 git config agentq.actor）。")
    return actor


def _is_human(state: GovernanceState, actor: str) -> bool:
    humans = {str(h).strip().lower() for h in state.roster.get("humans", [])}
    return actor.strip().lower() in humans


def _require_human(state: GovernanceState, actor: str, action: str) -> None:
    if not _is_human(state, actor):
        raise AgentQError(f"動作 '{action}' 僅允許人類身分執行（目前身分：{actor}）。")


def _find_agent(state: GovernanceState, agent_id: str) -> dict[str, Any] | None:
    target = agent_id.strip().lower()
    for entry in state.roster.get("agents", []):
        if str(entry.get("id", "")).strip().lower() == target:
            return entry
    return None


def _agent_available(agent: dict[str, Any] | None, current_time: datetime) -> bool:
    if agent is None:
        return True
    until = parse_utc(agent.get("exhausted_until"))
    if until is not None and current_time < until:
        return False
    return str(agent.get("status", "available")).lower() != "exhausted"


def _agent_roles(agent: dict[str, Any] | None) -> set[str]:
    if agent is None:
        return {"plan", "code", "review"}
    return {str(r).strip().lower() for r in (agent.get("roles") or ["code", "review"])}


def _record_transition(
    card: dict[str, Any],
    *,
    at: datetime,
    from_status: str | None,
    to_status: str,
    actor: str,
    reason: str = "",
    evidence: dict[str, Any] | None = None,
) -> None:
    entry: dict[str, Any] = {
        "at": format_utc(at),
        "from": from_status,
        "to": to_status,
        "actor": actor,
        "reason": reason,
    }
    if evidence:
        entry["evidence"] = evidence
    card.setdefault("history", []).append(entry)


def _add_notification(state: GovernanceState, *, at: datetime, kind: str, card_id: str, message: str) -> None:
    state.notifications.append(
        {"at": format_utc(at), "kind": kind, "card_id": card_id, "message": message}
    )


def compute_card_flags(
    repo: Path,
    state: GovernanceState,
    card: dict[str, Any],
    current_time: datetime,
) -> list[str]:
    """Read-only computed flags (FR-004); never mutates governance."""
    flags: list[str] = []
    status = card.get("status")
    branch = card.get("branch")

    # Dependency cancelled check
    for dep_id in card.get("depends_on") or []:
        dep = state.cards.get(dep_id)
        if dep and dep.get("status") == "done" and dep.get("resolution") == "cancelled":
            if "dependency_cancelled" not in flags:
                flags.append("dependency_cancelled")

    if status == "open" and card.get("dispatch") == "assigned":
        assigned_at = parse_utc(card.get("assigned_at"))
        if assigned_at and (current_time - assigned_at) > timedelta(hours=ASSIGNED_TIMEOUT_HOURS):
            flags.append("assigned_timeout")

    if status == "in_progress":
        commit_ts_str, _ = last_card_commit_info(repo, branch, card["id"]) if branch else (None, None)
        if branch and not ref_exists(repo, branch):
            flags.append("branch_missing")
        if commit_ts_str is None:
            claimed_at = parse_utc(card.get("claimed_at"))
            if claimed_at and (current_time - claimed_at) > timedelta(minutes=NOT_STARTED_MINUTES):
                flags.append("not_started")
        else:
            commit_dt = parse_utc(commit_ts_str)
            if commit_dt and (current_time - commit_dt) > timedelta(hours=STALE_HOURS):
                flags.append("stale")

    return flags


def _apply_lazy_releases(
    repo: Path,
    state: GovernanceState,
    current_time: datetime,
) -> list[str]:
    """Perform lazy releases on expired not_started and assigned_timeout cards."""
    changed: list[str] = []
    for card_id, card in sorted(state.cards.items()):
        flags = compute_card_flags(repo, state, card, current_time)
        if card.get("status") == "in_progress" and "not_started" in flags:
            old_owner = card.get("owner")
            card["status"] = "open"
            card["dispatch"] = "bounty"
            card["owner"] = None
            card["claimed_at"] = None
            _record_transition(
                card,
                at=current_time,
                from_status="in_progress",
                to_status="open",
                actor="system",
                reason="lazy_release",
                evidence={"previous_owner": old_owner, "flag": "not_started"},
            )
            _add_notification(
                state,
                at=current_time,
                kind="lazy_release",
                card_id=card_id,
                message=f"卡片 {card_id} 承接逾 {NOT_STARTED_MINUTES} 分鐘無開工 commit，已自動釋放回懸賞。",
            )
            changed.append(card_id)
        elif card.get("status") == "open" and "assigned_timeout" in flags:
            old_assignee = card.get("assignee")
            card["dispatch"] = "bounty"
            card["assignee"] = None
            card["assigned_at"] = None
            _record_transition(
                card,
                at=current_time,
                from_status="open",
                to_status="open",
                actor="system",
                reason="assigned_timeout_to_bounty",
                evidence={"previous_assignee": old_assignee},
            )
            _add_notification(
                state,
                at=current_time,
                kind="assigned_timeout",
                card_id=card_id,
                message=f"指派給 {old_assignee} 的卡片 {card_id} 逾 {ASSIGNED_TIMEOUT_HOURS} 小時未承接，已轉回懸賞。",
            )
            changed.append(card_id)
    return changed


def draft_card(
    repo: Path,
    *,
    card_id: str,
    title: str,
    actor: str,
    touches: list[str] | None = None,
    accept: str = "",
    bounty: int = 5,
    kind: str = "code",
    ref: str = "",
    depends_on: list[str] | None = None,
    dispatch: str = "bounty",
    assignee: str | None = None,
    summary: str = "",
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)
    norm_touches = [normalize_posix_path(p) for p in (touches or []) if normalize_posix_path(p)]

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        if card_id in state.cards:
            raise AgentQError(f"卡片 {card_id} 已存在。")
        card: dict[str, Any] = {
            "id": card_id,
            "title": title,
            "ref": ref,
            "kind": kind,
            "parent": None,
            "child_type": "derived",
            "depends_on": list(depends_on or []),
            "touches": norm_touches,
            "accept": accept.strip(),
            "bounty": int(bounty),
            "status": "draft",
            "dispatch": "assigned" if assignee else dispatch,
            "assignee": assignee,
            "assigned_at": format_utc(ts) if assignee else None,
            "owner": None,
            "claimed_at": None,
            "branch": None,
            "last_commit_at": None,
            "reject_count": 0,
            "resolution": None,
            "gate": None,
            "summary": summary,
            "history": [],
        }
        _record_transition(card, at=ts, from_status=None, to_status="draft", actor=actor, reason="draft_created")
        state.cards[card_id] = card
        return card, f"agentq: draft {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def approve_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        _require_human(state, actor, "approve")
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card["status"] != "draft":
            raise AgentQError(f"卡片 {card_id} 目前狀態為 {card['status']}，只有 draft 可核准。")
        missing = [
            f for f in REQUIRED_APPROVE_FIELDS
            if not card.get(f) or (isinstance(card.get(f), list) and len(card[f]) == 0)
        ]
        if missing:
            raise AgentQError(f"卡片 {card_id} 缺少必填欄位：{', '.join(missing)}")
        warnings: list[str] = []
        for pat in card["touches"]:
            if pat == "**":
                warnings.append("touches 包含過寬的 '**'，會阻擋所有其他卡片同時執行。")
                continue
            base = pat.split("*", 1)[0].rstrip("/")
            if base and not (repo / base).exists():
                raise AgentQError(f"touches 路徑不存在：{pat}")
        card["status"] = "open"
        if card.get("dispatch") == "assigned" and card.get("assignee") and not card.get("assigned_at"):
            card["assigned_at"] = format_utc(ts)
        _record_transition(card, at=ts, from_status="draft", to_status="open", actor=actor, reason="approved")
        return {"card": card, "warnings": warnings}, f"agentq: approve {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def _ensure_card_branch(repo: Path, card: dict[str, Any], remote: str) -> str:
    branch = card.get("branch") or f"joker/{card['id']}-{slugify_branch_part(card.get('title', ''))}"
    if not ref_exists(repo, branch):
        base = f"{remote}/main" if ref_exists(repo, f"refs/remotes/{remote}/main") else "HEAD"
        run_git(repo, ["branch", branch, base])
    return branch


def _dependencies_satisfied(state: GovernanceState, card: dict[str, Any]) -> bool:
    for dep_id in card.get("depends_on") or []:
        dep = state.cards.get(dep_id)
        if not dep or dep.get("status") != "done" or dep.get("resolution") != "closed":
            return False
    return True


def _touches_conflict_with_in_progress(state: GovernanceState, card: dict[str, Any]) -> bool:
    for other in state.cards.values():
        if other["id"] == card["id"] or other.get("status") != "in_progress":
            continue
        if touches_overlap(card.get("touches") or [], other.get("touches") or []):
            return True
    return False


def claim_next_card(
    repo: Path,
    *,
    agent_id: str,
    remote: str | None = None,
    now_override: str | None = None,
    create_branch: bool = True,
) -> dict[str, Any]:
    ts = now_utc(now_override)
    rem = resolve_remote(repo, remote)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str | None]:
        released = _apply_lazy_releases(repo, state, ts)
        agent = _find_agent(state, agent_id)
        if not _agent_available(agent, ts):
            until = agent.get("exhausted_until") if agent else None
            msg = f"Agent '{agent_id}' 目前為額度耗盡狀態（至 {until}），不派發卡片。"
            return {"claimed": None, "released": released, "reason": msg}, (
                f"agentq: lazy release {','.join(released)}" if released else None
            )

        roles = _agent_roles(agent)
        in_progress_count = sum(1 for c in state.cards.values() if c.get("status") == "in_progress")
        in_review_count = sum(1 for c in state.cards.values() if c.get("status") == "in_review")

        if in_progress_count >= MAX_IN_PROGRESS:
            msg = f"進行中卡片已達 WIP 上限（{in_progress_count}/{MAX_IN_PROGRESS}），暫停派發實作卡片。"
            return {"claimed": None, "released": released, "reason": msg}, (
                f"agentq: lazy release {','.join(released)}" if released else None
            )

        review_only = in_review_count >= MAX_IN_REVIEW_FOR_CODING
        candidates: list[dict[str, Any]] = []
        for card in state.cards.values():
            if card.get("status") != "open" or card.get("dispatch") != "bounty" or card.get("owner"):
                continue
            card_kind = str(card.get("kind") or "code").lower()
            if review_only and card_kind != "review":
                continue
            if card_kind not in roles:
                continue
            if not _dependencies_satisfied(state, card):
                continue
            if _touches_conflict_with_in_progress(state, card):
                continue
            candidates.append(card)

        if not candidates:
            reason = (
                f"驗收中卡片已達 {in_review_count} 張上限，暫停派發實作卡片且目前無可領審查卡。"
                if review_only
                else "目前沒有符合條件的懸賞卡片。"
            )
            return {"claimed": None, "released": released, "reason": reason}, (
                f"agentq: lazy release {','.join(released)}" if released else None
            )

        candidates.sort(key=lambda c: (-int(c.get("bounty", 0)), str(c["id"])))
        chosen = candidates[0]
        owner_tag = f"joker/{agent_id}"
        chosen["status"] = "in_progress"
        chosen["owner"] = owner_tag
        chosen["claimed_at"] = format_utc(ts)
        chosen["branch"] = chosen.get("branch") or f"joker/{chosen['id']}-{slugify_branch_part(chosen.get('title', ''))}"
        _record_transition(
            chosen,
            at=ts,
            from_status="open",
            to_status="in_progress",
            actor=owner_tag,
            reason="claimed_bounty",
        )
        return {"claimed": chosen, "released": released, "reason": None}, f"agentq: claim {chosen['id']} by {owner_tag}"

    result = mutate_governance(repo, _mutate, remote=rem, commit_date=format_utc(ts))
    if result.get("claimed") and create_branch:
        _ensure_card_branch(repo, result["claimed"], rem)
    return result


def accept_assigned_card(
    repo: Path,
    *,
    card_id: str,
    agent_id: str,
    remote: str | None = None,
    now_override: str | None = None,
    create_branch: bool = True,
) -> dict[str, Any]:
    ts = now_utc(now_override)
    rem = resolve_remote(repo, remote)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") != "open" or card.get("dispatch") != "assigned":
            raise AgentQError(f"卡片 {card_id} 不是待承接的指派卡片（status={card.get('status')}, dispatch={card.get('dispatch')}）。")
        if str(card.get("assignee") or "").strip().lower() != agent_id.strip().lower():
            raise AgentQError(f"卡片 {card_id} 指派對象是 {card.get('assignee')}，不是 {agent_id}。")
        if not _dependencies_satisfied(state, card):
            raise AgentQError(f"卡片 {card_id} 仍有尚未結案的前置依賴。")
        if _touches_conflict_with_in_progress(state, card):
            raise AgentQError(f"卡片 {card_id} 的 touches 與其他進行中卡片重疊。")
        owner_tag = f"joker/{agent_id}"
        card["status"] = "in_progress"
        card["owner"] = owner_tag
        card["claimed_at"] = format_utc(ts)
        card["branch"] = card.get("branch") or f"joker/{card['id']}-{slugify_branch_part(card.get('title', ''))}"
        _record_transition(card, at=ts, from_status="open", to_status="in_progress", actor=owner_tag, reason="accepted_assignment")
        return card, f"agentq: accept {card_id} by {owner_tag}"

    card = mutate_governance(repo, _mutate, remote=rem, commit_date=format_utc(ts))
    if create_branch:
        _ensure_card_branch(repo, card, rem)
    return card


def decline_assigned_card(
    repo: Path,
    *,
    card_id: str,
    agent_id: str,
    reason: str = "declined",
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") != "open" or card.get("dispatch") != "assigned":
            raise AgentQError(f"卡片 {card_id} 不是待承接的指派卡片。")
        if str(card.get("assignee") or "").strip().lower() != agent_id.strip().lower():
            raise AgentQError(f"只有被指派的 {card.get('assignee')} 可以婉拒卡片 {card_id}。")
        card["dispatch"] = "bounty"
        card["assignee"] = None
        card["assigned_at"] = None
        _record_transition(card, at=ts, from_status="open", to_status="open", actor=f"joker/{agent_id}", reason=reason)
        _add_notification(
            state,
            at=ts,
            kind="declined",
            card_id=card_id,
            message=f"{agent_id} 婉拒指派卡片 {card_id}（{reason}），已轉回懸賞。",
        )
        return card, f"agentq: decline {card_id} by {agent_id}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def submit_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    out_of_scope_reason: str | None = None,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)
    rem = resolve_remote(repo, remote)

    # Read current card first to run accept & git checks before pushing state
    state_preview = load_governance_state(repo, rem, require_remote=True)
    card_preview = state_preview.cards.get(card_id)
    if not card_preview:
        raise AgentQError(f"找不到卡片 {card_id}。")
    if card_preview.get("status") != "in_progress":
        raise AgentQError(f"卡片 {card_id} 目前狀態為 {card_preview.get('status')}，只有 in_progress 可交件。")

    # 1. Run accept command (redirect to temp file so Windows child workers never deadlock pipe handles)
    accept_cmd = str(card_preview.get("accept") or "").strip()
    if accept_cmd:
        import tempfile

        accept_timeout = 600.0
        raw_to = os.environ.get("AGENTQ_ACCEPT_TIMEOUT", "").strip()
        if raw_to:
            try:
                val = float(raw_to)
                if val > 0:
                    accept_timeout = val
            except ValueError:
                pass

        with tempfile.TemporaryFile(mode="w+b") as log_file:
            try:
                proc = subprocess.run(
                    accept_cmd,
                    shell=True,
                    cwd=str(repo),
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    check=False,
                    timeout=accept_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                log_file.seek(0)
                tail = log_file.read().decode("utf-8", errors="replace").strip()[-1000:]
                raise AgentQError(
                    f"交件被拒：accept 驗收指令逾時（>{exc.timeout}s）：{tail}"
                ) from exc
            if proc.returncode != 0:
                log_file.seek(0)
                output = log_file.read().decode("utf-8", errors="replace").strip()[-1500:]
                raise AgentQError(
                    f"交件被拒：accept 驗收指令失敗（exit {proc.returncode}）：{output}"
                )

    # 2. Check rebase against origin/main if available
    branch = card_preview.get("branch") or "HEAD"
    head_ref = branch if ref_exists(repo, branch) else "HEAD"
    base_ref = f"refs/remotes/{rem}/main" if ref_exists(repo, f"refs/remotes/{rem}/main") else "main"
    if ref_exists(repo, base_ref) and not is_ancestor(repo, base_ref, head_ref):
        raise AgentQError(f"交件被拒：分支 {head_ref} 尚未 rebase 到最新 {base_ref}。")

    # 3. Check diff within touches
    changed = changed_files_against(repo, base_ref, head_ref) if ref_exists(repo, base_ref) else []
    touches = card_preview.get("touches") or []
    out_of_scope = [p for p in changed if not any(path_matches_glob(p, pat) for pat in touches)]
    if out_of_scope and not (out_of_scope_reason and out_of_scope_reason.strip()):
        raise AgentQError(
            f"交件被拒：實際 diff 包含 touches 以外檔案（{', '.join(out_of_scope)}），"
            "請還原範圍外改動或附上 --out-of-scope-reason。"
        )

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        card = state.cards.get(card_id)
        if not card or card.get("status") != "in_progress":
            raise AgentQError(f"卡片 {card_id} 狀態已變更，無法交件。")
        card["status"] = "in_review"
        evidence: dict[str, Any] = {"changed_files": changed}
        if out_of_scope:
            evidence["out_of_scope_files"] = out_of_scope
            evidence["out_of_scope_reason"] = out_of_scope_reason
        _record_transition(
            card,
            at=ts,
            from_status="in_progress",
            to_status="in_review",
            actor=actor,
            reason=out_of_scope_reason or "submitted",
            evidence=evidence,
        )
        return card, f"agentq: submit {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=rem, commit_date=format_utc(ts))


def reject_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    reason: str,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    if not reason or not reason.strip():
        raise AgentQError("退件必須附上 --reason。")
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") != "in_review":
            raise AgentQError(f"卡片 {card_id} 目前狀態為 {card.get('status')}，只有 in_review 可退件。")
        owner = str(card.get("owner") or "")
        agent_id = owner.split("/", 1)[-1] if "/" in owner else owner
        agent = _find_agent(state, agent_id)
        if agent is not None:
            agent.setdefault("stats", {"points": 0, "closed": 0, "rejections": 0})
            agent["stats"]["rejections"] = int(agent["stats"].get("rejections", 0)) + 1

        new_rejects = int(card.get("reject_count", 0)) + 1
        card["reject_count"] = new_rejects
        if new_rejects < 2 and _agent_available(agent, ts):
            card["status"] = "in_progress"
            _record_transition(
                card,
                at=ts,
                from_status="in_review",
                to_status="in_progress",
                actor=actor,
                reason=reason.strip(),
                evidence={"reject_count": new_rejects, "returned_to": owner},
            )
        else:
            card["status"] = "open"
            card["dispatch"] = "bounty"
            card["owner"] = None
            card["claimed_at"] = None
            _record_transition(
                card,
                at=ts,
                from_status="in_review",
                to_status="open",
                actor=actor,
                reason=reason.strip(),
                evidence={"reject_count": new_rejects, "reopened_as_bounty": True},
            )
        return card, f"agentq: reject {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


_PROTECTED_BRANCHES = frozenset({"main", "master", "governance"})
# A name that means the same in cmd, PowerShell and sh, so a printed command does what it says.
_PLAIN_BRANCH_NAME = re.compile(r"(?!-)[A-Za-z0-9._/-]+")


def _ref_tip(repo: Path, ref: str) -> str | None:
    proc = run_git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _worktrees_on(repo: Path, branch: str) -> list[str]:
    """The folders that use *branch*: checked out, or in the middle of a rebase or bisect that returns to it.

    During a rebase git lists the worktree as detached, and deleting the branch would break
    ``git rebase --continue``. On Windows two names may differ only in case.
    """
    same = str.casefold if os.name == "nt" else str
    names = {same(f"refs/heads/{branch}"), same(branch)}
    listed, folders = [], []
    for line in run_git(repo, ["worktree", "list", "--porcelain"]).stdout.splitlines():
        if line.startswith("worktree "):
            listed.append(line.removeprefix("worktree "))
        elif line.startswith("branch ") and same(line.removeprefix("branch ").strip()) in names:
            folders.append(listed[-1])
    common = (repo / run_git(repo, ["rev-parse", "--git-common-dir"]).stdout.strip()).resolve()
    for state in [common, *sorted((common / "worktrees").glob("*"))]:
        for name in ("rebase-merge/head-name", "rebase-merge/update-refs", "rebase-apply/head-name", "BISECT_START"):
            try:
                lines = (state / name).read_text(encoding="utf-8", errors="replace").splitlines()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if names & {same(line.strip()) for line in lines}:
                # A linked worktree's state folder names the ``.git`` file in that worktree.
                folder = listed[0] if state == common else str(Path((state / "gitdir").read_text(encoding="utf-8").strip()).parent)
                if folder not in folders:
                    folders.append(folder)
    return folders


def _take_back_branch(repo: Path, recorded: str | None, *, remote: str, keep: bool) -> dict[str, Any]:
    """Delete a closed card's local branch when main holds everything in it, else keep it and say why.

    The tip that was checked is the only one that is deleted: git compares it in the same step
    (``update-ref -d <ref> <tip>``), so a commit that arrives meanwhile stays.  Nothing else is ever
    deleted, and no command is printed that could lose work when it is run later: a worktree may hold
    uncommitted files or a link to a shared ``.venv``, and a branch may have moved on.
    """
    branch = str(recorded or "").strip().removeprefix("refs/heads/")
    result: dict[str, Any] = {"branch": branch or None, "status": "skipped", "tip": None, "deleted_local": False,
                              "worktrees": [], "hints": [], "message": ""}

    def said(status: str, message: str, *hints: str) -> dict[str, Any]:
        return {**result, "status": status, "message": message, "hints": list(hints)}

    if not branch:
        return said("skipped", "卡片沒有記錄分支。")
    if branch.casefold() in _PROTECTED_BRANCHES or branch.startswith("refs/") or not _PLAIN_BRANCH_NAME.fullmatch(branch):
        return said("skipped", f"{branch} 不是可以回收的卡片分支，沒有動它。")
    if keep:
        return said("kept", f"依 --keep-branch 保留本機分支 {branch}。")
    try:
        base = f"refs/remotes/{remote}/main"
        if _ref_tip(repo, base) is None:
            base = "refs/heads/main"
        # What the last fetch saw of the remote branch. The command names that tip: git refuses it once it moved.
        remote_tip = _ref_tip(repo, f"refs/remotes/{remote}/{branch}")
        remote_note, remote_hints = "", []
        if remote_tip and is_ancestor(repo, remote_tip, base):
            remote_note = f"遠端分支 {remote}/{branch} 也都在 main，留著沒動。"
            remote_hints = [f"git push --force-with-lease=refs/heads/{branch}:{remote_tip} {remote} :refs/heads/{branch}"]
        elif remote_tip:
            remote_note = f"遠端分支 {remote}/{branch} 有 main 沒有的提交，請留著。"

        tip = result["tip"] = _ref_tip(repo, f"refs/heads/{branch}")
        if tip is None:
            return said("skipped", f"本機沒有分支 {branch}。{remote_note}", *remote_hints)
        result["worktrees"] = _worktrees_on(repo, branch)
        if result["worktrees"]:
            return said("kept", f"分支 {branch} 還開在工作樹 {'、'.join(result['worktrees'])}（或那裡的 rebase／bisect 還沒做完），分支和工作樹都沒動。"
                        "移除工作樹前，先確認沒有未提交的檔，並先拆掉連到別處的資料夾（例如 .venv），否則會清空原資料夾。",
                        "git worktree list")
        if not is_ancestor(repo, tip, base):
            return said("kept", f"分支 {branch} 有 {base} 沒有的提交，已保留。", f"git log --oneline {base}..{branch}")
        deleted = run_git(repo, ["update-ref", "--no-deref", "-d", f"refs/heads/{branch}", tip], check=False)
        if deleted.returncode != 0:
            return said("kept", f"分支 {branch} 在檢查之後又有變動，已保留。", f"git log --oneline {base}..{branch}")
        result["deleted_local"] = True
        return said("deleted", f"已回收本機分支 {branch}（內容都在 main）。要還原：git branch {branch} {tip}。{remote_note}", *remote_hints)
    except (AgentQError, subprocess.SubprocessError, OSError) as exc:
        return said("kept", f"卡片已結案；分支檢查沒有完成，沒有刪除任何東西：{exc}")


def close_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    gate_record: dict[str, Any] | None = None,
    keep_branch: bool = False,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)
    rem = resolve_remote(repo, remote)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        _require_human(state, actor, "close")
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") != "in_review":
            raise AgentQError(f"卡片 {card_id} 目前狀態為 {card.get('status')}，只有 in_review 可結案。")
        gate = gate_record or card.get("gate") or {}
        reviews = gate.get("reviews") or []
        missing: list[str] = []
        if not gate.get("accept_rerun"):
            missing.append("accept_rerun")
        if not gate.get("pytest"):
            missing.append("pytest")
        if not gate.get("hygiene"):
            missing.append("hygiene")
        valid_reviews = [
            r for r in reviews
            if isinstance(r, dict) and r.get("reviewer") and str(r.get("verdict", "")).lower() == "pass"
        ]
        if len(valid_reviews) < 2:
            missing.append("reviews (2 independent pass reviews)")
        if missing:
            raise AgentQError(f"結案被拒：Gate 紀錄不完整，缺少 {', '.join(missing)}。")

        card["gate"] = gate
        card["status"] = "done"
        card["resolution"] = "closed"
        owner = str(card.get("owner") or "")
        agent_id = owner.split("/", 1)[-1] if "/" in owner else owner
        agent = _find_agent(state, agent_id)
        if agent is not None:
            stats = agent.setdefault("stats", {"points": 0, "closed": 0, "rejections": 0})
            stats["points"] = int(stats.get("points", 0)) + int(card.get("bounty", 0))
            stats["closed"] = int(stats.get("closed", 0)) + 1
        _record_transition(card, at=ts, from_status="in_review", to_status="done", actor=actor, reason="closed", evidence={"gate": gate})
        return card, f"agentq: close {card_id} by {actor}"

    closed_card = mutate_governance(repo, _mutate, remote=rem, commit_date=format_utc(ts))
    cleanup = _take_back_branch(repo, closed_card.get("branch"), remote=rem, keep=keep_branch)
    return {**closed_card, "branch_cleanup": cleanup}


def cancel_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    reason: str,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    if not reason or not reason.strip():
        raise AgentQError("取消卡片必須附上 --reason。")
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        _require_human(state, actor, "cancel")
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") == "done":
            raise AgentQError(f"卡片 {card_id} 已經是 done。")
        prev = card["status"]
        card["status"] = "done"
        card["resolution"] = "cancelled"
        _record_transition(card, at=ts, from_status=prev, to_status="done", actor=actor, reason=reason.strip())
        # Cancel blocking children recursively
        cancelled_children: list[str] = []
        for other in state.cards.values():
            if other.get("parent") == card_id and other.get("child_type") == "blocking" and other.get("status") != "done":
                other_prev = other["status"]
                other["status"] = "done"
                other["resolution"] = "cancelled"
                _record_transition(
                    other,
                    at=ts,
                    from_status=other_prev,
                    to_status="done",
                    actor=actor,
                    reason=f"parent_cancelled:{card_id}",
                )
                cancelled_children.append(other["id"])
        return {"card": card, "cancelled_children": cancelled_children}, f"agentq: cancel {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def release_card(
    repo: Path,
    *,
    card_id: str,
    actor: str,
    confirm: bool,
    reason: str = "human_release",
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise AgentQError("釋放進行中卡片必須加上 --confirm 以確認換人。")
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        _require_human(state, actor, "release")
        card = state.cards.get(card_id)
        if not card:
            raise AgentQError(f"找不到卡片 {card_id}。")
        if card.get("status") != "in_progress":
            raise AgentQError(f"卡片 {card_id} 目前不是 in_progress，無法釋放。")
        old_owner = card.get("owner")
        card["status"] = "open"
        card["dispatch"] = "bounty"
        card["owner"] = None
        card["claimed_at"] = None
        # Preserve card["branch"] so next agent can salvage/continue!
        _record_transition(
            card,
            at=ts,
            from_status="in_progress",
            to_status="open",
            actor=actor,
            reason=reason,
            evidence={"previous_owner": old_owner, "branch_preserved": card.get("branch")},
        )
        return card, f"agentq: release {card_id} by {actor}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def salvage_worktree(
    repo: Path,
    *,
    card_id: str,
    from_agent: str,
    actor: str,
    next_hint: str = "Continue from salvaged uncommitted changes",
) -> dict[str, Any]:
    status_proc = run_git(repo, ["status", "--porcelain"])
    if not status_proc.stdout.strip():
        return {"salvaged": False, "message": "工作區沒有未提交改動。"}
    run_git(repo, ["add", "-A"])
    msg = (
        f"wip: salvage from {from_agent}\n\n"
        f"Card: {card_id}\n"
        f"Agent: {actor}\n"
        f"Next: {next_hint}\n"
    )
    run_git(repo, ["commit", "-m", msg])
    sha = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    return {"salvaged": True, "sha": sha, "message": msg}


def handoff_info(repo: Path, *, card_id: str, remote: str | None = None) -> dict[str, Any]:
    state = load_governance_state(repo, remote, require_remote=False)
    card = state.cards.get(card_id)
    if not card:
        raise AgentQError(f"找不到卡片 {card_id}。")
    branch = card.get("branch")
    last_ts, next_line = last_card_commit_info(repo, branch, card_id) if branch else (None, None)
    return {
        "card_id": card_id,
        "branch": branch,
        "status": card.get("status"),
        "owner": card.get("owner"),
        "last_commit_at": last_ts,
        "next": next_line,
    }


def set_roster_status(
    repo: Path,
    *,
    agent_id: str,
    exhausted_until: str | None = None,
    available: bool = False,
    roles: list[str] | None = None,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    ts = now_utc(now_override)

    def _mutate(state: GovernanceState) -> tuple[dict[str, Any], str]:
        agent = _find_agent(state, agent_id)
        if agent is None:
            agent = {
                "id": agent_id,
                "tool": agent_id.split("#", 1)[0],
                "status": "available",
                "exhausted_until": None,
                "roles": roles or ["code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            }
            state.roster.setdefault("agents", []).append(agent)
        if roles is not None:
            agent["roles"] = roles
        if available:
            agent["status"] = "available"
            agent["exhausted_until"] = None
        elif exhausted_until:
            agent["status"] = "exhausted"
            agent["exhausted_until"] = exhausted_until
        return agent, f"agentq: update roster {agent_id}"

    return mutate_governance(repo, _mutate, remote=remote, commit_date=format_utc(ts))


def roster_report(repo: Path, *, remote: str | None = None) -> list[dict[str, Any]]:
    state = load_governance_state(repo, remote, require_remote=False)
    rows: list[dict[str, Any]] = []
    for agent in state.roster.get("agents", []):
        stats = agent.get("stats") or {}
        closed = int(stats.get("closed", 0))
        rejections = int(stats.get("rejections", 0))
        total = closed + rejections
        pass_rate = round((closed / total) * 100, 1) if total else 100.0
        rows.append(
            {
                "id": agent["id"],
                "status": agent.get("status", "available"),
                "exhausted_until": agent.get("exhausted_until"),
                "roles": agent.get("roles", []),
                "points": int(stats.get("points", 0)),
                "closed": closed,
                "rejections": rejections,
                "pass_rate": pass_rate,
            }
        )
    return rows


def status_report(
    repo: Path,
    *,
    remote: str | None = None,
    now_override: str | None = None,
) -> dict[str, Any]:
    """Strictly read-only status summary (SC-004: never modifies governance HEAD)."""
    ts = now_utc(now_override)
    state = load_governance_state(repo, remote, require_remote=False)
    counts = {s: 0 for s in ("draft", "open", "in_progress", "in_review", "done")}
    card_rows: list[dict[str, Any]] = []
    attention: list[str] = []

    for cid, card in sorted(state.cards.items()):
        st = card.get("status", "draft")
        counts[st] = counts.get(st, 0) + 1
        flags = compute_card_flags(repo, state, card, ts)
        if "stale" in flags:
            attention.append(f"⚠️ 疑似失聯：{cid}（owner={card.get('owner')}）")
        if "assigned_timeout" in flags:
            attention.append(f"⏰ 指派逾時：{cid}（assignee={card.get('assignee')}）")
        if "dependency_cancelled" in flags:
            attention.append(f"🚫 依賴已取消：{cid}")
        if "branch_missing" in flags:
            attention.append(f"❗ 分支遺失：{cid}（branch={card.get('branch')}）")
        if st == "draft":
            attention.append(f"📝 待核准草稿：{cid}（{card.get('title')}）")
        card_rows.append(
            {
                "id": cid,
                "title": card.get("title"),
                "status": st,
                "dispatch": card.get("dispatch"),
                "owner": card.get("owner"),
                "bounty": card.get("bounty"),
                "flags": flags,
            }
        )

    bottleneck = None
    if counts["in_review"] >= MAX_IN_REVIEW_FOR_CODING:
        bottleneck = f"驗收中 {counts['in_review']} 張，已達上限（{MAX_IN_REVIEW_FOR_CODING}），實作派工暫停中。"
    elif counts["in_progress"] >= MAX_IN_PROGRESS:
        bottleneck = f"進行中 {counts['in_progress']} 張，已達 WIP 上限（{MAX_IN_PROGRESS}）。"

    return {
        "head_sha": state.head_sha,
        "from_local_cache": state.from_local_cache,
        "counts": counts,
        "bottleneck": bottleneck,
        "attention": attention,
        "cards": card_rows,
    }
