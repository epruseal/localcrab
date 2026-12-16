"""판본 읽기의 읽기 트랜잭션과 가용성(#809 계약 5.4절, 9.4절, 13절).

한 호출의 모든 읽기는 읽기 트랜잭션 하나에서 한다. 단일 SQLite는 읽기 전용 연결의 지연 ``BEGIN``,
PostgreSQL은 ``REPEATABLE READ READ ONLY``다. 질의 문장은 이름 있는 자리표시자(``:name``) 하나로 쓴다.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

from opencrab.versions import schema as vschema
from opencrab.versions.coords import ReadError

UNAVAILABLE = "version_read_unavailable"


class Reader:
    """질의 실행기. 방언 차이는 ``collate``, ``table``, ``in_array``에 가둔다."""

    dialect: str = "sqlite"

    def __init__(self, graph: Any) -> None:
        self.graph = graph
        self.tags: list[str] = []
        self.member_gen = False
        self.incarnation = False
        # 낸 행의 정렬 키를 받는 목록. ``versions verify --as``만 채운다(#811 8.4절). 응답은 바뀌지 않는다.
        self.key_sink: list[list[Any]] | None = None

    # -- 방언 -------------------------------------------------------------
    @property
    def collate(self) -> str:
        return ' COLLATE "C"' if self.dialect == "postgres" else ""

    @property
    def fixed_join(self) -> str:
        """쓴 순서대로 조인하는 내부 조인. SQLite는 ``CROSS JOIN``만 순서를 지킨다."""
        return "JOIN" if self.dialect == "postgres" else "CROSS JOIN"

    def table(self, name: str) -> str:
        return name

    def in_array(self, expr: str, name: str, values: list[str], params: dict[str, Any]) -> str:
        frag, transform = self.graph._dialect.in_string_array(expr, f":{name}")
        params[name] = transform(list(values))
        return frag

    def node_scope(self, col: str, name: str, values: list[str], params: dict[str, Any]) -> str:
        frag, transform = self.graph._scoped_node_where(col, name)
        params[name] = transform(list(values))
        return frag

    def json_get(self, col: str, key: str) -> str:
        return self.graph._dialect.json_get(col, key)

    # -- 실행 -------------------------------------------------------------
    def rows(self, tag: str, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        self.tags.append(tag)
        return self._execute(sql, params or {})

    def one(self, tag: str, sql: str, params: dict[str, Any] | None = None) -> tuple | None:
        got = self.rows(tag, sql, params)
        return got[0] if got else None

    def _execute(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        raise NotImplementedError

    def available(self) -> None:
        raise NotImplementedError


class SqliteReader(Reader):
    dialect = "sqlite"

    def __init__(self, graph: Any, conn: Any) -> None:
        super().__init__(graph)
        self.conn = conn

    def _execute(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(sql, params).fetchall()]

    def available(self) -> None:
        self.tags.append("availability")
        if vschema.schema_state(self.conn) != vschema.VersionSchemaState.INSTALLED:
            raise ReadError(UNAVAILABLE, "this store has no version tables")
        cols = {str(r[1]) for r in self.conn.execute("PRAGMA main.table_info(packs)")}
        self.incarnation = "incarnation" in cols
        self.member_gen = "member_gen" in cols


class PgReader(Reader):
    dialect = "postgres"

    def __init__(self, graph: Any, conn: Any) -> None:
        super().__init__(graph)
        self.conn = conn
        self.schema = getattr(graph, "_schema", "public")

    def table(self, name: str) -> str:
        return f'"{self.schema}".{name}'

    def _execute(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        from sqlalchemy import text

        return [tuple(r) for r in self.conn.execute(text(sql), params).fetchall()]

    def available(self) -> None:
        self.tags.append("availability")
        from sqlalchemy import text

        names = {r[0] for r in self.conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": self.schema})}
        if not set(vschema.TABLES) <= names or "packs" not in names:
            raise ReadError(UNAVAILABLE, "this store has no version tables")
        row = self.conn.execute(text(f"SELECT count(*) FROM {self.table('record_clock')}")).fetchone()
        seq0 = self.conn.execute(text(f"SELECT 1 FROM {self.table('record_tx')} WHERE seq = 0")).fetchone()
        if row is None or row[0] != 1 or seq0 is None:
            raise ReadError(UNAVAILABLE, "version writes are not enabled in this store")
        cols = {r[0] for r in self.conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = 'packs'"),
            {"s": self.schema})}
        self.incarnation = "incarnation" in cols
        self.member_gen = "member_gen" in cols


def _single_shared(graph: Any, docs: Any, vec: Any, sql: Any) -> Any | None:
    from opencrab.stores._single_file import SharedSqliteFile, is_single_file

    try:
        single = is_single_file(graph, docs, vec, sql)
    except Exception:  # noqa: BLE001 -- 섞인 배치는 판본 읽기를 하지 않는다.
        return None
    shared = getattr(sql, "shared_file", None)
    return shared if single and isinstance(shared, SharedSqliteFile) else None


def _pg_engine(graph: Any, sql: Any) -> Any | None:
    if getattr(getattr(graph, "_dialect", None), "name", None) != "postgres":
        return None
    engine = getattr(graph, "_engine", None)
    sql_engine = getattr(sql, "_engine", None)
    if engine is None or sql_engine is None or str(engine.url) != str(sql_engine.url):
        return None
    return engine


# 시험이 단계 사이에 다른 연결의 쓰기를 주입하는 지점(Q-T13, Q-T17). 제품 코드는 값을 넣지 않는다.
phase_hook: Callable[[str], None] | None = None


def phase(name: str) -> None:
    if phase_hook is not None:
        phase_hook(name)


@contextlib.contextmanager
def open_reader(*, graph: Any, docs: Any, vec: Any, sql: Any) -> Iterator[Reader]:
    """배치에 맞는 읽기 트랜잭션을 연다. 판본 표와 등록부가 같은 DB가 아니면 ``version_read_unavailable``이다."""
    shared = _single_shared(graph, docs, vec, sql)
    if shared is not None:
        with shared.read_transaction() as conn:
            reader: Reader = SqliteReader(graph, conn)
            reader.available()
            yield reader
        return
    engine = _pg_engine(graph, sql)
    if engine is None:
        raise ReadError(UNAVAILABLE, "version reads need the version tables and the pack registry in one database")
    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        with conn.begin():
            reader = PgReader(graph, conn)
            reader.available()
            yield reader
