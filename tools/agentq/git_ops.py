"""Low-level git subprocess wrappers for agentq (stdlib only)."""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
from typing import Any, Iterable


class AgentQError(RuntimeError):
    """An error with a clear user-facing message; the command line prints it as one line."""


class GitError(AgentQError):
    """Raised when a git command fails unexpectedly."""

    def __init__(self, args: list[str], returncode: int, stderr: str, stdout: str = "") -> None:
        self.args_list = args
        self.returncode = returncode
        self.stderr = stderr.strip()
        self.stdout = stdout.strip()
        detail = self.stderr or self.stdout or f"exit {returncode}"
        super().__init__(f"git {' '.join(args)} failed: {detail}")


# A fetch of the governance branch measured 1 min 44 s on 2026-12-10; 60 s
# made every command report "cannot reach remote".
DEFAULT_GIT_TIMEOUT_SECONDS = 300.0
GIT_TIMEOUT_ENV = "AGENTQ_GIT_TIMEOUT"


def _default_git_timeout() -> float:
    raw = os.environ.get(GIT_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_GIT_TIMEOUT_SECONDS


def timeout_hint(seconds: float) -> str:
    """Tell the user a git call timed out and how to allow more time."""
    return f"等待 {seconds:g} 秒後逾時；網路慢或電腦忙時可設定環境變數 {GIT_TIMEOUT_ENV}（秒）放寬後重試"


def _spawn_git(
    repo: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    **run_options: Any,
) -> subprocess.CompletedProcess[Any]:
    merged_env = os.environ.copy()
    merged_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env:
        merged_env.update(env)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    effective_timeout = _default_git_timeout() if timeout is None else timeout
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        env=merged_env,
        check=False,
        timeout=effective_timeout,
        creationflags=creationflags,
        **run_options,
    )


def run_git(
    repo: Path,
    args: list[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = _spawn_git(
        repo, args, env=env, timeout=timeout, input=input_text, text=True, encoding="utf-8", errors="replace"
    )
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr, proc.stdout)
    return proc


def repo_root(start: Path | None = None) -> Path:
    base = (start or Path.cwd()).resolve()
    proc = run_git(base, ["rev-parse", "--show-toplevel"])
    return Path(proc.stdout.strip()).resolve()


def common_git_dir(repo: Path) -> Path:
    proc = run_git(repo, ["rev-parse", "--git-common-dir"])
    raw = Path(proc.stdout.strip())
    return raw if raw.is_absolute() else (repo / raw).resolve()


def has_remote(repo: Path, remote: str) -> bool:
    """Whether ``remote`` is configured; a git failure raises GitError instead of looking like "no remote"."""
    return remote in run_git(repo, ["remote"]).stdout.split()


def _yes_or_no(repo: Path, args: list[str]) -> bool:
    """Exit code 0 is yes and 1 is no. Any other one means that git failed, which is no answer."""
    proc = run_git(repo, args, check=False)
    if proc.returncode not in (0, 1):
        raise GitError(args, proc.returncode, proc.stderr, proc.stdout)
    return proc.returncode == 0


def ref_exists(repo: Path, ref: str) -> bool:
    return _yes_or_no(repo, ["rev-parse", "--verify", "--quiet", ref])


def current_branch(repo: Path) -> str:
    proc = run_git(repo, ["branch", "--show-current"], check=False)
    return proc.stdout.strip()


def git_config_get(repo: Path, key: str) -> str | None:
    proc = run_git(repo, ["config", "--get", key], check=False)
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return val or None


def read_files(repo: Path, commit: str) -> dict[str, str]:
    """Return ``{path: text}`` for every file of ``commit``; raise GitError if any of them cannot be read.

    One git process lists the files and one reads them all, however many there are.
    """
    listing = run_git(repo, ["ls-tree", "-r", "-z", "--full-tree", commit]).stdout
    blobs: dict[str, str] = {}
    for entry in listing.split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            blobs[path] = meta.split()[2]

    args = ["cat-file", "--batch"]
    proc = _spawn_git(repo, args, input="".join(f"{sha}\n" for sha in blobs.values()).encode("ascii"))
    if proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr.decode("utf-8", "replace"))
    output = io.BytesIO(proc.stdout)
    files: dict[str, str] = {}
    for path in blobs:
        header = output.readline()  # "<sha> blob <size>", or "<sha> missing" although git exits with 0
        fields = header.split()
        if len(fields) != 3:
            raise GitError(args, proc.returncode, f"{path}: {header.decode('utf-8', 'replace').strip() or 'no output'}")
        body = output.read(int(fields[2]))
        output.read(1)  # the newline that ends every record
        files[path] = body.decode("utf-8", "replace").replace("\r\n", "\n")
    return files


def build_orphan_or_child_commit(
    repo: Path,
    *,
    files: dict[str, str],
    message: str,
    parent: str | None = None,
    author_name: str = "agentq",
    author_email: str = "agentq@local",
    commit_date: str | None = None,
) -> str:
    """Create a commit directly in git object database without touching the working tree.

    ``files`` are added to the files of ``parent`` or replace them; the others stay as they are.
    """
    # Build tree via temporary index file so the user's working tree & index stay untouched!
    import tempfile

    with tempfile.NamedTemporaryFile(prefix="agentq-idx-", delete=False) as tmp:
        index_path = Path(tmp.name)
    try:
        index_path.unlink(missing_ok=True)
        env = {"GIT_INDEX_FILE": str(index_path)}
        if parent:
            run_git(repo, ["read-tree", parent], env=env)
        index_lines: list[str] = []
        for rel_path, content in sorted(files.items()):
            blob_sha = run_git(
                repo,
                ["hash-object", "-w", "--stdin"],
                input_text=content,
                env=env,
            ).stdout.strip()
            index_lines.append(f"100644 {blob_sha}\t{rel_path}\0")
        if index_lines:
            run_git(
                repo,
                ["update-index", "-z", "--index-info"],
                input_text="".join(index_lines),
                env=env,
            )
        tree_sha = run_git(repo, ["write-tree"], env=env).stdout.strip()
        commit_env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        if commit_date:
            commit_env["GIT_AUTHOR_DATE"] = commit_date
            commit_env["GIT_COMMITTER_DATE"] = commit_date
        args = ["commit-tree", tree_sha]
        if parent:
            args.extend(["-p", parent])
        commit_sha = run_git(repo, args, input_text=message, env=commit_env).stdout.strip()
        return commit_sha
    finally:
        index_path.unlink(missing_ok=True)


def last_card_commit_info(repo: Path, branch: str, card_id: str) -> tuple[str | None, str | None]:
    """Return (iso_utc_timestamp, next_trailer) of the latest commit mentioning ``Card: <card_id>``.

    ``(None, None)`` means that there is no such commit; a git failure raises GitError.
    """
    if not ref_exists(repo, branch):
        return None, None
    proc = run_git(repo, ["log", branch, "--grep", f"Card: {card_id}", "-n", "1", "--format=%cI%n%B"])
    if not proc.stdout.strip():
        return None, None
    lines = proc.stdout.splitlines()
    timestamp = lines[0].strip() if lines else None
    next_line = None
    for line in lines[1:]:
        stripped = line.strip()
        if stripped.startswith("Next:"):
            next_line = stripped[len("Next:") :].strip()
    return timestamp, next_line


def changed_files_against(repo: Path, base_ref: str, head_ref: str = "HEAD") -> list[str]:
    proc = run_git(repo, ["diff", "--name-only", f"{base_ref}...{head_ref}"])
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return _yes_or_no(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
