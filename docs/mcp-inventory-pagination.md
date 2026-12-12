# MCP inventory pagination

Use the `next_cursor` returned by `search`, `file_history` or `open_items` with the same tool, repository, store, filters and page size. Omit the cursor or pass zero to start. A final page has no continuation. A partially returned page from an older store includes `continuation_status: "upgrade_required"`. Run ZaxbyGraph sync with the current build to upgrade the store before a complete walk.

The cursor is opaque and belongs to the server process that issued it. The server reads each page and its revision in one short SQLite transaction. If a relevant table was written between pages, the server returns `restart_required` before serving rows from the new revision. Changing arguments, restoring a changed database, restarting the server or passing a nonzero numeric cursor from an older release also requires a restart. Treat a truncated answer without a continuation as incomplete.

The revision check is conservative. During repeated sync, even refetching an item with the same values can cause a restart. A consistent SQLite backup provides a stable corpus for long inventories. Use a bounded retry and report an unresolved result if stability cannot be established. `changes_since` keeps its own cursor and retention semantics.
