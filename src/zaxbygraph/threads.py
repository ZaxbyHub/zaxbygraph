"""Bounded live review-thread reader."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from typing import Callable

from .repo import _valid_forge_host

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
    def __init__(
        self,
        message: str = "Could not read review threads from GitHub.",
        *,
        code_key: str = "github_unreachable",
        exit_code: int = 6,
    ) -> None:
        super().__init__(message)
        self.code_key = code_key
        self.exit_code = exit_code


class _ResponseTooLarge(ThreadReadError):
    def __init__(self, *, page_limit_exceeded: bool = False) -> None:
        super().__init__()
        self.page_limit_exceeded = page_limit_exceeded


def _find_gh_executable() -> str:
    """Find gh in absolute, non-current-directory PATH entries."""
    executable = "gh.exe" if os.name == "nt" else "gh"
    current_directory = os.path.normcase(os.path.realpath(os.getcwd()))
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        if os.name == "nt" and not os.path.splitdrive(directory)[0]:
            continue
        if os.path.normcase(os.path.realpath(directory)) == current_directory:
            continue
        candidate = os.path.join(directory, executable)
        if os.path.isfile(candidate) and (
            os.name == "nt" or os.access(candidate, os.X_OK)
        ):
            return candidate
    raise FileNotFoundError("gh")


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
    observed = 0
    failures: list[Exception] = []
    try:
        reader, writer = os.pipe()
    except OSError:
        raise ThreadReadError() from None

    def drain() -> None:
        nonlocal observed
        try:
            read = _pipe_reader(reader)
            overflow = False
            while True:
                finished = done.is_set()
                # Keep consuming after the retained prefix is full. Closing
                # the read end here can break a successful provider that is
                # still writing its response. Once the provider is done, stop
                # after classifying the page cap even if a descendant still
                # holds the pipe open. The observed counter saturates at cap+1.
                if overflow and finished and observed > _PAGE_BYTES:
                    return
                chunk = read(
                    min(65536, max(1, allowance + 1 - len(output)))
                    if not overflow else 65536
                )
                if chunk:
                    observed = min(_PAGE_BYTES + 1, observed + len(chunk))
                    if overflow or len(output) + len(chunk) > allowance:
                        keep = max(0, allowance + 1 - len(output))
                        if keep:
                            output.extend(chunk[:keep])
                        overflow = True
                    else:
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
            original_gh_host = env.get("GH_HOST")
            host_is_explicitly_bound = (
                original_gh_host is not None
                and _valid_forge_host(original_gh_host)
                and original_gh_host.strip().lower() == host.strip().lower()
            )
            if not host_is_explicitly_bound:
                env.pop("GH_ENTERPRISE_TOKEN", None)
                env.pop("GITHUB_ENTERPRISE_TOKEN", None)
            env["GH_HOST"] = host
            proc = subprocess.run(
                [_find_gh_executable(), "api", "graphql", "--input", "-"],
                input=request, stdout=writer, stderr=subprocess.DEVNULL,
                timeout=timeout, env=env,
            )
        finally:
            done.set()
            worker.join()
    except FileNotFoundError:
        raise ThreadReadError(
            "GitHub CLI executable (gh) was not found",
            code_key="gh_missing",
            exit_code=1,
        ) from None
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        raise ThreadReadError() from None
    finally:
        os.close(writer)

    if failures:
        raise ThreadReadError()
    # An over-limit prefix may also come from a provider failure. Preserve
    # that failure instead of treating a truncated response as a size limit.
    if proc.returncode == 4:
        raise ThreadReadError(
            "GitHub CLI requires authentication for this host",
            code_key="gh_unauthenticated",
            exit_code=1,
        )
    if proc.returncode != 0:
        raise ThreadReadError()
    if observed > _PAGE_BYTES:
        raise _ResponseTooLarge(page_limit_exceeded=True)
    if len(output) > allowance:
        raise _ResponseTooLarge()
    inline = proc.stdout
    if inline is not None:
        if output or not isinstance(inline, (str, bytes)):
            raise ThreadReadError()
        if len(inline) > _PAGE_BYTES:
            raise _ResponseTooLarge(page_limit_exceeded=True)
        try:
            data = inline.encode("utf-8") if isinstance(inline, str) else inline
        except UnicodeError:
            raise ThreadReadError() from None
        if len(data) > _PAGE_BYTES:
            raise _ResponseTooLarge(page_limit_exceeded=True)
        if len(data) > allowance:
            raise _ResponseTooLarge()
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
    ids: dict[str, bool] = {}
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
        try:
            raw = _request_bytes(request, host, allowance, remaining)
        except _ResponseTooLarge as exc:
            if head is None or allowance == _PAGE_BYTES or exc.page_limit_exceeded:
                raise
            incomplete = True
            break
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
            item = _item(node)
            if isinstance(key, str) and key:
                if key in ids:
                    incomplete = True
                    if ids[key] or item is None:
                        continue
                    # A malformed copy already counted this unique ID. Keep
                    # its incomplete signal, but let the first usable copy
                    # supply the row without counting the thread twice.
                    ids[key] = True
                    row, resolved, _ = item
                    if not resolved:
                        rows.append(row)
                    continue
                ids[key] = item is not None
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
