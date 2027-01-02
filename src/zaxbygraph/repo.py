from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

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
_GHE_CLOUD_API_HOST_RE = re.compile(r"api\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.ghe\.com")
GIT_DISCOVERY_TIMEOUT_S = 5.0


class RepoError(ValueError):
    pass


class GitDiscoveryTimeout(RepoError):
    """A bounded Git discovery command exceeded its deadline."""

    pass


_IDENTITY_NUMBER_RE = re.compile(r"[0-9]+")
_IDENTITY_NUMBER_MAX_DIGITS = 19
_IDENTITY_NUMBER_MAX_VALUE = 2**63 - 1


def _identity_number(value: object, *, legacy_zero: bool) -> int | None:
    """Return a bounded item number for a real int or decimal string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif (
        isinstance(value, str)
        and len(value) <= _IDENTITY_NUMBER_MAX_DIGITS
        and _IDENTITY_NUMBER_RE.fullmatch(value)
    ):
        number = int(value)
    else:
        return None
    if number < 0 or number > _IDENTITY_NUMBER_MAX_VALUE:
        return None
    if number == 0 and not legacy_zero:
        return None
    return number


def _repository_in_url(
    value: object, *, repository: bool = False, legacy_zero: bool = False,
) -> tuple[str, str, str | None] | None:
    """Read the repository name and forge from a web, REST or Enterprise URL."""
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        return None
    if (url.scheme not in ("http", "https") or not host or url.username is not None
            or url.netloc.endswith(":") or "\\" in url.netloc):
        return None
    # REST and web URLs identify the same forge. Enterprise instances on
    # non-default ports remain distinct, even on a shared hostname.
    if host == "api.github.com":
        host = DEFAULT_HOST
    if ":" in host:
        host = f"[{host}]"  # Keep an IPv6 address distinct from a port suffix.
    elif not HOST_RE.fullmatch(host) or ".." in host:
        return None
    if port is not None and port != (443 if url.scheme == "https" else 80):
        host = f"{host}:{port}"
    parts = url.path.strip("/").split("/")
    server_api = parts[:2] == ["api", "v3"]
    if server_api:
        parts = parts[2:]
    rest = parts[:1] == ["repos"] and len(parts) in (3, 5)
    if rest and not server_api and url.scheme == "https" and _GHE_CLOUD_API_HOST_RE.fullmatch(host):
        # A GHE.com tenant uses its api subdomain for direct REST requests.
        host = host.removeprefix("api.")
    if rest:
        parts = parts[1:]
    item_number = None
    if repository:
        if len(parts) != 2 or not rest:
            return None
    else:
        if (len(parts) != 4 or parts[2] not in ("issues", "pull", "pulls")
                or not parts[3].isascii() or not parts[3].isdecimal()
                or (not parts[3].strip("0") and not (legacy_zero and parts[3] == "0"))):
            return None
        item_number = parts[3]
    return validate_slug(f"{parts[0]}/{parts[1]}"), host, item_number


def item_identity(
    raw: dict, *, legacy_zero: bool = False,
) -> tuple[str | None, str | None]:
    """The repository reported by an item or reference, never its linked targets.

    Older snapshots and offline sources can omit repository metadata. When
    GitHub supplies multiple identities they must agree before we use them.
    """
    item_number = None
    if "number" in raw:
        item_number = _identity_number(raw["number"], legacy_zero=legacy_zero)
        if item_number is None:
            raise RepoError("malformed number in GitHub payload")
    names: set[str] = set()
    forges: set[str] = set()
    for field in ("html_url", "url", "repository_url"):
        if field not in raw:
            continue
        identity = _repository_in_url(
            raw[field], repository=field == "repository_url", legacy_zero=legacy_zero,
        )
        if identity is None:
            raise RepoError(f"malformed {field} in GitHub payload")
        slug, forge, url_number = identity
        if item_number is not None and url_number is not None:
            parsed_number = _identity_number(url_number, legacy_zero=legacy_zero)
            if parsed_number is None:
                raise RepoError(f"malformed item number in {field} in GitHub payload")
            if parsed_number != item_number:
                raise RepoError(f"number in {field} does not match GitHub payload")
        names.add(slug)
        forges.add(forge)

    if "repository" in raw:
        record = raw["repository"]
        if not isinstance(record, dict):
            raise RepoError("malformed repository in GitHub payload")
        # Either spelling can supply a name. Check every supplied owner
        # against it, even when the short name was omitted.
        logins = []
        if "owner" in record:
            owner = record["owner"]
            if not isinstance(owner, dict):
                raise RepoError("malformed repository owner in GitHub payload")
            logins.append(owner.get("login"))
        if "login" in record:
            logins.append(record["login"])
        if any(not isinstance(login, str) or not login for login in logins):
            raise RepoError("malformed repository login in GitHub payload")
        full = None
        if "full_name" in record:
            if not isinstance(record["full_name"], str):
                raise RepoError("malformed repository full_name in GitHub payload")
            full = validate_slug(record["full_name"])
            names.add(full)
        if "name" in record:
            name = record["name"]
            if not isinstance(name, str) or not name:
                raise RepoError("malformed repository name in GitHub payload")
            if "/" in name:
                full = validate_slug(name)
                names.add(full)
            elif logins:
                full = validate_slug(f"{logins[0]}/{name}")
                names.add(full)
            elif not full or full.split("/")[1] != name.lower():
                raise RepoError("incomplete repository owner in GitHub payload")
        if not full:
            raise RepoError("missing repository name in GitHub payload")
        if any(login.lower() != full.split("/")[0] for login in logins):
            raise RepoError("conflicting repository owner in GitHub payload")
    if len(names) > 1:
        raise RepoError("conflicting repository names in GitHub payload")
    if len(forges) > 1:
        raise RepoError("conflicting repository hosts in GitHub payload")
    return next(iter(names), None), next(iter(forges), None)


def item_repository(raw: dict, *, legacy_zero: bool = False) -> str | None:
    """Repository name for callers that do not compare two item URLs."""
    return item_identity(raw, legacy_zero=legacy_zero)[0]


def comparison_repo(repo: str, item: dict, *, legacy_zero: bool = False) -> str | None:
    """Return a comparison key, or None if the reported identity is unreliable.

    Only an absent owner permits the legacy storage-key fallback. A conflicting
    name can be the former slug of a renamed repository, now held by another.
    """
    try:
        return item_repository(item, legacy_zero=legacy_zero) or repo.lower()
    except RepoError:
        return None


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
    url = url.strip()
    if not url:
        return None
    if url.endswith(".git"):
        url = url[:-4]
    # scp-like form: git@host:owner/repo (the host MUST survive — issue #2
    # keys the store by <host>/<owner>/<repo>).
    if url.startswith("git@"):
        _, _, rest = url.partition(":")
        rest = rest.strip("/")
        if REPO_SLUG_RE.match(rest):
            host = _clean_host(url[4:].split(":", 1)[0])
            if host is None:
                return None
            return (host, rest)
        return None
    for scheme in ("https://", "http://", "ssh://"):
        if url.startswith(scheme):
            rest = url[len(scheme) :]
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
            host = _clean_host(host_raw)
            if host is None or not REPO_SLUG_RE.match(path):
                return None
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
    url = url.strip()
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
