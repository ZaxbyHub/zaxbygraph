"""Translate a resolved store host into request-scoped GitHub CLI arguments."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import os

from zaxbygraph.repo import DEFAULT_HOST, HOST_RE, RepoError


# The default keeps unbound library calls and public GitHub argv unchanged.
_HOST: ContextVar[str | None] = ContextVar("zaxbygraph_gh_host", default=None)


def explicit_host(host: str | None) -> str | None:
    """Validate at the live boundary. A storage key is not always an API host."""
    if host is None or host == DEFAULT_HOST:
        return None
    if not HOST_RE.fullmatch(host) or ".." in host:
        raise RepoError("invalid GitHub host for a live operation")
    # The storage format folds host:port to host_port. Neither the original
    # protocol nor the meaning of a literal _digits suffix can be recovered.
    # gh api --hostname accepts a hostname, not an authority with a port.
    _, separator, suffix = host.rpartition("_")
    if separator and suffix.isdecimal():
        raise RepoError(
            f"store host {host!r} is offline-only: gh cannot route a Git port "
            "or an ambiguous _digits suffix. Use https://HOST/OWNER/REPO.git "
            "with the actual forge hostname, or git@HOST:OWNER/REPO.git "
            "with Port in SSH config, then sync the new store"
        )
    return host


def current_host() -> str | None:
    """The explicit authority, if one overrides the usual gh defaults."""
    return _HOST.get()


@contextmanager
def github_host(host: str | None) -> Iterator[None]:
    """Bind one live operation without modifying the process environment."""
    token = _HOST.set(explicit_host(host))
    try:
        yield
    finally:
        _HOST.reset(token)


def gh_environment() -> dict[str, str] | None:
    """Scope child gh credentials to the selected Enterprise host."""
    host = current_host()
    if host is None:
        return None
    environment = os.environ.copy()
    original_host = environment.get("GH_HOST")
    normalized_original_host = (
        original_host.lower()
        if original_host is not None and original_host.isascii()
        else None
    )
    host_matches = (
        normalized_original_host is not None
        and HOST_RE.fullmatch(normalized_original_host) is not None
        and ".." not in normalized_original_host
        and normalized_original_host.casefold() == host.casefold()
    )
    if not host_matches:
        environment.pop("GH_ENTERPRISE_TOKEN", None)
        environment.pop("GITHUB_ENTERPRISE_TOKEN", None)
    environment["GH_HOST"] = host
    return environment


def gh_command(argv: list[str]) -> list[str]:
    """Qualify an API request or PR listing once at its transport boundary."""
    host = current_host()
    if host is None:
        return argv
    if argv[1:2] == ["api"]:
        return [*argv, "--hostname", host]
    if argv[1:3] == ["pr", "list"]:
        index = argv.index("-R") + 1
        return [*argv[:index], f"{host}/{argv[index]}", *argv[index + 1:]]
    raise RepoError("unsupported GitHub command for an explicit forge host")
