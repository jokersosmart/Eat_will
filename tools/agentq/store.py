"""Git governance branch storage with atomic fetch->mutate->commit->push retry lock."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Iterator, TypeVar

from .git_ops import (
    AgentQError,
    GitError,
    build_orphan_or_child_commit,
    has_remote,
    read_files,
    ref_exists,
    run_git,
    timeout_hint,
)
from .models import default_roster

GOVERNANCE_BRANCH = "governance"
T = TypeVar("T")
_MAYBE_PUSHED = "看板可能已經改到，重試前請先用 status 確認。"


class GovernanceNotInitializedError(AgentQError):
    """Raised when the governance branch does not exist yet."""


class RemoteUnavailableError(AgentQError):
    """Raised when a mutating operation cannot reach the configured remote."""


class PushRejectedError(AgentQError):
    """Raised when optimistic push loses a race on the governance branch."""


class GovernanceReadError(AgentQError):
    """Raised when the board cannot be read completely; nothing has been written."""


class GovernanceWriteError(AgentQError):
    """Raised when a new board version cannot be built safely; nothing has been written."""


@dataclass
class GovernanceState:
    roster: dict[str, Any]
    cards: dict[str, dict[str, Any]]
    notifications: list[dict[str, Any]]
    head_sha: str | None
    from_local_cache: bool = False
    # Text of every file at head_sha, so that a write only stores the files that changed.
    files: dict[str, str] = field(default_factory=dict)


@contextmanager
def _git_failures_as(error: type[AgentQError], step: str) -> Iterator[None]:
    """Report a failed or timed-out git process as one clear error; only for steps before the push."""
    try:
        yield
    except subprocess.TimeoutExpired as exc:
        raise error(f"{step}時{timeout_hint(float(exc.timeout))}。看板沒有被改到。") from exc
    except GitError as exc:
        raise error(
            f"{step}失敗：{exc}。看板沒有被改到，請重跑同一個指令；一直失敗時，用 git fsck 檢查本機儲存庫。"
        ) from exc


def _dump_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _is_card_file(path: str) -> bool:
    return path.startswith("cards/") and path.endswith(".json")


def _parse_board_file(path: str, text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise GovernanceReadError(f"看板檔案 {path} 不是有效的 JSON：{exc}。看板沒有被改到。") from exc


def resolve_remote(repo: Path, remote: str | None = None) -> str:
    return remote or os.environ.get("AGENTQ_REMOTE") or "origin"


def fetch_governance(repo: Path, remote: str) -> tuple[str | None, bool]:
    """Fetch remote governance ref if remote exists. Returns (ref_to_read, synced_with_remote)."""
    ref, synced, _timeout = _fetch_governance(repo, remote)
    return ref, synced


def _fetch_governance(repo: Path, remote: str) -> tuple[str | None, bool, float | None]:
    """Like ``fetch_governance``; the third item is the timeout in seconds when the fetch timed out."""
    if has_remote(repo, remote):
        remote_ref = f"refs/remotes/{remote}/{GOVERNANCE_BRANCH}"
        proc = None
        timed_out: float | None = None
        for attempt in range(4):
            try:
                proc = run_git(
                    repo,
                    ["fetch", "--no-tags", remote, f"refs/heads/{GOVERNANCE_BRANCH}:{remote_ref}"],
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                timed_out = float(exc.timeout)
                break
            if proc.returncode == 0:
                break
            err_lower = proc.stderr.lower()
            if "couldn't find remote ref" in err_lower or "no such ref" in err_lower:
                break
            if attempt < 3:
                time.sleep(0.08 * (attempt + 1))
        if timed_out is None and proc is not None and proc.returncode == 0 and ref_exists(repo, remote_ref):
            # Keep local governance ref fast-forwarded to remote for visibility
            sha = run_git(repo, ["rev-parse", remote_ref]).stdout.strip()
            _refresh_ref(repo, f"refs/heads/{GOVERNANCE_BRANCH}", sha)
            return remote_ref, True, None
        # Remote exists, maybe governance branch hasn't been created yet on remote
        if timed_out is None and proc is not None and (
            "couldn't find remote ref" in proc.stderr.lower() or "no such ref" in proc.stderr.lower()
        ):
            if ref_exists(repo, f"refs/heads/{GOVERNANCE_BRANCH}"):
                return f"refs/heads/{GOVERNANCE_BRANCH}", True, None
            return None, True, None
        # Remote unreachable / offline / timed out -> fall back to local cache for read-only callers
        if ref_exists(repo, f"refs/heads/{GOVERNANCE_BRANCH}"):
            return f"refs/heads/{GOVERNANCE_BRANCH}", False, timed_out
        if ref_exists(repo, remote_ref):
            return remote_ref, False, timed_out
        return None, False, timed_out

    # No remote configured
    if ref_exists(repo, f"refs/heads/{GOVERNANCE_BRANCH}"):
        return f"refs/heads/{GOVERNANCE_BRANCH}", False, None
    return None, False, None


def load_governance_state(repo: Path, remote: str | None = None, *, require_remote: bool = False) -> GovernanceState:
    rem = resolve_remote(repo, remote)
    with _git_failures_as(GovernanceReadError, "讀取看板"):
        ref, synced, timed_out = _fetch_governance(repo, rem)
    if require_remote and not synced:
        if timed_out is not None:
            raise RemoteUnavailableError(
                f"同步 remote '{rem}' 的 governance 分支{timeout_hint(timed_out)}；"
                "搶先判定指令不允許僅寫入本機。看板沒有被改到。"
            )
        raise RemoteUnavailableError(
            f"無法連線到 remote '{rem}'（離線或尚未設定 remote）；搶先判定指令不允許僅寫入本機。看板沒有被改到。"
        )
    if ref is None:
        raise GovernanceNotInitializedError(
            "找不到 governance 分支，請先執行 `agentq init` 初始化任務佇列。"
        )
    with _git_failures_as(GovernanceReadError, "讀取看板"):
        head_sha = run_git(repo, ["rev-parse", ref]).stdout.strip()
        # By commit id, not by ref: a fetch in another session must not mix two board versions.
        files = read_files(repo, head_sha)
    data = {
        path: _parse_board_file(path, text)
        for path, text in files.items()
        if path in ("roster.json", "notifications.json") or _is_card_file(path)
    }
    cards: dict[str, dict[str, Any]] = {}
    for rel_path, card in data.items():
        if _is_card_file(rel_path):
            cid = str(card.get("id") or Path(rel_path).stem)
            cards[cid] = card
    return GovernanceState(
        roster=data.get("roster.json", default_roster()),
        cards=cards,
        notifications=data.get("notifications.json", []),
        head_sha=head_sha,
        from_local_cache=not synced,
        files=files,
    )


def _serialize_state(state: GovernanceState) -> dict[str, str]:
    files: dict[str, str] = {
        "roster.json": _dump_json(state.roster),
        "notifications.json": _dump_json(state.notifications),
        "README.md": (
            "# agentq governance branch\n\n"
            "Managed by `tools/agentq/`. Do not edit manually unless resolving governance state.\n"
        ),
    }
    for card_id, card in sorted(state.cards.items()):
        files[f"cards/{card_id}.json"] = _dump_json(card)
    return files


def _commit_changes(repo: Path, state: GovernanceState, message: str, commit_date: str | None) -> str:
    """Commit the files that changed on top of the version that was read; refuse to lose a card."""
    files = _serialize_state(state)
    lost = sorted(path for path in state.files if _is_card_file(path) and path not in files)
    if lost:
        raise GovernanceWriteError(
            f"寫回的內容少了 {', '.join(lost)}，已中止（檔名和卡片 id 必須相同）。看板沒有被改到。"
        )
    changed = {path: text for path, text in files.items() if state.files.get(path) != text}
    with _git_failures_as(GovernanceWriteError, "寫入看板"):
        return build_orphan_or_child_commit(
            repo, files=changed, message=message, parent=state.head_sha, commit_date=commit_date
        )


def _refresh_ref(repo: Path, ref: str, sha: str) -> None:
    """Point a local copy at the version on the remote. The next sync does it again, so a failure is ignored."""
    with suppress(subprocess.TimeoutExpired, OSError):
        run_git(repo, ["update-ref", ref, sha], check=False)


def init_governance(
    repo: Path,
    *,
    human: str = "joker",
    remote: str | None = None,
    push: bool = True,
    commit_date: str | None = None,
) -> dict[str, Any]:
    rem = resolve_remote(repo, remote)
    with _git_failures_as(GovernanceReadError, "讀取看板"):
        remote_configured = has_remote(repo, rem)
        ref, synced = fetch_governance(repo, rem)
    if ref is not None:
        return {"created": False, "branch": GOVERNANCE_BRANCH, "remote": rem, "pushed": False}
    if remote_configured and not synced:
        raise RemoteUnavailableError(f"無法連線到 remote '{rem}'，不能確定上面有沒有看板，所以沒有建立新的。")
    state = GovernanceState(roster=default_roster(human), cards={}, notifications=[], head_sha=None)
    with _git_failures_as(GovernanceWriteError, "建立看板"):
        sha = build_orphan_or_child_commit(
            repo,
            files=_serialize_state(state),
            message="agentq: initialize governance queue",
            parent=None,
            commit_date=commit_date,
        )
        # The empty old value makes git refuse if the branch exists after all.
        run_git(repo, ["update-ref", f"refs/heads/{GOVERNANCE_BRANCH}", sha, ""])
    pushed = False
    if push and remote_configured:
        try:
            proc = run_git(
                repo,
                ["push", rem, f"refs/heads/{GOVERNANCE_BRANCH}:refs/heads/{GOVERNANCE_BRANCH}"],
                check=False,
            )
            if proc.returncode == 0:
                pushed = True
        except subprocess.TimeoutExpired:
            pushed = False
    return {"created": True, "branch": GOVERNANCE_BRANCH, "sha": sha, "remote": rem, "pushed": pushed}


def mutate_governance(
    repo: Path,
    mutator: Callable[[GovernanceState], tuple[T, str | None]],
    *,
    remote: str | None = None,
    require_remote: bool = True,
    max_retries: int = 12,
    commit_date: str | None = None,
) -> T:
    """Optimistic fetch -> mutate -> commit -> push loop (never force-pushes)."""
    rem = resolve_remote(repo, remote)
    with _git_failures_as(GovernanceReadError, "讀取 remote 設定"):
        remote_configured = has_remote(repo, rem)
    if require_remote and not remote_configured:
        raise RemoteUnavailableError(
            f"找不到 remote '{rem}'；搶先判定指令不允許僅寫入本機，請設定 remote 或使用 --remote。"
        )
    last_error: Exception | None = None
    for _attempt in range(max_retries):
        state = load_governance_state(repo, rem, require_remote=require_remote)
        with _git_failures_as(GovernanceReadError, "讀取卡片分支"):
            result, commit_message = mutator(state)
        if commit_message is None:
            return result
        new_sha = _commit_changes(repo, state, commit_message, commit_date)
        if remote_configured:
            try:
                proc = run_git(
                    repo,
                    ["push", rem, f"{new_sha}:refs/heads/{GOVERNANCE_BRANCH}"],
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RemoteUnavailableError(
                    f"推送到 remote '{rem}' 時{timeout_hint(float(exc.timeout))}；也請檢查網路或憑證設定。{_MAYBE_PUSHED}"
                ) from exc
            if proc.returncode == 0:
                for ref in (f"refs/heads/{GOVERNANCE_BRANCH}", f"refs/remotes/{rem}/{GOVERNANCE_BRANCH}"):
                    _refresh_ref(repo, ref, new_sha)
                return result
            stderr_l = proc.stderr.lower()
            if any(token in stderr_l for token in ("non-fast-forward", "fetch first", "rejected", "failed to push")):
                last_error = PushRejectedError(proc.stderr.strip())
                continue
            cause = proc.stderr.strip() or f"exit {proc.returncode}"
            raise RemoteUnavailableError(f"無法推送到 remote '{rem}'：{cause}。{_MAYBE_PUSHED}")
        else:
            with _git_failures_as(GovernanceWriteError, "寫入看板"):
                run_git(repo, ["update-ref", f"refs/heads/{GOVERNANCE_BRANCH}", new_sha])
            return result
    raise last_error or PushRejectedError("多次重試後仍無法取得 governance 分支更新權，請稍後再試。")
