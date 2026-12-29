"""Checkout configuration scope acceptance checks."""
import json
import os
from test_claim_cmd import FakeGh, REPO, _LiveCmdTest, _outcome, _patched_gh, _run_cli

class ConfigScope(_LiveCmdTest):
    def setUp(self):
        super().setUp()
        git = self.root / ".git"
        (git / "objects").mkdir(parents=True)
        (git / "refs").mkdir()
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git / "config").write_text('[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = https://github.com/' + REPO + '.git\n', encoding="utf-8")
        self.cfg = self.root / ".zaxbygraph.toml"
        self.cfg.write_text("[claims]\nenabled = false\n", encoding="utf-8")
        self.sub = self.root / "src"
        self.sub.mkdir()

    def _claim(self, repo):
        fake = FakeGh(repo)
        with _patched_gh(self, "config", fake):
            code, out, err = _run_cli(["claim", "5", "--repo", repo, "--format", "json"])
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_subfolder(self):
        os.chdir(self.sub)
        env = self._claim(REPO)
        data = env["data"]
        assert data.get("config_source") != "built-ins", "src: config_source is built-ins"
        self.assertEqual(_outcome(env), "not_applicable")
        os.chdir(self.root)
        self.assertEqual(_outcome(self._claim(REPO)), "not_applicable")
        (self.sub / ".zaxbygraph.toml").write_text("[claims]\nenabled = true\n", encoding="utf-8")
        os.chdir(self.sub)
        fake = FakeGh()
        with _patched_gh(self, "local config", fake):
            code, out, err = _run_cli(["claim", "5", "--settle-seconds", "0.05", "--repo", REPO, "--format", "json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(_outcome(json.loads(out)), "claimed")

    def test_other_repo(self):
        env = self._claim("elsewhere/project")
        self.assertEqual(_outcome(env), "not_applicable")
        warnings = env.get("warnings", []) or env.get("data", {}).get("warnings", [])
        assert any(str(self.cfg.name) in str(w) for w in warnings), "no warning names the file of the other checkout"
        own = self._claim(REPO)
        warnings = own.get("warnings", []) or own.get("data", {}).get("warnings", [])
        self.assertFalse(any(str(self.cfg.name) in str(w) for w in warnings), warnings)

def test_subfolder():
    case = ConfigScope("test_subfolder")
    try:
        case.debug()
    finally:
        case.doCleanups()

def test_other_repo():
    case = ConfigScope("test_other_repo")
    try:
        case.debug()
    finally:
        case.doCleanups()
