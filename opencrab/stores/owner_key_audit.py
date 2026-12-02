"""Read-only audit for duplicate top-level owner keys in SQLite JSON columns (#416).

SQLite ``json_extract`` reads the first value of a duplicate key and Python
reads the last one. A row whose ownership key appears twice can therefore be
selected for one pack in SQL and judged for another pack in Python. The audit
lists such rows so that an operator can repair them
(docs/issue-416-owner-key-duplicates.md). It never writes.

A flagged row means that SQL and Python CAN read that key differently. It does
not prove that a consumer assigned the row to a different pack. The scan is not
a point-in-time snapshot: rows that change between batches can be missed or
seen twice.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

AUDIT_KEYS = ("pack_id", "source", "source_id", "space", "created_by")
TABLES = (
    ("graph_nodes", "properties", ("node_type", "node_id")),
    ("graph_edges", "properties", ("from_type", "from_id", "relation", "to_type", "to_id")),
    ("doc_nodes", "properties", ("space", "node_id")),
    ("doc_sources", "metadata", ("source_id",)),
)
_KEYS_SQL = ", ".join(f"'{key}'" for key in AUDIT_KEYS)
_MIN_ROWID = -(2**63)
_SEVERITY = {"failed": 4, "incomplete": 3, "found": 2, "ok": 1, "not_applicable": 0}


def _malformed(exc: Exception) -> bool:
    # Same exact-message rule as LocalGraphStore._is_malformed_json_error (#415).
    return isinstance(exc, sqlite3.OperationalError) and str(exc) == "malformed JSON"


def _dup_counts(conn: sqlite3.Connection, table: str, col: str, where: str, params: tuple) -> dict:
    sql = (f"SELECT t.rowid, j.key, count(*) FROM {table} AS t, json_each(t.{col}) AS j "  # noqa: S608
           f"WHERE {where} AND j.key IN ({_KEYS_SQL}) GROUP BY t.rowid, j.key HAVING count(*) > 1")
    found: dict[int, dict[str, int]] = {}
    for rowid, key, count in conn.execute(sql, params).fetchall():
        found.setdefault(rowid, {})[key] = count
    return found


def scan_table(conn: sqlite3.Connection, table: str, col: str, key_cols: tuple[str, ...],
               *, batch: int = 2000, limit: int | None = None) -> dict[str, Any]:
    """Scan one table in rowid batches and return its audit result."""
    result: dict[str, Any] = {"status": "ok", "scanned": 0, "unreadable": 0, "duplicates": 0,
                              "rows": [], "truncated": False}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None:
        return {**result, "status": "failed", "reason": "table_missing"}
    after, op = _MIN_ROWID, ">="
    try:
        while True:
            ids = [row[0] for row in conn.execute(
                f"SELECT rowid FROM {table} WHERE rowid {op} ? ORDER BY rowid LIMIT ?",  # noqa: S608
                (after, batch)).fetchall()]
            if not ids:
                break
            lo, hi = ids[0], ids[-1]
            try:
                found = _dup_counts(conn, table, col, "t.rowid BETWEEN ? AND ?", (lo, hi))
            except sqlite3.OperationalError as exc:
                if not _malformed(exc):
                    raise
                found = {}
                for rowid in ids:
                    try:
                        found.update(_dup_counts(conn, table, col, "t.rowid = ?", (rowid,)))
                    except sqlite3.OperationalError as row_exc:
                        if not _malformed(row_exc):
                            raise
                        result["unreadable"] += 1
            result["scanned"] += len(ids)
            for rowid in sorted(found):
                result["duplicates"] += 1
                if limit is not None and len(result["rows"]) >= limit:
                    result["truncated"] = True
                    continue
                keys = conn.execute(
                    f"SELECT {', '.join(key_cols)} FROM {table} WHERE rowid = ?", (rowid,)).fetchone()  # noqa: S608
                result["rows"].append({"rowid": rowid, "key": dict(zip(key_cols, tuple(keys or ()))),
                                       "counts": found[rowid]})
            after, op = hi, ">"
    except KeyboardInterrupt:
        result["status"] = "incomplete"
        return result
    except sqlite3.Error as exc:
        return {**result, "status": "failed", "reason": type(exc).__name__}
    if result["duplicates"]:
        result["status"] = "found"
    return result


def audit(sources: list[tuple[sqlite3.Connection | None, tuple[str, ...]]], *,
          limit: int | None = None, batch: int = 2000) -> dict[str, Any]:
    """Audit tables. ``sources`` pairs a connection with table names.

    A ``None`` connection (missing file, store that could not open) fails its tables.
    """
    started = time.monotonic()
    tables: dict[str, Any] = {name: {"status": "not_applicable"} for name, _, _ in TABLES}
    specs = {name: (col, key_cols) for name, col, key_cols in TABLES}
    scheduled = [(conn, name) for conn, names in sources for name in names]
    for _, name in scheduled:
        tables[name] = {"status": "incomplete"}
    for conn, name in scheduled:
        if conn is None:
            tables[name] = {"status": "failed", "reason": "unavailable"}
            continue
        tables[name] = scan_table(conn, name, *specs[name], batch=batch, limit=limit)
        if tables[name]["status"] == "incomplete":
            break
    status = max((t["status"] for t in tables.values()), key=_SEVERITY.__getitem__)
    return {"status": status, "sqlite_version": sqlite3.sqlite_version,
            "elapsed_s": round(time.monotonic() - started, 3), "tables": tables}


def open_read_only(path: str) -> sqlite3.Connection | None:
    """Open a five-file mode database read-only; None when the file is missing."""
    from pathlib import Path

    if not Path(path).is_file():
        return None
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn
