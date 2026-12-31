"""Legacy and modern MCP resolution controls for #216, with no live Git."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_mcp import McpSession, tool_envelope
from zaxbygraph import mcp_server as server
from zaxbygraph.repo import GitDiscoveryTimeout, RepoError


class DeclaredRootsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.cwd, self.valid = root / "server", root / "client with spaces"
        self.bad, self.slow = root / "not a repo", root / "timed out"
        self.db = root / "absent.db"
        self.calls = []
        self.enterContext(patch.dict(os.environ, {
            "ZAXBYGRAPH_HOME": str(root / "home"), "ZAXBYGRAPH_DB": str(self.db),
        }))

        def origin(path):
            path = Path(path)
            self.calls.append(path)
            if path == self.slow:
                raise GitDiscoveryTimeout("timed out")
            if path == self.bad:
                raise RepoError("no origin")
            return "github.com", "owner/server" if path == self.cwd else "owner/client"

        self.enterContext(patch.object(server, "remote_info", side_effect=origin))

    def new(self, *, declare=True, pin=None):
        session = McpSession(
            self, cwd=self.cwd, db=self.db, repo=pin, sync_runner=lambda *_: None
        )
        self.addCleanup(session.stop)
        session.initialize(declare_roots=declare)
        return session

    def query(self, session, *roots, **options):
        session.roots_uris = [p.as_uri() if isinstance(p, Path) else p for p in roots]
        _result, env = tool_envelope(
            self, session.call_tool("get_item", {"number": 1, **options}), "root",
        )
        return env

    def test_timeout_wins_in_either_order(self):
        session = self.new()
        for roots in ((self.slow, self.valid), (self.valid, self.slow)):
            with self.subTest(order=roots):
                self.calls.clear()
                reply = self.query(session, *roots)
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"]["code"], "bad_request")
                self.assertIn(str(self.slow), reply["error"]["message"])
                self.assertIn("repo", reply["error"]["hint"])
                self.assertNotIn(self.cwd, self.calls)

    def test_mixed_repeated_and_distinct_origins(self):
        session = self.new()
        reply = self.query(session, self.bad, self.valid, self.valid)
        self.assertEqual(reply["repo"], "owner/client")
        self.assertNotIn(self.cwd, self.calls)
        reply = self.query(session, self.valid, self.cwd)
        self.assertIn("multiple repos", reply["error"]["message"])

    def test_invalid_uri_list_never_looks_up_server_checkout(self):
        session = self.new()
        for value in ("file:", "file:relative", "https://example.com/work",
                      "file://[invalid", "file:///name%00here", "file://elsewhere/path"):
            with self.subTest(value=value):
                reply = self.query(session, value)
                self.assertEqual(reply["error"]["code"], "bad_request")
                self.assertIn("root", reply["error"]["message"])
                self.assertFalse(self.calls)

    def test_no_roots_undeclared_and_error_reply_keep_server_fallback(self):
        session = self.new()
        self.assertEqual(self.query(session)["repo"], "owner/server")
        other = self.new(declare=False)
        self.assertEqual(self.query(other, self.slow)["repo"], "owner/server")
        req = session.request("tools/call", {"name": "get_item", "arguments": {"number": 1}})
        listing = json.loads(session.recv_line(5))
        self.assertEqual(listing["method"], "roots/list")
        session._send_obj({
            "jsonrpc": "2.0", "id": listing["id"],
            "error": {"code": -32601, "message": "roots unavailable"},
        })
        _result, reply = tool_envelope(self, session.wait_response(req), "roots-error")
        self.assertEqual(reply["repo"], "owner/server")
        self.assertEqual(self.calls, [self.cwd, self.cwd, self.cwd])

    def test_explicit_pins_and_modern_input_required_bypass_roots(self):
        session = self.new(pin="owner/pinned")
        self.assertEqual(self.query(session, self.slow)["repo"], "owner/pinned")
        self.assertEqual(
            self.query(session, self.slow, repo="owner/explicit")["repo"], "owner/explicit",
        )
        other = self.new()
        req = other.request("tools/call", {
            "name": "get_item", "arguments": {"number": 1},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        })
        self.assertEqual(other.wait_response(req)["result"]["resultType"], "input_required")
        for client in (session, other):
            self.assertFalse(any(json.loads(line).get("method") == "roots/list"
                                 for line in client.lines))
        self.assertFalse(self.calls)
