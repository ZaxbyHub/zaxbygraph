from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fixtures import REPO, issue
from test_output_contract_92_93_f import seed_corpus
from zaxbygraph.db import connect, init_schema, open_existing
from zaxbygraph.paths import store_db_path
from zaxbygraph.resolve import _freshness
from zaxbygraph.store import bump_watermark, insert_edge, upsert_item_row
from zaxbygraph.sync import sync_repo

from zaxbygraph.resolve import (
    DEFAULT_LIST_LIMIT,
    list_references,
    parse_reference,
    resolve_reference,
)


class ResolveReferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self._saved_env = {key: os.environ.get(key) for key in ("ZAXBYGRAPH_HOME", "ZAXBYGRAPH_DB")}
        os.environ["ZAXBYGRAPH_HOME"] = str(self.root / "stores")
        os.environ.pop("ZAXBYGRAPH_DB", None)
        self.src_path = store_db_path("github.com", "acme/alpha")
        self.src = self._build(
            self.src_path,
            "acme/alpha",
            [(101, 17, "source hub"), (102, 5, "local item five")],
            [
                ("item", "Owner/Repo-B#5", "cross_referenced", "item", "17", "timeline evidence", "timeline"),
                ("item", "owner/repo-b#5", "mentions", "item", "17", "body evidence", "keyword"),
            ],
            "2024-01-03T03:04:05Z",
            "2024-01-02T03:04:05Z",
        )
        self.addCleanup(self.src.close)

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _build(self, path, repo, items, edges=(), full="2025-01-02T00:00:00Z", incr=None,
               *, pending=0, error=None, floor=0, journal="DELETE"):
        conn = connect(path)
        init_schema(conn)
        for item_id, number, title in items:
            raw = issue(number, title=title)
            raw["id"] = item_id
            upsert_item_row(conn, repo, raw, "issue")
        for edge in edges:
            insert_edge(conn, repo, edge)
        bump_watermark(conn, repo, "2025-01-01T00:00:00Z")
        conn.execute(
            "UPDATE sync_state SET last_full_sync_at=?, last_incr_sync_at=?,"
            " full_sync_pending=?, last_error=?, listing_floor_active=? WHERE repo=?",
            (full, incr, pending, error, floor, repo),
        )
        conn.commit()
        conn.execute(f"PRAGMA journal_mode={journal}")
        conn.commit()
        return conn

    def _read_during_edge_removal(self, page_marker, operation):
        self.src.execute("PRAGMA journal_mode=WAL").fetchone()
        with closing(connect(self.src_path)) as writer, closing(open_existing(self.src_path)) as reader:
            def remove_edges(statement):
                if page_marker in statement:
                    writer.execute("DELETE FROM edges")
                    writer.commit()

            reader.set_trace_callback(remove_edges)
            result = operation(reader)
            self.assertEqual(writer.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 0)
            self.assertFalse(reader.in_transaction)
        return result

    def test_resolve_page_and_total_share_snapshot(self) -> None:
        result = self._read_during_edge_removal(
            "SELECT id, src_type, src_id",
            lambda reader: resolve_reference(reader, "owner/repo-b#5", limit=1),
        )
        self.assertEqual(result["total_distinct"], 2)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["refs"]), 1)

    def test_list_page_and_total_share_snapshot(self) -> None:
        result = self._read_during_edge_removal(
            "ORDER BY ref_id COLLATE NOCASE",
            lambda reader: list_references(reader, 17, limit=1),
        )
        self.assertEqual(result["total_distinct"], 1)
        self.assertFalse(result["truncated"])
        self.assertEqual(len(result["refs"]), 1)

    def test_destination_item_and_freshness_share_snapshot(self) -> None:
        dst_path = store_db_path("github.com", "owner/repo-b")
        with closing(self._build(
            dst_path, "owner/repo-b", [(201, 5, "original title")], journal="WAL",
        )) as writer, closing(open_existing(dst_path)) as reader:
            def refresh_destination(statement):
                if "FROM items" in statement:
                    writer.execute("UPDATE items SET title = 'updated title'")
                    writer.execute("UPDATE sync_state SET last_incr_sync_at = '2025-02-01T00:00:00Z'")
                    writer.commit()

            reader.set_trace_callback(refresh_destination)
            with mock.patch("zaxbygraph.resolve.open_existing", return_value=reader):
                result = resolve_reference(self.src, "owner/repo-b#5")
            self.assertEqual(writer.execute("SELECT title FROM items").fetchone()[0], "updated title")
        self.assertEqual(result["freshness"]["destination"]["synced_at"], "2025-01-02T00:00:00Z")
        self.assertEqual(result["item"]["title"], "original title")

    def test_resolver_preserves_existing_transaction(self) -> None:
        self.src.execute("BEGIN")
        try:
            self.src.execute("DELETE FROM edges")
            self.assertEqual(resolve_reference(self.src, "owner/repo-b#5")["refs"], [])
            self.assertTrue(self.src.in_transaction)
        finally:
            self.src.rollback()
        self.assertEqual(len(resolve_reference(self.src, "owner/repo-b#5")["refs"]), 2)

    def test_parse_reference_canonicalizes_slug_and_host(self) -> None:
        cases = (
            ("owner/repo#7", ("github.com", "owner/repo", 7)),
            ("github.com/OWNER/Repo#007", ("github.com", "owner/repo", 7)),
            ("GitHub.com/OWNER/Repo#1234567890", ("github.com", "owner/repo", 1234567890)),
            ("git.enterprise.example:8443/Owner/Repo#5", ("git.enterprise.example_8443", "owner/repo", 5)),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                ref = parse_reference(text)
                self.assertEqual((ref.host, ref.repo, ref.number), expected)

    def test_parse_reference_rejects_bad_ascii_number_and_identity(self) -> None:
        for text in (
            "owner/repo#0", "owner/repo#12345678901", "owner/repo#５",
            "owner/repo#+5", "owner/repo#5_0", "owner/repo#",
            "github.com/owner/repo/extra#5", "../owner/repo#5",
            "bad..host/owner/repo#5", "owner/repo#5#6",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_reference(text)

    def test_resolution_returns_foreign_item_provenance_and_freshness(self) -> None:
        dst_path = store_db_path("github.com", "owner/repo-b")
        dst_conn = self._build(
            dst_path, "owner/repo-b", [(201, 5, "destination title")],
            full="2025-06-08T08:09:10Z", incr="2025-06-07T08:09:10Z", pending=1,
        )
        dst_conn.close()
        data = resolve_reference(
            self.src, "owner/repo-b#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(data["store"], "ok")
        self.assertTrue(data["found"])
        self.assertEqual(data["item"]["title"], "destination title")
        self.assertEqual(data["item"]["number"], 5)
        self.assertEqual(data["item"]["kind"], "issue")
        self.assertEqual(data["repo"], "owner/repo-b")
        self.assertEqual(data["freshness"]["source"], {
            "synced_at": "2024-01-03T03:04:05Z", "complete": True,
        })
        self.assertEqual(data["freshness"]["destination"], {
            "synced_at": "2025-06-08T08:09:10Z", "complete": False,
        })
        self.assertEqual(data["refs"][0]["source"], "timeline")
        self.assertEqual(data["refs"][0]["evidence"], "timeline evidence")
        self.assertEqual(data["truncated"], False)

    def test_resolution_uses_repo_scoped_destination_identity_and_casefolded_edges(self) -> None:
        path = store_db_path("github.com", "owner/repo-b")
        multi = self._build(path, "owner/repo-b", [(301, 5, "right repo")])
        upsert_item_row(multi, "other/repo-c", issue(5, title="wrong repo", state="closed"), "issue")
        bump_watermark(multi, "other/repo-c", None)
        multi.commit()
        self.src.execute(
            "INSERT INTO edges(repo,src_type,src_id,rel,dst_type,dst_id,confidence,evidence,source)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            ("acme/alpha", "item", "OWNER/REPO-B#5", "cross_referenced", "item", "17",
             "EXTRACTED", "mixed case", "timeline"),
        )
        self.src.commit()
        # The canonical destination DB holds a same-number item in another repo;
        # destination item lookup must keep the canonical slug in its WHERE.
        data = resolve_reference(self.src, "owner/repo-b#5", repo="acme/alpha", host="github.com")
        self.assertTrue(data["found"])
        self.assertEqual(data["item"]["title"], "right repo")
        multi.close()

    def test_resolve_mode_bounds_provenance_and_reports_real_total(self) -> None:
        # Final-critic F1: resolve mode must apply the same hard fan-out cap
        # as list mode and must not claim truncated:false / total:0 while
        # emitting an unbounded provenance list.
        ref_id = "owner/bounded#5"
        for index in range(3000):
            insert_edge(
                self.src,
                "acme/alpha",
                ("item", ref_id, "cross_referenced", "item", str(1000 + index),
                 f"evidence {index}", "timeline"),
            )
        self.src.commit()
        data = resolve_reference(
            self.src, ref_id, repo="acme/alpha", host="github.com", limit=200
        )
        self.assertEqual(len(data["refs"]), 200)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["total_distinct"], 3000)
        with self.assertRaises(ValueError):
            resolve_reference(
                self.src, ref_id, repo="acme/alpha", host="github.com", limit=0
            )

    def test_destination_item_is_a_bounded_state_projection(self) -> None:
        # Final-critic F2: destination state must not bypass the item body
        # bound by selecting the whole row.
        dst_path = store_db_path("github.com", "owner/large-body")
        dst = self._build(
            dst_path,
            "owner/large-body",
            [(801, 5, "bounded state")],
        )
        raw = issue(5, title="bounded state", body="x" * 2_000_000)
        raw["id"] = 801
        upsert_item_row(dst, "owner/large-body", raw, "issue")
        dst.commit()
        dst.close()
        data = resolve_reference(
            self.src, "owner/large-body#5", repo="acme/alpha", host="github.com"
        )
        self.assertTrue(data["found"])
        self.assertEqual(data["item"]["title"], "bounded state")
        self.assertNotIn("body", data["item"])
        self.assertLessEqual(len(data["item"]), 16)

    def test_missing_store_and_missing_item_are_typed(self) -> None:
        missing = resolve_reference(
            self.src, "owner/no-such-store#5", repo="acme/alpha", host="github.com"
        )
        self.assertFalse(missing["found"])
        self.assertEqual(missing["store"], "no_store")
        self.assertFalse(store_db_path("github.com", "owner/no-such-store").exists())
        partial_path = store_db_path("github.com", "owner/partial")
        partial = self._build(partial_path, "owner/partial", [(401, 1, "another number")])
        partial.close()
        absent = resolve_reference(
            self.src, "owner/partial#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(absent["store"], "ok")
        self.assertFalse(absent["found"])
        self.assertIsNone(absent["item"])
        self.assertEqual(absent["freshness"]["destination"]["synced_at"], "2025-01-02T00:00:00Z")

    def test_unreadable_destination_is_typed_without_traceback(self) -> None:
        bad = store_db_path("github.com", "owner/broken")
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b"not a sqlite database")
        data = resolve_reference(self.src, "owner/broken#5", repo="acme/alpha", host="github.com")
        self.assertFalse(data["found"])
        self.assertEqual(data["store"], "store_unreadable")
        self.assertTrue(data["store_error"])

    def test_unknown_host_never_aliases_github_store_and_self_alias_is_host_sensitive(self) -> None:
        github = store_db_path("github.com", "owner/repo-b")
        cached = self._build(github, "owner/repo-b", [(501, 5, "github destination")])
        cached.close()
        unknown = resolve_reference(
            self.src, "gitlab.example/owner/repo-b#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(unknown["store"], "no_store")
        self.assertFalse(unknown["found"])
        self.assertEqual(unknown["host"], "gitlab.example")
        same_slug_github = resolve_reference(
            self.src, "github.com/acme/alpha#5", repo="acme/alpha", host="github.com"
        )
        self.assertTrue(same_slug_github["found"])
        self.assertEqual(same_slug_github["item"]["title"], "local item five")
        # A caller-supplied host that contradicts the connection's own store
        # identity is a hard error, never a silent alias (impl-review r2).
        with self.assertRaises(ValueError):
            resolve_reference(
                self.src, "github.com/acme/alpha#5", repo="acme/alpha",
                host="enterprise.example",
            )
        enterprise = self._build(
            store_db_path("enterprise.example", "acme/alpha"), "acme/alpha",
            [(601, 5, "enterprise item five")],
        )
        enterprise.close()
        enterprise_resolved = resolve_reference(
            self.src, "enterprise.example/acme/alpha#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(enterprise_resolved["item"]["title"], "enterprise item five")

    def test_self_reference_on_noncanonical_source_uses_the_supplied_connection(self) -> None:
        # Impl-review round 2 F1: a self-reference against an EXPLICIT or
        # legacy source database must resolve through that supplied
        # connection, never by re-opening the canonical store path. The
        # canonical store for acme/alpha is the setUp fixture; here the
        # caller opens a DIFFERENT database file for the same identity and
        # the canonical path is removed entirely — if the resolver re-opened
        # the canonical path it would answer no_store (or another file's
        # data) instead of this connection's corpus.
        self.src.close()
        self.src_path.unlink()
        legacy = self.root / "legacy-alpha.db"
        conn = self._build(
            legacy, "acme/alpha",
            [(701, 5, "legacy self item"), (702, 17, "legacy hub")],
            [("item", "acme/alpha#5", "cross_referenced", "item", "17", "self evidence", "timeline")],
            "2024-02-03T04:05:06Z",
        )
        try:
            data = resolve_reference(
                conn, "acme/alpha#5", repo="acme/alpha", host="github.com"
            )
            self.assertEqual(data["store"], "ok")
            self.assertTrue(data["found"])
            self.assertEqual(data["item"]["title"], "legacy self item")
            self.assertEqual(data["item"]["number"], 5)
            self.assertEqual(data["freshness"]["source"]["synced_at"], "2024-02-03T04:05:06Z")
            self.assertFalse(self.src_path.exists())
        finally:
            conn.close()
            self.src = self._build(
                self.src_path,
                "acme/alpha",
                [(101, 17, "source hub"), (102, 5, "local item five")],
                [
                    ("item", "Owner/Repo-B#5", "cross_referenced", "item", "17", "timeline evidence", "timeline"),
                    ("item", "owner/repo-b#5", "mentions", "item", "17", "body evidence", "keyword"),
                ],
                "2024-01-03T03:04:05Z",
                "2024-01-02T03:04:05Z",
            )

    def test_identity_inference_requires_unambiguous_repo_and_host(self) -> None:
        inferred = resolve_reference(self.src, "owner/repo-b#5")
        self.assertEqual(inferred["host"], "github.com")
        multi = connect(self.root / "ambiguous.db")
        init_schema(multi)
        bump_watermark(multi, "acme/alpha", None)
        bump_watermark(multi, "acme/beta", None)
        with self.assertRaises(ValueError) as caught:
            resolve_reference(multi, "owner/repo-b#5", host="github.com")
        self.assertIn("ambiguous", str(caught.exception))
        multi.close()

    def test_host_hint_without_repo_resolves_on_a_single_repo_store(self) -> None:
        """An unambiguous single-repo store defaults its recorded identity
        even when a host hint is supplied without a repo, in both modes
        (approved plan; Copilot review, swarm-counsel-adjudicated)."""
        resolved = resolve_reference(self.src, "owner/repo-b#5", host="github.com")
        self.assertEqual(resolved["host"], "github.com")
        self.assertEqual(resolved["repo"], "owner/repo-b")
        listed = list_references(self.src, 5, host="github.com")
        self.assertEqual(listed["host"], "github.com")
        self.assertEqual(listed["repo"], "acme/alpha")

    def test_self_reference_uses_call_connection_only_for_matching_host_and_slug(self) -> None:
        data = resolve_reference(
            self.src, "acme/alpha#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(data["item"]["title"], "local item five")
        self.assertEqual(data["store"], "ok")
        # Same slug under another host is not an in-connection alias.
        data = resolve_reference(
            self.src, "enterprise.example/acme/alpha#5", repo="acme/alpha", host="github.com"
        )
        self.assertEqual(data["store"], "no_store")

    def test_legacy_fallback_requires_current_checkout_identity_and_repo(self) -> None:
        legacy = self.root / ".zaxbygraph" / "history.db"
        legacy.parent.mkdir(parents=True)
        candidate = self._build(legacy, "owner/legacy", [(701, 5, "legacy item")])
        candidate.close()
        with mock.patch("zaxbygraph.resolve.remote_info", return_value=("github.com", "owner/legacy")), \
             mock.patch("zaxbygraph.resolve.legacy_db_paths", return_value=[legacy]):
            found = resolve_reference(
                self.src, "owner/legacy#5", repo="acme/alpha", host="github.com"
            )
            self.assertEqual(found["store"], "ok")
            self.assertEqual(found["item"]["title"], "legacy item")
        with mock.patch("zaxbygraph.resolve.remote_info", return_value=("github.com", "different/repo")), \
             mock.patch("zaxbygraph.resolve.legacy_db_paths", return_value=[legacy]):
            missing = resolve_reference(
                self.src, "owner/legacy#5", repo="acme/alpha", host="github.com"
            )
            self.assertEqual(missing["store"], "no_store")

    def test_list_references_is_distinct_bounded_ordered_and_one_hop(self) -> None:
        edges = []
        for index in range(210):
            edges.append(("item", f"foreign/r{index:03d}#9", "cross_referenced", "item", "17",
                          f"proof {index}", "timeline"))
        for edge in edges:
            insert_edge(self.src, "acme/alpha", edge)
        # Same endpoint and relationship with alternate provenance is another
        # row, not another distinct foreign reference.
        insert_edge(self.src, "acme/alpha", ("item", "foreign/r000#9", "cross_referenced", "item", "17", "later proof", "payload"))
        self.src.commit()
        listed = list_references(self.src, 17, repo="acme/alpha", limit=1000)
        self.assertEqual(DEFAULT_LIST_LIMIT, 50)
        self.assertEqual(len(listed["refs"]), 200)
        self.assertTrue(listed["truncated"])
        self.assertEqual(listed["total_distinct"], 211)
        self.assertEqual(listed["refs"][0]["ref"], "foreign/r000#9")
        self.assertEqual(listed["refs"][0]["source"], "timeline")
        self.assertEqual(listed["refs"][0]["evidence"], "proof 0")
        for limit in (0, -1, True, "2"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                list_references(self.src, 17, repo="acme/alpha", limit=limit)
        with self.assertRaises(LookupError):
            list_references(self.src, 999, repo="acme/alpha")

    def test_list_default_limit_and_two_sided_reference_endpoint(self) -> None:
        insert_edge(self.src, "acme/alpha", (
            "item", "17", "cross_referenced", "item", "foreign/source#4",
            "incoming ref", "timeline",
        ))
        self.src.commit()
        listed = list_references(self.src, 17, repo="acme/alpha")
        self.assertLessEqual(len(listed["refs"]), DEFAULT_LIST_LIMIT)
        self.assertTrue(any(row["ref"] == "foreign/source#4" for row in listed["refs"]))

    def test_list_references_on_genuine_v1_returns_typed_store_unreadable(self) -> None:
        from test_migrations import V1_SCHEMA_SQL

        legacy_path = self.root / "genuine-v1-list.db"
        raw = sqlite3.connect(legacy_path)
        raw.executescript(V1_SCHEMA_SQL)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_incr_sync_at, last_error) VALUES(?,?,?,?,?)",
            ("legacy/repo", "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z",
             "2024-01-03T00:00:00Z", None),
        )
        raw.execute(
            "INSERT INTO items(id,repo,number,kind,title,state,updated_at,raw_json)"
            " VALUES(1,'legacy/repo',1,'issue','legacy','open',"
            "'2024-01-03T00:00:00Z','{}')"
        )
        raw.commit()
        raw.close()

        legacy = open_existing(legacy_path)
        try:
            listed = list_references(legacy, 1, repo="legacy/repo")
            self.assertEqual(listed["store"], "store_unreadable")
            self.assertIn("edges.source", listed["store_error"])
            self.assertEqual(listed["freshness"]["source"], {
                "synced_at": "2024-01-03T00:00:00Z", "complete": True,
            })
        finally:
            legacy.close()

    def test_legacy_v1_freshness_and_resolver_schema_boundary(self) -> None:
        from test_migrations import V1_SCHEMA_SQL

        legacy_path = self.root / "genuine-v1.db"
        raw = sqlite3.connect(legacy_path)
        raw.executescript(V1_SCHEMA_SQL)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_incr_sync_at, last_error) VALUES(?,?,?,?,?)",
            ("legacy/repo", "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z",
             "2024-01-03T00:00:00Z", None),
        )
        raw.execute(
            "INSERT INTO items(id,repo,number,kind,title,state,updated_at,raw_json)"
            " VALUES(1,'legacy/repo',1,'issue','legacy','open',"
            "'2024-01-03T00:00:00Z','{}')"
        )
        raw.commit()
        raw.close()

        legacy = open_existing(legacy_path)
        try:
            self.assertEqual(
                _freshness(legacy, "legacy/repo"),
                {"synced_at": "2024-01-03T00:00:00Z", "complete": True},
            )
            unsupported = resolve_reference(
                legacy, "enterprise.example/owner/foreign#5", repo="legacy/repo",
                host="github.com",
            )
            self.assertEqual(unsupported["store"], "store_unreadable")
            self.assertIn("edges.source", unsupported["store_error"])
            self.assertEqual(unsupported["host"], "enterprise.example")
            self.assertEqual(unsupported["repo"], "owner/foreign")
        finally:
            legacy.close()

        for full_stamp, error in (
            (None, None),
            ("2024-01-02T00:00:00Z", "interrupted"),
        ):
            with self.subTest(last_full_sync_at=full_stamp, last_error=error):
                updated = sqlite3.connect(legacy_path)
                updated.execute(
                    "UPDATE sync_state SET last_full_sync_at=?, last_error=?",
                    (full_stamp, error),
                )
                updated.commit()
                updated.close()
                legacy = open_existing(legacy_path)
                try:
                    self.assertEqual(
                        _freshness(legacy, "legacy/repo"),
                        {"synced_at": "2024-01-03T00:00:00Z", "complete": False},
                    )
                finally:
                    legacy.close()

    def test_list_references_uses_explicit_host_for_noncanonical_source(self) -> None:
        path = self.root / "explicit-enterprise.db"
        conn = self._build(
            path, "acme/alpha", [(901, 17, "explicit source")],
            [("item", "owner/foreign#5", "cross_referenced", "item", "17", "proof", "timeline")],
        )
        try:
            with mock.patch("zaxbygraph.resolve.remote_info", return_value=("enterprise.example", "acme/alpha")):
                resolved = resolve_reference(
                    conn, "enterprise.example/acme/alpha#17", repo="acme/alpha"
                )
                listed = list_references(conn, 17, repo="acme/alpha", host="enterprise.example")
            self.assertEqual(resolved["store"], "ok")
            self.assertTrue(resolved["found"])
            self.assertEqual(resolved["item"]["title"], "explicit source")
            self.assertEqual(listed["host"], "enterprise.example")
            self.assertEqual(listed["refs"][0]["ref"], "owner/foreign#5")
        finally:
            conn.close()

    def test_list_references_host_hint_wins_over_different_remote_origin(self) -> None:
        path = self.root / "host-hint-source.db"
        conn = self._build(
            path, "acme/alpha", [(902, 17, "host hint source")],
            [("item", "owner/foreign#5", "cross_referenced", "item", "17", "proof", "timeline")],
        )
        try:
            with mock.patch(
                "zaxbygraph.resolve.remote_info",
                return_value=("different-origin.example", "some/other-repo"),
            ):
                listed = list_references(
                    conn, 17, repo="acme/alpha", host="explicit-hint.example"
                )
            self.assertEqual(listed["host"], "explicit-hint.example")
        finally:
            conn.close()

    def test_list_references_excludes_malformed_foreign_ids_before_counting(self) -> None:
        for ref_id in (
            "owner//repo#5", "owner/repo#0", "owner/repo/#5",
            "owner/repo/extra#5", "ow!ner/repo#5", "owner/re!po#5",
            "../repo#5", "owner/.#5", "valid/decoy#7", "other/valid#8",
        ):
            insert_edge(
                self.src, "acme/alpha",
                ("item", ref_id, "cross_referenced", "item", "5", "proof", "timeline"),
            )
        self.src.commit()
        expected = ["other/valid#8", "valid/decoy#7"]

        all_refs = list_references(self.src, 5, repo="acme/alpha", limit=20)
        self.assertEqual(all_refs["total_distinct"], len(expected))
        self.assertFalse(all_refs["truncated"])
        self.assertEqual([row["ref"] for row in all_refs["refs"]], expected)

        page = list_references(self.src, 5, repo="acme/alpha", limit=1)
        self.assertEqual(page["total_distinct"], len(expected))
        self.assertTrue(page["truncated"])
        self.assertEqual([row["ref"] for row in page["refs"]], expected[:1])

    def test_list_references_excludes_noncanonical_leading_zero_ids_before_counting(self) -> None:
        """A leading-zero suffix names the same item as its canonical spelling,
        so it must neither double-count nor become a second row (Stage B
        round 6 R2); only the canonical decimal spelling is a valid foreign id."""
        for ref_id in ("valid/decoy#07", "valid/decoy#007", "valid/decoy#7", "other/valid#08"):
            insert_edge(
                self.src, "acme/alpha",
                ("item", ref_id, "cross_referenced", "item", "5", "proof", "timeline"),
            )
        self.src.commit()

        listed = list_references(self.src, 5, repo="acme/alpha", limit=20)
        self.assertEqual(listed["total_distinct"], 1)
        self.assertEqual([row["ref"] for row in listed["refs"]], ["valid/decoy#7"])

    def test_list_references_excludes_nul_foreign_id_before_counting(self) -> None:
        for ref_id in ("owner/repo#5\x00junk", "valid/decoy#7", "other/valid#8"):
            insert_edge(
                self.src, "acme/alpha",
                ("item", ref_id, "cross_referenced", "item", "5", "proof", "timeline"),
            )
        self.src.commit()
        expected = ["other/valid#8", "valid/decoy#7"]

        all_refs = list_references(self.src, 5, repo="acme/alpha", limit=2)
        self.assertEqual(all_refs["total_distinct"], 2)
        self.assertFalse(all_refs["truncated"])
        self.assertEqual([row["ref"] for row in all_refs["refs"]], expected)

    def test_read_only_destination_database_bytes_unchanged_and_wal_sidecars_permitted(self) -> None:
        dest = store_db_path("github.com", "owner/wal-store")
        conn = self._build(dest, "owner/wal-store", [(801, 5, "wal target")], journal="WAL")
        conn.execute("INSERT INTO meta(key,value) VALUES('test','value')")
        conn.commit()
        conn.close()
        before = hashlib.sha256(dest.read_bytes()).digest()
        result = resolve_reference(self.src, "owner/wal-store#5", repo="acme/alpha", host="github.com")
        after = hashlib.sha256(dest.read_bytes()).digest()
        self.assertTrue(result["found"])
        self.assertEqual(before, after)


class ResolveSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = self.root / "history.db"
        seed_corpus(self.db)
        self.saved = {key: os.environ.get(key) for key in ("ZAXBYGRAPH_HOME", "ZAXBYGRAPH_DB")}
        os.environ["ZAXBYGRAPH_HOME"] = str(self.root / "home")
        os.environ["ZAXBYGRAPH_DB"] = str(self.db)

    def tearDown(self) -> None:
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_cli_list_host_hint_wins_over_different_resolver_origin(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from zaxbygraph.cli import main

        path = self.root / "cli-host-hint-source.db"
        source = connect(path)
        init_schema(source)
        upsert_item_row(source, REPO, issue(903, title="cli host hint"), "issue")
        insert_edge(
            source, REPO,
            ("item", "owner/foreign#5", "cross_referenced", "item", "903", "proof", "timeline"),
        )
        bump_watermark(source, REPO, "2025-01-01T00:00:00Z")
        source.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?", ("2025-01-02T00:00:00Z", REPO))
        source.commit()
        source.close()

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("zaxbygraph.cli.remote_info", return_value=("explicit-hint.example", REPO)), \
             mock.patch("zaxbygraph.resolve.remote_info", return_value=("different-origin.example", "some/other-repo")), \
             redirect_stdout(out), redirect_stderr(err):
            code = main([
                "resolve-ref", "--number", "903", "--list",
                "--db", str(path), "--format", "json",
            ])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["data"]["host"], "explicit-hint.example")

    def test_mcp_list_host_hint_wins_over_different_resolver_origin(self) -> None:
        from zaxbygraph import mcp_server

        path = self.root / "mcp-host-hint-source.db"
        source = connect(path)
        init_schema(source)
        upsert_item_row(source, REPO, issue(904, title="mcp host hint"), "issue")
        insert_edge(
            source, REPO,
            ("item", "owner/foreign#5", "cross_referenced", "item", "904", "proof", "timeline"),
        )
        bump_watermark(source, REPO, "2025-01-01T00:00:00Z")
        source.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?", ("2025-01-02T00:00:00Z", REPO))
        source.commit()
        source.close()

        class Context:
            root = self.root
            default_repo = None
            default_db = path
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}), \
             mock.patch.object(mcp_server, "remote_info", return_value=("explicit-hint.example", REPO)), \
             mock.patch.object(mcp_server, "_roots_slugs", return_value=[]), \
             mock.patch("zaxbygraph.resolve.remote_info", return_value=("different-origin.example", "some/other-repo")):
            envelope = mcp_server._tool_resolve_ref({"number": 904}, Context())
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["host"], "explicit-hint.example")

    def test_cli_resolve_list_missing_destination_and_coded_failures(self) -> None:
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        def run(argv):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
            return code, json.loads(out.getvalue()), err.getvalue()

        # A real stored foreign reference in the seeded corpus is supplied by
        # adding an extracted timeline edge, then resolved from the CLI.
        src = connect(self.db)
        insert_edge(src, REPO, ("item", "owner/remote#5", "cross_referenced", "item", "2", "timeline proof", "timeline"))
        insert_edge(src, REPO, ("item", "owner/remote#5", "cross_referenced", "item", "3", "timeline proof 2", "timeline"))
        insert_edge(src, REPO, ("item", "owner/remote#5", "cross_referenced", "item", "4", "timeline proof 3", "timeline"))
        src.commit()
        src.close()
        remote = store_db_path("github.com", "owner/remote")
        remote_conn = connect(remote)
        init_schema(remote_conn)
        upsert_item_row(remote_conn, "owner/remote", issue(5, title="remote target"), "issue")
        bump_watermark(remote_conn, "owner/remote", None)
        remote_conn.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?", ("2025-01-01T00:00:00Z", "owner/remote"))
        remote_conn.commit()
        remote_conn.close()
        code, env, _err = run(["resolve-ref", "owner/remote#5", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertTrue(env["ok"])
        self.assertEqual(env["data"]["item"]["title"], "remote target")
        code, env, _err = run(["resolve-ref", "owner/remote#5", "--limit", "2", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(env["data"]["refs"]), 2)
        self.assertTrue(env["data"]["truncated"])
        self.assertTrue(env["truncated"])
        self.assertEqual(env["data"]["total_distinct"], 3)
        code, env, _err = run(["resolve-ref", "--number", "2", "--list", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertTrue(env["ok"])
        self.assertEqual(env["data"]["refs"][0]["ref"], "owner/remote#5")
        code, env, _err = run(["resolve-ref", "owner/no-store#5", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(env["data"]["store"], "no_store")
        code, env, _err = run(["resolve-ref", "bad ref", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 2)
        self.assertEqual(env["error"]["code"], "bad_request")
        code, env, _err = run(["resolve-ref", "--number", "99999", "--list", "--repo", REPO, "--db", str(self.db), "--format", "json"])
        self.assertEqual(code, 1)
        self.assertEqual(env["error"]["code"], "not_found")

    def _no_corpus_stores(self) -> dict[str, Path]:
        """Source stores in the two 'existing file, no corpus' states the
        shared issue-#72 C10 rule calls no_corpus: a failed FIRST sync (a
        sync_state row, zero items, no completed full sync) and an
        initialized schema with no sync_state row at all (Closeout critic
        FC-1)."""
        failed = self.root / "failed-first-sync.db"
        conn = connect(failed)
        init_schema(conn)
        bump_watermark(conn, REPO, None)
        conn.commit()
        conn.close()
        empty = self.root / "no-sync-state.db"
        conn = connect(empty)
        init_schema(conn)
        conn.commit()
        conn.close()
        return {"failed_first_sync": failed, "no_sync_state": empty}

    def test_cli_resolve_ref_absent_source_corpus_is_no_corpus_exit_three(self) -> None:
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        for label, path in self._no_corpus_stores().items():
            for argv in (["resolve-ref", "owner/remote#5"], ["resolve-ref", "--number", "2", "--list"]):
                with self.subTest(state=label, mode=argv[-1]):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = main(argv + ["--repo", REPO, "--db", str(path), "--format", "json"])
                    env = json.loads(out.getvalue())
                    self.assertEqual(code, 3, env)
                    self.assertEqual(env["error"]["code"], "no_corpus")

    def test_mcp_resolve_ref_absent_source_corpus_is_no_corpus(self) -> None:
        from zaxbygraph import mcp_server

        for label, path in self._no_corpus_stores().items():
            class Context:
                root = self.root
                default_repo = REPO
                default_db = path
                modern = False
                roots_declared = False
                stale_after_s = 0

            for arguments in ({"ref": "owner/remote#5"}, {"number": 2}):
                with self.subTest(state=label, arguments=arguments):
                    with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                        with self.assertRaises(mcp_server.ToolError) as caught:
                            mcp_server._tool_resolve_ref(dict(arguments), Context())
                    self.assertEqual(caught.exception.code_key, "no_corpus")

    def test_source_store_holding_only_other_repos_is_bad_request_on_both_surfaces(self) -> None:
        """The shared read contract (README: 'A DB that holds other repos but
        not the resolved one exits 2 and lists them'): a populated store with
        no sync_state row for the requested repo is a wrong-store request
        error, NOT no_corpus, on the CLI (exit 2) AND MCP (bad_request) —
        only a store with no repos at all is no_corpus (Stage B round 3 R2)."""
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        other = self.root / "other-repo-only.db"
        conn = connect(other)
        init_schema(conn)
        upsert_item_row(conn, "acme/other", issue(1, title="other repo item"), "issue")
        bump_watermark(conn, "acme/other", "2025-01-01T00:00:00Z")
        conn.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                     ("2025-01-02T00:00:00Z", "acme/other"))
        conn.commit()
        conn.close()

        for argv in (["resolve-ref", "owner/remote#5"], ["resolve-ref", "--number", "2", "--list"]):
            with self.subTest(surface="cli", mode=argv[-1]):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = main(argv + ["--repo", REPO, "--db", str(other), "--format", "json"])
                env = json.loads(out.getvalue())
                self.assertEqual(code, 2, env)
                self.assertEqual(env["error"]["code"], "bad_request")
                # README: the wrong-store answer LISTS the held repos.
                self.assertIn("acme/other", env["error"]["message"])

        class Context:
            root = self.root
            default_repo = REPO
            default_db = other
            modern = False
            roots_declared = False
            stale_after_s = 0

        for arguments in ({"ref": "owner/remote#5"}, {"number": 2}):
            with self.subTest(surface="mcp", arguments=arguments):
                with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                    with self.assertRaises(mcp_server.ToolError) as caught:
                        mcp_server._tool_resolve_ref(dict(arguments), Context())
                self.assertEqual(caught.exception.code_key, "bad_request")
                self.assertIn("acme/other", str(caught.exception))

    def test_partially_consolidated_store_prefers_the_canonical_row(self) -> None:
        """A store holding BOTH a pre-fold mixed-case repo row and the canonical
        one must answer from the canonical row, like `item` (exact match) does,
        never from whichever row the case-folded scan hits first (swarm-counsel
        ruling on the Stage B round 6 question; FIX-NOW)."""
        from zaxbygraph.resolve import _freshness, _item_payload

        both = self.root / "both-spellings.db"
        conn = connect(both)
        init_schema(conn)
        mixed = "Acme/Forgegate"
        # The store layer folds case on write, so build the pre-fold row the
        # way a legacy database holds it: write folded, then rewrite the key.
        upsert_item_row(conn, "acme/forgegate", issue(5, title="STALE prefold title"), "issue")
        bump_watermark(conn, "acme/forgegate", "2024-01-01T00:00:00Z")
        # (items.id is the global PK; move it (to a LOWER id, so a rowid-ordered scan hits it first) so the canonical upsert below
        # inserts a second row instead of taking over this one.)
        conn.execute("UPDATE items SET repo=?, id=id-9000 WHERE repo='acme/forgegate'", (mixed,))
        conn.execute("UPDATE sync_state SET repo=? WHERE repo='acme/forgegate'", (mixed,))
        upsert_item_row(conn, "acme/forgegate", issue(5, title="canonical title"), "issue")
        bump_watermark(conn, "acme/forgegate", "2025-06-01T00:00:00Z")
        conn.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                     ("2024-01-02T00:00:00Z", mixed))
        conn.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                     ("2025-06-02T00:00:00Z", "acme/forgegate"))
        conn.commit()
        self.assertEqual(
            {r[0] for r in conn.execute("SELECT repo FROM items")}, {mixed, "acme/forgegate"},
            "fixture must hold BOTH spellings",
        )
        conn.row_factory = sqlite3.Row
        try:
            payload = _item_payload(conn, "acme/forgegate", 5)
            self.assertEqual(payload["title"], "canonical title")
            self.assertEqual(payload["repo"], "acme/forgegate")
            self.assertTrue(_freshness(conn, "acme/forgegate")["synced_at"].startswith("2025-06"))
        finally:
            conn.close()

    def test_items_only_other_repo_store_is_bad_request_on_both_surfaces(self) -> None:
        """The held-repo inventory is sync_state UNION items on every surface:
        a store whose only evidence of another repo is its items rows (no
        sync_state row) is still a wrong-store request error listing it, on MCP
        as on the CLI (Stage B round 6 R1)."""
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        other = self.root / "items-only-other.db"
        conn = connect(other)
        init_schema(conn)
        upsert_item_row(conn, "acme/other", issue(1, title="other repo item"), "issue")
        conn.execute("DELETE FROM sync_state")
        conn.commit()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0], 0)
        self.assertEqual({r[0] for r in conn.execute("SELECT repo FROM items")}, {"acme/other"})
        conn.close()

        for argv in (["resolve-ref", "owner/remote#5"], ["resolve-ref", "--number", "2", "--list"]):
            with self.subTest(surface="cli", mode=argv[-1]):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = main(argv + ["--repo", REPO, "--db", str(other), "--format", "json"])
                env = json.loads(out.getvalue())
                self.assertEqual(code, 2, env)
                self.assertEqual(env["error"]["code"], "bad_request")
                self.assertIn("acme/other", env["error"]["message"])

        class Context:
            root = self.root
            default_repo = REPO
            default_db = other
            modern = False
            roots_declared = False
            stale_after_s = 0

        for arguments in ({"ref": "owner/remote#5"}, {"number": 2}):
            with self.subTest(surface="mcp", arguments=arguments):
                with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                    with self.assertRaises(mcp_server.ToolError) as caught:
                        mcp_server._tool_resolve_ref(dict(arguments), Context())
                self.assertEqual(caught.exception.code_key, "bad_request")
                self.assertIn("acme/other", str(caught.exception))

    def test_items_only_store_holding_the_requested_repo_classifies_like_the_resolver(self) -> None:
        """An items-only store (no sync_state row) that holds the REQUESTED
        repo is no_corpus (canonical spelling) or a consolidate pointer
        (pre-fold spelling) on MCP exactly as on the CLI — never a wrong-store
        error listing the requested repo itself (Stage B round 8 R1)."""
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        for label, spelling, want_code, want_exit, want_text in (
            ("canonical", REPO, "no_corpus", 3, None),
            ("prefold", "Acme/Forgegate", "bad_request", 2, "doctor --consolidate"),
        ):
            db = self.root / f"items-only-{label}.db"
            conn = connect(db)
            init_schema(conn)
            upsert_item_row(conn, REPO, issue(1, title="requested repo item"), "issue")
            if label == "prefold":
                conn.execute("UPDATE items SET repo=?", (spelling,))
            conn.execute("DELETE FROM sync_state")
            conn.commit()
            conn.close()
            repo_arg = REPO if label == "canonical" else "acme/forgegate"

            for argv in (["resolve-ref", "owner/remote#5"], ["resolve-ref", "--number", "2", "--list"]):
                with self.subTest(label=label, surface="cli", mode=argv[-1]):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = main(argv + ["--repo", repo_arg, "--db", str(db), "--format", "json"])
                    env = json.loads(out.getvalue())
                    self.assertEqual(code, want_exit, env)
                    self.assertEqual(env["error"]["code"], want_code)
                    if want_text:
                        self.assertIn(want_text, env["error"]["message"])

            class Context:
                root = self.root
                default_repo = repo_arg
                default_db = db
                modern = False
                roots_declared = False
                stale_after_s = 0

            for arguments in ({"ref": "owner/remote#5"}, {"number": 2}):
                with self.subTest(label=label, surface="mcp", arguments=arguments):
                    with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                        with self.assertRaises(mcp_server.ToolError) as caught:
                            mcp_server._tool_resolve_ref(dict(arguments), Context())
                    self.assertEqual(caught.exception.code_key, want_code)
                    if want_text:
                        self.assertIn(want_text, str(caught.exception))
                    else:
                        self.assertNotIn("this database holds", str(caught.exception))

    def test_source_store_with_only_a_prefold_row_points_at_consolidate_on_both_surfaces(self) -> None:
        """README: a store holding only a pre-fold (mixed-case) row of the
        resolved repo exits 2 and points at `doctor --consolidate` — it is
        never silently treated as the corpus and never reported as another
        repo (Stage B round 4 R3)."""
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main
        from contextlib import redirect_stderr, redirect_stdout

        prefold = self.root / "prefold.db"
        conn = connect(prefold)
        init_schema(conn)
        mixed = "Acme/Forgegate"
        upsert_item_row(conn, mixed, issue(1, title="prefold item"), "issue")
        bump_watermark(conn, mixed, "2025-01-01T00:00:00Z")
        conn.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                     ("2025-01-02T00:00:00Z", mixed))
        conn.commit()
        stored = {r[0] for r in conn.execute("SELECT repo FROM sync_state")}
        conn.close()
        self.assertEqual(stored, {mixed}, "fixture must hold ONLY the mixed-case row")

        for argv in (["resolve-ref", "owner/remote#5"], ["resolve-ref", "--number", "2", "--list"]):
            with self.subTest(surface="cli", mode=argv[-1]):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = main(argv + ["--repo", REPO, "--db", str(prefold), "--format", "json"])
                env = json.loads(out.getvalue())
                self.assertEqual(code, 2, env)
                self.assertEqual(env["error"]["code"], "bad_request")
                self.assertIn("doctor --consolidate", env["error"]["message"])
                self.assertIn(mixed, env["error"]["message"])

        class Context:
            root = self.root
            default_repo = REPO
            default_db = prefold
            modern = False
            roots_declared = False
            stale_after_s = 0

        for arguments in ({"ref": "owner/remote#5"}, {"number": 2}):
            with self.subTest(surface="mcp", arguments=arguments):
                with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                    with self.assertRaises(mcp_server.ToolError) as caught:
                        mcp_server._tool_resolve_ref(dict(arguments), Context())
                self.assertEqual(caught.exception.code_key, "bad_request")
                self.assertIn("doctor --consolidate", str(caught.exception))
                self.assertIn(mixed, str(caught.exception))

    def test_mcp_resolve_ref_tool_is_registered_and_has_two_modes(self) -> None:
        from zaxbygraph import mcp_server

        self.assertIn("resolve_ref", mcp_server._TOOL_SHAPES)
        self.assertIn("resolve_ref", {tool["name"] for tool in mcp_server._TOOLS})
        self.assertIs(mcp_server._TOOL_HANDLERS["resolve_ref"], mcp_server._tool_resolve_ref)
        self.assertIn("resolve-ref", mcp_server.CLI_OUTPUT_SHAPES)
        self.assertEqual(len(mcp_server._TOOL_SHAPES), 22)
        self.assertTrue({"id", "src_id", "dst_id", "source"}.issubset(
            set(mcp_server._TOOL_SHAPES["resolve_ref"]["row_fields"]["refs"])
        ))

    def test_mcp_resolve_handler_preserves_enterprise_host_without_refresh(self) -> None:
        from zaxbygraph import mcp_server

        enterprise_path = store_db_path("enterprise.example", REPO)
        enterprise = connect(enterprise_path)
        init_schema(enterprise)
        upsert_item_row(enterprise, REPO, issue(1, title="enterprise source"), "issue")
        bump_watermark(enterprise, REPO, "2025-01-01T00:00:00Z")
        enterprise.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                           ("2025-01-02T00:00:00Z", REPO))
        enterprise.commit()
        enterprise.close()
        github_path = store_db_path("github.com", REPO)
        github = connect(github_path)
        init_schema(github)
        upsert_item_row(github, REPO, issue(1, title="github destination"), "issue")
        bump_watermark(github, REPO, "2025-02-01T00:00:00Z")
        github.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                       ("2025-02-02T00:00:00Z", REPO))
        github.commit()
        github.close()
        source_before = hashlib.sha256(enterprise_path.read_bytes()).digest()
        destination_before = hashlib.sha256(github_path.read_bytes()).digest()

        class Context:
            root = self.root
            default_repo = None
            default_db = None
            modern = False
            roots_declared = False
            stale_after_s = 0
            sync_runner = staticmethod(lambda *_: (_ for _ in ()).throw(AssertionError("resolver must not refresh")))

        ctx = Context()
        handler = mcp_server._tool_resolve_ref
        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with mock.patch.object(mcp_server, "remote_info", return_value=("enterprise.example", REPO)), \
                 mock.patch.object(mcp_server, "_roots_slugs", return_value=[]), \
                 mock.patch.object(mcp_server, "_read_envelope", side_effect=AssertionError("refresh path used")):
                envelope = handler({"ref": f"github.com/{REPO}#1"}, ctx)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["item"]["title"], "github destination")
        self.assertEqual(envelope["data"]["store"], "ok")
        self.assertEqual(mcp_server._CALL_STATE.host, "enterprise.example")
        self.assertEqual(source_before, hashlib.sha256(enterprise_path.read_bytes()).digest())
        self.assertEqual(destination_before, hashlib.sha256(github_path.read_bytes()).digest())

    def test_mcp_pinned_store_keeps_checkout_derived_host_assertion(self) -> None:
        """A host read from the checkout origin (not defaulted from a bare
        repo slug) is a real identity assertion: a pinned canonical store of
        a DIFFERENT host must be refused, not silently used (Stage B R1)."""
        from zaxbygraph import mcp_server

        github_path = store_db_path("github.com", REPO)
        github = connect(github_path)
        init_schema(github)
        upsert_item_row(github, REPO, issue(1, title="github store"), "issue")
        bump_watermark(github, REPO, "2025-01-01T00:00:00Z")
        github.execute("UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
                       ("2025-01-02T00:00:00Z", REPO))
        github.commit()
        github.close()

        class Context:
            root = self.root
            default_repo = None
            default_db = github_path
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with mock.patch.object(mcp_server, "remote_info", return_value=("enterprise.example", REPO)), \
                 mock.patch.object(mcp_server, "_roots_slugs", return_value=[]):
                with self.assertRaises(mcp_server.ToolError) as caught:
                    mcp_server._tool_resolve_ref({"ref": "owner/remote#5"}, Context())
        self.assertEqual(caught.exception.code_key, "bad_request")
        self.assertIn("host mismatch", str(caught.exception))

    def test_mcp_missing_source_store_is_no_corpus(self) -> None:
        from zaxbygraph import mcp_server

        missing = self.root / "missing-source.db"

        class Context:
            root = self.root
            default_repo = REPO
            default_db = missing
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with self.assertRaises(mcp_server.ToolError) as caught:
                mcp_server._tool_resolve_ref({"ref": "owner/remote#5"}, Context())
        self.assertEqual(caught.exception.code_key, "no_corpus")

    def test_mcp_pinned_enterprise_source_uses_server_default_repo_identity(self) -> None:
        from zaxbygraph import mcp_server

        enterprise_path = store_db_path("enterprise.example", REPO)
        enterprise = connect(enterprise_path)
        init_schema(enterprise)
        upsert_item_row(enterprise, REPO, issue(11, title="default repo enterprise"), "issue")
        bump_watermark(enterprise, REPO, "2025-01-01T00:00:00Z")
        enterprise.execute(
            "UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
            ("2025-01-02T00:00:00Z", REPO),
        )
        enterprise.commit()
        enterprise.close()

        class Context:
            root = self.root
            default_repo = REPO
            default_db = enterprise_path
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            envelope = mcp_server._tool_resolve_ref(
                {"ref": f"enterprise.example/{REPO}#11"}, Context()
            )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["item"]["title"], "default repo enterprise")

    def test_mcp_env_pinned_enterprise_source_uses_explicit_repo(self) -> None:
        from zaxbygraph import mcp_server

        enterprise_path = store_db_path("enterprise.example", REPO)
        enterprise = connect(enterprise_path)
        init_schema(enterprise)
        upsert_item_row(enterprise, REPO, issue(12, title="env pinned enterprise"), "issue")
        bump_watermark(enterprise, REPO, "2025-01-01T00:00:00Z")
        enterprise.execute(
            "UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
            ("2025-01-02T00:00:00Z", REPO),
        )
        enterprise.commit()
        enterprise.close()

        class Context:
            root = self.root
            default_repo = REPO
            default_db = None
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {
            "ZAXBYGRAPH_DB": str(enterprise_path),
            "ZAXBYGRAPH_HOME": str(self.root / "home"),
        }), mock.patch.object(mcp_server, "_roots_slugs", return_value=[]):
            envelope = mcp_server._tool_resolve_ref(
                {"ref": f"enterprise.example/{REPO}#12"}, Context()
            )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["item"]["title"], "env pinned enterprise")

    def test_mcp_pinned_enterprise_source_uses_opened_path_identity(self) -> None:
        from zaxbygraph import mcp_server

        enterprise_path = store_db_path("enterprise.example", REPO)
        enterprise = connect(enterprise_path)
        init_schema(enterprise)
        upsert_item_row(enterprise, REPO, issue(1, title="enterprise pinned source"), "issue")
        bump_watermark(enterprise, REPO, "2025-01-01T00:00:00Z")
        enterprise.execute(
            "UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
            ("2025-01-02T00:00:00Z", REPO),
        )
        enterprise.commit()
        enterprise.close()

        class Context:
            root = self.root
            default_repo = None
            default_db = enterprise_path
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with mock.patch.object(mcp_server, "remote_info", return_value=("enterprise.example", REPO)), \
                 mock.patch.object(mcp_server, "_roots_slugs", return_value=[]):
                envelope = mcp_server._tool_resolve_ref(
                    {"repo": REPO, "ref": f"enterprise.example/{REPO}#1"}, Context()
                )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["host"], "enterprise.example")
        self.assertEqual(envelope["data"]["item"]["title"], "enterprise pinned source")

    def test_explicit_database_enterprise_origin_parity_for_resolve_and_list(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main

        explicit = self.root / "explicit-enterprise-source.db"
        source = connect(explicit)
        init_schema(source)
        upsert_item_row(source, REPO, issue(1, title="enterprise source"), "issue")
        insert_edge(
            source, REPO,
            ("item", "owner/foreign#5", "cross_referenced", "item", "1", "proof", "timeline"),
        )
        bump_watermark(source, REPO, "2025-01-01T00:00:00Z")
        source.execute(
            "UPDATE sync_state SET last_full_sync_at=? WHERE repo=?",
            ("2025-01-02T00:00:00Z", REPO),
        )
        source.commit()
        source.close()

        def run(argv):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
            return code, json.loads(out.getvalue()), err.getvalue()

        with mock.patch("zaxbygraph.cli.remote_info", return_value=("enterprise.example", REPO)):
            resolve_code, resolve_env, _ = run([
                "resolve-ref", f"enterprise.example/{REPO}#1", "--db", str(explicit), "--format", "json",
            ])
            list_code, list_env, _ = run([
                "resolve-ref", "--number", "1", "--list", "--db", str(explicit), "--format", "json",
            ])
        self.assertEqual(resolve_code, 0)
        self.assertEqual(list_code, 0)
        self.assertEqual(resolve_env["data"]["host"], "enterprise.example")
        self.assertEqual(list_env["data"]["host"], "enterprise.example")

        class Context:
            root = self.root
            default_repo = None
            default_db = explicit
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with mock.patch.object(mcp_server, "remote_info", return_value=("enterprise.example", REPO)), \
                 mock.patch.object(mcp_server, "_roots_slugs", return_value=[]):
                mcp_resolved = mcp_server._tool_resolve_ref(
                    {"ref": f"enterprise.example/{REPO}#1"}, Context()
                )
                mcp_listed = mcp_server._tool_resolve_ref({"number": 1}, Context())
        self.assertEqual(mcp_resolved["data"]["host"], "enterprise.example")
        self.assertEqual(mcp_listed["data"]["host"], "enterprise.example")

    def test_cli_and_mcp_v1_freshness_legacy_completeness_cases(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from test_migrations import V1_SCHEMA_SQL
        from zaxbygraph import mcp_server
        from zaxbygraph.cli import main

        legacy = self.root / "legacy-adapter-freshness-v1.db"
        raw = sqlite3.connect(legacy)
        raw.executescript(V1_SCHEMA_SQL)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_incr_sync_at, last_error) VALUES(?,?,?,?,?)",
            (REPO, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z",
             "2024-01-03T00:00:00Z", None),
        )
        raw.execute(
            "INSERT INTO items(id,repo,number,kind,title,state,updated_at,raw_json)"
            " VALUES(1,?,?,?,?,?,?,?)",
            (REPO, 1, "issue", "legacy source", "open", "2024-01-03T00:00:00Z", "{}"),
        )
        raw.commit()
        raw.close()

        class Context:
            root = self.root
            default_repo = REPO
            default_db = legacy
            modern = False
            roots_declared = False
            stale_after_s = 0

        reduced = self.root / "legacy-adapter-reduced-v1.db"
        reduced_db = sqlite3.connect(reduced)
        reduced_db.execute(
            "CREATE TABLE sync_state(repo TEXT PRIMARY KEY, last_full_sync_at TEXT,"
            " last_incr_sync_at TEXT)"
        )
        reduced_db.execute(
            "INSERT INTO sync_state VALUES(?,?,?)",
            (REPO, None, "2024-01-03T00:00:00Z"),
        )
        reduced_db.execute(
            "CREATE TABLE items(id INTEGER PRIMARY KEY, repo TEXT, number INTEGER,"
            " kind TEXT, title TEXT, state TEXT, updated_at TEXT, raw_json TEXT)"
        )
        reduced_db.execute(
            "INSERT INTO items VALUES(1,?,?,?,?,?,?,?)",
            (REPO, 1, "issue", "legacy source", "open", "2024-01-03T00:00:00Z", "{}"),
        )
        reduced_db.commit()
        reduced_db.close()

        cases = (
            (legacy, None, None, False),
            (legacy, "2024-01-02T00:00:00Z", "interrupted", False),
            (reduced, None, None, False),
        )
        for path, full_stamp, error, expected_complete in cases:
            with self.subTest(path=path.name, last_full_sync_at=full_stamp, last_error=error):
                if path == legacy:
                    update = sqlite3.connect(path)
                    update.execute(
                        "UPDATE sync_state SET last_full_sync_at=?, last_error=? WHERE repo=?",
                        (full_stamp, error, REPO),
                    )
                    update.commit()
                    update.close()
                ro = open_existing(path)
                try:
                    self.assertEqual(
                        _freshness(ro, REPO),
                        {"synced_at": "2024-01-03T00:00:00Z", "complete": expected_complete},
                    )
                finally:
                    ro.close()

                out, err = io.StringIO(), io.StringIO()
                with mock.patch("zaxbygraph.cli.resolve_db", return_value=(path, ["--db"])), \
                     redirect_stdout(out), redirect_stderr(err):
                    code = main([
                        "resolve-ref", "owner/destination#5", "--repo", REPO,
                        "--db", str(path), "--format", "json",
                    ])
                cli_env = json.loads(out.getvalue())
                self.assertEqual(code, 0, err.getvalue())
                self.assertEqual(cli_env["freshness"]["synced_at"], "2024-01-03T00:00:00Z")
                self.assertEqual(cli_env["freshness"]["complete"], expected_complete)

                class CaseContext:
                    root = self.root
                    default_repo = REPO
                    default_db = path
                    modern = False
                    roots_declared = False
                    stale_after_s = 0

                with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
                    mcp_env = mcp_server._tool_resolve_ref(
                        {"ref": "owner/destination#5"}, CaseContext()
                    )
                self.assertEqual(mcp_env["freshness"]["synced_at"], "2024-01-03T00:00:00Z")
                self.assertEqual(mcp_env["freshness"]["complete"], expected_complete)

    def test_cli_resolve_ref_v1_store_returns_typed_unreadable(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from test_migrations import V1_SCHEMA_SQL
        from zaxbygraph.cli import main

        legacy = self.root / "legacy-resolve-v1.db"
        raw = sqlite3.connect(legacy)
        raw.executescript(V1_SCHEMA_SQL)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_incr_sync_at, last_error) VALUES(?,?,?,?,?)",
            (REPO, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z",
             "2024-01-03T00:00:00Z", None),
        )
        raw.execute(
            "INSERT INTO items(id,repo,number,kind,title,state,updated_at,raw_json)"
            " VALUES(1,?,?,?,?,?,?,?)",
            (REPO, 1, "issue", "legacy source", "open", "2024-01-03T00:00:00Z", "{}"),
        )
        raw.commit()
        self.assertEqual(raw.execute("SELECT repo FROM sync_state").fetchone()[0], REPO)
        self.assertEqual(raw.execute("SELECT number FROM items").fetchone()[0], 1)
        raw.close()

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("zaxbygraph.cli.resolve_db", return_value=(legacy, ["--db"])), \
             redirect_stdout(out), redirect_stderr(err):
            code = main([
                "resolve-ref", "owner/destination#5", "--repo", REPO,
                "--db", str(legacy), "--format", "json",
            ])
        envelope = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["store"], "store_unreadable")
        self.assertIn("edges.source", envelope["data"]["store_error"])

    def test_mcp_resolve_ref_v1_store_returns_typed_unreadable(self) -> None:
        from test_migrations import V1_SCHEMA_SQL
        from zaxbygraph import mcp_server

        legacy = self.root / "legacy-mcp-v1.db"
        raw = sqlite3.connect(legacy)
        raw.executescript(V1_SCHEMA_SQL)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_incr_sync_at, last_error) VALUES(?,?,?,?,?)",
            (REPO, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z",
             "2024-01-03T00:00:00Z", None),
        )
        raw.execute(
            "INSERT INTO items(id,repo,number,kind,title,state,updated_at,raw_json)"
            " VALUES(1,?,?,?,?,?,?,?)",
            (REPO, 1, "issue", "legacy source", "open", "2024-01-03T00:00:00Z", "{}"),
        )
        raw.commit()
        raw.close()

        class Context:
            root = self.root
            default_repo = REPO
            default_db = legacy
            modern = False
            roots_declared = False
            stale_after_s = 0

        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_DB": "", "ZAXBYGRAPH_HOME": str(self.root / "home")}):
            envelope = mcp_server._tool_resolve_ref(
                {"ref": "owner/destination#5"}, Context()
            )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["store"], "store_unreadable")
        self.assertIn("edges.source", envelope["data"]["store_error"])

    def test_cli_resolve_ref_records_freshness_before_post_open_failure(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from zaxbygraph.cli import main

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("zaxbygraph.cli.list_references", side_effect=LookupError("injected after open")), \
             redirect_stdout(out), redirect_stderr(err):
            code = main([
                "resolve-ref", "--number", "2", "--list", "--repo", REPO,
                "--db", str(self.db), "--format", "json",
            ])
        envelope = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error"]["code"], "not_found")
        self.assertIsNotNone(envelope["freshness"]["synced_at"])

    def test_cli_resolve_ref_jsonl_rows_and_fields_projection(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from zaxbygraph.cli import main

        def run(argv):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
            return code, out.getvalue(), err.getvalue()

        listed = connect(self.db)
        insert_edge(
            listed, REPO,
            ("item", "owner/jsonl-remote#7", "cross_referenced", "item", "2", "proof", "timeline"),
        )
        listed.commit()
        listed.close()
        code, output, _ = run([
            "resolve-ref", "--number", "2", "--list", "--repo", REPO,
            "--db", str(self.db), "--format", "jsonl",
        ])
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in output.splitlines() if line]
        self.assertTrue(rows)
        self.assertTrue(all("ok" not in row and "data" not in row for row in rows))
        # The rows carry the seeded reference's CONTENT, not just the right
        # envelope shape (Stage B round 11: an all-`{}` row set passed).
        seeded = [row for row in rows if row.get("ref") == "owner/jsonl-remote#7"]
        self.assertEqual(len(seeded), 1, rows)
        self.assertEqual(seeded[0]["number"], 7)
        self.assertEqual(seeded[0]["repo"], "owner/jsonl-remote")
        self.assertEqual(seeded[0]["rel"], "cross_referenced")
        self.assertEqual(seeded[0]["source"], "timeline")

        code, output, _ = run([
            "resolve-ref", "--number", "2", "--list", "--repo", REPO,
            "--db", str(self.db), "--fields", "ref,number", "--format", "json",
        ])
        self.assertEqual(code, 0)
        projected = json.loads(output)["data"]
        self.assertTrue(projected["refs"])
        self.assertTrue(all(set(row) == {"ref", "number"} for row in projected["refs"]))
        self.assertIn(
            {"ref": "owner/jsonl-remote#7", "number": 7}, projected["refs"],
        )

    def test_skill_stale_read_paragraph_excepts_resolve_ref_in_both_copies(self) -> None:
        """The stale-reads sentence must carry the resolve_ref no-refresh
        exception AND the explicit-sync instruction in BOTH skill copies. The
        stamp tests only prove each copy matches its own hash, so a restamped
        removal passed them (Stage B round 11, FB-004)."""
        root = Path(__file__).resolve().parents[1]
        for rel in ("skills/zaxbygraph/SKILL.md", "src/zaxbygraph/skills/zaxbygraph/SKILL.md"):
            with self.subTest(copy=rel):
                text = " ".join((root / rel).read_text(encoding="utf-8").split())
                marker = "start one background sync"
                self.assertIn(marker, text)
                sentence = text[text.index(marker):].split("freshness.refreshing", 1)[0]
                self.assertIn("except `resolve_ref`", sentence)
                self.assertIn("never starts one", sentence)
                self.assertIn("run `sync` explicitly to refresh it", sentence)

    def test_mcp_malformed_ref_is_bad_request_not_runtime(self) -> None:
        # Impl-review round 2 F2: the handler must translate its own early
        # parse ValueError to the coded bad_request ToolError (it runs
        # before the handler's try-block, so the dispatcher's generic
        # handler would otherwise downgrade it to runtime). This test calls
        # the handler directly and asserts the raised ToolError; the
        # dispatcher-level envelope mapping is covered by the MCP error
        # contract suites.
        from zaxbygraph import mcp_server

        class Context:
            root = self.root
            default_repo = REPO
            default_db = None
            modern = True
            roots_declared = False
            stale_after_s = 0

        ctx = Context()
        handler = mcp_server._tool_resolve_ref
        with mock.patch.dict(os.environ, {"ZAXBYGRAPH_HOME": str(self.root / "home")}):
            with self.assertRaises(mcp_server.ToolError) as caught:
                handler({"ref": "owner/repo#notanumber"}, ctx)
        self.assertEqual(caught.exception.code_key, "bad_request")
        self.assertIn("invalid reference", caught.exception.message)

    def test_resolve_module_is_only_importer_of_cross_store_open_factory(self) -> None:
        # resolve.py is the only implementation module allowed to open a
        # store OTHER than the caller's own primary one. Modules that open
        # their own primary store (cli.py, mcp_server.py, paths.py legacy
        # probing, snapshot/doctor) may import open_existing; every other
        # module must not. The allowlist below is closed: adding a new
        # cross-store opener outside it fails this test. Discriminating by
        # construction — planting an open_existing import in, say,
        # derive.py turns the test RED (issue #113 review round 1 F3).
        import ast
        source_dir = Path(__file__).resolve().parents[1] / "src" / "zaxbygraph"
        allowed = {
            "cli.py",          # opens the caller's own resolved store
            "mcp_server.py",   # opens the caller's own resolved store
            "paths.py",        # legacy candidate probing (_legacy_has_repo)
            "resolve.py",      # the destination-cache reader under test
            "snapshot.py",     # snapshot publish/pull of the primary store
            "doctor.py",       # consolidate/inspect of candidate stores
            "claims.py",       # live claim pre-read of its own store
            "export.py",       # corpus export of the primary store
        }
        offenders = []
        for path in sorted(source_dir.glob("*.py")):
            if path.name in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "zaxbygraph.db"
                    and any(alias.name == "open_existing" for alias in node.names)
                ):
                    offenders.append(path.name)
        self.assertEqual(
            offenders, [],
            f"modules outside the closed cross-store-open allowlist import "
            f"db.open_existing: {offenders}",
        )
        # Negative control for the scan itself: the pattern must match a
        # planted importer, so a refactor that breaks the AST predicate is
        # caught here rather than by silence.
        planted = ast.parse(
            "from zaxbygraph.db import open_existing", filename="<planted>"
        )
        found = any(
            isinstance(node, ast.ImportFrom) and node.module == "zaxbygraph.db"
            and any(a.name == "open_existing" for a in node.names)
            for node in ast.walk(planted)
        )
        self.assertTrue(found)


if __name__ == "__main__":
    unittest.main()
