"""Read-only Git DAG topology, worktree status, and card impact preview (018 T001).

Standard library only; invokes ``git`` strictly in read-only mode (``GIT_OPTIONAL_LOCKS=0``,
``GIT_TERMINAL_PROMPT=0``, ``GIT_LITERAL_PATHSPECS=1``, hooks disabled, ``core.quotepath=false``,
no mutations to refs, index, or worktrees).
"""

from __future__ import annotations

from itertools import zip_longest
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from tools.agentq.models import globs_overlap, normalize_posix_path, path_matches_glob

UNKNOWN = "未知"
_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"
_CARD_ID_RE = re.compile(r"\b([A-Z]+-\d{3}-\d{2})\b")
_REF_SAFE_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MAX_DIFF_BYTES = 65536
_HIGH_RISK_PREFIXES = ("mfmt/",)
_HIGH_RISK_AGENTQ_FILES = (
    "tools/agentq/cli.py",
    "tools/agentq/engine.py",
    "tools/agentq/git_ops.py",
    "tools/agentq/hooks.py",
    "tools/agentq/models.py",
    "tools/agentq/store.py",
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class GitReadOnlyError(RuntimeError):
    """Raised when a read-only git inspection fails or times out."""


def validate_git_ref(ref: str) -> str:
    """Validate a Git ref or SHA against flag injection and malformed syntax."""
    raw = str(ref or "")
    if not raw or raw != raw.strip():
        raise ValueError(f"Invalid git ref: {ref!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError(f"Control character in git ref: {ref!r}")
    if raw.startswith("-") or raw.startswith("/") or raw.endswith("/") or raw.endswith(".lock"):
        raise ValueError(f"Unsafe git ref: {ref!r}")
    if ".." in raw or "//" in raw or "@{" in raw:
        raise ValueError(f"Unsafe git ref: {ref!r}")
    if not _REF_SAFE_RE.match(raw):
        raise ValueError(f"Unsupported characters in git ref: {ref!r}")
    return raw


def validate_repo_path(rel_path: str) -> str:
    """Validate a repo-relative POSIX path against traversal, flags, and Git magic pathspecs."""
    raw = str(rel_path or "")
    if not raw or raw != raw.strip():
        raise ValueError(f"Invalid repository path: {rel_path!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError(f"Control character in repository path: {rel_path!r}")
    if raw.startswith(("-", "/", "\\", ":")):
        raise ValueError(f"Unsafe repository path prefix: {rel_path!r}")
    if _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(f"Absolute Windows path rejected: {rel_path!r}")
    norm = normalize_posix_path(raw)
    if not norm or norm == "." or norm.startswith(("../", "/")) or "/../" in norm or norm == "..":
        raise ValueError(f"Path escapes repository root: {rel_path!r}")
    return norm


def run_git_readonly_bytes(repo: Path, *args: str, timeout: int = 30) -> bytes:
    """Execute a read-only git command and return raw stdout bytes."""
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LITERAL_PATHSPECS": "1",
        "LC_ALL": "C.UTF-8",
    }
    cmd = [
        "git",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.quotepath=false",
        "-c",
        "gc.auto=0",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitReadOnlyError(f"git {' '.join(args[:3])} failed: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitReadOnlyError(err or f"git exited {proc.returncode}")
    return proc.stdout


def run_git_readonly(repo: Path, *args: str, timeout: int = 30) -> str:
    """Execute a read-only git command and decode stdout as UTF-8."""
    return run_git_readonly_bytes(repo, *args, timeout=timeout).decode("utf-8", errors="replace")


def _resolve_optional_ref(repo: Path, candidates: list[str]) -> tuple[str | None, str | None]:
    for cand in candidates:
        safe = validate_git_ref(cand)
        try:
            sha = run_git_readonly(repo, "rev-parse", "--verify", f"{safe}^{{commit}}").strip()
        except GitReadOnlyError:
            continue
        if sha:
            return safe, sha
    return None, None


def resolve_governance_ref(
    repo: Path,
    governance_ref: str = "governance",
    remote: str = "origin",
) -> tuple[str | None, str | None]:
    """Resolve governance ref using consistent remote-first precedence across modules."""
    safe_gov = validate_git_ref(governance_ref)
    safe_remote = validate_git_ref(remote)
    candidates = [
        f"refs/remotes/{safe_remote}/{safe_gov}",
        f"refs/heads/{safe_gov}",
        safe_gov,
    ]
    if safe_gov.startswith(("refs/heads/", "refs/remotes/", "refs/tags/")):
        candidates = [safe_gov]
    return _resolve_optional_ref(Path(repo), candidates)


def _list_refs(repo: Path) -> list[dict[str, str]]:
    out = run_git_readonly(
        repo,
        "for-each-ref",
        f"--format=%(refname){_FIELD_SEP}%(objectname){_FIELD_SEP}%(symref)",
        "refs/heads",
        "refs/remotes",
        "refs/tags",
    )
    refs: list[dict[str, str]] = []
    for line in out.splitlines():
        if not line:
            continue
        parts = line.split(_FIELD_SEP)
        if len(parts) != 3:
            continue
        refname, sha, symref = parts
        if symref or refname.endswith("/HEAD"):
            continue
        refs.append({"refname": refname, "sha": sha})
    return refs


def _is_governance_ref(refname: str, governance_ref: str, remote: str = "origin") -> bool:
    """Match exact governance ref (including nested paths like ``team/governance``)."""
    safe_gov = governance_ref.strip("/")
    if safe_gov.startswith(("refs/heads/", "refs/remotes/", "refs/tags/")):
        return refname == safe_gov
    return (
        refname == f"refs/heads/{safe_gov}"
        or refname == f"refs/remotes/{remote}/{safe_gov}"
        or refname == f"refs/tags/{safe_gov}"
    )


def _rev_list_counts(repo: Path, base_ref: str, target_ref: str) -> tuple[int | None, int | None]:
    try:
        out = run_git_readonly(
            repo,
            "rev-list",
            "--left-right",
            "--count",
            f"{validate_git_ref(base_ref)}...{validate_git_ref(target_ref)}",
        ).strip()
        left_s, right_s = out.split()
        return int(right_s), int(left_s)  # (ahead, behind)
    except (GitReadOnlyError, ValueError):
        return None, None


def _assign_lanes(nodes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Assign deterministic row/lane coordinates and build parent edges."""
    by_sha: dict[str, dict[str, Any]] = {}
    lanes: list[str | None] = []
    max_lane = 0
    for row, node in enumerate(nodes):
        sha = node["sha"]
        if sha in lanes:
            lane = lanes.index(sha)
            for idx, existing in enumerate(lanes):
                if idx != lane and existing == sha:
                    lanes[idx] = None
        elif None in lanes:
            lane = lanes.index(None)
        else:
            lane = len(lanes)
            lanes.append(None)

        node["row"] = row
        node["lane"] = lane
        by_sha[sha] = node
        if lane > max_lane:
            max_lane = lane

        parents: list[str] = node["parents"]
        if parents:
            first = parents[0]
            if first not in lanes:
                lanes[lane] = first
            else:
                lanes[lane] = None
            for extra in parents[1:]:
                if extra not in lanes:
                    if None in lanes:
                        slot = lanes.index(None)
                        lanes[slot] = extra
                        if slot > max_lane:
                            max_lane = slot
                    else:
                        lanes.append(extra)
                        if len(lanes) - 1 > max_lane:
                            max_lane = len(lanes) - 1
        else:
            lanes[lane] = None

    edges: list[dict[str, Any]] = []
    for node in nodes:
        for idx, parent_sha in enumerate(node["parents"]):
            parent = by_sha.get(parent_sha)
            if parent is None:
                continue
            edges.append(
                {
                    "from_sha": node["sha"],
                    "to_sha": parent_sha,
                    "from_row": node["row"],
                    "from_lane": node["lane"],
                    "to_row": parent["row"],
                    "to_lane": parent["lane"],
                    "kind": "first-parent" if idx == 0 else "merge-parent",
                }
            )
    return nodes, edges, max_lane + 1 if nodes else 0


def _matches_search(node: dict[str, Any], needle: str, extra_tokens: list[str]) -> bool:
    haystack = " ".join(
        [
            node["sha"],
            node["short_sha"],
            node["subject"],
            node["author"],
            *node["local_refs"],
            *node["remote_refs"],
            *node["tags"],
            *extra_tokens,
        ]
    ).casefold()
    return needle in haystack


def _try_validate_ref(refname: str) -> str | None:
    try:
        return validate_git_ref(refname)
    except ValueError:
        return None


def build_commit_graph(
    repo: Path,
    *,
    scope: str = "main",
    main_ref: str = "main",
    governance_ref: str = "governance",
    remote: str = "origin",
    limit: int = 200,
    search: str | None = None,
    card_ids_by_sha: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Build a read-only, SHA-deduplicated commit DAG with lane coordinates."""
    if scope not in ("main", "governance"):
        raise ValueError(f"Unsupported graph scope: {scope!r}")
    repo = Path(repo)
    safe_main = validate_git_ref(main_ref)
    safe_gov = validate_git_ref(governance_ref)
    safe_remote = validate_git_ref(remote)
    bounded_limit = max(1, min(int(limit), 1000))

    all_refs = _list_refs(repo)
    head_sha: str | None = None
    try:
        head_sha = run_git_readonly(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except GitReadOnlyError:
        head_sha = None

    local_by_sha: dict[str, list[str]] = {}
    remote_by_sha: dict[str, list[str]] = {}
    tags_by_sha: dict[str, list[str]] = {}
    target_refs: list[str] = []
    source_ref: str | None = None

    if scope == "main":
        main_resolved_ref, _ = _resolve_optional_ref(
            repo,
            [safe_main, f"refs/heads/{safe_main}", f"refs/remotes/{safe_remote}/{safe_main}"],
        )
        source_ref = main_resolved_ref
        for entry in all_refs:
            refname, sha = entry["refname"], entry["sha"]
            if _is_governance_ref(refname, safe_gov, safe_remote):
                continue
            safe_entry = _try_validate_ref(refname)
            if refname.startswith("refs/heads/"):
                local_by_sha.setdefault(sha, []).append(refname[len("refs/heads/") :])
                if safe_entry:
                    target_refs.append(safe_entry)
            elif refname.startswith("refs/remotes/"):
                remote_by_sha.setdefault(sha, []).append(refname[len("refs/remotes/") :])
                if safe_entry:
                    target_refs.append(safe_entry)
            elif refname.startswith("refs/tags/"):
                tags_by_sha.setdefault(sha, []).append(refname[len("refs/tags/") :])
                if safe_entry:
                    target_refs.append(safe_entry)
        if not target_refs and head_sha:
            target_refs.append(head_sha)
    else:
        main_resolved_ref = None
        gov_full_ref, gov_sha = resolve_governance_ref(repo, safe_gov, safe_remote)
        source_ref = gov_full_ref
        if gov_full_ref and gov_sha:
            target_refs.append(gov_full_ref)
        for entry in all_refs:
            refname, sha = entry["refname"], entry["sha"]
            if not _is_governance_ref(refname, safe_gov, safe_remote):
                continue
            safe_entry = _try_validate_ref(refname)
            if safe_entry and safe_entry not in target_refs:
                target_refs.append(safe_entry)
            if refname.startswith("refs/heads/"):
                label = refname[len("refs/heads/") :]
                if label not in local_by_sha.get(sha, []):
                    local_by_sha.setdefault(sha, []).append(label)
            elif refname.startswith("refs/remotes/"):
                label = refname[len("refs/remotes/") :]
                if label not in remote_by_sha.get(sha, []):
                    remote_by_sha.setdefault(sha, []).append(label)
            elif refname.startswith("refs/tags/"):
                label = refname[len("refs/tags/") :]
                if label not in tags_by_sha.get(sha, []):
                    tags_by_sha.setdefault(sha, []).append(label)

    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    truncated = False
    if target_refs:
        unique_targets = list(dict.fromkeys(target_refs))
        fmt = f"%H{_FIELD_SEP}%P{_FIELD_SEP}%an{_FIELD_SEP}%aI{_FIELD_SEP}%s{_RECORD_SEP}"
        raw = run_git_readonly(
            repo,
            "log",
            "--topo-order",
            "--no-color",
            "-n",
            str(bounded_limit + 1),
            f"--format={fmt}",
            *unique_targets,
            "--",
        )
        records = [rec.strip("\r\n") for rec in raw.split(_RECORD_SEP) if rec.strip("\r\n")]
        if len(records) > bounded_limit:
            truncated = True
            records = records[:bounded_limit]
        for rec in records:
            parts = rec.split(_FIELD_SEP, 4)
            if len(parts) != 5:
                continue
            sha, parents_s, author, authored_at, subject = parts
            if sha in seen:
                continue
            seen.add(sha)
            local_refs = sorted(local_by_sha.get(sha, []))
            remote_refs = sorted(remote_by_sha.get(sha, []))
            tags = sorted(tags_by_sha.get(sha, []))
            ahead: int | None = None
            behind: int | None = None
            if scope == "main" and main_resolved_ref:
                if safe_main in local_refs:
                    ahead, behind = 0, 0
                elif local_refs:
                    safe_l = _try_validate_ref(f"refs/heads/{local_refs[0]}")
                    if safe_l:
                        ahead, behind = _rev_list_counts(repo, main_resolved_ref, safe_l)
                elif remote_refs:
                    safe_r = _try_validate_ref(f"refs/remotes/{remote_refs[0]}")
                    if safe_r:
                        ahead, behind = _rev_list_counts(repo, main_resolved_ref, safe_r)
            nodes.append(
                {
                    "sha": sha,
                    "short_sha": sha[:7],
                    "parents": [p for p in parents_s.split() if p],
                    "author": author or UNKNOWN,
                    "authored_at": authored_at or UNKNOWN,
                    "subject": subject,
                    "local_refs": local_refs,
                    "remote_refs": remote_refs,
                    "tags": tags,
                    "is_head": scope == "main" and head_sha == sha,
                    "ahead": ahead,
                    "behind": behind,
                }
            )

    total_nodes = len(nodes)
    nodes, edges, lane_count = _assign_lanes(nodes)

    needle = str(search or "").strip().casefold()
    if needle:
        filtered_nodes = [
            n
            for n in nodes
            if _matches_search(n, needle, (card_ids_by_sha or {}).get(n["sha"], []))
        ]
        filtered_shas = {n["sha"] for n in filtered_nodes}
        lane_ids = sorted({n["lane"] for n in filtered_nodes})
        lane_map = {old: idx for idx, old in enumerate(lane_ids)}
        row_map: dict[str, int] = {}
        for new_row, node in enumerate(filtered_nodes):
            node["row"] = new_row
            node["lane"] = lane_map[node["lane"]]
            row_map[node["sha"]] = new_row
        filtered_edges = [
            {
                **e,
                "from_row": row_map[e["from_sha"]],
                "to_row": row_map[e["to_sha"]],
                "from_lane": lane_map[e["from_lane"]],
                "to_lane": lane_map[e["to_lane"]],
            }
            for e in edges
            if e["from_sha"] in filtered_shas and e["to_sha"] in filtered_shas
        ]
        nodes = filtered_nodes
        edges = filtered_edges
        lane_count = len(lane_ids)

    return {
        "scope": scope,
        "main_ref": safe_main,
        "governance_ref": safe_gov,
        "source_ref": source_ref or UNKNOWN,
        "head_sha": head_sha if scope == "main" else None,
        "node_count": len(nodes),
        "total_nodes": total_nodes,
        "lane_count": lane_count,
        "truncated": truncated,
        "nodes": nodes,
        "edges": edges,
    }


def _extract_card_id(branch: str | None) -> str:
    if not branch:
        return UNKNOWN
    match = _CARD_ID_RE.search(branch)
    return match.group(1) if match else UNKNOWN


def _extract_session(card: dict[str, Any], session_override: str | None = None) -> str:
    if session_override is not None:
        text = str(session_override).strip()
        return text if text else UNKNOWN
    for key in ("session", "session_id"):
        val = card.get(key)
        text = str(val).strip() if val is not None else ""
        if text:
            return text
    return UNKNOWN


def list_worktree_dirty_status(repo: Path) -> list[dict[str, Any]]:
    """List uncommitted changes per worktree without modifying state or guessing authors."""
    repo = Path(repo)
    raw = run_git_readonly(repo, "worktree", "list", "--porcelain")
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def _flush() -> None:
        if not current.get("path"):
            return
        wt_path = Path(current["path"])
        branch = current.get("branch")
        dirty_files: list[dict[str, str]] = []
        status_error: str | None = None
        if wt_path.exists():
            try:
                status_raw = run_git_readonly_bytes(
                    wt_path,
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                )
                tokens = status_raw.split(b"\x00")
                idx = 0
                while idx < len(tokens):
                    tok = tokens[idx]
                    idx += 1
                    if not tok:
                        continue
                    line = tok.decode("utf-8", errors="replace")
                    if len(line) < 4:
                        continue
                    code = line[:2].strip() or "?"
                    path_s = line[3:]
                    orig_path: str | None = None
                    if code.startswith(("R", "C")) and idx < len(tokens) and tokens[idx]:
                        orig_path = normalize_posix_path(tokens[idx].decode("utf-8", errors="replace"))
                        idx += 1
                    item: dict[str, str] = {"status": code, "path": normalize_posix_path(path_s)}
                    if orig_path:
                        item["orig_path"] = orig_path
                    dirty_files.append(item)
            except GitReadOnlyError as exc:
                status_error = str(exc)
        else:
            status_error = "worktree path missing"
        entries.append(
            {
                "path": str(wt_path),
                "head": current.get("head") or UNKNOWN,
                "branch": branch or UNKNOWN,
                "card_id": _extract_card_id(branch),
                "author": UNKNOWN,
                "dirty_count": len(dirty_files),
                "dirty_files": dirty_files,
                "status_error": status_error,
            }
        )

    for line in raw.splitlines():
        if not line.strip():
            _flush()
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :]
        elif line.startswith("branch "):
            full_b = line[len("branch ") :]
            current["branch"] = full_b.removeprefix("refs/heads/")
        elif line == "detached":
            current["branch"] = None
    _flush()
    return entries


def _unquote_git_path(token: str) -> str:
    """Decode Git C-style double-quoted octal UTF-8 paths when present."""
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        inner = token[1:-1]
        buf = bytearray()
        idx = 0
        escapes = {"n": 10, "r": 13, "t": 9, "\\": 92, '"': 34, "a": 7, "b": 8, "f": 12, "v": 11}
        while idx < len(inner):
            ch = inner[idx]
            if ch == "\\" and idx + 1 < len(inner):
                nxt = inner[idx + 1]
                if nxt in "01234567" and idx + 3 < len(inner) and all(c in "01234567" for c in inner[idx + 1 : idx + 4]):
                    buf.append(int(inner[idx + 1 : idx + 4], 8))
                    idx += 4
                    continue
                if nxt in escapes:
                    buf.append(escapes[nxt])
                    idx += 2
                    continue
            buf.extend(ch.encode("utf-8"))
            idx += 1
        return buf.decode("utf-8", errors="replace")
    return token


def _parse_diff_git_header(line: str) -> str | None:
    """Extract repo-relative path from ``diff --git`` only when unambiguous.

    Returns ``None`` when ``a/`` and ``b/`` differ unquoted or mix quoting so the
    authoritative ``+++ b/...`` / ``--- a/...`` hunk headers supply the exact path.
    """
    rest = line[len("diff --git ") :]
    if rest.startswith('"'):
        idx = 1
        while idx < len(rest):
            if rest[idx] == "\\":
                idx += 2
                continue
            if rest[idx] == '"':
                break
            idx += 1
        second = rest[idx + 1 :].lstrip()
        if second.startswith('"'):
            path_tok = _unquote_git_path(second)
            return normalize_posix_path(path_tok[2:] if path_tok.startswith("b/") else path_tok)
        return None
    if rest.startswith("a/"):
        body = rest[2:]
        if len(body) >= 3 and len(body) % 2 == 1:
            half = (len(body) - 3) // 2
            if body[half : half + 3] == " b/" and body[:half] == body[half + 3 :]:
                return normalize_posix_path(body[:half])
    return None


def _parse_diff_with_truncation(
    diff_text: str,
    *,
    max_rows_per_file: int = 400,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Parse ``git diff -U3`` into side-by-side rows and track truncated files."""
    files: dict[str, list[dict[str, Any]]] = {}
    truncated_files: set[str] = set()
    current_path: str | None = None
    left_no = 0
    right_no = 0
    in_hunk = False
    pending_del: list[tuple[int, str]] = []
    pending_add: list[tuple[int, str]] = []

    def _emit_row(row: dict[str, Any]) -> None:
        if current_path is None:
            return
        rows = files.setdefault(current_path, [])
        if len(rows) < max_rows_per_file:
            rows.append(row)
        else:
            truncated_files.add(current_path)

    def _flush_pending() -> None:
        if not pending_del and not pending_add:
            return
        for d_item, a_item in zip_longest(pending_del, pending_add):
            if d_item is not None and a_item is not None:
                _emit_row(
                    {
                        "kind": "replace",
                        "left_line": d_item[0],
                        "left_text": d_item[1],
                        "right_line": a_item[0],
                        "right_text": a_item[1],
                    }
                )
            elif d_item is not None:
                _emit_row(
                    {
                        "kind": "delete",
                        "left_line": d_item[0],
                        "left_text": d_item[1],
                        "right_line": None,
                        "right_text": "",
                    }
                )
            elif a_item is not None:
                _emit_row(
                    {
                        "kind": "insert",
                        "left_line": None,
                        "left_text": "",
                        "right_line": a_item[0],
                        "right_text": a_item[1],
                    }
                )
        pending_del.clear()
        pending_add.clear()

    for raw_line in diff_text.split("\n"):
        line = raw_line.rstrip("\r")
        if line.startswith("diff --git "):
            _flush_pending()
            in_hunk = False
            current_path = _parse_diff_git_header(line)
            if current_path is not None:
                files.setdefault(current_path, [])
            continue
        if not in_hunk and line.startswith("--- ") and current_path is None:
            tok = _unquote_git_path(line[4:].strip())
            if tok != "/dev/null":
                pending_old = normalize_posix_path(tok[2:] if tok.startswith("a/") else tok)
                files.setdefault(pending_old, [])
                current_path = pending_old
            continue
        if not in_hunk and line.startswith("+++ "):
            tok = _unquote_git_path(line[4:].strip())
            if tok != "/dev/null":
                new_path = normalize_posix_path(tok[2:] if tok.startswith("b/") else tok)
                if current_path is not None and current_path != new_path:
                    files.pop(current_path, None)
                current_path = new_path
                files.setdefault(current_path, [])
            continue
        if line.startswith("@@ "):
            _flush_pending()
            match = _HUNK_RE.match(line)
            if match:
                left_no = int(match.group(1))
                right_no = int(match.group(3))
                in_hunk = True
            continue
        if not in_hunk or current_path is None:
            continue
        if line.startswith("\\ "):
            continue
        if line.startswith("-"):
            pending_del.append((left_no, line[1:]))
            left_no += 1
        elif line.startswith("+"):
            pending_add.append((right_no, line[1:]))
            right_no += 1
        elif line.startswith(" "):
            _flush_pending()
            text = line[1:]
            _emit_row(
                {
                    "kind": "equal",
                    "left_line": left_no,
                    "left_text": text,
                    "right_line": right_no,
                    "right_text": text,
                }
            )
            left_no += 1
            right_no += 1
    _flush_pending()
    return files, sorted(truncated_files)


def parse_unified_diff_side_by_side(
    diff_text: str,
    *,
    max_rows_per_file: int = 400,
) -> dict[str, list[dict[str, Any]]]:
    """Convert ``git diff -U3`` output into structured left/right side-by-side rows."""
    files, _ = _parse_diff_with_truncation(diff_text, max_rows_per_file=max_rows_per_file)
    return files


def get_side_by_side_diff(
    repo: Path,
    *,
    base_ref: str,
    head_ref: str,
    rel_path: str | None = None,
    max_rows_per_file: int = 400,
) -> dict[str, Any]:
    """Compute validated read-only side-by-side diff rows between two refs."""
    safe_base = validate_git_ref(base_ref)
    safe_head = validate_git_ref(head_ref)
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "-U3", f"{safe_base}..{safe_head}", "--"]
    safe_path: str | None = None
    if rel_path is not None and rel_path != "":
        safe_path = validate_repo_path(rel_path)
        args.append(safe_path)
    diff_text = run_git_readonly(Path(repo), *args)
    by_file, truncated_files = _parse_diff_with_truncation(diff_text, max_rows_per_file=max_rows_per_file)
    if safe_path is not None:
        return {
            "base": safe_base,
            "head": safe_head,
            "path": safe_path,
            "rows": by_file.get(safe_path, []),
            "truncated": safe_path in truncated_files,
        }
    return {"base": safe_base, "head": safe_head, "files": by_file, "truncated_files": truncated_files}


def _classify_risk(touches: list[str], changed_files: list[str]) -> tuple[str, str]:
    candidates = [normalize_posix_path(p) for p in (*touches, *changed_files) if p]
    for pat in candidates:
        if pat.startswith(_HIGH_RISK_PREFIXES) or pat in _HIGH_RISK_AGENTQ_FILES:
            return "high", "觸及核心轉換流程或治理規則檔案"
        if "*" in pat or "?" in pat:
            if any(globs_overlap(pat, target) for target in _HIGH_RISK_AGENTQ_FILES) or globs_overlap(pat, "mfmt/**"):
                return "high", "申報範圍可能覆蓋核心轉換流程或治理規則檔案"
    if any(p.startswith(("tools/", "tests/")) for p in candidates):
        return "medium", "觸及工具模組或測試"
    return "low", "僅涉及文件或規格"


def resolve_card_merge_base(
    repo: Path,
    branch_name: str,
    *,
    main_ref: str = "main",
    remote: str = "origin",
) -> tuple[str | None, str | None, str | None]:
    """Return ``(main_resolved, branch_resolved, branch_sha)`` using local-first branch lookup."""
    safe_main = validate_git_ref(main_ref)
    safe_remote = validate_git_ref(remote)
    main_resolved, _ = _resolve_optional_ref(
        repo,
        [safe_main, f"refs/heads/{safe_main}", f"refs/remotes/{safe_remote}/{safe_main}"],
    )
    if not branch_name:
        return main_resolved, None, None
    try:
        safe_branch = validate_git_ref(branch_name)
    except ValueError:
        return main_resolved, None, None
    branch_resolved, branch_sha = _resolve_optional_ref(
        repo,
        [f"refs/heads/{safe_branch}", f"refs/remotes/{safe_remote}/{safe_branch}", safe_branch],
    )
    return main_resolved, branch_resolved, branch_sha


def compute_merge_base_sha(
    repo: Path,
    main_resolved: str | None,
    branch_resolved: str | None,
) -> str | None:
    if not main_resolved or not branch_resolved:
        return None
    try:
        sha = run_git_readonly(repo, "merge-base", main_resolved, branch_resolved).strip()
        return sha or None
    except GitReadOnlyError:
        return None


def reconcile_card_and_node(
    card: dict[str, Any],
    node: dict[str, Any] | None = None,
    *,
    worktree: str | None = None,
    compare_base: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """Return consistent identifiers linking a governance card and a Git graph node."""

    def _known(value: Any) -> str:
        text = str(value).strip() if value is not None else ""
        return text if text else UNKNOWN

    return {
        "card_id": _known(card.get("id")),
        "owner": _known(card.get("owner")),
        "session": _extract_session(card, session),
        "worktree": _known(worktree if worktree is not None else card.get("worktree")),
        "compare_base": _known(compare_base),
        "branch": _known(card.get("branch")),
        "status": _known(card.get("status")),
        "sha": _known(node.get("sha") if isinstance(node, dict) else None),
    }


def _cap_diff_text(diff_text: str) -> tuple[str, bool]:
    encoded = diff_text.encode("utf-8", errors="replace")
    if len(encoded) <= _MAX_DIFF_BYTES:
        return diff_text, False
    return encoded[:_MAX_DIFF_BYTES].decode("utf-8", errors="replace"), True


def build_card_preview(
    repo: Path,
    card: dict[str, Any],
    *,
    main_ref: str = "main",
    remote: str = "origin",
    governance_sha: str | None = None,
    worktrees: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build expected impact (draft) or committed diff/integration preview (non-draft)."""
    repo = Path(repo)
    card_id = str(card.get("id") or UNKNOWN)
    status = str(card.get("status") or UNKNOWN)
    touches = [str(p) for p in (card.get("touches") or [])]
    depends_on = [str(d) for d in (card.get("depends_on") or [])]
    branch_name = str(card.get("branch")).strip() if card.get("branch") else ""
    session_val = _extract_session(card)

    matched_wt: str | None = None
    if worktrees and branch_name:
        for wt in worktrees:
            if wt.get("branch") == branch_name:
                matched_wt = str(wt.get("path") or "")
                break

    if status == "draft":
        risk_level, risk_reason = _classify_risk(touches, [])
        return {
            "id": card_id,
            "title": str(card.get("title") or UNKNOWN),
            "status": status,
            "mode": "expected",
            "owner": str(card.get("owner") or UNKNOWN),
            "session": session_val,
            "worktree": matched_wt or UNKNOWN,
            "branch": branch_name or UNKNOWN,
            "branch_sha": UNKNOWN,
            "compare_base": "未量測",
            "governance_sha": governance_sha or UNKNOWN,
            "actual_diff": None,
            "actual_diff_truncated": False,
            "changed_files": [],
            "out_of_scope_files": [],
            "side_by_side_diffs": {},
            "truncated_files": [],
            "measured": False,
            "risk_level": risk_level,
            "risk_reason": risk_reason,
            "expected_impact": {
                "touches": touches,
                "depends_on": depends_on,
                "accept": str(card.get("accept") or UNKNOWN),
                "post_approve_state": "open",
                "summary": str(card.get("summary") or ""),
            },
            "main_integration_impact": {
                "main_ahead": None,
                "branch_ahead": None,
                "overlapping_files": [],
            },
            "evidence": {
                "git_facts": [f"治理快照：{governance_sha or UNKNOWN}"],
                "measured": [],
                "unknown": ["草稿尚未實作；預期變更、差異與驗收結果皆未量測"],
            },
        }

    main_resolved, branch_resolved, branch_sha = resolve_card_merge_base(
        repo, branch_name, main_ref=main_ref, remote=remote
    )
    compare_base = compute_merge_base_sha(repo, main_resolved, branch_resolved)

    if not branch_resolved or not branch_sha or not main_resolved or not compare_base:
        risk_level, risk_reason = _classify_risk(touches, [])
        unknown_notes: list[str] = []
        if not branch_resolved:
            unknown_notes.append(f"找不到卡片分支 ref：{branch_name or UNKNOWN}")
        if not main_resolved:
            unknown_notes.append(f"找不到主線 ref：{main_ref}")
        if branch_resolved and main_resolved and not compare_base:
            unknown_notes.append(f"找不到共同祖先 merge-base（可能為無共同歷史分支）：{branch_name}")
        return {
            "id": card_id,
            "title": str(card.get("title") or UNKNOWN),
            "status": status,
            "mode": "review" if status == "in_review" else "active",
            "owner": str(card.get("owner") or UNKNOWN),
            "session": session_val,
            "worktree": matched_wt or UNKNOWN,
            "branch": branch_name or UNKNOWN,
            "branch_sha": branch_sha or UNKNOWN,
            "compare_base": UNKNOWN,
            "governance_sha": governance_sha or UNKNOWN,
            "actual_diff": None,
            "actual_diff_truncated": False,
            "changed_files": [],
            "out_of_scope_files": [],
            "side_by_side_diffs": {},
            "truncated_files": [],
            "measured": False,
            "risk_level": risk_level,
            "risk_reason": risk_reason,
            "expected_impact": {
                "touches": touches,
                "depends_on": depends_on,
                "accept": str(card.get("accept") or UNKNOWN),
            },
            "main_integration_impact": {
                "main_ahead": None,
                "branch_ahead": None,
                "overlapping_files": [],
            },
            "evidence": {
                "git_facts": [f"治理快照：{governance_sha or UNKNOWN}"],
                "measured": [],
                "unknown": unknown_notes,
            },
        }

    changed_raw = run_git_readonly_bytes(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", f"{compare_base}..{branch_resolved}"
    )
    changed_files = [
        normalize_posix_path(tok.decode("utf-8", errors="replace"))
        for tok in changed_raw.split(b"\x00")
        if tok
    ]
    out_of_scope = [
        path for path in changed_files if not any(path_matches_glob(path, pat) for pat in touches)
    ]
    diff_text = run_git_readonly(
        repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "-U3", f"{compare_base}..{branch_resolved}"
    )
    side_by_side, truncated_files = _parse_diff_with_truncation(diff_text)
    capped_diff, diff_truncated = _cap_diff_text(diff_text)

    main_files_raw = run_git_readonly_bytes(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", f"{compare_base}..{main_resolved}"
    )
    main_files = {
        normalize_posix_path(tok.decode("utf-8", errors="replace"))
        for tok in main_files_raw.split(b"\x00")
        if tok
    }
    overlapping = sorted(set(changed_files) & main_files)
    branch_ahead, main_ahead = _rev_list_counts(repo, main_resolved, branch_resolved)
    risk_level, risk_reason = _classify_risk(touches, changed_files)

    git_facts = [
        f"治理快照：{governance_sha or UNKNOWN}",
        f"比較基準 merge-base：{compare_base}",
        f"分支 SHA：{branch_sha}",
        f"變更檔數：{len(changed_files)}（超界：{len(out_of_scope)}）",
    ]
    unknown_list = ["執行耗時、UI 截圖與雙審簽核需另由測試／審查證據補充"]
    if worktrees is not None and matched_wt is None:
        unknown_list.append("未找到綁定此分支的本機工作樹")
    elif worktrees is None:
        unknown_list.append("未提供本機工作樹清單")

    return {
        "id": card_id,
        "title": str(card.get("title") or UNKNOWN),
        "status": status,
        "mode": "review" if status == "in_review" else "active",
        "owner": str(card.get("owner") or UNKNOWN),
        "session": session_val,
        "worktree": matched_wt or UNKNOWN,
        "branch": branch_name,
        "branch_sha": branch_sha,
        "compare_base": compare_base,
        "governance_sha": governance_sha or UNKNOWN,
        "actual_diff": capped_diff,
        "actual_diff_truncated": diff_truncated,
        "changed_files": changed_files,
        "out_of_scope_files": out_of_scope,
        "side_by_side_diffs": side_by_side,
        "truncated_files": truncated_files,
        "measured": False,
        "risk_level": risk_level,
        "risk_reason": risk_reason,
        "expected_impact": {
            "touches": touches,
            "depends_on": depends_on,
            "accept": str(card.get("accept") or UNKNOWN),
        },
        "main_integration_impact": {
            "main_ahead": main_ahead,
            "branch_ahead": branch_ahead,
            "overlapping_files": overlapping,
        },
        "evidence": {
            "git_facts": git_facts,
            "measured": [],
            "unknown": unknown_list,
        },
    }
