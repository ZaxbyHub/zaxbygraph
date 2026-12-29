"""Bounded live review-thread reader."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from typing import Callable

_MAX_PAGES = 50
_PAGE_BYTES = 2 * 1024 * 1024
_TOTAL_BYTES = 8 * 1024 * 1024
_DEADLINE = 60.0
_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid
      reviewThreads(first: 20, after: $cursor) {
        totalCount pageInfo { hasNextPage endCursor }
        nodes { id path line isResolved isOutdated
          comments(first: 1) { nodes { body author { login } } }
        }
      }
    }
  }
}
"""


class ThreadReadError(Exception):
    def __init__(self) -> None:
        super().__init__("Could not read review threads from GitHub.")


def _pipe_reader(fd: int) -> Callable[[int], bytes]:
    if os.name != "nt":
        os.set_blocking(fd, False)

        def read(size: int) -> bytes:
            try:
                return os.read(fd, size)
            except BlockingIOError:
                return b""

        return read

    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    count = ctypes.POINTER(wintypes.DWORD)
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     count, count, count)
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)

    def read_windows(size: int) -> bytes:
        available = wintypes.DWORD()
        if not peek(handle, None, 0, None, ctypes.byref(available), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return os.read(fd, min(size, available.value)) if available.value else b""

    return read_windows


def _request_bytes(request: bytes, host: str, allowance: int, timeout: float) -> bytes:
    done = threading.Event()
    output = bytearray()
    failures: list[Exception] = []
    try:
        reader, writer = os.pipe()
    except OSError:
        raise ThreadReadError() from None

    def drain() -> None:
        try:
            read = _pipe_reader(reader)
            while len(output) <= allowance:
                finished = done.is_set()
                chunk = read(min(65536, allowance + 1 - len(output)))
                if chunk:
                    output.extend(chunk)
                elif finished:
                    return
                else:
                    done.wait(0.001)
        except Exception as exc:
            failures.append(exc)
        finally:
            os.close(reader)

    try:
        try:
            worker = threading.Thread(target=drain)
            worker.start()
        except Exception:
            os.close(reader)
            raise
        try:
            env = os.environ.copy()
            env["GH_HOST"] = host
            proc = subprocess.run(
                ["gh", "api", "graphql", "--input", "-"],
                input=request, stdout=writer, stderr=subprocess.DEVNULL,
                timeout=timeout, env=env,
            )
        finally:
            done.set()
            worker.join()
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        raise ThreadReadError() from None
    finally:
        os.close(writer)

    if failures or len(output) > allowance or proc.returncode != 0:
        raise ThreadReadError()
    inline = proc.stdout
    if inline is not None:
        if output or not isinstance(inline, (str, bytes)) or len(inline) > allowance:
            raise ThreadReadError()
        try:
            data = inline.encode("utf-8") if isinstance(inline, str) else inline
        except UnicodeError:
            raise ThreadReadError() from None
        if len(data) > allowance:
            raise ThreadReadError()
        return data
    return bytes(output)


def _item(node: object) -> tuple[dict, bool, str | None] | None:
    if not isinstance(node, dict):
        return None
    key = node.get("id")
    if (key is not None and (not isinstance(key, str) or not key)) or (
        "id" in node and key is None
    ):
        return None
    path, line = node.get("path"), node.get("line")
    resolved, outdated = node.get("isResolved"), node.get("isOutdated")
    if (not isinstance(path, str) or not path or
            (line is not None and (type(line) is not int or line < 1)) or
            "line" not in node or type(resolved) is not bool or
            type(outdated) is not bool):
        return None
    comments = node.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        return None
    comment = nodes[0]
    body, author = comment.get("body"), comment.get("author")
    if not isinstance(body, str) or "author" not in comment:
        return None
    if author is not None:
        if not isinstance(author, dict) or not isinstance(author.get("login"), str) or not author["login"]:
            return None
        author = author["login"]
    return ({"path": path, "line": line, "author": author, "outdated": outdated,
             "first_comment": {"untrusted_text": body}}, resolved, key)


def read_threads(repo: str, number: int, host: str) -> dict:
    """Read a bounded snapshot, marking any loss of coverage explicitly."""
    try:
        owner, name = repo.split("/")
    except ValueError:
        raise ThreadReadError() from None
    deadline = time.monotonic() + _DEADLINE
    cursor = None
    cursors: set[str] = set()
    ids: set[str] = set()
    anonymous_threads: set[str] = set()
    rows: list[dict] = []
    head = None
    declared: int | None = None
    totals_valid = True
    observed = 0
    used = 0
    incomplete = False
    finished = False

    for _ in range(_MAX_PAGES):
        remaining = deadline - time.monotonic()
        allowance = min(_PAGE_BYTES, _TOTAL_BYTES - used)
        if remaining <= 0 or allowance <= 0:
            incomplete = True
            break
        request = json.dumps({"query": _QUERY, "variables": {
            "owner": owner, "repo": name, "number": number, "cursor": cursor,
        }}).encode("utf-8")
        raw = _request_bytes(request, host, allowance, remaining)
        used += len(raw)
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("errors"):
                raise ValueError()
            pr = payload["data"]["repository"]["pullRequest"]
            page_head = pr["headRefOid"]
            connection = pr["reviewThreads"]
            if (not isinstance(page_head, str) or
                    re.fullmatch(r"[0-9a-fA-F]{40}", page_head) is None or
                    not isinstance(connection, dict)):
                raise ValueError()
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise ThreadReadError() from None
        if head is not None and page_head != head:
            raise ThreadReadError()
        head = page_head

        total = connection.get("totalCount")
        if type(total) is not int or total < 0:
            totals_valid = False
        elif declared is None:
            declared = total
        elif declared != total:
            totals_valid = False

        nodes = connection.get("nodes")
        if not isinstance(nodes, list):
            incomplete = True
            nodes = []
        for node in nodes:
            key = node.get("id") if isinstance(node, dict) else None
            if isinstance(key, str) and key:
                if key in ids:
                    incomplete = True
                    continue
                ids.add(key)
            item = _item(node)
            if item is None:
                observed += 1
                incomplete = True
                continue
            row, resolved, _ = item
            if key is None:
                # Older payloads can omit IDs. A repeated anonymous row
                # cannot establish coverage even if the rest of the page differs.
                fingerprint = json.dumps((row, resolved), sort_keys=True, ensure_ascii=True)
                if fingerprint in anonymous_threads:
                    incomplete = True
                    continue
                anonymous_threads.add(fingerprint)
            observed += 1
            if not resolved:
                rows.append(row)

        info = connection.get("pageInfo")
        if not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool:
            incomplete = True
            break
        if not info["hasNextPage"]:
            finished = True
            break
        if not nodes:
            incomplete = True
            break
        next_cursor = info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in cursors:
            incomplete = True
            break
        cursors.add(next_cursor)
        cursor = next_cursor
    else:
        incomplete = True

    if head is None:
        raise ThreadReadError()
    # A thread may appear in both forms, so a mixed read cannot establish
    # unique coverage even when the observed count matches the reported total.
    if ids and anonymous_threads:
        incomplete = True
    if not finished or not totals_valid or declared is None or declared != observed:
        incomplete = True
    if not totals_valid or declared is None or declared < observed:
        result_total = None
    elif incomplete and declared == 0:
        result_total = None
    else:
        result_total = declared
    return {"head_sha": head, "total": result_total, "incomplete": incomplete, "threads": rows}
