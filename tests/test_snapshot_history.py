"""Issue #210. Compare real snapshots in disposable, offline Git repositories."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import textwrap

from fixtures import REPO
from test_snapshot import _bare, _build_store, _ls_remote
from zaxbygraph.snapshot import SNAPSHOT_REF, SnapshotError, publish, pull


def _store(root, name, *versions):
    directory = root / name
    directory.mkdir()
    db = _build_store(directory)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO revisions(repo, number, entity, origin, content,"
            " valid_from, valid_to) VALUES (?, 201, 'item_body', 'edit', ?,"
            " '2027-05-30T00:00:00Z', '2027-05-31T00:00:00Z')",
            [(REPO, version) for version in versions],
        )
    return db


def _contents(db):
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT content FROM revisions ORDER BY id"
        )]


def test_pull_reports_loss(tmp_path):
    remote = _bare(tmp_path)
    publish(_store(tmp_path, "writer"), str(remote), publisher="writer")
    local = _store(tmp_path, "reader", "only here")
    assert _contents(local) == ["only here"]
    result = pull(local, str(remote))
    assert _contents(local) == []
    assert result.get("revisions_dropped") == 1, (
        "0 revisions are left and no field reports the loss"
    )


def test_pull_counts_missing_versions_not_net_change(tmp_path):
    remote = _bare(tmp_path)
    incoming = _store(tmp_path, "writer", "new", "shared", None)
    publish(incoming, str(remote), publisher="writer")
    local = _store(tmp_path, "reader", "shared", None, "shared")
    result = pull(local, str(remote))
    assert _contents(local) == ["new", "shared", None]
    # Equal totals and different synthetic row IDs. A second copy of the
    # shared version is local-only, even though another copy was preserved.
    assert result.get("revisions_dropped") == 1, "one local copy is missing"


def test_publish_refuses_loss(tmp_path):
    import pytest

    remote = _bare(tmp_path)
    first = _store(tmp_path, "writer", "unique version")
    before = publish(first, str(remote), publisher="writer")
    cold = _store(tmp_path, "cold")
    assert _contents(cold) == []
    with pytest.raises(SnapshotError) as caught:
        publish(cold, str(remote), publisher="cold")
    assert "revision" in str(caught.value).lower()
    assert _ls_remote(remote, SNAPSHOT_REF) == before["commit"]
    restored = tmp_path / "restored.db"
    pull(restored, str(remote))
    assert _contents(restored) == ["unique version"]


def test_preserve_identical_history(tmp_path):
    remote = _bare(tmp_path)
    store = _store(tmp_path, "writer", "prior value")
    publish(store, str(remote), publisher="writer")
    publish(store, str(remote), publisher="writer")
    result = pull(store, str(remote))
    assert result.get("revisions_dropped", 0) == 0
    assert _contents(store) == ["prior value"]


def _shell():
    if os.name == "nt":
        # Prefer the Git installation to the unrelated WSL launcher.
        for path in (
            "C:/Program Files/Git/bin/bash.exe",
            "C:/Tools/MinGit/usr/bin/bash.exe",
            "C:/Tools/MinGit/usr/bin/sh.exe",
        ):
            if Path(path).is_file():
                return path
    shell = shutil.which("bash")
    assert shell, "the snapshot workflow regression requires Bash"
    return shell


def _restore_step():
    workflow = Path(__file__).resolve().parents[1] / "docs/examples/snapshot-publish.yml"
    text = workflow.read_text(encoding="utf-8")
    block = text.split("      - name: Restore the previous snapshot", 1)[1]
    block = block.split("\n      - name:", 1)[0]
    script = textwrap.dedent(block.split("run: |", 1)[1])
    assert "snapshot pull" in script
    return script


def _run_restore(tmp_path, status, reply):
    # A function keeps the workflow executable on noexec mounts. Require
    # the real argv and a recorded call, even for the success control.
    stub = """
zaxbygraph() {
    if [ "$1" != snapshot ] || [ "$2" != pull ]; then exit 97; fi
    printf 'called\\n' >> calls
    printf '%s\\n' "$REPLY_JSON"
    return "$STATUS"
}
"""
    calls = tmp_path / "calls"
    calls.write_text("", encoding="ascii")
    env = dict(os.environ, STATUS=str(status), REPLY_JSON=reply,
               GITHUB_SERVER_URL="https://example.invalid", GITHUB_REPOSITORY=REPO)
    run = subprocess.run(
        [_shell(), "-e", "-o", "pipefail", "-c", stub + _restore_step()],
        cwd=tmp_path, env=env, timeout=30,
    )
    assert calls.read_text(encoding="ascii").splitlines() == ["called"]
    return run.returncode


def test_workflow_fallback(tmp_path):
    def refusal(code):
        return json.dumps({"ok": False, "error": {"code": code}})

    assert _run_restore(tmp_path, 1, refusal("source_unreachable")) != 0, (
        "the pull step accepts every failure"
    )
    assert _run_restore(tmp_path, 2, refusal("bad_manifest")) != 0
    assert _run_restore(tmp_path, 2, "snapshot_absent") != 0
    assert _run_restore(tmp_path, 2, refusal("snapshot_absent")) == 0
    assert _run_restore(tmp_path, 0, '{"ok":true}') == 0
