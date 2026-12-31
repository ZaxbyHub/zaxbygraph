"""Project TOML discovery shared by the CLI and derived readers."""
from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .repo import DEFAULT_HOST, GIT_DISCOVERY_TIMEOUT_S, RepoError, remote_info


class _Selection:
    def __init__(self, target: str | None):
        self.target = target
        self.selected = False
        self.file: str | None = None
        self.warning: str | None = None


_current: ContextVar[_Selection | None] = ContextVar("project_config", default=None)


@contextmanager
def project_config_scope(target: str | None = None):
    """Give every loader in a single command the same lazy file choice."""
    token = _current.set(_Selection(target))
    try:
        yield
    finally:
        _current.reset(token)


def _discover() -> Path | None:
    local = Path(".zaxbygraph.toml")
    if local.is_file():
        return local
    try:
        # Git supplies one checkout path, including for linked worktrees.
        # An intermediate directory never becomes a configuration source.
        cwd = Path.cwd().resolve()
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=GIT_DISCOVERY_TIMEOUT_S,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, check=False,
        )
        if result.returncode or len(result.stdout) > 131072:
            return None
        path = result.stdout.decode("utf-8").rstrip("\r\n")
        if not path or "\n" in path or not Path(path).is_absolute():
            return None
        root = Path(path).resolve(strict=True)
        if root == cwd or root not in cwd.parents:
            return None
        candidate = root / local
        return candidate if candidate.is_file() else None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def project_file() -> str | None:
    choice = _current.get()
    if choice is None:
        choice = _Selection(None)
    if choice.selected:
        return choice.file
    path = _discover()
    choice.selected = True
    if path is not None:
        choice.file = str(path)
        if choice.target:
            try:
                origin = remote_info()
            except (RepoError, OSError, subprocess.SubprocessError):
                # An unknown origin cannot establish a mismatch.
                return choice.file
            if origin != (DEFAULT_HOST, choice.target.casefold()):
                choice.warning = (
                    f"Project settings from {path.absolute()} apply to "
                    f"{choice.target}, which differs from the checkout origin."
                )
    return choice.file


def project_warning() -> str | None:
    choice = _current.get()
    return choice.warning if choice else None
