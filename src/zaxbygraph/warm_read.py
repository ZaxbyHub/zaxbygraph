"""Typed read requests shared by the local CLI and one foreground process."""

from __future__ import annotations

import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import __version__, query, warm_ipc
from .db import CURRENT_USER_VERSION, open_existing

_PROTOCOL = 1
_MAX_INT = (1 << 63) - 1
_CACHE_BYTES = 128 * 1024
_NONCE = re.compile(r"[0-9a-f]{32}\Z")


def _integer(value, low=0, high=_MAX_INT):
    return type(value) is int and low <= value <= high


def _eligible(op, params):
    if type(params) is not dict:
        return False
    if op == "item":
        return (params.keys() == {"number", "exclude_bots"}
                and _integer(params["number"], 1)
                and type(params["exclude_bots"]) is bool)
    if not (_integer(params.get("limit"), 1, 1000)
            and _integer(params.get("offset"))):
        return False
    if op in ("open", "open_page"):
        return (params.keys() == {"kind", "label", "limit", "offset"}
                and params["kind"] in (None, "issue", "pr")
                and (params["label"] is None or isinstance(params["label"], str)))
    if op == "search":
        return (params.keys() == {"query", "limit", "offset", "exclude_bots"}
                and isinstance(params["query"], str)
                and type(params["exclude_bots"]) is bool)
    return False


def _request(op, params, path, repo, nonce):
    return {
        "protocol": _PROTOCOL, "package": __version__, "sqlite": sqlite3.sqlite_version,
        "path": str(path), "repo": repo, "op": op, "params": params, "nonce": nonce,
    }


def valid_nonce(value):
    return isinstance(value, str) and _NONCE.fullmatch(value) is not None


def _valid_request(value, path, repo):
    if not isinstance(value, dict) or type(value.get("protocol")) is not int:
        return False
    op, params, nonce = value.get("op"), value.get("params"), value.get("nonce")
    return (valid_nonce(nonce) and _eligible(op, params)
            and value == _request(op, params, path, repo, nonce))


def _file_id(path):
    info = path.stat()
    if not info.st_ino or not info.st_dev:
        raise ValueError("no stable file identity")
    return [info.st_dev, info.st_ino]


def _snapshot(conn, path, identity):
    """Pin the same transaction for epoch, schema, corpus and actual data."""
    conn.execute("BEGIN")
    version = conn.execute("PRAGMA main.user_version").fetchone()[0]
    if version != CURRENT_USER_VERSION:
        raise ValueError("unsupported store version")
    epoch = conn.execute("SELECT token FROM main.inventory_epoch WHERE id=1").fetchone()
    if epoch is None or type(epoch[0]) is not bytes or len(epoch[0]) != 16:
        raise ValueError("missing inventory identity")
    if _file_id(path) != identity:
        raise ValueError("store changed during open")
    return {"file": identity, "schema": version, "epoch": epoch[0].hex()}


def _valid_data(request, data):
    """Reject a response of the wrong operation, page or repository."""
    op, params = request["op"], request["params"]

    def row(value):
        return (isinstance(value, dict) and value.get("repo") == request["repo"]
                and _integer(value.get("number")) and value.get("kind") in ("issue", "pr")
                and "title" in value and "updated_at" in value)

    if op == "item":
        if data is None:
            return True  # not found is a successful read
        return (row(data) and data["number"] == params["number"]
                and all(isinstance(data.get(name), list)
                        and all(isinstance(v, dict) for v in data[name])
                        for name in ("labels", "comments", "reviews", "files", "edges")))
    if op == "open_page":
        if (type(data) is not dict or data.keys() != {"rows", "truncated"}
                or type(data["truncated"]) is not bool):
            return False
        data = data["rows"]
    if op in ("open", "open_page"):
        return (isinstance(data, list) and len(data) <= params["limit"]
                and all(row(r) and (not params["kind"] or r["kind"] == params["kind"])
                        and all(isinstance(r.get(k), list)
                                for k in ("labels", "assignees", "linked_open_prs"))
                        for r in data))
    return (isinstance(data, dict) and isinstance(data.get("items"), list)
            and len(data["items"]) <= params["limit"] and all(map(row, data["items"]))
            and data.get("offset") == params["offset"]
            and data.get("matched_mode") in ("all", "any")
            and type(data.get("truncated")) is bool and data.get("index_stale") is False
            and all(_integer(data.get(k)) for k in (
                "total_matches", "strict_matches", "broadened_matches", "corpus_items",
                "offset",
            )))


class Candidate:
    """One invocation. Keep the reply tentative until the caller opens its store."""

    def __init__(self, session, op, params):
        self.session, self.op, self.params = session, op, params
        self.hit = False
        self.reply = None

    def fetch(self, db_path, repo):
        if not _eligible(self.op, self.params):
            return
        try:
            path = db_path.resolve(strict=True)
            request = _request(self.op, self.params, path, repo, secrets.token_hex(16))
            reply = warm_ipc.exchange(self.session, request)
            if (not isinstance(reply, dict) or reply.keys() != {"request", "snapshot", "data"}
                    or not _valid_request(reply["request"], path, repo)
                    or reply["request"] != request
                    or not _valid_data(request, reply["data"])):
                return
            self.identity = _file_id(db_path)
            self.reply = reply
        except (OSError, ValueError, RuntimeError):
            return  # let the normal open path explain a missing or invalid store

    def verify(self, conn, db_path):
        """Return False to discard a suspect connection and reopen cold once."""
        if self.reply is None:
            return True
        try:
            snapshot = _snapshot(conn, db_path, self.identity)
            received = self.reply["snapshot"]
            if (not isinstance(received, dict) or received != snapshot
                    or type(received["schema"]) is not int
                    or not all(type(n) is int for n in received["file"])
                    or str(db_path.resolve(strict=True)) != self.reply["request"]["path"]
                    or _file_id(db_path) != self.identity):
                return False
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return False
        self.data = self.reply["data"]
        self.hit = True
        return True


class Reader:
    """Read only the bound store. Never retain a database handle or rendered text."""

    def __init__(self, path: Path, repo: str):
        self.path = path.resolve(strict=True)
        self.repo = repo
        self.cache = None
        self.served = self.refused = self.reused = 0

    def _answer(self, request, deadline):
        from .cli import corpus_state

        if not _valid_request(request, self.path, self.repo):
            raise ValueError("request does not select this session")
        op, params = request["op"], request["params"]
        identity = _file_id(self.path)
        warm_ipc.remaining(deadline)
        with closing(open_existing(self.path, busy_timeout_ms=20)) as conn:
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            snapshot = _snapshot(conn, self.path, identity)
            if (conn.execute("SELECT 1 FROM sync_state WHERE repo=?", (self.repo,)).fetchone()
                    is None or corpus_state(conn, self.repo) == (0, None)):
                raise ValueError("no corpus")
            # All fields except the per-exchange nonce are part of the key.
            # Recompute it from a new transaction even for an identical query.
            key = ({k: v for k, v in request.items() if k != "nonce"}, snapshot)
            reused = False
            if self.cache is not None and self.cache[0][1] != snapshot:
                self.cache = None
            if op == "search" and self.cache is not None and self.cache[0] == key:
                data = warm_ipc.decode(self.cache[1])["data"]
                reused = True
            elif op == "open_page":
                from .cli import _open_page

                rows, truncated = _open_page(conn, repo=self.repo, **params)
                data = {"rows": rows, "truncated": truncated}
            else:
                dispatch = {"item": query.item, "open": query.open_items, "search": query.search}
                data = dispatch[op](conn, repo=self.repo, **params)
            warm_ipc.remaining(deadline)
            if _file_id(self.path) != identity:
                raise ValueError("store changed during read")
        # Release SQLite before sending any bytes. A Windows caller must be
        # able to replace the store while verifying this response.
        return {"request": request, "snapshot": snapshot, "data": data}, key, reused

    def serve_one(self, connection, deadline):
        """Acknowledge close, or deliver a complete read. Return True on close."""
        request = connection.receive(deadline)
        if (request.keys() == {"op", "nonce"} and request["op"] == "close"
                and valid_nonce(request["nonce"])):
            try:
                connection.send({"closed": True, "nonce": request["nonce"]}, deadline)
            except (OSError, ValueError, EOFError):
                # The validated request closes the service even if its reply is lost.
                pass
            self.cache = None
            return True
        reply, key, reused = self._answer(request, deadline)
        pending = None
        if request["op"] == "search" and not reused:
            try:
                payload = warm_ipc.encode({"data": reply["data"]}, _CACHE_BYTES, deadline)
            except ValueError:
                pass  # a valid large reply may still fit the transport
            else:
                pending = (key, payload)
        connection.send(reply, deadline)
        if request["op"] == "search" and not reused:
            self.cache = pending
        self.served += 1
        self.reused += int(reused)
        return False
