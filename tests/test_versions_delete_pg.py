"""#808 13.3절: PostgreSQL 팩 삭제의 범위와 되돌림을 검사한다."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import DBAPIError

from opencrab.pack.ownership import create_pack
from opencrab.versions import admin_pg
from opencrab.versions.loader_build import parse_build
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_versions_write_pg import db  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


def remove(env, **kwargs):
    from opencrab.versions import pg_delete

    return pg_delete.delete(env.graph, env.docs, env.vec, env.sql, env.principal, PACK, **kwargs)


def test_delete_versioned_and_plain_preserves_other(db):  # noqa: F811
    assert create_pack(db.sql, db.user_id, OTHER) == OTHER
    db.record(batch(law_item('other'), pack=OTHER))
    preserved = db.snapshot()
    build = parse_build({'id': 'sample', 'built_at': '2026-01-01T00:00:00Z'})
    db.record(batch(law_item('target', chunks=['body'], evidence=[{'purpose': 'basis', 'ordinal': 0}])),
              loader_build=build)
    db.docs.upsert_source('legacy', 'old', {'source': PACK})
    db.docs.upsert_source('not-owned', 'keep', {'pack_id': OTHER, 'source': PACK})
    assert remove(db) == (2, 3, 2)
    after = db.snapshot()
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
    assert not db.q('SELECT 1 FROM doc_sources WHERE source_id=\'legacy\'')
    assert db.q("SELECT text FROM doc_sources WHERE source_id='not-owned'") == [('keep',)]
    for table, rows in preserved.items():
        if table not in ('record_clock', 'record_tx', 'packs', 'doc_sources', 'doc_source_integrity'):
            assert after[table] == rows, table
    assert db.q('SELECT last_seq FROM record_clock') == [(2,)]
    assert db.q('SELECT seq FROM record_tx ORDER BY seq') == [(0,), (1,), (2,)]
    assert admin_pg.verify(db.target)['ok']


def test_delete_without_versions_or_build_table(db):  # noqa: F811
    db.q('DROP TABLE version_loader_builds')
    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK}, 'resource')
    assert remove(db) == (1, 0, 0)
    assert not db.q('SELECT 1 FROM graph_nodes')
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
    assert not db.q('SELECT 1 FROM pack_version_delete_marks')


def test_delete_takes_registered_edges_and_keeps_the_others(db):  # noqa: F811
    """지울 노드에 닿은 엣지와 그 등록부 행은 함께 없어지고, 남의 것은 남는다(#1133)."""
    assert create_pack(db.sql, db.user_id, OTHER) == OTHER
    for name, space, pack in (('a', 'resource', PACK), ('b', 'concept', PACK), ('c', 'evidence', OTHER), ('d', 'concept', OTHER)):
        db.graph.upsert_node('Document', name, {'pack_id': pack, 'space': space}, space)
    edges = (('concept', 'b', 'resource', 'a', PACK), ('evidence', 'c', 'resource', 'a', OTHER),
             ('evidence', 'c', 'concept', 'd', OTHER))
    for from_space, from_id, to_space, to_id, pack in edges:
        db.graph.upsert_edge('Document', from_id, 'related_to', 'Document', to_id, {'pack_id': pack})
        db.sql.register_edge(from_space, from_id, 'related_to', to_space, to_id)
    assert db.q('SELECT count(*) FROM graph_edges') == [(3,)]
    assert remove(db)[0] == 2
    assert db.q('SELECT from_id, to_id FROM graph_edges') == [('c', 'd')]
    assert db.q('SELECT from_space, from_id, to_space, to_id FROM ontology_edges') == [('evidence', 'c', 'concept', 'd')]


def test_rollback_after_versions_and_vectors(db):  # noqa: F811
    db.record(batch(law_item()))
    before = db.snapshot()
    db.q("CREATE FUNCTION reject_sources() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
         "RAISE EXCEPTION 'source failure'; END $$")
    db.q('CREATE TRIGGER reject_sources BEFORE DELETE ON doc_sources FOR EACH ROW EXECUTE FUNCTION reject_sources()')
    with pytest.raises(DBAPIError, match='source failure'):
        remove(db)
    assert db.snapshot() == before


def test_foreign_transaction_marker_is_not_permission(db):  # noqa: F811
    db.record(batch(law_item()))
    db.q('INSERT INTO pack_version_delete_marks VALUES (:p,pg_current_xact_id())', p=PACK)
    before = db.snapshot()
    with pytest.raises(DBAPIError, match='version_history_immutable'):
        db.q('DELETE FROM version_states')
    assert db.snapshot() == before


def test_protected_candidates(db):  # noqa: F811
    from opencrab.versions import pg_delete

    result = db.record(batch(law_item('law:X')))
    cid = result['items'][0]['content_id']
    sources = {r[0] for r in db.q('SELECT source_id FROM doc_sources')}
    owned = pg_delete.pack_owned(db.graph, PACK)
    assert owned == {'nodes': {'law:X', cid}, 'contents': {cid}, 'sources': sources, 'targets': {'law:X'}}
    candidates = {'law:X', cid, *sources}
    assert pg_delete.owned_now(db.graph, candidates | {'plain'}) == candidates


def test_incremental_finalize_and_public_delete(db):  # noqa: F811
    from opencrab.auth import principal_scope
    from opencrab.pack import load

    db.record(batch(law_item('law:X', chunks=['part'])))
    before = db.snapshot()
    with principal_scope(db.principal):
        live = load.live_pack_state(PACK, db.graph, db.docs, db.vec)
        result = load.incremental_finalize(PACK, db.graph, db.docs, db.vec, live, set(), set(), set(),
                                           True, 0, 0, sql=db.sql)
        assert result['version_targets_absent'] == ['law:X']
        assert result['version_owned']['sources'] == 2
        assert db.snapshot() == before
        assert load.delete_pack(PACK, db.graph, db.docs, db.vec, sql=db.sql) == (2, 2, 2)
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
    assert not db.q('SELECT 1 FROM logical_targets')
    assert admin_pg.verify(db.target)['ok']


def public_delete(env, **kwargs):
    from opencrab.auth import principal_scope
    from opencrab.pack import load

    with principal_scope(env.principal):
        return load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql, **kwargs)


@pytest.mark.parametrize('resume', [False, True])
def test_existing_journal_refuses_installed_delete(db, resume):  # noqa: F811
    from opencrab.pack import delete_journal

    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK}, 'resource')
    journal = {'schema': delete_journal.JOURNAL_SCHEMA, 'pack_identity': None,
               'axes': {name: {'done': False} for name in delete_journal.JOURNAL_AXES}}
    delete_journal.save_journal(db.d, PACK, journal)
    before = db.snapshot()
    with pytest.raises(delete_journal.DeletePackJournalConflict):
        public_delete(db, resume=resume)
    assert db.snapshot() == before
    assert delete_journal.load_journal(db.d, PACK) == journal


def test_partial_schema_refuses_delete(db):  # noqa: F811
    from opencrab.pack import delete_journal
    from opencrab.versions import pg_schema

    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK}, 'resource')
    db.q('DROP TRIGGER ver_trg_unit_upd ON result_units')
    assert db.state() == pg_schema.VersionSchemaState.PARTIAL
    before = db.snapshot()
    with pytest.raises(RuntimeError, match='partially installed'):
        public_delete(db)
    assert db.snapshot() == before
    assert delete_journal.load_journal(db.d, PACK) is None


def test_unverified_graph_refuses_delete(db, monkeypatch):  # noqa: F811
    """열 때 확인하지 못한 그래프를 판본이 없는 저장소로 보고 일부만 지우지 않는다(#232)."""
    from opencrab.pack import delete_journal
    from opencrab.pack.load import version_owned_ids
    from opencrab.versions.owned import version_owned_now

    db.record(batch(law_item()))
    before = db.snapshot()
    monkeypatch.setattr(db.graph, '_available', False)
    for call in (lambda: public_delete(db), lambda: version_owned_ids(db.graph, PACK),
                 lambda: version_owned_now(db.graph, {'law:X'})):
        with pytest.raises(RuntimeError, match='PGGraphStore is not available'):
            call()
    assert db.snapshot() == before
    assert delete_journal.load_journal(db.d, PACK) is None


def test_recreated_pack_is_kept(db):  # noqa: F811
    """재인가 뒤 잠금 전에 같은 소유자가 같은 이름으로 다시 만든 팩은 지우지 않는다."""
    from sqlalchemy import event

    from opencrab.pack.ownership import PackNotFoundError

    original = db.q('SELECT incarnation FROM packs WHERE pack_id=:p', p=PACK)
    replacement = []

    def swap(conn, cursor, statement, params, context, many):
        # 삭제가 그래프 잠금을 잡은 뒤에는 다른 연결의 노드 쓰기가 그 잠금을 기다린다.
        # 947은 데이터 디렉터리를 묶는 잠금이다. 그 안에서 쓰면 같은 잠금을 기다린다.
        if 'pg_advisory_xact_lock' in statement and '947' not in statement and not replacement:
            db.q('DELETE FROM packs WHERE pack_id=:p', p=PACK)
            assert create_pack(db.sql, db.user_id, PACK) == PACK
            replacement.extend(db.q('SELECT incarnation FROM packs WHERE pack_id=:p', p=PACK))
            db.graph.upsert_node('Document', 'replacement', {'pack_id': PACK}, 'resource')

    event.listen(db.engine, 'before_cursor_execute', swap)
    try:
        with pytest.raises(PackNotFoundError):
            public_delete(db)
    finally:
        event.remove(db.engine, 'before_cursor_execute', swap)
    assert replacement and replacement != original
    assert db.q('SELECT incarnation FROM packs WHERE pack_id=:p', p=PACK) == replacement
    assert db.q('SELECT node_id FROM graph_nodes') == [('replacement',)]


def _late_source(env):
    env.docs.upsert_source('late', 'late text', {'pack_id': PACK})


def _skip_removal(table):
    def install(env):
        env.q('CREATE FUNCTION skip_removal() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$')
        env.q(f'CREATE TRIGGER skip_removal BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION skip_removal()')
    return install


@pytest.mark.parametrize('case', ['late_source', 'doc_nodes', 'doc_source_integrity'])
def test_residue_rolls_back_everything(db, monkeypatch, case):  # noqa: F811
    """다른 연결의 늦은 원문과 지워지지 않은 노드 문서 및 무결성 행은 전체를 되돌린다."""
    from opencrab.pack import load

    if case != 'doc_nodes':
        db.record(batch(law_item()))
    # 노드 문서에는 pack_id가 없다. 소유 조건이 아니라 지운 노드의 키로만 잔존을 찾는다.
    db.graph.upsert_node('Document', 'twin', {'pack_id': PACK}, 'resource')
    db.docs.upsert_node_doc('resource', 'Document', 'twin', {'title': 'twin'})
    if case == 'late_source':
        original = load._atomic_delete_registry

        def inject(conn, registry):
            _late_source(db)
            return original(conn, registry)

        monkeypatch.setattr(load, '_atomic_delete_registry', inject)
    else:
        _skip_removal(case)(db)
    before = db.snapshot()
    with pytest.raises(RuntimeError, match='left owned records'):
        public_delete(db)
    after = db.snapshot()
    if case == 'late_source':
        assert db.q("SELECT 1 FROM doc_sources WHERE source_id='late'") == [(1,)]
        for table in ('doc_sources', 'doc_source_integrity'):
            assert set(before[table]) <= set(after[table]), table
            del before[table], after[table]
    assert after == before


def test_collection_switch_clears_every_protected_table(db):  # noqa: F811
    from dataclasses import replace

    from opencrab.auth import principal_scope
    from opencrab.pack import load
    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_pg_env import DIM, embed, only_sessions

    db.record(batch(law_item(chunks=['body'])))
    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK}, 'resource')
    db.vec.upsert_texts(['plain text'], [{'pack_id': PACK}], ['plain'])
    first = db.q('SELECT count(*) FROM vecs WHERE pack_id=:p', p=PACK)[0][0]
    target = replace(db.target, vector_table='second_vectors')
    second = PgVectorStore(db.engine, embed, dim=DIM, collection_name='second_vectors')
    with only_sessions(set()):
        assert admin_pg.install_apply(target)['result'] == 'completed'
    second.upsert_texts(['plain text'], [{'pack_id': PACK}], ['plain'])
    # 판본 벡터는 첫 컬렉션에만 있으므로 둘째 컬렉션의 무결성 검사는 삭제 뒤에만 통과한다.
    assert admin_pg.verify(db.target)['ok']
    with principal_scope(db.principal):
        result = load.delete_pack(PACK, db.graph, db.docs, second, sql=db.sql)
    assert result[2] == first + 1
    assert db.q('SELECT count(*) FROM vecs WHERE pack_id=:p', p=PACK) == [(0,)]
    assert db.q('SELECT count(*) FROM second_vectors WHERE pack_id=:p', p=PACK) == [(0,)]
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
    assert admin_pg.verify(db.target)['ok'] and admin_pg.verify(target)['ok']


def test_delete_waits_for_graph_lock(db):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    from sqlalchemy import event, text

    from opencrab.versions import pg_delete

    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK}, 'resource')
    pids = {}

    def before(conn, cursor, statement, parameters, context, many):
        if statement.startswith('SELECT pg_advisory_xact_lock'):
            pids.setdefault('waiter', conn.connection.driver_connection.get_backend_pid())

    blocked = False
    with db.engine.connect() as holder:
        holder.execute(text('SELECT pg_advisory_xact_lock(:n, :k)'),
                       {'n': db.graph.GRAPH_WRITE_NAMESPACE, 'k': db.graph.GRAPH_WRITE_KEY})
        holder_pid = holder.connection.driver_connection.get_backend_pid()
        event.listen(db.engine, 'before_cursor_execute', before)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(pg_delete.delete, db.graph, db.docs, db.vec, db.sql, db.principal, PACK)
                deadline = monotonic() + 10
                while monotonic() < deadline and not future.done():
                    if 'waiter' in pids and db.q('SELECT :h=ANY(pg_blocking_pids(:w))',
                                                 h=holder_pid, w=pids['waiter']) == [(True,)]:
                        blocked = True
                        break
                    threading.Event().wait(0.05)
                holder.rollback()
                future.result(timeout=15)
        finally:
            event.remove(db.engine, 'before_cursor_execute', before)
    assert blocked, 'pack deletion did not wait for the graph write lock'
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
