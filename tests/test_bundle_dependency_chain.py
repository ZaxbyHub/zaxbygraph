"""Bundle dispatch must keep dependency chains within their assigned bundle."""

import io
import json
from contextlib import redirect_stdout

from tests import test_triage_bundle as fixtures
from zaxbygraph.cli import main


class _BundleCase(fixtures._StoreTestCase):
    edges = ()

    @classmethod
    def _build(cls, conn):
        fixtures.BundleDisjointTests._build(conn)
        for dependent, prerequisite in cls.edges:
            fixtures._insert_edge(conn, fixtures.REPO, dependent, "blocked_by", prerequisite)
        conn.commit()

    def run_bundle(self):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = main([
                "bundle", "--repo", fixtures.REPO, "--db", str(self.db_path),
                "--format", "compact", "--count", "2",
            ])
        self.assertEqual(rc, 0)
        envelope = json.loads(output.getvalue())
        self.assertTrue(envelope["ok"])
        self.assertFalse(envelope["truncated"])
        return envelope["data"]


class DependencyChainTests(_BundleCase):
    # 401 is in the alpha family, while 404 and 405 are in the beta family.
    edges = ((404, 401), (405, 404))

    def test_every_chain_link_is_in_the_same_bundle_and_ordered(self):
        data = self.run_bundle()
        self.assertTrue(data["bundles"], "independent work must remain available")
        for bundle in data["bundles"]:
            order = bundle["order"]
            for dependent, prerequisite in self.edges:
                if dependent in order:
                    self.assertIn(prerequisite, order, f"{dependent} lacks {prerequisite}: {order}")
                    self.assertLess(order.index(prerequisite), order.index(dependent))

        returned = {number for bundle in data["bundles"] for number in bundle["order"]}
        omitted = {row["number"] for row in data["unbundled"] + data["dropped"] if row.get("reason")}
        for dependent, _ in self.edges:
            if dependent not in returned:
                self.assertIn(dependent, omitted)


class DependencyCycleTests(_BundleCase):
    edges = ((404, 405), (405, 404))

    def test_cycle_is_not_returned_as_actionable_work(self):
        data = self.run_bundle()
        self.assertTrue(data["bundles"], "independent work must remain available")
        returned = {number for bundle in data["bundles"] for number in bundle["order"]}
        self.assertTrue({401, 402, 403} & returned)
        self.assertFalse({404, 405} & returned)
