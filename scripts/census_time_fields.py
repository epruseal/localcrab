"""Read-only census of time fields and reserved id prefixes in a single SQLite file (issue 811).

The census supports docs/issue-811-time-migration.md section 3 and the install
check of section 6.1. It opens the file with mode=ro and PRAGMA query_only. Each
query uses its own short connection, so no read transaction stays open. The
output has counts, key names and format names only. A format name comes from
the fixed FORMATS list or is "other", so the output holds no field values.

    python3 scripts/census_time_fields.py <single.db path>

Run it in the resource wrapper of docs/gate-recipes.md on the operations device.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

TIME_KEY = re.compile(
    r"((^|_)date|(^|_)time|_at$|^at$|timestamp|publish|effective|enforce|promulg|valid|year|month|"
    r"시행|공포|일자|날짜|연도|기간|(^|_)ts$)",
    re.IGNORECASE,
)
RESERVED = ("ver:", "vrev:", "evt:")

# Server-written time columns (issue 806 contract section 1).
TIME_COLUMNS = [
    ("doc_sources", "ingested_at"),
    ("doc_nodes", "updated_at"),
    ("doc_nodes_bm25_docs", "updated_at"),
    ("audit_log", "timestamp"),
    ("ontology_nodes", "created_at"),
    ("ontology_nodes", "updated_at"),
    ("ontology_edges", "created_at"),
    ("packs", "created_at"),
    ("packs", "updated_at"),
    ("node_aliases", "created_at"),
    ("duplicate_candidates", "created_at"),
    ("duplicate_candidates", "resolved_at"),
]
JSON_COLUMNS = [
    ("graph_nodes", "properties"),
    ("graph_edges", "properties"),
    ("doc_nodes", "properties"),
    ("doc_sources", "metadata"),
]
# Row id columns that the reserved prefix rule covers (issue 808 contract 9.3).
ID_COLUMNS = [
    ("graph_nodes", "node_id"),
    ("graph_edges", "from_id"),
    ("graph_edges", "to_id"),
    ("doc_sources", "source_id"),
    ("doc_source_integrity", "source_id"),
    ("doc_nodes", "node_id"),
    ("ontology_nodes", "node_id"),
]
# Metadata node_id values (issue 810 design 7.1). Not row ids.
META_NODE_ID = [
    ("doc_sources", "metadata"),
    ("graph_nodes", "properties"),
    ("doc_nodes", "properties"),
]
VERSION_TABLES = ("record_clock", "record_tx", "logical_targets", "versions", "content_revisions",
                  "content_sources", "version_states", "state_evidence", "result_units")


def query(path: str, sql: str):
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        conn.execute("PRAGMA query_only=ON")
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


# Named value formats. The census prints only these names, never a value or a part of one.
FORMATS = [
    ("iso_datetime_offset", r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?([+-]\d{2}:?\d{2})"),
    ("iso_datetime_utc_z", r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?Z"),
    ("naive_datetime", r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?"),
    ("date", r"\d{4}-\d{2}-\d{2}"),
    ("year_month", r"\d{4}-\d{2}"),
    ("year", r"\d{4}"),
    ("digits8", r"\d{8}"),
    ("dotted_date", r"\d{4}\.\s?\d{1,2}\.\s?\d{1,2}\.?"),
    ("dotted_datetime", r"\d{4}\.\s?\d{1,2}\.\s?\d{1,2}\.\s?\d{1,2}:\d{2}"),
    ("epoch_number", r"\d{9,10}(\.\d+)?"),
    ("empty", r"\s*"),
]


def shape(value) -> str:
    if value is None:
        return "null"
    s = str(value)
    for name, pattern in FORMATS:
        if re.fullmatch(pattern, s):
            return name
    return "other"


def tables(path: str) -> set[str]:
    return {r[0] for r in query(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def prefix_sql(expr: str) -> str:
    return ", ".join(f"SUM(CASE WHEN substr({expr}, 1, {len(p)}) = '{p}' THEN 1 ELSE 0 END)" for p in RESERVED)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = os.path.expanduser(sys.argv[1])
    present = tables(path)

    print("== server-written time columns: value formats")
    for table, col in TIME_COLUMNS:
        if table not in present:
            print(f"{table}.{col}: absent")
            continue
        start = time.monotonic()
        shapes = Counter(shape(r[0]) for r in query(path, f'SELECT "{col}" FROM "{table}"'))
        print(f"{table}.{col}: {shapes.most_common()} ({time.monotonic() - start:.1f}s)")

    print("== time-like JSON keys: key, value formats")
    for table, col in JSON_COLUMNS:
        if table not in present:
            continue
        keys = query(path, f'SELECT j.key, COUNT(*) FROM "{table}", json_each("{table}"."{col}") AS j '
                           f'WHERE json_valid("{table}"."{col}") GROUP BY j.key')
        for key, n in sorted(keys, key=lambda r: -r[1]):
            if not TIME_KEY.search(str(key)):
                continue
            safe = str(key).replace("'", "''")
            values = query(path, f"SELECT json_extract(\"{col}\", '$.\"{safe}\"') FROM \"{table}\" "
                                 f"WHERE json_valid(\"{col}\") AND json_type(\"{col}\", '$.\"{safe}\"') IS NOT NULL")
            print(f"{table}.{col} {key!r}: rows={n} formats={Counter(shape(v[0]) for v in values).most_common()}")

    print("== reserved prefix row ids: ver, vrev, evt")
    for table, col in ID_COLUMNS:
        if table in present:
            sql = f'SELECT {prefix_sql(col)} FROM "{table}"'
            print(f"{table}.{col}: {query(path, sql)[0]}")
    vec = sorted(t for t in present if t.startswith("vectors_") and t.endswith("_rowids"))
    for table in vec:
        sql = f'SELECT {prefix_sql("id")} FROM "{table}"'
        print(f"{table}.id: {query(path, sql)[0]}")

    print("== reserved prefix values of metadata node_id: ver, vrev, evt")
    for table, col in META_NODE_ID:
        if table in present:
            expr = f"json_extract(\"{col}\", '$.node_id')"
            sql = f'SELECT {prefix_sql(expr)} FROM "{table}" WHERE json_valid("{col}")'
            print(f"{table}.{col}: {query(path, sql)[0]}")
    for table in sorted(t for t in present if t.startswith("vectors_") and t.endswith("_auxiliary")):
        cols = [r[1] for r in query(path, f'PRAGMA table_info("{table}")') if r[1].startswith("value")]
        for col in cols:
            expr = f"json_extract(\"{col}\", '$.node_id')"
            sql = (f'SELECT {prefix_sql(expr)} FROM "{table}" '
                   f'WHERE typeof("{col}") = \'text\' AND json_valid("{col}")')
            print(f"{table}.{col}: {query(path, sql)[0]}")

    print("== version tables present:", sorted(present & set(VERSION_TABLES)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
