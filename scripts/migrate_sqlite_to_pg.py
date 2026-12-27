#!/usr/bin/env python3
"""Migrate the local SQLite stores into a PostgreSQL PG-unified target.

The document, SQL, and vector stores have operational apply paths. The graph
store is limited to read-only source inspection; a graph apply attempt
raises ``GraphMigrationFixtureOnlyError`` before opening the target. To get
the graph in PostgreSQL, load the packs again (docs/migrations.md, section 7).

WHAT THIS DOES: copy of the document, SQL, and vector stores,
widening TEXT-JSON columns to JSONB and TEXT timestamps to TIMESTAMPTZ. Graph
selection is inspection-only. NO
re-embedding - the vector table's raw
float32 vectors are copied as-is from the source sqlite-vec (vec0) table. The
script writes each stored float with enough digits to restore the same float32
(``vec_to_json`` rounds to six decimals, so it is not used). If the source vec0 table has an
``embedding_bit`` column (VECTOR_ANN=binary backfill,
scripts/migrate_add_binary_quantization.py), it is IGNORED — PgVectorStore
has no binary 2-stage path (its HNSW index already serves global search at
p95 6.44ms, see docs/vector-backends.md, pgvector section).

SOURCE SAFETY: unlike migrate_add_binary_quantization.py (which rebuilds the
source table in place and therefore REQUIRES --backup-to), this script reads
the source SQLite files with SELECT statements. The doc_sources copy also sends
BEGIN and ROLLBACK to fix one read snapshot. The script issues no data write
against the source files. There is deliberately no --backup-to flag here.
Pass --verify to check the target after loading; a mismatch exits non-zero.
``--verify`` compares keys for SQL-store tables with a natural key and row counts
for the other tables in ``source_counts``. It skips a table that is absent from
the source. It does not compare helper rows.

IDEMPOTENCY: re-running is safe, but how differs by table.

SQL-store tables with a natural key upsert every row on every run
(``ON CONFLICT DO UPDATE``). They are deliberately NOT skipped when the target
row count already equals the source count: equal counts do not mean equal rows,
and a target initialised independently with one different user would otherwise
keep its own row while the source user is never copied — silently preserving
the wrong credentials. ``impact_records``/``lever_simulations`` have no natural
key (SERIAL id only, not FK-referenced elsewhere) so they cannot upsert; for
those two a *partial* target (count > 0 but != source count) is left untouched
and reported rather than blindly re-inserted, which would duplicate history.
Operators should inspect and clear them manually before re-running in that edge
case.

The doc_nodes and audit_log copies skip a table when the target row count
equals the source row count and the count is above zero. The vector copy keeps
its own equal-count skip. The doc_sources copy has no count skip. A copied
source whose helper row is absent in the source database ends with no target
helper row. A helper row is not copied as it is: its state is written as
complete only when the shared strict decoder and the stored text digest both
confirm it, and every other helper value is written as unknown.

SOURCE LAYOUT: a data directory that holds an authorized single SQLite root is the
source for every store (#973). The script holds the lifetime lock of the root and
reads through read-only connections. It refuses a root with version tables or with a
pack deletion that did not finish. ``packs.incarnation`` exists only in that layout and
is not copied.

SCHEMA CREATION: graph apply does not construct a target store. For the
document store this script imports and instantiates PgDocStore (its constructor
runs ensure-schema idempotently). For the vector table it deliberately does NOT
construct PgVectorStore before the bulk load (that would build the HNSW
index against an empty table and then maintain it incrementally on every
INSERT — much slower at scale than a bulk load followed by one index build).
Instead it replicates just the base-table DDL inline, bulk-loads, and only
THEN constructs PgVectorStore — whose ensure-schema idempotently creates the
HNSW index post-load, honouring the `maintenance_work_mem`/
`max_parallel_maintenance_workers` preflight settings already encoded in
pg_vector_store.py (this script does not duplicate those settings).

Usage:
    python scripts/migrate_sqlite_to_pg.py \\
        --data-dir /path/to/localcrab/data --pg-url postgresql://... \\
        [--only graph,doc,sql,vector] [--limit 1000] [--batch 1000] \\
        [--dry-run] [--verify]

    # Graph-only inspection is read-only; graph apply is fixture-only:
    python scripts/migrate_sqlite_to_pg.py \\
        --data-dir /path/to/localcrab/data --only graph --dry-run

    # Individual file overrides (e.g. ad-hoc backup copies with non-default
    # names) take precedence over --data-dir:
    python scripts/migrate_sqlite_to_pg.py --pg-url postgresql://... \\
        --vector-db /path/vectors-20260702-pre-ann.db \\
        --graph-db /path/graph-pgbench.db \\
        --doc-db /path/doc_store-pgbench.db --only graph,doc,vector --dry-run
"""

from __future__ import annotations

import argparse
import array
import contextlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import _migration_tables as mt

from opencrab.common.graph_identity import GraphMigrationFixtureOnlyError
from opencrab.config import expand_user_path
from opencrab.stores._source_integrity import (
    classify_integrity,
    complete_integrity,
    decode_integrity_value,
    unknown_integrity,
)
from opencrab.stores.pg_vector_store import (
    PgVectorStore,
    PgVectorTableMismatchError,
    check_vector_table,
)
from opencrab.stores.sqlite_vec_store import _is_vec0

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _migration_helper_state(text: str, raw: Any) -> str:
    """Return the helper JSON to write for one source row.

    Only a well-formed complete state whose digest matches ``text`` stays complete.
    Every other value, including a malformed or ambiguous one, becomes unknown.
    """
    value = decode_integrity_value(raw, encoded_json=True)
    complete, digest = classify_integrity(
        text, value, helper_present=True, legacy_complete=False
    )
    state = complete_integrity(digest) if complete and digest is not None else unknown_integrity()
    return json.dumps(state)



def _check_ident(name: str, what: str) -> str:
    """Table/schema names are f-string-interpolated into DDL/DML below (same
    pattern as pg_vector_store.py's _IDENT_RE) — reject anything that is not
    a plain identifier before it ever reaches SQL."""
    if not _IDENT_RE.match(name):
        raise ValueError(f"Unsafe {what}: {name!r}")
    return name


# ---------------------------------------------------------------------------
# Source (SQLite) readers
# ---------------------------------------------------------------------------


# 이 프로세스가 결속을 확인하고 수명 잠금을 쥔 single.db. ``_hold_single_source``만 채운다.
_held_single: str | None = None


def _single_source(data_dir: str) -> str:
    """데이터 폴더가 인가된 단일 root이면 그 ``single.db``, 다섯 파일이면 빈 글이다.

    설정의 STORAGE_MODE와 SINGLE_SQLITE_FILE은 보지 않는다. 원본은 늘 이 폴더의 SQLite다. 손상된 root는
    거부한다. 거부하지 않으면 폴더 밖에 남은 옛 벡터 파일을 원본으로 고른다.
    """
    from opencrab.stores._single_file import reject_single_root
    from opencrab.stores._single_layout import detected_single_file

    found = detected_single_file(data_dir)
    if not found:
        reject_single_root(data_dir)
    return found


@contextlib.contextmanager
def _hold_single_source(settings: Any, path: str) -> Iterator[None]:
    """단일 root의 결속과 원본 표를 확인하고 수명 잠금을 쥔 동안만 ``path``를 읽게 한다."""
    global _held_single
    from opencrab.stores.factory import hold_single_file

    source = settings.model_copy(update={"storage_mode": "sqlite", "vector_backend": "", "single_sqlite_file": path})
    with hold_single_file(source.at_folder(os.path.dirname(path))) as shared:
        if shared is None or shared.db_path != path:  # 판별한 뒤에 되돌리기가 시작되었다.
            raise RuntimeError("the data directory changed its layout; run the same command again")
        _held_single = path
        try:
            with contextlib.closing(_sqlite_conn(path)) as conn:
                _check_single_source(conn, Path(path).parent)
            yield
        finally:
            _held_single = None


def _check_single_source(conn: sqlite3.Connection, root: Path) -> None:
    from opencrab.stores.backup import (
        BackupError,
        _atomic_backup_operations,
        _require_no_delete_journals,
    )
    from opencrab.versions.errors import VersionMigrationUnsupportedError
    from opencrab.versions.schema import tables_present

    # #808 10.4: 판본 표를 모르는 도구는 판본 이력을 조용히 버리지 않는다.
    if tables_present(conn):
        raise VersionMigrationUnsupportedError("the source has version tables; this tool does not copy them")
    # 끝나지 않은 삭제는 일부만 지운 팩을 남긴다. 백업과 같은 조건으로 거부한다.
    try:
        _require_no_delete_journals(root)
        _atomic_backup_operations(conn)
    except BackupError as exc:
        raise RuntimeError(f"the source has a pack deletion that did not finish; run that deletion again first ({exc})") from exc


def _sqlite_conn(db_path: str) -> sqlite3.Connection:
    from opencrab.stores._single_file import reject_unmanaged_single_file

    if db_path == _held_single:
        conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
    else:
        reject_unmanaged_single_file(db_path)
        conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _vec_sqlite_conn(db_path: str) -> sqlite3.Connection:
    import sqlite_vec

    conn = _sqlite_conn(db_path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _fetch_batches(
    conn: sqlite3.Connection, sql: str, batch: int, limit: int | None
) -> Iterator[list[sqlite3.Row]]:
    if limit is not None:
        sql = f"{sql} LIMIT {int(limit)}"
    cur = conn.execute(sql)
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            return
        yield rows


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def _pg_count(pg_conn: Any, text: Any, table: str) -> int:
    try:
        row = pg_conn.execute(text(f"SELECT count(*) FROM {table}")).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# #144/#151 fail-closed guard — SQLStore may own a table that migrate_sql's
# SQL_TABLE_SPECS (scripts/_migration_tables.py) does not cover, e.g. a future
# 9th table added there and forgotten here. A run that completes without it
# silently drops that table's data while still printing RESULT: PASS —
# --verify would not catch it either, since it only re-checks tables already
# present in migrate_sql's own count map. Detect this BEFORE any work happens
# (dry-run included) and require an explicit opt-in to proceed. The set is
# derived (mt.unmigrated_tables), not a literal, so it stays empty as long as
# SQL_TABLE_SPECS matches what SQLStore actually creates.
# ---------------------------------------------------------------------------


def _sqlite_table_names(db_path: str) -> set[str]:
    """Real (non-internal) table names in a SQLite file, in lower case as SQLite compares them."""
    conn = _sqlite_conn(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        conn.close()
    return {r[0].lower() for r in rows if not r[0].startswith("sqlite_")}


# ---------------------------------------------------------------------------
# Per-store migration
# ---------------------------------------------------------------------------


def migrate_graph(
    db_path: str, engine: Any, schema: str, batch: int, limit: int | None, dry_run: bool
) -> dict[str, int]:
    raise GraphMigrationFixtureOnlyError("graph apply is fixture-only")


def inspect_graph_source(db_path: str) -> dict[str, Any]:
    """Return a complete, read-only graph source inventory.

    Graph apply is deliberately fixture-only; this helper is the production
    migration entry point for source inspection and never opens a target.
    """
    if not os.path.exists(db_path):
        return {"nodes": 0, "edges": 0, "duplicates": [], "mapping_required": [], "incomplete_endpoints": []}
    src = _sqlite_conn(db_path)
    try:
        tables = _sqlite_table_names(db_path)
        if not {"graph_nodes", "graph_edges"}.issubset(tables):
            return {"nodes": 0, "edges": 0, "duplicates": [], "mapping_required": [], "incomplete_endpoints": []}
        nodes = [dict(row) for row in src.execute("SELECT node_type, node_id, space_id, properties FROM graph_nodes")]
        edges = [dict(row) for row in src.execute("SELECT from_type, from_id, relation, to_type, to_id, properties FROM graph_edges")]
    finally:
        src.close()
    node_types: dict[str, set[str]] = {}
    for row in nodes:
        node_types.setdefault(str(row["node_id"]), set()).add(str(row["node_type"]))
    edge_types: dict[tuple[str, str, str], set[tuple[str, str]]] = {}
    for row in edges:
        key = (str(row["from_id"]), str(row["relation"]), str(row["to_id"]))
        edge_types.setdefault(key, set()).add((str(row["from_type"]), str(row["to_type"])))
    ids = set(node_types)
    duplicate_nodes = [{"node_id": k, "node_types": sorted(v)} for k, v in sorted(node_types.items()) if len(v) > 1]
    duplicate_edges = [{"edge_key": k, "endpoint_types": sorted(v)} for k, v in sorted(edge_types.items()) if len(v) > 1]
    incomplete = [
        {"edge_key": (r["from_id"], r["relation"], r["to_id"]), "missing": [i for i in (str(r["from_id"]), str(r["to_id"])) if i not in ids]}
        for r in edges if str(r["from_id"]) not in ids or str(r["to_id"]) not in ids
    ]
    return {
        "nodes": len(nodes), "edges": len(edges),
        "duplicates": duplicate_nodes + duplicate_edges,
        "mapping_required": duplicate_nodes,
        "incomplete_endpoints": incomplete,
    }


def migrate_doc(
    db_path: str, engine: Any, schema: str, batch: int, limit: int | None, dry_run: bool
) -> dict[str, int]:
    if not os.path.exists(db_path):
        print(f"# [doc] source not found, skipping: {db_path}")
        return {}

    if not dry_run:
        from opencrab.versions.pg_schema import reject_version_tables

        reject_version_tables(engine, schema)
    # #985: 거부나 실패로 끝나도 원본 연결을 닫는다.
    with contextlib.closing(_sqlite_conn(db_path)) as src:
        return _migrate_doc(src, engine, schema, batch, limit, dry_run)


def _migrate_doc(
    src: sqlite3.Connection, engine: Any, schema: str, batch: int, limit: int | None, dry_run: bool
) -> dict[str, int]:
    from sqlalchemy import text

    from opencrab.stores.pg_doc_store import PgDocStore

    counts = {
        "doc_nodes": _count(src, "doc_nodes"),
        "doc_sources": _count(src, "doc_sources"),
        "audit_log": _count(src, "audit_log"),
    }
    print(f"# [doc] source rows: {counts}")

    if dry_run:
        print(f"# [doc] dry-run: would upsert into \"{schema}\".doc_nodes/doc_sources/audit_log")
        return counts

    store = PgDocStore(engine, schema=schema)  # idempotent ensure-schema
    if not store.available:
        raise RuntimeError("PgDocStore is not available (connection failed).")
    t = f'"{schema}"'

    def _copy(table: str, cols: list[str], conflict_key: str, src_sql: str) -> int:
        with engine.begin() as conn:
            existing = _pg_count(conn, text, f"{t}.{table}")
        if existing == counts[table] and counts[table] > 0:
            print(f"# [doc] {table} already has {existing} rows == source — skip.")
            return 0
        casted = ", ".join(
            f"(:{c})::jsonb" if c in ("properties", "metadata", "details")
            else f"(:{c})::timestamptz" if c in ("updated_at", "ingested_at", "timestamp")
            else f":{c}"
            for c in cols
        )
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in conflict_key.split(","))
        sql = text(
            f"INSERT INTO {t}.{table} ({', '.join(cols)}) VALUES ({casted}) "
            f"ON CONFLICT ({conflict_key}) DO UPDATE SET {updates}"
        )
        copied = 0
        for rows in _fetch_batches(src, src_sql, batch, limit):
            params = [dict(r) for r in rows]
            with engine.begin() as conn:
                conn.execute(sql, params)
            copied += len(params)
        print(f"#   {table}: {copied} copied")
        return copied

    _copy(
        "doc_nodes",
        ["space", "node_id", "node_type", "properties", "updated_at"],
        "space, node_id",
        "SELECT space, node_id, node_type, properties, updated_at FROM doc_nodes",
    )
    source_sql = text(
        f"INSERT INTO {t}.doc_sources (source_id, text, metadata, ingested_at) "
        "VALUES (:source_id, :text, CAST(:metadata AS jsonb), CAST(:ingested_at AS timestamptz)) "
        "ON CONFLICT (source_id) DO UPDATE SET "
        "text=EXCLUDED.text, metadata=EXCLUDED.metadata, ingested_at=EXCLUDED.ingested_at"
    )
    helper_sql = text(
        f"INSERT INTO {t}.doc_source_integrity (source_id, source_integrity) "
        "VALUES (:source_id, CAST(:source_integrity AS jsonb)) "
        "ON CONFLICT (source_id) DO UPDATE SET source_integrity=EXCLUDED.source_integrity"
    )
    helper_delete_sql = text(f"DELETE FROM {t}.doc_source_integrity WHERE source_id=:source_id")
    # BEGIN is deferred: the first read after it fixes the snapshot.
    copied_sources = 0
    src.execute("BEGIN")
    try:
        source_helper_available = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_source_integrity'"
        ).fetchone() is not None
        if source_helper_available:
            source_query = (
                "SELECT s.source_id, s.text, s.metadata, s.ingested_at, "
                "i.source_id AS integrity_source_id, i.source_integrity "
                "FROM doc_sources AS s LEFT JOIN doc_source_integrity AS i "
                "ON i.source_id=s.source_id"
            )
        else:
            source_query = (
                "SELECT source_id, text, metadata, ingested_at, "
                "NULL AS integrity_source_id, NULL AS source_integrity FROM doc_sources"
            )
        for rows in _fetch_batches(src, source_query, batch, limit):
            source_rows = [
                {key: row[key] for key in ("source_id", "text", "metadata", "ingested_at")}
                for row in rows
            ]
            helper_rows = [
                {
                    "source_id": row["source_id"],
                    "source_integrity": _migration_helper_state(row["text"], row["source_integrity"]),
                }
                for row in rows
                if row["integrity_source_id"] is not None
            ]
            with engine.begin() as conn:
                conn.execute(source_sql, source_rows)
                conn.execute(helper_delete_sql, [{"source_id": row["source_id"]} for row in source_rows])
                if helper_rows:
                    conn.execute(helper_sql, helper_rows)
            copied_sources += len(source_rows)
    finally:
        src.rollback()
    print(f"#   doc_sources: {copied_sources} copied")
    _copy(
        "audit_log",
        ["event_id", "event_type", "subject_id", "details", "timestamp"],
        "event_id",
        "SELECT event_id, event_type, subject_id, details, timestamp FROM audit_log",
    )

    store.close()
    return counts


def _row_key(spec: mt.SqlTableSpec, row: sqlite3.Row) -> str | None:
    """Natural-key value for an error message, or None for the two tables that
    have no conflict_key — safe_error_text only accepts a declared
    conflict_key value in ``key=``, so there is nothing safe to pass there."""
    if spec.conflict_key is None:
        return None
    return ",".join(str(row[c]) for c in spec.conflict_key)


def _missing_source_keys(
    sql_db_path: str, engine: Any, text: Any, spec: mt.SqlTableSpec
) -> set[tuple]:
    """Source natural keys the target does not have.

    Compared as tuples, not as a joined string: ``('a,b', 'c')`` and
    ``('a', 'b,c')`` would collide and hide a real gap. Both key sets are read
    whole and diffed in Python rather than probing key by key -- one statement
    instead of one per row, and SQL equality would not match NULLs if a key
    column ever became nullable. Every conflict_key column is VARCHAR on
    PostgreSQL and TEXT on SQLite, so both sides come back as ``str``.
    """
    cols = ", ".join(spec.conflict_key or ())
    src = _sqlite_conn(sql_db_path)
    try:
        src_keys = {tuple(r) for r in src.execute(f"SELECT {cols} FROM {spec.name}")}
    finally:
        src.close()
    with engine.begin() as conn:
        dst_keys = {tuple(r) for r in conn.execute(text(f"SELECT {cols} FROM {spec.name}"))}
    return src_keys - dst_keys


def check_target_only_auth(engine: Any, sql_db_path: str) -> None:
    """Refuse a target holding credentials the source does not, before any write.

    Called from ``main()`` ahead of every per-store migration, not just from
    ``migrate_sql``: with the default ``--only`` the graph and doc stores are
    copied first, so a refusal raised inside ``migrate_sql`` would arrive after
    two target stores had already been modified -- and unlike the reverse
    direction, nothing here backs the target up.

    A target table that does not exist yet cannot hold anything, so its absence
    is simply not a finding.
    """
    from sqlalchemy import inspect, text

    if not os.path.exists(sql_db_path):
        return
    insp = inspect(engine)
    src = _sqlite_conn(sql_db_path)
    try:
        source_tables = _sqlite_table_names(sql_db_path)
        found: dict[str, list[str]] = {}
        for table in mt.AUTH_CREDENTIAL_TABLES:
            if not insp.has_table(table):
                continue
            spec = mt.SPEC_BY_NAME[table]
            assert spec.conflict_key is not None
            col = ", ".join(spec.conflict_key)
            src_keys: set[tuple] = set()
            if table in source_tables:
                src_keys = {tuple(r) for r in src.execute(f"SELECT {col} FROM {table}")}
            with engine.begin() as conn:
                dst_keys = {tuple(r) for r in conn.execute(text(f"SELECT {col} FROM {table}"))}
            extra = dst_keys - src_keys
            if extra:
                found[table] = [",".join(str(v) for v in k) for k in extra]
    finally:
        src.close()
    if found:
        raise mt.TargetOnlyAuthError(mt.target_only_report(found))


def _target_only_auth(engine: Any, text: Any, src: Any, source_tables: set[str]) -> dict[str, list[str]]:
    """Credential keys the PostgreSQL target has that the source does not.

    No local-identity exemption on this side: the target is a PostgreSQL
    deployment, not the source installation's own identity store, so an
    ``is_local`` user sitting there is exactly the credential this refuses to
    silently keep -- its tokens would authenticate as a local principal.

    ``users``/``api_tokens`` are checked even when the source lacks the table
    entirely; a source that does not know a table cannot vouch for rows in it.
    """
    found: dict[str, list[str]] = {}
    for table in mt.AUTH_CREDENTIAL_TABLES:
        key = mt.SPEC_BY_NAME[table].conflict_key
        assert key is not None
        col = ", ".join(key)
        src_keys: set[tuple] = set()
        if table in source_tables:
            src_keys = {tuple(r) for r in src.execute(f"SELECT {col} FROM {table}")}
        with engine.begin() as conn:
            dst_keys = {tuple(r) for r in conn.execute(text(f"SELECT {col} FROM {table}"))}
        extra = dst_keys - src_keys
        if extra:
            found[table] = [",".join(str(v) for v in k) for k in extra]
    return found


def migrate_sql(
    db_path: str,
    engine: Any,
    pg_url: str,
    batch: int,
    limit: int | None,
    dry_run: bool,
    allow_target_only_auth: bool = False,
) -> dict[str, int | None]:
    if not os.path.exists(db_path):
        print(f"# [sql] source not found, skipping: {db_path}")
        return {}

    if not dry_run:
        from opencrab.versions.pg_schema import reject_version_tables

        reject_version_tables(engine)
    with contextlib.closing(_sqlite_conn(db_path)) as src:
        return _migrate_sql(src, _sqlite_table_names(db_path), engine, pg_url, batch, limit, dry_run,
                            allow_target_only_auth, single=db_path == _held_single)


def _migrate_sql(
    src: sqlite3.Connection,
    source_tables: set[str],
    engine: Any,
    pg_url: str,
    batch: int,
    limit: int | None,
    dry_run: bool,
    allow_target_only_auth: bool,
    single: bool,
) -> dict[str, int | None]:
    from sqlalchemy import text

    from opencrab.stores.sql_store import SQLStore

    # None means "absent from source", not zero rows — keeps it out of the
    # int-count comparisons below (_pg_count etc.) and lets --verify report
    # [SKIP] instead of a false MISMATCH for a pre-#144 source.
    counts: dict[str, int | None] = {
        spec.name: _count(src, spec.name) if spec.name in source_tables else None
        for spec in mt.SQL_TABLE_SPECS
    }
    present_specs = [spec for spec in mt.SQL_TABLE_SPECS if counts[spec.name] is not None]
    absent = [spec.name for spec in mt.SQL_TABLE_SPECS if counts[spec.name] is None]
    print(f"# [sql] source rows: {counts}")
    if absent:
        print(f"# [sql] absent in source, not copied: {absent}")

    if dry_run:
        # No target engine exists in dry-run, so only the source side of the
        # column contract (resolve_columns rule 1) can be checked here — the
        # target-catalogue rules (2-4) need SQLStore's ensure-schema, which
        # only runs below, past this early return.
        for spec in present_specs:
            src_cols = set(mt.sqlite_columns(src, spec.name)) - spec.exclude_columns
            missing = spec.required_columns - src_cols
            if missing:
                raise mt.MigrationError(
                    f"source table {spec.name}: required column(s) {sorted(missing)} missing"
                )
        names = ",".join(spec.name for spec in present_specs)
        print(f"# [sql] dry-run: would insert into public.{{{names}}} (SQLStore DDL)")
        print("# [sql] dry-run: target schema not validated (no target engine in dry-run)")
        return counts

    # 검사한 대상에서만 등록부를 초기화한다. SQLStore가 URL과 엔진의 일치를 확인한다.
    store = SQLStore(url=pg_url, engine=engine)
    if not store.available:
        raise mt.MigrationError("SQLStore is not available (connection failed).")

    # Before the first INSERT, like the #144 guard and the corruption scan: a
    # target holding credentials the source never had would otherwise be left
    # working, with every source key present so the key comparison passes.
    if not allow_target_only_auth:
        target_only = _target_only_auth(engine, text, src, source_tables)
        if target_only:
            raise mt.TargetOnlyAuthError(mt.target_only_report(target_only))

    # Column lists and boolean/timestamp membership are derived once per table
    # here and reused for both the pre-scan and the copy below — deriving them
    # twice would let the two stages silently disagree. This also does the
    # schema validation (resolve_columns rules 1-4) for every present table
    # before any row is scanned or written. Reading the PG catalogue requires
    # SQLStore's ensure-schema above to have already run, or a fresh target
    # would fail rule 2 (no columns yet) and see zero boolean/timestamp
    # columns.
    copy_cols: dict[str, list[str]] = {}
    bool_cols: dict[str, set[str]] = {}
    ts_cols: dict[str, set[str]] = {}
    for spec in present_specs:
        src_cols = mt.sqlite_columns(src, spec.name)
        if single and spec.name == "packs":
            src_cols.remove("incarnation")  # 단일 파일의 쓰기 보호가 만드는 값이다. PostgreSQL에는 이 열이 없다.
        dst_cols, booleans, timestamps = mt.pg_typed_columns(engine, spec.name)
        cols = mt.resolve_columns(spec, src_cols, dst_cols)
        copy_cols[spec.name] = cols
        bool_cols[spec.name] = booleans & set(cols)
        ts_cols[spec.name] = timestamps & set(cols)

    # Full pre-scan of every boolean/timestamp value, over every present
    # table, before the first INSERT anywhere below — a corrupted value in the
    # last table must still abort with zero rows written to any sql-store
    # table (graph/doc already ran earlier in main() and are outside this
    # guarantee). A source write between this scan and the copy loop below
    # (TOCTOU) would weaken that guarantee, but the copy loop's own strict
    # conversion still refuses a newly-corrupted row rather than admitting it.
    for spec in present_specs:
        bools, timestamps = bool_cols[spec.name], ts_cols[spec.name]
        if not bools and not timestamps:
            continue
        cols = copy_cols[spec.name]
        src_sql = f"SELECT {', '.join(cols)} FROM {spec.name}"
        # --limit caps the scan the same as the copy below, but LIMIT without
        # ORDER BY does not guarantee the same row set between two separate
        # queries — acceptable because --limit is a smoke-test aid only.
        for rows in _fetch_batches(src, src_sql, batch, limit):
            for row in rows:
                key = _row_key(spec, row)
                for col in bools:
                    mt.to_pg_bool(row[col], table=spec.name, column=col, key=key)
                for col in timestamps:
                    mt.check_sqlite_timestamp(row[col], table=spec.name, column=col, key=key)

    def _copy_natural_key(spec: mt.SqlTableSpec) -> int:
        table = spec.name
        cols = copy_cols[table]
        bools = bool_cols[table]
        conflict_key = ", ".join(spec.conflict_key) if spec.conflict_key else None
        with engine.begin() as conn:
            existing = _pg_count(conn, text, table)
        if conflict_key is None and existing == counts[table] and counts[table] > 0:
            print(f"# [sql] {table} already has {existing} rows == source — skip.")
            return 0
        if existing > 0 and existing != counts[table] and conflict_key is None:
            print(
                f"! [sql] {table} has {existing} rows (partial, no natural key to upsert on); "
                f"source has {counts[table]}. Leaving untouched — inspect manually."
            )
            return 0
        placeholders = ", ".join(f":{c}" for c in cols)
        sql_str = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
        if conflict_key:
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in spec.conflict_key)
            sql_str += f" ON CONFLICT ({conflict_key}) DO UPDATE SET {updates}"
        sql = text(sql_str)
        tz_sql = text("SET LOCAL TIME ZONE 'UTC'")
        src_sql = f"SELECT {', '.join(cols)} FROM {table}"
        copied = 0
        for rows in _fetch_batches(src, src_sql, batch, limit):
            params = []
            for row in rows:
                p = dict(row)
                for col in bools:
                    p[col] = mt.to_pg_bool(p[col], table=table, column=col, key=_row_key(spec, row))
                params.append(p)
            try:
                with engine.begin() as conn:
                    # SET LOCAL, not SET: it reverts at transaction end, so it
                    # cannot leak the TZ interpretation onto this pooled
                    # connection when a later batch (or migrate_doc/
                    # migrate_vector, sharing the same engine) reuses it.
                    conn.execute(tz_sql)
                    conn.execute(sql, params)
            except Exception as exc:  # noqa: BLE001 -- must not leak row values (design section 7)
                # executemany failures cannot be attributed to a single row,
                # so key= is intentionally omitted here.
                print(f"! [sql] {table}: {mt.safe_error_text(exc, table=table)}")
                raise
            copied += len(params)
        print(f"#   {table}: {copied} copied")
        return copied

    for spec in present_specs:
        _copy_natural_key(spec)

    # Empty the connection pool of the engine that ``main`` shares between the
    # migrations. The next migration opens new connections on the same engine.
    if getattr(store, "_engine", None) is not None:
        store._engine.dispose()
    return counts


def migrate_vector(
    db_path: str,
    engine: Any,
    src_table: str,
    dst_table: str,
    dim: int,
    ef_search: int,
    batch: int,
    limit: int | None,
    dry_run: bool,
) -> dict[str, int]:
    if not os.path.exists(db_path):
        print(f"# [vector] source not found, skipping: {db_path}")
        return {}

    if not dry_run:
        from opencrab.versions.pg_schema import reject_version_tables

        reject_version_tables(engine)
    _check_ident(src_table, "vector-src-table")
    _check_ident(dst_table, "vector-dst-table")
    with contextlib.closing(_vec_sqlite_conn(db_path)) as src:
        # 벡터 표가 없어진 파일은 여는 앞에서 거부했다. 표식 표는 표를 만든 뒤에도 남을 수 있어 보지 않는다.
        if db_path == _held_single and not any(
            _is_vec0(row[0]) for row in src.execute("SELECT sql FROM sqlite_master WHERE type='table'")
        ):
            print("# [vector] the single file has no vector table yet, skipping")
            return {}
        return _migrate_vector(src, engine, src_table, dst_table, dim, ef_search, batch, limit, dry_run)


def _vector_text(blob: bytes) -> str:
    """A pgvector literal that restores the same float32 values."""
    return "[" + ",".join(map(repr, array.array("f", blob))) + "]"


def _migrate_vector(
    src: sqlite3.Connection,
    engine: Any,
    src_table: str,
    dst_table: str,
    dim: int,
    ef_search: int,
    batch: int,
    limit: int | None,
    dry_run: bool,
) -> dict[str, int]:
    from sqlalchemy import text

    src_count = _count(src, src_table)
    print(f"# [vector] source '{src_table}' rows: {src_count} (dim={dim})")

    if dry_run:
        print(f"# [vector] dry-run: would upsert into public.{dst_table} (raw float copy, no re-embed)")
        return {dst_table: src_count}

    # ---- base table only (no HNSW yet) — see module docstring rationale ----
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {dst_table} ("
                "node_id TEXT PRIMARY KEY, pack_id TEXT, "
                f"embedding vector({dim}) NOT NULL, document TEXT, metadata JSONB)"
            )
        )
        check_vector_table(conn, dst_table, dim)
        conn.execute(
            text(f"CREATE INDEX IF NOT EXISTS {dst_table}_pack_id_idx ON {dst_table} (pack_id)")
        )
        existing = _pg_count(conn, text, dst_table)

    copied = 0
    if existing == src_count and src_count > 0:
        print(f"# [vector] {dst_table} already has {existing} rows == source — skip bulk load.")
    else:
        insert_sql = (
            f"INSERT INTO {dst_table} (node_id, pack_id, embedding, document, metadata) "
            "VALUES %s ON CONFLICT (node_id) DO UPDATE SET "
            "pack_id = EXCLUDED.pack_id, embedding = EXCLUDED.embedding, "
            "document = EXCLUDED.document, metadata = EXCLUDED.metadata"
        )
        raw = engine.raw_connection()
        try:
            from psycopg2.extras import execute_values

            t0 = time.perf_counter()
            cur = raw.cursor()
            for rows in _fetch_batches(
                src,
                f"SELECT node_id, pack_id, embedding, document, metadata"
                f" FROM {src_table}",
                batch,
                limit,
            ):
                values = [
                    (r["node_id"], r["pack_id"], _vector_text(r["embedding"]), r["document"], r["metadata"] or "{}")
                    for r in rows
                ]
                execute_values(
                    cur,
                    insert_sql,
                    values,
                    template="(%s, %s, %s::vector, %s, %s::jsonb)",
                )
                raw.commit()
                copied += len(values)
                if copied % 5000 < batch:
                    rate = copied / max(time.perf_counter() - t0, 1e-6)
                    print(f"#   {dst_table}: {copied}/{src_count} ({rate:.0f} rows/s)")
            cur.close()
        finally:
            raw.close()
        print(f"#   {dst_table}: {copied} copied total")

    # ---- NOW build the HNSW index (post-load) via PgVectorStore ensure-schema ----
    def _unused_ef(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedding_function should not be invoked during migration.")

    store = PgVectorStore(
        engine,
        embedding_function=_unused_ef,
        dim=dim,
        collection_name=dst_table,
        ef_search=ef_search,
    )
    if not store.available:
        raise RuntimeError("PgVectorStore is not available (connection failed) after bulk load.")
    store.close()

    return {dst_table: src_count}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    # #985: 거부와 실패로 끝나도 엔진의 연결을 닫는다.
    with contextlib.ExitStack() as cleanup:
        return _main(cleanup)


def _main(cleanup: contextlib.ExitStack) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", type=expand_user_path, default=None, help="data directory: graph.db/doc_store.db/opencrab.db/vectors.db, or a single.db root")
    ap.add_argument("--graph-db", type=expand_user_path, default=None, help="override graph.db path")
    ap.add_argument("--doc-db", type=expand_user_path, default=None, help="override doc_store.db path")
    ap.add_argument("--sql-db", type=expand_user_path, default=None, help="override opencrab.db path")
    ap.add_argument("--vector-db", type=expand_user_path, default=None, help="override vectors.db path")
    ap.add_argument("--pg-url", default=None, help="target PostgreSQL DSN (default: settings.postgres_url)")
    ap.add_argument("--pg-schema", default="public", help="graph/doc target schema (default: public)")
    ap.add_argument(
        "--vector-src-table", default=None, help="source vec0 table (default: settings.vector_collection)"
    )
    ap.add_argument(
        "--vector-dst-table", default=None, help="target pgvector table (default: settings.embed_collection)"
    )
    ap.add_argument("--only", default="graph,doc,sql,vector", help="comma list of stores to migrate")
    ap.add_argument("--batch", type=int, default=1000)
    ap.add_argument("--limit", type=int, default=None, help="cap rows copied per table (smoke-test aid)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true", help="assert PG row counts == source after run")
    ap.add_argument(
        "--allow-target-only-auth",
        action="store_true",
        help="proceed even though the target holds users/api_tokens rows the "
        "source does not; without this flag such a target aborts the run, so a "
        "credential the source does not know about cannot silently keep working",
    )
    ap.add_argument(
        "--allow-unmigrated",
        action="store_true",
        help="proceed even though the source has SQLStore-owned table(s) this "
        "migration does not copy (excluded tables are listed in the final "
        "summary); without this flag such a source aborts the run",
    )
    args = ap.parse_args()

    from opencrab.config import get_settings

    settings = get_settings()
    data_dir = args.data_dir or settings.local_data_dir
    given = {"graph": args.graph_db, "doc": args.doc_db, "sql": args.sql_db, "vector": args.vector_db}
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if not only or only - given.keys():
        ap.error("--only takes graph, doc, sql and vector")
    try:
        # 고른 원본의 경로를 모두 따로 주었으면 폴더의 배치는 원본과 상관이 없다.
        single = "" if all(given[kind] for kind in only) else _single_source(data_dir)
    except RuntimeError as exc:
        print(f"! {exc}")
        return 2
    graph_db = args.graph_db or single or os.path.join(data_dir, "graph.db")
    doc_db = args.doc_db or single or os.path.join(data_dir, "doc_store.db")
    sql_db = args.sql_db or single or os.path.join(data_dir, "opencrab.db")
    vector_db = args.vector_db or single or os.path.join(data_dir, settings.vector_db_file)
    pg_url = args.pg_url or settings.postgres_url
    vector_src_table = args.vector_src_table or settings.vector_collection
    vector_dst_table = args.vector_dst_table or settings.embed_collection
    # #808 10.4: check every selected source before any work. A source that this script
    # does not hold must not fail only after an earlier store has already migrated.
    from opencrab.stores._single_file import reject_unmanaged_single_file

    sources = {"graph": graph_db, "doc": doc_db, "sql": sql_db, "vector": vector_db}
    for kind in only:
        if sources[kind] != single:
            reject_unmanaged_single_file(sources[kind])
    # Reject graph apply before target construction or credential probes.
    # Dry-run is read-only and uses ``inspect_graph_source`` below to report
    # whether an explicit identity mapping is needed.
    if "graph" in only and not args.dry_run:
        raise GraphMigrationFixtureOnlyError("graph apply is fixture-only")
    _check_ident(args.pg_schema, "pg-schema")
    # 따로 준 경로가 틀렸거나 폴더에 원본이 하나도 없으면, 옮기지 않은 것을 성공으로 알리지 않는다.
    absent = [sources[kind] for kind in sorted(only) if not os.path.exists(sources[kind])]
    if len(absent) == len(only) or any(given[kind] in absent for kind in only):
        print(f"! source not found: {', '.join(absent)}")
        return 2
    if single:
        try:
            cleanup.enter_context(_hold_single_source(settings, single))
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            print(f"! {exc}")
            return 2

    print(f"# data-dir : {data_dir}")
    # #713: scheme, user, host, port and database only. The password and the query string are not printed.
    from opencrab.observability.url_text import redacted_url

    print(f"# pg-url   : {redacted_url(pg_url)}")
    print(f"# only     : {sorted(only)}")
    print(f"# dry-run  : {args.dry_run}")
    if args.dry_run:
        # The target-only credential guard needs the target catalogue, which a
        # dry run never opens -- its PASS does not cover that check.
        print("# note     : dry-run does not check for target-only credentials")

    unmigrated: list[str] = []
    if "sql" in only and os.path.exists(sql_db):
        unmigrated = mt.unmigrated_tables(_sqlite_table_names(sql_db))
        if unmigrated and not args.allow_unmigrated:
            print(
                f"! source has SQLStore table(s) {unmigrated} that this "
                "migration does not copy — completing would silently drop "
                "that data while still reporting success. Pass "
                "--allow-unmigrated to proceed anyway (excluded tables will "
                "be listed in the final summary)."
            )
            return 2
        if unmigrated:
            print(f"# [sql] --allow-unmigrated: excluding {unmigrated} from migration")

    from sqlalchemy import create_engine

    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args

    try:
        engine = (
            create_engine(normalize_pg_url(pg_url), pool_pre_ping=True, hide_parameters=True,
                          connect_args=pg_connect_args(pg_url))
            if not args.dry_run
            else None
        )
    except Exception as exc:
        # #713: the class name only. A parse error can quote the URL, and with it the password.
        print(f"! --pg-url could not be used: {type(exc).__name__}")
        return 2
    if engine is not None:
        cleanup.callback(engine.dispose)
    if engine is not None and any(os.path.exists(sources[k]) for k in only & sources.keys()):
        # 판본 표는 복사하지 않는다. 원본이 모두 없으면 대상에 접속할 필요가 없다.
        from opencrab.versions.errors import VersionMigrationUnsupportedError
        from opencrab.versions.pg_schema import reject_version_tables

        try:
            reject_version_tables(engine, args.pg_schema)
        except VersionMigrationUnsupportedError as exc:
            print(f"! {exc}")
            return 2
        except Exception as exc:
            print(f"! version guard could not run: {mt.safe_error_text(exc)}")
            return 1

        # #947: 서비스가 쓰는 데이터베이스는 그 데이터 디렉터리에 묶여 있다. 이 스크립트는 write.lock을 잡지 않으므로
        # 다른 디렉터리에 묶인 대상에는 쓰지 않는다. 묶이지 않은 새 대상은 묶지 않고 채운다.
        from opencrab.stores import _pg_data_dir

        try:
            bound_to = _pg_data_dir.binding(engine, data_dir, args.pg_schema)["bound_to"]
        except Exception as exc:
            print(f"! data directory guard could not run: {mt.safe_error_text(exc)}")
            return 1
        if bound_to == "other":
            print(f"! {_pg_data_dir.DataDirMismatchError()}")
            return 2

    if engine is not None and "sql" in only and not args.allow_target_only_auth:
        try:
            check_target_only_auth(engine, sql_db)
        except mt.TargetOnlyAuthError as exc:
            print(f"! {mt.safe_error_text(exc)}")
            return 2
        except Exception as exc:
            # Not swallowed: a guard that cannot complete leaves the question
            # unanswered, and continuing would let migrate_graph/migrate_doc
            # write before migrate_sql re-runs the check -- exactly the partial
            # write this hoist exists to prevent. Failing here costs nothing,
            # since an unreachable target would fail on the next statement too.
            print(f"! credential guard could not run: {mt.safe_error_text(exc)}")
            return 1

    source_counts: dict[str, dict[str, int | None]] = {}
    try:
        if "graph" in only:
            if args.dry_run:
                inventory = inspect_graph_source(graph_db)
                source_counts["graph"] = {
                    "graph_nodes": int(inventory["nodes"]),
                    "graph_edges": int(inventory["edges"]),
                }
                print(f"# [graph] dry-run source inventory: {inventory}")
            else:
                source_counts["graph"] = migrate_graph(
                    graph_db, engine, args.pg_schema, args.batch, args.limit, args.dry_run
                )
        if "doc" in only:
            source_counts["doc"] = migrate_doc(
                doc_db, engine, args.pg_schema, args.batch, args.limit, args.dry_run
            )
        if "sql" in only:
            source_counts["sql"] = migrate_sql(
                sql_db,
                engine,
                pg_url,
                args.batch,
                args.limit,
                args.dry_run,
                args.allow_target_only_auth,
            )
        if "vector" in only:
            source_counts["vector"] = migrate_vector(
                vector_db,
                engine,
                vector_src_table,
                vector_dst_table,
                settings.embed_dim,
                settings.pg_ef_search,
                args.batch,
                args.limit,
                args.dry_run,
            )
    except PgVectorTableMismatchError as exc:
        print(f"! {exc}")
        return 1
    except mt.TargetOnlyAuthError as exc:
        # Same exit code as the #144 guard: both refuse before doing any work,
        # and both need an operator decision rather than a bug report.
        print(f"! {mt.safe_error_text(exc)}")
        return 2
    except Exception as exc:
        # Constraint names and SQLSTATE only: a driver message can quote the
        # row that failed, and one of those rows is a token hash.
        print(f"! migration failed: {mt.safe_error_text(exc)}")
        print("! the driver's own message is withheld — reproduce against the source to see it")
        return 1

    excluded_note = f" (excluded: {unmigrated})" if unmigrated else ""

    if args.dry_run:
        print(f"RESULT: PASS (dry-run, no writes){excluded_note}")
        return 0

    if args.verify:
        from sqlalchemy import text

        print("# --verify: comparing source vs PG row counts")
        mismatches = []
        with engine.begin() as conn:
            for group, tables in source_counts.items():
                for table, src_n in tables.items():
                    if group in ("graph",):
                        full_table = f'"{args.pg_schema}".{table}'
                    elif group == "doc":
                        full_table = f'"{args.pg_schema}".{table}'
                    else:
                        full_table = table
                    pg_n = _pg_count(conn, text, full_table)
                    if src_n is None:
                        # Absent from the source (pre-#144 or similar) is not
                        # a mismatch -- see _migration_tables docs.
                        print(f"#   {group}.{table}: source=absent pg={pg_n} [SKIP]")
                        if pg_n > 0:
                            print(
                                f"!   {group}.{table}: source is absent but the "
                                f"target already has {pg_n} row(s)"
                            )
                        continue
                    spec = mt.SPEC_BY_NAME.get(table) if group == "sql" else None
                    if spec is not None and spec.conflict_key:
                        # Upserting into a target that held rows of its own
                        # makes it a superset, so the count is informational
                        # here and the key set is what decides.
                        gap = _missing_source_keys(sql_db, engine, text, spec)
                        status = "OK" if not gap else "MISMATCH"
                        print(
                            f"#   {group}.{table}: source={src_n} pg={pg_n} "
                            f"missing_keys={len(gap)} [{status}]"
                        )
                        if gap:
                            mismatches.append((group, table, src_n, pg_n))
                        continue
                    status = "OK" if pg_n == src_n else "MISMATCH"
                    print(f"#   {group}.{table}: source={src_n} pg={pg_n} [{status}]")
                    if pg_n != src_n:
                        mismatches.append((group, table, src_n, pg_n))
        if mismatches:
            print(f"RESULT: FAIL ({len(mismatches)} mismatches)")
            return 5
        print(f"RESULT: PASS (source rows are all present in the target){excluded_note}")
        return 0

    print(f"RESULT: PASS (migration complete; pass --verify to assert row-count parity){excluded_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
