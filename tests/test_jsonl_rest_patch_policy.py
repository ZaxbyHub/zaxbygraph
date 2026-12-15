import json
import tempfile
import unittest
from pathlib import Path

from fixtures import FakeGitHubSource, REPO, issue, pr_file, pull
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo


PATCH = "@@ -0,0 +1 @@\n+fixture only"


def _record(tmp_path, include_patches):
    source = FakeGitHubSource()
    source.add_pr(issue(71, kind="pr"), pull(71), [
        dict(pr_file("module.py"), patch=PATCH),
    ])
    conn = connect(tmp_path / "repo.db")
    try:
        init_schema(conn)
        sync_repo(conn, source, REPO, include_patches=include_patches,
                  jsonl_path=tmp_path)
    finally:
        conn.close()
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    row, = [r["payload"] for r in records if r["resource"] == "item_bundle"]
    file, = row["files"]
    assert file["filename"] == "module.py"
    return file


class JsonlRestPatchPolicyTests(unittest.TestCase):
    def test_sidecar_omits_unrequested_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                _record(Path(tmp), False).get("patch"),
                "unrequested patch body in REST recording",
            )

    def test_sidecar_omits_patch_key_on_default_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertNotIn("patch", _record(Path(tmp), False))

    def test_sidecar_keeps_requested_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_record(Path(tmp), True)["patch"], PATCH)
