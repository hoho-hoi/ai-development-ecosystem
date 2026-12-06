"""Host-side workspace notes.

A workspace is an existing directory on the host that the session works in
directly (shared with whoever else works there). Its files are left as they
are: harnesses are configured not to read project-level instructions or
settings on their own (see harness.py).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any


class WorkspaceError(RuntimeError):
    pass


def _git(*args: str, cwd: Path | None = None) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    # Hooks from the host must not run.
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def shared_workspace(path: str) -> dict[str, Any]:
    """What an existing directory looked like when a session started in it."""
    manifest: dict[str, Any] = {"path": path, "head": None}
    try:
        manifest["head"] = _git("rev-parse", "HEAD", cwd=Path(path))
        manifest["dirty"] = bool(_git("status", "--porcelain", cwd=Path(path)))
    except WorkspaceError:
        pass  # not a git checkout (or no commit yet)
    return manifest
