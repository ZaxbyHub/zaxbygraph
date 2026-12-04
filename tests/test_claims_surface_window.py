import argparse
import unittest
from unittest.mock import patch

from zaxbygraph import claims, cli, mcp_server


class ClaimsWindowSurfaceTests(unittest.TestCase):
    def test_cli_accepts_window_only_with_live(self):
        args = cli.build_parser().parse_args(["claims", "--live", "--window-only"])
        self.assertTrue(args.live)
        self.assertTrue(args.window_only)

    def test_cli_rejects_window_only_without_live(self):
        args = argparse.Namespace(window_only=True, live=False)
        with patch.object(cli, "emit_failure", return_value=2) as emit_failure:
            result = cli.cmd_claims(args)
        self.assertEqual(result, 2)
        self.assertEqual(emit_failure.call_args.args[2], "--window-only requires --live")
        self.assertEqual(emit_failure.call_args.kwargs["code_key"], "bad_request")

    def test_cli_passes_window_only_to_reader(self):
        args = argparse.Namespace(live=True, window_only=True)
        with patch.object(cli, "_run_claims_live", return_value=0) as run_live:
            cli.cmd_claims(args)
        flow = run_live.call_args.args[1]
        with patch.object(cli.claims_mod, "list_claims_live", return_value={"claims": []}) as reader:
            flow("o/r", {"_config_source": "built-ins"})
        self.assertTrue(reader.call_args.kwargs["window_only"])

    def test_cli_refusal_preserves_structured_kind(self):
        args = argparse.Namespace(live=True, window_only=False)
        with patch.object(cli, "_run_claims_live", return_value=0) as run_live:
            cli.cmd_claims(args)
        flow = run_live.call_args.args[1]
        for kind in ("page_cap", "text_budget"):
            with self.subTest(kind=kind):
                failure = cli.claims_mod.GhFailure("refused", kind=kind)
                with patch.object(cli.claims_mod, "list_claims_live", side_effect=failure):
                    outcome, data, _ = flow("o/r", {"_config_source": "built-ins"})
                self.assertEqual(outcome, "github_unreachable")
                self.assertEqual(data["details"]["kind"], kind)

    def test_mcp_window_only_is_declared_and_forwarded(self):
        claims_tool = next(t for t in mcp_server._TOOLS if t["name"] == "claims")
        props = claims_tool["inputSchema"]["properties"]
        self.assertIn("window_only", props)
        with patch.object(mcp_server, "_resolve_target", return_value=("o/r", None)), \
             patch.object(mcp_server, "_live_claims_envelope", side_effect=lambda slug, db, flow, tool: flow(slug, {"_config_source": "built-ins"})):
            with patch("zaxbygraph.claims.list_claims_live", return_value={"claims": []}) as reader:
                mcp_server._tool_claims({"live": True, "window_only": True}, None)
        self.assertTrue(reader.call_args.kwargs["window_only"])

    def test_mcp_refusal_preserves_structured_kind(self):
        def read_flow(slug, db, flow, tool):
            return flow(slug, {"_config_source": "built-ins"})

        with patch.object(mcp_server, "_resolve_target", return_value=("o/r", None)), \
             patch.object(mcp_server, "_live_claims_envelope", side_effect=read_flow):
            for kind in ("page_cap", "text_budget"):
                with self.subTest(kind=kind):
                    failure = claims.GhFailure("refused", kind=kind)
                    with patch.object(claims, "list_claims_live", side_effect=failure):
                        result = mcp_server._tool_claims({"live": True, "window_only": True}, None)
                    self.assertEqual(result[1]["details"]["kind"], kind)

    def test_mcp_rejects_window_only_without_live(self):
        with patch.object(mcp_server, "_resolve_target", return_value=("o/r", None)):
            with self.assertRaises(mcp_server.ToolError) as raised:
                mcp_server._tool_claims({"window_only": True}, None)
        self.assertEqual(raised.exception.code_key, "bad_request")
        self.assertEqual(raised.exception.message, "window_only requires live=true")


if __name__ == "__main__":
    unittest.main()
