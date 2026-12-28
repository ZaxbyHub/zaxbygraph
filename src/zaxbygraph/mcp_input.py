"""Session-local interruption for a failed MCP response on a stdio pipe."""

from __future__ import annotations

import io
import os
import stat
import threading
from contextlib import ExitStack, contextmanager


class _PipeReader(io.RawIOBase):
    """Wait below the text decoder, including between pieces of one frame."""

    def __init__(self, fd, selector):
        self.fd = fd
        self.selector = selector

    def readable(self):
        return True

    def readinto(self, buffer):
        events = self.selector.select()
        if any(key.fd != self.fd for key, _ in events):
            return 0  # stop wins even if another frame arrived at the same time
        data = os.read(self.fd, len(buffer))
        buffer[:len(data)] = data
        return len(data)


@contextmanager
def _posix_pipe(stream, fd):
    import selectors

    # Selecting before TextIOWrapper.readline() would miss buffered frames
    # and could still block indefinitely on a partial line. Own the buffering
    # from the first frame. The raw adapter borrows the caller's descriptor.
    with ExitStack() as stack:
        wake, signal = os.pipe()
        stack.callback(os.close, wake)
        stack.callback(os.close, signal)
        selector = stack.enter_context(selectors.DefaultSelector())
        selector.register(fd, selectors.EVENT_READ)
        selector.register(wake, selectors.EVENT_READ)
        raw = _PipeReader(fd, selector)
        reader = stack.enter_context(io.TextIOWrapper(
            io.BufferedReader(raw), encoding=stream.encoding, errors=stream.errors,
        ))
        yield reader, lambda: os.write(signal, b"!")


class _WindowsPipe:
    """Cancel only an armed synchronous read by this session's serving thread."""

    def __init__(self, stream, cancel):
        self.stream = stream
        self.cancel = cancel
        self.condition = threading.Condition()
        self.reading = False
        self.stopped = False

    def readline(self):
        with self.condition:
            if self.stopped:
                return ""
            self.reading = True
        try:
            return self.stream.readline()
        except OSError:
            if self.stopped:
                return ""  # let the caller report the original write failure
            raise
        finally:
            with self.condition:
                self.reading = False
                self.condition.notify_all()

    def interrupt_read(self):
        with self.condition:
            self.stopped = True
            while self.reading:
                # Failure may arrive after arming but before ReadFile. Retry
                # only during shutdown and never target a subsequent operation.
                self.cancel()
                self.condition.wait(0.01)


@contextmanager
def _windows_pipe(stream):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    kernel.CancelSynchronousIo.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    # CancelSynchronousIo requires THREAD_TERMINATE. The handle belongs to
    # this process's reader and stays valid until its claim worker has joined.
    handle = kernel.OpenThread(0x0001, False, threading.get_native_id())
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    def cancel():
        if not kernel.CancelSynchronousIo(handle):
            error = ctypes.get_last_error()
            if error != 1168:  # ERROR_NOT_FOUND, read not yet pending
                raise ctypes.WinError(error)

    try:
        reader = _WindowsPipe(stream, cancel)
        yield reader, reader.interrupt_read
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def session_input(stream):
    """Serve fresh stdio pipes, regular files and caller-provided text streams.

    A custom blocking stream can supply interrupt_read() to wake its own
    readline. There is no general cancellation operation on TextIOBase.
    """
    interrupt = getattr(stream, "interrupt_read", None)
    if interrupt is None and isinstance(stream, io.TextIOWrapper):
        try:
            fd = stream.fileno()
        except io.UnsupportedOperation:
            pass
        else:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                adapter = _windows_pipe(stream) if os.name == "nt" else _posix_pipe(stream, fd)
                with adapter as pair:
                    yield pair
                return
    yield stream, interrupt
