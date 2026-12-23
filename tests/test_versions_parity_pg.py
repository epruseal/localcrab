"""#847: 대역 이관 없이 두 실제 쓰기 함수로 #840의 등가 질의를 반복한다."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.pack.ownership import create_pack
from opencrab.versions import cursor, pg_delete, write
from tests import _version_read_cases as cases
from tests import test_versions_read_pg as reference
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests._version_read_env import FIXED_NOW_US, ReadEnv
from tests.test_versions_write_pg import db  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


class WrittenPair(reference.Pair):
    """시계와 epoch만 맞춘다. 서버가 발급한 세대 때문에 커서의 범위 digest는 서로 다르다."""

    def __init__(self, env, pg, monkeypatch):
        self.env = env
        self.monkeypatch = monkeypatch
        self.mirrors = [pg]
        pg.context = lambda: {'neo4j': pg.graph, 'mongo': pg.docs, 'chroma': pg.vec, 'sql': pg.sql}
        pg.incarnation = False  # 기존 비교기의 서로 다른 세대 경로를 쓴다.
        create_pack(pg.sql, pg.user_id, OTHER)
        pg.q('UPDATE record_clock SET epoch=:epoch', epoch=cases.epoch(env))
        monkeypatch.setattr(write, 'time', SimpleNamespace(time_ns=lambda: (FIXED_NOW_US - 1000000) * 1000))
        record, seed_node, seed_edge = env.record, env.seed_node, cases.seed_edge

        def both(data):
            result = record(data)
            assert pg.record(data) == result
            return result

        def plain(ident):
            seed_node(ident)
            props = {'pack_id': PACK, 'owner_id': pg.user_id, 'name': ident}
            pg.graph.upsert_node('Document', ident, props, 'resource')
            pg.docs.upsert_node_doc('resource', 'Document', ident, props)
            pg.sql.register_node('resource', 'Document', ident)

        def edge(store, source, relation, target, kind):
            # #840의 비정상 도착점 방어 사례만 두 시험 스키마에 별도로 만든다.
            seed_edge(store, source, relation, target, kind)
            with pg.engine.begin() as conn:
                for name in ('ver_trg_edge_ins', 'ver_trg_edge_reserved'):
                    conn.exec_driver_sql(f'ALTER TABLE graph_edges DISABLE TRIGGER {name}')
                conn.execute(pg.text('INSERT INTO graph_edges (from_type,from_id,relation,to_type,to_id,properties) '
                                     "SELECT node_type,node_id,:rel,:kind,:target,jsonb_build_object('pack_id',"
                                     "properties->>'pack_id') FROM graph_nodes WHERE node_id=:src"),
                             {'rel': relation, 'kind': kind, 'target': target, 'src': source})
                for name in ('ver_trg_edge_ins', 'ver_trg_edge_reserved'):
                    conn.exec_driver_sql(f'ALTER TABLE graph_edges ENABLE TRIGGER {name}')

        monkeypatch.setattr(env, 'record', both)
        monkeypatch.setattr(env, 'seed_node', plain)
        monkeypatch.setattr(cases, 'seed_edge', edge)

    def sync(self):
        # 원본을 상대 저장소로 복제하지 않는다.
        assert self.mirrors[0].q('SELECT last_seq FROM record_clock') == [
            (self.env.scalar('SELECT last_seq FROM record_clock'),)]

    def pg_call(self, mirror, **args):
        from opencrab.mcp import tools

        self.monkeypatch.setattr(tools, '_get_context', mirror.context)
        with principal_scope(mirror.principal):
            return tools.dispatch_tool('ontology_versions', args)


@pytest.fixture
def written(db, tmp_path, monkeypatch):  # noqa: F811
    env = ReadEnv(tmp_path / 'local', monkeypatch)
    try:
        yield WrittenPair(env, db, monkeypatch)
    finally:
        env.close()


@pytest.mark.parametrize('name', sorted(cases.AS_OF_CASES))
def test_actual_as_of(written, name):
    reference.test_qt12_as_of_cases_match(written, name)


def test_actual_overlap(written, monkeypatch):
    reference.test_qt12_overlap_seed_matches(written, monkeypatch)


def test_actual_timeline_and_history(written):
    reference.test_qt12_timeline_and_history_match(written)


def test_actual_order(written, monkeypatch):
    reference.test_qt12_non_ascii_ids_and_ties(written, monkeypatch)


def test_actual_locator(written, monkeypatch):
    reference.test_qt12_locator_round_trip_on_both(written, monkeypatch)


@pytest.mark.parametrize('mode', ['some', 'list', 'empty', 'omitted', 'plain'])
def test_finalize_reporting(written, mode):
    """입력 집합의 유무와 범위를 구분하고 다른 팩의 판본은 보고하지 않는다. 적재기는 목록을 넘긴다."""
    from opencrab.pack import load

    pg = written.mirrors[0]
    other = written.env.record(batch(law_item('foreign'), pack=OTHER))['items'][0]['version_id']
    ids = []
    if mode != 'plain':
        result = written.env.record(batch(law_item('first'), law_item('second')))
        ids = [item['version_id'] for item in result['items']]
    sent = {'some': {ids[0], other} if ids else set(), 'list': [ids[0], other] if ids else [], 'empty': set(),
            'omitted': None, 'plain': None}[mode]
    before = pg.snapshot()
    lite_before = written.env.counts()
    reports = []
    for env in (written.env, pg):
        with principal_scope(env.principal):
            live = load.live_pack_state(PACK, env.graph, env.docs, env.vec)
            reports.append(load.incremental_finalize(PACK, env.graph, env.docs, env.vec, live, {'first'}, set(),
                                                     set(), True, 1, 0, sql=env.sql, version_input=sent))
    assert reports[0] == reports[1]
    if mode == 'plain':
        assert set(reports[1]) == {'node_del', 'chunk_del', 'edge_del', 'vec_orphan_del', 'doc_orphan_del',
                                   'delete_failed', 'delete_deferred'}
    else:
        assert reports[1]['versions_absent'] == (sorted(ids) if mode == 'empty' else [ids[1]])
    assert pg.snapshot() == before
    assert written.env.counts() == lite_before


def test_actual_recreate(written):
    pg = written.mirrors[0]
    written.env.record(batch(law_item('first'), law_item('second')))
    first = written.pg_call(pg, mode='as_of', limit=1)
    token = first['next_cursor']
    assert cursor.decode(token)['digest']
    assert written.pg_call(pg, cursor=token, limit=1)['items']
    pg_delete.delete(pg.graph, pg.docs, pg.vec, pg.sql, pg.principal, PACK)
    assert create_pack(pg.sql, pg.user_id, PACK) == PACK
    assert written.pg_call(pg, cursor=token, limit=1) == {'error': 'cursor_stale', 'detail': 'pack_changed'}
