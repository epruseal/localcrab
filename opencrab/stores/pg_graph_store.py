"""
PostgreSQL-backed graph store — PG mode 4-store integration (graph axis).

STAGE 6b F4: the 15-method shared surface (upsert_node, get_node,
lookup_node_type, delete_node, upsert_edge, find_neighbors,
find_path, count_nodes, list_packs, find_by_relations, get_node_by_id,
export_nodes, export_edges, upsert_nodes_batch, upsert_edges_batch)
is inherited from ``_SqlGraphStoreBase``
(opencrab/stores/_sql_graph_base.py), parameterised by the POSTGRES
``SqlDialect`` (opencrab/stores/_sql_dialect.py). This module owns
connection/engine management, DDL bootstrap, and lifecycle (available/ping/
close) — see _sql_graph_base.py's module docstring for the adoption
contract.

TRAVERSAL: ``find_neighbors`` and ``find_path`` are the shared Python BFS of
    ``_SqlGraphStoreBase``, not a recursive CTE. ``find_neighbors`` reads each
    BFS level in batches, not with a round trip per frontier node or row
    (#937). A round trip per row once took the 3-hop hub query over its 100 ms
    gate (docs/vector-backends.md).

LIFECYCLE NOTE: close() disposes the engine only when this store created it
    from a DSN string. When an external SQLAlchemy Engine is injected, the
    caller owns its lifecycle and close() is a no-op (unlike
    LocalGraphStore.close(), which always closes its own connections).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any

from opencrab.common.graph_identity import (
    GraphPropertyValidationError,
    GraphSchemaMigrationRequired,
    _validate_json,
)
from opencrab.common.json_walk import has_nul
from opencrab.observability.db_errors import safe_error_text
from opencrab.stores._graph_common import IDENT_RE as _SCHEMA_IDENT_RE
from opencrab.stores._pg_data_dir import pack_write
from opencrab.stores._sql_dialect import POSTGRES
from opencrab.stores._sql_graph_base import (
    EDGE_IN_INDEX,
    EDGE_PACK_INDEX,
    GRAPH_STORE_SCHEMA,
    GraphTx,
    _SqlGraphStoreBase,
)

logger = logging.getLogger(__name__)


# The optional indexes (#822, #1033) and their key lists as ``pg_indexes.indexdef`` prints them.
_OPTIONAL_INDEX_KEYS = {
    EDGE_PACK_INDEX.name: "((properties ->> 'pack_id'::text))",
    EDGE_IN_INDEX.name: EDGE_IN_INDEX.expr,
}


def _is_optional_definition(name: str, definition: str | None) -> bool:
    """Whether a ``pg_indexes.indexdef`` is exactly the optional index ``name``.

    The JSON key is case and whitespace sensitive, so the text is not normalized.
    Only the schema name between the two parts varies.
    """
    text = definition or ""
    return text.startswith(f"CREATE INDEX {name} ON ") and text.endswith(
        f".{EDGE_PACK_INDEX.table} USING btree ({_OPTIONAL_INDEX_KEYS[name]})"
    )


class _CatalogTxAdapter:
    """Expose catalog ``execute`` through the guarded ``GraphTx`` surface."""

    def __init__(self, tx: GraphTx) -> None:
        self._tx = tx

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if isinstance(statement, str):
            sql = statement
        else:
            from sqlalchemy.sql.elements import TextClause

            if not isinstance(statement, TextClause):
                raise TypeError(f"unsupported catalog statement type: {type(statement)!r}")
            sql = statement.text
            if not isinstance(sql, str):
                raise TypeError("TextClause text must be str")
        return self._tx.execute(sql, params)


def _jsonb_value(value: Any) -> Any:
    if isinstance(value, float):
        if abs(value) >= 1e16:
            # JSONB expands the decimal exponent. int(value) uses the binary value instead.
            return int(Decimal(repr(value)))
        if value == 0:
            return 0.0
    if isinstance(value, Mapping):
        return {key: _jsonb_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonb_value(item) for item in value]
    return value


class PGGraphStore(_SqlGraphStoreBase):
    """PostgreSQL-backed graph store with the same interface as LocalGraphStore."""

    _dialect = POSTGRES
    refuses_nul = True

    @staticmethod
    def stored_form(properties: dict[str, Any]) -> dict[str, Any]:
        _validate_json(properties)
        stored = _jsonb_value(properties)
        if has_nul(stored):
            raise GraphPropertyValidationError("properties must not contain U+0000: PostgreSQL cannot store it")
        return stored

    def __init__(self, dsn_or_engine: Any, schema: str = "public", *, pg_uow: Any = None) -> None:
        if pg_uow is not None and pg_uow.active:
            raise RuntimeError("PG store cannot initialize inside a shared unit")
        if not _SCHEMA_IDENT_RE.match(schema):
            raise ValueError(f"Invalid schema identifier: {schema!r}")
        self._schema = schema
        self._available = False
        self._schema_state = "unconfigured"
        self._owns_engine = False
        self._graph_tx_state = threading.local()

        from sqlalchemy import text
        from sqlalchemy.engine import Engine

        self._text = text

        if isinstance(dsn_or_engine, Engine):
            self._engine = dsn_or_engine
        else:
            from sqlalchemy import create_engine

            from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args

            # hide_parameters(#888): 예외 문장과 로그에 바인드 매개변수를 싣지 않는다.
            self._engine = create_engine(normalize_pg_url(str(dsn_or_engine)), hide_parameters=True,
                                         connect_args=pg_connect_args(str(dsn_or_engine)))
            self._owns_engine = True

        if pg_uow is not None and pg_uow.engine is not self._engine:
            raise ValueError("PostgreSQL unit of work uses a different engine")
        self._pg_uow = pg_uow
        self._init_db()

    # ------------------------------------------------------------------
    # Connection helper
    # ------------------------------------------------------------------

    @contextmanager
    def _conn(self, write: bool = False):
        uow = getattr(self, "_pg_uow", None)
        if write and getattr(self, "_schema_state", None) == "unconfigured":
            # The constructor creates the tables. That binds no data directory (#947).
            cm = self._engine.begin()
        elif uow is not None:
            cm = uow.connection(write=write)
        else:
            cm = pack_write(self._engine, schema=self._schema) if write else self._engine.connect()
        with cm as conn:
            yield conn

    # ------------------------------------------------------------------
    # _SqlGraphStoreBase hooks
    # ------------------------------------------------------------------

    def _table(self, name: str) -> str:
        return f'"{self._schema}".{name}'

    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
        with self._conn() as conn:
            return conn.execute(self._text(sql), params).fetchall()

    def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None:
        with self._conn() as conn:
            return conn.execute(self._text(sql), params).fetchone()

    def _version_rows(self, build: Any, version: Any) -> list[Any]:
        """#882: the record line check and the search share one connection and
        one read snapshot. jsonb rejects malformed JSON, so one try is enough."""
        sql, params = build(False)
        with version.pg_snapshot() as conn:
            return conn.execute(self._text(sql), params).fetchall()

    def _is_malformed_json_error(self, exc: Exception) -> bool:
        # issue #415 section 5: jsonb rejects syntactically malformed JSON at
        # write time, so this error class is structurally unreachable on the
        # PG path -- placeholder only, never triggers a retry here.
        return False

    GRAPH_WRITE_NAMESPACE = 80480
    GRAPH_WRITE_KEY = 1

    def _run_graph_tx(self, callback: Callable[[GraphTx], Any], *, immediate: bool = False, exclusive: bool = False, snapshot_path: Path | None = None, read_only: bool = False) -> Any:
        if immediate or exclusive or snapshot_path is not None:
            raise ValueError("graph transaction options are SQLite-only")
        if self._graph_tx_is_active():
            raise RuntimeError("nested graph transaction is not allowed")
        self._set_graph_tx_active(True)
        try:
            # A read takes the same lock, so it sees no half-written graph. It binds no data directory (#947).
            with self._conn(write=not read_only) as conn:
                tx = GraphTx(conn, self._dialect, self._text)
                tx.execute(
                    "SELECT pg_advisory_xact_lock(:graph_write_namespace, :graph_write_key)",
                    {"graph_write_namespace": self.GRAPH_WRITE_NAMESPACE, "graph_write_key": self.GRAPH_WRITE_KEY},
                )
                return callback(tx)
        finally:
            self._set_graph_tx_active(False)

    def _lock_graph_rows(
        self,
        tx: GraphTx,
        node_ids: Any = (),
        edge_keys: Any = (),
    ) -> None:
        """Acquire node locks first, then edge locks in canonical order.

        The transaction-scoped admission lock in ``_run_graph_tx`` already
        serializes graph writers.  These row locks make the required lock
        phases explicit for PostgreSQL and protect future callers that add
        reads between enumeration and mutation.
        """
        nodes = sorted(set(node_ids), key=lambda value: str(value).encode("utf-8"))
        if nodes:
            placeholders, params = self._in_placeholders(nodes, "lock_node_")
            tx.fetchall(
                f"SELECT node_id FROM {self._table('graph_nodes')} "
                # PostgreSQL's database collation is not necessarily byte
                # order.  Use convert_to so every writer acquires the same
                # UTF-8 canonical order on every cluster locale.
                f"WHERE node_id IN ({placeholders}) ORDER BY convert_to(node_id, 'UTF8') FOR UPDATE",
                params,
            )
        edges = sorted(
            set(edge_keys),
            key=lambda key: tuple(part.encode("utf-8") for part in key),
        )
        if edges:
            conditions: list[str] = []
            params: dict[str, str] = {}
            for index, (from_id, relation, to_id) in enumerate(edges):
                names = (f"lock_edge_f_{index}", f"lock_edge_r_{index}", f"lock_edge_t_{index}")
                conditions.append(
                    f"(from_id=:{names[0]} AND relation=:{names[1]} AND to_id=:{names[2]})"
                )
                params.update(dict(zip(names, (from_id, relation, to_id), strict=True)))
            tx.fetchall(
                f"SELECT from_id, relation, to_id FROM {self._table('graph_edges')} "
                f"WHERE {' OR '.join(conditions)} ORDER BY convert_to(from_id, 'UTF8'), convert_to(relation, 'UTF8'), convert_to(to_id, 'UTF8') FOR UPDATE",
                params,
            )

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError(f"{type(self).__name__} is not available.")

    def _require_schema_available(self) -> None:
        if self._schema_state == "legacy_migration_required":
            raise GraphSchemaMigrationRequired("graph schema requires issue80 migration before writes")
        if self._schema_state == "partial_or_unknown":
            raise GraphSchemaMigrationRequired("graph schema is unavailable: migration required")
        if not self._available:
            raise RuntimeError(f"{type(self).__name__} is not available.")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _init_db(self) -> None:
        try:
            state = self._classify_schema()
            if state == "fresh":
                def bootstrap(tx: GraphTx):
                    # The initial classification was read-only and happened
                    # before admission. Reclassify on the admitted connection
                    # so a constructor that lost the race sees target and
                    # emits no DDL of its own.
                    state_after_lock = self._classify_schema(tx)
                    if state_after_lock == "target":
                        return
                    if state_after_lock != "fresh":
                        raise GraphSchemaMigrationRequired("graph schema is unavailable: migration required")
                    if self._schema != "public":
                        tx.execute(f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"')
                    for ddl in POSTGRES.render_ddl(GRAPH_STORE_SCHEMA, schema_name=self._schema):
                        tx.execute(ddl)
                    if self._classify_schema(tx) != "target":
                        raise GraphSchemaMigrationRequired("graph schema is unavailable: migration required")
                self._run_graph_tx(bootstrap)
                state = self._classify_schema()
            self._schema_state = "target" if state == "target" else ("legacy_migration_required" if state == "legacy" else "partial_or_unknown")
            self._available = state in {"target", "legacy", "partial"}
            logger.info("PGGraphStore initialised (schema=%s)", self._schema)
        except Exception as exc:
            self._available = False
            self._schema_state = (
                "partial_or_unknown" if isinstance(exc, GraphSchemaMigrationRequired) else "unavailable"
            )
            logger.warning("PGGraphStore init failed: %s", safe_error_text(exc))

    @staticmethod
    def _identity_schema(conn: Any, schema: str) -> str:
        """Check graph identity on a pinned connection without opening a store."""
        from sqlalchemy import text

        def primary_key(table: str) -> tuple[str, ...]:
            rows = conn.execute(text(
                "SELECT kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON tc.constraint_name=kcu.constraint_name AND tc.table_schema=kcu.table_schema "
                "AND tc.table_name=kcu.table_name WHERE tc.table_schema=:schema "
                "AND tc.table_name=:table AND tc.constraint_type='PRIMARY KEY' "
                "ORDER BY kcu.ordinal_position"
            ), {"schema": schema, "table": table}).fetchall()
            return tuple(r[0] for r in rows)

        nodes, edges = primary_key("graph_nodes"), primary_key("graph_edges")
        if nodes == ("node_id",) and edges == ("from_id", "relation", "to_id"):
            return "target"
        legacy = ("from_type", "from_id", "relation", "to_type", "to_id")
        if nodes == ("node_type", "node_id") and edges == legacy:
            return "legacy"
        return "partial"

    def _classify_schema(self, connection: Any | None = None) -> str:
        """Read-only startup classification of graph-owned objects."""
        if isinstance(connection, GraphTx):
            connection = _CatalogTxAdapter(connection)
        with self._engine.connect() if connection is None else nullcontext(connection) as conn:
            rows = conn.execute(self._text("SELECT table_name FROM information_schema.tables WHERE table_schema=:schema AND (table_name IN ('graph_nodes','graph_edges') OR table_name LIKE 'graph_nodes\\_%' OR table_name LIKE 'graph_edges\\_%')"), {"schema": self._schema}).fetchall()
            tables = {r[0] for r in rows}
            if any(name not in {"graph_nodes", "graph_edges"} for name in tables):
                return "partial"
            if not tables:
                return "fresh"
            if tables != {"graph_nodes", "graph_edges"}:
                return "partial"
            cols = {}
            for table in tables:
                cols[table] = conn.execute(self._text("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_schema=:schema AND table_name=:table ORDER BY ordinal_position"), {"schema": self._schema, "table": table}).fetchall()
            identity = self._identity_schema(conn, self._schema)
            target_meta_n = [(c.name, "text", "NO" if c.not_null else "YES") for c in GRAPH_STORE_SCHEMA.tables[0].columns]
            target_meta_e = [(c.name, "text", "NO") for c in GRAPH_STORE_SCHEMA.tables[1].columns]
            actual_n = [(r[0], r[1], r[2]) for r in cols["graph_nodes"]]
            actual_e = [(r[0], "jsonb" if r[1] in ("json", "jsonb") else r[1], r[2]) for r in cols["graph_edges"]]
            # PostgreSQL reports JSONB as ``jsonb`` and all text columns
            # as ``text`` through information_schema.
            target_meta_n[-1] = ("properties", "jsonb", "NO")
            target_meta_e[-1] = ("properties", "jsonb", "NO")
            if actual_n != target_meta_n or actual_e != target_meta_e:
                legacy_n = [("node_type", "text", "NO"), ("node_id", "text", "NO"), ("space_id", "text", "YES"), ("properties", "jsonb", "NO")]
                legacy_e = [("from_type", "text", "NO"), ("from_id", "text", "NO"), ("relation", "text", "NO"), ("to_type", "text", "NO"), ("to_id", "text", "NO"), ("properties", "jsonb", "NO")]
                if actual_n != legacy_n or actual_e != legacy_e:
                    return "partial"

            indexes = conn.execute(self._text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname=:schema AND tablename IN ('graph_nodes','graph_edges')"), {"schema": self._schema}).fetchall()
            secondary = []
            primary = 0
            for name, definition in indexes:
                # #822, #1033: an optional index may be present or absent. Another
                # definition under its name is refused.
                if name in _OPTIONAL_INDEX_KEYS:
                    if not _is_optional_definition(name, definition):
                        return "partial"
                    continue
                normalized = "".join((definition or "").lower().split())
                if "_pkey" in str(name).lower() or "primarykey" in normalized:
                    primary += 1
                else:
                    secondary.append(normalized)
            if primary != 2 or len(secondary) != 4:
                return "partial"
            required_fragments = ("graph_nodes", "graph_nodes", "graph_edges", "graph_edges")
            if not all(any(table in definition for definition in secondary) for table in required_fragments):
                return "partial"
            if not any("pack_id" in definition and "properties" in definition for definition in secondary):
                return "partial"
            if not any("space_id" in definition for definition in secondary):
                return "partial"
            if not any("from_id" in definition for definition in secondary):
                return "partial"
            if not any("to_id" in definition for definition in secondary):
                return "partial"
            # 판본 표가 남았는데 모든 그래프 보호 트리거가 사라진 경우도 거부한다.
            from opencrab.versions import pg_schema

            if not pg_schema.graph_triggers_ok(conn, self._schema):
                return "partial"
            if conn.execute(self._text("SELECT 1 FROM pg_constraint c JOIN pg_class r ON r.oid=c.conrelid JOIN pg_namespace n ON n.oid=r.relnamespace WHERE n.nspname=:schema AND r.relname IN ('graph_nodes','graph_edges') AND c.contype NOT IN ('p','n') LIMIT 1"), {"schema": self._schema}).fetchone():
                return "partial"
            if conn.execute(self._text("SELECT 1 FROM pg_policies WHERE schemaname=:schema AND tablename IN ('graph_nodes','graph_edges') LIMIT 1"), {"schema": self._schema}).fetchone():
                return "partial"
            if conn.execute(self._text("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:schema AND c.relname IN ('graph_nodes','graph_edges') AND (c.relrowsecurity OR c.relforcerowsecurity) LIMIT 1"), {"schema": self._schema}).fetchone():
                return "partial"
            # A view depends on a table through its rewrite rule.  Join
            # pg_depend's referenced object (refobjid), not the view's
            # own objid, so a harmless view mentioning graph_nodes is
            # classified as partial instead of slipping through.
            if conn.execute(self._text("SELECT 1 FROM pg_class v JOIN pg_namespace vn ON vn.oid=v.relnamespace JOIN pg_rewrite rw ON rw.ev_class=v.oid JOIN pg_depend d ON d.objid=rw.oid JOIN pg_class dep ON dep.oid=d.refobjid JOIN pg_namespace dn ON dn.oid=dep.relnamespace WHERE vn.nspname=:schema AND dn.nspname=:schema AND dep.relname IN ('graph_nodes','graph_edges') AND v.relkind IN ('v','m') AND v.relname NOT IN ('graph_nodes','graph_edges') LIMIT 1"), {"schema": self._schema}).fetchone():
                return "partial"
            return identity

    @property
    def schema_state(self) -> str:
        return self._schema_state

    @property
    def available(self) -> bool:
        return self._available

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(self._text("SELECT 1"))
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._owns_engine:
            try:
                self._engine.dispose()
            except Exception:
                pass
