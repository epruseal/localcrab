"""실제 판본 행을 넣어 PostgreSQL 보호 규칙과 검증 결과를 대조한다(#881)."""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from sqlalchemy.exc import DBAPIError

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import fork
from opencrab.pack.ownership import create_pack
from opencrab.versions import admin_pg as pg
from opencrab.versions import schema
from opencrab.versions.admin import AdminError
from tests._version_env import PACK, VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL, PgVersionEnv, only_sessions

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


@pytest.fixture
def env():
    db = PgVersionEnv()
    try:
        with only_sessions(set()):
            db.uid = create_user(db.sql, 'owner')
            assert create_pack(db.sql, db.uid, PACK) == PACK
            db.install()
            yield db
    finally:
        db.close()


def populate(db, tmp_path, monkeypatch):
    """기존 SQLite 기록기가 만든 합성 자료를 PostgreSQL 제약과 트리거 아래에서 같은 순서로 넣는다."""
    local = VersionEnv(tmp_path / 'source', monkeypatch)
    try:
        item = law_item('law:A', body='body', chunks=['chunk'], evidence=[{'purpose': 'basis', 'ordinal': 0}])
        result = local.record(batch(item))
        assert result['items'][0]['result'] == 'recorded'
        with db.engine.begin() as conn:
            conn.execute(db.text('UPDATE record_clock SET last_seq=1, last_recorded_us=:us'),
                         {'us': local.scalar('SELECT last_recorded_us FROM record_clock')})
            for table in ('graph_nodes', 'doc_nodes', 'doc_sources', 'doc_source_integrity',
                          *schema.TABLES[2:], 'record_tx'):
                cur = local.conn.execute(f'SELECT * FROM {table}')  # noqa: S608
                names = [d[0] for d in cur.description]
                for row in cur:
                    data = dict(zip(names, row, strict=True))
                    if table == 'record_tx' and data['seq'] == 0:
                        continue
                    if table == 'doc_sources':
                        conn.execute(db.text('INSERT INTO vecs(node_id, pack_id, embedding, document, metadata) '
                                             "VALUES (:source_id, :p, '[1,2,3]', :text, :metadata)"),
                                     {**data, 'p': PACK})
                    if table == 'graph_nodes':
                        props = json.loads(data['properties'])
                        data['properties'] = json.dumps({**props, 'n': 1})
                    if table == 'content_revisions':
                        conn.execute(db.text("INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) "
                                             "VALUES ('Document',:id,'cites','Document','law:A',jsonb_build_object('pack_id',CAST(:p AS text)))"),
                                     {'id': data['content_id'], 'p': PACK})
                    sql = f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join(':' + c for c in names)})"
                    conn.execute(db.text(sql), data)
    finally:
        local.close()


@pytest.fixture
def populated(env, tmp_path, monkeypatch):
    populate(env, tmp_path, monkeypatch)
    return env


@contextmanager
def mutation(db, table, trigger, sql):
    # 수정할 표의 해당 트리거만 끈다. 검증 때는 다시 켠다. 종료할 때 변경을 되돌린다.
    with db.engine.connect() as conn, conn.begin() as tx:
        if trigger:
            conn.execute(db.text(f'ALTER TABLE {table} DISABLE TRIGGER {trigger}'))
        assert conn.execute(db.text(sql)).rowcount > 0
        if trigger:
            conn.execute(db.text(f'ALTER TABLE {table} ENABLE TRIGGER {trigger}'))
        yield pg._verify_conn(conn, db.target, pack=PACK, as_user=db.uid)
        tx.rollback()


@pytest.mark.parametrize(('table', 'trigger', 'sql', 'violation'), [
    ('doc_nodes', 'ver_trg_docnode_own',
     "UPDATE doc_nodes SET properties=properties || jsonb_build_object('pack_id','other') WHERE node_id='law:A'",
     'target_doc_node_pack'),
    ('vecs', 'ver_vtrg_own',
     "UPDATE vecs SET metadata=metadata || jsonb_build_object('pack_id','other') "
     "WHERE node_id IN (SELECT source_id FROM content_sources WHERE role='chunk')",
     'source_vector_mismatch'),
    ('vecs', 'ver_vtrg_own',
     "UPDATE vecs SET pack_id='other' "
     "WHERE node_id IN (SELECT source_id FROM content_sources WHERE role='chunk')",
     'source_vector_mismatch'),
])
def test_verify_reports_wrong_json_pack(populated, table, trigger, sql, violation):
    """문서의 팩, 벡터의 JSONB 팩과 팩 열 가운데 하나만 달라도 전체 검증이 실패한다."""
    with mutation(populated, table, trigger, sql) as report:
        assert not report['ok'] and 'integrity_violations' in report['problems']
        assert {k: v for k, v in report['integrity'].items() if v} == {violation: 1}


def test_digest_and_results(populated):
    db = populated
    base = pg.verify(db.target, pack=PACK, as_user=db.uid)
    assert base['ok'], base['problems']
    assert base['results']['locators'] and not base['results']['locator_errors']
    assert base['results']['pages'] > base['results']['queries']
    assert base['results']['row_kinds'].get('edge')
    for name, table, trigger, sql in [
        ('vectors', 'vecs', 'ver_vtrg_upd', "UPDATE vecs SET embedding='[3,1,2]'"),
        ('packs', 'packs', None, 'UPDATE packs SET member_gen=member_gen+1'),
        ('doc_source_integrity', 'doc_source_integrity', 'ver_trg_integ_upd',
         'UPDATE doc_source_integrity SET source_integrity=NULL'),
        ('state_evidence', 'state_evidence', 'ver_trg_evidence_upd',
         'UPDATE state_evidence SET length_bytes=1,offset_bytes=0'),
    ]:
        with mutation(db, table, trigger, sql) as report:
            changed = [k for k, v in report['digest']['tables'].items() if v != base['digest']['tables'][k]]
            assert changed == [name]
            if name in ('doc_source_integrity', 'state_evidence'):
                assert report['results']['sha256'] != base['results']['sha256']
    assert pg.verify(db.target, pack=PACK, as_user=db.uid) == base


def test_tzdata_and_result_order(populated, monkeypatch):
    from opencrab.versions import read, timevalue
    from tests.test_versions_admin import _ShiftedSeoul

    db = populated
    before = pg.verify(db.target, as_user=db.uid)
    monkeypatch.setattr(timevalue, 'tzdata_version', lambda: 'new')
    unchanged = pg.verify(db.target)['tzdata']
    assert unchanged['checked'] == 1 and not unchanged['stale']
    original_zone = timevalue.zone
    with monkeypatch.context() as patch:
        patch.setattr(timevalue, 'zone', lambda name, item=None: _ShiftedSeoul() if name == 'Asia/Seoul'
                      else original_zone(name, item=item))
        changed = pg.verify(db.target)['tzdata']
        assert changed['stale_count'] == 1 and changed['stale'][0]['reason'] == 'changed'
    original = read.read_with_reader
    for variant in ('key', 'page'):
        def alter(reader, request, principal, variant=variant):
            result = original(reader, request, principal)
            if variant == 'key' and reader.key_sink:
                reader.key_sink[0] = ['other']
            if variant == 'page':
                result['next_cursor'] = None
            return result

        monkeypatch.setattr(read, 'read_with_reader', alter)
        after = pg.verify(db.target, as_user=db.uid)
        assert after['digest'] == before['digest']
        assert after['results']['sha256'] != before['results']['sha256']
        if variant == 'page':
            assert after['results']['pages'] < before['results']['pages']


def test_protection(populated):
    db = populated
    with pytest.raises(AdminError, match='version_rows_present'):
        pg.uninstall_apply(db.target)
    for statement in [
        "UPDATE graph_nodes SET properties=jsonb_set(properties,'{n}','1.0') WHERE node_id LIKE 'vrev:%'",
        "UPDATE graph_edges SET relation='other'", "UPDATE doc_nodes SET node_type='Other' WHERE node_id LIKE 'vrev:%'",
        "UPDATE doc_sources SET text='other'", 'UPDATE doc_source_integrity SET source_integrity=NULL',
        "UPDATE vecs SET embedding='[3,2,1]'", "UPDATE vecs SET node_id=node_id || 'x'",
        "UPDATE vecs SET document='new'", "UPDATE vecs SET metadata=metadata || jsonb_build_object('n',1)",
        'TRUNCATE vecs', 'DELETE FROM vecs', 'DELETE FROM doc_source_integrity', 'DELETE FROM doc_sources',
        'DELETE FROM graph_edges', "DELETE FROM doc_nodes WHERE node_id LIKE 'vrev:%'",
        "DELETE FROM graph_nodes WHERE node_id LIKE 'vrev:%'",
    ]:
        with pytest.raises(DBAPIError, match='version_content_immutable'):
            db.q(statement)
    for table, field in [('graph_nodes', 'properties'), ('graph_edges', 'properties'), ('doc_nodes', 'properties'),
                         ('doc_sources', 'metadata'), ('vecs', 'metadata')]:
        with pytest.raises(DBAPIError, match='version_owner_mismatch'):
            db.q(f"UPDATE {table} SET {field}=jsonb_set({field},'{{pack_id}}',to_jsonb('other'::text))")  # noqa: S608
    with pytest.raises(DBAPIError, match='version_owner_mismatch'):
        db.q("UPDATE vecs SET pack_id='other'")
    for table, col in [('graph_nodes', 'node_id'), ('doc_sources', 'source_id'), ('vecs', 'node_id'),
                       ('doc_nodes', 'space,node_id')]:
        with pytest.raises(DBAPIError, match='reserved_id'):
            db.q(f"INSERT INTO {table} SELECT * FROM {table} WHERE {col.split(',')[-1]} LIKE 'vrev:%' "  # noqa: S608
                 f"ON CONFLICT ({col}) DO UPDATE SET {col.split(',')[-1]}=EXCLUDED.{col.split(',')[-1]}")
    db.q('UPDATE graph_nodes SET properties=properties')
    db.q('UPDATE vecs SET embedding=embedding, metadata=metadata')
    db.q('INSERT INTO pack_version_delete_marks VALUES (:p,pg_current_xact_id())', p=PACK)
    for table in schema.TABLES:
        with pytest.raises(DBAPIError, match='version_history_immutable'):
            db.q(f'DELETE FROM {table}')  # noqa: S608
    with db.engine.begin() as conn:
        conn.execute(db.text('INSERT INTO pack_version_delete_marks VALUES (:p,pg_current_xact_id())'), {'p': PACK})
        for table in schema.DELETE_ORDER:
            assert conn.execute(db.text(f'DELETE FROM {table}')).rowcount > 0  # noqa: S608
    with pytest.raises(AdminError, match='version_history_present'):
        pg.uninstall_apply(db.target)


def run_fork(db):
    principal = Principal(user_id=db.uid, is_local=False, disabled=False)
    with principal_scope(principal):
        return fork.fork_pack(db.sql, db.graph, db.docs, db.vec, None,
                              OntologyBuilder(db.graph, db.docs, db.sql, vec=db.vec),
                              principal=principal, src_pack_id=PACK, new_pack_id='copy')


def test_fork_copies_versions_after_install(populated):
    """#882: 판본을 설치한 PostgreSQL의 공개 fork는 현재 판본을 복사한다."""
    db = populated
    result = run_fork(db)
    assert result.get('status') == 'ok', result
    assert db.q("SELECT count(*) FROM logical_targets WHERE pack_id='copy'") == [(1,)]


def test_fork_snapshot(env, tmp_path, monkeypatch):
    db = env
    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK, 'title': 'test', 'owner_id': db.uid}, 'resource')
    monkeypatch.setattr(fork, '_after_snapshot_hook', lambda: populate(db, tmp_path, monkeypatch))
    result = run_fork(db)
    assert result.get('status') == 'ok', result
    assert db.q('SELECT logical_id FROM logical_targets') == [('law:A',)]
    assert db.q("SELECT count(*) FROM graph_nodes WHERE properties->>'pack_id'='copy' AND node_id LIKE 'vrev:%'") == [(0,)]
