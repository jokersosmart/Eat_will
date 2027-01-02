"""Read the remote governance branch without checking it out or pushing."""
import json
import io
from pathlib import Path
import re
import subprocess
import time
import zipfile

from .governance import _card, _git, _task_rows, GovernanceRefreshError
from . import actions, branches
from .paths import has_git


def refresh_governance(project, isolated, cache_dir, previous):
    try:
        if not has_git(project):
            return local(project)
        if "origin" not in _git(project, "remote").splitlines():
            return local(project)
        # Fetch by remote name, letting Git resolve relative origins in this checkout.
        ref = "refs/remotes/origin/governance"
        _git(project, "fetch", "--no-tags", "--no-recurse-submodules",
             "origin", "refs/heads/governance:" + ref, timeout=300)
        tip = _git(project, "rev-parse", ref).strip()
        archive = subprocess.check_output(
            ["git", "-C", str(project), "archive", "--format=zip", tip],
            timeout=60, stderr=subprocess.DEVNULL)
        cards = []
        with zipfile.ZipFile(io.BytesIO(archive)) as snapshot:
            roster = json.loads(snapshot.read("roster.json")) if "roster.json" in snapshot.namelist() else {}
            state = actions.GovernanceState(roster, {}, [], tip)
            for name in snapshot.namelist():
                if not re.fullmatch(r"cards/[A-Za-z0-9_-]+\.json", name):
                    continue
                raw = json.loads(snapshot.read(name))
                if raw.get("id") != Path(name).stem:
                    raise GovernanceRefreshError("Invalid card id")
                state.cards[raw["id"]] = raw
                cards.append(_card(raw, raw["id"], root=project))
        drafts = [c for c in cards if c["status"] == "draft"]
        if drafts:
            agents = actions.candidates(state) if roster.get("agents") else []
            actor = actions.identity(project, roster) if agents else None
            for card in drafts:
                reasons = actions.blockers(state, state.cards[card["id"]])
                if not actor:
                    reasons.append("唯讀 · 管理操作需要 Windows、GitHub CLI 與本專案名冊授權")
                card.update(candidates=agents, blockers=reasons, draftVersion=tip)
        updated = _git(project, "show", "-s", "--format=%cI", tip).strip()
        return {"snapshot": {"commit": tip, "updatedAt": updated,
                             "ref": "refs/heads/governance", "notice": "已同步工單與進度"},
                "tasks": _task_rows((project, isolated), cards, previous),
                "cards": cards}
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        raise GovernanceRefreshError("治理遠端離線或資料無效") from exc


def local(project):
    return dict(mode="local", cards=[], snapshot=dict(notice="本機規格 · 未連接遠端"),
                tasks=_task_rows((project,project),[],{}))


_diffs = {}
_unreadable = {}  # A clone that lacks the commits needs seconds to say so; ask it again once a minute only.


def branch_diff(project, main, tip):
    """Numstat lines against the common ancestor with main, or None when it cannot be told."""
    key = (str(project), main, tip)
    if key not in _diffs:
        if time.monotonic() < _unreadable.get(key, 0):
            return None
        try:
            base = branches.git(project, "merge-base", main, tip).strip()
            # File names as they are written, not as \351\234\200.
            lines = branches.git(project, "-c", "core.quotepath=false", "diff", "--no-renames", "--numstat",
                                 base, tip, "--").splitlines()
        except (OSError, subprocess.SubprocessError):
            _unreadable[key] = time.monotonic() + 60
            return None
        if len(_diffs) > 500:
            _diffs.clear()
            _unreadable.clear()
        _diffs[key] = [line for line in lines if line]
    return _diffs[key]


def lab_data(snapshot, project):
    cards = []
    titles = {card["id"]: card.get("title") or "" for card in snapshot["cards"]}
    tips = {r["name"]:r["commit"] for r in snapshot["branches"] if r["kind"]=="local"}
    readable = has_git(project)
    for card in snapshot["cards"]:
        row = {k: card.get(k) for k in ("id","title","summary","owner","ownerLabel","assignee",
                "status","ref","touches","branch","updatedAt","issue")}
        row["events"] = [{k:event.get(k) for k in ("at","to","reason")}
                         for event in card.get("history",[])]
        row["accept"] = card.get("accept") or ""
        row["dependsOn"] = [dict(id=key, title=titles.get(key, "")) for key in card.get("dependsOn") or []]
        row["tasks"] = [{k: task.get(k) for k in ("id", "title", "checked")}
                        for task in snapshot.get("tasks", []) if card["id"] in (task.get("cardIds") or [])]
        tip = tips.get(card.get("branch"))
        # None says "not known": an empty list would claim that the branch changes nothing.
        row["diff"] = branch_diff(project, tips["main"], tip) if readable and tip and "main" in tips else None
        if card.get("resolution") == "cancelled":
            row["status"] = "cancelled"
        cards.append(row)
    nodes = []
    if readable:
        try:
            text = branches.git(project,"log","--branches","-80","--format=%H%x09%P%x09%s")
            for line in text.splitlines():
                fields = line.split("\t",2)
                if len(fields) == 3:
                    nodes.append(fields)
        except (OSError, subprocess.SubprocessError):
            pass
    meta = snapshot.get("snapshot",{})
    return dict(cards=cards,nodes=nodes,tips=tips,time=meta.get("updatedAt",""),
                sha=meta.get("commit","")[:10])
