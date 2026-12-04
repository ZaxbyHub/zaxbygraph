"""Offline cross-process benchmark for brief-result cache treatments.

Uses only a frozen database and explicit JSON records; never pickle. This
measures a conservative cache of exact derived brief context (whole packets),
not a proposed runtime cache implementation. Cache identity includes the
snapshot digest and every brief input. Run only on disposable copies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

MAX_CACHE_BYTES = 8 * 1024 * 1024
MAX_CONTEXT_CACHE_BYTES = 96 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
CACHE_VERSION = 1


def require_checkpointed(path: Path) -> None:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError(f"benchmark requires a checkpointed, frozen database: {sidecar}")


def file_sha256(path: Path) -> str:
    require_checkpointed(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def load_cache(path: Path, identity: str):
    try:
        if path.stat().st_size > MAX_CACHE_BYTES:
            return None, "oversize"
        with path.open("rb") as stream:
            raw = stream.read(MAX_CACHE_BYTES + 1)
        if len(raw) > MAX_CACHE_BYTES:
            return None, "oversize"
        obj = json.loads(raw)
    except FileNotFoundError:
        return None, "miss"
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "invalid"
    if (type(obj) is not dict or obj.get("version") != CACHE_VERSION
            or obj.get("identity") != identity or type(obj.get("payload")) is not list):
        return None, "identity_miss"
    return obj["payload"], "hit"


def save_cache(path: Path, identity: str, payload):
    raw = canonical({"version": CACHE_VERSION, "identity": identity,
                     "payload": payload})
    if len(raw) > MAX_CACHE_BYTES:
        raise ValueError("cache payload exceeds bounded cache size")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def serialize_context(ctx, coupling):
    """Project only approved derive data into bounded JSON primitives."""
    items = []
    for number, item in sorted(ctx["items"].items()):
        items.append({
            "number": item.number, "kind": item.kind, "state": item.state,
            "title": item.title, "body": item.body, "author": item.author,
            "milestone": item.milestone, "created_at": item.created_at,
            "updated_at": item.updated_at, "html_url": item.html_url,
            "merged_at": item.merged_at, "tokens": sorted(item.tokens),
            "title_tokens": sorted(item.title_tokens),
            "paths": sorted(item.paths), "unresolved_refs": item.unresolved_refs,
            "signatures": [list(pair) for pair in sorted(item.signatures)],
            "labels": sorted(item.labels), "neighbors": sorted(item.neighbors),
        })
    caps = ctx["caps"]
    data = {"repo": ctx["repo"], "items": items,
            "vocab": sorted(ctx["vocab"]),
            "hub_share_of_population": ctx["hub_share_of_population"],
            "term_df": ctx["term_df"], "item_count": ctx["item_count"],
            "caps": {"has_path_refs": caps.has_path_refs,
                     "has_signatures": caps.has_signatures,
                     "has_pr_files": caps.has_pr_files,
                     "has_labels": caps.has_labels,
                     "has_milestone": caps.has_milestone,
                     "notes": caps.notes},
            "coupling": {"index": {p: [list(e) for e in entries]
                                     for p, entries in coupling[0].items()},
                         "file_support": coupling[1], "population": coupling[2]}}
    return data


def restore_context(data, derive):
    """Validate JSON shape, then reconstruct the exact derive runtime types."""
    expected = {"repo", "items", "vocab", "hub_share_of_population", "term_df",
                "item_count", "caps", "coupling"}
    if type(data) is not dict or set(data) != expected or type(data["items"]) is not list:
        raise ValueError("invalid context cache schema")
    caps_data = data["caps"]
    caps = derive._Capabilities.__new__(derive._Capabilities)
    for key in ("has_path_refs", "has_signatures", "has_pr_files", "has_labels", "has_milestone"):
        if type(caps_data.get(key)) is not bool:
            raise ValueError("invalid cached capability")
        setattr(caps, key, caps_data[key])
    if type(caps_data.get("notes")) is not list or any(type(x) is not str for x in caps_data["notes"]):
        raise ValueError("invalid cached capability notes")
    caps.notes = caps_data["notes"]
    slots = derive._ItemData.__slots__
    items = {}
    for raw in data["items"]:
        if type(raw) is not dict or type(raw.get("number")) is not int:
            raise ValueError("invalid cached item")
        key = str(raw["number"])
        item = derive._ItemData.__new__(derive._ItemData)
        for name in slots:
            if name not in raw:
                raise ValueError("incomplete cached item")
            value = raw[name]
            if name in ("tokens", "title_tokens", "paths", "labels", "neighbors"):
                value = set(value)
            elif name == "signatures":
                value = {tuple(pair) for pair in value}
            setattr(item, name, value)
        items[int(key)] = item
    coupling = data["coupling"]
    index = {p: [(e[0], float(e[1]), int(e[2])) for e in entries]
             for p, entries in coupling["index"].items()}
    file_support = {p: int(n) for p, n in coupling["file_support"].items()}
    return ({"repo": data["repo"], "items": items, "vocab": set(data["vocab"]),
             "hub_share_of_population": data["hub_share_of_population"],
             "term_df": data["term_df"], "item_count": int(data["item_count"]),
             "caps": caps}, (index, file_support, int(coupling["population"])))


def _context_payload_digest(data):
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
    for chunk in encoder.iterencode(data):
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


def save_context_cache(path: Path, identity: str, data):
    payload_sha256 = _context_payload_digest(data)
    envelope = {"version": CACHE_VERSION, "identity": identity,
                "payload_sha256": payload_sha256, "data": data}
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as stream:
            for chunk in encoder.iterencode(envelope):
                raw = chunk.encode("utf-8")
                total += len(raw)
                if total > MAX_CONTEXT_CACHE_BYTES:
                    raise ValueError("context/coupling cache exceeds 96 MiB cap")
                stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def verify_context_checksum(data, claimed):
    if type(claimed) is not str or claimed != _context_payload_digest(data):
        raise ValueError("context cache payload checksum mismatch")


def load_context_cache(path: Path, identity: str):
    if not path.is_file():
        raise ValueError("missing context cache")
    if path.stat().st_size > MAX_CONTEXT_CACHE_BYTES:
        raise ValueError("oversized context cache")
    with path.open("rb") as stream:
        raw = stream.read(MAX_CONTEXT_CACHE_BYTES + 1)
    if len(raw) > MAX_CONTEXT_CACHE_BYTES:
        raise ValueError("oversized context cache")
    obj = json.loads(raw)
    if (type(obj) is not dict or obj.get("version") != CACHE_VERSION
            or obj.get("identity") != identity or "data" not in obj):
        raise ValueError("context cache identity/schema mismatch")
    verify_context_checksum(obj["data"], obj.get("payload_sha256"))
    return obj["data"]


def worker(args, treatment: str):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from zaxbygraph.db import _readonly_uri
    from zaxbygraph import derive
    import sqlite3

    conn = sqlite3.connect(_readonly_uri(args.db), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM items").fetchone()
        if treatment == "stock":
            db_digest = args.snapshot_sha256
            digest_ms = 0.0
        else:
            digest_started = time.perf_counter_ns()
            db_digest = file_sha256(args.db)
            digest_ms = (time.perf_counter_ns() - digest_started) / 1_000_000
            if db_digest != args.snapshot_sha256:
                raise ValueError("database snapshot changed during benchmark")
        cache_path = args.cache
        cache_bytes_before = cache_path.stat().st_size if cache_path.exists() else 0
        inputs = {"repo": args.repo, "budget_tokens": args.budget_tokens,
                  "view": args.view}
        context_identity = hashlib.sha256(canonical({"version": CACHE_VERSION,
            "db_sha256": db_digest, "inputs": inputs})).hexdigest()
        if treatment == "context_build":
            started = time.perf_counter_ns()
            caps = derive._Capabilities(conn)
            ctx = derive.build_context(conn, args.repo, caps)
            coupling = derive._coupling_index(conn, args.repo, caps)
            data = serialize_context(ctx, coupling)
            save_context_cache(cache_path, context_identity, data)
            return {"identity": context_identity, "db_sha256": db_digest, "digest_ms": digest_ms,
                    "state": "built", "build_ms": (time.perf_counter_ns()-started)/1_000_000,
                    "cache_bytes_after": cache_path.stat().st_size}
        if treatment == "context_cached":
            started = time.perf_counter_ns()
            try:
                data = load_context_cache(cache_path, context_identity)
                ctx, coupling = restore_context(data, derive)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                # A malformed/unsupported optional cache degrades to stock
                # derivation; it can never make a brief unavailable.
                payload = [derive.brief(conn, args.repo, n,
                    budget_tokens=args.budget_tokens, view=args.view)
                    for n in args.numbers]
                return {"payload": payload, "identity": context_identity,
                        "db_sha256": db_digest, "digest_ms": digest_ms, "state": "fallback",
                        "load_ms": (time.perf_counter_ns()-started)/1_000_000,
                        "build_ms": 0.0, "cache_bytes_before": cache_bytes_before,
                        "cache_bytes_after": cache_bytes_before}
            load_ms = (time.perf_counter_ns()-started)/1_000_000
            def cached_context(_conn, repo, caps, **kwargs):
                if repo != args.repo:
                    raise ValueError("context repo mismatch")
                restored = dict(ctx)
                restored["caps"] = caps
                return restored
            derive.build_context = cached_context
            derive._coupling_index = lambda _conn, repo, _caps, **kwargs: coupling
            payload = [derive.brief(conn, args.repo, n,
                    budget_tokens=args.budget_tokens, view=args.view)
                    for n in args.numbers]
            return {"payload": payload, "identity": context_identity,
                    "db_sha256": db_digest, "digest_ms": digest_ms, "state": "hit", "load_ms": load_ms,
                    "build_ms": 0.0, "cache_bytes_before": cache_bytes_before,
                    "cache_bytes_after": cache_path.stat().st_size}

        inputs["numbers"] = args.numbers
        identity = hashlib.sha256(canonical({"db_sha256": db_digest,
                                               "inputs": inputs})).hexdigest()
        started = time.perf_counter_ns()
        if treatment == "cached":
            payload, state = load_cache(cache_path, identity)
        else:
            payload, state = None, "stock"
        load_ms = (time.perf_counter_ns() - started) / 1_000_000
        build_ms = 0.0
        if payload is None:
            started = time.perf_counter_ns()
            payload = [derive.brief(conn, args.repo, n, budget_tokens=args.budget_tokens,
                             view=args.view) for n in args.numbers]
            build_ms = (time.perf_counter_ns() - started) / 1_000_000
            if treatment == "cached":
                save_cache(cache_path, identity, payload)
        return {"payload": payload, "identity": identity, "state": state,
                "db_sha256": db_digest, "digest_ms": digest_ms, "load_ms": load_ms,
                "build_ms": build_ms, "cache_bytes_before": cache_bytes_before,
                "cache_bytes_after": cache_path.stat().st_size if cache_path.exists() else 0}
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def invoke(args, treatment: str, result_path: Path):
    cmd = [sys.executable, str(Path(__file__).resolve()), "--worker", treatment,
           "--db", str(args.db), "--cache", str(args.cache), "--repo", args.repo,
           "--budget-tokens", str(args.budget_tokens), "--view", args.view,
           "--holdout", str(args.holdout), "--snapshot-sha256", args.snapshot_sha256,
           "--result", str(result_path), *map(str, args.numbers)]
    started = time.perf_counter_ns()
    env = os.environ.copy()
    env["PYTHONHASHSEED"] = "0"
    with open(os.devnull, "wb") as sink:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=sink,
                              timeout=90, check=False, shell=False,
                              env=env)
    wall_ms = (time.perf_counter_ns() - started) / 1_000_000
    if proc.returncode:
        raise RuntimeError(f"{treatment} worker failed ({proc.returncode})")
    if result_path.stat().st_size > MAX_RESULT_BYTES:
        raise ValueError("worker result exceeds bounded result size")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["wall_ms"] = wall_ms
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--cache", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--budget-tokens", type=int, default=4000)
    parser.add_argument("--view", choices=("full", "decision"), default="full")
    parser.add_argument("--holdout", type=int, required=True, help="open issue excluded from packet-cache build")
    parser.add_argument("--repeat", type=int, choices=range(3, 21), default=3)
    parser.add_argument("--snapshot-sha256", type=str.lower, required=True)
    parser.add_argument("--worker", choices=("stock", "cached", "context_build", "context_cached"))
    parser.add_argument("--result", type=Path)
    parser.add_argument("numbers", type=int, nargs="+")
    args = parser.parse_args()
    args.db = args.db.resolve()
    if (args.db.parent / "config.toml").exists() or Path(".zaxbygraph.toml").exists():
        parser.error("run from a directory and database copy with no external configuration")
    if not args.worker and args.holdout in args.numbers:
        parser.error("--holdout must be different from every repeated request number")
    if not args.db.is_file() or not 1 <= len(args.numbers) <= 10:
        parser.error("--db must be a frozen file and provide 1-10 issue numbers")
    if args.budget_tokens < 1 or any(type(n) is not int or n < 1 for n in args.numbers):
        parser.error("numbers and token budget must be positive")
    if args.worker:
        if args.result is None or args.cache is None:
            parser.error("worker requires --cache and --result")
        result = worker(args, args.worker)
        encoded = canonical(result)
        if len(encoded) > MAX_RESULT_BYTES:
            raise SystemExit("worker result exceeds bounded result size")
        args.result.write_bytes(encoded)
        return
    # Snapshot identity is computed once outside treatment timings. Cache arms
    # independently re-hash to validate it; stock arms do not pay that cost.
    if file_sha256(args.db) != args.snapshot_sha256:
        parser.error("database digest does not match --snapshot-sha256")
    with tempfile.TemporaryDirectory(prefix="zaxbygraph-brief-cache-bench-") as temp:
        stock_path = Path(temp) / "stock.json"
        cold_path = Path(temp) / "cold.json"
        warm_path = Path(temp) / "warm.json"
        # A private cache copy makes the cold miss deterministic and disposable.
        cache_original = args.cache
        cold_cache = Path(temp) / "cache.json"
        args.cache = cold_cache
        stock = invoke(args, "stock", stock_path)
        cold = invoke(args, "cached", cold_path)
        warm = invoke(args, "cached", warm_path)
        # Context/coupling cache is built once in a separate worker without
        # any target issue number; the held-out packet is then derived in a
        # fresh process solely from that cache and compared with stock.
        context_cache = Path(temp) / "context-cache.json"
        args.cache = context_cache
        saved_numbers = args.numbers
        args.numbers = [args.holdout]
        context_build = invoke(args, "context_build", Path(temp) / "context-build.json")
        # Negative cache checks: identity mismatch, truncated JSON, and a
        # payload whose checksum no longer matches are all rejected.
        try:
            load_context_cache(context_cache, "0" * 64)
        except ValueError:
            pass
        else:
            raise SystemExit("FAIL: context cache accepted wrong identity")
        probe_data = {"checksum_probe": "bounded"}
        try:
            verify_context_checksum(probe_data, "0" * 64)
        except ValueError:
            pass
        else:
            raise SystemExit("FAIL: context cache accepted invalid payload checksum")
        truncated = Path(temp) / "truncated-context.json"
        with context_cache.open("rb") as source, truncated.open("wb") as target:
            target.write(source.read(64))
        try:
            load_context_cache(truncated, context_build["identity"])
        except (ValueError, json.JSONDecodeError):
            pass
        else:
            raise SystemExit("FAIL: context cache accepted truncated JSON")
        heldout_stock = invoke(args, "stock", Path(temp) / "heldout-stock.json")
        heldout_context = invoke(args, "context_cached", Path(temp) / "heldout-context.json")
        args.numbers = saved_numbers
        args.cache = cache_original
        if stock["payload"] != cold["payload"] or stock["payload"] != warm["payload"]:
            raise SystemExit("FAIL: cached brief payload differs from stock")
        if stock["identity"] != cold["identity"] or cold["identity"] != warm["identity"]:
            raise SystemExit("FAIL: treatment identities differ")
        if heldout_context["state"] != "hit":
            raise SystemExit("FAIL: context cache did not load successfully")
        if heldout_stock["payload"] != heldout_context["payload"]:
            raise SystemExit("FAIL: held-out context-cache packet differs from stock")
        if not heldout_stock["payload"]:
            raise SystemExit("FAIL: held-out issue produced no packet")
        # At least three paired, interleaved fresh-process trials for each
        # treatment pair. Digest hashing is timed separately by each worker.
        exact_trials, context_trials = [], []
        for trial in range(args.repeat):
            args.cache = cold_cache
            args.numbers = saved_numbers
            order = ("stock", "cached") if trial % 2 == 0 else ("cached", "stock")
            exact_results = {}
            for treatment in order:
                result = invoke(args, treatment,
                    Path(temp) / f"exact-{trial}-{treatment}.json")
                exact_results[treatment] = result
            if exact_results["cached"]["state"] != "hit" or exact_results["cached"]["payload"] != exact_results["stock"]["payload"]:
                raise SystemExit("FAIL: exact-cache paired trial mismatch")
            exact_trials.append({"stock_wall_ms": exact_results["stock"]["wall_ms"],
                "cache_wall_ms": exact_results["cached"]["wall_ms"],
                "stock_digest_ms": exact_results["stock"]["digest_ms"],
                "cache_digest_ms": exact_results["cached"]["digest_ms"]})

            args.cache = context_cache
            args.numbers = [args.holdout]
            order = ("stock", "context_cached") if trial % 2 == 0 else ("context_cached", "stock")
            context_results = {}
            for treatment in order:
                result = invoke(args, treatment,
                    Path(temp) / f"context-{trial}-{treatment}.json")
                context_results[treatment] = result
            if context_results["context_cached"]["state"] != "hit" or context_results["context_cached"]["payload"] != context_results["stock"]["payload"]:
                raise SystemExit("FAIL: context-cache paired trial mismatch")
            context_trials.append({"stock_wall_ms": context_results["stock"]["wall_ms"],
                "cache_wall_ms": context_results["context_cached"]["wall_ms"],
                "stock_digest_ms": context_results["stock"]["digest_ms"],
                "cache_digest_ms": context_results["context_cached"]["digest_ms"]})
        args.numbers = saved_numbers
        args.cache = cache_original
        # Negative identity check: a different snapshot digest must miss.
        wrong_identity, wrong_state = load_cache(cold_cache, "0" * 64)
        if wrong_identity is not None or wrong_state != "identity_miss":
            raise SystemExit("FAIL: cache accepted a mismatched snapshot identity")
        if file_sha256(args.db) != stock["db_sha256"]:
            raise SystemExit("FAIL: frozen database changed during benchmark")
        print(json.dumps({"schema": "brief-cache-benchmark.v1",
            "snapshot_sha256": stock["db_sha256"], "identity": stock["identity"],
            "parity": True, "cache_hit": warm["state"] == "hit",
            "stock_wall_ms": stock["wall_ms"], "cold_wall_ms": cold["wall_ms"],
            "warm_wall_ms": warm["wall_ms"], "cold_build_ms": cold["build_ms"],
            "warm_load_ms": warm["load_ms"], "cache_bytes": cold["cache_bytes_after"],
            "context_build_ms": context_build["build_ms"],
            "context_load_ms": heldout_context["load_ms"],
            "context_cache_bytes": heldout_context["cache_bytes_after"],
            "heldout_issue": args.holdout, "heldout_parity": True,
            "paired_trials": args.repeat, "exact_cache_trials": exact_trials,
            "context_cache_trials": context_trials,
            "scope": "exact packets and reconstructed context/coupling; checkpointed frozen snapshot only"},
            sort_keys=True))


if __name__ == "__main__":
    main()
