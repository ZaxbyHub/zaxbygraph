"""Projection diagnostics are opt-in and identify evidence omitted by fields.

Issue #155 AC4. These checks use the public CLI emitter and an offline store.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO
from test_mcp import pin_env_for, run_cli, seed_small_db


class ProjectionDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.db = self.root / "history.db"
        seed_small_db(self.db)
        pin_env_for(self, self.root, db=self.db)
        self.base = ["--repo", REPO, "--db", str(self.db), "--format", "json"]

    def _call(self, *args: str) -> tuple[int, dict, str]:
        code, stdout, stderr = run_cli(list(args))
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"projection CLI output was not JSON: {exc}: {stdout[:500]!r}")
        return code, envelope, stderr

    @staticmethod
    def _projection(envelope: dict) -> dict:
        projection = envelope.get("projection")
        if not isinstance(projection, dict):
            raise AssertionError("projection diagnostics are missing from the envelope")
        return projection

    def test_help_discloses_opt_in_and_legacy_default_stays_unchanged(self) -> None:
        code, stdout, _stderr = run_cli(["search", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("--projection-diagnostics", stdout)

        code, legacy, _stderr = self._call(
            "search", "needle", *self.base
        )
        self.assertEqual(code, 0)
        self.assertNotIn("projection", legacy)

    def test_named_and_empty_collections_report_projection_coverage(self) -> None:
        code, envelope, _stderr = self._call(
            "search", "needle", *self.base, "--fields", "title,field_never_stored",
            "--projection-diagnostics",
        )
        self.assertEqual(code, 0)
        rows = envelope["data"]["items"]
        self.assertTrue(rows)
        self.assertTrue(all(set(row) <= {"title"} for row in rows))
        projection = self._projection(envelope)
        self.assertIs(projection["supported"], True)
        items = next(c for c in projection["collections"] if c["path"] == "/items")
        self.assertEqual(items["rows"], len(rows))
        self.assertEqual(items["selected_fields"], ["title", "field_never_stored"])
        self.assertEqual(items["missing_fields"], ["field_never_stored"])

        code, empty, _stderr = self._call(
            "search", "query-with-no-matches", *self.base,
            "--fields", "field_never_stored", "--projection-diagnostics",
        )
        self.assertEqual(code, 0)
        self.assertEqual(empty["data"]["items"], [])
        projection = self._projection(empty)
        items = next(c for c in projection["collections"] if c["path"] == "/items")
        self.assertEqual(items["rows"], 0)
        self.assertEqual(items["selected_fields"], ["field_never_stored"])
        self.assertEqual(items["missing_fields"], [])

    def test_missing_item_sentinel_survives_projection_diagnostics(self) -> None:
        code, envelope, _stderr = self._call(
            "item", "1", "999", *self.base, "--fields",
            "title,field_never_stored", "--projection-diagnostics",
        )
        self.assertEqual(code, 0)
        rows = envelope["data"]
        self.assertEqual(len(rows), 2)
        self.assertIn("not_found", rows[1])
        self.assertIs(rows[1]["not_found"], True)
        projection = self._projection(envelope)
        root_collection = next(c for c in projection["collections"] if c["path"] == "")
        self.assertEqual(root_collection["rows"], 2)
        self.assertEqual(root_collection["selected_fields"], ["title", "field_never_stored"])
        self.assertEqual(root_collection["missing_fields"], ["field_never_stored", "title"])

    def test_jsonl_keeps_stdout_as_rows_and_writes_one_diagnostic_record(self) -> None:
        code, stdout, stderr = run_cli([
            "open", *self.base, "--fields", "title,field_never_stored",
            "--format", "jsonl", "--projection-diagnostics",
        ])
        self.assertEqual(code, 0, stderr)
        records = [json.loads(line) for line in stdout.splitlines() if line]
        self.assertTrue(records)
        self.assertTrue(all(set(row) <= {"title"} for row in records))
        diagnostic_lines = [line for line in stderr.splitlines() if line]
        self.assertEqual(len(diagnostic_lines), 1)
        diagnostic = json.loads(diagnostic_lines[0])
        self.assertEqual(set(diagnostic), {"projection"})
        projection = diagnostic["projection"]
        self.assertIs(projection["supported"], True)
        root_collection = next(c for c in projection["collections"] if c["path"] == "")
        self.assertEqual(root_collection["rows"], len(records))
        self.assertEqual(root_collection["selected_fields"], ["title", "field_never_stored"])
        self.assertEqual(root_collection["missing_fields"], ["field_never_stored"])

    def test_changes_preserves_cursor_data_and_reports_projection_unsupported(self) -> None:
        code, original, _stderr = self._call("changes", *self.base)
        self.assertEqual(code, 0)
        code, diagnosed, _stderr = self._call(
            "changes", *self.base, "--projection-diagnostics"
        )
        self.assertEqual(code, 0)
        self.assertEqual(diagnosed["data"], original["data"])
        self.assertIn("next_cursor", diagnosed["data"])
        projection = self._projection(diagnosed)
        self.assertEqual(projection, {"supported": False, "collections": []})

    def test_empty_sql_array_names_fields_without_claiming_missing_values(self) -> None:
        code, envelope, stderr = self._call(
            "sql", "SELECT 1 AS known WHERE 0", *self.base,
            "--rows", "array", "--fields", "known,unavailable", "--projection-diagnostics",
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(envelope["data"]["rows"], [])
        self.assertEqual(self._projection(envelope)["collections"], [{
            "path": "/rows",
            "selected_fields": ["known", "unavailable"],
            "missing_fields": [],
            "rows": 0,
        }])


class SqlArrayProjectionCostTests(unittest.TestCase):
    def test_wide_rows_do_not_repeat_column_lookups_per_cell(self) -> None:
        from zaxbygraph.cli import _projection_report

        class CountedColumns(list):
            lookups = 0

            def __contains__(self, value):
                self.lookups += 1
                return super().__contains__(value)

            def index(self, value):
                self.lookups += 1
                return super().index(value)

        fields = [f"column_{i}" for i in range(32)]
        columns = CountedColumns(fields)
        selected = [*fields, "unavailable"]
        data = {"columns": columns, "rows": [list(range(32)) for _ in range(40)]}
        report = _projection_report("sql", data, selected, error=None)
        self.assertEqual(report["collections"][0]["missing_fields"], ["unavailable"])
        self.assertLessEqual(columns.lookups, len(selected), "repeated SQL column lookups")


if __name__ == "__main__":
    unittest.main()
