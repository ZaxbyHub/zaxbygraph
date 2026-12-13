"""Estimate packet data size and report budget cuts consistently."""

import json
from collections.abc import Mapping


def json_chars(value: object) -> int:
    """Characters in the compact ASCII JSON representation of packet data."""
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")))


def tokens_for_chars(chars: int) -> int:
    return (chars + 3) // 4


def stamp_omissions(
    data: dict,
    counts: Mapping[str, int],
    *,
    minimum_tokens: int | None,
    **ledger_fields: int,
) -> int:
    """Attach the omission ledger and return the exact estimate including it.

    None measures a minimum packet: both numeric fields describe this same
    serialization. The recurrence depends only on decimal digit widths.
    """
    measure_minimum = minimum_tokens is None
    ledger = {
        "reason": "budget",
        "estimated_tokens": 0,
        "minimum_tokens": 0 if measure_minimum else minimum_tokens,
        "sections": {key: count for key, count in counts.items() if count},
        **ledger_fields,
    }
    data["omissions"] = ledger
    chars = json_chars(data)
    places = 2 if measure_minimum else 1
    estimate = tokens_for_chars(chars)
    while (revised := tokens_for_chars(chars + places * (len(str(estimate)) - 1))) != estimate:
        estimate = revised
    ledger["estimated_tokens"] = estimate
    if measure_minimum:
        ledger["minimum_tokens"] = estimate
    return estimate
