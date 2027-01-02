from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import quote

from zaxbygraph.repo import RepoError, validate_slug

#: Issues listing page size (also the "is there another page" threshold).
ISSUES_PAGE_SIZE = 100

#: Seconds before a hung `gh` subprocess is killed instead of stalling the
#: sync (which holds the whole-run lock) indefinitely.
GH_TIMEOUT_S = 300

_ISO_Z = "%Y-%m-%dT%H:%M:%SZ"

_DIGITS_RE = re.compile(r"[0-9]+")

#: Longest digit string accepted as an integer field. GitHub ids are ~10
#: digits; the bound keeps `int()` total for hostile input (CPython raises
#: ValueError on very long strings) and keeps the value inside SQLite's
#: signed-64-bit range.
_MAX_ID_DIGITS = 19
_MAX_ID_VALUE = 2**63 - 1


def strict_int(value: object) -> int | None:
    """The integer a listing field carries, or ``None`` when it is not one.

    Issue #88 requires a ``number``/``id`` that is not an integer to be
    treated as a malformed row. ``int()`` is not that check: it accepts
    ``True`` as 1 and truncates ``12.5`` to 12, so a malformed row could
    overwrite or MOVE a real item while the run certified completeness.
    Digit-only strings stay accepted (some sources serialize ids as
    strings); booleans, floats, padded/signed strings, oversized strings
    and out-of-range values do not. The function is TOTAL for any JSON
    value: validation runs on untrusted payloads and must answer ``None``,
    never raise (Stage B review finding).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif (
        isinstance(value, str)
        and len(value) <= _MAX_ID_DIGITS
        and _DIGITS_RE.fullmatch(value)
    ):
        number = int(value)
    else:
        return None
    return number if 0 <= number <= _MAX_ID_VALUE else None


def _reject_nonstandard_constant(name: str) -> float:
    """json.loads parse_constant hook (issue #86): NaN/Infinity are not
    JSON (RFC 8259 section 6), so a probe answer carrying one must fail
    the decode — raising ValueError keeps it inside the probe's
    fail-closed boundary instead of smuggling a hostile shape past the
    field guards. The name argument is one of NaN/Infinity/-Infinity."""
    raise ValueError(f"non-standard JSON constant in probe answer: {name}")


class GitHubError(RuntimeError):
    def __init__(
        self, message: str, status: int | None = None, *,
        response_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.response_status = response_status

    @property
    def confirmed_missing_status(self) -> int | None:
        """Return 404/410 only when classification and HTTP evidence agree.

        A diagnostic can mention an issue number or a reason phrase without
        reporting a response. Some sources only retain the labeled message.
        """
        if self.status not in (404, 410):
            return None
        response = self.response_status
        if response is None:
            response = _response_status(str(self))
        return self.status if response == self.status else None


class GitHubTransportError(GitHubError):
    """A transport-level failure (the gh subprocess could not be run or did
    not answer in time), as opposed to a hard GraphQL validation or
    schema-drift error, which keeps the plain GitHubError shape. Only this
    class (plus the named HTTP statuses) degrades a GraphQL run to REST
    (issue #65 AC3): a statusless validation error must stay fatal so a
    schema drift can never be mistaken for an unavailable endpoint."""


class ListingShiftedError(RuntimeError):
    """The issues listing's sort order shifted across a page boundary during
    one walk (issue #65 AC1): the boundary verification re-read the page
    just served and its item set changed. The sync layer answers with
    another pass over the window; nothing about the run has failed."""


def _wire_failure(stderr: str) -> bool:
    """Recognize interrupted reads without treating a request URL as a status."""
    text = stderr.strip().lower().removeprefix("gh: ")
    if text in {
        "unexpected eof", "error reading response body: unexpected eof",
        "tls handshake timeout", "net/http: tls handshake timeout",
    }:
        return True
    return re.fullmatch(
        r'(?:get|post) "?https?://[^"\s]+"?: (?:net/http: )?(?:tls handshake timeout|unexpected eof)',
        text,
    ) is not None


def _status_from_stderr(stderr: str) -> int | None:
    text = stderr.lower()
    # Digit matches are anchored: a "404"/"403" inside a larger number (an
    # issue number, a URL, a request id) must not drive classification — the
    # missing-item decisions require separate HTTP evidence. The 429 arm runs FIRST
    # because GitHub reports primary and secondary rate limits as HTTP 403
    # with a "rate limit" phrase: the phrase must win there or the rate
    # budget/retry machinery never engages (final critic round 1). After it,
    # an authoritative status context (HTTP <code> / status code <code>)
    # outranks every phrase or bare-digit arm: the classified codes return
    # themselves, and any UNCLASSIFIED code (a transient 5xx on a URL that
    # merely contains "404", issue #97) returns None — an unclassified
    # status is retryable runtime noise, never a durable 404/410 verdict
    # driven by a bare digit inside the request URL. A bare "429 Too Many
    # Requests" still classifies through its reason phrase.
    if (
        re.search(
            r"\bhttp(?:/\d+(?:\.\d+)?)?\s*:?\s*429\b"
            r"|\bstatus(?:\s+code)?\s*[:=]?\s*429\b",
            text,
        )
        or "rate limit" in text
        or "secondary rate" in text
        or "too many requests" in text
    ):
        return 429
    code = _response_status(text)
    if code is not None:
        return code if code in (401, 403, 404, 410, 429) else None
    if _wire_failure(text):
        return None
    if re.search(r"\b403\b", text) or "forbidden" in text:
        return 403
    if re.search(r"\b404\b", text) or "not found" in text:
        return 404
    if re.search(r"\b410\b", text) or re.search(r"\bgone\b", text):
        return 410
    if re.search(r"\b401\b", text) or "unauthorized" in text:
        return 401
    return None


def _response_status(text: str) -> int | None:
    """Parse an explicit HTTP status independently of the sync verdict."""
    match = re.search(
        r"\b(?:http(?:/\d+(?:\.\d+)?)?|status(?:\s+code)?)\s*[:=]?\s*"
        r"(\d{3})\b",
        text,
        flags=re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


class _EmptyReadResponse(GitHubError):
    """A JSON read returned no response body or error detail."""


class _TransientReadExhausted(GitHubError):
    """A required read used its retry budget. Outer scopes propagate it."""

    def __init__(self, exc: GitHubError) -> None:
        super().__init__(str(exc), status=exc.status, response_status=exc.response_status)


def _transient_read_status(exc: GitHubError) -> int | None:
    """Return a transient HTTP status, or zero for a recognized wire failure."""
    if isinstance(exc, _TransientReadExhausted) or exc.status == 429:
        return None
    if isinstance(exc, _EmptyReadResponse):
        return 0
    status = exc.response_status or _response_status(str(exc))
    if status is not None:
        return status if status in (502, 503, 504) else None
    return 0 if _wire_failure(str(exc)) else None


class _ReadRetryBudget:
    """Own at most two short waits for one required operation."""

    def __init__(self, delays: tuple[int, ...] = (1, 2)) -> None:
        self._delays = iter(delays)

    def wait(self, exc: GitHubError) -> bool:
        if _transient_read_status(exc) is None:
            return False
        delay = next(self._delays, None)
        if delay is None:
            raise _TransientReadExhausted(exc) from exc
        time.sleep(delay)
        return True


def _retry_required_read(read, *args, delays: tuple[int, ...] = (1, 2)):
    budget = _ReadRetryBudget(delays)
    while True:
        try:
            return read(*args)
        except GitHubError as exc:
            if not budget.wait(exc):
                raise


class GitHubSource(Protocol):
    def list_issues(self, since: str | None) -> Iterator[list[dict] | dict]: ...
    def get_pull(self, number: int) -> dict: ...
    def list_issue_comments(self, number: int) -> list[dict]: ...
    def list_reviews(self, number: int) -> list[dict]: ...
    def list_review_comments(self, number: int) -> list[dict]: ...
    def list_pr_files(self, number: int) -> list[dict]: ...
    def list_releases(self) -> list[dict]: ...


class GhApiSource:
    """Talks to GitHub through the `gh` CLI. No tokens stored here."""

    def __init__(self, owner: str, repo: str, gh_bin: str = "gh") -> None:
        slug = validate_slug(f"{owner}/{repo}")
        self.owner, self.repo = slug.split("/", 1)
        self.gh_bin = gh_bin
        self.slug = slug

    def _api(
        self, path: str, paginate: bool = False, _enrich_rate: bool = True,
        *, expect_body: bool = False,
    ) -> object:
        if ".." in path or path.startswith(("/", "-")):
            raise GitHubError(f"refusing API path: {path!r}")
        cmd = [self.gh_bin, "api", path]
        if paginate:
            cmd.append("--paginate")
        # The rate-budget probe's answer must be RFC-valid before enrichment
        # (issue #86): read its raw BYTES and decode strictly, so an invalid
        # UTF-8 sequence cannot be repaired into parseable text by the
        # transport's errors="replace" before the JSON decoder sees it.
        # Every other path keeps the lenient text decode unchanged.
        strict_bytes = path == "rate_limit"
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                **({} if strict_bytes else {"encoding": "utf-8", "errors": "replace"}),
                timeout=GH_TIMEOUT_S,
            )
        except FileNotFoundError as exc:
            # Typed (issue #65 AC3): a subprocess that could not be launched
            # is a TRANSPORT failure, so a GraphQL run over this transport
            # degrades to REST instead of aborting — REST uses the same
            # binary and will report its own honest failure if it is truly
            # missing, but a gh that answers one call and hangs on another
            # must not kill the run.
            raise GitHubTransportError(
                "gh CLI not found. Install GitHub CLI and authenticate with gh auth login."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise GitHubTransportError(
                f"gh api timed out after {GH_TIMEOUT_S}s: {path}"
            ) from exc
        except OSError as exc:
            # Every OTHER launch failure — a non-executable file
            # (PermissionError / EACCES on POSIX, WinError 193 on
            # Windows), ENOEXEC, a vanished binary between check and exec —
            # is still a TRANSPORT failure (PR #76 review PRR-021): the
            # typed class is what carries it into the degradation ladder,
            # and a raw OSError bypasses GitHubError entirely. FileNotFoundError
            # above keeps its specific message.
            raise GitHubTransportError(
                f"gh CLI could not be launched: {exc}"
            ) from exc
        if expect_body and not proc.stdout.strip() and (
            proc.returncode == 0 or not proc.stderr.strip()
        ):
            raise _EmptyReadResponse("gh api returned no response body")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "gh api failed")
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            err = err.strip()
            exc = GitHubError(
                err, status=_status_from_stderr(err), response_status=_response_status(err)
            )
            if _enrich_rate:
                exc = self._with_rate_budget(exc)
            raise exc
        if strict_bytes:
            # The rate-budget probe's answer must be RFC-valid before
            # enrichment (issue #86): strict UTF-8 decode of the RAW bytes
            # (no errors="replace" repair, no strip() normalization) plus
            # rejection of the non-standard JSON constants (NaN/Infinity —
            # RFC 8259 §6), so a malformed or hostile probe answer fails
            # the decode instead of slipping past the field guards. Every
            # other path keeps the lenient text decode unchanged.
            try:
                raw_text = proc.stdout.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    f"rate_limit probe answer is not valid UTF-8: {exc}"
                ) from exc
            except AttributeError as exc:
                raise TypeError(
                    "rate_limit probe path requires raw-bytes transport "
                    "(subprocess.run without encoding=); got decoded text"
                ) from exc
            return json.loads(raw_text, parse_constant=_reject_nonstandard_constant)
        text = proc.stdout.strip()
        if not text:
            return []
        if paginate and text.startswith("["):
            chunks: list[object] = []
            decoder = json.JSONDecoder()
            idx = 0
            while idx < len(text):
                while idx < len(text) and text[idx].isspace():
                    idx += 1
                if idx >= len(text):
                    break
                obj, end = decoder.raw_decode(text, idx)
                chunks.append(obj)
                idx = end
            merged: list[object] = []
            for chunk in chunks:
                if isinstance(chunk, list):
                    merged.extend(chunk)
                else:
                    merged.append(chunk)
            return merged
        return json.loads(text)

    def _with_rate_budget(self, exc: GitHubError) -> GitHubError:
        """Attach the machine-readable budget to a truly exhausted core limit
        (issue #5): the stderr classifier puts every rate-limit flavor in the
        429 class, so only a probe-reported `remaining == 0` qualifies — a
        non-zero budget means the failure is not the core limit and stays
        unenriched, and plain 403s (permissions, SSO) never get here. The
        `rate_limit` endpoint is exempt from the REST budget; a probe failure
        keeps the original error (fail-fast as before). The probe answer is
        untrusted beyond that single purpose (issue #86): a malformed or
        hostile response — a parse failure (JSONDecodeError, over-limit
        integers, deep nesting), a non-standard constant, a bool/fractional
        `remaining`, an unrepresentable `reset` — leaves the original error
        untouched, and nothing is assigned to it until every conversion of
        the enrichment has succeeded."""
        if exc.status != 429:
            return exc
        try:
            data = self._api("rate_limit", _enrich_rate=False)
        except (GitHubError, ValueError, RecursionError):
            return exc
        resources = data.get("resources") if isinstance(data, dict) else None
        # The probe answer must be trusted only shape by shape: `resources`
        # itself is guarded like every other hop (a wrong-typed value used
        # to escape the chained .get as AttributeError, replacing the
        # original 429 with a traceback — PR #83 review F-M2a/FB-004).
        core = resources.get("core") if isinstance(resources, dict) else None
        if not isinstance(core, dict):
            return exc
        remaining = core.get("remaining")
        reset = core.get("reset")
        # bool is an int subclass and NaN compares unequal to itself; a
        # hostile/buggy value must never crash the enrichment path (that
        # would replace the original 429), so anything unrepresentable keeps
        # the original error. `remaining` is type-tested like `reset`
        # (issue #86): a value-only check read False as exhausted because
        # bool is an int subclass, and a fractional remaining is not a
        # well-formed exhausted budget (GitHub reports integers).
        if (
            not isinstance(remaining, int)
            or isinstance(remaining, bool)
            or remaining != 0
            or isinstance(reset, bool)
            or not isinstance(reset, (int, float))
            or reset != reset
        ):
            return exc
        try:
            # Compute BEFORE assigning (issue #86): assigning `remaining`
            # first left a partially enriched exception behind when the
            # reset conversion raised.
            reset_iso = datetime.fromtimestamp(
                float(reset), tz=timezone.utc
            ).strftime(_ISO_Z)
        except (OverflowError, OSError, ValueError):
            return exc
        exc.rate_limit_remaining = 0
        exc.rate_limit_reset = reset_iso
        return exc

    def list_issues(self, since: str | None) -> Iterator[list[dict]]:
        """Stream the issues listing one page per `gh` call (issue #5 AC1).

        The sync layer commits each page before the next is fetched, so a
        failure mid-listing keeps everything already delivered instead of
        discarding the whole buffered listing. Yields pages (lists as
        delivered, including a non-dict ELEMENT: issue #88 records and pins
        a malformed row instead of silently filtering it out here); the
        item-or-page yield contract is documented in the GitHubSource
        protocol.

        Boundary verification (issue #65 AC1): after each FULL page is
        served, the same page is re-requested once and the item-number sets
        are compared (non-dict elements cannot contribute a number on either
        side). A difference means the sort=updated&direction=asc
        order shifted during the walk — an updated mover, a deleted mover,
        or a same-timestamp reorder across the boundary — which is exactly
        the shape that makes the next page's fixed offset skip a live item.
        The mismatch raises ListingShiftedError, which the sync layer
        answers with another pass over the window. A short page ends the
        walk (nothing follows it, so no boundary can be crossed)."""
        qs = "state=all&per_page=100&sort=updated&direction=asc"
        if since:
            qs += f"&since={quote(str(since), safe=':-')}"
        page = 1
        while True:
            data = self._api(f"repos/{self.slug}/issues?{qs}&page={page}", expect_body=True)
            if not isinstance(data, list):
                raise GitHubError("unexpected issues payload")
            # Issue #88: yield the page AS DELIVERED. A non-dict element is a
            # malformed listing row the sync must record and pin its recovery
            # floor for; filtering it here removed it before any validation
            # could see it.
            if data:
                yield data
            if len(data) < ISSUES_PAGE_SIZE:
                return
            # Verify this page against a fresh read before walking on: the
            # page just served is the boundary the next page's offset is
            # measured from.
            check = self._api(f"repos/{self.slug}/issues?{qs}&page={page}", expect_body=True)
            if not isinstance(check, list):
                raise GitHubError("unexpected issues payload")
            if {repr(item.get("number")) for item in check if isinstance(item, dict)} != {
                repr(item.get("number")) for item in data if isinstance(item, dict)
            }:
                raise ListingShiftedError(
                    f"listing order shifted across page {page} during the walk"
                )
            page += 1

    def get_pull(self, number: int) -> dict:
        data = self._api(f"repos/{self.slug}/pulls/{int(number)}")
        if not isinstance(data, dict):
            raise GitHubError(f"unexpected pull payload for #{number}")
        return data

    def canonical_repository(self) -> str:
        """Resolve a possible rename independently of a redirected issue."""
        data = self._api(f"repos/{self.slug}")
        full = data.get("full_name") if isinstance(data, dict) else None
        if isinstance(full, str):
            try:
                return validate_slug(full)
            except RepoError:
                pass
        raise GitHubError("repository response did not identify its full_name")

    def probe_repository(self) -> bool:
        """ONE repository-level read: is this repository readable at all?

        The disambiguator between "every requested item is gone" and "the
        repository is unreachable" (issue #66 AC5): a private, renamed or
        deleted repository answers 404 for every item path exactly the way
        genuinely-deleted items do, so a per-item verdict built from that
        pattern alone would fabricate deletions out of an access failure.
        A 200 means readable. Only a confirmed HTTP 404 or 410 means it
        is unreadable. Unconfirmed missing responses and other errors propagate,
        and the caller reports it instead of guessing."""
        try:
            data = self._api(f"repos/{self.slug}")
        except GitHubError as exc:
            if exc.confirmed_missing_status is not None:
                return False
            raise
        return isinstance(data, dict)

    def get_issues(self, numbers: list[int]) -> dict[int, tuple[dict | None, int | None]]:
        """Issue-list payloads for exact numbers (sync --numbers, issue #23).

        Same endpoint family as the listing (`GET /issues/{n}`), so the
        payload identity the watermark contract depends on — issue-list `id`
        and `updated_at`, the `pull_request` marker, labels — is preserved
        verbatim. A missing number maps to `(None, status)` — the REAL HTTP
        status (404 or 410) is carried so the recorded deletion reason never
        asserts a status the request did not return — and never aborts the
        remaining numbers; any other error propagates. A non-dict payload is
        `(None, None)` (unknown, not a 404). GraphQLSource inherits this
        unchanged: GraphQL stays confined to bulk children."""
        out: dict[int, tuple[dict | None, int | None]] = {}
        for number in numbers:
            try:
                data = self._api(f"repos/{self.slug}/issues/{int(number)}")
            except GitHubError as exc:
                missing_status = exc.confirmed_missing_status
                if missing_status is not None:
                    out[int(number)] = (None, missing_status)
                    continue
                raise
            out[int(number)] = (data if isinstance(data, dict) else None,
                                200 if isinstance(data, dict) else None)
        return out

    def list_issue_comments(self, number: int) -> list[dict]:
        data = self._api(
            f"repos/{self.slug}/issues/{int(number)}/comments?per_page=100",
            paginate=True, expect_body=True,
        )
        return list(data) if isinstance(data, list) else []

    def list_reviews(self, number: int) -> list[dict]:
        data = self._api(
            f"repos/{self.slug}/pulls/{int(number)}/reviews?per_page=100",
            paginate=True,
        )
        return list(data) if isinstance(data, list) else []

    def list_review_comments(self, number: int) -> list[dict]:
        data = self._api(
            f"repos/{self.slug}/pulls/{int(number)}/comments?per_page=100",
            paginate=True,
        )
        return list(data) if isinstance(data, list) else []

    def list_pr_files(self, number: int) -> list[dict]:
        data = self._api(
            f"repos/{self.slug}/pulls/{int(number)}/files?per_page=100",
            paginate=True,
        )
        return list(data) if isinstance(data, list) else []

    def list_releases(self) -> list[dict]:
        data = self._api(
            f"repos/{self.slug}/releases?per_page=100",
            paginate=True,
        )
        return list(data) if isinstance(data, list) else []
