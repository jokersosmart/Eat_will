"""Data structures, constants, and validation helpers for agentq (stdlib only)."""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import posixpath
import re
from typing import Any


VALID_STATUSES = ("draft", "open", "in_progress", "in_review", "done")
VALID_DISPATCH = ("bounty", "assigned")
VALID_RESOLUTIONS = (None, "closed", "cancelled")

MAX_IN_PROGRESS = 100
MAX_IN_REVIEW_FOR_CODING = 3
NOT_STARTED_MINUTES = 30
STALE_HOURS = 2
ASSIGNED_TIMEOUT_HOURS = 4

REQUIRED_APPROVE_FIELDS = ("id", "title", "touches", "accept", "bounty")


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def now_utc(now_override: str | None = None) -> datetime:
    if now_override:
        parsed = parse_utc(now_override)
        if parsed is None:
            raise ValueError(f"Invalid --now timestamp: {now_override!r}")
        return parsed
    return datetime.now(timezone.utc).replace(microsecond=0)


def normalize_posix_path(path: str) -> str:
    cleaned = str(path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    # Preserve trailing /** or /* patterns cleanly
    return posixpath.normpath(cleaned) if not cleaned.endswith("/**") else cleaned


def _glob_parts(pattern: str) -> list[str]:
    return [p for p in normalize_posix_path(pattern).split("/") if p]


def path_matches_glob(path: str, pattern: str) -> bool:
    norm_path = normalize_posix_path(path)
    norm_pat = normalize_posix_path(pattern)
    if not norm_path or not norm_pat:
        return False
    if norm_pat == "**":
        return True
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if fnmatch.fnmatchcase(norm_path, norm_pat):
        return True
    if "/" not in norm_pat and fnmatch.fnmatchcase(norm_path.rsplit("/", 1)[-1], norm_pat):
        return True
    return False


def globs_overlap(pat_a: str, pat_b: str) -> bool:
    a = normalize_posix_path(pat_a)
    b = normalize_posix_path(pat_b)
    if not a or not b:
        return False
    if a == b or a == "**" or b == "**":
        return True
    if path_matches_glob(a, b) or path_matches_glob(b, a):
        return True
    a_prefix = a[:-3].rstrip("/") if a.endswith("/**") else a.split("*", 1)[0].rstrip("/")
    b_prefix = b[:-3].rstrip("/") if b.endswith("/**") else b.split("*", 1)[0].rstrip("/")
    if a.endswith("/**") and b_prefix and (b_prefix == a_prefix or b_prefix.startswith(a_prefix + "/")):
        return True
    if b.endswith("/**") and a_prefix and (a_prefix == b_prefix or a_prefix.startswith(b_prefix + "/")):
        return True
    return False


def touches_overlap(touches_a: list[str], touches_b: list[str]) -> bool:
    return any(globs_overlap(a, b) for a in touches_a for b in touches_b)


def slugify_branch_part(text: str, max_len: int = 28) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (slug[:max_len].strip("-") or "task")


def default_roster(human: str = "joker") -> dict[str, Any]:
    return {
        "schema_version": "agentq-roster-v1",
        "humans": [human],
        "agents": [
            {
                "id": "codex",
                "tool": "codex",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "claude-code",
                "tool": "claude-code",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "cursor",
                "tool": "cursor",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "antigravity",
                "tool": "antigravity",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "gemini",
                "tool": "gemini",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "grok",
                "tool": "grok",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
            {
                "id": "muse",
                "tool": "muse",
                "status": "available",
                "exhausted_until": None,
                "roles": ["plan", "code", "review"],
                "stats": {"points": 0, "closed": 0, "rejections": 0},
            },
        ],
    }
