"""
Local graph store — SQLite-backed graph for local-only mode.

Adopter of ``_SqlGraphStoreBase`` (Stage 6b F3): the 15 shared graph-store
methods (upsert_node, get_node, lookup_node_type, delete_node, upsert_edge,
find_neighbors, find_path, count_nodes, list_packs,
find_by_relations, get_node_by_id, export_nodes, export_edges,
upsert_nodes_batch, upsert_edges_batch) now live in
``_sql_graph_base.py``, parameterised by ``SQLITE``. This module supplies the
SQLite-specific plumbing the base's adoption contract requires: connection
hooks (via ``_SqliteConnMixin``) and lifecycle (``__init__``/``_init_db``/
``available``/``ping``).

THREAD SAFETY: each thread gets its own sqlite3 connection (threading.local) —
    sharing one connection across threads corrupts even reads. WAL mode lets
    those per-thread connections read concurrently while a threading.Lock
    serialises writers so only one connection writes the file at a time
    (avoids SQLITE_BUSY). Reads take no lock.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencrab.common.graph_identity import GraphSchemaMigrationRequired
from opencrab.locking import StoreBootstrapLockTimeoutError
from opencrab.stores._json import parse_props  # noqa: F401 — re-exported for tests/callers
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sql_graph_base import (
    EDGE_IN_INDEX,
    EDGE_PACK_INDEX,
    GRAPH_STORE_SCHEMA,
    GraphTx,
    _SqlGraphStoreBase,
)
from opencrab.stores._sqlite_base import _SqliteConnMixin

logger = logging.getLogger(__name__)


def _sort_file_dir_writable() -> bool:
    """SQLite가 색인 정렬 파일을 둘 폴더가 있는가(#822). 순서는 ``os_unix.c``의 ``unixTempFileDir``다."""
    if os.name != "posix":
        return True
    candidates = (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp", ".")
    return any(path and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK) for path in candidates)


# 있어도 되고 없어도 되는 색인(#822, #1033)과 SQLite가 ``sqlite_master``에 두는 그 원문. JSON 경로는
# 대소문자와 공백을 구분하므로 다듬지 않고 그대로 비교한다.
_OPTIONAL_INDEX_SQL = {
    index.name: SQLITE.render_index(index).replace("IF NOT EXISTS ", "")
    for index in (EDGE_PACK_INDEX, EDGE_IN_INDEX)
}


class LocalGraphStore(_SqliteConnMixin, _SqlGraphStoreBase):
    """SQLite-backed graph store."""

    _dialect = SQLITE

    def __init__(self, db_path: str, *, shared: Any = None) -> None:
        os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else ".", exist_ok=True)
        self._available = False
        self._schema_state = "unconfigured"
        self._init_conn_state(db_path, shared)
        try:
            self._init_db()
        except BaseException as exc:
            # 일반 예외는 _init_db가 삼킨다. 중단(KeyboardInterrupt 등)이 생성자 밖으로 나가면
            # 등록한 공유 소유자를 풀지 않아 수명 잠금이 남는다(#671). 잠금 시간 초과는
            # _init_db가 이미 닫고 올렸으므로 다시 닫지 않는다(#578).
            if not isinstance(exc, StoreBootstrapLockTimeoutError):
                self.close()
            raise

    def _requested_owner(self, fallback=None):
        if self._shared._uow.delete_operation is None:
            return self._shared.require_requested_pack()
        return getattr(self._shared._uow, "requested_pack", None) or fallback

    def _single_properties(self, raw):
        from opencrab.common.graph_identity import parse_properties_object

        try:
            return parse_properties_object(raw), False
        except (ValueError, RecursionError) as exc:
            self._shared.mark_rollback_only()
            raise RuntimeError("graph ownership cannot be decoded") from exc

    def upsert_node(self, node_type, node_id, properties, space_id=None, *, return_receipt=False):
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                validated = self._shared._uow.validated_packs
                owner = properties.get("pack_id") if isinstance(properties, dict) else None
                row = conn.execute("SELECT properties FROM graph_nodes WHERE node_id=?", (node_id,)).fetchone()
                owners = [owner]
                if row is not None:
                    previous, corrupt = self._single_properties(row[0])
                    owners.append(None if corrupt else previous.get("pack_id"))
                requested = self._requested_owner(owner)
                if requested not in validated or any(not isinstance(item, str) or item != requested for item in owners):
                    self._shared.mark_rollback_only()
                    raise RuntimeError("graph node owner is not validated")
        return super().upsert_node(node_type, node_id, properties, space_id, return_receipt=return_receipt)

    def _reject_single_db_batch(self) -> None:
        if self._shared is None:
            return
        conn = self._shared.connection()
        marker = conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is not None:
            if self._shared.in_unit_of_work:
                self._shared.mark_rollback_only()
            raise RuntimeError("single SQLite graph batch scope is not validated")

    def upsert_nodes_batch(self, nodes, *, return_receipt=False):
        self._reject_single_db_batch()
        return super().upsert_nodes_batch(nodes, return_receipt=return_receipt)

    def upsert_edges_batch(self, edges, *, return_receipt=False):
        self._reject_single_db_batch()
        return super().upsert_edges_batch(edges, return_receipt=return_receipt)

    def update_nodes_batch(self, nodes, *, return_receipt=False):
        self._reject_single_db_batch()
        return super().update_nodes_batch(nodes, return_receipt=return_receipt)

    def update_edges_batch(self, edges, *, return_receipt=False):
        self._reject_single_db_batch()
        return super().update_edges_batch(edges, return_receipt=return_receipt)

    def update_node(
        self, node_id, expected_current_digest, new_type, new_properties, new_space_id=None, *, return_receipt=False,
    ):
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                owners = [new_properties.get("pack_id") if isinstance(new_properties, dict) else None]
                rows = conn.execute(
                    "SELECT properties FROM graph_nodes WHERE node_id=? "
                    "UNION ALL SELECT properties FROM graph_edges WHERE from_id=? OR to_id=?",
                    (node_id, node_id, node_id),
                ).fetchall()
                for row in rows:
                    properties, corrupt = self._single_properties(row[0])
                    owners.append(None if corrupt else properties.get("pack_id"))
                requested_owner = self._requested_owner(owners[0])
                validated = self._shared._uow.validated_packs
                if (not isinstance(requested_owner, str) or requested_owner not in validated
                        or any(owner != requested_owner for owner in owners)):
                    self._shared.mark_rollback_only()
                    raise RuntimeError("graph owner is not validated for the requested pack")
        return super().update_node(
            node_id, expected_current_digest, new_type, new_properties, new_space_id, return_receipt=return_receipt
        )

    def upsert_edge(self, from_type, from_id, relation, to_type, to_id, properties=None, *, return_receipt=False):
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                owners = [properties.get("pack_id") if isinstance(properties, dict) else None]
                row = conn.execute(
                    "SELECT properties FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?",
                    (from_id, relation, to_id),
                ).fetchone()
                if row is not None:
                    previous, corrupt = self._single_properties(row[0])
                    owners.append(None if corrupt else previous.get("pack_id"))
                requested = self._requested_owner(owners[0])
                if requested not in self._shared._uow.validated_packs or any(
                    not isinstance(owner, str) or owner != requested for owner in owners
                ):
                    self._shared.mark_rollback_only()
                    raise RuntimeError("graph edge owner is not validated")
        return super().upsert_edge(
            from_type, from_id, relation, to_type, to_id, properties, return_receipt=return_receipt
        )

    def update_edge(
        self, from_type, from_id, relation, to_type, to_id, properties=None, *,
        expected_current_digest, owner_pack_id, return_receipt=False,
    ):
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            requested = self._requested_owner(owner_pack_id) if marker is not None else owner_pack_id
            if marker is not None and (
                owner_pack_id != requested or owner_pack_id not in self._shared._uow.validated_packs
            ):
                self._shared.mark_rollback_only()
                raise RuntimeError("graph edge owner is not validated")
        return super().update_edge(
            from_type, from_id, relation, to_type, to_id, properties,
            expected_current_digest=expected_current_digest, owner_pack_id=owner_pack_id,
            return_receipt=return_receipt,
        )

    def delete_edge(self, from_id: str, relation: str, to_id: str, *, owner_pack_id: str) -> bool:
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            requested = self._requested_owner(owner_pack_id) if marker is not None else owner_pack_id
            if marker is not None and (
                owner_pack_id != requested or owner_pack_id not in self._shared._uow.validated_packs
            ):
                self._shared.mark_rollback_only()
                raise RuntimeError("graph edge owner is not validated")
        return super().delete_edge(from_id, relation, to_id, owner_pack_id=owner_pack_id)

    @staticmethod
    def _node_delete_owner_rows(conn, node_type: str, node_id: str) -> list:
        """Rows whose owner the single-file node delete guard checks.

        The guard in ``delete_node`` and the read-only ``node_delete_refusal``
        use this one query, so the two checks see the same rows.
        """
        return conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id=? AND node_type=? "
            "UNION ALL SELECT properties FROM graph_edges WHERE from_id=? OR to_id=?",
            (node_id, node_type, node_id, node_id),
        ).fetchall()

    def node_delete_refusal(self, node_type: str, node_id: str, pack_id: str) -> str | None:
        """Predict the single-file ``delete_node`` owner guard without a write unit.

        Return ``None`` if the guard does not apply or would allow the delete
        for ``pack_id``. Return ``"owner_unreadable"`` if a checked row has
        properties that the strict parser rejects. Return ``"owner_conflict"``
        if a checked row has another owner. The guard result is the same when a
        unit validates only ``pack_id`` and the rows do not change (#725). This
        method does not write data and does not change the rollback state. A
        call from a new thread can open and register a connection for that
        thread. It does not authorize a write.
        """
        if self._shared is None:
            return None
        from opencrab.common.graph_identity import parse_properties_object

        conn = self._shared.connection()
        marker = conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is None:
            return None
        conflict = False
        for (raw,) in self._node_delete_owner_rows(conn, node_type, node_id):
            try:
                owner = parse_properties_object(raw).get("pack_id")
            except (ValueError, RecursionError):
                return "owner_unreadable"
            if not isinstance(owner, str) or owner != pack_id:
                conflict = True
        return "owner_conflict" if conflict else None

    def delete_node(self, node_type: str, node_id: str) -> bool:
        if self._shared is not None and self._shared.in_unit_of_work:
            conn = self._shared.connection()
            marker = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                rows = self._node_delete_owner_rows(conn, node_type, node_id)
                validated = self._shared._uow.validated_packs
                requested = self._requested_owner(next(iter(validated)) if len(validated) == 1 else None)
                for row in rows:
                    previous, corrupt = self._single_properties(row[0])
                    owner = None if corrupt else previous.get("pack_id")
                    if not isinstance(owner, str) or owner != requested or owner not in validated:
                        self._shared.mark_rollback_only()
                        raise RuntimeError("graph owner is not validated")
        return super().delete_node(node_type, node_id)

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """search_nodes()'s keyword predicate (_sql_graph_base.py) matches
        via SQL ``LOWER(...) LIKE``, but SQLite's builtin ``LOWER()`` is
        ASCII-only -- a stored "FÜR" stays "FÜR" (issue #86 verifier
        finding), so it never matches a "für" keyword even though the
        keyword itself IS lowered (in Python, which IS Unicode-aware) before
        binding. Overriding the SQL ``lower`` function with Python's
        ``str.lower`` makes both sides of the comparison use the same
        Unicode-aware lowering -- matching what the OLD Python-only
        `keyword_search` did on both sides, and matching PG's already
        locale-aware ``LOWER()``, so both backends agree again.

        ``str(s).lower()``, not bare ``s.lower()`` (issue #86 2nd verifier
        finding): a non-string property value (e.g. ``{"name": 12345}``) hit
        this UDF and raised, which sqlite3 propagates as an
        ``OperationalError`` out of the whole query -- crashing
        ``search_nodes()`` for every node, not just the offending one. The
        builtin ``LOWER()`` it replaces silently coerces
        (``LOWER(123) = '123'``), and so do the OLD Python-only
        `keyword_search` (``str(val).lower()``) -- ``str(s).lower()`` here
        matches both instead of introducing a stricter behaviour."""
        conn.create_function("lower", 1, lambda s: None if s is None else str(s).lower())

    def _current_schema_state(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        """#691: 스키마가 target이면 잠금 경로도 DDL을 돌리지 않는다. 그 경로와 같은 속성 값을 돌려준다."""
        if self._classify_schema(conn) != "target":
            return None
        return {"_schema_state": "target", "_available": True}

    def _init_db(self) -> None:
        # #691: 결속을 검증한 단일 파일의 스키마가 최신이면 write.lock 없이 끝낸다.
        if self._lock_free_bootstrap():
            logger.info("LocalGraphStore initialised at %s", self._db_path)
            return
        # issue #141 항목 2: 분류(_classify_schema)와 DDL 실행 사이에 다른
        # 프로세스가 끼어들면 "fresh" 로 오판한 채 CREATE TABLE 을 겹쳐 실행할
        # 수 있다 — 분류부터 최종 가용성 판정까지 통째로 write.lock 안에서
        # 돈다(재진입 가능하므로 이미 락을 쥔 진입점 안에서도 안전).
        try:
            with self._bootstrap_lock():
                conn = self._conn  # 이 스레드 커넥션 생성 + WAL pragma 적용
                state = self._classify_schema(conn)
                if state == "fresh":
                    with self._tx(immediate=True) as tx_conn:
                        for ddl in (*SQLITE.render_ddl(GRAPH_STORE_SCHEMA), SQLITE.render_index(EDGE_IN_INDEX)):
                            tx_conn.execute(ddl)
                    state = self._classify_schema(conn)
                self._schema_state = "target" if state == "target" else ("legacy_migration_required" if state == "legacy" else "partial_or_unknown")
                # A connected legacy/partial database remains readable. Mutation
                # methods use the separate schema gate in the shared base.
                self._available = state in {"target", "legacy", "partial"}
            logger.info("LocalGraphStore initialised at %s", self._db_path)
        except StoreBootstrapLockTimeoutError:
            # #578: a busy write.lock is not a store defect. Raise it, so the
            # caller never keeps an unavailable store that nothing retries.
            self._available = False
            self.close()
            raise
        except Exception as exc:
            self._schema_state = "partial_or_unknown"
            logger.warning("LocalGraphStore init failed: %s", exc)

    # 엣지 팩 색인을 만들지 못했으면 참이다(#822). 새 객체는 다시 시도한다. 색인을 보았다는 사실은
    # 기억하지 않는다. 같은 작업 단위에서 만든 색인은 그 단위와 함께 되돌려질 수 있다.
    _edge_pack_index_failed = False

    def _run_mutation_tx(self, callback: Callable[[GraphTx], Any]) -> Any:
        """그래프 변경 하나를 실행한다. 엣지 팩 색인이 없으면 같은 쓰기 트랜잭션에서 먼저 만든다(#822).

        이 트랜잭션은 이미 쓰기 잠금을 쥐므로 생성에 따로 잠금이 필요 없다. 읽기만 하는 프로세스는 이
        DDL을 실행하지 않는다.
        """
        def body(tx: GraphTx) -> Any:
            if not self._edge_pack_index_failed:
                self._ensure_edge_pack_index(self._conn)
            return callback(tx)

        return super()._run_mutation_tx(body)

    def _ensure_edge_pack_index(self, conn: sqlite3.Connection) -> None:
        """열린 쓰기 트랜잭션에서 엣지 팩 색인이 없으면 만든다. 표 크기에 비례하는 시간이 한 번 든다.

        실패는 저장점까지만 되돌리고 호출자의 쓰기를 잇는다. 색인이 없어도 조회 결과는 같다. 손상 JSON
        행이 있으면 SQLite가 표현식 색인을 만들지 못한다. 입출력 오류나 중단처럼 SQLite가 트랜잭션 전체를
        되돌린 실패는 호출자의 쓰기 실패로 올린다. 어느 쪽이든 이 객체의 다음 쓰기는 다시 시도하지 않는다.
        정렬 파일을 둘 폴더가 없으면 큰 표에서 그런 실패가 나므로 아예 시도하지 않는다.

        단일 SQLite에서는 ``schema_version``이 바뀌어 FTS rowid 보호의 인증이 무효가 된다(#918). 다음 FTS
        쓰기가 색인마다 한 번 전체를 읽어 인증을 다시 만든다.
        """
        if self._schema_state != "target":
            return
        if conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='index' AND name=?", (EDGE_PACK_INDEX.name,)
        ).fetchone() is not None:
            return
        if not _sort_file_dir_writable():
            self._edge_pack_index_failed = True
            logger.warning("edge pack index not built (no writable temporary directory); pack edge reads scan the table")
            return
        conn.execute("SAVEPOINT edge_pack_index")
        try:
            conn.execute(SQLITE.render_index(EDGE_PACK_INDEX))
        except Exception as exc:
            self._edge_pack_index_failed = True
            logger.warning(
                "edge pack index not built (exception=%s); pack edge reads scan the table", type(exc).__name__
            )
            if not conn.in_transaction:
                raise
            conn.execute("ROLLBACK TO SAVEPOINT edge_pack_index")
            conn.execute("RELEASE SAVEPOINT edge_pack_index")
            return
        conn.execute("RELEASE SAVEPOINT edge_pack_index")

    @staticmethod
    def _edges_have_statistics(conn: sqlite3.Connection) -> bool:
        """``graph_edges``에 ``ANALYZE``의 통계가 있는가."""
        return conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='sqlite_stat1'"
        ).fetchone() is not None and conn.execute(
            "SELECT 1 FROM main.sqlite_stat1 WHERE tbl='graph_edges'"
        ).fetchone() is not None

    def set_incoming_edge_index(self, present: bool) -> bool:
        """들어오는 엣지 색인을 만들거나 지운다(#1033). 바꾼 것이 있으면 참이다.

        ``write.lock``과 트랜잭션 하나에서 한다. 끊기면 앞 상태로 돌아간다. 팩 하나의 쓰기가 아니므로 단일
        SQLite에서는 ``_tx()`` 대신 작업 단위를 직접 연다. 이 DDL은 FTS 색인을 건드리지 않으므로 유효했던
        rowid 보호의 인증(#918)을 이어 적는다.
        """
        from opencrab.stores import _fts_rowid_guard as rowid_guard
        from opencrab.stores._node_bm25_sqlite import FTS as NODE_FTS
        from opencrab.stores._source_fts_sqlite import FTS as SOURCE_FTS

        transaction = self._tx(immediate=True) if self._shared is None else self._shared.unit_of_work()
        with self._bootstrap_lock(), transaction as conn:
            if self._classify_schema(conn) != "target":
                raise GraphSchemaMigrationRequired("graph schema is not current")
            owner = conn.execute(
                "SELECT tbl_name FROM main.sqlite_master WHERE type='index' AND name=?", (EDGE_IN_INDEX.name,)
            ).fetchone()
            if owner is not None and owner[0] != "graph_edges":
                # 만드는 문장은 IF NOT EXISTS라서 아무것도 만들지 않고 끝난다. 지우는 문장은 남의 색인을 지운다.
                raise RuntimeError(f"another table has an index named {EDGE_IN_INDEX.name}")
            if (owner is not None) == present:
                return False
            if present and not _sort_file_dir_writable():
                raise RuntimeError("no writable temporary directory for the index sort")
            with rowid_guard.kept_over_ddl(conn, (SOURCE_FTS, NODE_FTS)):
                conn.execute(
                    SQLITE.render_index(EDGE_IN_INDEX) if present else f"DROP INDEX main.{EDGE_IN_INDEX.name}"
                )
                if present and self._edges_have_statistics(conn):
                    # 다른 색인에만 통계가 있거나 그 통계가 새 색인의 것보다 묵었으면 SQLite가 새 색인을 고르지
                    # 않을 수 있다. 병합 도구는 원본의 통계를 옮긴다. 그래서 표의 통계를 한 시점에서 다시 만든다.
                    conn.execute("ANALYZE main.graph_edges")
        return True

    def _classify_schema(self, conn: sqlite3.Connection) -> str:
        all_objects = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE type IN ('table','index','trigger','view')"
        ).fetchall()
        table_names = {r[1] for r in all_objects if r[0] == "table"}
        graph_tables = {"graph_nodes", "graph_edges"}
        # Staging, old-suffix, and half-renamed graph objects are recovery
        # residue, never a fresh database.  This also catches a graph-owned
        # table that is present without either canonical table.
        graph_prefixes = ("graph_nodes__", "graph_edges__", "graph_nodes_", "graph_edges_")
        if any(name.startswith(graph_prefixes) for name in table_names):
            return "partial"
        if not (table_names & graph_tables):
            graph_sql = " ".join((r[3] or "").lower() for r in all_objects if r[0] in ("trigger", "view"))
            if "graph_nodes" in graph_sql or "graph_edges" in graph_sql:
                return "partial"
            return "fresh"
        if table_names & graph_tables != graph_tables:
            return "partial"

        def table_info(name: str) -> tuple[tuple[tuple[Any, ...], ...], str]:
            rows = conn.execute(f"PRAGMA table_xinfo({name})").fetchall()
            # name, declared type, nullability, PK ordinal, default, hidden
            meta = tuple((r[1], (r[2] or "").upper(), int(r[3]), int(r[5]), r[4], int(r[6])) for r in rows)
            sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=:name", {"name": name}
            ).fetchone()
            return meta, (sql_row[0] or "") if sql_row else ""

        node_meta, node_sql = table_info("graph_nodes")
        edge_meta, edge_sql = table_info("graph_edges")

        def expected_meta(table: Any) -> tuple[tuple[Any, ...], ...]:
            out = []
            pk_ord = {name: ordinal for ordinal, name in enumerate(table.primary_key, 1)}
            for ordinal, column in enumerate(table.columns, 1):
                default = "'{}'" if column.default == "{}" else None
                out.append((column.name, "TEXT", int(column.not_null), pk_ord.get(column.name, 0), default, 0))
            return tuple(out)

        target_node = expected_meta(GRAPH_STORE_SCHEMA.tables[0])
        target_edge = expected_meta(GRAPH_STORE_SCHEMA.tables[1])
        legacy_node = (
            ("node_type", "TEXT", 1, 1, None, 0),
            ("node_id", "TEXT", 1, 2, None, 0),
            ("space_id", "TEXT", 0, 0, None, 0),
            ("properties", "TEXT", 1, 0, "'{}'", 0),
        )
        legacy_edge = (
            ("from_type", "TEXT", 1, 1, None, 0),
            ("from_id", "TEXT", 1, 2, None, 0),
            ("relation", "TEXT", 1, 3, None, 0),
            ("to_type", "TEXT", 1, 4, None, 0),
            ("to_id", "TEXT", 1, 5, None, 0),
            ("properties", "TEXT", 1, 0, "'{}'", 0),
        )

        # SQLite can report a PK column's nullability differently for some
        # historical table declarations.  The target renderer explicitly
        # declares every key column NOT NULL, so the metadata check remains
        # strict and rejects mixed or hand-edited schemas.
        def has_forbidden_table_objects(sql: str) -> bool:
            upper = sql.upper()
            return any(token in upper for token in ("CHECK", "REFERENCES", " UNIQUE", "WITHOUT ROWID", "STRICT"))

        if has_forbidden_table_objects(node_sql) or has_forbidden_table_objects(edge_sql):
            return "partial"
        if conn.execute("PRAGMA foreign_key_list(graph_nodes)").fetchall() or conn.execute("PRAGMA foreign_key_list(graph_edges)").fetchall():
            return "partial"

        def indexes_match() -> bool:
            expected = {"idx_nodes_pack", "idx_nodes_space", "idx_edges_from", "idx_edges_to"}
            actual: list[tuple[str, str, int, int, int, tuple[str | None, ...], str]] = []
            for table in graph_tables:
                rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
                for row in rows:
                    name, unique, origin, partial = row[1], int(row[2]), row[3], int(row[4])
                    if str(name).startswith("sqlite_autoindex"):
                        if origin != "pk" or unique != 1:
                            return False
                        continue
                    xinfo = conn.execute(f"PRAGMA index_xinfo({name})").fetchall()
                    columns = tuple(x[2] for x in sorted((x for x in xinfo if int(x[0]) >= 0 and x[2] is not None), key=lambda x: x[0]))
                    sql_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=:name", {"name": name}).fetchone()
                    actual.append((name, table, unique, partial, 0 if origin == "c" else 1, columns, (sql_row[0] or "") if sql_row else ""))
            if any(a[2] != 0 or a[3] != 0 or a[4] != 0 for a in actual):
                return False
            # #822, #1033: 선택 색인은 있어도 되고 없어도 된다. 그 이름의 정의가 다르면 거부한다.
            # 빼고 나서 필수 네 개를 따로 본다.
            if any(a[6] != _OPTIONAL_INDEX_SQL.get(a[0], a[6]) for a in actual):
                return False
            actual = [a for a in actual if a[0] not in _OPTIONAL_INDEX_SQL]
            if len(actual) != 4:
                return False
            matched: set[str] = set()
            for _name, table, _unique, _partial, _origin, columns, sql in actual:
                normalized = "".join(sql.lower().split())
                if table == "graph_nodes" and columns == ("space_id",):
                    matched.add("idx_nodes_space")
                elif table == "graph_nodes" and "json_extract(properties,'$.pack_id')" in normalized:
                    matched.add("idx_nodes_pack")
                elif table == "graph_edges" and columns == ("from_id",):
                    matched.add("idx_edges_from")
                elif table == "graph_edges" and columns == ("to_id",):
                    matched.add("idx_edges_to")
                else:
                    return False
            return matched == expected

        def dependency_tokens(sql: str) -> str:
            """Remove comments and string literals before view dependency scan."""
            out: list[str] = []
            i = 0
            while i < len(sql):
                if sql.startswith("--", i):
                    end = sql.find("\n", i + 2)
                    i = len(sql) if end < 0 else end
                    continue
                if sql.startswith("/*", i):
                    end = sql.find("*/", i + 2)
                    if end < 0:
                        return ""
                    i = end + 2
                    continue
                if sql[i] == "'":
                    i += 1
                    while i < len(sql):
                        if sql[i] == "'":
                            if i + 1 < len(sql) and sql[i + 1] == "'":
                                i += 2
                                continue
                            i += 1
                            break
                        i += 1
                    continue
                out.append(sql[i])
                i += 1
            return "".join(out)

        # Any trigger/view attached to or referring to either graph table is
        # graph-owned residue.  Unrelated objects in the same database are
        # intentionally ignored.  String literals are not dependencies, so a
        # documentation view containing the text "graph_nodes" stays unrelated.
        from opencrab.versions.schema import matches_expected_trigger

        for kind, _name, tbl_name, sql in all_objects:
            if kind not in ("trigger", "view"):
                continue
            # 판본 보호 트리거는 기대 목록과 문장이 같을 때만 그래프 소유 잔여물이 아니다(#808 계약 10.4절).
            if kind == "trigger" and matches_expected_trigger(str(_name), sql):
                continue
            text = dependency_tokens(sql or "").lower()
            if tbl_name in graph_tables or any(re.search(rf"\b{table}\b", text) for table in graph_tables):
                return "partial"

        target = node_meta == target_node and edge_meta == target_edge and indexes_match()
        if target:
            return "target"
        legacy = node_meta == legacy_node and edge_meta == legacy_edge
        # Legacy databases use the same four secondary indexes.  The primary
        # key is intentionally the only semantic distinction here.
        if legacy and indexes_match():
            return "legacy"
        return "partial"

    @property
    def schema_state(self) -> str:
        return self._schema_state

    def _require_schema_available(self) -> None:
        if self._schema_state == "legacy_migration_required":
            raise GraphSchemaMigrationRequired("graph schema requires issue80 migration before writes")
        if self._schema_state == "partial_or_unknown":
            raise GraphSchemaMigrationRequired("graph schema is unavailable: migration required")
        if not self._available:
            raise RuntimeError(f"{type(self).__name__} is not available.")

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError(f"{type(self).__name__} is not available.")

    def _run_graph_tx(self, callback: Callable[[GraphTx], Any], *, immediate: bool = False, exclusive: bool = False, snapshot_path: Path | None = None, read_only: bool = False) -> Any:
        """Run one graph callback on the writer connection.

        A graph snapshot is deliberately an executor concern.  It is made
        with SQLite's backup API while ``BEGIN IMMEDIATE`` and the mixin's
        writer lock are held, then installed with ``os.replace`` before the
        callback can mutate the live transaction.  The callback only gets
        ``GraphTx`` and therefore cannot accidentally write the destination
        connection or issue transaction controls itself.
        """
        if snapshot_path is not None and self._shared is not None and self._shared.in_unit_of_work:
            raise RuntimeError("graph snapshot cannot run inside a shared unit of work")
        if snapshot_path is not None and (not immediate or exclusive):
            raise ValueError("snapshot_path requires immediate=True")
        if immediate and exclusive:
            raise ValueError("immediate and exclusive transactions are mutually exclusive")
        if self._graph_tx_is_active():
            raise RuntimeError("nested graph transaction is not allowed")

        destination = None
        temporary = None
        destination_path: Path | None = None
        if snapshot_path is not None:
            destination_path = Path(snapshot_path)
            source_path = Path(self._db_path).absolute()
            if not destination_path.is_absolute() or destination_path.absolute() == source_path:
                raise ValueError("snapshot_path must be an absolute path different from the source")
            parent = destination_path.parent
            if not parent.is_dir():
                raise RuntimeError("graph snapshot creation failed")
            try:
                fd, temporary = tempfile.mkstemp(
                    prefix=f".{destination_path.name}.issue80-",
                    suffix=".tmp",
                    dir=str(parent),
                )
                os.close(fd)
                os.unlink(temporary)
                with self._tx(immediate=True) as source:
                    # The destination is intentionally not exposed to the
                    # callback.  Python's SQLite builds commonly block when
                    # ``Connection.backup`` is called on the connection that
                    # owns an active IMMEDIATE transaction.  Use the
                    # documented read-source fallback while the writer lock
                    # remains held; it calls the same backup API and copies
                    # the committed WAL state consistently.
                    destination = sqlite3.connect(temporary, timeout=0)
                    try:
                        read_source = sqlite3.connect(self._db_path, timeout=0)
                        try:
                            read_source.backup(destination)
                        except Exception as backup_exc:
                            raise RuntimeError("graph snapshot creation failed") from backup_exc
                        finally:
                            read_source.close()
                    except RuntimeError:
                        raise
                    except BaseException as exc:
                        raise RuntimeError("graph snapshot creation failed") from exc
                    try:
                        destination.close()
                    except Exception as close_exc:
                        raise RuntimeError("graph snapshot creation failed") from close_exc
                    destination = None
                    try:
                        os.replace(temporary, destination_path)
                    except Exception as exc:
                        raise RuntimeError("graph snapshot creation failed") from exc
                    temporary = None
                    self._set_graph_tx_active(True)
                    try:
                        return callback(GraphTx(source, self._dialect))
                    finally:
                        self._set_graph_tx_active(False)
            finally:
                if destination is not None:
                    try:
                        destination.close()
                    except Exception:
                        pass
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass

        self._set_graph_tx_active(True)
        try:
            with self._tx(immediate=immediate, exclusive=exclusive) as source:
                return callback(GraphTx(source, self._dialect))
        finally:
            self._set_graph_tx_active(False)

    @property
    def available(self) -> bool:
        return self._available

    def ping(self) -> bool:
        try:
            assert self._conn
            self._conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # _SqlGraphStoreBase hooks
    # ------------------------------------------------------------------

    def _table(self, name: str) -> str:
        return name

    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        return self._conn.execute(sql, params).fetchall()

    def _fetch_one(self, sql: str, params: dict[str, Any]) -> tuple | None:
        return self._conn.execute(sql, params).fetchone()

    # issue #415: exact message match, not a substring check -- a column
    # name that happens to contain "malformed json" raises a DIFFERENT
    # OperationalError ("no such column: ...") that must not be mistaken
    # for this one and silently retried.
    _SQLITE_MALFORMED_JSON_MESSAGES = frozenset({"malformed JSON"})

    def _is_malformed_json_error(self, exc: Exception) -> bool:
        return (
            isinstance(exc, sqlite3.OperationalError)
            and str(exc) in self._SQLITE_MALFORMED_JSON_MESSAGES
        )

    # ``_require_available`` is inherited from ``_SqliteConnMixin``.
