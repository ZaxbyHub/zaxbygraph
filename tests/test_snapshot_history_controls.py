"""Additional snapshot-history controls. No hosted repositories or hooks."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from fixtures import REPO
from test_mcp import run_cli
from test_snapshot import _bare, _git, _ls_remote
from test_snapshot_history import _contents, _restore_step, _run_restore, _shell, _store
from zaxbygraph import snapshot as snap


PRIMARY = snap.SNAPSHOT_REF
FALLBACK = "refs/heads/" + snap.SNAPSHOT_BRANCH


def test_restore_passes_complete_pull_arguments(tmp_path):
    """Execute the example and capture every word after shell expansion."""
    stub = r"""
zaxbygraph() {
    printf '%s\n' "$#" "$@" >> argv
    if [ "$#" -ne 7 ] || [ "$1" != snapshot ] || [ "$2" != pull ] ||
       [ "$3" != "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" ] ||
       [ "$4" != --repo ] || [ "$5" != OWNER/REPO ] ||
       [ "$6" != --format ] || [ "$7" != json ]; then exit 97; fi
    printf '%s\n' '{"ok":true}'
}
"""
    run = subprocess.run(
        [_shell(), "-e", "-o", "pipefail", "-c", stub + _restore_step()],
        cwd=tmp_path, timeout=30,
        env=dict(os.environ, GITHUB_SERVER_URL="https://example.invalid/source",
                 GITHUB_REPOSITORY="some/source"),
    )
    assert run.returncode == 0
    assert (tmp_path / "argv").read_text(encoding="utf-8").splitlines() == [
        "7", "snapshot", "pull", "https://example.invalid/source/some/source",
        "--repo", "OWNER/REPO", "--format", "json",
    ]


def test_loss_count_distinguishes_null_revision_content(tmp_path):
    local = _store(tmp_path, "local", "placeholder")
    with closing(sqlite3.connect(local)) as conn, conn:
        conn.execute("UPDATE revisions SET content = NULL")

    incoming_text_none = _store(tmp_path, "text-none", "None")
    incoming_empty = _store(tmp_path, "empty-content", "")
    incoming_zero = _store(tmp_path, "zero-revisions")
    incoming_null = _store(tmp_path, "null-content", "placeholder")
    with closing(sqlite3.connect(incoming_null)) as conn, conn:
        conn.execute("UPDATE revisions SET content = NULL")

    assert snap._revisions_dropped(local, incoming_text_none) == 1
    assert snap._revisions_dropped(local, incoming_empty) == 1
    assert snap._revisions_dropped(local, incoming_zero) == 1
    assert snap._revisions_dropped(local, incoming_null) == 0


def test_loss_count_does_not_retain_distinct_revision_keys(tmp_path):
    """Measure just the comparison, apart from fixture creation and pytest."""
    local = _store(tmp_path, "reader", "shared", "shared")
    incoming = _store(tmp_path, "writer", "shared", "unrelated")
    small = _store(tmp_path, "small", "shared", "missing")
    with closing(sqlite3.connect(local)) as conn, conn:
        conn.executemany(
            "INSERT INTO revisions(repo, number, entity, origin, content,"
            " valid_from, valid_to) VALUES (?, 201, 'item_body', 'edit', ?,"
            " '2027-05-30T00:00:00Z', '2027-05-31T00:00:00Z')",
            ((REPO, str(i)) for i in range(50_000)),
        )
    probe = """
from pathlib import Path
import sys, tracemalloc
sys.path.insert(0, sys.argv[1])
from zaxbygraph import snapshot
local, incoming, small = map(Path, sys.argv[2:])
# Exercise a match and a miss before tracing. One-time interpreter and
# library setup is independent of how many revision keys we compare.
warmup = snapshot._revisions_dropped(small, incoming)
tracemalloc.start()
control = snapshot._revisions_dropped(small, incoming)
tracemalloc.reset_peak()
lost = snapshot._revisions_dropped(local, incoming)
peak = tracemalloc.get_traced_memory()[1]
print(warmup, control, lost, peak)
"""
    # A dictionary of the 50,001 keys alone needs several MiB. The ceiling
    # leaves ample room for streaming one small row and SQLite's Python glue.
    run = subprocess.run(
        [sys.executable, "-c", probe, str(Path(snap.__file__).resolve().parents[1]),
         str(local), str(incoming), str(small)],
        stdout=subprocess.PIPE, check=True, timeout=60,
    )
    warmup, control, dropped, peak = map(int, run.stdout.split())
    assert (warmup, control) == (1, 1)
    assert dropped == 50_001
    assert peak < 2 * 1024 * 1024, f"retained revision keys used {peak} bytes"
    assert _contents(incoming) == ["shared", "unrelated"]
    with closing(sqlite3.connect(local)) as conn:
        assert conn.execute("SELECT count(*) FROM revisions").fetchone()[0] == 50_002


def test_history_comparison_failure_preserves_destination(tmp_path, monkeypatch):
    import pytest

    remote = _bare(tmp_path)
    writer = _store(tmp_path, "writer", "incoming")
    snap.publish(writer, str(remote), "writer")
    local = _store(tmp_path, "local", "local version")
    connect = sqlite3.connect
    scratch = []

    def refuse_counts(path, *args, **kwargs):
        if isinstance(path, Path) and path.name == "counts.db":
            scratch.append(path.parent)
            raise sqlite3.OperationalError("cannot open comparison database")
        return connect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", refuse_counts)
        with pytest.raises(snap.SnapshotError) as exc:
            snap.pull(local, str(remote))
    assert exc.value.code == "revision_comparison_failed"
    assert exc.value.exit_code == 2
    assert len(scratch) == 1 and not scratch[0].exists()
    assert _contents(local) == ["local version"]
    # The pull lock and stage were both released after the refusal.
    assert snap.pull(local, str(remote))["revisions_dropped"] == 1
    assert _contents(local) == ["incoming"]


def _commit(root, remote, manifest=None):
    """Create a prospective snapshot commit in a disposable bare repository."""
    work = root / "writer-git"
    work.mkdir(exist_ok=True)
    _git("init", "-b", "main", cwd=work, check=True)
    _git("read-tree", "--empty", cwd=work, check=True)
    if manifest is not None:
        (work / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        _git("add", "manifest.json", cwd=work, check=True)
    tree = _git("write-tree", cwd=work, check=True).stdout.decode().strip()
    sha = _git("commit-tree", tree, "-m", "fixture", cwd=work,
               check=True).stdout.decode().strip()
    _git("push", str(remote), sha + ":refs/fixtures/candidate", "--force",
         cwd=work, check=True)
    return sha


def _set(remote, ref, sha):
    _git("update-ref", ref, sha, cwd=remote, check=True)


def _hide_primary(remote):
    _git("config", "receive.hideRefs", PRIMARY, cwd=remote, check=True)


def _later(db, day):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE sync_state SET issues_since = ?",
                     (f"2027-07-{day:02d}T00:00:00Z",))


def _expect_error(db, remote, code, **options):
    import pytest

    before = [_ls_remote(remote, ref) for ref in (PRIMARY, FALLBACK)]
    with pytest.raises(snap.SnapshotError) as caught:
        snap.publish(db, str(remote), "publisher", **options)
    assert caught.value.code == code
    assert [_ls_remote(remote, ref) for ref in (PRIMARY, FALLBACK)] == before
    return caught.value


def test_history_time_is_evidence(tmp_path):
    remote = _bare(tmp_path)
    writer = _store(tmp_path, "writer", "same text")
    snap.publish(writer, str(remote), "writer")
    reader = _store(tmp_path, "reader", "same text")
    with closing(sqlite3.connect(reader)) as conn, conn:
        conn.execute("UPDATE revisions SET valid_from = '2027-05-29T00:00:00Z'")
    assert snap.pull(reader, str(remote))["revisions_dropped"] == 1


def test_branch_only_prior_and_publish_override(tmp_path):
    remote = _bare(tmp_path)
    _hide_primary(remote)
    original = snap.publish(_store(tmp_path, "writer", "prior"), str(remote), "writer")
    assert original["pushed_ref"] == FALLBACK
    assert original["manifest"]["revision_count"] == 1
    cold = _store(tmp_path, "cold")
    _expect_error(cold, remote, "revision_loss")
    argv = ["snapshot", "publish", str(remote), "--db", str(cold), "--repo", REPO,
            "--format", "json"]
    code, out, _ = run_cli(argv)
    assert code == 2 and json.loads(out)["error"]["code"] == "revision_loss"
    code, out, err = run_cli(argv + ["--allow-revision-loss"])
    assert code == 0, (out, err)
    assert json.loads(out)["data"]["manifest"]["revision_count"] == 0
    assert _ls_remote(remote, FALLBACK) != original["commit"]


def test_guard_selected_and_overwritten_refs(tmp_path):
    remote = _bare(tmp_path)
    one = _store(tmp_path, "one", "one")
    two = _store(tmp_path, "two", "one", "two")
    _later(two, 1)
    _later(one, 2)
    old = snap.publish(two, str(remote), "old")
    newer = snap.publish(one, str(remote), "new", allow_revision_loss=True)
    _set(remote, FALLBACK, newer["commit"])
    _set(remote, PRIMARY, old["commit"])
    # Pull selects the newer branch. The primary push would erase two versions.
    _expect_error(one, remote, "revision_loss")
    _later(two, 3)
    rich = snap.publish(two, str(remote), "branch")
    _set(remote, FALLBACK, rich["commit"])
    _set(remote, PRIMARY, newer["commit"])
    # The primary is now poorer, but the pull-selected branch is richer.
    _expect_error(one, remote, "revision_loss")


def test_guard_hidden_stale_primary(tmp_path):
    remote = _bare(tmp_path)
    first = snap.publish(_store(tmp_path, "first", "v1"), str(remote), "first")
    _hide_primary(remote)
    complete = _store(tmp_path, "complete", "v1", "v2")
    _later(complete, 2)
    branch = snap.publish(complete, str(remote), "branch")
    assert branch["pushed_ref"] == FALLBACK
    _later(complete, 3)
    updated = snap.publish(complete, str(remote), "again")
    assert updated["pushed_ref"] == FALLBACK
    assert _ls_remote(remote, PRIMARY) == first["commit"]
    assert _ls_remote(remote, FALLBACK) == updated["commit"]
    _expect_error(_store(tmp_path, "cold", "v1"), remote, "revision_loss")
    reader = tmp_path / "restored.db"
    snap.pull(reader, str(remote))
    assert _contents(reader) == ["v1", "v2"]


def _moving_ref(tmp_path, monkeypatch, hidden, absent=False):
    import pytest

    remote = _bare(tmp_path)
    writer = _store(tmp_path, "writer", "a")
    seed = snap.publish(writer, str(remote), "seed")
    moved = _commit(tmp_path, remote, seed["manifest"])
    if hidden:
        _hide_primary(remote)
    if absent:
        _git("update-ref", "-d", PRIMARY, cwd=remote, check=True)
    original = snap._run_git
    pushes = []

    def move_then_push(args, cwd, check=True):
        if args[0] == "push" and "--dry-run" not in args:
            pushes.append(args)
            if len(pushes) == 1:
                _set(remote, PRIMARY, moved)
        return original(args, cwd, check=check)

    monkeypatch.setattr(snap, "_run_git", move_then_push)
    with pytest.raises(snap.SnapshotError) as caught:
        snap.publish(writer, str(remote), "next", allow_revision_loss=True)
    assert caught.value.code == "snapshot_changed"
    assert len(pushes) == 1
    assert _ls_remote(remote, PRIMARY) == moved
    assert _ls_remote(remote, FALLBACK) is None


def test_moved_ref_cannot_fall_back(tmp_path, monkeypatch):
    _moving_ref(tmp_path, monkeypatch, False)


def test_moved_hidden_ref_cannot_fall_back(tmp_path, monkeypatch):
    _moving_ref(tmp_path, monkeypatch, True)


def test_concurrent_creation_cannot_fall_back(tmp_path, monkeypatch):
    _moving_ref(tmp_path, monkeypatch, False, absent=True)


def test_mixed_transport_failure_blocks_publish(tmp_path, monkeypatch):
    remote = _bare(tmp_path)
    store = _store(tmp_path, "writer", "v1")
    snap.publish(store, str(remote), "first")
    original = snap._run_git

    def fail_branch(args, cwd, check=True):
        if args[0] == "fetch" and FALLBACK in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: transport failed\n")
        return original(args, cwd, check=check)

    monkeypatch.setattr(snap, "_run_git", fail_branch)
    denied = _expect_error(store, remote, "source_unreachable", allow_revision_loss=True)
    assert denied.exit_code == 1
    assert snap.pull(tmp_path / "other.db", str(remote))["manifest"]["repo"] == REPO


def test_publish_source_failure_cli_exits_one(tmp_path):
    store = _store(tmp_path, "writer")
    code, out, _ = run_cli(["snapshot", "publish", str(tmp_path / "not-a-repo"),
                            "--repo", REPO, "--db", str(store), "--format", "json"])
    assert code == 1
    assert json.loads(out)["error"]["code"] == "source_unreachable"


def test_legacy_manifest_warns_and_count_has_a_strict_type(tmp_path):
    remote = _bare(tmp_path)
    store = _store(tmp_path, "writer")
    result = snap.publish(store, str(remote), "first")
    manifest = dict(result["manifest"])
    del manifest["revision_count"]
    _set(remote, PRIMARY, _commit(tmp_path, remote, manifest))
    updated = snap.publish(store, str(remote), "legacy")
    assert any("revision_count" in note for note in updated["warnings"])
    for value in (False, -1, "1", None, 0.5):
        _set(remote, PRIMARY, _commit(tmp_path, remote,
                                     {**manifest, "revision_count": value}))
        _expect_error(store, remote, "bad_manifest")
        forced = snap.publish(store, str(remote), "override", allow_revision_loss=True)
        assert forced["manifest"]["revision_count"] == 0
        assert any("invalid revision_count" in note for note in forced["warnings"])

    _set(remote, PRIMARY, _commit(tmp_path, remote,
                                  {**manifest, "revision_count": "1"}))
    argv = ["snapshot", "publish", str(remote), "--db", str(store),
            "--repo", REPO, "--allow-revision-loss", "--format", "json"]
    code, out, err = run_cli(argv)
    assert code == 0, (out, err)
    warnings = json.loads(out)["data"]["warnings"]
    assert any("invalid revision_count" in note and "History loss" in note
               for note in warnings), warnings


def test_missing_manifest_refuses_publish_but_pull_keeps_good_sibling(tmp_path):
    remote = _bare(tmp_path)
    writer = _store(tmp_path, "writer", "kept")
    snap.publish(writer, str(remote), "writer")
    _set(remote, FALLBACK, _commit(tmp_path, remote))
    for override in (False, True):
        _expect_error(writer, remote, "bad_manifest", allow_revision_loss=override)
    reader = tmp_path / "read.db"
    snap.pull(reader, str(remote))
    assert _contents(reader) == ["kept"]


def test_size_limit_counts_the_new_field(tmp_path, monkeypatch):
    remote = _bare(tmp_path)
    writer = _store(tmp_path, "writer", "v1")
    original = snap.publish(writer, str(remote), "publisher")
    old = dict(original["manifest"])
    del old["revision_count"]
    limit = len(json.dumps(old, indent=2, sort_keys=True).encode("utf-8"))
    monkeypatch.setattr(snap, "PULL_MAX_MANIFEST_BYTES", limit)
    _expect_error(writer, remote, "snapshot_too_large")


def test_pre_history_database_has_no_revisions(tmp_path):
    incoming = tmp_path / "legacy.db"
    with closing(sqlite3.connect(incoming)) as conn:
        conn.execute("CREATE TABLE sync_state(repo TEXT)")
    local = _store(tmp_path, "local", "one", "two")
    assert snap._revisions_dropped(local, incoming) == 2
    assert snap._revisions_dropped(incoming, local) == 0


def test_workflow_failure_requires_exit_and_json_identity(tmp_path):
    absent = {"ok": False, "error": {"code": "snapshot_absent"}}
    assert _run_restore(tmp_path, 1, json.dumps(absent)) != 0
    assert _run_restore(tmp_path, 2, json.dumps({**absent, "ok": True})) != 0
    assert _run_restore(tmp_path, 2, "null") != 0
    workflow = Path(__file__).resolve().parents[1] / "docs/examples/snapshot-publish.yml"
    step = workflow.read_text(encoding="utf-8").split(
        "- name: Restore the previous snapshot", 1)[1].split("- name:", 1)[0]
    assert "shell: bash" in step and "--format json" in step
