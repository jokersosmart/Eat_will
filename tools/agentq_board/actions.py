"""Portable draft controls. Only the verified repository administrator can act."""
import json
import re
import subprocess
import sys

from tools.agentq.engine import (
    AgentQError, GovernanceState, _agent_available,
    _dependencies_satisfied, _touches_conflict_with_in_progress,
    _record_transition, _require_human, now_utc, mutate_governance,
)

def blockers(state, card):
    reasons = []
    if card.get("status") != "draft" or card.get("owner"):
        reasons.append("僅能預指派未認領的草稿")
    if not _dependencies_satisfied(state, card):
        reasons.append("前置依賴尚未完成")
    if _touches_conflict_with_in_progress(state, card):
        reasons.append("修改範圍與進行中的卡片重疊")
    if (card.get("progress") or card.get("branch") or card.get("claimed_at")
            or any(e.get("reason")=="progress_recorded" for e in card.get("history",[]))
            or "實作完成" in (card.get("summary") or "")):
        reasons.append("已有工作紀錄，請先確認交接")
    return reasons

def candidates(state):
    result = []
    for agent in state.roster["agents"]:
        aid = agent["id"]
        busy = [cid for cid,c in state.cards.items() if c.get("status")=="in_progress"
                and str(c.get("owner")).split("/")[-1]==aid]
        result.append(dict(id=aid, roles=agent.get("roles",[]), busy=busy,
            ready=agent.get("status")=="available" and _agent_available(agent,now_utc()) and not busy))
    return result

def change(state, cid, target, expected, actor):
    _require_human(state,actor,"assign-draft")
    if state.from_local_cache or not state.head_sha or state.head_sha != expected:
        raise AgentQError("離線或版本已變更，請重新預覽")
    card = state.cards.get(cid)
    if not card or blockers(state,card):
        raise AgentQError("卡片已失效或有阻擋條件")
    if not any(a["id"]==target and a["ready"] for a in candidates(state)):
        raise AgentQError("人選不在可用名冊")
    old = card.get("assignee")
    if old==target:
        raise AgentQError("已預指派給此人")
    card.update(assignee=target,dispatch="assigned",assigned_at=None)
    _record_transition(card,at=now_utc(),from_status="draft",to_status="draft",actor=actor,
        reason="draft_assigned",evidence=dict(previous_assignee=old,assignee=target,version=expected))
    return cid, f"agentq: assign draft {cid} to {target} by {actor}\n\nNext: human review before approval"


# (GitHub repository ID, GitHub user ID) -> governance roster alias.
BINDINGS = {(1283710121, 103950491): "joker"}


def identity(project, roster):
    """Match the project and the authenticated account, never a browser-supplied name."""
    if sys.platform != "win32":
        return None

    def run(*cmd):
        return subprocess.check_output(cmd, cwd=project, timeout=12, encoding="utf-8",
                                       stderr=subprocess.DEVNULL).strip()
    try:
        fetch = run("git", "remote", "get-url", "--all", "origin")
        push = run("git", "remote", "get-url", "--push", "--all", "origin")
        pattern = r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?"
        urls = [re.fullmatch(pattern, url) for url in (fetch, push)]
        if not all(urls) or urls[0][1].lower() != urls[1][1].lower():
            return None
        def api(endpoint):
            return json.loads(run("gh", "api", "--hostname", "github.com", endpoint))
        repo = api("repos/" + urls[0][1])
        if repo["permissions"]["admin"] is not True:
            return None
        account = api("user")
        actor = BINDINGS.get((repo["id"], account["id"]))
        if actor and actor in roster.get("humans", []):
            return actor
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        pass
    return None


def require_actor(state, project):
    check_snapshot(state, project)
    actor = identity(project, state.roster)
    if not actor:
        raise AgentQError("無法確認此專案的管理者身分")
    return actor


def check_snapshot(state: GovernanceState, project):
    """Reject partial reads and concurrent ref changes before serializing all cards."""
    import io
    import zipfile

    if state.from_local_cache or not state.head_sha:
        raise AgentQError("缺少遠端版本")
    data = subprocess.check_output(
        ["git", "-C", str(project), "archive", "--format=zip", state.head_sha],
        timeout=60, stderr=subprocess.DEVNULL)
    expected = {"roster.json": state.roster, "notifications.json": state.notifications}
    expected.update({f"cards/{cid}.json": card for cid, card in state.cards.items()})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = {n for n in archive.namelist() if not n.endswith("/") and n != "README.md"}
        if names != expected.keys() or any(json.loads(archive.read(k)) != v for k, v in expected.items()):
            raise AgentQError("遠端快照不完整，請重新同步")
