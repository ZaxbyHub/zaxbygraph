from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

#: Store-safe host charset (lowercased before this check): hostname
#: characters — letters, digits, hyphens, dots, underscore. `_clean_host`
#: strips userinfo (`user:pass@`), folds a trailing `:port` into a
#: path-safe `host_port` suffix (distinct ports keep distinct stores), and
#: rejects path separators including Windows backslashes and any `..`
#: sequence (issue #10 review PRR-001: the host becomes ONE path segment
#: under the store root, so `..` or `\` would escape it and a raw `:`
#: would create an unusable directory).
HOST_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9._-]*[a-z0-9_])?$")

DEFAULT_HOST = "github.com"
GIT_DISCOVERY_TIMEOUT_S = 5.0


class RepoError(ValueError):
    pass


class RemoteAliasError(RepoError):
    """An SSH host alias cannot identify the forge without ssh_config."""

    def __init__(self, alias: str, slug: str) -> None:
        clean_alias = _clean_host(alias)
        if clean_alias is None or "." in clean_alias:
            raise ValueError("remote alias must be a validated single-label host")
        self.alias = clean_alias
        self.slug = validate_slug(slug)
        super().__init__(
            f"SSH alias {self.alias!r} does not identify a forge hostname for "
            f"{self.slug}; replace it with the full forge hostname, for example "
            f"https://HOST/{self.slug}.git"
        )


class GitDiscoveryTimeout(RepoError):
    """A bounded Git discovery command exceeded its deadline."""

    pass


def validate_slug(slug: str) -> str:
    slug = slug.strip().strip("/")
    if not REPO_SLUG_RE.match(slug):
        raise RepoError(f"invalid repo slug: {slug!r}")
    owner, name = slug.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise RepoError(f"invalid repo slug: {slug!r}")
    # Canonical storage is lowercase: GitHub slugs are case-insensitive, and
    # every table keys on `repo`, so preserving caller casing would store one
    # repo twice. Display case survives in the raw payloads, never in keys.
    return f"{owner.lower()}/{name.lower()}"


def _clean_host(raw_host: str) -> str | None:
    """Canonicalize a URL authority to a store-safe host, or None.

    Strips credentials (`user:pass@`), a trailing `:port`, and surrounding
    dots; rejects anything left that is not a plain hostname (including
    empty, `..`, and Windows separators) — PRR-001.
    """
    host = raw_host.strip().strip("/").strip(".")
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    if ":" in host:  # port: keep it as a DISTINCT, path-safe suffix
        # (PRR-001 round 2: two GHE instances on one hostname at different
        # ports are different stores; merging them would silently collide.
        # ':' itself cannot be a path segment on Windows, hence _port.)
        host, _, port = host.rpartition(":")
        if not port.isdigit():
            return None
        host = f"{host}_{port}"
    host = host.strip(".").lower()
    if not host or ".." in host or "\\" in host or not HOST_RE.match(host):
        return None
    return host


def _origin_authority_parts(authority: str) -> tuple[str, str | None]:
    """Return a credential-free host and optional explicit decimal port."""
    authority = authority.rsplit("@", 1)[-1]
    host, separator, port = authority.rpartition(":")
    if separator and port.isdigit():
        return host, port
    return authority, None


def _origin_host(authority: str, scheme: str) -> str | None:
    """Canonicalize an origin authority while preserving explicit ports."""
    host_key = _clean_host(authority)
    if host_key is None:
        return None
    host_raw, port = _origin_authority_parts(authority)
    hostname = _clean_host(host_raw)
    if hostname is None:
        return None

    # GitHub's documented web hosts and SSH endpoint are one public store.
    # Port-bearing keys remain distinct except for ssh.github.com:443, the
    # documented public SSH-over-HTTPS endpoint.
    if port is None and hostname in {
        "github.com",
        "www.github.com",
    }:
        return DEFAULT_HOST
    if scheme == "ssh" and hostname == "ssh.github.com" and port in {None, "443"}:
        return DEFAULT_HOST
    return host_key


def _parse_remote_info(url: str) -> tuple[str, str] | None:
    """Parse an origin URL into (host, slug) for any git host.

    A slug-only flag (`--repo OWNER/REPO`) carries no host; callers default
    it to `github.com` (README documents the collision boundary for other
    hosts). Hosts are lowercased and charset-validated by _clean_host; the
    slug keeps REPO_SLUG_RE's charset and is case-folded later by
    validate_slug.

    A loopback git-proxy origin (`http://user@127.0.0.1:<port>/git/<o>/<r>`
    and its localhost/::1/[::1] spellings) resolves to the forge host the
    proxy fronts instead of the ephemeral loopback key (issue #31 AC3);
    ZAXBYGRAPH_PROXY_FORGE_HOST has zmem's four states (see
    _loopback_proxy_forge).
    """
    url = url.strip().rstrip("/")
    if not url:
        return None
    if url.endswith(".git"):
        url = url[:-4]
    # scp-like SSH form: user@host:owner/repo (the host MUST survive —
    # issue #2 keys the store by <host>/<owner>/<repo>).
    scp_head, scp_separator, scp_path = url.partition(":")
    if scp_separator and "@" in scp_head:
        rest = scp_path.strip("/")
        if REPO_SLUG_RE.match(rest):
            host = _origin_host(scp_head, "ssh")
            if host is None:
                return None
            hostname, _port = _origin_authority_parts(scp_head)
            alias = _clean_host(hostname)
            if alias is not None and "." not in alias:
                raise RemoteAliasError(alias, validate_slug(rest))
            return (host, rest)
        return None
    for scheme in ("https", "http", "ssh"):
        prefix = scheme + "://"
        if url.startswith(prefix):
            rest = url[len(prefix) :]
            if rest.startswith("git@"):
                rest = rest[4:]
            host_raw, _, path = rest.partition("/")
            path = path.strip("/")
            authority = host_raw.rsplit("@", 1)[-1]
            forge = _loopback_proxy_forge(authority)
            if forge is not None and path[:4].lower() == "git/":
                slug = path[4:].strip("/")
                if REPO_SLUG_RE.match(slug):
                    host = _clean_host(forge)
                    if host is not None:
                        return (host, slug)
            host = _origin_host(host_raw, scheme)
            if host is None or not REPO_SLUG_RE.match(path):
                return None
            if scheme == "ssh":
                hostname, _port = _origin_authority_parts(host_raw)
                alias = _clean_host(hostname)
                if alias is not None and "." not in alias:
                    raise RemoteAliasError(alias, validate_slug(path))
            return (host, path)
    return None


#: The loopback spellings a git proxy uses as its host. An unbracketed
#: `::1:port` is recognized too: a trailing 1-5-digit port is stripped
#: before the match, matching zmem's documented rule (issue #31 AC3).
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

#: ZAXBYGRAPH_PROXY_FORGE_HOST grammar (mirrors zmem's documented rule):
#: host[:port] — the optional port is 1-5 digits, and the host is one or
#: more dot-separated labels, each matching this pattern (hyphens only
#: inside labels, no empty labels; `a..b`, `-a.com`, `a-.com` are invalid).
_FORGE_LABEL_RE = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?", re.ASCII)

_PROXY_ENV_VAR = "ZAXBYGRAPH_PROXY_FORGE_HOST"


def _loopback_authority(authority: str) -> bool:
    """True when a URL authority (userinfo stripped) is a loopback proxy host.

    Recognizes 127.0.0.1[:port], localhost[:port], ::1, and [::1][:port];
    a trailing 1-5-digit port is stripped first, so the unbracketed
    `::1:41233` spelling resolves as well."""
    host = authority.strip().lower()
    if not host:
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    if host.startswith("["):
        inner, sep, after = host[1:].partition("]")
        if not sep:
            return False
        if after and re.fullmatch(r":[0-9]{1,5}", after) is None:
            return False
        return f"[{inner}]" in _LOOPBACK_HOSTS
    left, sep, right = host.rpartition(":")
    # ASCII digits only: str.isdigit()/int() accept non-ASCII numerics
    # (e.g. fullwidth digits), which must not read as a port (PR review).
    if sep and re.fullmatch(r"[0-9]{1,5}", right) is not None:
        return left in _LOOPBACK_HOSTS
    return False


def _valid_forge_host(value: str) -> bool:
    """True when `value` parses as host[:port] per the documented grammar."""
    host = value.strip().lower()
    if ":" in host:
        host, _, port = host.rpartition(":")
        if re.fullmatch(r"[0-9]{1,5}", port) is None:
            return False
    if not host:
        return False
    return all(
        _FORGE_LABEL_RE.fullmatch(label) is not None for label in host.split(".")
    )


def _loopback_proxy_forge(authority: str) -> str | None:
    """Forge host for a loopback proxy authority, or None (no rewrite).

    ZAXBYGRAPH_PROXY_FORGE_HOST states (zmem's documented rule): unset ->
    DEFAULT_HOST (github.com; the CCR proxy fronts GitHub); set to a valid
    `host[:port]` -> that value verbatim (lowercased); set non-empty but
    unparseable, or empty/whitespace -> None, silently disabling the
    rewrite (the remote then parses - or fails to parse - exactly as without
    the override; a loopback /git/ URL has no parseable owner/repo key, so
    repo-less commands answer the usual "could not parse origin remote" and
    an explicit --repo OWNER/REPO remains usable)."""
    if not _loopback_authority(authority):
        return None
    override = os.environ.get(_PROXY_ENV_VAR)
    if override is None:
        return DEFAULT_HOST
    if not override.strip():
        return None
    if not _valid_forge_host(override):
        return None
    return override.strip().lower()


def _parse_remote_url(url: str) -> str | None:
    """Slug-only view of _parse_remote_info (legacy helper)."""
    info = _parse_remote_info(url)
    return None if info is None else info[1]


def _proxy_disabled_reason(url: str) -> str | None:
    """Why a disabled ZAXBYGRAPH_PROXY_FORGE_HOST broke this URL's parse.

    Issue #48 AC4: names the variable only on the exact counterfactual —
    the URL is a supported scheme whose authority is a loopback proxy and
    whose path is a `git/<valid-slug>` that WOULD have resolved through
    the rewrite, and the env var is in a disabled state (set but empty/
    whitespace, or set but unparseable per the documented grammar). A
    loopback URL that fails to parse even with the rewrite enabled (no
    git/ prefix, malformed slug, no scheme) gets no attribution: the
    variable did not cause that failure. Unset and valid-host states are
    never "disabled", so they never attribute either. Normalization
    mirrors _parse_remote_info exactly (final-critic round: a trailing
    .git is stripped first, so a .git-suffixed proxy URL that would
    resolve through the rewrite still attributes)."""
    url = url.strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    for scheme in ("https://", "http://", "ssh://"):
        if url.startswith(scheme):
            break
    else:
        return None
    rest = url[len(scheme):]
    if rest.startswith("git@"):
        rest = rest[4:]
    host_raw, _, path = rest.partition("/")
    path = path.strip("/")
    if not _loopback_authority(host_raw.rsplit("@", 1)[-1]):
        return None
    if path[:4].lower() != "git/":
        return None
    slug = path[4:].strip("/")
    if not REPO_SLUG_RE.match(slug):
        return None
    override = os.environ.get(_PROXY_ENV_VAR)
    if override is None:
        return None
    if not override.strip():
        return (
            f" (ZAXBYGRAPH_PROXY_FORGE_HOST is set but empty, which disables"
            f" the loopback rewrite this remote relies on)"
        )
    if not _valid_forge_host(override):
        # The value itself is never echoed (review PRR-002): an operator who
        # pasted a credential-bearing string into the variable must not have
        # it disclosed verbatim in the error envelope, stderr, or CI logs.
        return (
            f" (ZAXBYGRAPH_PROXY_FORGE_HOST is set but unparseable, which"
            f" disables the loopback rewrite this remote relies on)"
        )
    return None


def _redact_url(url: str) -> str:
    """Mask userinfo credentials before echoing an origin URL anywhere.

    Greedy through the last `@` before the first `/`: `user:p@ss@host`
    would otherwise leak the credential tail past a single-@ mask
    (final-critic round on PR #10). scp-like origins carry no `//`, so a
    `user:password@` prefix is masked separately (PR #47 review)."""
    masked = re.sub(r"//[^/]*@", "//***@", url)
    if "://" in masked:
        return masked
    # scp-like origins carry no scheme: mask the whole authority prefix
    # through the LAST @ before the path, so `user:p@ss@host` cannot leak a
    # credential tail past the first @ (cubic round 2 on PR #47). The
    # passwordless `git@host` form is masked too, matching the scheme form.
    head, sep, tail = masked.partition("/")
    if "@" in head:
        return "***@" + head.rsplit("@", 1)[1] + sep + tail
    return masked


def slug_from_git(cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_DISCOVERY_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise RepoError("git not found; pass --repo OWNER/REPO") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitDiscoveryTimeout(
            "git origin lookup timed out; pass --repo OWNER/REPO"
        ) from exc
    if proc.returncode != 0:
        raise RepoError("no git origin remote; pass --repo OWNER/REPO")
    parsed = _parse_remote_url(proc.stdout)
    if not parsed:
        reason = _proxy_disabled_reason(proc.stdout.strip())
        raise RepoError(
            f"could not parse origin remote: {_redact_url(proc.stdout.strip())!r}"
            f"{reason or ''}"
        )
    return validate_slug(parsed)


def remote_info(cwd: Path | None = None) -> tuple[str, str]:
    """(host, slug) for the origin of cwd; host lowercased, slug case-folded."""
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_DISCOVERY_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise RepoError("git not found; pass --repo OWNER/REPO") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitDiscoveryTimeout(
            "git origin lookup timed out; pass --repo OWNER/REPO"
        ) from exc
    if proc.returncode != 0:
        raise RepoError("no git origin remote; pass --repo OWNER/REPO")
    info = _parse_remote_info(proc.stdout)
    if info is None:
        reason = _proxy_disabled_reason(proc.stdout.strip())
        raise RepoError(
            f"could not parse origin remote: {_redact_url(proc.stdout.strip())!r}"
            f"{reason or ''}"
        )
    host, slug = info
    return host, validate_slug(slug)


def resolve_repo(explicit: str | None, cwd: Path | None = None) -> str:
    if explicit:
        return validate_slug(explicit)
    return slug_from_git(cwd)
