from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from fixtures import REPO, FakeGitHubSource, issue, sync_repo
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema


_STATUS_NAME = "In progress"
_STATUS_CATEGORY = "IN_PROGRESS"
_STATUS_ITEMS = ((301, "present"), (302, "null"), (303, "missing"))


def _build_status_store(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        init_schema(conn)
        source = FakeGitHubSource()
        for number, state in _STATUS_ITEMS:
            rec = issue(
                number,
                title=f"status display fixture {number}",
                body="crash on submit",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-02T00:00:00Z",
            )
            if state == "present":
                rec["status"] = {"name": _STATUS_NAME, "category": _STATUS_CATEGORY}
            elif state == "null":
                rec["status"] = None
            source.add_issue(rec)
        sync_repo(conn, source, REPO)
    finally:
        conn.close()


def _run_cli(db_path: Path, *args: str) -> dict:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main([
            *args, "--repo", REPO, "--db", str(db_path), "--format", "json",
        ])
    assert code == 0, stderr.getvalue()
    return json.loads(stdout.getvalue())


def _visible_json(payload) -> str:
    """Serialize output fields while excluding stored source payloads."""
    def without_raw_json(value):
        if isinstance(value, dict):
            return {
                key: without_raw_json(child)
                for key, child in value.items()
                if key != "raw_json"
            }
        if isinstance(value, list):
            return [without_raw_json(child) for child in value]
        return value

    return json.dumps(without_raw_json(payload), ensure_ascii=False)


def _assert_row_status_wording(label: str, payload: dict, number: int, expected: str) -> None:
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if value.get("number") == number:
                rendered = _visible_json(value).casefold()
                assert expected in rendered, f"{label} item {number} did not say {expected!r}"
                return
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    raise AssertionError(f"{label} did not contain item {number}")


def _assert_status_words(label: str, payload: dict) -> None:
    rendered = _visible_json(payload)
    assert _STATUS_NAME in rendered, f"{label} did not show the status name"
    assert _STATUS_CATEGORY in rendered, f"{label} did not show the status category"
    lowered = rendered.casefold()
    for unsupported_claim in (
        "status changed at",
        "status changed on",
        "status updated at",
        "current status",
        "status is current",
    ):
        assert unsupported_claim not in lowered, (
            f"{label} made an unsupported status-time claim: {unsupported_claim}"
        )


def test_status_is_visible_on_cli_surfaces() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "history.db"
        _build_status_store(db_path)

        # Start with a stored status so the first case proves the positive path.
        present = _run_cli(db_path, "item", "301")
        _assert_status_words("item", present)

        for number, state in _STATUS_ITEMS[1:]:
            payload = _run_cli(db_path, "item", str(number))
            rendered = _visible_json(payload).casefold()
            expected = "no status" if state == "null" else "not observed"
            assert expected in rendered, f"item {number} did not say {expected!r}"

        opened = _run_cli(db_path, "open", "--kind", "issue", "--limit", "20")
        triaged = _run_cli(
            db_path, "triage", "--include-gated", "--limit", "20", "--top-k", "20",
        )
        for label, payload in (("open", opened), ("triage", triaged)):
            _assert_status_words(label, payload)
            for number, state in _STATUS_ITEMS:
                if state == "present":
                    continue
                expected = "no status" if state == "null" else "not observed"
                _assert_row_status_wording(label, payload, number, expected)

        for number, state in _STATUS_ITEMS:
            payload = _run_cli(db_path, "brief", str(number))
            label = f"brief {number}"
            if state == "present":
                _assert_status_words(label, payload)
            else:
                rendered = _visible_json(payload).casefold()
                expected = "no status" if state == "null" else "not observed"
                assert expected in rendered, f"{label} did not say {expected!r}"


_CHECKS = (test_status_is_visible_on_cli_surfaces,)


def load_tests(loader, standard_tests, pattern):
    """Expose the pytest acceptance functions to stdlib unittest discovery."""
    suite = unittest.TestSuite(standard_tests)
    for check in _CHECKS:
        suite.addTest(unittest.FunctionTestCase(check))
    return suite
