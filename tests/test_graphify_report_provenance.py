"""A report beside an artifact does not bind the artifact to a commit."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zaxbygraph.doctor import inspect_graphify


class GraphifyReportProvenanceTests(unittest.TestCase):
    def test_a_matching_unbound_report_cannot_certify_artifact_freshness(self):
        commit = "1" * 40
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        artifact = Path(folder.name) / "graph.json"
        artifact.write_text(
            json.dumps({"graph": {"graphify_version": "0.9.129"}, "nodes": []}),
            encoding="utf-8",
        )
        (artifact.parent / "GRAPH_REPORT.md").write_text(
            "- Built from commit: " + chr(96) + commit + chr(96) + chr(10),
            encoding="utf-8",
        )
        with (
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, commit, "")),
            patch("zaxbygraph.doctor._faithful_copy", return_value=False),
        ):
            result = inspect_graphify(artifact, artifact.parent, artifact.parent / "unused.db")
        self.assertIsNone(result["artifact_commit"])
        self.assertEqual(result["report_commit"], commit)
        self.assertIsNone(result["stale"])
