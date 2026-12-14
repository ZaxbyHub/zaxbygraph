import io
import json
from contextlib import redirect_stdout

from tests import test_triage_bundle as fixtures
from zaxbygraph.cli import main


class TestDispatch(fixtures._StoreTestCase):
    @classmethod
    def _build(cls, conn):
        fixtures.BundleDisjointTests._build(conn)
        fixtures._insert_edge(conn, fixtures.REPO, 405, "blocked_by", 401)
        conn.commit()

    def run_cli(self, verb, *flags):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = main([verb, "--repo", fixtures.REPO, "--db", str(self.db_path),
                       "--format", "compact", *flags])
        self.assertEqual(rc, 0)
        env = json.loads(output.getvalue())
        self.assertTrue(env["ok"])
        self.assertFalse(env["truncated"])
        return env["data"]

    def test_cross_bundle(self):
        rows = self.run_cli("triage", "--include-gated")["rows"]
        gated = next(r for r in rows if r["number"] == 405)
        self.assertEqual(gated["gates"], ["blocked"])
        self.assertFalse(gated["ranked"])
        data = self.run_cli("bundle", "--count", "2")
        orders = [b["order"] for b in data["bundles"]]
        self.assertTrue(any(401 in order for order in orders))
        for b in data["bundles"]:
            ids = {m["number"] for m in b["members"]}
            order = b["order"]
            self.assertEqual(ids, set(order))
            if 405 in ids:
                self.assertIn(401, ids, orders)
                self.assertLess(order.index(401), order.index(405), orders)
        if not any(405 in order for order in orders):
            self.assertTrue(
                any(
                    r["number"] == 405 and r["reason"]
                    for r in data["unbundled"] + data["dropped"]
                )
            )

    def test_explicit_pool(self):
        requested = {401, 402, 403, 404}
        data = self.run_cli("bundle", "--pool", "401,402,403,404")
        self.assertTrue(data["bundles"])
        self.assertEqual(set(data["pool"]), requested)
        self.assertTrue(
            all(
                m["number"] in requested
                for b in data["bundles"]
                for m in b["members"]
            )
        )

    def test_missing_blocker(self):
        data = self.run_cli("bundle", "--pool", "401,402,403,404,405",
                            "--exclude", "401")
        self.assertNotIn(405, data["pool"])
        self.assertNotIn(401, data["pool"])
        self.assertIn({"number": 405, "reason": "gated"}, data["dropped"])
        self.assertTrue(
            all(
                m["number"] not in (401, 405)
                for b in data["bundles"]
                for m in b["members"]
            )
        )
