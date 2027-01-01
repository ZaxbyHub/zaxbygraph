"""CLI regression checks for issue #219."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import insert_edge
from zaxbygraph.sync import sync_repo


@contextmanager
def database():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        db = root / "history.db"
        env = {"ZAXBYGRAPH_HOME": str(root / "home"), "ZAXBYGRAPH_DB": str(db)}
        with patch.dict(os.environ, env), closing(connect(db)) as conn:
            init_schema(conn)
            source = FakeGitHubSource()
            for number in range(1, 5):
                source.add_issue(issue(number, title=f"Issue {number}"))
            sync_repo(conn, source, REPO)
            conn.execute("DELETE FROM edges")
            for src, dst, provenance, evidence in (
                ("1", "2", "keyword", "first payload"),
                ("1", "2", "timeline", "second payload"),
                ("2", "3", "keyword", "third payload"),
            ):
                insert_edge(conn, REPO, ("item", src, "mentions", "item", dst, evidence, provenance))
            conn.commit()
        with patch.dict(os.environ, env):
            yield db

def cli(db, *args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        status = main([*args, "--repo", REPO, "--db", str(db), "--format", "json"])
    assert status == 0, (out.getvalue(), err.getvalue())
    result = json.loads(out.getvalue())
    assert result["ok"] is True, result
    return result


def test_open_limit():
    with database() as database_path:
        full = cli(database_path, "open")
        assert len(full["data"]) == 4
        assert full["truncated"] is False
        limited = cli(database_path, "open", "--limit", "2")
        assert limited["data"] == full["data"][:2]
        assert limited["truncated"] is True
        exact = cli(database_path, "open", "--limit", "4")
        assert exact["data"] == full["data"]
        assert exact["truncated"] is False
        page = cli(database_path, "open", "--limit", "2", "--offset", "2")
        assert page["data"] == full["data"][2:]
        assert page["truncated"] is False


def test_triage_envelope():
    with database() as database_path:
        limited = cli(database_path, "triage", "--limit", "1")
        assert limited["data"]["truncated"] is True
        assert limited["truncated"] == limited["data"]["truncated"]
        full = cli(database_path, "triage", "--limit", "20")
        assert full["data"]["truncated"] is False
        assert full["truncated"] == full["data"]["truncated"]


def test_item_schema():
    with database() as database_path:
        schema = cli(database_path, "schema", "--output", "item")["data"]["schema"]
        data = schema["properties"]["data"]
        names = ("merge_commit", "merged_by", "milestone")
        actual = {
            name: [data["properties"][name]["type"], data["items"]["properties"][name]["type"]]
            for name in names
        }
        expected = {name: [["string", "null"], ["string", "null"]] for name in names}
        assert actual == expected


def test_related_edges():
    with database() as database_path:
        result = cli(database_path, "related", "1", "--depth", "2")
        assert result["truncated"] is False
        edges = result["data"]["edges"]
        keys = ("src_type", "src_id", "rel", "dst_type", "dst_id", "source")
        identities = [tuple(edge[key] for key in keys) for edge in edges]
        assert len(identities) == len(set(identities)), (
            f"depth 2: {len(identities)} edges, {len(set(identities))} distinct"
        )
        assert set(identities) == {
            ("item", "1", "mentions", "item", "2", "keyword"),
            ("item", "1", "mentions", "item", "2", "timeline"),
            ("item", "2", "mentions", "item", "3", "keyword"),
        }
        assert {edge["evidence"] for edge in edges} == {
            "first payload", "second payload", "third payload"
        }


def load_tests(loader, tests, pattern):
    for check in (test_open_limit, test_triage_envelope, test_item_schema, test_related_edges):
        tests.addTest(unittest.FunctionTestCase(check))
    return tests
