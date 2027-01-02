"""Read AgentQ cards from the governance branch into a local-only dashboard cache."""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import subprocess

class GovernanceRefreshError(RuntimeError):
    pass

TASK_REF = re.compile(r"specs/[\w.-]+/tasks\.md#T\d+", re.I)
TODO = re.compile(r"^\s*[-*]\s+\[\s\]\s+(?:\*\*)?(T\d+)(?:\*\*)?\s*[-:]?\s*(.*)$", re.I)

def _git(repo, *args, timeout=45, git_dir=False):
    prefix = ["git"]
    target = ["--git-dir", str(repo)] if git_dir else ["-C", str(repo)]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    if os.name == "nt":
        prefix += ["-c", "http.sslBackend=schannel", "-c", "credential.interactive=never"]
    result = subprocess.run(prefix + target + list(args), capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=timeout, env=env)
    if result.returncode:
        raise GovernanceRefreshError("AgentQ read-only Git sync failed: " + args[0])
    return result.stdout

def _value(raw, *keys, default=None):
    for key in keys:
        value = raw.get(key)
        if value not in (None, ""):
            return value
    return default

def _card(raw, filename, old=None, root=None):
    old = dict(old or {})
    card_id = str(_value(raw, "id", "card_id", "cardId", default=filename))
    history = raw.get("history") if isinstance(raw.get("history"), list) else []
    progress = next((event.get("evidence") for event in reversed(history)
                     if isinstance(event, dict) and event.get("reason") == "progress_recorded"
                     and isinstance(event.get("evidence"), dict)), old.get("progress"))
    refs = sorted(set(TASK_REF.findall(json.dumps(raw, ensure_ascii=False))))
    owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
    branch = _value(raw, "branch", "branch_name", default=old.get("branch"))
    implementation = progress.get("implementation", {}) if isinstance(progress, dict) else {}
    if isinstance(implementation, dict):
        branch = implementation.get("branch") or branch
    result = dict(old)
    result.update({
        "id": card_id,
        "summary": raw.get("summary") or "",
        "claimedAt": raw.get("claimed_at"),
        "assignee": raw.get("assignee") or "",
        "accept": raw.get("accept") or "",
        "dependsOn": raw.get("depends_on") or [],
        "title": str(_value(raw, "title", "summary", default=old.get("title", card_id))),
        "status": str(_value(raw, "state", "status", default=old.get("status", "unknown"))),
        "agent": str(_value(raw, "agent", "assignee", default=_value(owner, "agent", "name", default=old.get("agent", "")))),
        "sessionId": str(_value(raw, "session_id", "sessionId", default=_value(implementation, "session_id", "sessionId", default=_value(owner, "session_id", "sessionId", default=old.get("sessionId", ""))))),
        "worktree": str(_value(raw, "worktree", default=_value(implementation, "worktree", default=old.get("worktree", "")))),
        "branch": str(branch or ""),
        "implementationBranch": str(branch or ""),
        "touches": raw.get("touches", old.get("touches", [])),
        "taskRefs": refs or old.get("taskRefs", []),
        "progress": progress,
        "updatedAt": _value(raw, "updated_at", "updatedAt", default=_value(history[-1] if history else {}, "at", default=old.get("updatedAt", ""))),
    })
    source = _value(raw, "spec_ref", "task_ref", "source", "ref", default=old.get("sourceUrl"))
    if isinstance(source, str) and source.startswith("specs/"):
        result["sourceUrl"] = ((Path(root) / source.split("#", 1)[0]).resolve() if root else Path(source.split("#", 1)[0]).resolve()).as_uri()
    identity = raw.get("owner")
    if isinstance(identity, dict):
        identity = _value(identity, "agent", "name", "id", "actor", default="")
    result["owner"] = str(identity or (raw.get("agent") if "owner" not in raw else "") or "")
    result["ref"] = source or ""
    refs = re.findall(r"specs/[\w.-]+/tasks\.md#(?:T\d+|wp\d+)(?![\w-])", str(source or ""), re.I)
    result["taskRefs"] = sorted(set(refs))
    result["taskKey"] = refs[0] if len(refs)==1 else ""
    progress = raw.get("shared_progress") or {}
    if all(type(progress.get(k)) is int for k in ("done", "total")):
        result["sharedProgress"] = {k: progress[k] for k in ("done", "total")}
    result["history"] = history
    result["resolution"] = raw.get("resolution")
    return result

def _read_tasks(root, archived):
    rows = {}
    for path in sorted((root / "specs").glob("*/tasks.md")):
        rel = path.relative_to(root).as_posix()
        group = wp = ""
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if re.match(r"^#{1,2}\s", line):
                group = line.lstrip("# ").strip()
                match = re.search(r"\{#(wp\d+)\}|^(WP\d+)\b", group, re.I)
                wp = rel + "#" + match[match.lastindex].lower() if match else ""
            item = re.match(r"^\s*[-*]\s+\[([ xX])\]\s+(?:\*\*)?(T\d+)\b(?:\*\*)?\s*[-:]?\s*(.*)",line,re.I)
            if not item:
                continue
            key = rel + "#" + item[2].upper()
            rows[key] = dict(key=key,id=item[2].upper(),checked=item[1].lower()=="x",
                title=item[3],feature=path.parent.name,group=group,wp=wp,
                sourcePath=rel,sourceUrl=path.resolve().as_uri(),line=number,
                archived=path.parent.name in archived,cardIds=[],packageIds=[])
    return rows

def _task_rows(roots, cards, previous):
    archived = {r.get("feature") for r in previous.get("tasks",[]) if r.get("archived")}
    main, other = (_read_tasks(r,archived) for r in roots)
    rows = {**other, **main}
    for key, row in rows.items():
        row["isolatedOnly"] = key not in main
        row["conflict"] = key in main and key in other and row["checked"] != other[key]["checked"]
        row["difference"] = ""
        if row["isolatedOnly"]:
            row["difference"] = "僅隔離工作樹有此項目"
        elif row["conflict"]:
            row["difference"] = "主工作區已勾選，隔離樹未勾選" if row["checked"] else "主工作區未勾選，隔離樹已勾選"
    for card in cards:
        refs = card.get("taskRefs", [])
        problems = []
        if not refs:
            problems.append("缺少單筆或工作包引用")
        for ref in refs:
            package = "#wp" in ref.lower()
            matches = [r for r in rows.values() if r["wp" if package else "key"].lower()==ref.lower()]
            if not matches:
                problems.append("找不到 " + ref)
            elif all(r["isolatedOnly"] for r in matches):
                problems.append("引用僅在隔離樹 " + ref)
            if card.get("resolution")=="cancelled" or card["status"]=="cancelled":
                continue
            for row in matches:
                if card["id"] not in row["cardIds"]:
                    row["cardIds"].append(card["id"])
                if package:
                    row["packageIds"].append(card["id"])
        card["issue"] = " · ".join(problems)
    by_id = {c["id"]:c for c in cards}
    for row in rows.values():
        active = [by_id[i] for i in row["cardIds"] if by_id[i]["status"] in ("draft","open","in_progress","in_review")]
        if len(active)>1:
            for card in active:
                if "多張活躍卡" not in card["issue"]:
                    card["issue"] += " 多張活躍卡對應 " + row["key"]
    history = [r for r in previous.get("tasks",[]) if r.get("archived") and r.get("sourcePath","").startswith("specs/features/")]
    return sorted(rows.values(),key=lambda r:r["key"]) + history
