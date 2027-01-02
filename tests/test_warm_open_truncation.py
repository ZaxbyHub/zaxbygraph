"""Integration regressions for paginated warm open results."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_cli_warm_ipc_bridge import run_cli
from test_warm_read_controls import populate
from warm_read_session import peer
from zaxbygraph import cli, query, warm_ipc


class WarmOpenTruncation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "reads.db"
        populate(self.path)

    def test_warm_open_page_preserves_truncation_and_rows(self):
        with peer(self.path) as server:
            for offset, expected in ((0, True), (4, False)):
                with self.subTest(offset=offset):
                    args = ("open", "--limit", "2", "--offset", str(offset))
                    cold = run_cli(self.path, "", *args, enabled=False)
                    self.assertEqual(cold[0], 0, cold)
                    self.assertIs(json.loads(cold[1])["truncated"], expected)
                    with (patch.object(cli, "open_items", side_effect=AssertionError("cold query")),
                          patch.object(query, "open_items", side_effect=AssertionError("cold query")),
                          patch.object(warm_ipc, "exchange", wraps=warm_ipc.exchange) as exchange):
                        warm = run_cli(self.path, server.session, *args)
                    exchange.assert_called_once()
                    self.assertEqual(warm, cold)

    def test_old_server_refusal_falls_back_to_cold(self):
        args = ("open", "--limit", "2")
        cold = run_cli(self.path, "", *args, enabled=False)
        self.assertIs(json.loads(cold[1])["truncated"], True)
        with (patch.object(warm_ipc, "exchange", return_value=None) as exchange,
              patch.object(cli, "open_items", wraps=cli.open_items) as local):
            actual = run_cli(self.path, "old-session", *args)
        self.assertEqual(actual, cold)
        local.assert_called_once()
        self.assertEqual(exchange.call_args.args[1]["op"], "open_page")
