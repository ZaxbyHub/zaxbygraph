"""Framing and endpoint lifecycle tests for warm IPC."""
import json
import os
import struct
import threading
import time
import unittest
from zaxbygraph import warm_ipc as ipc

class Partial:
    def __init__(self, incoming=b"", step=2):
        self.incoming = bytearray(incoming)
        self.output = bytearray()
        self.step = step
    def read(self, size, deadline):
        n = min(size, self.step, len(self.incoming))
        data = bytes(self.incoming[:n])
        del self.incoming[:n]
        return data
    def write(self, data, deadline):
        n = min(len(data), self.step)
        self.output.extend(data[:n])
        return n

class TransportTests(unittest.TestCase):
    def deadline(self):
        return time.monotonic() + 1


    def test_valid_close_stops_when_reply_ack_times_out(self):
        from zaxbygraph.warm_read import Reader
        from pathlib import Path

        class MissingAcknowledgement(Partial):
            def read(self, size, deadline):
                if not self.incoming:
                    raise TimeoutError("reply acknowledgement timed out")
                return super().read(size, deadline)

        nonce = "a" * 32
        request = json.dumps({"op": "close", "nonce": nonce}).encode()
        stream = MissingAcknowledgement(struct.pack("!I", len(request)) + request)
        reader = Reader(Path(__file__), "owner/repo")
        reader.cache = object()
        self.assertTrue(reader.serve_one(ipc.Connection(stream, lambda: None), self.deadline()))
        self.assertEqual(
            ipc.receive(Partial(stream.output), ipc.MAX_REPLY, self.deadline()),
            {"closed": True, "nonce": nonce},
        )
        self.assertIsNone(reader.cache)

    def test_valid_close_stops_when_reply_ack_eof(self):
        from zaxbygraph.warm_read import Reader
        from pathlib import Path

        nonce = "a" * 32
        request = json.dumps({"op": "close", "nonce": nonce}).encode()
        stream = Partial(struct.pack("!I", len(request)) + request)
        reader = Reader(Path(__file__), "owner/repo")
        reader.cache = object()
        self.assertTrue(reader.serve_one(ipc.Connection(stream, lambda: None), self.deadline()))
        self.assertIsNone(reader.cache)

    def test_encode_preflight_counts_escaped_keys_and_values(self):
        value = {"\\\n" * 600: ["é" * 1200, "end"]}
        expected = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        self.assertEqual(ipc.encode(value, len(expected), self.deadline()), expected)
        with self.assertRaises(ValueError):
            ipc.encode(value, len(expected) - 1, self.deadline())
        with self.assertRaises(ValueError):
            ipc.decode(b'{"n":1e9999}')

    def test_page_encoding_matches_json_and_refuses_oversized_frames(self):
        row = {"title": 'quote"\n\x00🌳', "labels": [], "page": (0, -1, None, True),
               "score": -1.7976931348623157e308}
        page = {"data": [row] * 20}
        expected = json.dumps(page, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")).encode("ascii")
        for limit in (ipc.MAX_REPLY, len(expected)):
            self.assertEqual(ipc.encode(page, limit, self.deadline()), expected)
        with self.assertRaises(ValueError):
            ipc.encode(page, len(expected) - 1, self.deadline())
        with self.assertRaises(TimeoutError):
            ipc.encode(page, ipc.MAX_REPLY, time.monotonic() - 1)
        with self.assertRaises(ValueError):
            ipc.encode({1: "invalid"}, ipc.MAX_REPLY, self.deadline())

    def test_escaped_overflow_never_serializes_the_full_frame(self):
        from unittest.mock import patch
        data = {"long": "🌳" * 15000}
        original = json.dumps

        def observed(value, **kwargs):
            self.assertIsNot(value, data)
            if isinstance(value, str):
                self.assertLessEqual(len(value), 1024)
            return original(value, **kwargs)

        with patch.object(ipc.json, "dumps", observed), self.assertRaises(ValueError):
            ipc.encode(data, ipc.MAX_REQUEST, self.deadline())

    def test_partial_frame_read_and_write(self):
        stream = Partial(step=1)
        ipc.send(stream, {"text": "hello"}, 100, self.deadline())
        received = Partial(bytes(stream.output), step=1)
        self.assertEqual(ipc.receive(received, 100, self.deadline()), {"text": "hello"})

    def test_reject_bad_frames(self):
        for data in (struct.pack("!I", 101), struct.pack("!I", 3) + b"[] ",
                     struct.pack("!I", 4) + b"nope",
                     struct.pack("!I", 20) + b"{}"):
            with self.subTest(data=data), self.assertRaises((ValueError, EOFError)):
                ipc.receive(Partial(data), 100, self.deadline())
        with self.assertRaises(ValueError):
            ipc.encode({"x": float("nan")}, 100, self.deadline())
        with self.assertRaises(ValueError):
            ipc.encode({"x": "a" * 200}, 100, self.deadline())

    def test_real_listener_and_close_ack(self):
        with ipc.listener() as endpoint:
            errors = []
            def serve():
                try:
                    with endpoint.accept(time.monotonic() + 4) as conn:
                        req = conn.receive(time.monotonic() + 2)
                        conn.send({"closed": True, "nonce": req["nonce"]}, time.monotonic() + 2)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=serve)
            thread.start()
            try:
                self.assertTrue(ipc.close_session(endpoint.session))
            finally:
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            session = endpoint.session
        self.assertIsNone(ipc.exchange(session, {}))
        if os.name != "nt":
            self.assertFalse(os.path.exists(ipc.socket_path(session)[0]))

    def test_bad_session_and_ack(self):
        for value in ("", "../x", "1-" + "x" * 32, "0-" + "a" * 32):
            self.assertIsNone(ipc.exchange(value, {}))
        class Wrong:
            def write(self, data, deadline):
                return len(data)
            def read(self, n, deadline):
                return b"x"
        with self.assertRaises(ValueError):
            ipc.Connection(Wrong(), lambda: None).send({}, self.deadline())

    def test_deadline_is_absolute_during_trickle(self):
        class Trickle:
            def read(self, size, deadline):
                time.sleep(0.03)
                return b"x"
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            ipc.read_exact(Trickle(), 100, start + 0.08)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_writer_waits_for_reader_and_stalls(self):
        with ipc.listener() as endpoint:
            failures = []
            def server():
                try:
                    with endpoint.accept(time.monotonic() + 4) as conn:
                        ipc.write_all(conn.stream, b"x" * (1024 * 1024),
                                      time.monotonic() + 0.3)
                        failures.append("write did not stall")
                except TimeoutError:
                    pass
                except Exception as exc:
                    failures.append(repr(exc))
            thread = threading.Thread(target=server)
            thread.start()
            if os.name == "nt":
                from zaxbygraph import warm_pipe_windows
                stream, cleanup = warm_pipe_windows.connect(
                    endpoint.session, os.getpid(), time.monotonic() + 3)
            else:
                import socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(ipc.check_socket(endpoint.session))
                stream, cleanup = ipc.SocketStream(sock), sock.close
            try:
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
            finally:
                cleanup()

    def test_full_write_with_small_buffers(self):
        payload = bytes(range(256)) * 1024
        errors = []
        written = 0
        with ipc.listener() as endpoint:
            def server():
                nonlocal written
                try:
                    with endpoint.accept(time.monotonic() + 5) as conn:
                        write = conn.stream.write
                        def tracked_write(data, deadline):
                            nonlocal written
                            count = write(data, deadline)
                            written += count
                            return count
                        conn.stream.write = tracked_write
                        ipc.write_all(conn.stream, payload, time.monotonic() + 4)
                        ipc.read_exact(conn.stream, 1, time.monotonic() + 4)
                except Exception as exc:
                    errors.append(repr(exc))
            thread = threading.Thread(target=server)
            thread.start()
            if os.name == "nt":
                from zaxbygraph import warm_pipe_windows
                stream, cleanup = warm_pipe_windows.connect(endpoint.session, os.getpid(), time.monotonic() + 3)
            else:
                import socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                sock.connect(ipc.check_socket(endpoint.session))
                stream, cleanup = ipc.SocketStream(sock), sock.close
            failure = None
            try:
                data = ipc.read_exact(stream, len(payload), time.monotonic() + 4)
                self.assertEqual(data, payload)
                ipc.write_all(stream, b"x", time.monotonic() + 2)
            except (OSError, EOFError) as exc:
                failure = exc
            finally:
                cleanup()
                thread.join(5)
            if failure is not None:
                failure.add_note(f"{written} bytes written, server errors: {errors!r}")
                raise failure
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])


    def test_windows_pipe_dacl_matches_current_user_descriptor(self):
        if os.name != "nt":
            return
        import ctypes as c
        from ctypes import wintypes as w
        from zaxbygraph import warm_pipe_windows as p
        get_security = p.proto(p.a, "GetSecurityInfo", w.DWORD, p.H, w.DWORD, w.DWORD,
                               p.P, p.P, c.POINTER(p.P), p.P, c.POINTER(p.P))
        get_dacl = p.proto(p.a, "GetSecurityDescriptorDacl", w.BOOL, p.P,
                           c.POINTER(w.BOOL), c.POINTER(p.P), c.POINTER(w.BOOL))
        get_info = p.proto(p.a, "GetAclInformation", w.BOOL, p.P, p.P, w.DWORD, w.DWORD)
        get_ace = p.proto(p.a, "GetAce", w.BOOL, p.P, w.DWORD, c.POINTER(p.P))
        class Info(c.Structure):
            _fields_ = [("count", w.DWORD), ("used", w.DWORD), ("free", w.DWORD)]
        def sole_ace(acl):
            info = Info()
            self.assertTrue(get_info(acl, c.byref(info), c.sizeof(info), 2))
            self.assertEqual(info.count, 1)
            ace = p.P()
            self.assertTrue(get_ace(acl, 0, c.byref(ace)))
            header = c.string_at(ace, 4)
            size = int.from_bytes(header[2:4], "little")
            self.assertGreaterEqual(size, 12)
            self.assertLessEqual(size, 1024)
            return c.string_at(ace, size)
        with ipc.listener() as endpoint:
            actual_sd, actual_acl = p.P(), p.P()
            expected_sd = p.descriptor()
            try:
                self.assertEqual(get_security(endpoint.handle, 1, 4, None, None,
                                              c.byref(actual_acl), None, c.byref(actual_sd)), 0)
                expected_acl, present, defaulted = p.P(), w.BOOL(), w.BOOL()
                self.assertTrue(get_dacl(expected_sd, c.byref(present),
                                         c.byref(expected_acl), c.byref(defaulted)))
                self.assertTrue(present.value)
                actual, expected = sole_ace(actual_acl), sole_ace(expected_acl)
                self.assertEqual(actual[:2], expected[:2])
                self.assertEqual(actual[8:], expected[8:])
                self.assertEqual(int.from_bytes(actual[4:8], "little") & 0x001f01ff, 0x001f01ff)
            finally:
                if actual_sd:
                    p.local_free(actual_sd)
                p.local_free(expected_sd)

    def test_endpoint_ownership_and_first_instance(self):
        with ipc.listener() as endpoint:
            if os.name == "nt":
                from zaxbygraph import warm_pipe_windows as pipe
                duplicate = pipe.create_pipe(pipe.path(endpoint.session), 3 | 0x80000,
                                             1 | 8, 1, 4096, 4096, 0, None)
                if duplicate != pipe.INVALID:
                    pipe.close(duplicate)
                    self.fail("duplicate first instance was created")
                with self.assertRaises(ValueError):
                    pipe.connect(endpoint.session, os.getpid() + 1, time.monotonic() + 1)
            else:
                directory, path = ipc.socket_path(endpoint.session)
                os.chmod(directory, 0o755)
                try:
                    with self.assertRaises(ValueError):
                        ipc.check_socket(endpoint.session)
                finally:
                    os.chmod(directory, 0o700)
                self.assertEqual(ipc.check_socket(endpoint.session), path)

    def test_disconnect_before_ack_and_next_client(self):
        errors = []
        with ipc.listener() as endpoint:
            def server():
                try:
                    try:
                        with endpoint.accept(time.monotonic() + 5) as conn:
                            conn.receive(time.monotonic() + 2)
                            conn.send({"ok": True}, time.monotonic() + 0.3)
                        errors.append("missing acknowledgement accepted")
                    except (OSError, EOFError, ValueError):
                        pass
                    with endpoint.accept(time.monotonic() + 5) as conn:
                        conn.receive(time.monotonic() + 2)
                        conn.send({"ok": True}, time.monotonic() + 2)
                except Exception as exc:
                    errors.append(repr(exc))
            thread = threading.Thread(target=server)
            thread.start()
            if os.name == "nt":
                from zaxbygraph import warm_pipe_windows as pipe
                stream, cleanup = pipe.connect(endpoint.session, os.getpid(), time.monotonic() + 3)
            else:
                import socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(ipc.check_socket(endpoint.session))
                stream, cleanup = ipc.SocketStream(sock), sock.close
            try:
                ipc.send(stream, {}, ipc.MAX_REQUEST, time.monotonic() + 2)
                self.assertEqual(ipc.receive(stream, ipc.MAX_REPLY, time.monotonic() + 2), {"ok": True})
            finally:
                cleanup()
            try:
                # The first connection must time out or disconnect before a new one is accepted.
                time.sleep(0.4)
                self.assertEqual(ipc.exchange(endpoint.session, {}), {"ok": True})
            finally:
                thread.join(6)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
