"""Acceptance checks for issue #97 - an authoritative HTTP status outranks an
incidental item number when the stderr classifier decides what a GitHub
failure was.

The classifier (``zaxbygraph.github._status_from_stderr``) reads bare
word-bounded digits, so a 403/404/410/401 that happens to be an ITEM number
shadows the status the transport actually reported. The 404/410 verdicts
durably flip ``items.state`` to ``deleted``/``transferred``, so a shadowed
status is a data-integrity defect, not a cosmetic one.

Every leg drives a REAL production seam:

* the REST transport (``GhApiSource._api``) with the ``gh`` subprocess
  stubbed in-process - the error and its status are produced by production
  code, not by the test;
* the GraphQL transport (``GraphQLSource.fetch_children`` -> ``_graphql``)
  the same way;
* the sync item-gone path (``sync_repo`` + a source whose per-item fetch
  fails through the real REST transport), so the check asserts the item's
  stored STATE, not an error attribute.

RED at base (717088f) for the four discriminating legs; the phrase-only leg
is a PRESERVING floor - GREEN at base and GREEN after the fix.

No network, no credentials, no live ``gh``: the subprocess is stubbed, and
the package under test is asserted to be this tree.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import zaxbygraph  # noqa: E402
from fixtures import REPO, FakeGitHubSource, issue  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.github import GhApiSource, GitHubError  # noqa: E402
from zaxbygraph.graphql import GraphQLSource  # noqa: E402
from zaxbygraph.sync import SyncError, sync_repo  # noqa: E402

#: The classifier's job for issue #97.
_TAG = "issue #97"


def setUpModule() -> None:
    """Fail closed if the imported package is not the tree under test."""
    imported = Path(zaxbygraph.__file__).resolve()
    expected = (ROOT / "src" / "zaxbygraph" / "__init__.py").resolve()
    if imported != expected:
        raise AssertionError(
            "imported zaxbygraph is %s, not the tree under test %s"
            % (imported, expected)
        )


def _gh_stub(stderr_text: str = "", stdout: str = "", returncode: int = 1):
    """A stand-in for ``subprocess.run`` that answers the way ``gh`` does.

    The rate-budget probe endpoint answers a healthy budget so the 429
    enrichment path is exercised without spawning anything; every other
    call answers the requested failure.
    """

    def fake_run(cmd, *args, **kwargs):
        parts = [str(part) for part in cmd]
        if "rate_limit" in parts:
            return subprocess.CompletedProcess(
                parts,
                0,
                stdout=json.dumps(
                    {"resources": {"core": {"remaining": 42, "reset": 0}}}
                ).encode("utf-8"),
                stderr=b"",
            )
        return subprocess.CompletedProcess(
            parts, returncode, stdout=stdout, stderr=stderr_text
        )

    return fake_run


class _GoneSource(FakeGitHubSource):
    """A source whose per-item comments fetch fails the way ``gh`` reports a
    deleted item.

    The failure is produced by the REAL REST transport (the ``gh`` subprocess
    is stubbed), so the error's status is derived by production code - the
    test never classifies anything itself.
    """

    def __init__(self, stderr_text: str) -> None:
        super().__init__()
        self.stderr_text = stderr_text
        self.rest = GhApiSource("acme", "forgegate")

    def list_issue_comments(self, number: int) -> list[dict]:
        with mock.patch("subprocess.run", _gh_stub(stderr_text=self.stderr_text)):
            return self.rest._api(
                f"repos/acme/forgegate/issues/{number}/comments"
            )


class StatusPrecedenceTests(unittest.TestCase):
    """The status a transport reports outranks a digit that is an item
    number; phrase-only legacy errors keep their classification."""

    def _rest_failure(self, stderr_text: str) -> GitHubError:
        """The GitHubError the real REST transport raises for this stderr."""
        source = GhApiSource("acme", "forgegate")
        with mock.patch("subprocess.run", _gh_stub(stderr_text=stderr_text)):
            with self.assertRaises(GitHubError) as ctx:
                source._api("repos/acme/forgegate/issues/403/comments")
        return ctx.exception

    def test_authoritative_404_beats_incidental_403(self) -> None:
        """An HTTP 404 in the error text is the status; a 403 that is only an
        item number must not shadow it.

        The status context is spelled the way the CLI spells it: "HTTP 404"
        and "status code 404" (the two spellings the classifier already
        accepts for 429).
        """
        shapes = (
            "gh: issue 403 not found (HTTP 404)",
            "gh: Could not resolve to an Issue or PullRequest with the number"
            " of 403. (HTTP 404)",
            "gh: HTTP 404: Not Found"
            " (https://api.github.com/repos/acme/forgegate/issues/403)",
            "gh: status code 404 (issue 403)",
        )
        for text in shapes:
            exc = self._rest_failure(text)
            self.assertEqual(
                exc.status,
                404,
                f"{_TAG}: an authoritative HTTP 404 must outrank an incidental"
                f" 403 item number, got status {exc.status!r} for {text!r}",
            )

    def test_authoritative_401_beats_incidental_404_or_410(self) -> None:
        """An HTTP 401 is the status; a 404 or 410 that is only an item
        number must not shadow it."""
        shapes = (
            "gh: HTTP 401: unauthorized talking about issue 404",
            "gh: issue 410 not found (HTTP 401)",
            "gh: HTTP 401 Unauthorized"
            " (https://api.github.com/repos/acme/forgegate/issues/410)",
        )
        for text in shapes:
            exc = self._rest_failure(text)
            self.assertEqual(
                exc.status,
                401,
                f"{_TAG}: an authoritative HTTP 401 must outrank an incidental"
                f" 404/410 item number, got status {exc.status!r} for {text!r}",
            )

    def test_phrase_only_errors_keep_legacy_classification(self) -> None:
        """PRESERVING floor: an error that names a status only in words (no
        status digits at all) still classifies exactly as it always did."""
        shapes = (
            ("gh: not found", 404),
            ("gh: This item is gone", 410),
            ("gh: forbidden", 403),
            ("gh: unauthorized", 401),
            ("gh: API rate limit exceeded", 429),
        )
        for text, expected in shapes:
            exc = self._rest_failure(text)
            self.assertEqual(
                exc.status,
                expected,
                f"{_TAG}: a phrase-only legacy error must keep its"
                f" classification, got status {exc.status!r} for {text!r}",
            )

    def test_rest_and_graphql_transports_carry_authoritative_status(self) -> None:
        """Both transports raise GitHubError carrying the authoritative
        status - REST and GraphQL alike."""
        text = "gh: HTTP 410: gone (issue 404)"

        rest_source = GhApiSource("acme", "forgegate")
        with mock.patch("subprocess.run", _gh_stub(stderr_text=text)):
            with self.assertRaises(GitHubError) as rest_ctx:
                rest_source._api("repos/acme/forgegate/issues/403/comments")
        self.assertIsInstance(rest_ctx.exception, GitHubError)
        self.assertEqual(
            rest_ctx.exception.status,
            410,
            f"{_TAG}: the REST transport must carry the authoritative status"
            f" 410, got {rest_ctx.exception.status!r} for {text!r}",
        )

        graphql_source = GraphQLSource("acme", "forgegate")
        with mock.patch("subprocess.run", _gh_stub(stderr_text=text)):
            with self.assertRaises(GitHubError) as gql_ctx:
                graphql_source.fetch_children([{"number": 403}])
        self.assertIsInstance(gql_ctx.exception, GitHubError)
        self.assertEqual(
            gql_ctx.exception.status,
            410,
            f"{_TAG}: the GraphQL transport must carry the authoritative"
            f" status 410, got {gql_ctx.exception.status!r} for {text!r}",
        )

    def test_statusless_detail_failure_preserves_existing_availability(self) -> None:
        """Unconfirmed missing-status hints cannot make a stored item unavailable."""
        cases = (
            (404, "gh: request for issue 404 failed unexpectedly"),
            (410, "gh: request for issue 410 failed unexpectedly"),
            (403, "gh: lookup not found"),  # Item #403, with no HTTP status in the text.
        )
        for number, stderr_text in cases:
            with self.subTest(stderr=stderr_text), tempfile.TemporaryDirectory() as td:
                conn = connect(Path(td) / "history.db")
                try:
                    init_schema(conn)
                    initial = FakeGitHubSource()
                    record = issue(number, title="existing item", comments=1)
                    initial.add_issue(record)
                    sync_repo(conn, initial, REPO)
                    before = conn.execute(
                        "SELECT state, state_reason FROM items WHERE repo = ? AND number = ?",
                        (REPO, number),
                    ).fetchone()
                    self.assertIsNotNone(before)
                    self.assertEqual(before["state"], "open")
                    source = _GoneSource(stderr_text)
                    source.add_issue(record)
                    failure = None
                    try:
                        sync_repo(conn, source, REPO, force=True)
                    except (SyncError, GitHubError) as exc:
                        failure = exc
                    after = conn.execute(
                        "SELECT state, state_reason FROM items WHERE repo = ? AND number = ?",
                        (REPO, number),
                    ).fetchone()
                    last_error = conn.execute(
                        "SELECT last_error FROM sync_state WHERE repo = ?", (REPO,)
                    ).fetchone()["last_error"]
                    self.assertIsNotNone(after)
                    self.assertEqual(
                        tuple(after), tuple(before),
                        "statusless detail failure changed existing item availability",
                    )
                    self.assertIsNotNone(failure, "statusless detail failure must be reported")
                    self.assertIn(stderr_text, str(failure))
                    self.assertIsNotNone(last_error)
                    self.assertIn(stderr_text, last_error)
                finally:
                    conn.close()

    def test_true_item_410_marks_the_named_item_deleted(self) -> None:
        """A confirmed HTTP 410 still marks the item unavailable."""
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "history.db")
            try:
                init_schema(conn)
                source = _GoneSource("gh: item 403 is gone (HTTP 410)")
                source.add_issue(issue(403, title="a transferred issue", comments=1))
                sync_repo(conn, source, REPO)
                row = conn.execute(
                    "SELECT state, state_reason FROM items WHERE repo = ? AND number = ?",
                    (REPO, 403),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["state"], "deleted")
                self.assertIn("HTTP 410", row["state_reason"])
            finally:
                conn.close()

    def test_true_item_404_marks_the_named_item_deleted(self) -> None:
        """A real per-item 404 for item 403 marks item 403 deleted - the
        stored state, not an error attribute."""
        stderr_text = (
            "gh: Could not resolve to an Issue or PullRequest with the number"
            " of 403. (HTTP 404)"
        )
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "history.db"
            conn = connect(db_path)
            try:
                init_schema(conn)
                source = _GoneSource(stderr_text)
                source.add_issue(issue(403, title="a deleted issue", comments=1))
                try:
                    sync_repo(conn, source, REPO)
                except (SyncError, GitHubError) as exc:
                    self.fail(
                        f"{_TAG}: a per-item HTTP 404 must mark item 403"
                        f" deleted, but the run failed instead: {exc!r}"
                    )
                row = conn.execute(
                    "SELECT state, state_reason FROM items"
                    " WHERE repo = ? AND number = ?",
                    (REPO, 403),
                ).fetchone()
            finally:
                conn.close()
        self.assertIsNotNone(
            row, f"{_TAG}: item 403 must be stored, not vanish from the graph"
        )
        self.assertEqual(
            row["state"],
            "deleted",
            f"{_TAG}: a true per-item 404 naming item 403 must mark item 403"
            f" deleted, got state {row['state']!r} ({row['state_reason']!r})",
        )
