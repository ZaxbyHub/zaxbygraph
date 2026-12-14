"""The doctor Graphify check uses only its explicitly selected artifact."""
from __future__ import annotations

import builtins
import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest import mock

from test_snapshot import _git
from zaxbygraph import __version__
from zaxbygraph.cli import main
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
import zaxbygraph.doctor as doctor_mod


class DoctorGraphifyCheckTests(unittest.TestCase):
    def test_explicit_stale_graph_reports_provenance_without_default_cache_access(self) -> None:
        with tempfile.TemporaryDirectory(prefix="doctor-graphify-check_") as name:
            td = Path(name)
            checkout = td / "checkout"
            checkout.mkdir()
            _git("init", "-b", "main", cwd=checkout, check=True)
            _git("commit", "--allow-empty", "-m", "fixture", cwd=checkout, check=True)
            checkout_commit = _git("rev-parse", "HEAD", cwd=checkout).stdout.decode().strip()

            graph_dir = td / "graphify-out"
            graph_dir.mkdir()
            graph_path = graph_dir / "graph.json"
            graph_path.write_text(
                json.dumps({
                    "directed": False,
                    "multigraph": False,
                    "graph": {
                        "schema_version": 1,
                        "graphify_version": "0.9.129",
                        "git_commit": "0123456789ab",
                    },
                    "nodes": [],
                    "edges": [],
                }),
                encoding="utf-8",
            )
            report_path = graph_dir / "GRAPH_REPORT.md"
            report_path.write_text(
                "# Graph Report\n\n"
                "- Built from commit: `0123456789ab`\n",
                encoding="utf-8",
            )

            selected_db = td / "selected" / "history.db"
            selected_db.parent.mkdir()
            conn = connect(selected_db)
            init_schema(conn)
            conn.close()

            isolated_home = td / "isolated-home"
            default_graphify = (isolated_home / ".graphify").resolve()
            before_db = selected_db.read_bytes()
            before_graph = graph_path.read_bytes()
            before_report = report_path.read_bytes()
            default_reads: list[str] = []
            real_open = builtins.open
            real_path_open = Path.open

            def reject_default_graphify(path: object) -> None:
                try:
                    candidate = Path(os.fspath(path)).resolve()
                except (TypeError, ValueError, OSError):
                    return
                if candidate == default_graphify or default_graphify in candidate.parents:
                    default_reads.append(str(candidate))
                    raise AssertionError(
                        f"explicit Graphify check accessed default cache: {candidate}"
                    )

            def guarded_open(path, *args, **kwargs):
                reject_default_graphify(path)
                return real_open(path, *args, **kwargs)

            def guarded_path_open(path, *args, **kwargs):
                reject_default_graphify(path)
                return real_path_open(path, *args, **kwargs)

            cache_alias = isolated_home / ".." / isolated_home.name / ".graphify" / "graph.json"
            with self.assertRaisesRegex(AssertionError, "accessed default cache"):
                guarded_path_open(cache_alias, "rb")
            self.assertEqual(default_reads, [str(default_graphify / "graph.json")])
            default_reads.clear()

            args = [
                "doctor",
                "--repo", "acme/graphify-check",
                "--db", str(selected_db),
                "--graphify-check",
                "--graphify-path", str(graph_dir / ".." / graph_dir.name / graph_path.name),
                "--format", "json",
            ]
            output = io.StringIO()
            with (
                mock.patch.object(Path, "home", return_value=isolated_home),
                mock.patch.object(Path, "open", guarded_path_open),
                mock.patch("builtins.open", guarded_open),
                mock.patch.object(
                    doctor_mod,
                    "scan_skill_copies",
                    return_value={"skill": "zaxbygraph", "copies": []},
                ),
                chdir(checkout),
                redirect_stdout(output),
            ):
                exit_code = main(args)

            self.assertEqual(exit_code, 0, output.getvalue())
            payload = json.loads(output.getvalue())
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["db"], str(selected_db))
            graphify = payload["data"]["graphify"]
            self.assertEqual(graphify["path"], str(graph_path.resolve()))
            self.assertEqual(graphify["artifact_commit"], "0123456789ab")
            self.assertEqual(graphify["checkout_commit"], checkout_commit)
            self.assertTrue(graphify["stale"])
            self.assertEqual(graphify["graphify_version"], "0.9.129")
            self.assertEqual(graphify["db"], str(selected_db.resolve()))
            self.assertEqual(graphify["schema_version"], CURRENT_USER_VERSION)
            self.assertEqual(graphify["tool_version"], __version__)
            self.assertEqual(default_reads, [])
            self.assertEqual(selected_db.read_bytes(), before_db)
            self.assertEqual(graph_path.read_bytes(), before_graph)
            self.assertEqual(report_path.read_bytes(), before_report)


if __name__ == "__main__":
    unittest.main()
