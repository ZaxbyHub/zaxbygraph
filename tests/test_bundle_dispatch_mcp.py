"""Exercise bundle dependency rules over the MCP JSON-RPC transport."""

import io
import json
from contextlib import redirect_stdout

from tests import test_mcp, test_triage_bundle as fixtures
from tests import test_zmem_bundle_dispatch as dispatch_fixture
from zaxbygraph.cli import main


def _no_sync(*args, **kwargs):
    raise AssertionError("The offline MCP bundle fixture must not run sync")


class _McpBundleCase(fixtures._StoreTestCase):
    def call_both(self, session, *, pool=None):
        arguments = {"count": 2, "budget_tokens": 20000}
        cli_arguments = ["bundle", "--repo", fixtures.REPO, "--db", str(self.db_path),
                         "--format", "compact", "--count", "2", "--budget-tokens", "20000"]
        if pool is not None:
            arguments["pool"] = pool
            cli_arguments += ["--pool", ",".join(str(number) for number in pool)]

        response = session.call_tool("bundle", arguments)
        result, envelope = test_mcp.tool_envelope(self, response, "bundle")
        self.assertFalse(result.get("isError", False), result)
        self.assertTrue(envelope["ok"], envelope)
        self.assertFalse(envelope["truncated"])

        output = io.StringIO()
        with redirect_stdout(output):
            rc = main(cli_arguments)
        self.assertEqual(rc, 0)
        cli = json.loads(output.getvalue())
        self.assertTrue(cli["ok"], cli)
        self.assertFalse(cli["truncated"])
        return envelope["data"], cli["data"]

    def session(self):
        return test_mcp.McpSession(
            self, cwd=self._hermetic_cwd.name, repo=fixtures.REPO,
            db=str(self.db_path), stale_after_s=10**9, sync_runner=_no_sync,
        )

    def assert_same_selection(self, mcp, cli):
        self.assertEqual(mcp["pool"], cli["pool"])
        self.assertEqual([b["order"] for b in mcp["bundles"]],
                         [b["order"] for b in cli["bundles"]])
        self.assertEqual(mcp["dropped"], cli["dropped"])


class McpBundleDispatchTests(_McpBundleCase):
    @classmethod
    def _build(cls, conn):
        dispatch_fixture.TestDispatch._build(conn)

    def test_explicit_pool_and_cross_bundle_dependencies(self):
        session = self.session()
        try:
            session.initialize()
            explicit, explicit_cli = self.call_both(session, pool=[401, 402, 403, 404])
            self.assertEqual(set(explicit["pool"]), {401, 402, 403, 404})
            self.assertTrue(explicit["bundles"])
            for bundle in explicit["bundles"]:
                self.assertNotIn(405, bundle["order"])
            self.assert_same_selection(explicit, explicit_cli)

            default, default_cli = self.call_both(session)
            self.assertTrue(default["bundles"])
            orders = [bundle["order"] for bundle in default["bundles"]]
            self.assertTrue(any(401 in order for order in orders))
            for order in orders:
                if 405 in order:
                    self.assertIn(401, order)
                    self.assertLess(order.index(401), order.index(405))
            if all(405 not in order for order in orders):
                self.assertTrue(any(row["number"] == 405 and row.get("reason")
                                    for row in default["unbundled"] + default["dropped"]))
            self.assert_same_selection(default, default_cli)
        finally:
            session.stop()


class McpBundlePositiveControlTests(_McpBundleCase):
    @classmethod
    def _build(cls, conn):
        fixtures.BundlePayloadTests._build(conn)

    def test_same_bundle_prerequisite_remains_actionable(self):
        session = self.session()
        try:
            session.initialize()
            mcp, cli = self.call_both(session, pool=[501, 502])
            bundle = next(b for b in mcp["bundles"] if b["order"] == [501, 502])
            dependent = next(m for m in bundle["members"] if m["number"] == 502)
            self.assertTrue(dependent["gate_relaxed"])
            self.assert_same_selection(mcp, cli)
        finally:
            session.stop()
