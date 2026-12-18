"""PostgreSQL 판본 운영 명령(#881, #847 A, #811 6.3절, 6.4절, 8.2절, 8.4절).

``admin``의 명령이 PostgreSQL 배치(``storage_mode = pg``, 벡터 pgvector)에서 이 모듈을 부른다. 판본 표,
등록부, 벡터가 한 DB의 한 스키마에 있어야 한다(S-09).

쓰기 명령(설치, 해제, epoch 갱신)은 한 트랜잭션이다. 먼저 같은 DB의 다른 클라이언트 세션을 본다. 이 검사는
정비 구간(#811 6.0절)의 보조 확인이며 정지 절차를 대신하지 않는다. 검사 뒤 접속한 세션은 막지 못한다. 그
다음 짧은 ``lock_timeout`` 아래에서 기존 표를 정해진 순서로 잠근다. 잠금 시간 초과와 교착은 전체 되돌림과
``retry``다. 출력은 상태, 건수, digest, id, 접속 이름뿐이다.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from opencrab.versions import admin, pg_schema
from opencrab.versions import schema as vschema
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError

# 설치와 해제가 잡는 기존 표의 잠금 순서(#811 6.3절 5번). 벡터 표는 이 뒤, ``packs``는 마지막이다.
LOCK_ORDER = ("graph_nodes", "graph_edges", "doc_sources", "doc_source_integrity", "doc_nodes", "ontology_nodes")
LOCK_TIMEOUT_MS = 3000
_RETRY_CODES = ("55P03", "40P01")  # lock_not_available, deadlock_detected

# 시험 지점. 제품 코드는 값을 넣지 않는다.
# ``session_pids``: 세션 검사가 보는 세션을 이 pid로 한정한다. 같은 시험 DB를 쓰는 다른 시험 프로세스를 뺀다.
session_pids: set[int] | None = None
# ``phase_hook``: 단계 이름(``after_session_check``)마다 부른다. I-T17의 검사 뒤 접속 대조군이 쓴다.
phase_hook: Callable[[str], None] | None = None

_ROW_ID_COLUMNS = (("graph_nodes", "node_id", "properties"), ("graph_edges", "from_id", "properties"),
                   ("graph_edges", "to_id", "properties"), ("doc_nodes", "node_id", "properties"),
                   ("ontology_nodes", "node_id", None), ("doc_sources", "source_id", "metadata"),
                   ("doc_source_integrity", "source_id", None))
_SOURCE_TABLES = ("doc_sources", "doc_source_integrity")
_SPACED = ("doc_nodes", "ontology_nodes")
_METADATA = (("doc_sources", "source_id", "metadata"), ("graph_nodes", "node_id", "properties"),
             ("doc_nodes", "node_id", "properties"))


@dataclass
class PgTarget:
    """판본 운영 명령의 대상. ``schema``는 저장소 스키마, ``vector_table``은 설정한 벡터 컬렉션 표다."""

    engine: Any
    schema: str = "public"
    vector_table: str | None = None
    owns_engine: bool = False

    def __post_init__(self) -> None:
        pg_schema.require_ident(self.schema)
        if self.vector_table is not None:
            self.vector_table = pg_schema.require_ident(self.vector_table).lower()

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()


def is_pg(settings: Any) -> bool:
    return getattr(settings, "storage_mode", None) == "pg"


def target(settings: Any) -> PgTarget:
    """설정의 PostgreSQL 대상. 벡터 백엔드가 pgvector가 아니면 판본 표와 벡터가 한 DB가 아니다."""
    if getattr(settings, "vector_backend_resolved", None) != "pgvector":
        raise AdminError("unsupported_backend", "PostgreSQL version admin needs the pgvector vector backend",
                         RC_UNSUPPORTED)
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args

    url = settings.postgres_url
    # 풀이 없는 엔진이다. 앞 단계의 쉬는 연결이 세션 검사에 다른 세션으로 보이지 않는다.
    engine = create_engine(normalize_pg_url(url), poolclass=NullPool, hide_parameters=True,
                           connect_args=pg_connect_args(url))
    return PgTarget(engine, "public", settings.embed_collection, owns_engine=True)


@contextlib.contextmanager
def opened(settings: Any) -> Iterator[PgTarget]:
    t = target(settings)
    try:
        yield t
    finally:
        t.close()


def _text(sql: str) -> Any:
    from sqlalchemy import text

    return text(sql)


class PgDb(admin.Db):
    """검증 질의 실행기(PostgreSQL). 연결의 검색 경로는 저장소 스키마다."""

    def __init__(self, conn: Any, schema: str, vector_schema: str | None) -> None:
        super().__init__(conn)
        self.schema = schema
        self.vector_schema = vector_schema

    def cursor(self, sql: str, params: dict[str, Any] | None = None) -> tuple[list[str], Any]:
        res = self.conn.execute(_text(sql), params or {})
        return list(res.keys()), res

    def packs_columns(self) -> set[str]:
        return {r[0] for r in self.rows(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = 'packs'",
            {"s": self.schema})}

    def digest_columns(self, tables: list[str]) -> dict[str, str]:
        # 드라이버가 JSONB 숫자를 float로 반올림하기 전에 서버에서 텍스트로 변환한다.
        # SELECT *의 열 순서와 이름, 다른 열의 자료형은 유지한다.
        rows = self.rows(
            "SELECT c.relname, a.attname, a.atttypid = 'jsonb'::regtype "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relname = ANY(:tables) AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY c.relname, a.attnum",
            {"s": self.schema, "tables": tables},
        )
        columns: dict[str, list[str]] = {}
        for table, name, is_jsonb in rows:
            col = pg_schema.quoted(name)
            columns.setdefault(table, []).append(f"CAST({col} AS text) AS {col}" if is_jsonb else col)
        return {table: ", ".join(cols) for table, cols in columns.items()}

    def vector_sql(self, table: str) -> str:
        # 임베딩은 pgvector의 이진 표현 바이트로 digest한다(#811 8.4절).
        send = f'"{self.vector_schema}".vector_send(embedding)' if self.vector_schema else "embedding::text"
        return (f"SELECT node_id, pack_id, {send}, document, CAST(metadata AS text) FROM {table} "  # noqa: S608
                "WHERE node_id = :sid")


def _vector_schema(conn: Any) -> str | None:
    row = conn.execute(_text("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                             "WHERE e.extname = 'vector'")).fetchone()
    return None if row is None else str(row[0])


def _table_exists(conn: Any, schema: str, table: str) -> bool:
    return conn.execute(_text("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                              "WHERE n.nspname = :s AND c.relname = :t AND c.relkind = 'r'"),
                        {"s": schema, "t": table}).fetchone() is not None


def _vector_columns_ok(conn: Any, schema: str, table: str) -> bool:
    cols = {r[0]: tuple(r[1:]) for r in conn.execute(_text(
        "SELECT a.attname, y.typname, a.attnotnull, EXISTS (SELECT 1 FROM pg_constraint k "
        "WHERE k.conrelid=c.oid AND k.contype='p' AND k.conkey=ARRAY[a.attnum]) "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_type y ON y.oid = a.atttypid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :s AND c.relname = :t AND a.attnum > 0 AND NOT a.attisdropped "
        "AND (y.typnamespace = 'pg_catalog'::regnamespace OR y.typnamespace = "
        "(SELECT extnamespace FROM pg_extension WHERE extname = 'vector'))"), {"s": schema, "t": table})}
    return cols == {
        'node_id': ('text', True, True), 'pack_id': ('text', False, False), 'embedding': ('vector', True, False),
        'document': ('text', False, False), 'metadata': ('jsonb', False, False),
    }


# ---------------------------------------------------------------------------
# 세션 검사와 잠금
# ---------------------------------------------------------------------------


def other_sessions(conn: Any) -> dict[str, int]:
    """같은 DB의 다른 클라이언트 세션의 접속 이름별 수."""
    rows = conn.execute(_text(
        "SELECT pid, COALESCE(application_name, '') FROM pg_stat_activity WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() AND backend_type = 'client backend'")).fetchall()
    names: Counter[str] = Counter()
    for pid, name in rows:
        if session_pids is not None and int(pid) not in session_pids:
            continue
        names[str(name)] += 1
    return dict(sorted(names.items()))


def _require_no_sessions(conn: Any) -> None:
    from opencrab.stores._pg_url import application_name

    sessions = other_sessions(conn)
    if not sessions:
        return
    mine = application_name()
    if any(name != mine for name in sessions):
        raise AdminError("old_sessions_present", "sessions other than the current code are connected",
                         sessions=sessions)
    raise AdminError("sessions_present", "other sessions are connected; stop the services first",
                     sessions=sessions)


def _phase(name: str) -> None:
    if phase_hook is not None:
        phase_hook(name)


def _lock(conn: Any, t: PgTarget) -> None:
    conn.execute(_text(f"SET LOCAL lock_timeout = '{int(LOCK_TIMEOUT_MS)}ms'"))
    for table in LOCK_ORDER:
        if _table_exists(conn, t.schema, table):
            conn.execute(_text(f'LOCK TABLE "{t.schema}".{table} IN SHARE ROW EXCLUSIVE MODE'))
    if t.vector_table is not None and _table_exists(conn, t.schema, t.vector_table):
        conn.execute(_text(f'LOCK TABLE "{t.schema}".{t.vector_table} IN SHARE ROW EXCLUSIVE MODE'))
    conn.execute(_text(f'LOCK TABLE "{t.schema}".packs IN ACCESS EXCLUSIVE MODE'))


def _retry_code(exc: BaseException) -> str | None:
    code = getattr(getattr(exc, "orig", None), "pgcode", None)
    return code if code in _RETRY_CODES else None


@contextlib.contextmanager
def _write_tx(t: PgTarget, *, lock: bool = True) -> Iterator[Any]:
    """세션 검사, 단계 지점, 잠금을 거친 쓰기 트랜잭션. 잠금 시간 초과와 교착은 ``retry``다."""
    from sqlalchemy.exc import DBAPIError

    try:
        with t.engine.connect() as conn, conn.begin():
            pg_schema.bind_path(conn, t.schema)
            if not _table_exists(conn, t.schema, "packs"):
                raise AdminError("unsupported_layout", "the schema has no pack registry", RC_UNSUPPORTED)
            _require_no_sessions(conn)
            _phase("after_session_check")
            if lock:
                _lock(conn, t)
            yield conn
    except DBAPIError as exc:
        code = _retry_code(exc)
        if code is None:
            raise
        raise AdminError("retry", "a lock was not available; stop the remaining writers and run again",
                         sqlstate=code) from exc


@contextlib.contextmanager
def _read_tx(t: PgTarget) -> Iterator[Any]:
    with t.engine.connect() as conn:
        conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        with conn.begin():
            pg_schema.bind_path(conn, t.schema)
            yield conn


# ---------------------------------------------------------------------------
# 예약 접두사(#811 6.1절)
# ---------------------------------------------------------------------------


def _owned_node(col: str, table: str) -> str:
    owned = (f"({col} IN (SELECT content_id FROM content_revisions) "
             f"OR {col} IN (SELECT logical_id FROM logical_targets))")
    if table in _SPACED:
        owned = f"({owned} AND {table}.space = (SELECT g.space_id FROM graph_nodes g WHERE g.node_id = {col}))"
    return owned


def _owned_source(col: str) -> str:
    return f"{col} IN (SELECT source_id FROM content_sources)"


def reserved_counts(conn: Any, t: PgTarget, *, owned: bool) -> dict[str, Any]:
    """예약 접두사 두 범위를 센다. ``owned``면 판본 표가 소유한 행을 뺀 일반 행만 센다."""
    row_ids: dict[str, int] = {}
    row_packs: Counter[str] = Counter()
    metadata: Counter[str] = Counter()
    present = {table for table, _c, _j in _ROW_ID_COLUMNS if _table_exists(conn, t.schema, table)}

    def count(table: str, col: str, pack_expr: str, owner: str | None) -> None:
        where = vschema.reserved_sql(f"{table}.{col}")
        if owned and owner is not None:
            where += f" AND NOT {owner}"
        total = 0
        for pack, n in conn.execute(_text(f"SELECT {pack_expr}, count(*) FROM {table} WHERE {where} GROUP BY 1")):  # noqa: S608
            row_packs["unknown" if pack is None else str(pack)] += int(n)
            total += int(n)
        row_ids[f"{table}.{col}"] = total

    for table, col, js in _ROW_ID_COLUMNS:
        if table not in present:
            continue
        pack = "NULL" if js is None else f"({table}.{js} ->> 'pack_id')"
        owner = _owned_source(f"{table}.{col}") if table in _SOURCE_TABLES else _owned_node(f"{table}.{col}", table)
        count(table, col, pack, owner)
    vt = t.vector_table
    meta_tables = [(tb, c, j) for tb, c, j in _METADATA if tb in present]
    if vt is not None and _vector_columns_ok(conn, t.schema, vt) and _table_exists(conn, t.schema, vt):
        count(vt, "node_id", f"{vt}.pack_id", _owned_source(f"{vt}.node_id"))
        meta_tables.append((vt, "node_id", "metadata"))
    for table, col, js in meta_tables:
        where = vschema.reserved_sql(f"({table}.{js} ->> 'node_id')")
        if owned:
            owner = (_owned_source(f"{table}.{col}") if table in _SOURCE_TABLES or table == vt
                     else _owned_node(f"{table}.{col}", table))
            where += f" AND NOT {owner}"
        for pack, n in conn.execute(_text(
                f"SELECT ({table}.{js} ->> 'pack_id'), count(*) FROM {table} WHERE {where} GROUP BY 1")):  # noqa: S608
            metadata[str(pack)] += int(n)
    return {"row_ids": row_ids, "row_ids_total": sum(row_ids.values()),
            "row_ids_by_pack": dict(sorted(row_packs.items())), "metadata_by_pack": dict(sorted(metadata.items())),
            "metadata_total": sum(metadata.values()), "metadata_unchecked": []}


# ---------------------------------------------------------------------------
# 설치(6.3절)와 해제(6.4절)
# ---------------------------------------------------------------------------


def _state(conn: Any, t: PgTarget) -> str:
    return pg_schema.schema_state(conn, t.schema)


def _vector_state(conn: Any, t: PgTarget) -> dict[str, Any]:
    vt = t.vector_table
    exists = vt is not None and _table_exists(conn, t.schema, vt)
    return {"table_present": exists, "layout_ok": exists and _vector_columns_ok(conn, t.schema, vt),
            "protected": exists and pg_schema.vector_protected(conn, t.schema, vt)}


def install_plan(t: PgTarget) -> dict[str, Any]:
    """설치 계획. 읽기 전용이다. 다른 세션 수를 함께 낸다(6.3절 4번)."""
    with _read_tx(t) as conn:
        state = _state(conn, t)
        counts = reserved_counts(conn, t, owned=state == pg_schema.VersionSchemaState.INSTALLED)
        vector = _vector_state(conn, t)
        cat = pg_schema.table_catalog(conn, t.schema)
        loader = pg_schema.loader_state(conn, t.schema)
        sessions = other_sessions(conn)
    columns = [f"packs.{c}" for c in pg_schema.PACKS_COLUMNS if c not in cat["packs_columns"]]
    blocked = []
    if pg_schema.VersionSchemaState.PARTIAL in (state, loader):
        blocked.append("unexpected_object")
    if counts["row_ids_total"]:
        blocked.append("reserved_ids_present")
    if not vector["layout_ok"]:
        blocked.append("vector_table_missing")
    return {"mode": "plan", "layout": "postgresql", "schema_state": state,
            "loader_table": loader,
            "tables_to_add": [pg_schema.LOADER_TABLE] if loader == pg_schema.VersionSchemaState.ABSENT else [],
            "objects_to_create": (len(pg_schema.TABLE_DDL) + len(pg_schema.index_ddl(t.schema))
                                  + len(pg_schema.functions()) + len(pg_schema.triggers())
                                  if state == pg_schema.VersionSchemaState.ABSENT else 0)
                                 + int(loader == pg_schema.VersionSchemaState.ABSENT)
                                 + (len(pg_schema.vector_triggers(t.vector_table)) if vector['layout_ok']
                                    and not vector['protected'] else 0),
            "columns_to_add": columns if state != pg_schema.VersionSchemaState.PARTIAL else [],
            "vector": vector, "reserved": counts, "sessions": sessions, "blocked": blocked}


def install_apply(t: PgTarget) -> dict[str, Any]:
    """설치(6.3절 5번). 한 트랜잭션에서 세션 검사, 잠금, 예약 행 id 점검, 객체 생성, 기록선 초기화를 한다."""
    with _write_tx(t) as conn:
        state = _state(conn, t)
        if state == pg_schema.VersionSchemaState.PARTIAL:
            raise AdminError("unexpected_object", "version objects exist but differ from the expected list")
        installed = state == pg_schema.VersionSchemaState.INSTALLED
        vector = _vector_state(conn, t)
        if not vector["layout_ok"]:
            raise AdminError("vector_table_missing", "the configured vector collection table is missing or differs")
        counts = reserved_counts(conn, t, owned=installed)
        if counts["row_ids_total"]:
            raise AdminError("reserved_ids_present", "rows with reserved id prefixes exist", reserved=counts)
        try:
            added = pg_schema.install(conn, t.schema, t.vector_table)
        except RuntimeError as exc:
            raise AdminError("unexpected_object", str(exc)) from exc
        last_seq = int(conn.execute(_text("SELECT last_seq FROM record_clock WHERE id = 1")).scalar_one())
    with _read_tx(t) as conn:
        final = _state(conn, t)
        protected = _vector_state(conn, t)["protected"]
    if final != pg_schema.VersionSchemaState.INSTALLED or not protected:
        raise AdminError("install_unverified", "the version schema is not complete after commit", RC_UNSUPPORTED)
    result = "installed" if not installed else ("completed" if added else "already_installed")
    return {"mode": "apply", "result": result, "schema_state": final, "reserved": counts, "last_seq": last_seq}


def _version_rows(conn: Any) -> dict[str, int]:
    return {table: int(conn.execute(_text(f"SELECT count(*) FROM {table}")).scalar_one())  # noqa: S608
            for table in vschema.TABLES if table not in ("record_tx", "record_clock")}


def _history(conn: Any) -> tuple[int, bool]:
    positive = int(conn.execute(_text("SELECT count(*) FROM record_tx WHERE seq <> 0")).scalar_one())
    seq0 = conn.execute(_text("SELECT 1 FROM record_tx WHERE seq = 0")).fetchone() is not None
    return positive, seq0


def uninstall_plan(t: PgTarget) -> dict[str, Any]:
    with _read_tx(t) as conn:
        state = _state(conn, t)
        loader = pg_schema.loader_state(conn, t.schema)
        rows: dict[str, int] = {}
        positive = 0
        if state == pg_schema.VersionSchemaState.INSTALLED:
            rows = _version_rows(conn)
            if loader == pg_schema.VersionSchemaState.INSTALLED:
                rows[pg_schema.LOADER_TABLE] = conn.execute(_text('SELECT count(*) FROM version_loader_builds')).scalar_one()
            positive, _ = _history(conn)
        sessions = other_sessions(conn)
    blocked = []
    if state == pg_schema.VersionSchemaState.ABSENT:
        blocked.append("not_installed")
    elif pg_schema.VersionSchemaState.PARTIAL in (state, loader):
        blocked.append("unexpected_object")
    if any(rows.values()):
        blocked.append("version_rows_present")
    if positive:
        blocked.append("version_history_present")
    return {"mode": "plan", "schema_state": state, "version_rows": rows, "history_rows": positive,
            "sessions": sessions, "blocked": blocked}


def uninstall_apply(t: PgTarget) -> dict[str, Any]:
    """해제(6.4절). 판본 행이 없고 ``record_tx``가 순번 0 행 하나일 때만 판본 객체를 지운다.

    ``packs.incarnation``, ``member_gen``과 시퀀스는 남긴다. 재설치가 다시 쓰고 세대 값은 바뀌지 않는다.
    """
    with _write_tx(t) as conn:
        state = _state(conn, t)
        if state == pg_schema.VersionSchemaState.ABSENT:
            raise AdminError("not_installed", "the store has no version tables")
        if state == pg_schema.VersionSchemaState.PARTIAL:
            raise AdminError("unexpected_object", "version objects exist but differ from the expected list")
        loader = pg_schema.loader_state(conn, t.schema)
        if loader == pg_schema.VersionSchemaState.PARTIAL:
            raise AdminError('unexpected_object', 'unexpected loader build table')
        rows = _version_rows(conn)
        if loader == pg_schema.VersionSchemaState.INSTALLED:
            conn.execute(_text('LOCK TABLE version_loader_builds IN ACCESS EXCLUSIVE MODE'))
            if pg_schema.loader_state(conn, t.schema) != pg_schema.VersionSchemaState.INSTALLED:
                raise AdminError('unexpected_object', 'the loader build table changed before the lock')
            rows[pg_schema.LOADER_TABLE] = conn.execute(_text('SELECT count(*) FROM version_loader_builds')).scalar_one()
        if any(rows.values()):
            raise AdminError("version_rows_present", "version rows exist; restore the pre-install backup instead",
                             version_rows=rows)
        positive, seq0 = _history(conn)
        if positive:
            raise AdminError("version_history_present", "record history exists; restore the pre-install backup",
                             history_rows=positive)
        if not seq0:
            raise AdminError("unexpected_object", "the record line has no sequence 0 row")
        pg_schema.uninstall(conn, t.schema)
    with _read_tx(t) as conn:
        final = _state(conn, t)
    if final != pg_schema.VersionSchemaState.ABSENT:
        raise AdminError("uninstall_unverified", "version objects remain after commit", RC_UNSUPPORTED)
    return {"mode": "apply", "result": "uninstalled", "schema_state": final}


# ---------------------------------------------------------------------------
# epoch(8.2절)
# ---------------------------------------------------------------------------


def rotate_plan(t: PgTarget) -> dict[str, Any]:
    with _read_tx(t) as conn:
        state = _state(conn, t)
        sessions = other_sessions(conn)
    return {"mode": "plan", "schema_state": state, "would_rotate": state == pg_schema.VersionSchemaState.INSTALLED,
            "sessions": sessions}


def rotate_apply(t: PgTarget) -> dict[str, Any]:
    """복원한 DB를 서비스에 붙이기 전에 ``epoch``를 바꾼다(8.2절)."""
    import secrets

    with _write_tx(t, lock=False) as conn:
        state = _state(conn, t)
        if state == pg_schema.VersionSchemaState.ABSENT:
            raise AdminError("not_installed", "the store has no version tables")
        if state == pg_schema.VersionSchemaState.PARTIAL:
            raise AdminError("unexpected_object", "version objects exist but differ from the expected list")
        new = secrets.token_hex(16)
        if conn.execute(_text("UPDATE record_clock SET epoch = :e WHERE id = 1"), {"e": new}).rowcount != 1:
            raise AdminError("epoch_not_rotated", "the record clock row was not updated", RC_UNSUPPORTED)
    with _read_tx(t) as conn:
        got = conn.execute(_text("SELECT epoch FROM record_clock WHERE id = 1")).scalar_one()
    if got != new:
        raise AdminError("epoch_not_rotated", "the stored epoch differs from the new value", RC_UNSUPPORTED)
    return {"mode": "apply", "result": "rotated"}


# ---------------------------------------------------------------------------
# verify(8.2절, 8.4절)
# ---------------------------------------------------------------------------


class _GraphShim:
    """판본 읽기 reader가 그래프 저장소에서 쓰는 방언 도구만 갖춘 대역(PostgreSQL)."""

    def __init__(self, schema: str) -> None:
        from opencrab.stores._sql_dialect import POSTGRES

        self._dialect = POSTGRES
        self._schema = schema

    def _scoped_node_where(self, col: str, bind_name: str, *, safe: bool = False) -> Any:
        from opencrab.stores._sql_graph_base import _SqlGraphStoreBase

        return _SqlGraphStoreBase._scoped_node_where(self, col, bind_name, safe=safe)  # type: ignore[arg-type]


def _doc_reader(conn: Any, schema: str) -> Any:
    """``get_source_scoped_exact``를 같은 읽기 트랜잭션에서 부르는 읽기 전용 대역(PostgreSQL)."""
    from opencrab.stores._sql_dialect import POSTGRES
    from opencrab.stores._sql_doc_base import _SqlDocStoreBase

    class _ReadOnlyDocs(_SqlDocStoreBase):
        _dialect = POSTGRES

        def _table(self, name: str) -> str:
            return f'"{schema}".{name}'

        def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            return list(conn.execute(_text(sql), params).mappings().fetchall())

        def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None:
            return conn.execute(_text(sql), params).mappings().fetchone()

        def _exec_write(self, sql: str, params: dict[str, Any]) -> int:
            raise RuntimeError("read-only source reader")

        def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
            raise RuntimeError("read-only source reader")

        def _row_get(self, row: Any, name: str) -> Any:
            return row[name]

        def _require_available(self) -> None:
            return None

    return _ReadOnlyDocs()


def _verify_conn(conn: Any, t: PgTarget, *, pack: str | None, as_user: str | None) -> dict[str, Any]:
    from opencrab.versions import read_tx
    from opencrab.versions import verify as vverify

    state = _state(conn, t)
    installed = state == pg_schema.VersionSchemaState.INSTALLED
    out: dict[str, Any] = {"layout": "postgresql", "schema_state": state, "installed": installed}
    problems: list[str] = []
    if state == pg_schema.VersionSchemaState.PARTIAL:
        problems.append("partial_schema")
    out["reserved"] = reserved_counts(conn, t, owned=installed)
    if out["reserved"]["row_ids_total"]:
        problems.append("reserved_ids_present")
    if installed:
        vector = _vector_state(conn, t)
        vt = t.vector_table if vector["layout_ok"] else None
        if vt is None:
            problems.append("vector_table_missing")
        elif not vector["protected"]:
            problems.append("vector_table_unprotected")
        integrity = vverify.verify(conn, vt, vverify.POSTGRES)
        out["integrity"] = integrity
        if any(integrity.values()):
            problems.append("integrity_violations")
        epoch, last_seq, last_us = conn.execute(_text(
            "SELECT epoch, last_seq, last_recorded_us FROM record_clock WHERE id = 1")).fetchone()
        out["record_line"] = {"epoch": epoch, "last_seq": int(last_seq), "last_recorded_us": int(last_us)}
        db = PgDb(conn, t.schema, _vector_schema(conn))
        out["digest"] = admin.digest(conn, vt, pack, db=db)
        out["tzdata"] = admin.tzdata_report(conn, pack, db=db)
        if pack is not None:
            out["pack_scope"] = {"pack_id": pack, "version_rows": {
                tb: out["digest"]["tables"][tb]["rows"] for tb in vschema.TABLES
                if tb not in ("record_tx", "record_clock")}}
        if as_user is not None:
            shim = _GraphShim(t.schema)
            out["results"] = admin.results_digest(db, read_tx.PgReader(shim, conn), _doc_reader(conn, t.schema),
                                                  as_user, pack)
    out["problems"] = problems
    out["ok"] = not problems
    return out


def verify(t: PgTarget, *, pack: str | None = None, as_user: str | None = None,
           export: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """읽기 전용 검증(8.4절). ``export``가 있으면 스냅숏을 내보낸다(8.2절).

    ``export``는 스냅숏 id가 든 결과를 받아 내보내고, 운영자의 덤프가 끝날 때까지 돌아오지 않는다. 그동안 이
    트랜잭션이 열려 있으므로 ``pg_dump --snapshot``이 같은 시점을 읽는다.
    """
    with _read_tx(t) as conn:
        snapshot = None
        if export is not None:
            snapshot = str(conn.execute(_text("SELECT pg_export_snapshot()")).scalar_one())
        out = _verify_conn(conn, t, pack=pack, as_user=as_user)
        out["source"] = "store"
        if export is not None:
            out["snapshot"] = snapshot
            export(out)
    return out


__all__ = ["PgTarget", "install_apply", "install_plan", "is_pg", "opened", "reserved_counts", "rotate_apply",
           "rotate_plan", "target", "uninstall_apply", "uninstall_plan", "verify"]
