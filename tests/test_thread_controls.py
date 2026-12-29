"""Offline controls for read-only review-thread coverage and bounded gh output."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import test_threads as fixture
from zaxbygraph import cli


def _row(key="A", **changes):
    row = fixture._thread("src/main.py", 7, "dev", "réview\n\x1b[31mnote")
    if key is not None:
        row["id"] = key
    return {**row, **changes}


def _page(*rows, total=None, cursor=None, head=fixture.HEAD_SHA):
    data = fixture._page(
        list(rows), total=len(rows) if total is None else total,
        has_next=cursor is not None, end_cursor=cursor,
    )
    data["data"]["repository"]["pullRequest"]["headRefOid"] = head
    return data


def _connection(page):
    return page["data"]["repository"]["pullRequest"]["reviewThreads"]


def _request(*pages, fmt="json", options=(), repo=fixture.REPO, number="42"):
    argv = ["threads", number, "--format", fmt, *options]
    if repo is not None:
        argv.extend(("--repo", repo))
    out, err = io.StringIO(), io.StringIO()
    transport = fixture._FakeGraphQLTransport([(p, 0, "") for p in pages])
    with (
        patch("subprocess.run", side_effect=transport) as called,
        patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")),
        patch("sqlite3.connect", side_effect=AssertionError("unexpected database")),
        redirect_stdout(out), redirect_stderr(err),
    ):
        try:
            status = cli.main(argv)
        except SystemExit as exc:
            status = exc.code
    return status, out.getvalue(), err.getvalue(), called


class CoverageTests(unittest.TestCase):
    def read(self, *pages):
        status, output, error, called = _request(*pages)
        self.assertEqual(status, 0, (output, error))
        self.assertEqual(error, "")
        obj = json.loads(output)
        self.assertTrue(obj["ok"])
        self.assertEqual(obj["repo"], fixture.REPO)
        return obj["data"], called

    def test_threads_emits_cli_success_envelope(self):
        status, stdout, stderr, called = _request(_page(_row(), total=1))
        self.assertEqual(status, 0, (stdout, stderr))
        self.assertEqual(stderr, "")
        called.assert_called_once()
        payload = json.loads(stdout)
        required = {"ok", "db", "repo", "freshness", "data", "truncated"}
        self.assertLessEqual(required, payload.keys())
        self.assertIs(payload["ok"], True)
        self.assertIsNone(payload["db"])
        self.assertEqual(payload["repo"], fixture.REPO)
        self.assertIs(payload["truncated"], False)
        self.assertIs(payload["data"]["incomplete"], False)
        self.assertEqual(len(payload["data"]["threads"]), 1)

    def test_every_operation_and_cursor(self):
        cursor = 'next "cursor" / 値'
        data, calls = self.read(
            _page(_row(), total=2, cursor=cursor), _page(_row("B"), total=2)
        )
        self.assertFalse(data["incomplete"])
        self.assertEqual(len(data["threads"]), 2)
        self.assertEqual(calls.call_count, 2)
        first, second = calls.call_args_list
        for call, after in ((first, None), (second, cursor)):
            self.assertEqual(call.args, (list(fixture._GH_GRAPHQL_ARGV),))
            kw = call.kwargs
            self.assertIsInstance(kw["stdout"], int)
            self.assertGreaterEqual(kw["stdout"], 0)
            self.assertEqual(kw["stderr"], subprocess.DEVNULL)
            self.assertGreater(kw["timeout"], 0)
            self.assertLessEqual(kw["timeout"], 60)
            request = json.loads(kw["input"])
            self.assertEqual(request["variables"], {
                "owner": "acme", "repo": "widget", "number": 42, "cursor": after,
            })
            query = request["query"]
            self.assertNotIn(cursor, query)
            self.assertIn("after:$cursor", "".join(query.split()))
            self.assertIn("comments(first:1)", "".join(query.split()))
            self.assertIn("isResolved", query)
            self.assertIn("isOutdated", query)
            self.assertNotIn("mutation", query.lower())
        self.assertEqual(
            json.loads(first.kwargs["input"])["query"],
            json.loads(second.kwargs["input"])["query"],
        )

    def test_duplicate_ids_or_repeated_anonymous_page(self):
        for key in ("A", None):
            with self.subTest(key=key):
                data, calls = self.read(
                    _page(_row(key), total=2, cursor="c"),
                    _page(_row(key), total=2),
                )
                self.assertTrue(data["incomplete"])
                self.assertEqual(len(data["threads"]), 1)
                self.assertEqual(calls.call_count, 2)

    def test_partial_anonymous_page_repeat_cannot_claim_complete_coverage(self):
        repeated = _row(None, path="src/repeated.py")
        for total in (3, 4):
            with self.subTest(total=total):
                data, calls = self.read(
                    _page(repeated, _row(None, path="src/other.py"), total=total, cursor="c"),
                    _page(repeated, _row(None, path="src/new.py"), total=total),
                )
                self.assertTrue(data["incomplete"])
                self.assertEqual(
                    {row["path"] for row in data["threads"]},
                    {"src/repeated.py", "src/other.py", "src/new.py"},
                )
                self.assertEqual(len(data["threads"]), 3)
                self.assertEqual(calls.call_count, 2)

    def test_mixed_thread_id_presence_marks_snapshot_incomplete(self):
        path = "src/overlap.py"
        data, calls = self.read(
            _page(_row("A", path=path), total=2, cursor="c"),
            _page(_row(None, path=path), total=2),
        )

        self.assertEqual(data["total"], 2)
        self.assertTrue(data["incomplete"])
        self.assertEqual([row["path"] for row in data["threads"]], [path, path])
        self.assertEqual(calls.call_count, 2)

    def test_cursor_cycle(self):
        data, calls = self.read(
            _page(_row(), total=4, cursor="c"),
            _page(_row("B"), total=4, cursor="d"),
            _page(_row("C"), total=4, cursor="c"),
        )
        self.assertTrue(data["incomplete"])
        self.assertEqual(calls.call_count, 3)

    def test_zero_and_all_resolved(self):
        for page, total in ((_page(), 0), (_page(_row(isResolved=True)), 1)):
            with self.subTest(total=total):
                data, _ = self.read(page)
                self.assertFalse(data["incomplete"])
                self.assertEqual(data["total"], total)
                self.assertEqual(data["threads"], [])
                self.assertEqual(data["head_sha"], fixture.HEAD_SHA)

    def test_deleted_author_and_file_comment(self):
        row = _row(line=None)
        row["comments"]["nodes"][0]["author"] = None
        data, _ = self.read(_page(row))
        self.assertFalse(data["incomplete"])
        self.assertIsNone(data["threads"][0]["author"])
        self.assertIsNone(data["threads"][0]["line"])
        self.assertEqual(data["threads"][0]["first_comment"], {
            "untrusted_text": "réview\n\x1b[31mnote",
        })

    def test_bad_nodes_are_not_observations_of_zero(self):
        for node in (
            None, _row(isResolved=0), _row(isOutdated=1), _row(line=True),
            _row(comments={"nodes": []}), _row(comments={"nodes": [None]}),
            _row(comments={"nodes": [{"author": None, "body": 8}]}),
            _row(path=""), _row(id=[]),
        ):
            with self.subTest(node=node):
                data, _ = self.read(_page(_row("ok"), node))
                self.assertTrue(data["incomplete"])
                self.assertEqual(len(data["threads"]), 1)

    def test_contradictory_counts(self):
        for total in (-1, True, "2", 0, 1, None):
            with self.subTest(total=total):
                page = _page(_row(), _row("B"))
                _connection(page)["totalCount"] = total
                data, _ = self.read(page)
                self.assertTrue(data["incomplete"])
                self.assertIsNone(data["total"])
        data, _ = self.read(
            _page(_row(), total=2, cursor="more"), _page(_row("B"), total=3)
        )
        self.assertTrue(data["incomplete"])
        self.assertIsNone(data["total"])

    def test_partial_empty(self):
        for field in ("nodes", "pageInfo", "totalCount"):
            with self.subTest(field=field):
                page = _page()
                del _connection(page)[field]
                data, _ = self.read(page)
                self.assertTrue(data["incomplete"])
                self.assertIsNone(data["total"])
        data, _ = self.read(_page(total=0, cursor="more"))
        self.assertTrue(data["incomplete"])
        self.assertIsNone(data["total"])

    def test_failed_and_changed_pages(self):
        prefix = _page(_row(), total=2, cursor="next")
        error = {"errors": [{"message": "server-private"}]}
        for pages in (
            ({"data": {"repository": None}},), (_page(head="invalid"),),
            ({"data": {"repository": {"pullRequest": None}}},),
            ({**_page(), **error},), (prefix, error),
            (prefix, _page(_row("B"), head="1" * 40, total=2)),
        ):
            with self.subTest(pages=pages):
                status, out, err, called = _request(*pages)
                self.assertEqual(called.call_count, len(pages))
                self.assertNotEqual(status, 0)
                self.assertNotIn("server-private", out + err)
                self.assertIsNone(json.loads(out)["data"])
                self.assertTrue(json.loads(out)["error"]["code"])

    def test_no_page_before_deadline_is_a_failed_read(self):
        from zaxbygraph import threads

        with patch.object(threads, "_DEADLINE", 0):
            status, out, _, calls = _request()
        calls.assert_not_called()
        self.assertNotEqual(status, 0)
        self.assertIsNone(json.loads(out)["data"])
        self.assertTrue(json.loads(out)["error"]["code"])

    def test_deadline_between_pages_keeps_usable_evidence(self):
        from zaxbygraph import threads

        page = _page(_row(), total=3, cursor="next")
        clock = Mock()
        clock.monotonic.side_effect = [0.0, 0.0, 61.0]
        with patch.object(threads, "time", clock):
            data, calls = self.read(page)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(data["head_sha"], fixture.HEAD_SHA)
        self.assertTrue(data["incomplete"])
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["threads"]), 1)

    def test_budget_exhaustion(self):
        from zaxbygraph import threads

        page = _page(_row(), total=8, cursor="next")
        for limit, value in (("_MAX_PAGES", 1),
                             ("_TOTAL_BYTES", len(json.dumps(page).encode()))):
            with self.subTest(limit=limit), patch.object(threads, limit, value):
                data, calls = self.read(page)
                self.assertTrue(data["incomplete"])
                self.assertEqual(data["total"], 8)
                self.assertEqual(calls.call_count, 1)

    def test_modes_keep_coverage_and_quote_body(self):
        for fmt in ("compact", "jsonl", "text"):
            with self.subTest(fmt=fmt):
                status, out, _, _ = _request(_page(_row()), fmt=fmt)
                self.assertEqual(status, 0)
                self.assertIn("incomplete", out)
                self.assertIn("untrusted_text", out)
                self.assertNotIn("\x1b", out)
                if fmt != "text":
                    data = fixture._data(json.loads(out))
                    self.assertFalse(data["incomplete"])

    def test_invalid_inputs_do_not_start_gh(self):
        for kwargs in (
            {"repo": ""}, {"repo": "invalid"}, {"number": "0"},
            {"number": str(2**31)}, {"options": ("--fields", "path")},
            {"options": ("--max-age", "2h")},
        ):
            with self.subTest(kwargs=kwargs):
                status, _, _, called = _request(**kwargs)
                self.assertNotEqual(status, 0)
                called.assert_not_called()

    def test_ambiguous_forge_key_does_not_route_to_gh(self):
        with patch.object(cli, "remote_info", return_value=("forge.example_8443", fixture.REPO)):
            status, out, _, calls = _request(_page(), repo=None)
        self.assertEqual(status, 2)
        self.assertFalse(json.loads(out)["ok"])
        calls.assert_not_called()

    def test_live_host_matches_selected_repo(self):
        with patch.dict(os.environ, {"GH_HOST": "elsewhere.example"}):
            _, _, _, calls = _request(_page())
            self.assertEqual(calls.call_args.kwargs["env"]["GH_HOST"], "github.com")
            with patch.object(cli, "remote_info", return_value=("forge.example", fixture.REPO)):
                status, _, _, calls = _request(_page(), repo=None)
                self.assertEqual(status, 0)
                self.assertEqual(calls.call_args.kwargs["env"]["GH_HOST"], "forge.example")
            self.assertEqual(os.environ["GH_HOST"], "elsewhere.example")


class CaptureTests(unittest.TestCase):
    """Exercise the descriptor used by real gh independently of inline fakes."""

    def setUp(self):
        from zaxbygraph import threads

        self.reader = threads

    def run_child(self, program, *, allowance=64, timeout=5):
        original = subprocess.run

        def local(argv, **kwargs):
            self.assertEqual(tuple(argv), fixture._GH_GRAPHQL_ARGV)
            return original([sys.executable, "-IB", "-c", program], **kwargs)

        with patch("subprocess.run", side_effect=local):
            return self.reader._request_bytes(b"{}", "github.com", allowance, timeout)

    def test_real_descriptor_limit_and_error(self):
        self.assertEqual(
            self.run_child("import os;os.write(2,b'ignored');os.write(1,b'x'*64)"),
            b"x" * 64,
        )
        for program in (
            "import os;os.write(1,b'x'*65)",
            "import os;os.write(1,b'x'*262144)",
            "import sys;sys.exit(3)",
        ):
            with self.subTest(program=program), self.assertRaises(self.reader.ThreadReadError):
                self.run_child(program)

    def test_child_timeout(self):
        with self.assertRaises(self.reader.ThreadReadError):
            self.run_child("import time;time.sleep(2)", timeout=0.1)

    def test_descriptor_and_inline_must_not_mix(self):
        def caller(argv, **kw):
            os.write(kw["stdout"], b"reply")
            return subprocess.CompletedProcess(argv, 0, stdout=b"another")

        with patch("subprocess.run", side_effect=caller):
            with self.assertRaises(self.reader.ThreadReadError):
                self.reader._request_bytes(b"{}", "github.com", 64, 3)

    def test_inherited_writer_does_not_hold_reader_open(self):
        keep = []

        def caller(argv, **kw):
            keep.append(os.dup(kw["stdout"]))
            os.write(kw["stdout"], b"small response")
            return subprocess.CompletedProcess(argv, 0)

        try:
            with patch("subprocess.run", side_effect=caller):
                data = self.reader._request_bytes(b"{}", "github.com", 64, 2)
            self.assertEqual(data, b"small response")
        finally:
            for fd in keep:
                os.close(fd)

    def test_inline_limit_is_in_bytes(self):
        for payload in ("é" * 33, b"z" * 65):
            with (
                self.subTest(payload=payload),
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, payload)),
                self.assertRaises(self.reader.ThreadReadError),
            ):
                self.reader._request_bytes(b"{}", "github.com", 64, 3)

    def test_drain_failure_cannot_pass_as_empty_output(self):
        with (
            patch.object(self.reader, "_pipe_reader", side_effect=OSError("pipe")),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
            self.assertRaises(self.reader.ThreadReadError),
        ):
            self.reader._request_bytes(b"{}", "github.com", 64, 3)

    def test_thread_start_failure_closes_both_ends(self):
        pair = os.pipe()
        with (
            patch("os.pipe", return_value=pair),
            patch("threading.Thread.start", side_effect=RuntimeError("no threads")),
            patch("subprocess.run", side_effect=AssertionError("unready capture started gh")),
            self.assertRaises(self.reader.ThreadReadError),
        ):
            self.reader._request_bytes(b"{}", "github.com", 64, 3)
        for fd in pair:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_missing_gh_is_a_read_error(self):
        with (
            patch("subprocess.run", side_effect=FileNotFoundError("gh")),
            self.assertRaises(self.reader.ThreadReadError),
        ):
            self.reader._request_bytes(b"{}", "github.com", 64, 3)
