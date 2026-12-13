"""Acceptance for bundle cohort metadata and unchanged output shape."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, issue
from test_triage_bundle import BundleDisjointTests, _BulkSource, _pin_synced_at
from zaxbygraph import cli
from zaxbygraph.db import connect, init_schema
from zaxbygraph.mcp_server import CLI_OUTPUT_SHAPES
from zaxbygraph.sync import sync_repo


class BundleWorkstreamCohortTests(unittest.TestCase):
    def test_cohorts_are_sorted_inside_each_bundle_and_keep_member_order(self) -> None:
        """Cohort metadata does not change the advertised top-level data keys."""
        tmp = tempfile.TemporaryDirectory(prefix="zaxbygraph-bundle-cohorts-")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "store.db"

        conn = connect(path)
        try:
            init_schema(conn)
            BundleDisjointTests._build(conn)

            source = _BulkSource()
            cohorts = {
                401: ("workstream:alpha", "area:query"),
                402: ("workstream:alpha", "area:query"),
                403: ("workstream:alpha", "area:query"),
                404: ("workstream:beta", "area:sync"),
                405: ("workstream:beta", "area:sync"),
            }
            for number, labels in cohorts.items():
                body = (
                    f"see src/alpha.py:{number - 400}:1"
                    if number <= 403
                    else f"see src/beta.py:{number - 400}:1"
                )
                record = issue(
                    number,
                    title="Crash in module",
                    body=body,
                    labels=[{"name": label} for label in labels],
                    created_at="2027-05-01T00:00:00Z",
                    updated_at="2027-07-02T00:00:00Z",
                )
                record["reactions"] = {"+1": 10, "total_count": 10}
                source.add_issue(record)
            sync_repo(conn, source, REPO)
            _pin_synced_at(conn)
        finally:
            conn.close()

        argv = [
            "bundle",
            "--db",
            str(path),
            "--repo",
            REPO,
            "--count",
            "2",
            "--format",
            "json",
        ]
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        try:
            os.chdir(tmp.name)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(argv)
        finally:
            os.chdir(previous)

        self.assertEqual(rc, 0, err.getvalue())
        envelope = json.loads(out.getvalue())
        self.assertTrue(envelope.get("ok"), envelope)
        data = envelope["data"]

        expected_data_keys = [
            "bundles",
            "claims_config",
            "closeable_trackers",
            "config_source",
            "derived",
            "dropped",
            "excluded",
            "formula_version",
            "gated",
            "merge_candidates",
            "pool",
            "related_not_bundleable",
            "repo",
            "unbundled",
            "weights",
        ]
        self.assertEqual(CLI_OUTPUT_SHAPES["bundle"]["data_keys"], expected_data_keys)
        self.assertNotIn("workstreams", data)
        self.assertNotIn("areas", data)

        bundles = data["bundles"]
        self.assertEqual(
            [
                [int(member["number"]) for member in bundle["members"]]
                for bundle in bundles
            ],
            [[401, 402, 403], [404, 405]],
        )
        self.assertEqual(bundles[0]["workstreams"], ["alpha"])
        self.assertEqual(bundles[0]["areas"], ["query"])
        self.assertEqual(bundles[1]["workstreams"], ["beta"])
        self.assertEqual(bundles[1]["areas"], ["sync"])
        self.assertTrue(
            all(
                member["workstreams"] == ["alpha"]
                and member["areas"] == ["query"]
                for member in bundles[0]["members"]
            )
        )
        self.assertTrue(
            all(
                member["workstreams"] == ["beta"]
                and member["areas"] == ["sync"]
                for member in bundles[1]["members"]
            )
        )
        self.assertEqual(
            [member["labels"] for bundle in bundles for member in bundle["members"]],
            [
                ["area:query", "workstream:alpha"],
                ["area:query", "workstream:alpha"],
                ["area:query", "workstream:alpha"],
                ["area:sync", "workstream:beta"],
                ["area:sync", "workstream:beta"],
            ],
        )
        self.assertTrue(all(isinstance(member["gates"], list)
                            for bundle in bundles for member in bundle["members"]))
        for first, second in zip(bundles, bundles[1:]):
            self.assertFalse(
                set(first["files"]["direct"]) & set(second["files"]["direct"]),
                "cohort metadata must preserve cross-bundle file disjointness",
            )


if __name__ == "__main__":
    unittest.main()
