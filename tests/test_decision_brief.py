from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from fixtures import REPO, FakeGitHubSource, issue
from test_output_contract_92_93_e import validate
from zaxbygraph import cli, derive, mcp_server
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


class DecisionBriefContract(unittest.TestCase):
    def test_decision_distinguishes_unavailable_paths_and_listing_only_blockers(self):
        with tempfile.TemporaryDirectory() as directory, closing(
            connect(Path(directory) / "history.db")
        ) as conn:
            init_schema(conn)
            source = FakeGitHubSource()
            source.add_issue(issue(1))
            sync_repo(conn, source, REPO)
            conn.execute("DROP TABLE item_path_refs")
            conn.execute(
                "UPDATE items SET dependencies_blocked_by = 2 WHERE repo = ? AND number = 1",
                (REPO,),
            )
            view = derive.brief(conn, REPO, 1, view="decision")
            self.assertIsNone(view["files"])
            self.assertFalse(view["coverage"]["path_references_available"])
            self.assertIn("blocked", view["gates"])
            self.assertEqual(view["blocking"], {
                "source": "dependencies_blocked_by", "open_items": [], "count": 2,
            })

    def test_cli_offers_opt_in_decision_view(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["brief", "1"]).view, "full")
        self.assertEqual(
            parser.parse_args(["brief", "1", "--view", "decision"]).view,
            "decision",
        )

    def test_command_evidence_keeps_raw_text_and_separates_path(self):
        raw = 'python "scripts/my check.py" --verbose'
        self.assertEqual(derive._command_path_operands(raw), ["scripts/my check.py"])
        self.assertIsNone(derive._command_path_operands("docs/new file.md"))
        self.assertEqual(derive._command_path_operands('python "scripts/my check.py'), [])
        self.assertEqual(derive._command_path_operands("pytest README.md"), ["README.md"])
        self.assertEqual(
            derive._command_path_operands("'pytest' tests/a.py"), ["tests/a.py"],
        )
        self.assertEqual(derive._command_path_operands("pytest tests/a.py | cat"), [])
        self.assertEqual(derive._command_path_operands("python https://example.com/check.py"), [])
        self.assertEqual(derive._command_path_operands("pytest -k tests/test_widget.py"), [])
        self.assertEqual(
            derive._command_path_operands("pytest -q -- tests/test_widget.py"),
            ["tests/test_widget.py"],
        )

    def test_decision_path_records_distinguish_proposed_paths_from_operands(self):
        raw = r'python "scripts\my check.py"'
        proposed = {"path": "docs/new file.md", "not_in_vocabulary": True}
        result = derive._decision_files(
            [("src/tool.py", "body"), (proposed["path"], "body"), (raw, "issue_comment:42")],
            {"src/tool.py", "scripts/my check.py"},
        )
        self.assertEqual(result["resolved"], ["scripts/my check.py", "src/tool.py"])
        self.assertEqual(result["unresolved"], [proposed])
        self.assertEqual(result["unresolved_count"], 1)
        self.assertEqual(result["unverified_operands"], [])
        self.assertEqual(result["command_evidence"][0]["origin"], "issue_comment:42")
        self.assertEqual(result["command_evidence"][0]["raw"], {"untrusted_text": raw})

    def test_targeted_refresh_preserves_interrupted_listing_in_decision_view(self):
        class MalformedListing(FakeGitHubSource):
            def list_issues(self, since):
                yield [issue(1), "invalid listing row"]

        class ExactRefresh(FakeGitHubSource):
            def get_issues(self, numbers):
                return {number: (issue(number), 200) for number in numbers}

        with tempfile.TemporaryDirectory() as directory, closing(
            connect(Path(directory) / "history.db")
        ) as conn:
            init_schema(conn)
            source = FakeGitHubSource()
            source.add_issue(issue(1))
            source.add_issue(issue(2))
            sync_repo(conn, source, REPO)
            sync_repo(conn, MalformedListing(), REPO)
            sync_repo(conn, ExactRefresh(), REPO, numbers=[2])
            result = derive.brief(conn, REPO, 1, view="decision")
            self.assertEqual(result["coverage"]["listing_floor_active"], 1)
            self.assertFalse(cli._freshness(conn, REPO)["complete"])
            self.assertIn("body", result["omitted_sections"])
            with self.assertRaisesRegex(ValueError, "uses stored evidence"):
                derive.brief(conn, REPO, 1, view="decision", live=True)

    def test_low_budget_decision_has_cli_mcp_truncation_parity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "history.db"
            with closing(connect(db)) as conn:
                init_schema(conn)
                source = FakeGitHubSource()
                source.add_issue(issue(1))
                sync_repo(conn, source, REPO)

            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                code = cli.main([
                    "brief", "1", "--repo", REPO, "--db", str(db),
                    "--view", "decision", "--budget-tokens", "1", "--format", "json",
                ])
            self.assertEqual(code, 0)
            cli_env = json.loads(stdout.getvalue())
            context = mcp_server._Context(
                None, None, root, 3600, None, default_repo=REPO, default_db=str(db)
            )
            mcp_env = mcp_server._tool_brief({
                "number": 1, "repo": REPO,
                "view": "decision", "budget_tokens": 1,
            }, context)
            self.assertEqual(cli_env["data"], mcp_env["data"])
            self.assertTrue(cli_env["truncated"])
            self.assertTrue(mcp_env["truncated"])
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["schema", "--output", "brief", "--format", "json"]), 0)
            cli_schema = json.loads(stdout.getvalue())["data"]["schema"]
            for schema, envelope in (
                (cli_schema, cli_env),
                (mcp_server._output_schema_for("brief"), mcp_env),
            ):
                errors = []
                validate(schema, envelope, "brief", errors)
                self.assertEqual(errors, [])
                invalid = {**envelope, "data": {"view": "decision"}}
                validate(schema, invalid, "brief", errors)
                self.assertTrue(errors)

    def test_excluding_bots_hides_decision_path_and_claim_text_but_keeps_gate(self):
        with tempfile.TemporaryDirectory() as directory, closing(
            connect(Path(directory) / "history.db")
        ) as conn:
            init_schema(conn)
            source = FakeGitHubSource()
            source.add_issue(issue(1, body="See `docs/new file.md`."))
            bot = source.comment_on(
                1, "Agent claim: session=bot-worker working this issue now. "
                "Run `pytest tests/bot_test.py`.",
                author="helper[bot]",
            )
            bot["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            bot["updated_at"] = bot["created_at"]
            bot["author_association"] = "MEMBER"
            sync_repo(conn, source, REPO)

            full_evidence = derive.brief(conn, REPO, 1, view="decision")
            filtered = derive.brief(conn, REPO, 1, view="decision", exclude_bots=True)
            self.assertEqual(full_evidence["files"]["unverified_operands"], ["tests/bot_test.py"])
            self.assertIn("claimed", full_evidence["gates"])
            self.assertEqual(filtered["gates"], full_evidence["gates"])
            self.assertIsNone(filtered["claim_evidence"])
            self.assertIn("claim_evidence", filtered["omitted_sections"])
            self.assertEqual(filtered["files"]["command_evidence"], [])
            self.assertEqual(filtered["files"]["unverified_operands"], [])
            self.assertEqual(
                filtered["files"]["unresolved"],
                [{"path": "docs/new file.md", "not_in_vocabulary": True}],
            )


if __name__ == "__main__":
    unittest.main()
