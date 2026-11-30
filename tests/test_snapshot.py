"""Snapshot transport tests (issue #34, collated trace 34-46).

Frozen check names:
    C1 test_publish_single_orphan_commit
    C2 test_publish_refuses_incomplete
    C3 test_pull_refuses_tampered_or_newer
    C4 test_pull_keeps_newer_local
    C5 test_round_trip_hash

Hermetic: local bare repos only (git init --bare), no network, no gh.
Stdlib only; unittest.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import REPO, FakeGitHubSource, issue

from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from zaxbygraph.sync import sync_repo
from zaxbygraph.snapshot import (
    MANIFEST_FORMAT,
    SNAPSHOT_BRANCH,
    SNAPSHOT_REF,
    SnapshotError,
    _post_install_check,
    publish,
    pull,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


#: deterministic, self-contained git identity for the test-side plumbing
#: (commit-tree cannot guess one on CI runners, where no user.name exists —
#: a silent failure there leaves the pushed ref absent)
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@snapshot.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@snapshot.invalid",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
}


def _git(*argv, cwd, check: bool = False):
    env = dict(os.environ)
    env.update(_GIT_ENV)
    proc = subprocess.run(
        ["git", *argv], cwd=str(cwd), capture_output=True, timeout=120, env=env)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(argv)} failed ({proc.returncode}): "
            + proc.stderr.decode("utf-8", "replace")[:200])
    return proc


def _build_store(td: Path, return_source: bool = False):
    """A complete single-repo store built from FakeGitHubSource. With
    return_source=True, returns (db, src) so a verify-sample stub can
    serve payloads identical to what the store ingested."""
    db = td / "history.db"
    conn = connect(db)
    init_schema(conn)
    conn.row_factory = sqlite3.Row
    src = FakeGitHubSource()
    for n in range(201, 205):
        src.add_issue(issue(n, title=f"Report {n}", body=f"body {n}",
                            created_at="2027-06-01T00:00:00Z"))
    sync_repo(conn, src, REPO)
    conn.close()
    return (db, src) if return_source else db


def _build_store_commented(td: Path, return_source: bool = False):
    """A store whose first item carries a comment - the verify-sample
    regression shape (children must re-fetch or the item false-drifts)."""
    db = td / "history.db"
    conn = connect(db)
    init_schema(conn)
    conn.row_factory = sqlite3.Row
    src = FakeGitHubSource()
    src.add_issue(issue(201, title="Report 201", body="body 201",
                        created_at="2027-06-01T00:00:00Z"))
    src.comment_on(201, "a comment that must re-fetch")
    for n in range(202, 205):
        src.add_issue(issue(n, title=f"Report {n}", body=f"body {n}",
                            created_at="2027-06-01T00:00:00Z"))
    sync_repo(conn, src, REPO)
    conn.close()
    return (db, src) if return_source else db


def _bare(td: Path, name="snapshot.git") -> Path:
    b = td / name
    b.mkdir()
    _git("init", "--bare", "-b", "main", str(b), cwd=td)
    return b


def _ls_remote(target: Path, ref: str) -> str | None:
    p = _git("ls-remote", str(target), ref, cwd=target.parent)
    line = p.stdout.decode().splitlines()[0].split()[0] if p.stdout.strip() else ""
    return line or None
class SnapshotPublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.td = Path(tempfile.mkdtemp(prefix="snap_"))
        cls.db = _build_store(cls.td)
        cls.bare = _bare(cls.td)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.td, ignore_errors=True)

    def test_publish_rejects_oversized_staged_db_before_compression(self) -> None:
        import zaxbygraph.snapshot as snap

        with mock.patch.object(snap, "PULL_MAX_DB_BYTES", 1), \
                mock.patch.object(snap, "_parts_from_backup") as compress, \
                mock.patch.object(snap, "_git_publish") as send:
            with self.assertRaises(SnapshotError) as caught:
                snap._publish_staged(
                    self.db, self.td, str(self.bare), "tester", REPO, self.db
                )
        self.assertEqual(caught.exception.code, "snapshot_too_large")
        compress.assert_not_called()
        send.assert_not_called()

    def test_publish_refuses_unreadable_manifest_before_push(self) -> None:
        import zaxbygraph.snapshot as snap

        with mock.patch.object(snap, "PULL_MAX_MANIFEST_BYTES", 1), \
                mock.patch.object(snap, "_git_publish") as send:
            with self.assertRaises(SnapshotError) as caught:
                snap._publish_staged(
                    self.db, self.td, str(self.bare), "tester", REPO, self.db
                )
        self.assertEqual(caught.exception.code, "snapshot_too_large")
        send.assert_not_called()

    def test_publish_refuses_compressed_and_part_limits_before_push(self) -> None:
        import zaxbygraph.snapshot as snap

        cases = [
            ("PULL_MAX_GZIP_BYTES", 0),
            ("PULL_MAX_PARTS", 0),
        ]
        for limit, maximum in cases:
            with self.subTest(limit=limit), \
                    mock.patch.object(snap, limit, maximum), \
                    mock.patch.object(snap, "_git_publish") as send:
                with self.assertRaises(SnapshotError) as caught:
                    snap._publish_staged(
                        self.db, self.td, str(self.bare), "tester", REPO, self.db
                    )
                self.assertEqual(caught.exception.code, "snapshot_too_large")
                send.assert_not_called()

    def test_publish_does_not_materialize_staged_database(self) -> None:
        """Publishing a valid snapshot reads its database in bounded chunks."""
        original_read_bytes = Path.read_bytes

        def reject_staged_read(path):
            if path.name == "staged.db":
                self.fail("publisher materialized the entire staged database")
            return original_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", reject_staged_read):
            result = publish(self.db, str(self.bare), publisher="streaming")
        self.assertEqual(_ls_remote(self.bare, SNAPSHOT_REF), result["commit"])
        restored = self.td / "streamed-publish-restored.db"
        pull(restored, str(self.bare))
        self.assertTrue(restored.is_file())

    def test_streamed_gzip_preserves_legacy_bytes(self) -> None:
        import gzip
        import hashlib
        import io
        import zaxbygraph.snapshot as snap

        data = self.db.read_bytes()  # Small fixture; production must stream.
        legacy = io.BytesIO()
        with gzip.GzipFile(filename="", fileobj=legacy, mode="wb", mtime=0) as gz:
            gz.write(data)
        parts, path, size, db_hash, gzip_hash = snap._parts_from_backup(self.db, self.td)
        self.assertEqual(path.read_bytes(), legacy.getvalue())
        self.assertEqual(size, len(data))
        self.assertEqual(db_hash, hashlib.sha256(data).hexdigest())
        self.assertEqual(gzip_hash, hashlib.sha256(legacy.getvalue()).hexdigest())
        self.assertEqual(sum(part["bytes"] for part in parts), len(legacy.getvalue()))

    def test_publish_single_orphan_commit(self) -> None:
        p = publish(self.db, str(self.bare), publisher="tester")
        sha1 = p["commit"]
        self.assertEqual(_ls_remote(self.bare, SNAPSHOT_REF), sha1)
        body = _git("cat-file", "commit", sha1, cwd=self.td).stdout.decode()
        self.assertNotIn("parent ", body)
        m = p["manifest"]
        for key in ("format", "user_version", "repo", "host", "watermark",
                    "corpus_sha256", "db_sha256", "gz_sha256", "parts",
                    "publisher"):
            self.assertIn(key, m)
        self.assertEqual(m["format"], MANIFEST_FORMAT)
        self.assertEqual(m["repo"], REPO)
        self.assertEqual(m["user_version"], CURRENT_USER_VERSION)
        # host derives from the store path / capability meta; the fixture
        # store lives in a bare temp dir with no capability meta, so the
        # derivation must answer "unknown" (the old constant would too —
        # the discriminating leg is test_host_derivation below)
        self.assertEqual(m["host"], "unknown")
        # deterministic bytes -> identical orphan commit (idempotent publish);
        # a content change moves the ref (replacement)
        p2 = publish(self.db, str(self.bare), publisher="tester")
        self.assertEqual(_ls_remote(self.bare, SNAPSHOT_REF), p2["commit"])
        self.assertEqual(p2["commit"], sha1)  # deterministic bytes, idempotent
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT OR IGNORE INTO labels(repo, number, name) VALUES (?, 201, 'x')",
                     (REPO,))
        conn.commit()
        conn.close()
        p3 = publish(self.db, str(self.bare), publisher="tester")
        self.assertEqual(_ls_remote(self.bare, SNAPSHOT_REF), p3["commit"])
        self.assertNotEqual(p3["commit"], p2["commit"])
    def test_publish_refuses_incomplete(self) -> None:
        # (a) empty store: repo_not_synced
        empty = self.td / "empty.db"
        conn = connect(empty)
        init_schema(conn)
        conn.close()
        with self.assertRaises(SnapshotError) as ctx:
            publish(empty, str(self.bare), publisher="t")
        self.assertEqual(ctx.exception.code, "repo_not_synced")

    def test_publish_refuses_incomplete_errored_store(self) -> None:
        # (b) last_error set: store_incomplete
        err_db = self.td / "err.db"
        conn = connect(err_db)
        init_schema(conn)
        conn.row_factory = sqlite3.Row
        src = FakeGitHubSource()
        src.add_issue(issue(301, created_at="2027-06-01T00:00:00Z"))
        sync_repo(conn, src, REPO)
        conn.execute(
            "UPDATE sync_state SET last_error = 'boom' WHERE repo = ?", (REPO,))
        conn.commit()
        conn.close()
        with self.assertRaises(SnapshotError) as ctx:
            publish(err_db, str(self.bare), publisher="t")
        self.assertEqual(ctx.exception.code, "store_incomplete")

    def test_publish_refuses_incomplete_pending_store(self) -> None:
        # (c) full_sync_pending set: store_incomplete
        pend = self.td / "pend.db"
        conn = connect(pend)
        init_schema(conn)
        conn.row_factory = sqlite3.Row
        src = FakeGitHubSource()
        src.add_issue(issue(302, created_at="2027-06-01T00:00:00Z"))
        sync_repo(conn, src, REPO)
        conn.execute(
            "UPDATE sync_state SET full_sync_pending = 1 WHERE repo = ?", (REPO,))
        conn.commit()
        conn.close()
        with self.assertRaises(SnapshotError) as ctx:
            publish(pend, str(self.bare), publisher="t")
        self.assertEqual(ctx.exception.code, "store_incomplete")
class SnapshotPullTests(unittest.TestCase):
    """AC3-AC5: verify-then-install. Each test builds an independent store
    pair and a bare target; refusals must leave the local store byte-
    identical; installs land under the sync lock with provenance."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.td = Path(tempfile.mkdtemp(prefix="pull_"))
        cls.db = _build_store(cls.td)
        cls.bare = _bare(cls.td)

    @staticmethod
    def _pair(td: Path, wmark: str) -> tuple[Path, Path, Path]:
        """(db, bare_target, tmp_dir) with the store's watermark pinned."""
        db = _build_store(td)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?", (wmark, REPO))
        conn.commit()
        conn.close()
        bare = _bare(td)
        publish(db, str(bare), publisher="tester")
        return db, bare, td

    @staticmethod
    def _db_bytes(db: Path) -> bytes:
        return db.read_bytes()

    def _assert_refused_intact(self, db: Path, bare: Path) -> SnapshotError:
        before = self._db_bytes(db)
        with self.assertRaises(SnapshotError) as ctx:
            pull(db, str(bare), force=False)
        self.assertEqual(self._db_bytes(db), before)
        return ctx.exception
    def test_pull_refuses_tampered_or_newer(self) -> None:
        td = Path(tempfile.mkdtemp(prefix="tamper_"))
        try:
            db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
            # craft a second snapshot commit with a WRONG part sha
            work = td / "work"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            real = publish(self.db, str(self.bare), publisher="x")["manifest"]
            bogus = dict(real)
            # a descriptor that MATCHES the junk bytes but carries a wrong
            # sha: the descriptor check passes and the sha check fires
            junk = b"\x1f\x8b\x08\x00junk"
            bogus["parts"] = [{"name": "snapshot-0000.gz",
                               "sha256": "0" * 64,
                               "bytes": len(junk)}]
            (work / "manifest.json").write_text(
                json.dumps(bogus, sort_keys=True), encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(junk)
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, cwd=work, check=True).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            exc = self._assert_refused_intact(db, bare)
            self.assertEqual(exc.code, "part_sha_mismatch")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_part_size_mismatch(self) -> None:
        # PRR-G: the descriptor must match the bytes actually received
        td = Path(tempfile.mkdtemp(prefix="tamsize_"))
        try:
            db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
            work = td / "work"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            real = publish(self.db, str(self.bare), publisher="x")["manifest"]
            bogus = dict(real)
            bogus["parts"] = [{"name": "snapshot-0000.gz",
                               "sha256": "0" * 64, "bytes": 1}]
            (work / "manifest.json").write_text(
                json.dumps(bogus, sort_keys=True), encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(b"\x1f\x8b\x08\x00junk")
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, cwd=work, check=True).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            exc = self._assert_refused_intact(db, bare)
            self.assertEqual(exc.code, "part_size_mismatch")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_non_object_manifest(self) -> None:
        # PRR-A/PRR-711: a manifest decoding to null or a scalar must refuse
        # as bad_manifest, never raise TypeError out of pull
        for payload in (b"null", b"42"):
            td = Path(tempfile.mkdtemp(prefix="tamnull_"))
            try:
                db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
                work = td / "work"
                work.mkdir()
                _git("init", "-b", "main", str(work), cwd=td)
                (work / "manifest.json").write_bytes(payload)
                _git("add", "-A", cwd=work)
                tree = _git("write-tree", cwd=work).stdout.decode().strip()
                commit = _git("commit-tree", tree, cwd=work,
                              check=True).stdout.decode().strip()
                _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force",
                     cwd=work, check=True)
                exc = self._assert_refused_intact(db, bare)
                self.assertEqual(exc.code, "bad_manifest", payload)
            finally:
                shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_tampered_or_newer_corrupt_db(self) -> None:
        td = Path(tempfile.mkdtemp(prefix="corrupt_"))
        try:
            db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
            # craft a snapshot whose gz holds non-sqlite bytes (shas consistent)
            work = td / "work2"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            import gzip
            import io
            buf = io.BytesIO()
            with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
                g.write(b"definitely not a sqlite db" * 100)
            gz = buf.getvalue()
            man = {
                "format": MANIFEST_FORMAT,
                "user_version": CURRENT_USER_VERSION,
                "repo": REPO,
                "host": "github.com",
                "watermark": "2027-06-01T00:00:00Z",
                "corpus_sha256": "0" * 64,
                "db_sha256": hashlib.sha256(b"definitely not a sqlite db" * 100).hexdigest(),
                "gz_sha256": hashlib.sha256(gz).hexdigest(),
                "parts": [{"name": "snapshot-0000.gz",
                           "sha256": hashlib.sha256(gz).hexdigest(),
                           "bytes": len(gz)}],
                "publisher": "bad",
            }
            (work / "manifest.json").write_text(
                json.dumps(man, sort_keys=True), encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(gz)
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, cwd=work, check=True).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            exc = self._assert_refused_intact(db, bare)
            self.assertEqual(exc.code, "quick_check_failed")
        finally:
            shutil.rmtree(td, ignore_errors=True)
    def test_pull_refuses_tampered_or_newer_newer_schema(self) -> None:
        td = Path(tempfile.mkdtemp(prefix="schema_"))
        try:
            db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
            # bump the published store's user_version beyond this build
            bumped = self.td / "bumped.db"
            shutil.copyfile(db, bumped)
            c = sqlite3.connect(str(bumped))
            c.execute(f"PRAGMA user_version = {CURRENT_USER_VERSION + 1}")
            c.commit()
            c.close()
            publish(bumped, str(bare), publisher="t")
            exc = self._assert_refused_intact(db, bare)
            self.assertEqual(exc.code, "store_too_new")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_keeps_newer_local(self) -> None:
        # AC4: newer local + no --force -> refuse, bytes intact; --force -> installs
        td = Path(tempfile.mkdtemp(prefix="newer_"))
        try:
            db, bare, _ = self._pair(td, "2027-06-01T00:00:00Z")
            conn = sqlite3.connect(str(db))
            conn.execute(
                "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
                ("2027-07-01T00:00:00Z", REPO))
            conn.commit()
            conn.close()
            exc = self._assert_refused_intact(db, bare)
            self.assertEqual(exc.code, "local_newer")
            pull(db, str(bare), force=True)
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)).fetchone()
            # provenance landed (meta keys) and the watermark came from the snapshot
            prov = conn.execute(
                "SELECT value FROM meta WHERE key = 'snapshot.publisher'").fetchone()
            conn.close()
            self.assertEqual(row["issues_since"], "2027-06-01T00:00:00Z")
            self.assertEqual(prov["value"], "tester")
            # status surfaces the provenance block (plan s10)
            from zaxbygraph.query import status as q_status
            qc = sqlite3.connect(str(db))
            qc.row_factory = sqlite3.Row
            snap_block = q_status(qc, REPO)["snapshot"]
            qc.close()
            self.assertEqual(snap_block["publisher"], "tester")
            self.assertTrue(snap_block["manifest_sha256"])
            self.assertTrue(snap_block["pulled_at"])
        finally:
            shutil.rmtree(td, ignore_errors=True)
    def test_round_trip_hash(self) -> None:
        # AC5: publish A -> pull into a fresh dir -> digests equal, both
        # sides independently recomputed
        td = Path(tempfile.mkdtemp(prefix="round_"))
        try:
            src_db = _build_store(td)
            src_conn = sqlite3.connect(str(src_db))
            src_conn.execute(
                "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
                ("2027-06-01T00:00:00Z", REPO))
            src_conn.commit()
            src_conn.close()
            bare = _bare(td)
            out = publish(src_db, str(bare), publisher="rt")
            wmark = out["manifest"]["watermark"]
            self.assertEqual(wmark, "2027-06-01T00:00:00Z")
            dst_dir = td / "dst"
            dst_dir.mkdir()
            dst_db = dst_dir / "history.db"
            pull(dst_db, str(bare), force=False)
            # independent recomputation on both sides
            from zaxbygraph.snapshot import _corpus_digest
            self.assertEqual(_corpus_digest(src_db, REPO),
                             out["manifest"]["corpus_sha256"])
            self.assertEqual(_corpus_digest(dst_db, REPO),
                             out["manifest"]["corpus_sha256"])
        finally:
            shutil.rmtree(td, ignore_errors=True)


class SnapshotReviewFixTests(unittest.TestCase):
    """Implementation-review round 1 fixes: fallback coverage, discriminating
    quick_check, fresh-directory pull, active-reader refusal, consolidation
    and status pins."""

    def test_publish_falls_back_to_branch(self) -> None:
        # AC6 fallback leg: a target that refuses refs/zaxbygraph/* gets the
        # snapshot on the branch fallback instead
        td = Path(tempfile.mkdtemp(prefix="fb_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            hook = bare / "hooks" / "pre-receive"
            hook.write_text(
                "#!/bin/sh\n"
                'echo "custom snapshot namespace refused" >&2\n'
                'while read old new ref; do\n'
                '  case "$ref" in refs/zaxbygraph/*) exit 1 ;; esac\n'
                'done\n',
                encoding="utf-8")
            import os as _os
            _os.chmod(hook, 0o755)  # POSIX find_hook requires X_OK
            out = publish(db, str(bare), publisher="fb")
            self.assertEqual(out["pushed_ref"], "refs/heads/" + SNAPSHOT_BRANCH)
            remote = _ls_remote(bare, "refs/heads/" + SNAPSHOT_BRANCH)
            self.assertEqual(remote, out["commit"])
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_accepts_branch_only_source(self) -> None:
        # the source carries ONLY the branch fallback: a hooked target
        # refuses the custom ref, publish lands on the branch, and pull
        # installs from it
        td = Path(tempfile.mkdtemp(prefix="branchonly_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            hook = bare / "hooks" / "pre-receive"
            hook.write_text(
                "#!/bin/sh" + chr(10)
                + 'while read old new ref; do' + chr(10)
                + '  case "$ref" in refs/zaxbygraph/*) exit 1 ;; esac' + chr(10)
                + 'done' + chr(10),
                encoding="utf-8")
            import os as _os
            _os.chmod(hook, 0o755)
            publish(db, str(bare), publisher="bo")
            self.assertIsNone(_ls_remote(bare, SNAPSHOT_REF),
                              "the custom ref must be absent on this target")
            dst = td / "dst"
            dst.mkdir()
            pull(dst / "history.db", str(bare))
            self.assertTrue((dst / "history.db").exists())
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_header_valid_corrupt_db(self) -> None:
        # AC3 discriminating pin: a header-valid corrupt page trips
        # quick_check while part shas and user_version still pass
        td = Path(tempfile.mkdtemp(prefix="corruptpage_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            # corrupt a page WITHOUT touching the 100-byte header
            raw = bytearray(db.read_bytes())
            page = 0x1000  # far past the header, mid-file
            raw[page:page + 64] = b"\xde\xad" * 32
            corrupt = td / "corrupt.db"
            corrupt.write_bytes(bytes(raw))
            import gzip as _gzip
            import io as _io
            buf = _io.BytesIO()
            with _gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
                g.write(bytes(raw))
            gz = buf.getvalue()
            man = {
                "format": MANIFEST_FORMAT,
                "user_version": CURRENT_USER_VERSION,
                "repo": REPO,
                "host": "github.com",
                "watermark": "2027-06-01T00:00:00Z",
                "corpus_sha256": "0" * 64,
                "db_sha256": hashlib.sha256(bytes(raw)).hexdigest(),
                "gz_sha256": hashlib.sha256(gz).hexdigest(),
                "parts": [{"name": "snapshot-0000.gz",
                           "sha256": hashlib.sha256(gz).hexdigest(),
                           "bytes": len(gz)}],
                "publisher": "corrupt",
            }
            work = td / "w"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            (work / "manifest.json").write_text(json.dumps(man, sort_keys=True),
                                                encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(gz)
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, "-m", "corrupt", cwd=work).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            before = db.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(db, str(bare))
            self.assertEqual(ctx.exception.code, "quick_check_failed")
            self.assertEqual(db.read_bytes(), before)
        finally:
            shutil.rmtree(td, ignore_errors=True)


    def test_pull_into_fresh_directory(self) -> None:
        # reviewer finding: pull must create the destination's parent dirs
        td = Path(tempfile.mkdtemp(prefix="fresh_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="fr")
            dst = td / "fresh" / "nested" / "store"
            pull(dst / "history.db", str(bare))
            self.assertTrue((dst / "history.db").exists())
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_when_reader_holds_dest(self) -> None:
        # platform-conditional (PR #42 convention, asymmetry disclosed):
        # Windows refuses an open-reader destination (dest_open; the busy
        # checkpoint fires when sqlite reports pending frames, the file
        # lock otherwise), while POSIX safely installs over a live reader.
        # The refusal leg runs where the platform refuses; the install leg
        # documents the POSIX behavior.
        td = Path(tempfile.mkdtemp(prefix="reader_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            pub = publish(db, str(bare), publisher="rd")
            wmark = pub["manifest"]["watermark"]
            if sys.platform == "win32":
                before = db.read_bytes()
                reader = sqlite3.connect(str(db))
                try:
                    reader.execute("SELECT COUNT(*) FROM items").fetchone()
                    with self.assertRaises(SnapshotError) as ctx:
                        pull(db, str(bare), force=True)
                    self.assertEqual(ctx.exception.code, "dest_open")
                    self.assertEqual(db.read_bytes(), before)
                finally:
                    reader.close()
            else:
                # POSIX: unlink/replace succeed over a live reader, so the
                # install lands. The assertion is DISCRIMINATING (PRR-I6):
                # the store is first mutated to a DIFFERENT watermark, so
                # the pre-pull value cannot satisfy it — only a real
                # install can restore the snapshot's watermark.
                conn = sqlite3.connect(str(db))
                conn.execute(
                    "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
                    ("2000-01-01T00:00:00Z", REPO))
                conn.commit()
                conn.close()
                reader = sqlite3.connect(str(db))
                try:
                    reader.execute("SELECT COUNT(*) FROM items").fetchone()
                    pull(db, str(bare), force=True)
                finally:
                    reader.close()
                conn = sqlite3.connect(str(db))
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT issues_since FROM sync_state WHERE repo = ?",
                    (REPO,)).fetchone()
                conn.close()
                self.assertEqual(row["issues_since"], wmark)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_dest_open_names_the_permission_cause(self) -> None:
        """AC6 (swarm-pr-review N-12): the `dest_open` refusal distinguishes
        a reader holding the destination from a permissions problem, because
        `EACCES` and `EPERM` are ambiguous between the two and telling a
        user to close readers when the real fix is a permission change
        wastes a support round. RED at the mutant that drops the cause
        clause (the suite was green with the message reverted to the
        generic form — the only prior dest_open assertion was the code
        string)."""
        td = Path(tempfile.mkdtemp(prefix="destopen_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="do")
            dest = td / "dest" / "history.db"
            dest.parent.mkdir(parents=True)
            shutil.copyfile(db, dest)
            def refusing_replace(src, dst, *a, **kw):
                raise PermissionError(
                    errno.EACCES, "Permission denied (fixture)",
                    str(src), None, str(dst))

            with mock.patch.object(os, "replace", refusing_replace):
                with self.assertRaises(SnapshotError) as ctx:
                    pull(dest, str(bare), force=True)
            exc = ctx.exception
            self.assertEqual(exc.code, "dest_open")
            text = f"{exc.message} {getattr(exc, 'hint', '')}"
            self.assertIn("Permission denied", text,
                          f"the refusal did not name the underlying"
                          f" permission cause: {text!r}")
            self.assertIn("permission", text.lower(),
                          f"the hint did not cover the permissions reading"
                          f" of EACCES: {text!r}")
            self.assertIn("close readers", text.lower(),
                          f"the hint dropped the open-reader reading:"
                          f" {text!r}")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_stale_wal_guard_fails_closed_on_an_uninspectable_sidecar(
            self) -> None:
        """AC6 (cubic review, PR #58, P1): a `-wal` that cannot be inspected
        is refused, never assumed empty. `except OSError: stale_frames =
        False` failed open, so the corpus digest became the only verdict on
        the exact class it cannot see — the digest covers items, children,
        releases and orphan edges, so a WAL touching only `revisions`,
        `sync_state`, `fetch_log` or `actors` leaves it matching while the
        destination serves pre-replace frames.

        `stat` is called FIRST and only `FileNotFoundError` means "absent",
        because `Path.exists()` is not a stable oracle: on 3.14 it delegates
        to `os.path.exists`, which swallows EACCES and answers False, so an
        exists()-first shape would fail open on an interpreter this repo
        supports. The mutant that restores `if stale_wal.exists()` makes the
        EACCES shape pass (final-critic round 3)."""
        import os as _os
        td = Path(tempfile.mkdtemp(prefix="walguard_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="wg")
            dest = td / "dest" / "history.db"
            dest.parent.mkdir(parents=True)
            shutil.copyfile(db, dest)
            manifest = {
                "format": MANIFEST_FORMAT,
                "repo": "acme/forgegate",
                "created_at": "2027-01-01T00:00:00Z",
                "watermark": "2027-01-01T00:00:00Z",
                "schema_version": 11,
                "corpus_sha256": "0" * 64,
                "snapshot_ref": "refs/zaxbygraph-snapshot/main",
            }
            wal = Path(str(dest) + "-wal")

            # shape 1: an OSError on stat refuses, naming the cause. The
            # probe runs with `Path.exists` ALSO patched to swallow EACCES
            # and answer False, which is what 3.14's `os.path.exists` does
            # (3.11-3.13 re-raise it) — so an exists()-first guard would
            # fail open here on the interpreter this repo supports. The
            # mutant that restores `if stale_wal.exists()` makes this
            # shape pass, which is why the patch is part of the probe.
            real_stat = Path.stat
            real_exists = Path.exists

            def refusing_stat(self, *a, **kw):
                if self == wal:
                    raise PermissionError(
                        errno.EACCES, "Permission denied (fixture)")
                return real_stat(self, *a, **kw)

            def swallowing_exists(self, *a, **kw):
                try:
                    return real_exists(self, *a, **kw)
                except PermissionError:
                    return False  # 3.14's os.path.exists behaviour

            with mock.patch.object(_os, "replace", lambda s, d: None),                     mock.patch.object(Path, "stat", refusing_stat),                     mock.patch.object(Path, "exists", swallowing_exists):
                with self.assertRaises(SnapshotError) as ctx:
                    _post_install_check(dest, manifest)
            exc = ctx.exception
            self.assertEqual(exc.code, "dest_sidecar_stale")
            self.assertIn("could not be inspected", exc.message,
                          f"the uninspectable sidecar was not refused by"
                          f" name: {exc.message!r}")

            # shape 2: a header-only WAL is NOT refused (it carries no
            # frames), so the guard's threshold is the 32-byte header
            wal.write_bytes(b"\x00" * 32)
            with mock.patch.object(_os, "replace", lambda s, d: None):
                with self.assertRaises(SnapshotError) as ctx:
                    _post_install_check(dest, manifest)
            self.assertEqual(ctx.exception.code, "corpus_mismatch",
                             "a header-only -wal was refused as stale, but"
                             " it carries no frames and cannot revert"
                             " anything")

            # shape 3: a WAL with anything beyond the header IS refused
            wal.write_bytes(b"\x00" * 33)
            with mock.patch.object(_os, "replace", lambda s, d: None):
                with self.assertRaises(SnapshotError) as ctx:
                    _post_install_check(dest, manifest)
            self.assertEqual(ctx.exception.code, "dest_sidecar_stale",
                             "a -wal holding more than its 32-byte header"
                             " was not refused")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_watermarkless_manifest(self) -> None:
        # AC4 closure: watermark is a required key; without it the
        # local-newer guard short-circuits and a newer local store would
        # be overwritten without --force
        td = Path(tempfile.mkdtemp(prefix="wm_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="wm")
            work = td / "w"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            import gzip as _gzip
            import io as _io
            raw = db.read_bytes()
            buf = _io.BytesIO()
            with _gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
                g.write(raw)
            gz = buf.getvalue()
            man = {
                "format": MANIFEST_FORMAT,
                "user_version": CURRENT_USER_VERSION,
                "repo": REPO,
                "host": "github.com",
                # watermark deliberately absent
                "corpus_sha256": "0" * 64,
                "db_sha256": hashlib.sha256(raw).hexdigest(),
                "gz_sha256": hashlib.sha256(gz).hexdigest(),
                "parts": [{"name": "snapshot-0000.gz",
                           "sha256": hashlib.sha256(gz).hexdigest(),
                           "bytes": len(gz)}],
                "publisher": "wmless",
            }
            (work / "manifest.json").write_text(json.dumps(man, sort_keys=True),
                                                encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(gz)
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, "-m", "wmless", cwd=work).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            before = db.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(db, str(bare))
            self.assertEqual(ctx.exception.code, "bad_manifest")
            self.assertEqual(db.read_bytes(), before)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_malformed_parts(self) -> None:
        # parts presence is not shape: a non-list or dict-missing part
        # entries must refuse as bad_manifest, not traceback
        td = Path(tempfile.mkdtemp(prefix="parts_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="pt")
            work = td / "w"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            for parts_shape in ("nope", [{"name": "snapshot-0000.gz"}]):
                man = {"format": MANIFEST_FORMAT, "repo": REPO,
                       "user_version": CURRENT_USER_VERSION,
                       "watermark": "2027-06-01T00:00:00Z",
                       "corpus_sha256": "0" * 64, "db_sha256": "0" * 64,
                       "gz_sha256": "0" * 64, "parts": parts_shape,
                       "publisher": "pt"}
                (work / "manifest.json").write_text(json.dumps(man, sort_keys=True),
                                                    encoding="utf-8")
                (work / "snapshot-0000.gz").write_bytes(b"junk")
                _git("add", "-A", cwd=work)
                tree = _git("write-tree", cwd=work).stdout.decode().strip()
                commit = _git("commit-tree", tree, "-m", "parts", cwd=work).stdout.decode().strip()
                _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
                before = db.read_bytes()
                with self.assertRaises(SnapshotError) as ctx:
                    pull(db, str(bare))
                self.assertEqual(ctx.exception.code, "bad_manifest")
                self.assertEqual(db.read_bytes(), before)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_wrong_corpus_digest(self) -> None:
        # staged-first digest pin: a manifest whose corpus_sha256 disagrees
        # with the (valid) snapshot bytes refuses BEFORE anything replaces
        # the local store; deleting _check_staged_digest makes this red
        td = Path(tempfile.mkdtemp(prefix="digest_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="dg")
            work = td / "w"
            work.mkdir()
            _git("init", "-b", "main", str(work), cwd=td)
            import gzip as _gzip
            import io as _io
            raw = db.read_bytes()
            buf = _io.BytesIO()
            with _gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
                g.write(raw)
            gz = buf.getvalue()
            man = {
                "format": MANIFEST_FORMAT,
                "user_version": CURRENT_USER_VERSION,
                "repo": REPO,
                "host": "github.com",
                "watermark": "2027-06-01T00:00:00Z",
                "corpus_sha256": "f" * 64,
                "db_sha256": hashlib.sha256(raw).hexdigest(),
                "gz_sha256": hashlib.sha256(gz).hexdigest(),
                "parts": [{"name": "snapshot-0000.gz",
                           "sha256": hashlib.sha256(gz).hexdigest(),
                           "bytes": len(gz)}],
                "publisher": "dg",
            }
            (work / "manifest.json").write_text(json.dumps(man, sort_keys=True),
                                                encoding="utf-8")
            (work / "snapshot-0000.gz").write_bytes(gz)
            _git("add", "-A", cwd=work)
            tree = _git("write-tree", cwd=work).stdout.decode().strip()
            commit = _git("commit-tree", tree, "-m", "digest", cwd=work).stdout.decode().strip()
            _git("push", str(bare), commit + ":" + SNAPSHOT_REF, "--force", cwd=work,
                 check=True)
            before = db.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(db, str(bare))
            self.assertEqual(ctx.exception.code, "corpus_mismatch")
            self.assertEqual(db.read_bytes(), before)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_replaces_corrupt_destination(self) -> None:
        # pull is the recovery path for a corrupt store: a non-sqlite
        # destination must not traceback; the quiesce falls through and
        # the validated snapshot replaces the unreadable bytes
        td = Path(tempfile.mkdtemp(prefix="corruptdest_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="cd")
            dst = td / "dst"
            dst.mkdir()
            dest = dst / "history.db"
            dest.write_bytes(b"this is not a sqlite database at all" * 100)
            pull(dest, str(bare))
            check = sqlite3.connect(str(dest))
            try:
                (q,) = check.execute("PRAGMA quick_check").fetchone()
            finally:
                check.close()
            self.assertEqual(q, "ok")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_consolidation_drops_snapshot_provenance(self) -> None:
        # plan s11 pin: consolidate deletes snapshot.* meta keys
        td = Path(tempfile.mkdtemp(prefix="cons_"))
        try:
            db = _build_store(td)
            c = sqlite3.connect(str(db))
            for key, val in (("snapshot.publisher", "x"),
                             ("snapshot.manifest_sha256", "abc"),
                             ("snapshot.pulled_at", "t")):
                c.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))
            c.commit()
            c.close()
            from zaxbygraph.doctor import consolidate
            consolidate(db, db, REPO)
            c = sqlite3.connect(str(db))
            rows = c.execute(
                "SELECT key FROM meta WHERE key LIKE 'snapshot.%'").fetchall()
            c.close()
            self.assertEqual(rows, [])
        finally:
            shutil.rmtree(td, ignore_errors=True)


    def test_pull_verify_sample(self) -> None:
        # issue #34 Scope In: --verify-sample N re-fetches N random items
        # from the live source and compares content hashes; the injected
        # stub source returns the SAME payloads the store holds, so the
        # hashes must match (matched == checked)
        td = Path(tempfile.mkdtemp(prefix="vs_"))
        try:
            db, seeded = _build_store_commented(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="vs")

            class _StubSource:
                """Serves the SAME payloads the snapshot store holds (the
                payload-level sampling comparison must match — children
                never enter the projection)."""

                def get_issues(self, numbers):
                    out = {}
                    for n in numbers:
                        out[n] = (seeded.issues[n], None)
                    return out

            dst = td / "dst"
            dst.mkdir()
            result = pull(dst / "history.db", str(bare),
                          verify_sample=2, source_factory=_StubSource)
            vs = result["verify_sample"]
            self.assertEqual(vs["requested"], 2)
            self.assertEqual(vs["checked"], 2)
            self.assertEqual(vs["matched"], 2)
            self.assertEqual(vs["changed"], 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_host_derivation(self) -> None:
        # the capability-probe meta key supplies the host; without it a
        # bare temp path derives "unknown" (a "github.com" constant would
        # fail the second leg only)
        td = Path(tempfile.mkdtemp(prefix="host_"))
        try:
            db = _build_store(td)
            from zaxbygraph.snapshot import _host_of
            self.assertEqual(_host_of(db), "unknown")
            c = sqlite3.connect(str(db))
            c.execute("INSERT INTO meta(key, value) VALUES "
                      "('capability_probe:ghe.corp:v3', '{}')")
            c.commit()
            c.close()
            self.assertEqual(_host_of(db), "ghe.corp")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_verify_sample_detects_drift(self) -> None:
        # the DETECTION half pinned (critic round 4): a stub serving a
        # MUTATED payload must report changed == checked — a mutant
        # collapsing the projections to a constant would pass the
        # matched-only test and fail this one. EVERY sampled item drifts,
        # so the assertion holds regardless of which items the sampler
        # picks.
        td = Path(tempfile.mkdtemp(prefix="vsd_"))
        try:
            db, seeded = _build_store(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="vsd")

            class _DriftedSource:
                """Serves the stored payloads with every title mutated —
                GitHub moved on after the snapshot was taken."""

                def get_issues(self, numbers):
                    out = {}
                    for n in numbers:
                        payload = dict(seeded.issues[n])
                        payload["title"] = payload["title"] + " (edited upstream)"
                        out[n] = (payload, None)
                    return out

            dst = td / "dst"
            dst.mkdir()
            result = pull(dst / "history.db", str(bare), verify_sample=2,
                          source_factory=_DriftedSource)
            vs = result["verify_sample"]
            self.assertEqual(vs["requested"], 2)
            self.assertEqual(vs["checked"], 2)
            self.assertEqual(vs["matched"], 0)
            self.assertEqual(vs["changed"], 2)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_verify_sample_detects_field_drift(self) -> None:
        # a body mutation alone (every sampled item) reports drift: the
        # projected field set discriminates beyond the title
        td = Path(tempfile.mkdtemp(prefix="vsb_"))
        try:
            db, seeded = _build_store(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="vsb")

            class _BodyDriftSource:
                def get_issues(self, numbers):
                    out = {}
                    for n in numbers:
                        payload = dict(seeded.issues[n])
                        payload["body"] = payload["body"] + " - revised"
                        out[n] = (payload, None)
                    return out

            dst = td / "dst"
            dst.mkdir()
            result = pull(dst / "history.db", str(bare), verify_sample=2,
                          source_factory=_BodyDriftSource)
            vs = result["verify_sample"]
            self.assertEqual(vs["checked"], 2)
            self.assertEqual(vs["changed"], 2)
            self.assertEqual(vs["matched"], 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_cli_snapshot_envelopes(self) -> None:
        # envelope-guard docstring reason: the CLI publish/pull envelopes
        # are pinned here (schema-notes pattern: exclude + pin elsewhere)
        td = Path(tempfile.mkdtemp(prefix="env_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")])
            import subprocess
            # success legs: the full machine-mode contract — exit 0, an
            # EMPTY stderr (the guardrail this command is exempted from),
            # and one parseable envelope carrying all six keys
            for argv in (
                ["snapshot", "publish", str(bare), "--db", str(db),
                 "--repo", REPO, "--publisher", "env", "--format", "json"],
                ["snapshot", "pull", str(bare), "--db",
                 str(td / "dst2" / "h.db"), "--repo", REPO,
                 "--force", "--format", "json"],
            ):
                (td / ("dst2" if argv[1] == "pull" else "dst2")).mkdir(
                    parents=True, exist_ok=True)
                proc = subprocess.run(
                    [sys.executable, "-m", "zaxbygraph", *argv],
                    capture_output=True, env=env, cwd=str(REPO_ROOT),
                    timeout=120)
                self.assertEqual(proc.returncode, 0, proc.stderr[:200])
                self.assertEqual(proc.stderr, b"",
                                 "machine mode must keep stderr empty")
                payload = json.loads(proc.stdout.decode("utf-8"))
                for key in ("ok", "db", "repo", "freshness", "data",
                            "truncated"):
                    self.assertIn(key, payload)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_cli_refusal_codes_reach_the_envelope(self) -> None:
        # PRR-I2: code_key=exc.code is shipped; a refusal through the CLI
        # must carry the SNAPSHOT's code, not the generic bad_request
        td = Path(tempfile.mkdtemp(prefix="cliref_"))
        try:
            empty = td / "history.db"
            conn = connect(empty)
            init_schema(conn)
            conn.close()
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")])
            proc = subprocess.run(
                [sys.executable, "-m", "zaxbygraph", "snapshot", "publish",
                 str(td / "bare"), "--db", str(empty), "--repo", REPO,
                 "--format", "json"],
                capture_output=True, env=env, cwd=str(REPO_ROOT), timeout=120)
            self.assertEqual(proc.returncode, 2, proc.stderr[:200])
            payload = json.loads(proc.stdout.decode("utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "repo_not_synced")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_publish_refuses_repo_mismatch(self) -> None:
        # cubic round 2: the manifest repo comes from sync_state, so a
        # publish into another repo's store must refuse rather than emit
        # an envelope labelled with a corpus this store does not hold
        td = Path(tempfile.mkdtemp(prefix="pubmis_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            before = _ls_remote(bare, SNAPSHOT_REF)
            with self.assertRaises(SnapshotError) as ctx:
                publish(db, str(bare), publisher="x",
                        expected_repo="acme/other")
            self.assertEqual(ctx.exception.code, "repo_mismatch")
            # nothing was pushed: the refusal happens before any transport
            self.assertEqual(_ls_remote(bare, SNAPSHOT_REF), before)
            # the matching repo still publishes
            out = publish(db, str(bare), publisher="x", expected_repo=REPO)
            self.assertEqual(out["manifest"]["repo"], REPO)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_cli_publish_refusal_carries_repo_mismatch(self) -> None:
        # the CLI leg: a mismatched --repo/--db pair must reach the envelope
        # as repo_mismatch, not a traceback and not a wrong-slug success
        td = Path(tempfile.mkdtemp(prefix="clipub_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")])
            proc = subprocess.run(
                [sys.executable, "-m", "zaxbygraph", "snapshot", "publish",
                 str(bare), "--db", str(db), "--repo", "acme/other",
                 "--publisher", "cli", "--format", "json"],
                capture_output=True, env=env, cwd=str(REPO_ROOT), timeout=120)
            self.assertEqual(proc.returncode, 2, proc.stderr[:300])
            payload = json.loads(proc.stdout.decode("utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "repo_mismatch")
            self.assertIsNone(_ls_remote(bare, SNAPSHOT_REF))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_verify_sample_source_fault_refuses_before_install(self) -> None:
        # cubic round 2 (CUB-14): verification runs on the STAGED store, so
        # a source fault refuses while the destination is still intact. The
        # refusal envelope is a promise that nothing was replaced - the old
        # order installed first and then reported a failure.
        td = Path(tempfile.mkdtemp(prefix="vsfault_"))
        try:
            db, seeded = _build_store_commented(td, return_source=True)
            bare = _bare(td)
            publish(db, str(bare), publisher="vsf")

            class _BrokenSource:
                def get_issues(self, numbers):
                    raise RuntimeError("gh is not authenticated")

            dst = td / "dst"
            dst.mkdir()
            target = dst / "history.db"
            before = db.read_bytes()
            shutil.copyfile(db, target)
            target_before = target.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(target, str(bare), verify_sample=2,
                     source_factory=_BrokenSource)
            self.assertEqual(ctx.exception.code, "verify_failed")
            # the destination is byte-identical: no install happened
            self.assertEqual(target.read_bytes(), target_before)
            self.assertEqual(db.read_bytes(), before)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_multi_repo_destination(self) -> None:
        # PRR-C: a whole-file replace must not silently drop the other
        # repos in the destination store
        td = Path(tempfile.mkdtemp(prefix="destmulti_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="t")
            # a genuine two-repo destination: sync BOTH repos into one db
            merged = td / "merged.db"
            mconn = connect(merged)
            init_schema(mconn)
            mconn.row_factory = sqlite3.Row
            src = FakeGitHubSource()
            for n in range(601, 604):
                src.add_issue(issue(n, title=f"R{n}", body="b",
                                    created_at="2027-06-01T00:00:00Z"))
            sync_repo(mconn, src, REPO)
            src2 = FakeGitHubSource()
            src2.add_issue(issue(901, title="Other repo", body="x",
                                 created_at="2027-06-01T00:00:00Z"))
            sync_repo(mconn, src2, "acme/other")
            mconn.close()
            before = merged.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(merged, str(bare), force=False)
            self.assertEqual(ctx.exception.code, "multi_repo_destination")
            self.assertEqual(merged.read_bytes(), before)
            # --force overrides, and the caller owns the consequence: the
            # whole store is REPLACED, so the assertion must prove the
            # replace landed rather than that the file still exists (it
            # already did) - cubic run 3
            pull(merged, str(bare), force=True)
            self.assertNotEqual(merged.read_bytes(), before)
            check = sqlite3.connect(str(merged))
            try:
                repos = {row[0] for row in check.execute(
                    "SELECT repo FROM sync_state")}
            finally:
                check.close()
            self.assertEqual(repos, {REPO})
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_multi_repo_destination_with_uri_hostile_path(self) -> None:
        # cubic run 3: the read-only URI was built from a raw path, so a
        # destination containing '%' or '#' made sqlite3.connect raise and
        # the except branch silently returned - skipping the multi-repo
        # guard entirely and letting a whole-file replace drop the other
        # repo's corpus. The guard must fire whatever the path looks like.
        td = Path(tempfile.mkdtemp(prefix="urihostile_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="uh")
            merged_dir = td / "pct%20dir#frag"
            merged_dir.mkdir()
            merged = merged_dir / "merged.db"
            mconn = connect(merged)
            init_schema(mconn)
            mconn.row_factory = sqlite3.Row
            src = FakeGitHubSource()
            src.add_issue(issue(601, title="R601", body="b",
                                created_at="2027-06-01T00:00:00Z"))
            sync_repo(mconn, src, REPO)
            src2 = FakeGitHubSource()
            src2.add_issue(issue(902, title="Other", body="x",
                                created_at="2027-06-01T00:00:00Z"))
            sync_repo(mconn, src2, "acme/other")
            mconn.close()
            before = merged.read_bytes()
            with self.assertRaises(SnapshotError) as ctx:
                pull(merged, str(bare), force=False)
            self.assertEqual(ctx.exception.code, "multi_repo_destination")
            self.assertEqual(merged.read_bytes(), before)
            # the newer-local guard reads through the same helper: a newer
            # local watermark must still be honoured on this path
            newer = merged_dir / "newer.db"
            shutil.copyfile(merged, newer)
            nc = sqlite3.connect(str(newer))
            nc.execute("UPDATE sync_state SET issues_since = ? WHERE repo = ?",
                       ("2030-01-01T00:00:00Z", REPO))
            nc.commit()
            nc.close()
            with self.assertRaises(SnapshotError) as ctx2:
                pull(newer, str(bare), force=False)
            self.assertEqual(ctx2.exception.code, "multi_repo_destination")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_verify_staged_bounds_decompression_without_decompress(self) -> None:
        # cubic run 3: the pull ceiling was checked AFTER gzip.decompress
        # had already allocated the whole expansion, so it capped nothing.
        # Pin the bounded path structurally - it must never call the
        # unbounded gzip.decompress - and still refuse an oversized stream.
        import gzip as _gzip

        import zaxbygraph.snapshot as snap
        td = Path(tempfile.mkdtemp(prefix="bound_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            out = publish(db, str(bare), publisher="bound")
            manifest = out["manifest"]
            wd = td / "wd"
            wd.mkdir()
            _git("init", "-b", "main", str(wd), cwd=td)
            _git("fetch", str(bare), SNAPSHOT_REF, cwd=wd, check=True)
            commit = _git("rev-parse", "FETCH_HEAD", cwd=wd,
                          check=True).stdout.decode().strip()
            gz = b"".join(
                _git("cat-file", "blob", commit + ":" + part["name"], cwd=wd,
                     check=True).stdout
                for part in manifest["parts"])
            calls = []
            real = _gzip.decompress

            def spy(data, *a, **k):
                calls.append(len(data) if isinstance(data, (bytes, bytearray))
                             else -1)
                return real(data, *a, **k)

            with mock.patch.object(_gzip, "decompress", spy), \
                    mock.patch.object(snap, "PULL_MAX_DB_BYTES", 16):
                with self.assertRaises(SnapshotError) as ctx:
                    snap._verify_staged(td / "staged.db", gz, manifest)
            self.assertEqual(ctx.exception.code, "snapshot_too_large")
            self.assertEqual(
                calls, [],
                "the bounded path must not call gzip.decompress: the ceiling"
                " has to bound the allocation, not inspect it afterwards")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_verify_staged_streams_a_tiny_restore_in_bounded_reads(self) -> None:
        """A valid restore must not request the whole pull ceiling at once.

        The bounded Windows runner has a 512 MiB process limit while the
        shipping ceiling is 8 GiB. This fixture makes the allocation contract
        observable without needing an 8 GiB test database: the gzip reader
        rejects any request larger than the configured stream chunk. The old
        one-shot ``read(PULL_MAX_DB_BYTES + 1)`` path therefore fails here.
        """
        import gzip as _gzip

        import zaxbygraph.snapshot as snap
        td = Path(tempfile.mkdtemp(prefix="stream_bound_"))
        try:
            db = _build_store(td)
            # A real SQLite image larger than a production-sized 1 MiB chunk
            # proves that the reader iterates instead of merely accepting a
            # small request once. Random data resists gzip's compression.
            filler = os.urandom(2 * 1024 * 1024).hex()
            fill_conn = sqlite3.connect(str(db))
            try:
                fill_conn.execute(
                    "UPDATE items SET body = ? WHERE repo = ? AND number = ?",
                    (filler, REPO, 201),
                )
                fill_conn.commit()
            finally:
                fill_conn.close()
            bare = _bare(td)
            out = publish(db, str(bare), publisher="stream-bound")
            manifest = out["manifest"]
            wd = td / "wd"
            wd.mkdir()
            _git("init", "-b", "main", str(wd), cwd=td)
            _git("fetch", str(bare), SNAPSHOT_REF, cwd=wd, check=True)
            commit = _git("rev-parse", "FETCH_HEAD", cwd=wd,
                          check=True).stdout.decode().strip()
            gz = b"".join(
                _git("cat-file", "blob", commit + ":" + part["name"], cwd=wd,
                     check=True).stdout
                for part in manifest["parts"])
            reads = []
            real_read = _gzip.GzipFile.read

            def bounded_read(reader, size=-1):
                self.assertGreater(size, 0)
                self.assertLessEqual(size, 1024 * 1024)
                reads.append(size)
                return real_read(reader, size)

            staged = td / "staged.db"
            with mock.patch.object(snap, "PULL_STREAM_CHUNK_BYTES", 1024 * 1024,
                                   create=True), \
                    mock.patch.object(_gzip.GzipFile, "read", bounded_read):
                snap._verify_staged(staged, gz, manifest)

            self.assertGreater(len(reads), 1)
            self.assertGreater(staged.stat().st_size, 4 * 1024 * 1024)
            staged_conn = sqlite3.connect(str(staged))
            try:
                (items,) = staged_conn.execute("SELECT COUNT(*) FROM items").fetchone()
            finally:
                staged_conn.close()
            self.assertEqual(items, 4)

            # New manifests bind the exact expanded byte count; legacy v1
            # manifests omit the optional field and remain readable.
            bad_size = dict(manifest)
            bad_size["db_bytes"] = staged.stat().st_size + 1
            with self.assertRaises(SnapshotError) as ctx:
                snap._verify_staged(td / "wrong-size.db", gz, bad_size)
            self.assertEqual(ctx.exception.code, "db_size_mismatch")
            legacy = dict(manifest)
            legacy.pop("db_bytes")
            snap._verify_staged(td / "legacy.db", gz, legacy)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_oversized_manifest_before_blob_materialization(self) -> None:
        """The manifest object is sized before any potentially large read."""
        import zaxbygraph.snapshot as snap

        calls = []
        oversized = snap.PULL_MAX_MANIFEST_BYTES + 1

        def fake_git(argv, cwd, check=True):
            calls.append(tuple(argv))
            if argv[0] in ("init", "fetch"):
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[:2] == ["rev-parse", "FETCH_HEAD"]:
                return subprocess.CompletedProcess(argv, 0, b"commit\n", b"")
            if argv[:2] == ["cat-file", "-s"]:
                return subprocess.CompletedProcess(argv, 0, f"{oversized}\n".encode(), b"")
            self.fail(f"unexpected blob materialization: {argv!r}")

        td = Path(tempfile.mkdtemp(prefix="manifest_cap_"))
        try:
            with mock.patch.object(snap, "_run_git", fake_git):
                with self.assertRaises(SnapshotError) as ctx:
                    snap._fetch_and_verify_parts(td, "ignored")
            self.assertEqual(ctx.exception.code, "bad_manifest")
            self.assertFalse(any(
                call[:2] == ("cat-file", "blob") for call in calls
            ))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_stage_write_error_is_not_corrupt_gzip(self) -> None:
        import gzip
        import io
        import zaxbygraph.snapshot as snap

        class FullDisk(io.BytesIO):
            def write(self, data):
                raise OSError("disk full")
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / "staged.db"
            with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(staged, gzip.compress(b"data"), {})
            self.assertEqual(caught.exception.code, "stage_write_failed")
            with mock.patch.object(Path, "open", return_value=FullDisk()):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(staged, gzip.compress(b"data"), {})
            self.assertEqual(caught.exception.code, "stage_write_failed")
            with self.assertRaises(SnapshotError) as caught:
                snap._verify_staged(staged, b"not gzip", {})
            self.assertEqual(caught.exception.code, "gz_bad")
            with mock.patch.object(Path, "unlink", side_effect=OSError("sharing violation")):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(staged, b"not gzip", {})
            self.assertEqual(caught.exception.code, "gz_bad")

    def test_local_gzip_io_failures_are_coded(self) -> None:
        import io
        import zaxbygraph.snapshot as snap

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "snapshot.gz"
            with mock.patch.object(snap, "_stream_sha256", side_effect=OSError("read fault")):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(root / "staged.db", source, {})
            self.assertEqual(caught.exception.code, "stage_read_failed")
            with mock.patch.object(snap, "_stream_sha256", return_value=""), \
                    mock.patch.object(Path, "open", side_effect=OSError("open fault")):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(root / "staged.db", source, {})
            self.assertEqual(caught.exception.code, "stage_read_failed")
            class Unreadable(io.BytesIO):
                def read(self, size=-1): raise OSError("read fault")
            original = Path.open
            def open_path(path, *args, **kwargs):
                return Unreadable() if path == source else original(path, *args, **kwargs)
            with mock.patch.object(snap, "_stream_sha256", return_value=""), \
                    mock.patch.object(Path, "open", open_path):
                with self.assertRaises(SnapshotError) as caught:
                    snap._verify_staged(root / "staged.db", source, {})
            self.assertEqual(caught.exception.code, "stage_read_failed")

    def test_staged_writer_does_not_mask_prior_error(self) -> None:
        import io
        import zaxbygraph.snapshot as snap

        class CloseFault(io.BytesIO):
            def close(self): raise OSError("close fault")
        with mock.patch.object(Path, "open", return_value=CloseFault()):
            with self.assertRaises(SnapshotError) as caught:
                with snap._staged_writer(Path("unused")):
                    raise SnapshotError("original", "original failure")
        self.assertEqual(caught.exception.code, "original")
        with mock.patch.object(Path, "open", return_value=CloseFault()):
            with self.assertRaises(SnapshotError) as caught:
                with snap._staged_writer(Path("unused")):
                    pass
        self.assertEqual(caught.exception.code, "stage_write_failed")
    def test_pull_gzip_file_write_failure_is_coded(self) -> None:
        import hashlib
        import io
        import zaxbygraph.snapshot as snap

        blob = b"fixture"
        manifest = {"format": snap.MANIFEST_FORMAT, "repo": REPO,
                    "user_version": CURRENT_USER_VERSION, "watermark": "2027",
                    "db_sha256": "0" * 64, "gz_sha256": "0" * 64,
                    "corpus_sha256": "0" * 64,
                    "parts": [{"name": "p0", "bytes": len(blob),
                               "sha256": hashlib.sha256(blob).hexdigest()}]}
        encoded = json.dumps(manifest).encode()
        def git(argv, cwd, check=True):
            if argv[0] in ("init", "fetch"): output = b""
            elif argv[:2] == ["rev-parse", "FETCH_HEAD"]: output = b"commit"
            elif argv[:2] == ["cat-file", "-s"]:
                output = str(len(encoded) if argv[2].endswith(":manifest.json") else len(blob)).encode()
            elif argv[2].endswith(":manifest.json"): output = encoded
            else: output = blob
            return subprocess.CompletedProcess(argv, 0, output, b"")
        class FullDisk(io.BytesIO):
            def write(self, data): raise OSError("disk full")
        original = Path.open
        def open_path(path, *args, **kwargs):
            return FullDisk() if path.name == "snapshot.gz" else original(path, *args, **kwargs)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(snap, "_run_git", git), \
                mock.patch.object(Path, "open", open_path):
            with self.assertRaises(SnapshotError) as caught:
                snap._fetch_and_verify_parts(Path(directory), "ignored")
        self.assertEqual(caught.exception.code, "stage_write_failed")

    def test_pull_rejects_forged_manifest_limits_before_part_blobs(self) -> None:
        """All manifest intake limits fire before a snapshot part is read."""
        import zaxbygraph.snapshot as snap

        base = {
            "format": snap.MANIFEST_FORMAT, "repo": REPO,
            "user_version": CURRENT_USER_VERSION,
            "watermark": "2027-01-01T00:00:00Z",
            "db_sha256": "0" * 64, "gz_sha256": "0" * 64,
            "corpus_sha256": "0" * 64,
        }
        cases = {
            "invalid_db_bytes": [{"name": "p0", "sha256": "0" * 64, "bytes": 1}],
            "too_many_parts": [
                {"name": f"p{i}", "sha256": "0" * 64, "bytes": 0}
                for i in range(snap.PULL_MAX_PARTS + 1)
            ],
            "aggregate_too_large": [
                {"name": f"p{i}", "sha256": "0" * 64,
                 "bytes": snap.PART_MAX_BYTES}
                for i in range((snap.PULL_MAX_GZIP_BYTES // snap.PART_MAX_BYTES) + 1)
            ],
        }
        td = Path(tempfile.mkdtemp(prefix="forged_manifest_"))
        try:
            for name, parts in cases.items():
                manifest = {**base, "parts": parts}
                if name == "invalid_db_bytes":
                    manifest["db_bytes"] = -1
                case_tmp = td / name
                case_tmp.mkdir()
                calls = []
                encoded = json.dumps(manifest).encode()

                def fake_git(argv, cwd, check=True):
                    calls.append(tuple(argv))
                    if argv[0] in ("init", "fetch"):
                        return subprocess.CompletedProcess(argv, 0, b"", b"")
                    if argv[:2] == ["rev-parse", "FETCH_HEAD"]:
                        return subprocess.CompletedProcess(argv, 0, b"commit\n", b"")
                    if argv[:2] == ["cat-file", "-s"]:
                        return subprocess.CompletedProcess(argv, 0, f"{len(encoded)}\n".encode(), b"")
                    if argv[:2] == ["cat-file", "blob"] and argv[2].endswith(":manifest.json"):
                        return subprocess.CompletedProcess(argv, 0, encoded, b"")
                    self.fail(f"{name} fetched a part blob: {argv!r}")

                with self.subTest(name=name), mock.patch.object(snap, "_run_git", fake_git):
                    with self.assertRaises(SnapshotError) as caught:
                        snap._fetch_and_verify_parts(case_tmp, "ignored")
                    expected = "snapshot_too_large" if name == "aggregate_too_large" else "bad_manifest"
                    self.assertEqual(caught.exception.code, expected)
                    detail = {"invalid_db_bytes": "db_bytes", "too_many_parts": "more than",
                              "aggregate_too_large": "gzip stream"}[name]
                    self.assertIn(detail, str(caught.exception))
                self.assertFalse(any(
                    call[:2] == ("cat-file", "blob") and not call[2].endswith(":manifest.json")
                    for call in calls
                ))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_oversized_custom_manifest_refuses_even_with_valid_fallback(self) -> None:
        import zaxbygraph.snapshot as snap
        manifest = {"format": snap.MANIFEST_FORMAT, "repo": REPO,
                    "user_version": CURRENT_USER_VERSION,
                    "watermark": "2027-01-01T00:00:00Z", "db_sha256": "0" * 64,
                    "gz_sha256": "0" * 64, "corpus_sha256": "0" * 64, "parts": []}
        encoded = json.dumps(manifest).encode()
        ref = [""]
        calls = []
        def fake(argv, cwd, check=True):
            calls.append(tuple(argv))
            if argv[0] == "init": return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[0] == "fetch": ref[0] = argv[-1]; return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[:2] == ["rev-parse", "FETCH_HEAD"]: return subprocess.CompletedProcess(argv, 0, b"custom\n" if ref[0] == snap.SNAPSHOT_REF else b"fallback\n", b"")
            if argv[:2] == ["cat-file", "-s"]: return subprocess.CompletedProcess(argv, 0, (str(snap.PULL_MAX_MANIFEST_BYTES + 1) if argv[2].startswith("custom") else str(len(encoded))).encode(), b"")
            if argv[:2] == ["cat-file", "blob"]: return subprocess.CompletedProcess(argv, 0, encoded, b"")
            raise AssertionError(argv)
        td = Path(tempfile.mkdtemp(prefix="fallback_manifest_"))
        try:
            with mock.patch.object(snap, "_run_git", fake):
                with self.assertRaises(SnapshotError) as caught:
                    snap._fetch_and_verify_parts(td, "ignored")
            self.assertEqual(caught.exception.code, "bad_manifest")
            self.assertFalse(any(c[:2] == ("cat-file", "blob") and c[2].startswith("custom") for c in calls))
        finally: shutil.rmtree(td, ignore_errors=True)

    def test_oversized_fallback_manifest_refuses_even_with_valid_custom(self) -> None:
        """An unrankable ref must not let a potentially stale peer win."""
        import zaxbygraph.snapshot as snap

        manifest = {"format": snap.MANIFEST_FORMAT, "repo": REPO,
                    "user_version": CURRENT_USER_VERSION,
                    "watermark": "2027-01-01T00:00:00Z", "db_sha256": "0" * 64,
                    "gz_sha256": "0" * 64, "corpus_sha256": "0" * 64, "parts": []}
        encoded = json.dumps(manifest).encode()
        ref = [""]

        def fake(argv, cwd, check=True):
            if argv[0] == "init": return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[0] == "fetch": ref[0] = argv[-1]; return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[:2] == ["rev-parse", "FETCH_HEAD"]:
                return subprocess.CompletedProcess(argv, 0, b"custom\n" if ref[0] == snap.SNAPSHOT_REF else b"fallback\n", b"")
            if argv[:2] == ["cat-file", "-s"]:
                size = len(encoded) if argv[2].startswith("custom") else snap.PULL_MAX_MANIFEST_BYTES + 1
                return subprocess.CompletedProcess(argv, 0, str(size).encode(), b"")
            if argv[:2] == ["cat-file", "blob"]:
                return subprocess.CompletedProcess(argv, 0, encoded, b"")
            raise AssertionError(argv)

        td = Path(tempfile.mkdtemp(prefix="fallback_manifest_"))
        try:
            with mock.patch.object(snap, "_run_git", fake):
                with self.assertRaises(SnapshotError) as caught:
                    snap._fetch_and_verify_parts(td, "ignored")
            self.assertEqual(caught.exception.code, "bad_manifest")
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_pull_refuses_repo_mismatch(self) -> None:
        # PRR-C: a snapshot for repo A must never install into repo B's
        # store, even when the caller resolves B by cwd/--repo
        td = Path(tempfile.mkdtemp(prefix="repomis_"))
        try:
            db = _build_store(td)
            bare = _bare(td)
            publish(db, str(bare), publisher="t")
            dst = td / "dst"
            dst.mkdir()
            dest = dst / "history.db"
            before = dest.read_bytes() if dest.exists() else b""
            with self.assertRaises(SnapshotError) as ctx:
                pull(dest, str(bare), force=False, expected_repo="acme/other")
            self.assertEqual(ctx.exception.code, "repo_mismatch")
            self.assertEqual(dest.read_bytes() if dest.exists() else b"",
                             before)
        finally:
            shutil.rmtree(td, ignore_errors=True)



# ==== issue #91 publish ownership (collated trace 88-91) ====================
#
# Module-level checks appended for the 88-91 trace. `snapshot publish`'s
# single-repo oracle must decide which repos the store holds from every
# present repo-bearing table (compared canonically, lower(repo)) -- not from
# `sync_state` alone, which is a strict subset of what the whole-file
# artifact discloses. All three checks are RED at the trace's base commit
# and GREEN after the fix; the module-level `load_tests` hook below keeps
# the existing TestCase classes and adds these functions for unittest
# discovery (pytest collects the functions natively).

from zaxbygraph.snapshot import (  # noqa: E402
    _bind_destination,
    _check_destination_shape,
    _local_watermark,
)


def test_publish_refuses_foreign_corpus():
    """AC15 (#91): a publish source holding a valid sync_state row for the
    manifest repo plus foreign items rows (a corpus without its own
    sync_state row) is refused, and nothing is pushed. RED at base (the
    sync_state-only oracle sees one repo and publish succeeds); GREEN after
    the fix."""
    with tempfile.TemporaryDirectory(prefix="ac15_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        db = _build_store(td)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, raw_json)"
            " VALUES (90001, 'intruder/repo', 901, 'issue', 'foreign',"
            " 'open', '{}')")
        conn.commit()
        conn.close()
        bare = _bare(td)
        code = None
        try:
            publish(db, str(bare), publisher="t")
        except SnapshotError as exc:
            code = exc.code
        assert code is not None, \
            "publish must refuse a store with a foreign items corpus"
        assert code == "multi_repo_store", \
            f"the refusal names the foreign corpus, got {code!r}"
        assert _ls_remote(bare, SNAPSHOT_REF) is None, "nothing was pushed"


def test_publish_refuses_foreign_rows_with_valid_state():
    """AC16 (#91): a publish source with a valid sync_state row for the
    manifest repo plus a foreign row in any other repo-bearing table (here:
    labels) is refused, and nothing is pushed -- otherwise the manifest
    names one repo while the whole-file artifact transfers the other's row.
    RED at base (publish succeeds with the foreign row staged into the
    artifact); GREEN after the fix."""
    with tempfile.TemporaryDirectory(prefix="ac16_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        db = _build_store(td)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO labels(repo, number, name)"
            " VALUES ('intruder/repo', 201, 'foreign')")
        conn.commit()
        conn.close()
        bare = _bare(td)
        code = None
        try:
            publish(db, str(bare), publisher="t")
        except SnapshotError as exc:
            code = exc.code
        assert code is not None, \
            "publish must refuse foreign rows under a single-repo manifest"
        assert code == "multi_repo_store", \
            f"the refusal names the foreign corpus, got {code!r}"
        assert _ls_remote(bare, SNAPSHOT_REF) is None, "nothing was pushed"


def test_case_differences_do_not_conflict():
    """AC17 (#91, DISCRIMINATING per the trace): repos differing only by
    case compare canonically (lower(repo)) and do not false-refuse -- at
    the destination-shape guard, the destination bind, the local-watermark
    lookup, the real pull local_newer refusal, and publish's duplicate
    canonical state. RED at base (the exact != comparison refuses the
    direct-guard leg first); GREEN after the fix."""
    with tempfile.TemporaryDirectory(prefix="ac17_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        dest = td / "dest.db"
        conn = connect(dest)
        init_schema(conn)
        src = FakeGitHubSource()
        for n in range(201, 205):
            src.add_issue(issue(n, created_at="2027-06-01T00:00:00Z"))
        sync_repo(conn, src, REPO)
        conn.execute(
            "UPDATE sync_state SET repo = upper(repo) WHERE repo = ?", (REPO,))
        conn.execute(
            "UPDATE items SET repo = upper(repo) WHERE repo = ?", (REPO,))
        conn.commit()
        conn.close()
        code = None
        try:
            _check_destination_shape(dest, {"repo": REPO}, False)
        except SnapshotError as exc:
            code = exc.code
        assert code is None, \
            f"same slug in a different case must not be refused, got {code!r}"

    # The destination bind is canonical too: a manifest for the lowercase
    # slug binds a destination resolved with the uppercase spelling.
    bind_code = None
    try:
        _bind_destination({"repo": REPO}, REPO.upper(), None)
    except SnapshotError as exc:
        bind_code = exc.code
    assert bind_code is None, \
        f"bind must compare canonically, got {bind_code!r}"

    with tempfile.TemporaryDirectory(prefix="ac17wm_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        dest = td / "dest.db"
        conn = connect(dest)
        init_schema(conn)
        src = FakeGitHubSource()
        for n in range(201, 205):
            src.add_issue(issue(n, created_at="2027-06-01T00:00:00Z"))
        sync_repo(conn, src, REPO)
        # An uppercase state row carrying a NEWER watermark: the canonical
        # lookup must still find it (a case-blind miss reads "no local
        # corpus" and silently overwrites a newer local store).
        conn.execute(
            "UPDATE sync_state SET repo = upper(repo), issues_since = ?"
            " WHERE repo = ?", ("2027-01-01T00:00:00Z", REPO))
        conn.commit()
        conn.close()
        assert _local_watermark(dest, REPO) == "2027-01-01T00:00:00Z", \
            "the watermark lookup is canonical"

    # Real pull leg: a newer UPPERCASE local state must produce the
    # local_newer refusal, not a multi_repo refusal and not an install.
    with tempfile.TemporaryDirectory(prefix="ac17pull_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        src_db = _build_store(td / "src")
        bare = _bare(td / "src")
        publish(src_db, str(bare), publisher="t")
        dest = td / "dst" / "history.db"
        conn = connect(dest)
        init_schema(conn)
        src = FakeGitHubSource()
        for n in range(201, 205):
            src.add_issue(issue(n, created_at="2027-06-01T00:00:00Z"))
        sync_repo(conn, src, REPO)
        conn.execute(
            "UPDATE sync_state SET repo = upper(repo), issues_since = ?"
            " WHERE repo = ?", ("2099-01-01T00:00:00Z", REPO))
        conn.commit()
        conn.close()
        code = None
        try:
            pull(dest, str(bare), force=False)
        except SnapshotError as exc:
            code = exc.code
        assert code == "local_newer", \
            f"a canonically-newer local store refuses local_newer, got {code!r}"

    # Deterministic duplicate canonical state: an uppercase row plus a
    # lowercase row for the SAME slug are ONE repo -- publish succeeds with
    # the lowercase manifest spelling and the MIN of the two watermarks.
    with tempfile.TemporaryDirectory(prefix="ac17dup_",
                                     ignore_cleanup_errors=True) as tdn:
        td = Path(tdn)
        db = _build_store(td)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "UPDATE sync_state SET repo = upper(repo) WHERE repo = ?", (REPO,))
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since) VALUES (?, ?)",
            (REPO, "2020-01-01T00:00:00Z"))
        conn.commit()
        conn.close()
        bare = _bare(td)
        code = None
        manifest = None
        try:
            out = publish(db, str(bare), publisher="t")
            manifest = out["manifest"]
        except SnapshotError as exc:
            code = exc.code
        assert code is None, \
            f"duplicate canonical state is one repo, not a refusal ({code!r})"
        assert manifest is not None and manifest["repo"] == REPO, \
            "the manifest keeps the canonical (lowercase) spelling"
        assert manifest["watermark"] == "2020-01-01T00:00:00Z", \
            "the watermark is the MIN of the canonically-equal rows"
        assert _ls_remote(bare, SNAPSHOT_REF) is not None, \
            "the duplicate-canonical publish pushed"


_TRACE_8891_CHECKS = [
    test_publish_refuses_foreign_corpus,
    test_publish_refuses_foreign_rows_with_valid_state,
    test_case_differences_do_not_conflict,
]


def load_tests(loader, standard_tests, pattern):
    """Keep the existing TestCase classes and add the trace's module-level
    checks for unittest discovery (published argv parity with pytest)."""
    suite = unittest.TestSuite(standard_tests)
    for fn in _TRACE_8891_CHECKS:
        suite.addTest(unittest.FunctionTestCase(fn))
    return suite
