"""Controls for CLI eligibility, cache identity, and the local read snapshot."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, pull, sync_repo
from test_cli_warm_ipc_bridge import run_cli
from warm_read_session import peer
from zaxbygraph import cli, query, warm_ipc, warm_read
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema, open_existing


def populate(path):
    source = FakeGitHubSource()
    for number in range(1, 6):
        source.add_issue(issue(
            number, title=f"Maple record {number}",
            labels=[{"name": "cedar"}] if number in (1, 3, 4) else [],
            author="helper[bot]" if number == 4 else "ada",
        ))
    source.add_pr(issue(6, title="Maple branch", kind="pr", labels=[{"name": "cedar"}]),
                  pull(6))
    source.comment_on(3, "A human reply")
    source.comment_on(3, "Automated response", author="helper[bot]")
    with closing(connect(path)) as conn:
        init_schema(conn)
        sync_repo(conn, source, REPO)


class WarmReadControls(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "reads.db"
        populate(self.path)

    def served(self, session, name, *args):
        cold = run_cli(self.path, "", *args, enabled=False)
        self.assertEqual(cold[0], 0, cold)
        with (patch.object(cli, name, side_effect=AssertionError("local CLI alias ran")),
              patch.object(query, name, side_effect=AssertionError("local query ran")),
              patch.object(warm_ipc, "exchange", wraps=warm_ipc.exchange) as exchange):
            result = run_cli(self.path, session, *args)
        exchange.assert_called_once()
        self.assertEqual(cold, result)
        return json.loads(result[1])["data"]

    def test_kind_page_work_does_not_scale_with_closed_history(self):
        # Measure work, not elapsed time or a particular EXPLAIN string.
        # Both the direct query and the peer run open_items on this schema.
        with closing(connect(self.path)) as conn:
            def page():
                ticks = 0

                def count():
                    nonlocal ticks
                    ticks += 1
                    return 0

                conn.set_progress_handler(count, 100)
                try:
                    rows = query.open_items(conn, 2, 1, repo=REPO.upper(), kind="issue")
                finally:
                    conn.set_progress_handler(None, 0)
                self.assertEqual([r["number"] for r in rows], [5, 4])
                self.assertTrue(all(r["repo"] == REPO for r in rows))
                return rows, ticks

            # One issue-only repository, as in the fixed offline benchmark.
            conn.execute("UPDATE items SET kind='issue', state='closed' WHERE kind='pr'")
            conn.commit()
            before, baseline = page()
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "INSERT INTO items(repo, number, kind, title, state, raw_json)"
                " VALUES (?, ?, 'issue', ?, 'closed', '{}')",
                ((REPO, n, f"closed record {n}") for n in range(10, 4106)),
            )
            # Sample the larger index as PRAGMA optimize can after sync.
            conn.execute("PRAGMA analysis_limit = 400")
            conn.execute("ANALYZE items")
            conn.commit()
            after, observed = page()
            self.assertEqual(after, before)
            # Allow 2,000 more VM instructions for planner/version variation.
            self.assertLessEqual(observed, baseline + 20)
            conn.execute(
                "INSERT INTO items(repo, number, kind, title, state, updated_at, raw_json)"
                " VALUES ('foreign/project', 5, 'issue', 'other', 'open', '2099-01-01', '{}')"
            )
            self.assertEqual(page()[0], before)
            conn.execute("DROP INDEX idx_items_kind_state")
            self.assertEqual(page()[0], before)  # older store without the preferred index

    def test_each_filter_changes_the_result(self):
        with peer(self.path) as server:
            def page(*args):
                rows = self.served(server.session, "open_items", "open", "--limit", "2", *args)
                return [row["number"] for row in rows]

            self.assertEqual(page(), [3, 6])
            self.assertEqual(page("--kind", "issue"), [3, 5])
            self.assertEqual(page("--kind", "pr"), [6])
            self.assertEqual(page("--label", "cedar", "--offset", "1"), [6, 4])
            self.assertEqual(page("--kind", "issue", "--label", "cedar", "--offset", "1"),
                             [4, 1])
            item = self.served(server.session, "item", "item", "3", "--no-bots")
            self.assertEqual([v["body"] for v in item["comments"]], ["A human reply"])
            regular = self.served(server.session, "item", "item", "3")
            self.assertEqual(len(regular["comments"]), 2)
            search = ("search", "Maple", "--limit", "2")
            first = self.served(server.session, "search", *search)
            rest = self.served(server.session, "search", *search, "--offset", "2")
            human = self.served(server.session, "search", *search, "--no-bots")
            self.assertEqual((first["total_matches"], len(first["items"])), (6, 2))
            self.assertEqual((rest["offset"], len(rest["items"])), (2, 2))
            self.assertTrue({r["number"] for r in first["items"]}.isdisjoint(
                r["number"] for r in rest["items"]
            ))
            self.assertEqual(human["total_matches"], 5)
        self.assertEqual(server.stats, {"served": 10, "refused": 0, "reused": 0})

    def test_unsupported_reads_do_not_try_a_peer(self):
        with (patch.object(warm_ipc, "exchange", side_effect=AssertionError("unexpected IPC")),
              patch.object(cli, "_refresh_if_stale", return_value=False) as refresh):
            for args in (
                ("open",), ("open", "--limit", "1001"), ("open", "--limit", "0"),
                ("item", "3", "--as-of", "2026-01-01T00:00:00Z"),
                ("search", "Maple", "--match", "literal"),
                ("search", "Maple", "--match", "broad"),
                ("search", "Maple", "--intent", "report"),
                ("item", "3", "--max-age", "120"),
            ):
                with self.subTest(args=args):
                    result = run_cli(self.path, "123-" + "a" * 32, *args)
                    self.assertEqual(result[0], 0, result)
            refresh.assert_called_once()
            with patch("test_cli_warm_ipc_bridge.REPO", ""):
                for args in (("item", "3"), ("open", "--limit", "2"), ("search", "Maple")):
                    with self.subTest(unfiltered=args):
                        selected = run_cli(self.path, "123-" + "a" * 32, *args)
                        self.assertEqual(selected, run_cli(self.path, "", *args, enabled=False))
                        self.assertEqual(selected[0], 0, selected)

    def test_public_cli_entrypoint_reaches_the_foreground_peer(self):
        with peer(self.path) as server:
            result = subprocess.run(
                [sys.executable, "-B", "-m", "zaxbygraph", "item", "3", "--repo", REPO,
                 "--db", str(self.path), "--format", "json"],
                env={**os.environ, "ZAXBYGRAPH_IPC": "1",
                     "ZAXBYGRAPH_IPC_SESSION": server.session},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=15, check=False,
            )
            self.assertEqual(result.returncode, 0)
        self.assertEqual(server.stats, {"served": 1, "refused": 0, "reused": 0})

    def test_replay_of_the_same_request_does_not_authorize_a_new_nonce(self):
        previous = []
        exchange = warm_ipc.exchange

        def replay(session, request):
            if previous:
                self.assertNotEqual(previous[0]["request"]["nonce"], request["nonce"])
                return previous[0]
            previous.append(exchange(session, request))
            return previous[0]

        with (peer(self.path) as server, patch.object(warm_ipc, "exchange", replay),
              patch.object(cli, "item", wraps=cli.item) as local):
            first = run_cli(self.path, server.session, "item", "3")
            local.assert_not_called()
            self.assertEqual(run_cli(self.path, server.session, "item", "3"), first)
            local.assert_called_once()
        self.assertEqual(server.stats["served"], 1)

    def test_one_cold_read_for_each_invalid_response(self):
        exchange = warm_ipc.exchange
        cold = run_cli(self.path, "", "item", "3", enabled=False)
        with peer(self.path) as server:
            for section, key, value in (
                ("request", "package", "different-build"),
                ("request", "sqlite", "0.0"),
                ("request", "op", "search"),
                ("request", "protocol", True),
                ("request", "repo", "elsewhere/other"),
                ("snapshot", "schema", CURRENT_USER_VERSION + 1),
                ("snapshot", "epoch", "0" * 32),
                ("data", "number", 4),
                ("data", "comments", "wrong shape"),
            ):
                def alter(session, request):
                    response = exchange(session, request)
                    self.assertIsNotNone(response)
                    response[section][key] = value
                    return response

                with (self.subTest(section=section, key=key),
                      patch.object(warm_ipc, "exchange", alter),
                      patch.object(cli, "item", wraps=cli.item) as local):
                    self.assertEqual(run_cli(self.path, server.session, "item", "3"), cold)
                    local.assert_called_once()
        self.assertEqual(server.stats["served"], 9)

    def test_search_cache_tracks_all_arguments_and_committed_inventory(self):
        with peer(self.path) as server:
            def search(*flags):
                return self.served(server.session, "search", "search", "Maple", *flags)

            first = search()
            self.assertEqual(search(), first)
            self.assertEqual(search("--no-bots")["total_matches"], 5)
            self.assertEqual(search()["total_matches"], 6)
            with closing(sqlite3.connect(self.path)) as writer, writer:
                writer.execute("UPDATE items SET title='Elm' WHERE number=5")
            self.assertEqual(search()["total_matches"], 5)
        self.assertEqual(server.stats, {"served": 5, "refused": 0, "reused": 1})


class SnapshotControls(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = (Path(directory.name) / "reads.db").resolve()
        populate(self.path)
        self.reader = warm_read.Reader(self.path, REPO)
        self.request = warm_read._request(
            "search", {"query": "Maple", "limit": 2, "offset": 0, "exclude_bots": False},
            self.path, REPO, "a" * 32,
        )

    def answer(self, request=None):
        deliveries = []

        class Transport:
            def receive(_, deadline):
                return deepcopy(self.request if request is None else request)

            def send(_, reply, deadline):
                deliveries.append(reply)

        self.assertFalse(self.reader.serve_one(Transport(), time.monotonic() + 5))
        self.assertEqual(len(deliveries), 1)
        return deliveries[0]

    def test_reject_invalid_ids_and_shapes_before_open(self):
        invalid = []
        for key, value in (
            ("package", "next"), ("sqlite", "0.0"), ("protocol", True), ("nonce", "bad"),
            ("path", str(self.path) + ".bak"), ("repo", "other/repo"), ("op", "status"),
            ("extra", None),
        ):
            invalid.append(dict(self.request, **{key: value}))
        for key, value in (("limit", True), ("limit", 1001), ("offset", -1),
                           ("offset", 1 << 63), ("exclude_bots", 1), ("sql", "unused")):
            invalid.append(dict(self.request, params=dict(self.request["params"], **{key: value})))
        with patch.object(warm_read, "open_existing", side_effect=AssertionError("opened")):
            for request in invalid:
                with self.subTest(request=request), self.assertRaises(ValueError):
                    self.answer(request)
        self.assertEqual(self.reader.served, 0)

    def test_close_store_before_first_response_byte(self):
        opened, writes = [], []
        other = self.path.with_name("replacement.db")
        populate(other)

        def observe_open(*args, **kwargs):
            conn = open_existing(*args, **kwargs)
            opened.append(conn)
            return conn

        class Transport:
            def receive(_, deadline):
                return self.request

            def send(_, reply, deadline):
                self.assertEqual(len(opened), 1)
                with self.assertRaises(sqlite3.ProgrammingError):
                    opened[0].execute("SELECT 1")
                os.replace(other, self.path)
                writes.append(reply["data"]["items"])

        with patch.object(warm_read, "open_existing", observe_open):
            self.reader.serve_one(Transport(), time.monotonic() + 5)
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(writes[0]), 2)

    def test_fresh_nonce_for_immutable_reuse(self):
        first = self.answer()
        self.assertIsInstance(self.reader.cache[1], bytes)
        self.assertLessEqual(len(self.reader.cache[1]), 128 * 1024)
        first["data"]["items"].clear()
        with patch.object(query, "search", side_effect=AssertionError("reranked")):
            again = self.answer(dict(self.request, nonce="b" * 32))
        self.assertEqual(again["request"]["nonce"], "b" * 32)
        self.assertEqual(len(again["data"]["items"]), 2)
        self.assertEqual(self.reader.reused, 1)

    def test_schema_change_with_unchanged_inventory_refuses_reuse(self):
        initial = self.answer()
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute(f"PRAGMA user_version = {CURRENT_USER_VERSION - 1}")
            token = writer.execute("SELECT token FROM inventory_epoch WHERE id=1").fetchone()[0]
            self.assertEqual(token.hex(), initial["snapshot"]["epoch"])
        with self.assertRaises((ValueError, RuntimeError)):
            self.answer(dict(self.request, nonce="c" * 32))
        self.assertEqual(self.reader.served, 1)
        self.assertEqual(self.reader.reused, 0)

    def test_same_epoch_replacement_is_not_a_cache_hit(self):
        replacement = self.path.with_name("replacement.db")
        populate(replacement)
        old = self.answer()["snapshot"]
        with closing(sqlite3.connect(replacement)) as writer, writer:
            writer.execute("UPDATE items SET title='Elm' WHERE number=5")
            writer.execute("UPDATE inventory_epoch SET token=?", (bytes.fromhex(old["epoch"]),))
        os.replace(replacement, self.path)
        updated = self.answer(dict(self.request, nonce="d" * 32))
        self.assertNotEqual(updated["snapshot"]["file"], old["file"])
        self.assertEqual(updated["snapshot"]["epoch"], old["epoch"])
        self.assertEqual(updated["data"]["total_matches"], 5)
        self.assertEqual(self.reader.reused, 0)

    def test_oversized_and_failed_deliveries_do_not_populate_cache(self):
        with patch.object(query, "search", return_value={"payload": "x" * (129 * 1024)}):
            self.answer()
        self.assertIsNone(self.reader.cache)

        class Broken:
            def receive(_, deadline):
                return self.request

            def send(_, reply, deadline):
                raise BrokenPipeError("lost the client")

        with self.assertRaises(BrokenPipeError):
            self.reader.serve_one(Broken(), time.monotonic() + 5)
        self.assertIsNone(self.reader.cache)
        self.assertEqual(self.reader.served, 1)
