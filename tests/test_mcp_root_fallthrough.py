"""A failed legacy Roots lookup must not silently select the server repo (#216)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fixtures import FakeGitHubSource, issue
from test_mcp import McpSession, tool_envelope
from zaxbygraph import mcp_server
from zaxbygraph.db import connect, init_schema
from zaxbygraph.repo import GitDiscoveryTimeout, RepoError
from zaxbygraph.sync import sync_repo


_SERVER = "acme/forgegate"


def _call(fault):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        checkout = base / "server"
        project = base / "client project"
        checkout.mkdir()
        project.mkdir()
        db = base / "store.db"
        seen = []

        def origin(cwd=None):
            path = Path(cwd).resolve()
            seen.append(path)
            if path == project:
                raise fault
            assert path == checkout, path
            return "github.com", _SERVER

        env = {"ZAXBYGRAPH_HOME": str(base / "home"), "ZAXBYGRAPH_DB": str(db)}
        with patch.dict(os.environ, env), patch.object(mcp_server, "remote_info", origin):
            conn = connect(db)
            try:
                init_schema(conn)
                src = FakeGitHubSource()
                src.add_issue(issue(1, title="from the server checkout"))
                sync_repo(conn, src, _SERVER)
            finally:
                conn.close()
            case = unittest.TestCase()
            session = McpSession(case, cwd=checkout, db=db, sync_runner=lambda *_: None)
            try:
                session.roots_uris = [project.as_uri()]
                session.initialize(declare_roots=True)
                frame = session.call_tool("get_item", {"number": 1})
                result, reply = tool_envelope(case, frame, "roots")
                assert seen and seen[0] == project, seen
                assert session.wait_response(session.request("ping"))["result"] == {}
                return reply, result, seen, project
            finally:
                session.stop()


def _assert_refusal(reply, result, seen, project):
    assert result["isError"] is True
    assert reply["ok"] is False and not reply.get("data"), reply
    error = reply["error"]
    assert error["code"] == "bad_request" and "repo" in error["hint"].lower()
    assert seen == [project], "unresolvable client input must not trigger cwd discovery"
    return error["message"].lower()


def test_timeout_names_root():
    reply, result, seen, project = _call(GitDiscoveryTimeout("git timed out"))
    assert not reply["ok"], f"answered from the server folder: {reply.get('repo')}"
    message = _assert_refusal(reply, result, seen, project)
    assert project.name in message and ("timeout" in message or "timed out" in message)


def test_disclosed():
    reply, result, seen, project = _call(RepoError("no git origin"))
    assert not reply["ok"], f"no notice in the envelope for {reply.get('repo')}"
    assert "root" in _assert_refusal(reply, result, seen, project)


def load_tests(loader, tests, pattern):
    for test in (test_timeout_names_root, test_disclosed):
        tests.addTest(unittest.FunctionTestCase(test))
    return tests
