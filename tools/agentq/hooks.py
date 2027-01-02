"""Install shared git hooks (commit-msg and pre-push) into common .git/hooks."""

from __future__ import annotations

from pathlib import Path
import stat
import sys

from .git_ops import common_git_dir

SENSITIVE_PATTERNS = (
    "corpus/",
    "workspaces/",
    ".env",
    ".claude/settings.local.json",
)


def _sh_python_exe() -> str:
    """Return a Git-Bash-safe POSIX path to the active Python interpreter."""
    exe = Path(sys.executable).resolve()
    raw = exe.as_posix()
    # Convert Windows drive letter `C:/...` -> `/c/...` for Git Bash compatibility
    if len(raw) >= 2 and raw[1] == ":":
        return f"/{raw[0].lower()}{raw[2:]}"
    return raw


def _commit_msg_script(mode: str) -> str:
    py = _sh_python_exe()
    return f"""#!/bin/sh
# agentq managed commit-msg hook (mode={mode})
PYTHON_EXE="{py}"
if [ ! -x "$PYTHON_EXE" ]; then
  PYTHON_EXE="python"
fi
exec "$PYTHON_EXE" - "$1" <<'__AGENTQ_PY__'
import subprocess
import sys
from pathlib import Path

MODE = "{mode}"

def main() -> int:
    msg_path = Path(sys.argv[1])
    text = msg_path.read_text(encoding="utf-8", errors="replace")
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True, text=True, check=False
    ).stdout.strip()
    if not branch.startswith("joker/"):
        return 0
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    missing = [
        key for key in ("Card:", "Agent:", "Next:")
        if not any(line.startswith(key) for line in lines)
    ]
    if not missing:
        return 0
    notice = f"[agentq commit-msg] Branch '{{branch}}' commit is missing trailers: {{', '.join(missing)}}"
    if MODE == "block":
        sys.stderr.write(notice + "\\n")
        return 1
    sys.stderr.write("WARNING: " + notice + " (warn mode; allowed)\\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
__AGENTQ_PY__
"""


def _pre_push_script(mode: str) -> str:
    py = _sh_python_exe()
    return f"""#!/bin/sh
# agentq managed pre-push hook (mode={mode})
PYTHON_EXE="{py}"
if [ ! -x "$PYTHON_EXE" ]; then
  PYTHON_EXE="python"
fi
exec "$PYTHON_EXE" -c '
import os, subprocess, sys

MODE = "{mode}"
SENSITIVE_PREFIXES = ("corpus/", "workspaces/", ".env", ".claude/settings.local.json")
ZERO_SHA = "0" * 40

def changed_files(local_sha, remote_sha):
    if local_sha == ZERO_SHA:
        return []
    if remote_sha == ZERO_SHA:
        proc = subprocess.run(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", local_sha],
            capture_output=True, text=True, check=False,
        )
    else:
        proc = subprocess.run(
            ["git", "diff", "--name-only", f"{{remote_sha}}..{{local_sha}}"],
            capture_output=True, text=True, check=False,
        )
    return [line.strip().replace("\\\\", "/") for line in proc.stdout.splitlines() if line.strip()]

def is_sensitive(path):
    norm = path.lstrip("/")
    for item in SENSITIVE_PREFIXES:
        if item.endswith("/") and norm.startswith(item):
            return True
        if norm == item or norm.endswith("/" + item):
            return True
    return False

actor = (os.environ.get("AGENTQ_ACTOR") or "").strip().lower()
is_integrator = actor in {{"integrator", "joker", "human"}}
updates = [line.strip().split() for line in sys.stdin.read().splitlines() if line.strip()]
for parts in updates:
    if len(parts) < 4:
        continue
    _local_ref, local_sha, remote_ref, remote_sha = parts[:4]
    if remote_ref == "refs/heads/governance":
        continue
    leaked = [p for p in changed_files(local_sha, remote_sha) if is_sensitive(p)]
    if leaked:
        sys.stderr.write("[agentq pre-push] BLOCKED: refusing to push sensitive/excluded paths: " + ", ".join(leaked[:10]) + "\\n")
        sys.exit(1)
    if remote_ref == "refs/heads/main" and not is_integrator:
        msg = "[agentq pre-push] Direct push to main requires integrator identity (set AGENTQ_ACTOR=integrator)."
        if MODE == "block":
            sys.stderr.write(msg + "\\n")
            sys.exit(1)
        sys.stderr.write("WARNING: " + msg + " (warn mode; allowed)\\n")
sys.exit(0)
'
"""


def install_hooks(repo: Path, *, mode: str = "warn") -> dict[str, str]:
    if mode not in {"warn", "block"}:
        raise ValueError("Hook mode must be 'warn' or 'block'")
    hooks_dir = common_git_dir(repo) / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    installed: dict[str, str] = {}
    for name, content in (
        ("commit-msg", _commit_msg_script(mode)),
        ("pre-push", _pre_push_script(mode)),
    ):
        target = hooks_dir / name
        target.write_text(content, encoding="utf-8", newline="\n")
        try:
            current_mode = target.stat().st_mode
            target.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        installed[name] = str(target)
    return installed
