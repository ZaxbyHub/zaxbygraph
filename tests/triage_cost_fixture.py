"""Deterministic selection corpus. No live repository or clock is involved."""
from __future__ import annotations

from fixtures import REPO


HUB = "src/router.py"
STAMP = "2025-03-01T12:00:00Z"


def populate(conn, *, total=4000, opened=60, merged=480):
    """A busy routing file, many module pairs and long, partly shared texts.

    Every active issue has a distinctive merged fix with a matching signature
    and title. Its position is permuted among many legitimate alternatives.
    Closed historical issues contribute to term frequencies but cannot win.
    """
    assert 0 < opened <= merged and opened + merged <= total
    common = " ".join(f"diagnostic{i}" for i in range(90))
    modules = [" ".join(f"component{m}value{i}" for i in range(55))
               for m in range(merged)]
    archives = [" ".join(f"archived{m}note{i}" for i in range(55)) for m in range(60)]
    issues = []
    paths, files, signatures = [], [], []
    winners = {}
    for number in range(1, total + 1):
        is_pr = opened < number <= opened + merged
        active = number <= opened
        if active or is_pr:
            module = ((number - 1) * 37 + 11) % merged if active else number - opened - 1
            if active:
                winners[number] = opened + 1 + module
            title = f"component{module} missing route{module}"
            body = f"{common} {modules[module]}"
            path = f"src/area{module}/handler{module}.py"
            for name in (HUB, path):
                paths.append((REPO, number, "body", name))
                if is_pr:
                    files.append((REPO, number, name, "modified", 1, 1, 2))
            signatures.append((REPO, number, "RoutingError", f"unknown route {module}"))
        else:
            title = f"closed report {number}"
            body = f"{common} {archives[number % len(archives)]}"
        issues.append((
            number, REPO, number, "pr" if is_pr else "issue", title, body,
            "open" if active else "closed", "maintainer", STAMP, STAMP,
            STAMP if is_pr else None, "{}",
        ))
    conn.executemany(
        "INSERT INTO items (id, repo, number, kind, title, body, state, author,"
        " created_at, updated_at, merged_at, raw_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", issues,
    )
    conn.executemany(
        "INSERT INTO item_path_refs (repo, number, origin, path) VALUES (?,?,?,?)",
        paths,
    )
    conn.executemany(
        "INSERT INTO pr_files (repo, number, path, status, additions, deletions,"
        " changes) VALUES (?,?,?,?,?,?,?)", files,
    )
    conn.executemany(
        "INSERT INTO item_signatures (repo, number, exception, error_line)"
        " VALUES (?,?,?,?)", signatures,
    )
    conn.execute(
        "INSERT INTO sync_state (repo, last_full_sync_at, last_incr_sync_at)"
        " VALUES (?,?,?)", (REPO, STAMP, STAMP),
    )
    conn.commit()
    return winners
