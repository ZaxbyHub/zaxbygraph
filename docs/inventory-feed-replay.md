# Inventory reads with the change feed

The change feed is a compact invalidation stream, not a snapshot or row-level
audit log. Build the expected inventory from the item query itself. Use the
feed only to detect changes made through supported ZaxbyGraph writers while a
multi-page read is in progress. Direct SQLite writes are outside its trust
boundary.

## Replay protocol

1. Start from a store whose `changes.coverage.complete` is true. Bootstrap a
   cursor before reading the first inventory page; an empty `--since` returns
   the current head and intentionally skips prior history.
2. Enumerate every item page using the same filter and order, and keep the
   independently expected item numbers and order. Compare the pages with that
   baseline; a continuation that changes membership or order is not a
   completed read.
3. Drain `changes` from the saved cursor. Apply matching item and facet events
   by re-reading affected items or restarting the inventory read when a change
   can alter membership, search matches, or ordering. Buffer transaction
   events until `last_scanned_batch_complete` is true.
4. Accept only at a feed read boundary with complete coverage, no
   `scan_limited`, no `has_more`, and a complete final batch. An empty
   `events` list is not terminal while the cursor still has rows to scan;
   filtered empty pages can advance `next_cursor`.
5. On `reset_required`, store replacement, expired retention, divergent
   history, incomplete coverage, or a retry/page cap, discard the provisional
   inventory and report it unresolved. Re-read from the replacement store and
   bootstrap a new cursor before trying again.

Set finite page, scanned-row, and request caps. Permit at most one replay of a
request from the same cursor. If a replay returns the same page, count it once
for cursor progress; if the cursor does not advance and `has_more` remains
true, stop and abstain. Record requests, scanned rows, empty filtered pages,
retries, affected items, and unresolved reads so the retry cost and abstention
rate are visible.

The offline acceptance specs use `FakeGitHubSource`, independently check the
stored post-mutation value, and then require either a matching item invalidation
or an explicit reset/incomplete/nonterminal result. A complete terminal feed
that silently omits a committed single-facet mutation fails the specification.

```text
python -m unittest discover -s tests -p "test_inventory_single_mutations.py" -b
python -m unittest discover -s tests -p "test_inventory_feed_boundaries.py" -b
python -m unittest discover -s tests -p "test_inventory_retry_cost.py" -b
```
