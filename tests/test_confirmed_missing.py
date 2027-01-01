"""Issue #231 controls for confirmed missing-item statuses."""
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
from zaxbygraph.store import write_pending  # noqa: E402
from zaxbygraph.sync import SyncError, sync_repo  # noqa: E402

_TAG = "issue #231"


def setUpModule() -> None:
    expected = (ROOT / "src" / "zaxbygraph" / "__init__.py").resolve()
    if Path(zaxbygraph.__file__).resolve() != expected:
        raise AssertionError("test imported a different zaxbygraph tree")


def _gh_stub(stderr_text: str):
    def fake_run(cmd, *args, **kwargs):
        parts = [str(part) for part in cmd]
        if "rate_limit" in parts:
            return subprocess.CompletedProcess(
                parts, 0,
                stdout=json.dumps(
                    {"resources": {"core": {"remaining": 42, "reset": 0}}}
                ).encode("utf-8"),
                stderr=b"",
            )
        return subprocess.CompletedProcess(parts, 1, stdout="", stderr=stderr_text)
    return fake_run


class _ExactSource(FakeGitHubSource):
    def __init__(self, text: str):
        super().__init__()
        self.text = text
        self.rest = GhApiSource("acme", "forgegate")
        self.probes = 0

    def get_issues(self, numbers: list[int]):
        with mock.patch("subprocess.run", _gh_stub(self.text)):
            return self.rest.get_issues(numbers)

    def probe_repository(self) -> bool:
        self.probes += 1
        return True


class _DetailFailureSource(FakeGitHubSource):
    def __init__(self, error: GitHubError):
        super().__init__()
        self.error = error
        self.probes = 0

    def list_issue_comments(self, number: int) -> list[dict]:
        raise self.error

    def probe_repository(self) -> bool:
        self.probes += 1
        return True


class _TornSource(_ExactSource):
    def list_issues(self, since: str | None):
        raise GitHubError("stop after retry (HTTP 500)", status=500, response_status=500)


def _seed(conn, number: int) -> tuple[str, str | None]:
    init_schema(conn)
    source = FakeGitHubSource()
    source.add_issue(issue(number, title="stored open item", comments=1))
    sync_repo(conn, source, REPO)
    return _state(conn, number)


def _state(conn, number: int) -> tuple[str, str | None]:
    row = conn.execute(
        "SELECT state, state_reason FROM items WHERE repo = ? AND number = ?",
        (REPO, number),
    ).fetchone()
    if row is None:
        raise AssertionError(f"{_TAG}: item #{number} was not stored")
    return row["state"], row["state_reason"]


def _last_error(conn) -> str | None:
    row = conn.execute(
        "SELECT last_error FROM sync_state WHERE repo = ?", (REPO,)
    ).fetchone()
    return None if row is None else row["last_error"]


def _capture(source, conn, **kwargs):
    try:
        sync_repo(conn, source, REPO, **kwargs)
    except (GitHubError, SyncError) as exc:
        return exc
    return None


class ConfirmedMissingStatusTests(unittest.TestCase):
    def test_exact_read_requires_labeled_status_and_keeps_true_codes(self) -> None:
        source = GhApiSource("acme", "forgegate")
        text = "gh: GET https://api.github.com/repos/acme/forgegate/issues/404: failed"
        with mock.patch("subprocess.run", _gh_stub(text)):
            with self.assertRaises(GitHubError) as ctx:
                source.get_issues([404])
        self.assertEqual(ctx.exception.status, 404)
        self.assertIsNone(ctx.exception.response_status)

        for code in (404, 410):
            with self.subTest(code=code), mock.patch(
                "subprocess.run",
                _gh_stub(f"gh: HTTP {code}: item unavailable"),
            ):
                self.assertEqual(
                    source.get_issues([code]), {code: (None, code)},
                    f"{_TAG}: explicit HTTP {code} remains usable",
                )

    def test_repository_probe_does_not_turn_an_unlabelled_404_into_false(self) -> None:
        source = GhApiSource("acme", "forgegate")
        text = "gh: GET https://api.github.com/repos/acme/forgegate: failed for 404"
        with mock.patch("subprocess.run", _gh_stub(text)):
            with self.assertRaises(GitHubError) as ctx:
                source.probe_repository()
        self.assertEqual(ctx.exception.status, 404)
        self.assertIsNone(ctx.exception.response_status)

    def test_targeted_statusless_hint_preserves_state_and_records_failure(self) -> None:
        number = 404
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "history.db")
            try:
                before = _seed(conn, number)
                source = _ExactSource(
                    "gh: GET https://api.github.com/repos/acme/forgegate/"
                    "issues/404: failed"
                )
                failure = _capture(source, conn, numbers=[number])
                self.assertIsNotNone(failure, f"{_TAG}: read must fail")
                self.assertEqual(_state(conn, number), before)
                self.assertEqual(source.probes, 0)
                self.assertIn("issues/404", str(failure))
                self.assertIn("issues/404", _last_error(conn) or "")
            finally:
                conn.close()

    def test_listing_statusless_or_conflicting_status_skips_repository_probe(self) -> None:
        cases = (
            ("request for item 404 failed", None),
            ("item fetch failed (HTTP 404)", 410),
        )
        for message, response_status in cases:
            with self.subTest(response_status=response_status), tempfile.TemporaryDirectory() as td:
                number = 404
                conn = connect(Path(td) / "history.db")
                try:
                    before = _seed(conn, number)
                    source = _DetailFailureSource(
                        GitHubError(message, status=404, response_status=response_status)
                    )
                    source.add_issue(issue(number, title="stored open item", comments=1))
                    failure = _capture(source, conn, force=True)
                    self.assertIsNotNone(failure, f"{_TAG}: read must fail")
                    self.assertEqual(_state(conn, number), before)
                    self.assertEqual(source.probes, 0)
                    self.assertIn(message, str(failure))
                    self.assertIn(message, _last_error(conn) or "")
                finally:
                    conn.close()

    def test_confirmed_404_keeps_actual_reason_and_matching_status(self) -> None:
        number = 403
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "history.db")
            try:
                _seed(conn, number)
                source = _ExactSource("gh: item 403 unavailable (HTTP 404)")
                failure = _capture(source, conn, numbers=[number])
                self.assertIsNone(failure, f"{_TAG}: confirmed 404 should complete")
                row = conn.execute(
                    "SELECT state, state_reason FROM items WHERE repo = ? AND number = ?",
                    (REPO, number),
                ).fetchone()
                self.assertEqual(row["state"], "deleted")
                self.assertIn("HTTP 404", row["state_reason"])
                self.assertEqual(source.probes, 1)
            finally:
                conn.close()

    def test_torn_retry_keeps_item_and_pending_debt_on_unconfirmed_410(self) -> None:
        number = 410
        with tempfile.TemporaryDirectory() as td:
            conn = connect(Path(td) / "history.db")
            try:
                before = _seed(conn, number)
                write_pending(conn, REPO, [number], "torn")
                source = _TornSource(
                    "gh: GET https://api.github.com/repos/acme/forgegate/"
                    "issues/410: failed"
                )
                failure = _capture(source, conn)
                self.assertIsNotNone(failure, f"{_TAG}: listing must stay incomplete")
                self.assertEqual(_state(conn, number), before)
                self.assertEqual(source.probes, 0)
                pending = conn.execute(
                    "SELECT COUNT(*) FROM sync_pending WHERE repo = ? "
                    "AND number = ? AND reason = 'torn'",
                    (REPO, number),
                ).fetchone()[0]
                self.assertEqual(pending, 1)
                self.assertIsNotNone(_last_error(conn))
            finally:
                conn.close()

    def test_rate_limit_and_http_5xx_keep_precedence_over_item_digits(self) -> None:
        cases = (
            ("gh: HTTP 404: API rate limit exceeded", 429, 404),
            ("gh: GET https://api.github.com/repos/acme/forgegate/"
             "issues/404: HTTP 500", None, 500),
        )
        for text, status, response_status in cases:
            source = GhApiSource("acme", "forgegate")
            with self.subTest(text=text), mock.patch(
                "subprocess.run", _gh_stub(text)
            ):
                with self.assertRaises(GitHubError) as ctx:
                    source.get_issues([404])
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(ctx.exception.response_status, response_status)


if __name__ == "__main__":
    unittest.main()
