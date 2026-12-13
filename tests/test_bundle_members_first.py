"""Offline acceptance: selected memberships outrank pair diagnostics."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, issue
import test_triage_bundle as fixture
from zaxbygraph import cli
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


def members(data):
    return [[int(m["number"]) if isinstance(m, dict) else int(m)
             for m in group["members"]] for group in data["bundles"]]


class BundleMembersFirstTests(unittest.TestCase):
    def test_selected_groups_survive_rejected_pair_pressure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.db"
            conn = connect(path)
            try:
                init_schema(conn)
                fixture.BundleDisjointTests._build(conn)
                source = fixture._BulkSource()
                # Identical titles without shared paths produce many rejected
                # possible-duplicate pairs alongside the two selected families.
                for n in range(501, 526):
                    source.add_issue(issue(n, title="Crash in module", body="",
                                           updated_at="2028-01-01T00:00:00Z"))
                sync_repo(conn, source, REPO)
                fixture._pin_synced_at(conn)
            finally:
                conn.close()

            def run(budget=None):
                argv = ["bundle", "--db", str(path), "--repo", REPO,
                        "--count", "2", "--format", "json"]
                if budget is not None:
                    argv += ["--budget-tokens", str(budget)]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(argv)
                return rc, json.loads(out.getvalue()), err.getvalue()

            previous = os.getcwd()
            try:
                os.chdir(tmp)  # exclude operator-local configuration
                wide_rc, wide, wide_err = run()
                self.assertEqual(wide_rc, 0, wide_err)
                self.assertTrue(wide["ok"], wide)
                expected = members(wide["data"])
                self.assertEqual(expected, [[401, 402, 403], [404, 405]])
                rc, limited, err = run(4000)
            finally:
                os.chdir(previous)

            self.assertEqual(rc, 0, err)
            self.assertTrue(limited.get("ok"), limited.get("error"))
            self.assertEqual(members(limited["data"]), expected,
                             "BUNDLE_MEMBERS_EVICTED_BEFORE_REJECTED_PAIRS: both groups fit at this budget")
