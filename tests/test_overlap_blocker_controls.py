"""Cross-surface checks for #204 and #205."""
import json
import unittest

from tests import test_foreign_blocker_gate as gates
from tests.fixtures import issue
from tests import test_overlap_renames as renames
from tests import test_triage_bundle as fixtures
from zaxbygraph import derive, mcp_server
from zaxbygraph.query import pr_overlap
from zaxbygraph.store import upsert_item_row


class CollisionAndGateControls(unittest.TestCase):
    def test_per_pr_file_count_and_optional_surfaces(self):
        with renames._store() as (conn, path):
            # Both PRs have this path. Count each (PR, file) once, even with
            # repeated input numbers and unusable, non-null previous names.
            conn.execute(
                "UPDATE pr_files SET status = 'renamed',"
                " previous_path = CASE number WHEN 510 THEN ' ' ELSE path END"
                " WHERE repo = ? AND number IN (510, 520) AND path = 'src/core.py'",
                (fixtures.REPO,),
            )
            conn.commit()
            numbers = [520, 510, 520]
            key = "unknown_rename_origins"
            data = pr_overlap(conn, numbers, repo=fixtures.REPO)
            self.assertEqual(data[key], 2)
            self.assertEqual(data["pairs"], [{"a": 520, "b": 510, "shared": ["src/core.py"]}])

            args = ("overlap", "520", "510", "520", "--db", str(path), "--repo", fixtures.REPO)
            self.assertEqual(fixtures._cli_json(*args, "--format", "json")["data"], data)
            code, out, err = fixtures._run_cli(*args, "--format", "text")
            self.assertEqual(code, 0, err)
            self.assertIn("unknown_rename_origins: 2", out.decode("utf-8"))

            ctx = mcp_server._Context(
                None, None, path.parent, 3600, None,
                default_repo=fixtures.REPO, default_db=str(path),
            )
            result = mcp_server._tool_pr_overlap({"numbers": numbers, "repo": fixtures.REPO}, ctx)
            self.assertEqual(result["data"], data)
            for tool in ("pr_overlap", "bundle"):
                schema = mcp_server._output_schema_for(tool)["properties"]["data"]
                self.assertEqual(schema["properties"][key]["type"], "integer")
                self.assertNotIn(key, schema.get("required", []))

            # The scan of open PRs includes 520 only. Trimming must keep this disclosure.
            budgeted = derive.bundle(
                conn, fixtures.REPO, pool=[501, 502], budget_tokens=1,
            )
            self.assertIs(budgeted["truncated"], True)
            self.assertEqual(budgeted[key], 1)

    def test_malformed_total_does_not_abort_selection(self):
        with gates._store() as (conn, path):
            gates._remove_local_edge(conn)
            gates._set_count(conn, 0)
            conn.execute(
                "UPDATE items SET dependencies_total_blocked_by = 'unknown'"
                " WHERE repo = ? AND number = 502", (fixtures.REPO,),
            )
            conn.commit()
            self.assertTrue(gates._triage(path)["ranked"])
            self.assertIn({501, 502}, gates._bundle_members(path))
            decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
            self.assertNotIn("blocked", decision["gates"])

            # A bad total must not cancel valid evidence of an open blocker.
            gates._edge(conn, 502, "external/project#3")
            gates._set_count(conn, 1)
            conn.commit()
            gates._assert_held(path)

    def test_bad_open_count_does_not_override_known_edges(self):
        with gates._store() as (conn, path):
            for invalid in ("unknown", 2.5, -2):
                with self.subTest(invalid=invalid):
                    gates._set_count(conn, invalid)
                    conn.commit()
                    decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
                    self.assertIn("blocked", decision["gates"])
                    self.assertEqual(decision["blocking"]["open_items"], [501])
                    self.assertEqual(decision["blocking"]["count"], 1)
                    self.assertNotIn("unresolved", decision["blocking"])
                    self.assertIn({501, 502}, gates._bundle_members(path))

    def test_invalid_counts_without_edges_stay_unknown(self):
        with gates._store() as (conn, path):
            conn.execute("DELETE FROM edges WHERE rel = 'blocked_by'")
            for invalid in ("unknown", 1.5, -1):
                with self.subTest(invalid=invalid):
                    conn.execute(
                        "UPDATE items SET dependencies_blocked_by = ?,"
                        " dependencies_blocking = ? WHERE repo = ? AND number = 502",
                        (invalid, invalid, fixtures.REPO),
                    )
                    conn.commit()
                    decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
                    self.assertNotIn("blocked", decision["gates"])
                    self.assertIsNone(decision["blocking"]["count"])
                    self.assertTrue(gates._triage(path)["ranked"])

    def test_listing_dependency_counts_resist_sqlite_coercion(self):
        fields = ("blocked_by", "blocking", "total_blocked_by", "total_blocking")
        with gates._store() as (conn, path):
            gates._remove_local_edge(conn)
            gates._edge(conn, 502, "outside/project#501")
            raw = issue(502)
            raw["id"] = conn.execute(
                "SELECT id FROM items WHERE repo = ? AND number = 502", (fixtures.REPO,),
            ).fetchone()[0]

            def ingest():
                upsert_item_row(conn, fixtures.REPO, raw, "issue")
                conn.commit()
                return tuple(conn.execute(
                    "SELECT dependencies_blocked_by, dependencies_blocking,"
                    " dependencies_total_blocked_by, dependencies_total_blocking"
                    " FROM items WHERE repo = ? AND number = 502", (fixtures.REPO,),
                ).fetchone())

            for invalid in (True, False, "1", 1.0, -1, 2**63):
                with self.subTest(invalid=invalid):
                    raw["issue_dependencies_summary"] = dict.fromkeys(fields, invalid)
                    self.assertEqual(ingest(), (None,) * 4)
                    self.assertNotIn("blocked", gates._triage(path)["gates"])

            raw["issue_dependencies_summary"] = dict(zip(fields, (1, 0, 1, 0)))
            self.assertEqual(ingest(), (1, 0, 1, 0))
            gates._assert_held(path)
            del raw["issue_dependencies_summary"]
            self.assertEqual(ingest(), (1, 0, 1, 0))
            raw["issue_dependencies_summary"] = None
            self.assertEqual(ingest(), (None,) * 4)
            self.assertNotIn("blocked", gates._triage(path)["gates"])

    def test_legacy_counts_require_valid_original_types(self):
        for original, stored, target in ((True, 1, "outside/project#501"),
                                         ("2", 2, 503), (2.0, 2, 503)):
            with self.subTest(original=original), gates._store() as (conn, path):
                gates._remove_local_edge(conn)
                if target == 503:
                    conn.execute("UPDATE items SET state = 'closed' WHERE number = 503")
                gates._edge(conn, 502, target)
                self._legacy_count(conn, original, stored)
                self.assertTrue(gates._triage(path)["ranked"])
                self.assertIn({501, 502}, gates._bundle_members(path))
                decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
                self.assertNotIn("blocked", decision["gates"])
                self.assertNotIn("unresolved", decision["blocking"])

                # The same stored integer with faithful raw evidence still gates.
                self._legacy_count(conn, stored, stored)
                gates._assert_held(path)

    def _legacy_count(self, conn, original, stored):
        raw = issue(502)
        raw["id"] = conn.execute(
            "SELECT id FROM items WHERE repo = ? AND number = 502", (fixtures.REPO,),
        ).fetchone()[0]
        raw["issue_dependencies_summary"] = {"blocked_by": original}
        conn.execute(
            "UPDATE items SET raw_json = ?, dependencies_blocked_by = ?"
            " WHERE repo = ? AND number = 502", (json.dumps(raw), stored, fixtures.REPO),
        )
        conn.commit()
        return raw

    def test_legacy_summary_only_discards_contradicted_fields(self):
        with gates._store() as (conn, path):
            gates._remove_local_edge(conn)
            gates._edge(conn, 502, 503)
            conn.execute("UPDATE items SET state = 'closed' WHERE number = 503")
            raw = self._legacy_count(conn, 1, 1)
            raw["issue_dependencies_summary"].update(
                total_blocked_by="2", blocking=True, total_blocking=4,
            )
            conn.execute(
                "UPDATE items SET raw_json = ?, dependencies_total_blocked_by = 2,"
                " dependencies_blocking = 1, dependencies_total_blocking = 4"
                " WHERE repo = ? AND number = 502", (json.dumps(raw), fixtures.REPO),
            )
            conn.commit()
            # An untrustworthy total cannot reopen an accounted local closure.
            self.assertTrue(gates._triage(path)["ranked"])
            del raw["issue_dependencies_summary"]
            upsert_item_row(conn, fixtures.REPO, raw, "issue")
            conn.commit()
            self.assertEqual(tuple(conn.execute(
                "SELECT dependencies_blocked_by, dependencies_total_blocked_by,"
                " dependencies_blocking, dependencies_total_blocking FROM items"
                " WHERE repo = ? AND number = 502", (fixtures.REPO,),
            ).fetchone()), (1, None, None, 4))
            self.assertTrue(gates._triage(path)["ranked"])

    def test_legacy_no_edges_decision_count(self):
        with gates._store() as (conn, path):
            conn.execute("DELETE FROM edges WHERE rel = 'blocked_by'")
            self._legacy_count(conn, "2", 2)
            decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
            self.assertIsNone(decision["blocking"]["count"])
            self.assertNotIn("blocked", decision["gates"])
            self.assertTrue(gates._triage(path)["ranked"])

    def test_legacy_count_is_checked_before_losing_the_raw_payload(self):
        for original, expected in ((True, None), ("2", None), (2, 2)):
            with self.subTest(original=original), gates._store() as (conn, path):
                gates._remove_local_edge(conn)
                gates._edge(conn, 502, "outside/project#501")
                raw = self._legacy_count(conn, original, int(original))
                del raw["issue_dependencies_summary"]
                upsert_item_row(conn, fixtures.REPO, raw, "issue")
                conn.commit()
                stored = conn.execute(
                    "SELECT dependencies_blocked_by FROM items WHERE repo = ? AND number = 502",
                    (fixtures.REPO,),
                ).fetchone()[0]
                self.assertEqual(stored, expected)
                self.assertEqual("blocked" in gates._triage(path)["gates"], expected is not None)

    def test_decision_distinguishes_known_and_unresolved_blockers(self):
        with gates._store() as (conn, _):
            gates._edge(conn, 502, "outside/project#501")
            gates._set_count(conn, 2)
            conn.commit()
            view = derive.brief(conn, fixtures.REPO, 502, view="decision")
            self.assertIn("blocked", view["gates"])
            blockers = view["blocking"]
            self.assertEqual(blockers["open_items"], [501])
            self.assertEqual(blockers["source"], "dependencies_blocked_by")
            self.assertEqual(blockers["count"], 2)
            self.assertEqual(blockers["unresolved"]["count"], 1)
            self.assertEqual(blockers["unresolved"]["reported_open_count"], 2)
            self.assertEqual(blockers["unresolved"]["known_local_open_count"], 1)

    def test_missing_total_column_and_no_local_blocker(self):
        with gates._store() as (conn, _):
            gates._remove_local_edge(conn)
            gates._edge(conn, 502, "outside/project#501")
            gates._set_count(conn, 1)
            conn.commit()
            columns = [r[1] for r in conn.execute("PRAGMA table_info(items)")]
            columns.remove("dependencies_total_blocked_by")
            conn.execute("CREATE TEMP VIEW items AS SELECT " + ", ".join(columns) + " FROM main.items")
            decision = derive.brief(conn, fixtures.REPO, 502, view="decision")
            self.assertIn("blocked", decision["gates"])
            self.assertEqual(decision["blocking"]["open_items"], [])
            self.assertEqual(decision["blocking"]["count"], 1)
            self.assertEqual(decision["blocking"]["unresolved"]["count"], 1)
