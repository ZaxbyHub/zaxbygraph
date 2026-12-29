"""Windows named-pipe backend for warm_ipc."""
import ctypes as c
from ctypes import wintypes as w
import os
import secrets
import time
from . import warm_ipc as ipc

k = c.WinDLL("kernel32", use_last_error=True)
a = c.WinDLL("advapi32", use_last_error=True)
H = w.HANDLE
D = w.DWORD
P = c.c_void_p
INVALID = c.c_void_p(-1).value
_PIPE_BUFFER = 4096

def proto(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = result, args
    return f

create_pipe = proto(k, "CreateNamedPipeW", H, w.LPCWSTR, D, D, D, D, D, D, P)
create_file = proto(k, "CreateFileW", H, w.LPCWSTR, D, D, P, D, D, H)
close = proto(k, "CloseHandle", w.BOOL, H)
disconnect = proto(k, "DisconnectNamedPipe", w.BOOL, H)
connect_pipe = proto(k, "ConnectNamedPipe", w.BOOL, H, P)
read_file = proto(k, "ReadFile", w.BOOL, H, P, D, c.POINTER(D), P)
write_file = proto(k, "WriteFile", w.BOOL, H, P, D, c.POINTER(D), P)
set_state = proto(k, "SetNamedPipeHandleState", w.BOOL, H, c.POINTER(D), P, P)
server_pid = proto(k, "GetNamedPipeServerProcessId", w.BOOL, H, c.POINTER(D))
local_free = proto(k, "LocalFree", P, P)
current_process = proto(k, "GetCurrentProcess", H)
open_token = proto(a, "OpenProcessToken", w.BOOL, H, D, c.POINTER(H))
token_info = proto(a, "GetTokenInformation", w.BOOL, H, D, P, D, c.POINTER(D))
sid_string = proto(a, "ConvertSidToStringSidW", w.BOOL, P, c.POINTER(P))
sddl = proto(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, w.LPCWSTR, D, c.POINTER(P), P)

class SecurityAttributes(c.Structure):
    _fields_ = [("length", D), ("descriptor", P), ("inherit", w.BOOL)]

def error():
    return c.WinError(c.get_last_error())

def descriptor():
    token = H()
    if not open_token(current_process(), 8, c.byref(token)):
        raise error()
    string = P()
    try:
        needed = D()
        token_info(token, 1, None, 0, c.byref(needed))
        if not needed.value or needed.value > 65536:
            raise error()
        buf = c.create_string_buffer(needed.value)
        if not token_info(token, 1, buf, needed, c.byref(needed)):
            raise error()
        sid = c.cast(buf, c.POINTER(P))[0]
        if not sid_string(sid, c.byref(string)):
            raise error()
        sid_text = c.wstring_at(string)
        result = P()
        if not sddl("D:P(A;;GA;;;" + sid_text + ")", 1, c.byref(result), None):
            raise error()
        return result
    finally:
        if string:
            local_free(string)
        close(token)

def path(session):
    ipc.session_pid(session)
    return r"\\.\pipe\zaxbygraph-" + session

def pause(deadline):
    time.sleep(min(0.002, ipc.remaining(deadline)))

class Stream:
    def __init__(self, handle):
        self.handle = handle
    def read(self, size, deadline):
        while True:
            ipc.remaining(deadline)
            buf = c.create_string_buffer(min(size, 65536))
            count = D()
            if read_file(self.handle, buf, len(buf), c.byref(count), None):
                if count.value:
                    return buf.raw[:count.value]
                pause(deadline)
                continue
            err = c.get_last_error()
            if err in (232, 233, 109):
                if err == 232:
                    pause(deadline)
                    continue
                return b""
            raise c.WinError(err)
    def write(self, data, deadline):
        while True:
            ipc.remaining(deadline)
            # A nonblocking write may make no progress when it cannot fit.
            # Request at most one pipe buffer, then let write_all advance
            # by the actual count under the original absolute deadline.
            chunk = bytes(data[:_PIPE_BUFFER])
            buf = c.create_string_buffer(chunk)
            count = D()
            if write_file(self.handle, buf, len(chunk), c.byref(count), None):
                if count.value:
                    return count.value
                pause(deadline)
                continue
            err = c.get_last_error()
            if err in (232, 536):
                pause(deadline)
                continue
            raise c.WinError(err)

class Listener:
    def __init__(self):
        self.session = f"{os.getpid()}-{secrets.token_hex(16)}"
        self.handle = None
    def __enter__(self):
        sd = descriptor()
        try:
            attrs = SecurityAttributes(c.sizeof(SecurityAttributes), sd, False)
            handle = create_pipe(path(self.session), 3 | 0x80000, 1 | 8,
                                 1, _PIPE_BUFFER, _PIPE_BUFFER, 0, c.byref(attrs))
            if handle == INVALID:
                raise error()
            self.handle = handle
            return self
        finally:
            local_free(sd)
    def __exit__(self, *args):
        if self.handle is not None:
            close(self.handle)
            self.handle = None
    def accept(self, deadline):
        while True:
            ipc.remaining(deadline)
            ok = connect_pipe(self.handle, None)
            if not ok:
                err = c.get_last_error()
                if err == 535:
                    break
                if err == 232:
                    disconnect(self.handle)
                elif err != 536:
                    raise c.WinError(err)
            pause(deadline)
        return ipc.Connection(Stream(self.handle), lambda: disconnect(self.handle))

def connect(session, pid, deadline):
    name = path(session)
    while True:
        ipc.remaining(deadline)
        handle = create_file(name, 0xc0000000, 0, None, 3, 0, None)
        if handle != INVALID:
            break
        err = c.get_last_error()
        if err not in (2, 231):
            raise c.WinError(err)
        pause(deadline)
    try:
        mode = D(1)
        if not set_state(handle, c.byref(mode), None, None):
            raise error()
        actual = D()
        if not server_pid(handle, c.byref(actual)):
            raise error()
        if actual.value != pid:
            raise ValueError("unexpected pipe server")
        return Stream(handle), lambda: close(handle)
    except BaseException:
        close(handle)
        raise
