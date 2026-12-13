"""Bounded continuations for MCP inventories read from one SQLite snapshot."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3

# Stateless between requests. New server processes cannot accept old cursors.
_KEY = secrets.token_bytes(32)
_EPOCH_SCHEMA_VERSION = 14
_FORMAT = re.compile(r"iv1\.([1-9][0-9]{0,9})\.([0-9a-f]{32})\.([0-9a-f]{64})\.([0-9a-f]{64})")


class InventoryCursorError(ValueError):
    def __init__(self, reason: str, *, malformed: bool = False):
        super().__init__(reason)
        self.malformed = malformed


class InventoryPage:
    def __init__(self, conn, raw, db_path, identity, scope, maximum):
        conn.execute("BEGIN DEFERRED")
        schema_version = conn.execute("PRAGMA main.user_version").fetchone()[0]
        self.epoch = None
        if schema_version >= _EPOCH_SCHEMA_VERSION:
            row = conn.execute("SELECT token FROM main.inventory_epoch WHERE id=1").fetchone()
            if row is None:
                raise sqlite3.DatabaseError("inventory epoch is missing")
            token = row[0]
            if not isinstance(token, bytes) or len(token) != 16:
                raise sqlite3.DatabaseError("inventory epoch must be a 16-byte blob")
            self.epoch = token.hex()
        try:
            stat = db_path.stat()
        except FileNotFoundError as exc:
            raise InventoryCursorError("store_changed") from exc
        current_identity = (stat.st_dev, stat.st_ino)
        if identity != current_identity:
            raise InventoryCursorError("store_changed")
        binding = json.dumps([str(db_path), identity, *scope], ensure_ascii=True,
                             separators=(",", ":")).encode()
        self.binding = hashlib.sha256(binding).hexdigest()
        self.maximum = maximum
        self.offset = self._offset(raw)

    def _offset(self, raw):
        if raw is None or (type(raw) is int and raw == 0) or raw == "0":
            return 0
        if not isinstance(raw, str) or len(raw) > 192:
            raise InventoryCursorError("malformed_cursor", malformed=True)
        if re.fullmatch(r"[1-9][0-9]*", raw):
            raise InventoryCursorError("legacy_cursor")
        match = _FORMAT.fullmatch(raw)
        if match is None:
            raise InventoryCursorError("malformed_cursor", malformed=True)
        offset, epoch, binding, mac = match.groups()
        expected = hmac.digest(_KEY, raw.rsplit(".", 1)[0].encode("ascii"), "sha256").hex()
        if not hmac.compare_digest(mac, expected):
            raise InventoryCursorError("expired_session")
        if binding != self.binding:
            raise InventoryCursorError("query_changed")
        if epoch != self.epoch:
            raise InventoryCursorError("store_changed")
        if int(offset) > self.maximum:
            raise InventoryCursorError("malformed_cursor", malformed=True)
        return int(offset)

    def continuation(self, data, truncated, count):
        if not truncated or not count:
            return
        offset = self.offset + count
        if self.epoch is None:
            data["continuation_status"] = "upgrade_required"
        elif offset <= self.maximum:
            token = f"iv1.{offset}.{self.epoch}.{self.binding}"
            mac = hmac.digest(_KEY, token.encode("ascii"), "sha256").hex()
            data["next_cursor"] = f"{token}.{mac}"
