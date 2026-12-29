from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from fixtures import REPO, FakeGitHubSource, issue, pull, sync_repo
from test_issue_status_as_of import (
    _AS_OF,
    _OLDER_STATUS_CATEGORY,
    _OLDER_STATUS_NAME,
    _build_status_store as _build_as_of_status_store,
)
from test_issue_status_display import (
    _STATUS_CATEGORY,
    _STATUS_ITEMS,
    _STATUS_NAME,
    _build_status_store,
)
from test_open_pr_rows import _build_open_pr_store
from zaxbygraph.cli import main
from zaxbygraph.db import connect
from zaxbygraph.mcp_server import serve
from zaxbygraph.query import open_items


_OTHER_REPO = "acme/forgegate-other"
_OBSERVED = {
    301: "2026-03-01T00:00:00Z",
    302: "2026-02-02T00:00:00Z",
    303: None,
}


def _run_cli(db_path: Path, *args: str, repo: str = REPO) -> dict:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main([
            *args,
            "--repo", repo,
            "--db", str(db_path),
            "--format", "json",
        ])
    if code != 0:
        raise AssertionError(f"CLI {args!r} failed: {stderr.getvalue()}")
    return json.loads(stdout.getvalue())


def _forbid_sync(*_args, **_kwargs):
    raise AssertionError("offline MCP observation tests must not invoke sync")


def _run_mcp(db_path: Path, name: str, arguments: dict, *, repo: str = REPO) -> dict:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    stdin = io.StringIO(json.dumps(request) + "\n")
    stdout = io.StringIO()
    serve(
        stdin,
        stdout,
        cwd=db_path.parent,
        stale_after_s=10**12,
        sync_runner=_forbid_sync,
        repo=repo,
        db=str(db_path),
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    response = next((row for row in responses if row.get("id") == 1), None)
    if response is None:
        raise AssertionError(f"MCP {name} returned no response: {stdout.getvalue()!r}")
    if "error" in response:
        raise AssertionError(f"MCP {name} failed: {response['error']!r}")

    result = response.get("result")
    if not isinstance(result, dict):
        raise AssertionError(f"MCP {name} returned an unexpected result: {result!r}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for block in result.get("content", []):
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            continue
        try:
            decoded = json.loads(block["text"])
        except (TypeError, ValueError):
            continue
        if isinstance(decoded, dict):
            return decoded
    raise AssertionError(f"MCP {name} returned no JSON payload: {result!r}")


def _data(payload):
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _rows_by_number(payload, label: str) -> dict[int, dict]:
    data = _data(payload)
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = next(
            (data[key] for key in ("items", "rows") if isinstance(data.get(key), list)),
            None,
        )
    else:
        rows = None
    if not isinstance(rows, list):
        raise AssertionError(f"{label} did not expose a row list: {data!r}")
    result = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("number"), int):
            result[row["number"]] = row
    return result


def _row_for_number(payload, number: int, label: str) -> dict:
    matches = [
        row for row in _walk(_data(payload))
        if isinstance(row, dict)
        and row.get("number") == number
        and "issue_status" in row
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"{label} expected one visible row {number} with issue_status; found {len(matches)}"
        )
    return matches[0]


def _nested_values(value, key: str) -> list:
    values = []
    if isinstance(value, dict):
        for current_key, child in value.items():
            if current_key == key:
                values.append(child)
            values.extend(_nested_values(child, key))
    elif isinstance(value, list):
        for child in value:
            values.extend(_nested_values(child, key))
    return values


def _assert_status_projection(
    case: unittest.TestCase,
    row: dict,
    number: int,
    state: str,
    observed_at,
    label: str,
    *,
    allow_untrusted_wrapper: bool = False,
) -> None:
    projection = row.get("issue_status")
    case.assertIsInstance(
        projection,
        dict,
        f"{label} item {number} did not expose a nested issue_status object: {row!r}",
    )
    rendered = json.dumps(projection, ensure_ascii=False).casefold()
    if state == "present":
        name = projection.get("name")
        category = projection.get("category")
        if allow_untrusted_wrapper:
            case.assertIn(_STATUS_NAME.casefold(), str(name).casefold(), label)
            case.assertIn(_STATUS_CATEGORY.casefold(), str(category).casefold(), label)
        else:
            case.assertEqual(name, _STATUS_NAME, label)
            case.assertEqual(category, _STATUS_CATEGORY, label)
    elif state == "null":
        case.assertIn("no status", rendered, f"{label} assigned the wrong status label")
    else:
        case.assertIn("not observed", rendered, f"{label} assigned the wrong status label")

    times = _nested_values(projection, "observed_at")
    case.assertEqual(len(times), 1, f"{label} item {number} needs one nested observed_at")
    if observed_at is None:
        case.assertTrue(
            times[0] is None or str(times[0]).casefold() == "unknown",
            f"{label} item {number} had an invented observation time: {times[0]!r}",
        )
        case.assertIn("unknown", rendered, f"{label} item {number} hid unknown observation time")
    else:
        case.assertEqual(times[0], observed_at, f"{label} item {number} used the wrong fetch row")


def _append_status_fetch_controls(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        other_source = FakeGitHubSource()
        other = issue(
            301,
            title="same number in another repository",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-02T00:00:00Z",
        )
        other.update(
            id=880301, node_id="OTHER_301",
            html_url=f"https://github.com/{_OTHER_REPO}/issues/301",
            url=f"https://api.github.com/repos/{_OTHER_REPO}/issues/301",
        )
        other["status"] = {"name": "Other repo active", "category": "OTHER_REPO"}
        other_source.add_issue(other)
        sync_repo(conn, other_source, _OTHER_REPO)

        conn.executemany(
            "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
            "VALUES (?, 'item', '301', ?, ?, ?)",
            [
                (REPO, "2026-04-01T00:00:00Z", 200, None),
                (_OTHER_REPO, "2099-12-31T00:00:00Z", 200, None),
                (REPO, "2026-03-01T00:00:00Z", 200, None),
                (REPO, "2099-12-30T00:00:00Z", 200, "reported note"),
                (REPO, "2099-12-29T00:00:00Z", 500, None),
            ],
        )
        conn.execute(
            "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
            "VALUES (?, 'item', '302', '2026-02-02T00:00:00Z', 200, NULL)",
            (REPO,),
        )
        conn.execute(
            "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, http_status, note) "
            "VALUES (?, 'item', '302', '2099-12-28T00:00:00Z', 404, NULL)",
            (REPO,),
        )
        conn.execute(
            "DELETE FROM fetch_log WHERE repo = ? AND resource = 'item' AND resource_id = '303'",
            (REPO,),
        )
        conn.commit()
    finally:
        conn.close()


def _build_review_control_store(db_path: Path) -> None:
    _build_open_pr_store(db_path)
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE reviews SET author = 'Bob' WHERE repo = ? AND number = 901 AND id = 900",
            (REPO,),
        )
        review_rows = [
            (5000, "CaseUser", "COMMENTED", "2026-01-01T10:00:00Z"),
            (5001, "caseuser", "APPROVED", "2026-01-01T05:00:00-05:00"),
            (5002, None, "CHANGES_REQUESTED", "2026-01-04T00:00:00Z"),
            (5003, None, "COMMENTED", "2026-01-05T00:00:00Z"),
        ]
        for review_id, author, state, submitted_at in review_rows:
            raw = json.dumps({"id": review_id, "user": {"login": author}}, ensure_ascii=False)
            conn.execute(
                "INSERT INTO reviews(id, repo, number, author, state, submitted_at, body, html_url, raw_json) "
                "VALUES (?, ?, 901, ?, ?, ?, '', '', ?)",
                (review_id, REPO, author, state, submitted_at, raw),
            )
        conn.commit()
    finally:
        conn.close()


def _assert_latest_reviews(case: unittest.TestCase, row: dict, label: str) -> None:
    latest = row.get("latest_reviews")
    case.assertIsInstance(latest, (dict, list), f"{label} omitted latest_reviews")
    records = list(latest.values()) if isinstance(latest, dict) else latest
    case.assertEqual(len(records), 5, f"{label} merged or duplicated reviewer rows: {records!r}")
    for record in records:
        case.assertIsInstance(record, dict, f"{label} returned a non-record review: {record!r}")
        if record.get("author"):
            case.assertTrue(
                {"author", "state", "submitted_at"}.issubset(record),
                f"{label} named review omitted its public fields: {record!r}",
            )

    bob = [r for r in records if str(r.get("author") or "").casefold() == "bob"]
    case.assertEqual(len(bob), 1, f"{label} grouped logins case-sensitively: {bob!r}")
    case.assertEqual(bob[0]["state"], "APPROVED", label)
    case.assertEqual(bob[0]["submitted_at"], "2026-01-03T10:00:00Z", label)

    tied = [r for r in records if str(r.get("author") or "").casefold() == "caseuser"]
    case.assertEqual(len(tied), 1, f"{label} did not case-fold equal-time reviewers: {tied!r}")
    case.assertEqual(tied[0]["state"], "APPROVED", label)
    case.assertEqual(tied[0]["submitted_at"], "2026-01-01T05:00:00-05:00", label)

    unnamed = [r for r in records if not r.get("author")]
    case.assertEqual(len(unnamed), 2, f"{label} merged unnamed reviewers: {unnamed!r}")
    case.assertEqual(
        {r.get("state") for r in unnamed},
        {"CHANGES_REQUESTED", "COMMENTED"},
        label,
    )


class OpenObservationControls(unittest.TestCase):
    def test_missing_or_unusable_status_evidence_stays_unknown(self) -> None:
        from zaxbygraph.query import issue_statuses

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            _append_status_fetch_controls(db_path)
            conn = connect(db_path)
            try:
                # An older usable timestamp, an unrelated later error and
                # updated_at must not date the newest undated observation.
                conn.execute(
                    "INSERT INTO fetch_log(repo, resource, resource_id, fetched_at, "
                    "http_status, note) VALUES (?, 'item', '301', 'invalid', 200, NULL)",
                    (REPO,),
                )
                status = issue_statuses(conn, REPO, [301])[301]
                self.assertEqual(status["name"], _STATUS_NAME)
                self.assertEqual(status["observed_at"], "unknown")
                conn.execute(
                    "DELETE FROM fetch_log WHERE resource_id = '301' AND repo = ?", (REPO,)
                )
                self.assertEqual(issue_statuses(conn, REPO, [301])[301], status)
                for raw in ('{', '{"status":false}', '{"status":{"name":"incomplete"}}'):
                    conn.execute(
                        "UPDATE items SET raw_json = ? WHERE repo = ? AND number = 301",
                        (raw, REPO),
                    )
                    self.assertEqual(
                        issue_statuses(conn, REPO, [301])[301],
                        {"label": "not observed", "observed_at": "unknown"},
                    )
            finally:
                conn.close()

    def test_noncanonical_closure_endpoints_are_not_local_numbers(self) -> None:
        from zaxbygraph.open_prs import _local_item_number

        self.assertEqual(_local_item_number("903"), 903)
        for value in ("owner/repo#903", "0903", "-903", "903x", "0", "９０３",
                      "9" * 5000, str(2**63), None):
            with self.subTest(value=str(value)[:32]):
                self.assertIsNone(_local_item_number(value))

    def test_status_is_row_scoped_and_cli_matches_public_mcp_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_status_store(db_path)
            _append_status_fetch_controls(db_path)

            surface_calls = (
                (
                    "open",
                    lambda: _run_cli(db_path, "open", "--kind", "issue", "--limit", "20"),
                    lambda: _run_mcp(db_path, "open_items", {"limit": 20}),
                ),
                (
                    "triage",
                    lambda: _run_cli(
                        db_path, "triage", "--include-gated", "--limit", "20", "--top-k", "20"
                    ),
                    lambda: _run_mcp(
                        db_path,
                        "triage",
                        {"include_gated": True, "limit": 20, "top_k": 20},
                    ),
                ),
            )
            expected_numbers = {number for number, _state in _STATUS_ITEMS}
            for surface, run_cli, run_mcp in surface_calls:
                cli_payload = run_cli()
                mcp_payload = run_mcp()
                cli_rows = _rows_by_number(cli_payload, f"CLI {surface}")
                mcp_rows = _rows_by_number(mcp_payload, f"MCP {surface}")
                self.assertEqual(set(cli_rows), expected_numbers, f"CLI {surface} row membership")
                self.assertEqual(set(mcp_rows), expected_numbers, f"MCP {surface} row membership")
                for number, state in _STATUS_ITEMS:
                    _assert_status_projection(
                        self, cli_rows[number], number, state, _OBSERVED[number], f"CLI {surface}"
                    )
                    _assert_status_projection(
                        self,
                        mcp_rows[number],
                        number,
                        state,
                        _OBSERVED[number],
                        f"MCP {surface}",
                        allow_untrusted_wrapper=True,
                    )

            for number, state in _STATUS_ITEMS:
                cli_item = _run_cli(db_path, "item", str(number))
                mcp_item = _run_mcp(db_path, "get_item", {"number": number})
                _assert_status_projection(
                    self,
                    _row_for_number(cli_item, number, "CLI item"),
                    number,
                    state,
                    _OBSERVED[number],
                    "CLI item",
                )
                _assert_status_projection(
                    self,
                    _row_for_number(mcp_item, number, "MCP item"),
                    number,
                    state,
                    _OBSERVED[number],
                    "MCP item",
                    allow_untrusted_wrapper=True,
                )

                cli_brief = _run_cli(db_path, "brief", str(number))
                mcp_brief = _run_mcp(db_path, "brief", {"number": number})
                _assert_status_projection(
                    self,
                    _row_for_number(cli_brief, number, "CLI brief"),
                    number,
                    state,
                    _OBSERVED[number],
                    "CLI brief",
                    allow_untrusted_wrapper=True,
                )
                _assert_status_projection(
                    self,
                    _row_for_number(mcp_brief, number, "MCP brief"),
                    number,
                    state,
                    _OBSERVED[number],
                    "MCP brief",
                    allow_untrusted_wrapper=True,
                )

            other_cli = _run_cli(db_path, "item", "301", repo=_OTHER_REPO)
            other_mcp = _run_mcp(db_path, "get_item", {"number": 301}, repo=_OTHER_REPO)
            other_row = _row_for_number(other_cli, 301, "other-repo CLI item")
            self.assertEqual(other_row["issue_status"]["name"], "Other repo active")
            self.assertEqual(other_row["issue_status"]["category"], "OTHER_REPO")
            self.assertEqual(other_row["issue_status"]["observed_at"], "2099-12-31T00:00:00Z")
            other_mcp_row = _row_for_number(other_mcp, 301, "other-repo MCP item")
            self.assertIn("Other repo active", json.dumps(other_mcp_row["issue_status"]))

    def test_historical_item_and_triage_never_expose_current_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_as_of_status_store(db_path)
            old_values = (_OLDER_STATUS_NAME, _OLDER_STATUS_CATEGORY)

            historical_calls = (
                (
                    "CLI item --as-of",
                    _run_cli(db_path, "item", "401", "--as-of", _AS_OF),
                ),
                (
                    "CLI triage --as-of",
                    _run_cli(
                        db_path,
                        "triage",
                        "--include-gated",
                        "--limit",
                        "20",
                        "--top-k",
                        "20",
                        "--as-of",
                        _AS_OF,
                    ),
                ),
                (
                    "MCP triage as_of",
                    _run_mcp(
                        db_path,
                        "triage",
                        {"include_gated": True, "limit": 20, "top_k": 20, "as_of": _AS_OF},
                    ),
                ),
            )
            for label, payload in historical_calls:
                self.assertNotIn(
                    "issue_status",
                    {key for node in _walk(payload) if isinstance(node, dict) for key in node},
                    f"{label} serialized the current issue_status projection",
                )
                rendered = json.dumps(payload, ensure_ascii=False).casefold()
                for value in old_values:
                    self.assertNotIn(value.casefold(), rendered, f"{label} leaked {value!r}")

            current = _run_cli(db_path, "item", "401")
            current_row = _row_for_number(current, 401, "current item after historical reads")
            self.assertEqual(current_row["issue_status"]["name"], _OLDER_STATUS_NAME)
            self.assertEqual(current_row["issue_status"]["category"], _OLDER_STATUS_CATEGORY)

    def test_open_pr_enrichment_reads_only_each_returned_page_in_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_open_pr_store(db_path)
            conn = connect(db_path)
            try:
                extra = FakeGitHubSource()
                for number in (904, 905, 906, 907):
                    extra.add_pr(issue(number, kind="pr"), pull(number))
                sync_repo(conn, extra, REPO)
                # All timestamps tie, so the item-number tiebreaker fixes page boundaries.
                conn.execute(
                    "UPDATE items SET updated_at = ? WHERE repo = ? AND kind = 'pr'",
                    ("2026-08-01T00:00:00Z", REPO),
                )
                conn.commit()

                for offset, expected in ((0, [907, 906]), (2, [905, 904]), (4, [901])):
                    with self.subTest(offset=offset):
                        statements = []
                        conn.set_trace_callback(statements.append)
                        try:
                            rows = open_items(conn, limit=2, offset=offset, kind="pr", repo=REPO)
                        finally:
                            conn.set_trace_callback(None)
                        self.assertEqual([row["number"] for row in rows], expected)
                        for table, column in (("reviews", "number"), ("edges", "src_id")):
                            reads = [
                                sql.casefold() for sql in statements
                                if f"from {table} " in sql.casefold()
                            ]
                            # The existing linked-PR pass also reads edges. It does
                            # not select both closure relations into PR row fields.
                            if table == "edges":
                                reads = [sql for sql in reads if "src_id, rel, dst_id, source" in sql]
                            self.assertEqual(len(reads), 1, f"{table} must read one batch per page")
                            match = re.search(rf"\b{column}\s+in\s*\(([^)]*)\)", reads[0])
                            if match is None:
                                self.fail(f"{table} enrichment must bind page IDs: {reads[0]}")
                            requested = {
                                int(part.strip().strip("'")) for part in match.group(1).split(",")
                            }
                            self.assertEqual(requested, set(expected), f"{table} read outside the page")
            finally:
                conn.close()

    def test_mixed_open_page_uses_exact_relation_ids_and_latest_review_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            _build_review_control_store(db_path)
            cli_payload = _run_cli(db_path, "open", "--limit", "20")
            mcp_payload = _run_mcp(db_path, "open_items", {"limit": 20})
            cli_rows = _rows_by_number(cli_payload, "mixed CLI open page")
            mcp_rows = _rows_by_number(mcp_payload, "mixed MCP open_items page")
            self.assertEqual(set(cli_rows), {901, 902, 903})
            self.assertEqual(set(mcp_rows), {901, 902, 903})

            for label, row in (("CLI", cli_rows[901]), ("MCP", mcp_rows[901])):
                self.assertEqual(row.get("closes"), [903], f"{label} reported-close IDs")
                self.assertEqual(row.get("closes_keyword"), [902], f"{label} keyword-close IDs")
                for field in ("closes", "closes_keyword"):
                    values = row[field]
                    self.assertTrue(all(type(value) is int for value in values), f"{label} {field}")
                    self.assertEqual(values, sorted(set(values)), f"{label} {field} is not canonical")
                _assert_latest_reviews(self, row, label)


if __name__ == "__main__":
    unittest.main()
