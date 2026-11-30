from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fixtures import scrubbed_env
from zaxbygraph.github import (
    GitHubError,
    GitHubTransportError,
    GhApiSource,
    _status_from_stderr,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Raw UTF-8 bytes from `gh api` carry the exact characters named in issue #1
#: AC1: "ā" (U+0101, invalid in cp1252 as \x81), "—" (U+2014), "🚀" (U+1F680).
PAYLOAD = [
    {
        "id": 90001,
        "number": 1,
        "title": "Crash \U0001f680 起動",
        "body": "macron \u0101 em dash \u2014 rocket \U0001f680",
        "state": "open",
        "user": {"login": "alice"},
        "labels": [],
        "comments": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:01Z",
        "html_url": "https://github.com/acme/forgegate/issues/1",
        "url": "https://api.github.com/repos/acme/forgegate/issues/1",
    }
]

#: The fake `gh` is shell-free: gh_bin=sys.executable plus a script literally
#: named `api` in the probe's cwd, so `python api 'repos/...?a=1&b=2'` reaches
#: Python argv intact (a .cmd shim would let cmd.exe re-parse `&` as a command
#: separator; the real gh.exe is spawned by CreateProcess and never sees a
#: shell). The payload lives in a file so no escaping hazard exists.
FAKE_API_SCRIPT = (
    "import pathlib, sys\n"
    "sys.stdout.buffer.write("
    "pathlib.Path(__file__).with_name('payload.json').read_bytes())\n"
)

PROBE = """
import json, os, pathlib, sys
sys.path.insert(0, {src!r})
os.chdir({cwd!r})
# The probe only discriminates the pre-fix decode defect when the child's
# effective stdio/ANSI codec is NOT UTF-8-capable. On hosts where it is
# (e.g. Windows system-wide UTF-8 codepage), even text=True would decode
# cleanly, so report that instead of passing vacuously.
import locale
effective = (locale.getpreferredencoding(False) or "").lower()
if effective.replace("-", "") in ("utf8", "utf8mb4") or effective == "cp65001":
    print("SKIP_HOSTILE_LOCALE_ABSENT:" + effective)
    raise SystemExit(0)
from zaxbygraph.github import GhApiSource
src = GhApiSource("acme", "forgegate", gh_bin=sys.executable)
# list_issues yields PAGES (issue #5): flatten for the payload assertions.
items = [item for page in src.list_issues(None) for item in page]
expected = json.loads(pathlib.Path("payload.json").read_text(encoding="utf-8"))
assert len(items) == 1, "expected 1 item, got %d" % len(items)
assert items[0]["title"] == expected[0]["title"], "title mismatch: %r" % items[0]["title"]
assert items[0]["body"] == expected[0]["body"], "body mismatch: %r" % items[0]["body"]
print("ROUNDTRIP_OK")
"""


class GhDecodeTests(unittest.TestCase):
    def test_utf8_payload_roundtrips_under_cp1252_locale(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            cwd = Path(td)
            (cwd / "payload.json").write_bytes(
                json.dumps(PAYLOAD, ensure_ascii=False).encode("utf-8")
            )
            (cwd / "api").write_text(FAKE_API_SCRIPT, encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8=0",
                    "-c",
                    PROBE.format(src=str(REPO_ROOT / "src"), cwd=str(cwd)),
                ],
                capture_output=True,
                env=scrubbed_env(),
                cwd=str(cwd),
            )
        self.assertEqual(
            proc.returncode,
            0,
            "probe failed\nstdout=%r\nstderr=%r" % (proc.stdout, proc.stderr),
        )
        if proc.stdout.startswith(b"SKIP_HOSTILE_LOCALE_ABSENT:"):
            self.skipTest(
                "probe child locale is UTF-8-capable (%s); the pre-fix decode "
                "defect cannot be exercised on this host"
                % proc.stdout.decode("utf-8").split(":", 1)[1].strip()
            )
        self.assertIn(b"ROUNDTRIP_OK", proc.stdout)


class StatusClassifierTests(unittest.TestCase):
    """The stderr classifier must classify 410 Gone so the sync layer's
    deletion marking (status in (404, 410)) is reachable from the real
    transport, not only from hand-built errors."""

    def test_410_gone_is_classified(self) -> None:
        self.assertEqual(_status_from_stderr("gh: HTTP 410 Gone (api.github.com)"), 410)
        self.assertEqual(_status_from_stderr("gh: This item is gone"), 410)

    def test_older_classifications_unchanged(self) -> None:
        self.assertEqual(_status_from_stderr("gh: HTTP 404 Not Found"), 404)
        self.assertEqual(_status_from_stderr("gh: HTTP 403 Forbidden"), 403)
        self.assertEqual(_status_from_stderr("API rate limit exceeded"), 429)
        self.assertEqual(_status_from_stderr("HTTP 502 Bad Gateway"), None)


class StreamingListingTests(unittest.TestCase):
    """Guardrail for the issue #5 defect class (buffered all-or-nothing
    listing): a failure after page k must not take pages 1..k down with it.
    Each fake-gh invocation serves one page; invocation 2 dies with a 502, so
    the iterator must deliver page 1 BEFORE the error surfaces."""

    def test_page_yields_before_later_page_fails(self) -> None:
        # A full page (100 items) makes the source fetch page 2; the fake
        # dies there, so page 1 must already have been delivered.
        page1 = [{"id": n, "number": n, "title": f"item {n}"} for n in range(1, 101)]
        script = "\n".join([
            "import json, pathlib, sys",
            "d = pathlib.Path(__file__).parent",
            "n = d / 'invocations.txt'",
            "count = int(n.read_text()) if n.exists() else 0",
            "n.write_text(str(count + 1))",
            "if count == 0:",
            "    print(json.dumps(json.load(d.joinpath('page1.json').open())))",
            "else:",
            "    print('gh: HTTP 502 Bad Gateway (fetching page 2)', file=sys.stderr)",
            "    raise SystemExit(1)",
        ])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            cwd = Path(td)
            (cwd / "api").write_text(script, encoding="utf-8")
            (cwd / "page1.json").write_text(json.dumps(page1), encoding="utf-8")
            src = GhApiSource("acme", "forgegate", gh_bin=sys.executable)
            prev = Path.cwd()
            os.chdir(cwd)
            pages: list = []
            try:
                with self.assertRaises(GitHubError) as ctx:
                    for page in src.list_issues(None):
                        pages.append(page)
            finally:
                os.chdir(prev)
        self.assertIn("502", str(ctx.exception))
        self.assertEqual(len(pages), 1, f"pages delivered before the failure: {len(pages)}")
        self.assertEqual(len(pages[0]), 100)



class TransportTypingTests(unittest.TestCase):
    """Issue #65 AC3: a subprocess that could not be launched or did not
    answer in time is a TYPED transport failure — the class (plus the named
    HTTP statuses) that lets a GraphQL run degrade to REST. A plain
    `GitHubError` here would leave a missing or hung `gh` fatal to a run
    that could have finished over the per-item path."""

    _MISSING = "zaxbygraph-definitely-not-a-real-gh-binary"

    def test_launch_failure_is_typed_on_the_rest_path(self) -> None:
        src = GhApiSource("acme", "forgegate", gh_bin=self._MISSING)
        with self.assertRaises(GitHubTransportError):
            src._api("repos/acme/forgegate")

    def test_launch_failure_is_typed_on_the_graphql_path(self) -> None:
        from zaxbygraph.graphql import GraphQLSource

        src = GraphQLSource("acme", "forgegate", gh_bin=self._MISSING)
        with self.assertRaises(GitHubTransportError):
            src._graphql("query { viewer { login } }")

    def test_only_the_typed_class_degrades(self) -> None:
        from zaxbygraph.sync import _degradable_error

        self.assertTrue(
            _degradable_error(GitHubTransportError("gh api graphql timed out")),
            "a typed transport failure is the degradable shape",
        )
        self.assertFalse(
            _degradable_error(GitHubError("Field 'x' doesn't exist")),
            "a statusless validation error must stay fatal so a schema"
            " drift can never be mistaken for an unavailable endpoint",
        )
        self.assertFalse(
            _degradable_error(GitHubError("rate limited", status=429)),
            "a rate window is a retry, never a degradation",
        )

    def test_401_and_404_are_degradable_statuses(self) -> None:
        """The documented degradable set is 401/403/404 (issue #65 AC3,
        README): only 403 had a positive test, so removing 401 or 404 from
        `_degradable_error` passed the whole suite (PR #76 review PRR-025).
        A bad credential (401) or a moved endpoint (404) must degrade to
        REST, not abort the run."""
        from zaxbygraph.sync import _degradable_error

        for status in (401, 404):
            self.assertTrue(
                _degradable_error(GitHubError(f"gh: HTTP {status}", status=status)),
                f"HTTP {status} is a documented degradable status",
            )

    def test_timeout_is_typed_on_both_paths(self) -> None:
        """A hung `gh` (TimeoutExpired) must be GitHubTransportError on BOTH
        the REST and GraphQL paths — the launch-failure tests never reach
        the timeout handler, so re-typing it to a plain GitHubError passed
        the suite (PR #76 review PRR-026)."""
        import subprocess as _sp
        from unittest.mock import patch as _patch

        src = GhApiSource("acme", "forgegate")
        with _patch(
            "zaxbygraph.github.subprocess.run",
            side_effect=_sp.TimeoutExpired(cmd=["gh"], timeout=1),
        ):
            with self.assertRaises(GitHubTransportError):
                src._api("repos/acme/forgegate")

        from zaxbygraph.graphql import GraphQLSource

        gql = GraphQLSource("acme", "forgegate")
        with _patch(
            "zaxbygraph.graphql.subprocess.run",
            side_effect=_sp.TimeoutExpired(cmd=["gh"], timeout=1),
        ):
            with self.assertRaises(GitHubTransportError):
                gql._graphql("query { viewer { login } }")


class TestStatusFromStderr(unittest.TestCase):
    """#89 AC1/AC2: the 429 verdict is word-boundary anchored like its
    siblings, and the genuine rate-limit shapes still classify as 429.

    `_status_from_stderr`'s own comment states the invariant -- a bare
    status inside a larger number (an issue number, a URL, a request id)
    must not drive classification, because the 404/410 verdicts durably flip
    items.state. The 429 branch was the one branch that tested an unanchored
    substring, checked FIRST, so any digit run embedding 429 shadowed a real
    403/404/410/401.

    RED at e6c8f41: `issue 1429 not found (HTTP 404)` classifies as 429.
    GREEN after anchoring; the phrase-based rate-limit verdicts (AC2) stay.
    """

    def test_embedded_429_digits_do_not_classify(self) -> None:
        embedded = _status_from_stderr("gh: issue 1429 not found (HTTP 404)")
        self.assertEqual(
            embedded, 404,
            "a 429 digit run inside an issue number must not shadow the"
            f" anchored 404 verdict; got {embedded!r}",
        )
        forbidden = _status_from_stderr(
            "gh: HTTP 403: forbidden talking about issue 4291"
        )
        self.assertEqual(
            forbidden, 403,
            "a 429 digit run inside an issue number must not shadow the"
            f" anchored 403 verdict; got {forbidden!r}",
        )

    def test_real_rate_limits_still_classify(self) -> None:
        # A plain loop, not subTest: pytest can report a test whose failures
        # all sit inside subTests as PASSED, which would make this pin mute.
        for text in (
            "gh: HTTP 429: too many requests",
            "gh: API rate limit exceeded for 1.2.3.4",
            "gh: You have exceeded a secondary rate limit",
        ):
            got = _status_from_stderr(text)
            self.assertEqual(
                got, 429,
                f"a genuine rate-limit stderr must still classify 429;"
                f" {text!r} answered {got!r}",
            )


if __name__ == "__main__":
    unittest.main()


class RateLimitContextPrecedenceTests(unittest.TestCase):
    """Final-critic round-1 pins (trace 101-97-99-102-correctness-cluster):
    GitHub reports primary/secondary rate limits as HTTP 403 with a "rate
    limit" phrase — the phrase arm must win BEFORE any authoritative-status
    context, or _with_rate_budget/_call_with_rate_retry never engage; and an
    authoritative status context for an UNCLASSIFIED code must return that
    code (retryable runtime) instead of letting a bare digit classify it as
    a durable 404/410."""

    def test_rate_limit_phrase_beats_http_403_context(self) -> None:
        for text in (
            "gh: API rate limit exceeded for user ID 123. (HTTP 403)",
            "gh: You have exceeded a secondary rate limit. (HTTP 403)",
            "gh: Server Error (HTTP 403): secondary rate limit exceeded",
        ):
            self.assertEqual(
                _status_from_stderr(text), 429,
                f"rate-limit phrase with an HTTP 403 context must stay 429"
                f" so the rate retry sleeps: {text!r}")

    def test_unclassified_authoritative_status_is_not_a_verdict(self) -> None:
        """An authoritative UNCLASSIFIED code returns None and suppresses the
        bare-digit arms, so a transient 5xx on a URL containing '#404' or
        'issue 410' never durably deletes the named item."""
        for text in (
            "gh: HTTP 502: Bad Gateway"
            " (https://api.github.com/repos/o/r/issues/404)",
            "gh: HTTP 422: Unprocessable Entity"
            " (https://api.github.com/repos/o/r/issues/410)",
            "gh: Server Error (HTTP 500) issue 410",
        ):
            self.assertIsNone(
                _status_from_stderr(text),
                f"an authoritative unclassified status must suppress the"
                f" bare-digit 404/410 arms (retryable, no durable verdict):"
                f" {text!r}")
