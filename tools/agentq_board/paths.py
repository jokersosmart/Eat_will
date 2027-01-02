"""Never persist personal state beside shareable code."""
from hashlib import sha256
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTANCE = sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()[:16]
HOME = Path(os.environ.get("AGENTQ_BOARD_HOME") or
            os.environ.get("LOCALAPPDATA") or Path.home()/".local"/"state")
STATE = (HOME/"AgentQ"/INSTANCE).resolve()
if STATE.is_relative_to(ROOT):
    raise RuntimeError("AGENTQ_BOARD_HOME must be outside this repository")


def user():
    """Whose computer this is, as named in front of the slash of a card's owner; empty when not set."""
    return os.environ.get("AGENTQ_BOARD_USER", "").strip()


def matches_owner(owner, agent):
    """Local display binding only. Does not grant AgentQ permissions."""
    return owner == agent or bool(user() and owner == f"{user()}/{agent}")


def is_mine(card):
    """True when the card's holder is an agent of this computer's user."""
    owner = str(card.get("owner") or "")
    return matches_owner(owner, owner.split("/")[-1])


def has_git(project):
    import shutil
    return (project / ".git").exists() and bool(shutil.which("git"))
