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

    def run_bundle(self, *flags):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = main([
                "bundle", "--repo", fixtures.REPO, "--db", str(self.db_path),
                "--format", "compact", "--count", "2", *flags,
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


class UngatedSeedReasonTests(_BundleCase):
    edges = ((405, 401),)

    def test_seed_reason_describes_missing_partners(self):
        data = self.run_bundle("--pool", "401,404,405", "--size", "2-2")
        self.assertEqual(data["bundles"], [])
        reasons = {row["number"]: row["reason"] for row in data["unbundled"]}
        self.assertEqual(
            reasons[404],
            "not enough eligible partners (open prerequisites not in the same bundle)",
        )
        self.assertEqual(
            reasons[405], "below affinity floor (no anchored pair with every member)"
        )


class EligibleMemberReasonTests(_BundleCase):
    edges = ((403, 402),)

    def test_member_reports_size_cap_when_seating_its_blocker_fills_the_bundle(self):
        data = self.run_bundle("--pool", "401,402,403", "--size", "2-2")
        self.assertEqual([bundle["order"] for bundle in data["bundles"]], [[401, 402]])
        self.assertEqual(data["unbundled"], [
            {"number": 403, "reason": "membership cap (reached target size)"},
        ])

    def test_same_member_joins_when_the_bundle_has_room(self):
        data = self.run_bundle("--pool", "401,402,403", "--size", "2-3")
        self.assertEqual([bundle["order"] for bundle in data["bundles"]], [[401, 402, 403]])
        self.assertEqual(data["unbundled"], [])

    def test_another_bundle_checks_its_own_prerequisites(self):
        data = self.run_bundle("--pool", "401,402,403,404,405", "--size", "2-2")
        self.assertEqual(
            [bundle["order"] for bundle in data["bundles"]], [[401, 402], [404, 405]]
        )
        self.assertEqual(data["unbundled"], [
            {"number": 403, "reason": "open prerequisites not in the same bundle"},
        ])


class UndersizedGroupReasonTests(_BundleCase):
    edges = ((406, 401),)

    def test_seed_can_have_a_partner_and_still_need_more(self):
        data = self.run_bundle("--pool", "401,402,403,404,405,406", "--size", "3-3")
        self.assertEqual([bundle["order"] for bundle in data["bundles"]], [[401, 402, 403]])
        reasons = {row["number"]: row["reason"] for row in data["unbundled"]}
        self.assertEqual(
            reasons[404],
            "not enough eligible partners (open prerequisites not in the same bundle)",
        )
