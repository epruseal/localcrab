"""PostgreSQL 판본 설치, 해제, 백업과 정비 구간 시험(#881)."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
from dataclasses import replace

import pytest

from opencrab.stores._pg_url import application_name
from opencrab.stores.pg_graph_store import PGGraphStore
from opencrab.stores.pg_vector_store import PgVectorStore
from opencrab.versions import admin_pg as pg
from opencrab.versions import pg_schema as schema
from opencrab.versions.admin import AdminError
from opencrab.versions.errors import VersionMigrationUnsupportedError, VersionVectorUnprotectedError
from tests._version_pg_env import DIM, PG_URL, PgVersionEnv, embed, only_sessions
from tests.test_versions_admin import old_tree  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


def _has_output(stream) -> bool:
    """30초 안에 읽을 것이 생겼는지. select()는 번호가 1024 이상인 파일을 받지 못한다."""
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        return bool(selector.select(30))


@pytest.fixture
def db():
    env = PgVersionEnv()
    try:
        with only_sessions(set()):
            yield env
    finally:
        env.close()


def test_install_reinstall_rotate_uninstall(db):
    t = db.target
    assert all(store.available for store in (db.graph, db.docs, db.vec, db.sql))
    plan = pg.install_plan(t)
    assert not plan['blocked'], plan
    assert db.state() == 'absent'
    schema.reject_version_tables(db.engine)
    assert db.install()['result'] == 'installed'
    with pytest.raises(VersionMigrationUnsupportedError):
        schema.reject_version_tables(db.engine)
    assert db.install()['result'] == 'already_installed'
    graph = PGGraphStore(db.engine, schema=db.schema)
    graph.upsert_node('Agent', 'test', {})
    assert db.q('SELECT node_id FROM graph_nodes') == [('test',)]
    before = pg.verify(t, as_user='test')
    assert before['ok'] and not any(before['integrity'].values())
    assert pg.rotate_plan(t)['would_rotate']
    assert pg.rotate_apply(t)['result'] == 'rotated'
    after = pg.verify(t, as_user='test')
    assert after['record_line']['epoch'] != before['record_line']['epoch']
    assert after['digest'] == before['digest']
    assert not pg.uninstall_plan(t)['blocked']
    assert pg.uninstall_apply(t)['schema_state'] == 'absent'
    assert not pg.install_plan(t)['columns_to_add']
    assert db.install()['result'] == 'installed'


def test_reserved_before_install(db):
    db.q("INSERT INTO vecs(node_id, embedding) VALUES ('ver:reserved', '[1,2,3]')")
    assert pg.install_plan(db.target)['reserved']['row_ids_total'] == 1
    with pytest.raises(AdminError, match='reserved_ids_present'):
        db.install()
    assert db.state() == 'absent'
    db.q("UPDATE vecs SET node_id='plain', metadata=jsonb_build_object('node_id','ver:meta')")
    assert db.install()['reserved']['metadata_total'] == 1
    from sqlalchemy.exc import DBAPIError

    with db._admin.connect() as conn, pytest.raises(DBAPIError, match='reserved_id'):
        conn.execute(db.text(f'INSERT INTO "{db.schema}".vecs(node_id,embedding) VALUES (:v, :e)'),
                     {'v': 'vrev:protected', 'e': '[1,2,3]'})


def test_malformed_vector_table(db):
    db.install()
    other = replace(db.target, vector_table='malformed_vectors')
    db.q('CREATE TABLE malformed_vectors (unrelated text)')
    assert 'vector_table_missing' in pg.install_plan(other)['blocked']
    assert 'vector_table_missing' in pg.verify(other)['problems']
    with pytest.raises(AdminError, match='vector_table_missing'):
        pg.install_apply(other)
    assert db.state() == 'installed'


def test_install_new_collection(db):
    db.install()
    other = replace(db.target, vector_table='second_vectors')
    with pytest.raises(AdminError, match='vector_table_missing'):
        pg.install_apply(other)
    vec = PgVectorStore(db.engine, embed, dim=DIM, collection_name=other.vector_table)
    with pytest.raises(VersionVectorUnprotectedError):
        vec.add_texts(['one'], ids=['n1'])
    assert pg.install_apply(other)['result'] == 'completed'
    assert vec.add_texts(['one'], ids=['n1']) == ['n1']
    assert pg.uninstall_apply(other)['result'] == 'uninstalled'
    assert db.q('SELECT node_id FROM second_vectors') == [('n1',)]


@pytest.mark.parametrize('change', ['delete', 'delete_all', 'disable', 'when', 'function', 'unknown', 'columns'])
def test_graph_trigger_drift_refuses_write(db, change):
    db.install()
    spec = next(t for t in schema.triggers() if t.name == 'ver_trg_node_reserved')
    if change == 'unknown':
        db.q(spec.ddl().replace(spec.name, 'unexpected_trigger'))
    elif change == 'columns':
        db.q('ALTER TABLE version_states ADD COLUMN unexpected text')
    elif change == 'delete_all':
        for trigger in schema.triggers():
            if trigger.table in schema.GRAPH_TABLES:
                db.q(f'DROP TRIGGER {trigger.name} ON {trigger.table}')
    elif change in ('delete', 'when'):
        db.q(f'DROP TRIGGER {spec.name} ON graph_nodes')
        if change == 'when':
            db.q(spec.ddl().replace('EXECUTE FUNCTION', 'WHEN (false) EXECUTE FUNCTION'))
    elif change == 'disable':
        db.q(f'ALTER TABLE graph_nodes DISABLE TRIGGER {spec.name}')
    else:
        db.q(f'CREATE OR REPLACE FUNCTION {spec.function}() RETURNS trigger LANGUAGE plpgsql '
             'AS $$BEGIN RETURN NEW; END$$')
    assert db.state() == 'partial'
    if change == 'columns':
        with pytest.raises(AdminError, match='unexpected_object'):
            db.install()
        return
    graph = PGGraphStore(db.engine, schema=db.schema)
    assert graph._classify_schema() == 'partial'
    with pytest.raises(RuntimeError):
        graph.upsert_node('Agent', 'test', {})
    assert db.q('SELECT count(*) FROM graph_nodes') == [(0,)]
    with pytest.raises(AdminError, match='unexpected_object'):
        db.install()


@pytest.mark.parametrize('name,error', [('opencrab/old', 'old_sessions_present'),
                                        (application_name(), 'sessions_present')])
def test_other_sessions(db, name, error):
    with db.engine.connect() as other:
        pid = other.execute(db.text("SELECT pg_backend_pid(), set_config('application_name',:n,true)"),
                            {'n': name}).one()[0]
        with only_sessions({pid}):
            assert pg.install_plan(db.target)['sessions'] == {name: 1}
            with pytest.raises(AdminError, match=error):
                pg.install_apply(db.target)
    assert db.state() == 'absent'


@pytest.mark.parametrize('table', ['packs', 'vecs'])
def test_late_writer_timeout_retry(db, monkeypatch, table):
    monkeypatch.setattr(pg, 'LOCK_TIMEOUT_MS', 100)
    with db.engine.connect() as writer:
        def lock(phase):
            assert phase == 'after_session_check'
            writer.execute(db.text(f'UPDATE {table} SET pack_id=pack_id WHERE false'))  # noqa: S608

        monkeypatch.setattr(pg, 'phase_hook', lock)
        with pytest.raises(AdminError, match='retry') as err:
            db.install()
        assert err.value.extra == {'sqlstate': '55P03'}
    assert db.state() == 'absent'
    monkeypatch.setattr(pg, 'phase_hook', None)
    assert db.install()['result'] == 'installed'


def test_optional_loader_upgrade_and_refusal(db):
    from opencrab.auth import Principal
    from opencrab.pack.ownership import PackNotFoundError
    from opencrab.versions.write import record_versions
    from tests._version_env import batch, law_item

    assert pg.install_plan(db.target)['tables_to_add'] == ['version_loader_builds']
    db.install()
    before = pg.verify(db.target)['digest']
    db.q('DROP TABLE version_loader_builds')
    assert db.state() == 'installed'
    assert pg.install_plan(db.target)['objects_to_create'] == 1
    db.graph.upsert_node('Agent', 'plain', {})
    assert db.install()['result'] == 'completed'
    assert not pg.install_plan(db.target)['tables_to_add']
    # #882: 설치한 저장소의 공개 쓰기는 열려 있다. 팩이 없으므로 인가에서 쓰기 없이 거부된다.
    with pytest.raises(PackNotFoundError):
        record_versions(batch(law_item()), graph=db.graph, docs=db.docs, vec=db.vec, sql=db.sql,
                        principal=Principal(user_id='test', is_local=False, disabled=False), channel='loader')
    db.q("INSERT INTO version_loader_builds VALUES ('p','build',1,'timestamp')")
    assert pg.verify(db.target)['digest'] == before
    assert pg.uninstall_plan(db.target)['blocked'] == ['version_rows_present']
    with pytest.raises(AdminError, match='version_rows_present'):
        pg.uninstall_apply(db.target)
    db.q('ALTER TABLE version_loader_builds ALTER COLUMN built_at_us TYPE integer')
    assert db.state() == 'installed'
    for action in (pg.install_apply, pg.uninstall_apply):
        with pytest.raises(AdminError, match='unexpected_object'):
            action(db.target)
    assert db.q('SELECT build_id FROM version_loader_builds') == [('build',)]


def test_uninstall_after_history(db):
    db.install()
    with db.engine.begin() as conn:
        conn.execute(db.text('UPDATE record_clock SET last_seq=1,last_recorded_us=1'))
        conn.execute(db.text('INSERT INTO record_tx(seq,recorded_us) VALUES (1,1)'))
    with pytest.raises(AdminError, match='version_history_present'):
        pg.uninstall_apply(db.target)
    assert db.state() == 'installed'


_OLD = '''
import os, sys
sys.path.insert(0, sys.argv[1])
from opencrab.stores.pg_graph_store import PGGraphStore
store = PGGraphStore(os.environ['TEST_SCOPED_URL'], schema=sys.argv[2])
try:
    store.upsert_node('Agent', 'legacy', {})
except RuntimeError:
    assert store._classify_schema() == 'partial'
    print('refused')
else:
    from opencrab.auth import create_user
    from opencrab.stores.sql_store import SQLStore
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    sql = SQLStore(os.environ['TEST_SCOPED_URL'])
    docs = PgDocStore(store._engine, schema=sys.argv[2])
    vec = PgVectorStore(store._engine, lambda texts: [[1.,2.,3.] for _ in texts], dim=3, collection_name='vecs')
    create_user(sql, 'legacy')
    docs.upsert_source('legacy', 'body', {})
    vec.add_texts(['body'], ids=['legacy'])
    sql.close()
    print('accepted')
finally:
    store.close()
'''


def test_it17_old_session_connects_after_check(db, old_tree, tmp_path, monkeypatch):  # noqa: F811
    # 세션 검사 직후 옛 코드가 접속하면 설치 전 판정을 캐시한 채 설치 뒤에도 쓸 수 있다.
    code = _OLD.split('try:', 1)[0] + '''
from sqlalchemy import text
with store._engine.connect() as conn:
    print(conn.execute(text('SELECT pg_backend_pid()')).scalar_one(), flush=True)
    assert sys.stdin.readline().strip() == 'installed'
    store.upsert_node('Agent', 'late', {})
store.close()
'''
    children = []

    def connect_after_check(phase):
        assert phase == 'after_session_check'
        child = subprocess.Popen([sys.executable, '-c', code, str(old_tree), db.schema], cwd=tmp_path,
                                 env={**os.environ, 'TEST_SCOPED_URL': db.url}, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        children.append(child)
        assert _has_output(child.stdout)
        pid = int(child.stdout.readline())
        assert db.q('SELECT application_name <> :current FROM pg_stat_activity WHERE pid=:pid',
                    current=application_name(), pid=pid) == [(True,)]

    monkeypatch.setattr(pg, 'phase_hook', connect_after_check)
    try:
        assert db.install()['result'] == 'installed'
        children[0].communicate('installed\n', timeout=30)
        assert children[0].returncode == 0
        assert db.q('SELECT node_id FROM graph_nodes') == [('late',)]
    finally:
        for child in children:
            if child.poll() is None:
                child.stdin.close()
                child.wait(timeout=30)


def test_it16_it19_old_graph_code(db, old_tree, tmp_path):  # noqa: F811
    def run():
        result = subprocess.run([sys.executable, '-c', _OLD, str(old_tree), db.schema], cwd=tmp_path,
                                env={**os.environ, 'TEST_SCOPED_URL': db.url}, capture_output=True,
                                text=True, timeout=30, check=True)
        return result.stdout.strip()

    db.install()
    assert run() == 'refused'
    assert not db.q('SELECT node_id FROM graph_nodes')
    pg.uninstall_apply(db.target)
    assert run() == 'accepted'
    assert db.q('SELECT node_id FROM graph_nodes') == [('legacy',)]
    assert db.q('SELECT source_id FROM doc_sources') == [('legacy',)]
    assert db.q('SELECT node_id FROM vecs') == [('legacy',)]
    assert db.q('SELECT count(*) FROM packs') == [(1,)]
    generations = db.q('SELECT pack_id, incarnation, member_gen FROM packs')
    db.install()
    assert db.q('SELECT pack_id, incarnation, member_gen FROM packs') == generations


def test_unversioned_load_update_and_search(db, tmp_path, monkeypatch):
    from opencrab.auth import Principal, create_user, principal_scope
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.load import load_nodes
    from opencrab.pack.ownership import create_pack

    monkeypatch.setenv('LOCAL_DATA_DIR', str(tmp_path))
    db.install()
    owner = create_user(db.sql, 'owner')
    pack = create_pack(db.sql, owner, 'ordinary')
    builder = OntologyBuilder(db.graph, db.docs, db.sql, vec=db.vec)
    path = tmp_path / 'nodes.jsonl'
    with principal_scope(Principal(user_id=owner, is_local=False, disabled=False)):
        row = {'id': 'plain', 'node_type': 'Document', 'space': 'resource', 'properties': {'title': 'first'}}
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        assert load_nodes(pack, path, builder, {}) == (1, 0, 0)
        props = db.graph.get_node('Document', 'plain')
        assert props['title'] == 'first'
        # 적재는 같은 id에 다른 속성을 받지 않는다. 갱신은 현재 digest를 확인하는 경로로 한다.
        digest = db.graph.get_node_digest('plain')
        updated = {**props, 'title': 'updated'}
        db.graph.update_node('plain', digest, 'Document', updated, 'resource')
        db.docs.upsert_node_doc('resource', 'Document', 'plain', updated)
        assert db.graph.get_node('Document', 'plain')['title'] == 'updated'
        assert db.graph.get_node_digest('plain') != digest
        db.vec.upsert_texts(['updated'], [{'node_id': 'plain', 'pack_id': pack}], ['plain'])
        query = HybridQuery(db.vec, db.graph, doc_store=db.docs)
        outcome = query.query('updated', pack_ids=[pack], use_rerank=False)
        assert 'plain' in {hit.node_id for hit in outcome}, outcome.warnings
    assert pg.verify(db.target)['record_line']['last_seq'] == 0


def test_delete_crosses_install(db, tmp_path, monkeypatch):
    from opencrab.auth import Principal, create_user, principal_scope
    from opencrab.pack import load
    from opencrab.pack.ownership import create_pack

    monkeypatch.setenv('LOCAL_DATA_DIR', str(tmp_path))
    owner = create_user(db.sql, 'owner')
    pack = create_pack(db.sql, owner, 'sample')
    db.graph.upsert_node('Document', 'item', {'pack_id': pack, 'title': 'first'}, 'resource')
    db.docs.upsert_source('item', 'body', {'pack_id': pack})
    db.vec.add_texts(['body'], [{'pack_id': pack}], ['item'])
    original = load.authorize_delete
    states = []

    def install_between_checks(*args, **kwargs):
        row = original(*args, **kwargs)
        states.append(db.state())
        if len(states) == 1:
            db.install()
        return row

    monkeypatch.setattr(load, 'authorize_delete', install_between_checks)
    with principal_scope(Principal(user_id=owner, is_local=False, disabled=False)):
        load.delete_pack(pack, db.graph, db.docs, db.vec, sql=db.sql)
    assert states[:2] == ['absent', 'installed']
    for table in ['graph_nodes', 'doc_sources', 'vecs']:
        assert db.q(f'SELECT count(*) FROM {table}') == [(0,)]  # noqa: S608


def test_engine_session_names(db):
    from opencrab.stores.factory import _get_pg_engine
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.sql_store import SQLStore

    stores = [SQLStore(db.url), PGGraphStore(db.url, schema=db.schema), PgDocStore(db.url, schema=db.schema),
              PgVectorStore(db.url, embed, dim=DIM, collection_name='vecs')]
    shared = _get_pg_engine(db.url)
    try:
        for engine in [shared, *(store._engine for store in stores)]:
            with engine.connect() as conn:
                assert conn.execute(db.text('SHOW application_name')).scalar_one() == application_name()
    finally:
        for store in stores:
            store.close()
        shared.dispose()


@pytest.fixture
def migration_scripts(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))


def test_migrations_refuse_before_creating_targets(db, tmp_path, migration_scripts):
    import logging
    from types import SimpleNamespace

    from scripts import migrate_graph_identity, migrate_to_local

    db.install()
    target = tmp_path / 'empty.db'
    with pytest.raises(VersionMigrationUnsupportedError):
        migrate_to_local.migrate_sql(db.url, str(target), logging.getLogger(__name__))
    assert not target.exists()
    with pytest.raises(VersionMigrationUnsupportedError):
        migrate_graph_identity._store(SimpleNamespace(backend='pg', pg_url=db.url, pg_schema=db.schema))
    assert db.q('SELECT count(*) FROM graph_nodes') == [(0,)]


def test_forward_migration_refuses_installed_target(db, tmp_path, monkeypatch, capsys, migration_scripts):
    from scripts import migrate_sqlite_to_pg as migration

    db.install()
    source = tmp_path / 'source.db'
    source.touch()
    monkeypatch.setattr(sys, 'argv', ['migrate', '--only', 'doc', '--doc-db', str(source),
                                     '--pg-url', db.url, '--pg-schema', db.schema])
    assert migration.main() == 2
    output = capsys.readouterr().out
    assert 'version_migration_unsupported' in output and db.url not in output
    assert db.q('SELECT count(*) FROM doc_sources') == [(0,)]


_EXPORT = '''
import os, sys
from opencrab.versions import admin_pg
from opencrab.cli import main
original = admin_pg.target
def isolated(settings):
    target = original(settings)
    target.schema = os.environ['TEST_SCHEMA']
    return target
admin_pg.target = isolated
main(args=['versions', 'verify', '--export-snapshot'])
'''


def test_snapshot_cli(db):
    db.install()
    env = {**os.environ, 'POSTGRES_URL': db.url, 'STORAGE_MODE': 'pg', 'EMBED_COLLECTION': 'vecs',
           'VECTOR_BACKEND': 'pgvector', 'TEST_SCHEMA': db.schema}
    with subprocess.Popen([sys.executable, '-c', _EXPORT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env=env, text=True) as proc:
        try:
            assert _has_output(proc.stdout)
            report = json.loads(proc.stdout.readline())
            assert report['ok'] and proc.poll() is None
            db.graph.upsert_node('Agent', 'later', {})
            with db.engine.connect().execution_options(isolation_level='REPEATABLE READ') as conn:
                conn.execute(db.text('SET TRANSACTION SNAPSHOT :s'), {'s': report['snapshot']})
                assert not conn.execute(db.text('SELECT node_id FROM graph_nodes')).all()
            assert db.q('SELECT node_id FROM graph_nodes') == [('later',)]
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=30) == 0
