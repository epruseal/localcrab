"""PostgreSQL 판본 기록의 내부 작업 단위(#847).

공개 입구는 검색의 시점 판정이 준비될 때까지 이 모듈을 호출하지 않는다.
공유 저장소를 바꾸지 않고 호출마다 네 사본을 같은 연결에 묶는다.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text

from opencrab.pack.ownership import PackNotFoundError
from opencrab.pack.write_gate import authorize
from opencrab.stores._pg_uow import PgUnitOfWork, common_pg_uow
from opencrab.versions import admin_pg, pg_schema, write
from opencrab.versions.errors import TRIGGER_ERRORS, VersionWriteError
from opencrab.versions.loader_build import LoaderBuild, check_order
from opencrab.versions.request import parse_batch


class Statements:
    """판본 본문의 위치 매개변수를 psycopg2에 전달한다.

    본문의 정적 SQL에서 물음표는 바인드 자리로만 쓴다. 값은 SQL과 분리해서 보낸다.
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def execute(self, sql: str, params: tuple = ()) -> Any:
        return self.conn.exec_driver_sql(sql.replace('?', '%s'), tuple(params))

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        if rows:
            self.conn.exec_driver_sql(sql.replace('?', '%s'), rows)


def stores_for_call(graph: Any, docs: Any, vec: Any, sql: Any) -> write._Stores:
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from opencrab.stores.sql_store import SQLStore

    stores = graph, docs, vec, sql
    types = PGGraphStore, PgDocStore, PgVectorStore, SQLStore
    if (not all(isinstance(s, t) and s.available for s, t in zip(stores, types, strict=True))
            or any(s._engine is not graph._engine for s in stores) or graph._schema != docs._schema):
        raise write._unavailable('version writes need one PostgreSQL store')
    try:
        unit = common_pg_uow(*stores)
    except RuntimeError as exc:
        raise write._unavailable('stores use different units of work') from exc
    if unit is not None and (unit.active or unit.engine is not graph._engine):
        raise write._unavailable('version writes need a separate transaction')
    shared = unit or PgUnitOfWork(graph._engine)
    bound = write._Stores(*(copy.copy(s) for s in stores))
    for store in (bound.graph, bound.docs, bound.vec, bound.sql):
        store._pg_uow = shared
    # PG의 노드 문서는 별도 BM25 키를 쓰지 않는다. 문서 쓰기 오류는 바깥 트랜잭션까지 전파한다.
    bound.docs.write_version_node_doc = bound.docs.upsert_node_doc
    return bound


def require_layout(conn: Any, stores: write._Stores) -> None:
    """원래 연결이 보는 등록부와 벡터 표가 그래프와 같은 스키마인지 확인한다."""
    schema = stores.graph._schema
    table = pg_schema.require_ident(stores.vec._table).lower()
    names = ['packs', 'ontology_nodes', 'ontology_edges', table]
    visible = conn.execute(text(
        'SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace '
        'WHERE n.nspname=:schema AND c.relname=ANY(:names) AND pg_table_is_visible(c.oid)'),
        {'schema': schema, 'names': names}).scalar_one()
    if visible != len(names):
        raise write._unavailable('PostgreSQL registry and vector tables must share the graph schema')
    pg_schema.bind_path(conn, schema)
    if not pg_schema.installed(conn, schema):
        raise write._unavailable('version schema is absent or incomplete')
    if not (admin_pg._vector_columns_ok(conn, schema, table) and pg_schema.vector_protected(conn, schema, table)):
        raise write._unavailable('version vector table is not protected')
    # 별도 스키마에 설치한 pgvector의 vector 타입도 캐스트에서 해석되어야 한다.
    extension = admin_pg._vector_schema(conn)
    if extension and extension != schema:
        conn.execute(text("SELECT set_config('search_path', :path, true)"), {
            'path': f'{pg_schema.quoted(schema)}, pg_catalog, {pg_schema.quoted(extension)}, pg_temp'})


def lock_graph(conn: Any, graph: Any) -> None:
    conn.execute(text('SELECT pg_advisory_xact_lock(:namespace, :key)'),
                 {'namespace': graph.GRAPH_WRITE_NAMESPACE, 'key': graph.GRAPH_WRITE_KEY})


@contextmanager
def transaction(stores: write._Stores, *, preview: bool = False) -> Iterator[Statements]:
    unit = stores.sql._pg_uow
    if unit.active:
        raise write._unavailable('version writes need a separate transaction')
    with unit.unit_of_work() as conn:
        if preview:
            conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        else:
            conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
        require_layout(conn, stores)
        yield Statements(conn)


def incarnation(db: Statements, pack: str, *, lock: bool = False) -> int:
    query = 'SELECT incarnation FROM packs WHERE pack_id = ?'
    row = db.execute(query + (' FOR SHARE' if lock else ''), (pack,)).fetchone()
    if row is None:
        raise PackNotFoundError(pack)
    return int(row[0])


@contextmanager
def writing(stores: write._Stores, pack: str, generation: int, principal: Any) -> Iterator[Statements]:
    with transaction(stores) as db:
        if incarnation(db, pack, lock=True) != generation:
            raise PackNotFoundError(pack)
        authorize(stores.sql, principal, pack)
        lock_graph(db.conn, stores.graph)
        db.execute('SELECT last_seq FROM record_clock WHERE id = 1 FOR UPDATE').one()
        yield db


def _build(db: Statements, schema: str, pack: str, build: LoaderBuild, *, preview: bool) -> None:
    if pg_schema.loader_state(db.conn, schema) != pg_schema.VersionSchemaState.INSTALLED:
        raise write._unavailable('the loader build table is missing or differs; run versions install --apply')
    row = db.execute('SELECT build_id, built_at, built_at_us FROM version_loader_builds WHERE pack_id = ?',
                     (pack,)).fetchone()
    check_order(None if row is None else {'id': row[0], 'built_at': row[1], 'built_at_us': row[2]}, build)
    if not preview:
        db.execute('INSERT INTO version_loader_builds (pack_id, build_id, built_at_us, built_at) '
                   'VALUES (?, ?, ?, ?) ON CONFLICT (pack_id) DO UPDATE SET build_id=excluded.build_id, '
                   'built_at_us=excluded.built_at_us, built_at=excluded.built_at',
                   (pack, build.id, build.built_at_us, build.built_at))


def trigger_name(exc: BaseException) -> str | None:
    seen: set[int] = set()
    while id(exc) not in seen:
        seen.add(id(exc))
        orig = getattr(exc, 'orig', exc)
        if getattr(orig, 'pgcode', None) == 'P0001':
            name = getattr(orig.diag, 'message_primary', None)
            if name in TRIGGER_ERRORS:
                return name
        nested = exc.__cause__ or exc.__context__
        if nested is None:
            break
        exc = nested
    return None


def record(batch: Any, *, graph: Any, docs: Any, vec: Any, sql: Any, principal: Any,
           channel: str, hybrid: Any = None, loader_build: LoaderBuild | None = None) -> dict[str, Any]:
    """내부에서만 판본 한 묶음을 기록한다. 요청자가 고르는 공개 분기가 아니다."""
    if channel not in write.CHANNELS or (loader_build is not None and channel != 'loader'):
        raise ValueError('invalid version write channel')
    parsed = parse_batch(batch)
    stores = stores_for_call(graph, docs, vec, sql)
    pack = parsed.pack_id
    with transaction(stores, preview=True) as db:
        authorize(stores.sql, principal, pack)
        generation = incarnation(db, pack)
        if loader_build is not None:
            _build(db, graph._schema, pack, loader_build, preview=True)
        if parsed.dry_run:
            return write._dry_run(db, parsed, principal)
    vectors = write._embed(parsed, vec)
    current: list[Any] = [None]
    try:
        with writing(stores, pack, generation, principal) as db:
            if loader_build is not None:
                _build(db, graph._schema, pack, loader_build, preview=False)
            result = write._write(db, parsed, stores, principal, channel, vectors, current)
    except Exception as exc:
        name = trigger_name(exc)
        if name is None:
            raise
        item = current[0]
        raise VersionWriteError(name, item=getattr(item, 'index', None), version_id=getattr(item, 'version_id', None),
                                detail='a protection rule rejected the write') from exc
    if result['seq'] is not None and hybrid is not None:
        try:
            hybrid.invalidate_bm25_cache()
        except Exception:  # noqa: BLE001 -- 확정 뒤의 캐시 오류는 다음 질의가 복구한다.
            pass
    return result
