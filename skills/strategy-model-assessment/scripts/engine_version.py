"""The commit of the engine clone these scripts run from, so plans, workbooks and logs can say which one made them."""
from __future__ import annotations

import os
import re
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))


def engine_commit() -> str | None:
    """The engine clone's commit (the one this script runs from), so the phase scripts can refuse an older clone.
    None outside a git clone or without git."""
    try:
        out = subprocess.run(["git", "-C", HERE, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha) else None


def has_commit(commit: str) -> bool | None:
    """Whether the clone's current commit contains `commit` (is it, or comes after it). None when git can't tell: no git,
    a download without history, a shallow clone that lacks the commit."""
    if engine_commit() is None:
        return None
    try:
        out = subprocess.run(["git", "-C", HERE, "merge-base", "--is-ancestor", commit, "HEAD"], capture_output=True,
                             text=True, timeout=30)
        if out.returncode in (0, 1):
            return out.returncode == 0
        shallow = subprocess.run(["git", "-C", HERE, "rev-parse", "--is-shallow-repository"], capture_output=True,
                                 text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if shallow.stdout.strip() == "true" else False   # an unknown commit in a full clone: newer than it


def described(commit: str | None) -> str:
    return commit[:7] if commit else "unknown (not a git clone: a download has no commit to show)"
