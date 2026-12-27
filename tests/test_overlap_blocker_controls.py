"""Cross-surface checks for #204 and #205."""
import unittest

from tests import test_foreign_blocker_gate as gates
from tests import test_overlap_renames as renames
from tests import test_triage_bundle as fixtures
from zaxbygraph import derive, mcp_server
from zaxbygraph.query import pr_overlap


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
