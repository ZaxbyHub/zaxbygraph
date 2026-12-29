"""Draft PR parity acceptance checks."""
import json
from fixtures import FakeGitHubSource, REPO, issue, pull
from test_claim_cmd import FakeGh, _LiveCmdTest, _outcome, _patched_gh, _run_cli
from zaxbygraph.db import connect
from zaxbygraph.sync import sync_repo

class DraftParity(_LiveCmdTest):
    def _claim(self, draft):
        fake = FakeGh()
        fake.open_prs = [{"number": 30, "title": "fix", "url": "https://example.invalid/30",
                          "closingIssuesReferences": [{"number": 5}],
                          "closingIssueReferences": {"nodes": [{"number": 5}]},
                          "closing_issues": [5], "isDraft": draft}]
        with _patched_gh(self, "draft", fake):
            code, out, err = _run_cli(["claim", "5", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"])
        self.assertNotEqual(code, 0, err)
        self.assertEqual(fake.posts, [])
        env = json.loads(out)
        self.assertEqual(_outcome(env), "taken")
        self.assertIn("30", json.dumps(env))
        return env

    def test_same_decision(self):
        src = FakeGitHubSource()
        src.add_issue(issue(5, title="work"))
        p = pull(30)
        p["draft"] = True
        src.add_pr(issue(30, title="closing", body="Fixes #5", kind="pr"), p)
        conn = connect(self.db_path)
        try:
            sync_repo(conn, src, REPO)
        finally:
            conn.close()
        code, out, err = _run_cli(["triage", "--db", str(self.db_path), "--repo", REPO, "--include-gated", "--format", "json"])
        self.assertEqual(code, 0, err)
        rows = {row["number"]: row for row in json.loads(out)["data"]["rows"]}
        self.assertIn(5, rows)
        env = self._claim(True)
        offers = bool(rows[5]["ranked"])
        assert not offers, f"triage offers: {offers}, claim answers: {_outcome(env)}"
        self.assertIn("draft_pr", rows[5]["gates"])

    def test_draft_is_named(self):
        env = self._claim(True)
        data = env["data"]
        def true_draft(value):
            if isinstance(value, dict):
                return any(("draft" in str(k).lower() and v is True) or true_draft(v) for k, v in value.items())
            if isinstance(value, list):
                return any(true_draft(v) for v in value)
            return isinstance(value, str) and "draft" in value.lower()
        assert true_draft(data), repr(data["details"])
        ready = self._claim(False)
        self.assertFalse(true_draft(ready["data"]), repr(ready["data"]))

def test_same_decision():
    case = DraftParity("test_same_decision")
    try:
        case.debug()
    finally:
        case.doCleanups()

def test_draft_is_named():
    case = DraftParity("test_draft_is_named")
    try:
        case.debug()
    finally:
        case.doCleanups()
