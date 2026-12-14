"""Timeout errors keep the store identity and leave a contending writer alone."""
import errno
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.cli import main
from zaxbygraph.db import connect
from zaxbygraph.sync import SyncLock, _lock_range, acquire_sync_lock, lock_path_for, read_lock_observer


class WaitStoreIdentityTests(TempDBTest):
    def test_inferred_stale_store_is_identified_on_busy_read(self):
        self.src.add_issue(issue(1))
        self.sync()
        self.conn.execute(
            "UPDATE sync_state SET full_sync_pending = 1, "
            "last_incr_sync_at = '2000-01-01T00:00:00Z', "
            "last_full_sync_at = '2000-01-01T00:00:00Z' WHERE repo = ?", (REPO,)
        )
        self.conn.commit()
        before = tuple(self.conn.execute("SELECT * FROM sync_state").fetchone())
        owner = acquire_sync_lock(self.db_path)
        self.assertIsNotNone(owner)
        try:
            lock_payload = read_lock_observer(self.db_path)
            out = io.StringIO()
            with patch("zaxbygraph.cli.remote_info", return_value=("github.com", REPO)), \
                    patch("zaxbygraph.cli.resolve_db", return_value=(self.db_path, [])), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = main([
                    "status", "--max-age", "0", "--wait-timeout", "0", "--format", "json",
                ])
            self.assertEqual(code, 1)
            answer = json.loads(out.getvalue())
            self.assertEqual(answer["repo"], REPO)
            self.assertEqual(answer["db"], str(self.db_path))
            self.assertEqual(answer["error"]["code"], "sync_busy")
            self.assertFalse(answer["freshness"]["complete"])
            self.assertEqual(read_lock_observer(self.db_path), lock_payload)
            self.assertEqual(tuple(self.conn.execute("SELECT * FROM sync_state").fetchone()), before)
        finally:
            owner.release_owned()

    def test_timeout_requires_an_explicit_wait_contract(self):
        for command in ("status", "sync"):
            with self.subTest(command=command):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = main([
                        command, "--repo", REPO, "--db", str(self.db_path),
                        "--wait-timeout", "1", "--format", "json",
                    ])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out.getvalue())["error"]["code"], "bad_request")

    def test_contention_before_payload_is_busy(self):
        with patch(
            "zaxbygraph.sync._lock_range",
            side_effect=BlockingIOError(errno.EAGAIN, "range held"),
        ), patch("zaxbygraph.sync._observe_lock_file", return_value=None):
            self.assertIsNone(acquire_sync_lock(self.db_path, wait=True, timeout_s=0))

    def test_storage_error_without_holder_is_still_an_error(self):
        with patch(
            "zaxbygraph.sync._lock_range",
            side_effect=OSError(errno.EIO, "storage fault"),
        ), patch("zaxbygraph.sync._observe_lock_file", return_value=None):
            with self.assertRaisesRegex(OSError, "storage fault"):
                acquire_sync_lock(self.db_path, wait=True, timeout_s=0)

    def test_no_wait_join_does_not_mask_invalid_existing_store(self):
        from zaxbygraph.db import CURRENT_USER_VERSION

        self.conn.execute(f"PRAGMA user_version = {CURRENT_USER_VERSION + 1}")
        self.conn.commit()
        corrupt = self.db_path.parent / "corrupt.db"
        corrupt.write_bytes(b"not a sqlite file")
        for db_path, expected in ((self.db_path, 2), (corrupt, 1)):
            with self.subTest(db_path=db_path):
                owner = acquire_sync_lock(db_path)
                self.assertIsNotNone(owner)
                try:
                    out = io.StringIO()
                    with redirect_stdout(out), redirect_stderr(io.StringIO()):
                        code = main(["sync", "--repo", REPO, "--db", str(db_path),
                                     "--format", "json"])
                    self.assertEqual(code, expected)
                    self.assertFalse(json.loads(out.getvalue())["ok"])
                finally:
                    owner.release_owned()
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         CURRENT_USER_VERSION + 1)
        self.assertEqual(corrupt.read_bytes(), b"not a sqlite file")

    def test_explicit_zero_wait_sees_a_real_owner_before_its_payload(self):
        path = lock_path_for(self.db_path)
        fd = os.open(path, os.O_CREAT | os.O_RDWR)
        try:
            _lock_range(fd)
            self.assertIsNone(read_lock_observer(self.db_path))
            self.assertIsNone(acquire_sync_lock(self.db_path, wait=True, timeout_s=0))
            self.assertIsNone(read_lock_observer(self.db_path))
        finally:
            os.close(fd)

    def test_sync_releases_ownership_after_pre_sync_exception(self):
        for target, extra in (("_note_open", []), ("default_jsonl_dir", ["--jsonl"])):
            with self.subTest(target=target):
                acquired = []
                released = []
                connections = []
                release_owned = SyncLock.release_owned

                def remember(*args, **kwargs):
                    lock = acquire_sync_lock(*args, **kwargs)
                    if lock is not None:
                        acquired.append(lock)
                    return lock

                def track_connection(path):
                    result = connect(path)
                    connections.append(result)
                    return result

                def release(lock):
                    released.append(lock)
                    release_owned(lock)

                try:
                    with (
                        patch("zaxbygraph.cli.acquire_sync_lock", side_effect=remember),
                        patch.object(SyncLock, "release_owned", release),
                        patch("zaxbygraph.cli.connect", side_effect=track_connection),
                        patch("zaxbygraph.cli." + target, side_effect=OSError("injected setup failure")),
                        redirect_stdout(io.StringIO()),
                        redirect_stderr(io.StringIO()),
                    ):
                        code = main(["sync", "--repo", REPO, "--db", str(self.db_path),
                                     "--format", "json", *extra])
                    self.assertNotEqual(code, 0)
                    self.assertEqual(len(acquired), 1)
                    replacement = remember(self.db_path)
                    self.assertIsNotNone(replacement, "failed sync kept the lock")
                finally:
                    for connection in connections:
                        connection.close()
                    for lock in acquired:
                        if lock not in released:
                            release_owned(lock)

    def test_lock_descriptor_closes_when_owner_setup_fails(self):
        for target in ("_read_payload_locked", "_write_payload_locked"):
            with self.subTest(target=target):
                opened = []
                real_open = os.open
                replacement = None

                def capture_open(*args, **kwargs):
                    fd = real_open(*args, **kwargs)
                    opened.append(fd)
                    return fd

                try:
                    with (
                        patch("zaxbygraph.sync.os.open", side_effect=capture_open),
                        patch("zaxbygraph.sync." + target, side_effect=OSError("injected lock setup fault")),
                        self.assertRaisesRegex(OSError, "injected lock setup fault"),
                    ):
                        acquire_sync_lock(self.db_path)
                    replacement = acquire_sync_lock(self.db_path)
                    if replacement is None:
                        self.fail("failed lock setup kept its descriptor and ownership")
                finally:
                    if replacement is not None:
                        replacement.release_owned()
                    for fd in opened if replacement is None else ():
                        try:
                            os.close(fd)
                        except OSError as exc:
                            if exc.errno != errno.EBADF:
                                raise
