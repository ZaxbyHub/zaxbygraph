"""Bounded local IPC for foreground read sessions."""
from __future__ import annotations
import json
import math
import os
import re
import secrets
import socket
import stat
import struct
import tempfile
import time

CLIENT_TIMEOUT = 1.5
SERVER_TIMEOUT = 1.0
MAX_REQUEST = 65536
MAX_REPLY = 1048576
_SESSION = re.compile(r"[1-9][0-9]{0,9}-[0-9a-f]{32}\Z")

def remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError("IPC deadline")
    return value

def session_pid(session):
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("invalid session")
    pid = int(session.split("-")[0])
    if pid > 0xffffffff:
        raise ValueError("invalid pid")
    return pid

def encode(value, limit, deadline):
    """Serialize a bounded ASCII frame, measuring exact escapes near the cap."""
    if not isinstance(value, dict):
        raise ValueError("expected object")

    def upper_bound(obj, depth):
        remaining(deadline)
        if depth > 64:
            raise ValueError("too deep")
        if isinstance(obj, str):
            if len(obj) > limit:
                raise ValueError("too large")
            # Even a non-BMP character takes at most two six-byte escapes.
            return 2 + 12 * len(obj)
        if isinstance(obj, dict):
            size = 2
            for key, val in obj.items():
                if not isinstance(key, str):
                    raise ValueError("invalid key")
                size += upper_bound(key, depth + 1) + upper_bound(val, depth + 1) + 2
            return size  # braces, keys, colons and at most one comma per entry
        if isinstance(obj, (list, tuple)):
            return 2 + sum(1 + upper_bound(v, depth + 1) for v in obj)
        if obj is None or isinstance(obj, bool):
            return 5
        if isinstance(obj, int):
            return obj.bit_length() + 1  # decimal digits and optional minus
        if isinstance(obj, float):
            return 32  # longest finite double representation, including exponent
        raise ValueError("invalid object")

    def chunks(obj):
        if isinstance(obj, str):
            yield '"'
            for start in range(0, len(obj), 1024):
                yield json.dumps(obj[start:start + 1024], ensure_ascii=True)[1:-1]
            yield '"'
        elif isinstance(obj, dict):
            yield "{"
            for index, (key, val) in enumerate(obj.items()):
                if index:
                    yield ","
                yield from chunks(key)
                yield ":"
                yield from chunks(val)
            yield "}"
        elif isinstance(obj, (list, tuple)):
            yield "["
            for index, val in enumerate(obj):
                if index:
                    yield ","
                yield from chunks(val)
            yield "]"
        else:
            yield json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":"))

    try:
        # Ordinary pages fit by construction. Only ambiguous sizes need an
        # incremental count, so no oversized string or frame is built eagerly.
        if upper_bound(value, 0) > limit:
            size = 0
            for chunk in chunks(value):
                remaining(deadline)
                size += len(chunk)
                if size > limit:
                    raise ValueError("too large")
        remaining(deadline)
        payload = json.dumps(value, ensure_ascii=True, allow_nan=False,
                             separators=(",", ":")).encode("ascii")
        remaining(deadline)
        if len(payload) > limit:
            raise ValueError("too large")
        return payload
    except (TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid object") from exc

def decode(data):
    def bad(_):
        raise ValueError("nonfinite")
    try:
        value = json.loads(data.decode("utf8"), parse_constant=bad)
        def check(v, depth):
            if depth > 64:
                raise ValueError("too deep")
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError("nonfinite")
            if isinstance(v, dict):
                for x in v.values():
                    check(x, depth + 1)
            elif isinstance(v, list):
                for x in v:
                    check(x, depth + 1)
        if not isinstance(value, dict):
            raise ValueError("expected object")
        check(value, 0)
        return value
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc

def read_exact(stream, size, deadline):
    result = bytearray()
    while len(result) < size:
        remaining(deadline)
        part = stream.read(size-len(result), deadline)
        remaining(deadline)
        if not part:
            raise EOFError("short frame")
        result.extend(part)
    return bytes(result)

def write_all(stream, data, deadline):
    pos = 0
    while pos < len(data):
        remaining(deadline)
        n = stream.write(memoryview(data)[pos:], deadline)
        remaining(deadline)
        if n <= 0:
            raise EOFError("short write")
        pos += n

def receive(stream, limit, deadline):
    size = struct.unpack("!I", read_exact(stream, 4, deadline))[0]
    if size > limit:
        raise ValueError("frame too large")
    value = decode(read_exact(stream, size, deadline))
    remaining(deadline)
    return value

def send(stream, value, limit, deadline):
    payload = encode(value, limit, deadline)
    write_all(stream, struct.pack("!I", len(payload)), deadline)
    write_all(stream, payload, deadline)

class Connection:
    def __init__(self, stream, cleanup):
        self.stream, self.cleanup = stream, cleanup
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.cleanup()
    def receive(self, deadline):
        return receive(self.stream, MAX_REQUEST, deadline)
    def send(self, reply, deadline):
        send(self.stream, reply, MAX_REPLY, deadline)
        if read_exact(self.stream, 1, deadline) != b"\x06":
            raise ValueError("invalid acknowledgement")

class SocketStream:
    def __init__(self, sock):
        self.sock = sock
    def read(self, size, deadline):
        self.sock.settimeout(remaining(deadline))
        return self.sock.recv(size)
    def write(self, data, deadline):
        self.sock.settimeout(remaining(deadline))
        return self.sock.send(data)

def socket_path(session):
    session_pid(session)
    directory = os.path.join(tempfile.gettempdir(), "zg-" + session)
    path = os.path.join(directory, "s")
    if len(os.fsencode(path)) > 103:
        raise ValueError("socket path too long")
    return directory, path

def check_socket(session):
    directory, path = socket_path(session)
    folder, node = os.lstat(directory), os.lstat(path)
    if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.geteuid()
        or stat.S_IMODE(folder.st_mode) != 0o700
        or not stat.S_ISSOCK(node.st_mode) or node.st_uid != os.geteuid()):
        raise ValueError("unsafe endpoint")
    return path

class SocketListener:
    def __init__(self):
        self.session = f"{os.getpid()}-{secrets.token_hex(16)}"
        self.directory, self.path = socket_path(self.session)
        self.sock = None
        self.dir_id = self.node_id = None
    def __enter__(self):
        os.mkdir(self.directory, 0o700)
        try:
            d = os.lstat(self.directory)
            self.dir_id = (d.st_dev, d.st_ino)
            if d.st_uid != os.geteuid() or stat.S_IMODE(d.st_mode) != 0o700:
                raise ValueError("unsafe directory")
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(self.path)
            n = os.lstat(self.path)
            self.node_id = (n.st_dev, n.st_ino)
            self.sock.listen(1)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise
    def __exit__(self, *args):
        if self.sock:
            self.sock.close()
            self.sock = None
        try:
            d = os.lstat(self.directory)
            if (d.st_dev, d.st_ino) != self.dir_id:
                return
            try:
                n = os.lstat(self.path)
                if (n.st_dev, n.st_ino) == self.node_id and stat.S_ISSOCK(n.st_mode):
                    os.unlink(self.path)
            except FileNotFoundError:
                pass
            os.rmdir(self.directory)
        except FileNotFoundError:
            pass
    def accept(self, deadline):
        self.sock.settimeout(remaining(deadline))
        peer, _ = self.sock.accept()
        return Connection(SocketStream(peer), peer.close)

def listener():
    if os.name == "nt":
        from . import warm_pipe_windows
        return warm_pipe_windows.Listener()
    return SocketListener()

def exchange(session, request):
    deadline = time.monotonic() + CLIENT_TIMEOUT
    try:
        pid = session_pid(session)
        if os.name == "nt":
            from . import warm_pipe_windows
            stream, cleanup = warm_pipe_windows.connect(session, pid, deadline)
        else:
            path = check_socket(session)
            peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                peer.settimeout(remaining(deadline))
                peer.connect(path)
                check_socket(session)
            except BaseException:
                peer.close()
                raise
            stream, cleanup = SocketStream(peer), peer.close
        try:
            send(stream, request, MAX_REQUEST, deadline)
            reply = receive(stream, MAX_REPLY, deadline)
            write_all(stream, b"\x06", deadline)
            return reply
        finally:
            cleanup()
    except (OSError, ValueError, EOFError, TypeError, RecursionError, OverflowError):
        return None

def close_session(session):
    nonce = secrets.token_hex(16)
    return exchange(session, {"op": "close", "nonce": nonce}) == {"closed": True, "nonce": nonce}
