"""Bounded forward-progress controls for foreground read transports."""
import ctypes
import importlib.util
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from zaxbygraph import warm_ipc as ipc


def _stubbed_pipe():
    # Load a private module without touching a live Windows handle or
    # installing a fake backend in the package imported by other tests.
    path = Path(ipc.__file__).with_name("warm_pipe_windows.py")
    spec = importlib.util.spec_from_file_location("zaxbygraph._pipe_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch.object(ctypes, "WinDLL", create=True, return_value=Mock()):
        spec.loader.exec_module(module)
    return module


class PipeProgressTests(unittest.TestCase):
    def test_write_respects_pipe_quota_and_retries_short_writes(self):
        pipe = _stubbed_pipe()
        payload = bytes(range(256)) * 1024
        observed = bytearray()
        attempts = []

        def write(handle, buf, size, out_count, overlapped):
            # A positive return with zero bytes cannot be reported as
            # progress. Exercise both a full pipe and a partial write.
            self.assertLessEqual(size, 4096, "request exceeds the pipe buffer")
            attempts.append(size)
            self.assertLess(len(attempts), 500)
            count = 0 if len(attempts) % 4 == 1 else min(2003, size)
            ctypes.cast(out_count, ctypes.POINTER(pipe.D))[0] = count
            observed.extend(buf.raw[:count])
            return True

        pipe.write_file = write
        pipe.pause = Mock()
        deadline = time.monotonic() + 4
        ipc.write_all(pipe.Stream(1), payload, deadline)
        self.assertEqual(observed, payload)
        self.assertTrue(pipe.pause.called)
        self.assertTrue(all(c.args == (deadline,) for c in pipe.pause.call_args_list))

    def test_large_reply_and_ack_share_the_production_deadline(self):
        request = {"op": "read", "number": 17}
        reply = {"body": "x" * (256 * 1024)}
        errors = []
        with ipc.listener() as endpoint:
            def serve():
                try:
                    with endpoint.accept(time.monotonic() + 4) as peer:
                        deadline = time.monotonic() + ipc.SERVER_TIMEOUT
                        self.assertEqual(peer.receive(deadline), request)
                        peer.send(reply, deadline)
                except Exception as exc:
                    errors.append(repr(exc))

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                received = ipc.exchange(endpoint.session, request)
            finally:
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertIsNotNone(received)
            self.assertEqual(received, reply)
