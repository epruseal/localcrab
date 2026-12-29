"""판본을 설치한 PostgreSQL의 팩 소유 범위와 pgvector를 포함한 원자적 삭제(#808 12절)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from opencrab.pack.ownership import PackNotFoundError, record_pack_write
from opencrab.pack.write_gate import authorize_delete
from opencrab.versions import pg_schema, pg_write


def applies(graph: Any) -> bool:
    """판본 표를 둘 수 있는 실제 PostgreSQL 그래프 저장소나 같은 스키마의 문서 저장소인가.

    방언 이름만 같은 대역 저장소는 기존 경로를 그대로 탄다. 지금 쓸 수 있는지는 보지 않는다. 열 때 확인하지 못한
    저장소에는 판본이 있는지 알 수 없으므로 판본을 읽는 아래 함수들이 거부한다(#232).
    """
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    return isinstance(graph, (PGGraphStore, PgDocStore))


def _connect(graph: Any) -> Any:
    graph._require_available()
    return graph._conn()


def prepare(graph: Any, pack: str) -> tuple[str, int | None]:
    """삭제 인가 전에 판본 설치 상태와 팩 세대를 읽는다.

    호출자는 이 세대를 인가한 팩과 묶는다. 인가 뒤에 같은 이름으로 다시 만든 팩은 다른 세대다.
    """
    with _connect(graph) as conn:
        state = pg_schema.schema_state(conn, graph._schema)
        if state != pg_schema.VersionSchemaState.INSTALLED:
            return state, None
        row = conn.execute(text(
            f'SELECT incarnation FROM {pg_schema.quoted(graph._schema)}.packs WHERE pack_id=:p'),  # noqa: S608
            {'p': pack}).first()
    return state, None if row is None else int(row[0])


def _present(graph: Any, conn: Any) -> bool:
    return pg_schema.tables_present(conn, graph._schema)


def pack_owned(graph: Any, pack: str) -> dict[str, set[str]]:
    """증분 마감에서 제외할 과거 판본과 현재 판본의 소유 행을 함께 읽는다."""
    result: dict[str, set[str]] = {key: set() for key in ('targets', 'contents', 'sources', 'nodes')}
    schema = pg_schema.quoted(graph._schema)
    with _connect(graph) as conn:
        if not _present(graph, conn):
            return result
        rows = conn.execute(text(
            f'SELECT t.logical_id, r.content_id, c.source_id FROM {schema}.logical_targets t '  # noqa: S608
            f'LEFT JOIN {schema}.versions v ON v.logical_id=t.logical_id '
            f'LEFT JOIN {schema}.content_revisions r ON r.version_id=v.version_id '
            f'LEFT JOIN {schema}.content_sources c ON c.content_id=r.content_id WHERE t.pack_id=:p'), {'p': pack})
        for target, content, source in rows:
            result['targets'].add(target)
            if content is not None:
                result['contents'].add(content)
            if source is not None:
                result['sources'].add(source)
    result['nodes'] = result['targets'] | result['contents']
    return result


def versions_of_targets(graph: Any, pack: str, targets: set[str]) -> set[str]:
    """보고 대상은 같은 팩에 속한 논리 대상의 판본으로 제한한다."""
    schema = pg_schema.quoted(graph._schema)
    with _connect(graph) as conn:
        return set(conn.execute(text(
            f'SELECT version_id FROM {schema}.versions WHERE pack_id=:pack AND logical_id=ANY(:targets)'),  # noqa: S608
            {'pack': pack, 'targets': sorted(targets)}).scalars())


def owned_now(graph: Any, ids: set[str]) -> set[str]:
    """마감 직전에 대상 팩과 무관하게 다시 확인한다."""
    schema = pg_schema.quoted(graph._schema)
    with _connect(graph) as conn:
        if not ids or not _present(graph, conn):
            return set()
        return set(conn.execute(text(
            f'SELECT logical_id FROM {schema}.logical_targets WHERE logical_id=ANY(:ids) UNION ALL '  # noqa: S608
            f'SELECT content_id FROM {schema}.content_revisions WHERE content_id=ANY(:ids) UNION ALL '
            f'SELECT source_id FROM {schema}.content_sources WHERE source_id=ANY(:ids)'),
            {'ids': sorted(ids)}).scalars())


def _history(db: pg_write.Statements, schema: str, pack: str) -> None:
    state = pg_schema.loader_state(db.conn, schema)
    if state == pg_schema.VersionSchemaState.PARTIAL:
        raise RuntimeError('unexpected version_loader_builds layout')
    if state == pg_schema.VersionSchemaState.INSTALLED:
        db.execute('DELETE FROM version_loader_builds WHERE pack_id=?', (pack,))
    versions = '(SELECT version_id FROM versions WHERE pack_id=?)'
    for statement in (
        f'DELETE FROM state_evidence WHERE version_id IN {versions}',
        f'DELETE FROM version_states WHERE version_id IN {versions}',
        'DELETE FROM content_sources WHERE content_id IN '
        f'(SELECT content_id FROM content_revisions WHERE version_id IN {versions})',
        f'DELETE FROM content_revisions WHERE version_id IN {versions}',
        'DELETE FROM versions WHERE pack_id=?',
        'DELETE FROM result_units WHERE logical_id IN (SELECT logical_id FROM logical_targets WHERE pack_id=?)',
        'DELETE FROM logical_targets WHERE pack_id=?',
    ):
        db.execute(statement, (pack,))


def _vector_tables(conn: Any, stores: Any) -> list[str]:
    """호출자의 벡터 표와 판본 보호를 설치한 모든 벡터 표다. 컬렉션을 바꾼 뒤에도 옛 표를 비운다."""
    schema = stores.graph._schema
    names = {table for table, name in pg_schema.trigger_catalog(conn, schema) if name.startswith(pg_schema.VTRG_PREFIX)}
    names.add(pg_schema.require_ident(stores.vec._table).lower())
    return [pg_schema.quoted(name) for name in sorted(names)]


def _components(db: pg_write.Statements, stores: Any, pack: str) -> tuple[int, int, int]:
    from opencrab.pack import load

    dialect = stores.graph._dialect
    owner = load._json_str_eq(dialect, 'properties', 'pack_id', 'pack')
    sources = load._doc_owner_pred(stores.docs._dialect)
    params = {'pack': pack}
    conn = db.conn
    tables = _vector_tables(conn, stores)
    nodes = [(kind, ident, load._atomic_delete_space(props, space)) for kind, ident, props, space in
             conn.execute(text(f'SELECT node_type,node_id,properties,space_id FROM graph_nodes WHERE {owner} '  # noqa: S608
                               'FOR UPDATE'), params)]
    node_ids = [row[1] for row in nodes]
    edges = [tuple(r) for r in conn.execute(text(
        f'SELECT from_id,relation,to_id FROM graph_edges WHERE ({owner}) '  # noqa: S608
        'OR from_id=ANY(:ids) OR to_id=ANY(:ids) FOR UPDATE'), {**params, 'ids': node_ids})]
    registry = load._atomic_delete_registry_keys(db, {'nodes': nodes, 'edges': edges})
    for other in load._other_owners(stores.graph, stores.docs, {(row[2], row[1]) for row in nodes}, pack):
        record_pack_write(stores.sql, other, ingested=False)
    vector_count = sum(db.execute(f'DELETE FROM {table} WHERE pack_id=?', (pack,)).rowcount  # noqa: S608
                       for table in tables)
    source_ids = list(conn.execute(text(
        f'SELECT source_id FROM doc_sources WHERE {sources} FOR UPDATE'), params).scalars())  # noqa: S608
    if stores.docs.delete_sources_with_state(source_ids) != len(source_ids):
        raise RuntimeError('source delete count differs')
    for _kind, node_id, space in nodes:
        db.execute('DELETE FROM doc_nodes WHERE space=? AND node_id=?', (space, node_id))
    extras = conn.execute(text(f'DELETE FROM doc_nodes WHERE {owner}'), params).rowcount  # noqa: S608
    load._atomic_delete_registry(db, registry)
    if edges:
        db.executemany('DELETE FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?', edges)
    count = conn.execute(text(f'DELETE FROM graph_nodes WHERE {owner}'), params).rowcount  # noqa: S608
    if count != len(nodes):
        raise RuntimeError('graph delete count differs')
    vectors = ''.join(f'OR EXISTS (SELECT 1 FROM {table} WHERE pack_id=:pack) ' for table in tables)
    remains = conn.execute(text(
        f'SELECT EXISTS (SELECT 1 FROM graph_nodes WHERE {owner}) '  # noqa: S608
        f'OR EXISTS (SELECT 1 FROM doc_nodes WHERE {owner}) '
        'OR EXISTS (SELECT 1 FROM doc_nodes d JOIN unnest(CAST(:spaces AS text[]), CAST(:ids AS text[])) '
        'AS k(space, node_id) ON d.space=k.space AND d.node_id=k.node_id) '
        f'OR EXISTS (SELECT 1 FROM doc_sources WHERE {sources}) '
        'OR EXISTS (SELECT 1 FROM doc_source_integrity WHERE source_id=ANY(:sources)) '
        f'{vectors}'
        f'OR EXISTS (SELECT 1 FROM graph_edges WHERE ({owner}) OR from_id=ANY(:ids) OR to_id=ANY(:ids))'),
        {**params, 'ids': node_ids, 'spaces': [row[2] for row in nodes], 'sources': source_ids}).scalar_one()
    if remains:
        raise RuntimeError('pack deletion left owned records')
    return count + extras, len(source_ids), vector_count


def delete(graph: Any, docs: Any, vec: Any, sql: Any, principal: Any, pack: str,
           generation: int | None = None) -> tuple[int, int, int]:
    """그래프 잠금과 팩 행을 먼저 잡아 첫 판본 쓰기와도 직렬화한다. 호출자가 외부 저널 부재를 확인한다.

    ``generation``은 호출자가 인가 전에 읽은 세대다. 잠근 행의 세대가 다르면 아무것도 지우지 않는다.
    """
    stores = pg_write.stores_for_call(graph, docs, vec, sql)
    with pg_write.transaction(stores) as db:
        pg_write.lock_graph(db.conn, stores.graph)
        row = db.execute('SELECT incarnation FROM packs WHERE pack_id=? FOR UPDATE', (pack,)).fetchone()
        if row is None or (generation is not None and int(row[0]) != generation):
            raise PackNotFoundError(pack)
        authorize_delete(stores.sql, principal, pack)
        db.execute('INSERT INTO pack_version_delete_marks (pack_id,xact_id) VALUES (?,pg_current_xact_id())', (pack,))
        _history(db, graph._schema, pack)
        result = _components(db, stores, pack)
        if db.execute('DELETE FROM packs WHERE pack_id=? AND incarnation=?', (pack, row[0])).rowcount != 1:
            raise RuntimeError('pack generation changed')
        if db.execute('DELETE FROM pack_version_delete_marks WHERE pack_id=? AND xact_id=pg_current_xact_id()',
                      (pack,)).rowcount != 1:
            raise RuntimeError('pack delete marker changed')
    return result
