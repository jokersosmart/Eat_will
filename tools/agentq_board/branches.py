"""Refresh the AgentQ board's local Git branch snapshot without Git writes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
HEADS = "refs/heads/"
REMOTES = "refs/remotes/"
LABELS = {"main": "主工作區", "isolated": "T-012 工作區"}


def git(repo, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env, text=True, encoding="utf-8", errors="replace",
        capture_output=True, timeout=85, check=True,
    ).stdout


def read_worktrees(repo):
    worktrees = {}
    for block in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = dict(field.partition(" ")[::2] for field in block.split("\0") if field)
        if fields.get("branch") and fields.get("worktree"):
            if "prunable" in fields:
                status = "已失效的登記"
            elif "locked" in fields:
                status = "已鎖定"
            else:
                status = "已登記"
            worktrees.setdefault(fields["branch"], []).append(
                {"path": fields["worktree"], "state": status}
            )
    return worktrees


def scan(item):
    scope, repo = item
    fields = ("refname", "objectname", "committerdate:iso-strict", "subject",
              "upstream:short", "upstream:track,nobracket", "HEAD", "symref")
    try:
        refs = git(repo, "for-each-ref", "--format=" + "%00".join(f"%({f})" for f in fields),
                   HEADS, REMOTES)
    except (OSError, subprocess.SubprocessError):
        return [], {}, False, [f"{LABELS[scope]}的分支資料目前無法讀取。"]
    warnings = []
    try:
        worktrees = read_worktrees(repo)
    except (OSError, subprocess.SubprocessError):
        worktrees = {}
        warnings.append(f"{LABELS[scope]}的工作樹資料目前無法讀取。")
    rows = []
    for line in refs.split("\n"):
        if not line:
            continue
        ref, commit, date, subject, upstream, track, current, symbolic = line.split("\0")
        if symbolic:
            continue
        local = ref.startswith(HEADS)
        name = ref.removeprefix(HEADS if local else REMOTES)
        if track:
            sync = track.replace("ahead ", "超前 ").replace("behind ", "落後 ").replace("gone", "追蹤已失效")
        else:
            sync = "同步" if upstream else ""
        rows.append(dict(name=name, kind="local" if local else "remote", repo=scope,
                         commit=commit, updatedAt=date, subject=subject,
                         upstream=upstream, upstreamStatus=sync, isCurrent=current == "*",
                         worktrees=worktrees.get(ref, []), cardIds=[]))
    try:
        complete = git(repo, "rev-parse", "--is-shallow-repository").strip() == "false"
        tips = sorted({row["commit"] for row in rows})
        lines = git(repo, "rev-list", "--parents", *tips, "--").splitlines() if tips else []
        graph = {tokens[0]: tokens[1:] for line in lines if (tokens := line.split())}
    except (OSError, subprocess.SubprocessError):
        graph, complete = {}, False
        warnings.append(f"{LABELS[scope]}的提交關係目前無法完整讀取。")
    return rows, graph, complete, warnings


def ancestry(tip, graph):
    seen, stack = set(), [tip]
    while stack:
        commit = stack.pop()
        if commit not in seen:
            seen.add(commit)
            stack.extend(graph.get(commit, ()))
    return seen


def attach_branches(data, scanned):
    rows = [row for refs, _, _, _ in scanned for row in refs]
    main = next((row for row in rows if row["repo"] == "main"
                 and row["kind"] == "local" and row["name"] == "main"), None)
    history = scanned[0][1]
    baseline = ancestry(main["commit"], history) if main and scanned[0][2] else set()
    links = {}
    for card in data.get("cards", []):
        for branch in (card.get("branch"), card.get("implementationBranch")):
            if branch:
                links.setdefault(branch, set()).add(card["id"])
    for row in rows:
        _, graph, complete, _ = scanned[0 if row["repo"] == "main" else 1]
        branch = row["name"] if row["kind"] == "local" else row["name"].partition("/")[2]
        row.update(cardIds=sorted(links.get(branch, ())), relation="unknown", ahead=None, behind=None)
        if baseline and complete and row["commit"] in graph:
            commits = ancestry(row["commit"], graph)
            if baseline & commits:
                row.update(relation="shared", ahead=len(commits - baseline), behind=len(baseline - commits))
            else:
                row["relation"] = "orphan"
    data["branches"] = rows
    data["branchesGeneratedAt"] = datetime.now(timezone.utc).isoformat()
    data["branchWarnings"] = [warning for _, _, _, warnings in scanned for warning in warnings]


def render(data, template, progress):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    if template.count("__AGENTQ_DASHBOARD_DATA__") != 1:
        raise ValueError("Dashboard template must contain exactly one data marker.")
    page = template.replace("__AGENTQ_DASHBOARD_DATA__", payload)
    if progress:
        page = re.sub(r"<main\b[^>]*>", lambda match: match[0] + "\n" + progress, page, count=1)
    return page
