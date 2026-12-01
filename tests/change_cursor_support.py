from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from fixtures import REPO, FakeGitHubSource, issue, ts  # noqa: E402
from zaxbygraph.cli import main  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

MAX_EVENT_BYTES = 16 * 1024
EVENT_KEYS = frozenset(
    {
        "repo",
        "number",
        "kind",
        "state",
        "operation",
        "op",
        "entity",
        "facets",
        "sequence",
        "batch_id",
        "batch_complete",
        "observed_at",
        "github_time",
        "event_time",
        "cause",
        "invalidation",
        "item_a",
        "item_b",
        "before_hash",
        "after_hash",
        "truncated",
    }
)


class NumberedSource(FakeGitHubSource):
    """Add the exact-number endpoint used by ``sync --numbers``."""

    def get_issues(self, numbers):
        return {
            int(number): (
                (deepcopy(self.issues[int(number)]), 200)
                if int(number) in self.issues
                else (None, 404)
            )
            for number in numbers
        }

    def probe_repository(self) -> bool:
        return True


class ChangeCursorSupport:
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = Path(self._td.name) / "history.db"

    def tearDown(self) -> None:
        self.doCleanups()  # close registered database connections before Windows removes the directory
        self._td.cleanup()

    def _seed(self, numbers: tuple[int, ...] = (1,)) -> FakeGitHubSource:
        conn = connect(self.db)
        init_schema(conn)
        source = NumberedSource()
        for number in numbers:
            source.add_issue(
                issue(
                    number,
                    title=f"issue {number}",
                    body=f"body {number}",
                    updated_at=ts(number * 10),
                )
            )
        sync_repo(conn, source, REPO)
        conn.close()
        return source

    def _sync_numbers(
        self,
        source: FakeGitHubSource,
        *numbers: int,
        repo: str = REPO,
        db: Path | None = None,
    ) -> None:
        conn = connect(db or self.db)
        try:
            sync_repo(conn, source, repo, numbers=list(numbers))
        finally:
            conn.close()

    def _changes(
        self,
        since: str = "",
        *,
        limit: int = 100,
        scan_budget: int | None = None,
        repo: str = REPO,
        db: Path | None = None,
        item: int | None = None,
    ) -> tuple[int, dict, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "changes",
            "--since",
            since,
            "--limit",
            str(limit),
            "--repo",
            repo,
            "--db",
            str(db or self.db),
            "--format",
            "json",
        ]
        if scan_budget is not None:
            argv.extend(["--scan-budget", str(scan_budget)])
        if item is not None:
            argv.extend(["--item", str(item)])
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        text = out.getvalue()
        payload = json.loads(text) if text.strip() else {}
        return code, payload, err.getvalue()

    def _claims(
        self,
        *,
        repo: str = REPO,
        db: Path | None = None,
    ) -> tuple[int, dict, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "claims",
            "--repo",
            repo,
            "--db",
            str(db or self.db),
            "--format",
            "json",
        ]
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        text = out.getvalue()
        payload = json.loads(text) if text.strip() else {}
        return code, payload, err.getvalue()

    def _head(self, *, repo: str = REPO, db: Path | None = None) -> str:
        """Return the current head; bootstrap never replays history."""
        code, payload, err = self._changes(repo=repo, db=db)
        self.assertEqual(code, 0, err)
        data = self._data(payload)
        self.assertEqual(data["events"], [])
        return data["next_cursor"]

    def _assert_compact_event(self, event: dict) -> None:
        """Pin the public event projection, not storage rows or raw payloads."""
        self.assertIsInstance(event, dict)
        self.assertTrue(
            set(event).issubset(EVENT_KEYS),
            f"event contains fields outside the compact schema: {set(event) - EVENT_KEYS}",
        )
        self.assertIn("number", event)
        self.assertIn("facets", event)
        self.assertIn("sequence", event)
        self.assertIn("batch_id", event)
        self.assertLessEqual(
            len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()),
            MAX_EVENT_BYTES,
        )
        forbidden = {
            "raw_json",
            "raw_payload",
            "payload_json",
            "body",
            "comment_body",
            "review_body",
            "patch",
        }

        def walk_keys(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield str(key)
                    yield from walk_keys(child)
            elif isinstance(value, list):
                for child in value:
                    yield from walk_keys(child)

        self.assertTrue(
            forbidden.isdisjoint(set(walk_keys(event))),
            "event must not expose raw evidence payload keys",
        )
        self.assertNotIn("title", set(walk_keys(event)))

    @staticmethod
    def _data(payload: dict) -> dict:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise AssertionError(f"changes response must carry object data: {payload}")
        if not isinstance(data.get("events"), list):
            raise AssertionError(f"changes data.events must be a list: {payload}")
        if "next_cursor" not in data:
            raise AssertionError(f"changes data.next_cursor is required: {payload}")
        return data
