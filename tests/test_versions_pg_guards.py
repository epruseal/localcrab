"""#881 판정에서 찾은 보호 우회와 이관 진입점의 회귀 시험."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from opencrab.pack.load import _delete_pack_vectors, _vec_meta_update
from opencrab.stores._pg_url import normalize_pg_url
from opencrab.stores.pg_graph_store import PGGraphStore
from opencrab.stores.pg_vector_store import PgVectorStore
from opencrab.versions import admin_pg as pg
from opencrab.versions import pg_schema as schema
from opencrab.versions.admin import AdminError
from opencrab.versions.errors import VersionMigrationUnsupportedError
from tests._version_pg_env import DIM, PG_URL, embed
from tests.test_versions_admin_pg import db, migration_scripts  # noqa: F401
from tests.test_versions_protection_pg import env, populated  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


def test_column_filter_is_not_full_protection(populated):  # noqa: F811
    case = populated
    spec = next(s for s in schema.triggers() if s.name == 'ver_trg_node_upd')
    case.q('DROP TRIGGER ver_trg_node_upd ON graph_nodes')
    case.q(spec.ddl().replace('UPDATE ON', 'UPDATE OF node_id ON'))
    assert case.state() == 'partial'
    graph = PGGraphStore(case.engine, schema=case.schema)
    with pytest.raises(RuntimeError):
        graph.upsert_node('Agent', 'blocked', {})


@pytest.mark.parametrize('table', ['graph_edges', 'doc_nodes', 'doc_source_integrity', 'state_evidence',
                                   'version_states', 'content_sources', 'graph_nodes', 'record_tx'])
def test_truncate_protected(populated, table):  # noqa: F811
    case = populated
    before = pg.verify(case.target)['digest']
    with pytest.raises(DBAPIError, match='version_(history|content)_immutable'):
        case.q(f'TRUNCATE {table} CASCADE')
    assert pg.verify(case.target)['digest'] == before


def test_truncate_unowned_rows(env):  # noqa: F811
    env.q("INSERT INTO doc_source_integrity (source_id) VALUES ('plain')")
    env.q('TRUNCATE doc_source_integrity')
    assert env.q('SELECT count(*) FROM doc_source_integrity') == [(0,)]


@pytest.mark.parametrize('statement', ["UPDATE doc_sources SET text='changed'", "UPDATE vecs SET document='changed'"])
def test_temp_names_do_not_hide_sources(populated, statement):  # noqa: F811
    case = populated
    with case.engine.begin() as conn, pytest.raises(DBAPIError, match='version_content_immutable'):
        conn.execute(case.text('CREATE TEMP TABLE content_sources(source_id text, content_id text) ON COMMIT DROP'))
        conn.execute(case.text(statement))


@pytest.mark.parametrize('extra', ['rls', 'trigger', 'index', 'policy', 'identity', 'unique'])
def test_refuse_unexpected_loader_table(env, extra):  # noqa: F811
    case = env
    if extra == 'rls':
        case.q("INSERT INTO version_loader_builds VALUES ('p','b',1,'time')")
        case.q('ALTER TABLE version_loader_builds ENABLE ROW LEVEL SECURITY')
        case.q('ALTER TABLE version_loader_builds FORCE ROW LEVEL SECURITY')
    elif extra == 'trigger':
        case.q('CREATE TRIGGER extra BEFORE DELETE ON version_loader_builds '
               'FOR EACH ROW EXECUTE FUNCTION ver_fn_rtx_del()')
    elif extra == 'policy':
        case.q('CREATE POLICY extra ON version_loader_builds USING (false)')
    elif extra == 'identity':
        case.q('ALTER TABLE version_loader_builds ALTER COLUMN built_at_us ADD GENERATED ALWAYS AS IDENTITY')
    elif extra == 'unique':
        case.q('CREATE UNIQUE INDEX extra ON version_loader_builds(build_id)')
    else:
        case.q('CREATE INDEX extra ON version_loader_builds(build_id)')
    objects = ("SELECT oid FROM pg_class WHERE relnamespace=current_schema()::regnamespace "
               "AND (relname LIKE 'version_loader_builds%' OR relname='extra') ORDER BY oid")
    before = case.q(objects)
    assert before and 'unexpected_object' in pg.uninstall_plan(case.target)['blocked']
    for action in (pg.install_apply, pg.uninstall_apply):
        with pytest.raises(AdminError, match='unexpected_object'):
            action(case.target)
        assert case.q(objects) == before
    if extra == 'rls':
        case.q('ALTER TABLE version_loader_builds DISABLE ROW LEVEL SECURITY')
        assert case.q('SELECT build_id FROM version_loader_builds') == [('b',)]


@pytest.mark.parametrize('kind', ['doc', 'sql', 'vector'])
def test_direct_migration_refuses_before_source_read(env, migration_scripts, tmp_path, monkeypatch, kind):  # noqa: F811
    from scripts import migrate_sqlite_to_pg as migration

    source = tmp_path / 'source.db'
    source.touch()

    def unexpected(*args):
        pytest.fail('read the source before checking the target')

    monkeypatch.setattr(migration, '_sqlite_conn', unexpected)
    monkeypatch.setattr(migration, '_vec_sqlite_conn', unexpected)
    args = {'doc': (env.schema,), 'sql': (env.url,), 'vector': ('vectors', 'vecs', DIM, 10)}
    with pytest.raises(VersionMigrationUnsupportedError):
        getattr(migration, 'migrate_' + kind)(str(source), env.engine, *args[kind], batch=10, limit=None, dry_run=False)
    assert env.q('SELECT count(*) FROM record_tx') == [(1,)]


def test_migration_checks_visible_registry(env, migration_scripts, tmp_path):  # noqa: F811
    from scripts import migrate_to_local

    first = env.schema + '_empty'
    env.q(f'CREATE SCHEMA {first}')
    try:
        url = env.url.replace('search_path%3D', f'search_path%3D{first}%2C')
        engine = create_engine(normalize_pg_url(url))
        try:
            with engine.connect() as conn:
                assert conn.execute(env.text('SELECT current_schema()')).scalar_one() == first
                for table in ('packs', 'record_tx'):
                    resolved = conn.execute(env.text('SELECT to_regclass(:t) = to_regclass(:expected)'),
                                            {'t': table, 'expected': f'{env.schema}.{table}'})
                    assert resolved.scalar_one() is True
            with pytest.raises(VersionMigrationUnsupportedError):
                schema.reject_version_tables(engine)
            dest = tmp_path / 'dest.db'
            with pytest.raises(VersionMigrationUnsupportedError):
                migrate_to_local.migrate_sql(url, str(dest), logging.getLogger(__name__))
            assert not dest.exists()
        finally:
            engine.dispose()
    finally:
        env.q(f'DROP SCHEMA {first}')


@pytest.mark.parametrize('change', ['DROP CONSTRAINT vecs_pkey', 'ALTER COLUMN embedding DROP NOT NULL'])
def test_vector_contract(db, change):  # noqa: F811
    db.q(f'ALTER TABLE vecs {change}')
    assert not pg.install_plan(db.target)['vector']['layout_ok']
    with pytest.raises(AdminError, match='vector_table_missing'):
        db.install()
    assert db.state() == 'absent'


def test_digest_independent_of_connection_zone(populated):  # noqa: F811
    case = populated
    digests = []
    with pg._read_tx(case.target) as conn:
        for zone in ('UTC', 'Asia/Seoul', 'UTC'):
            conn.execute(case.text("SELECT set_config('TimeZone', :zone, true)"), {'zone': zone})
            digests.append(pg._verify_conn(conn, case.target, pack=None, as_user=None)['digest'])
    assert digests[0] == digests[1] == digests[2]


def test_digest_distinguishes_jsonb_numbers(populated):  # noqa: F811
    case = populated
    hashes = []
    for number in ('1', '1.0', '1.0000000000000001'):
        saved = case.q("UPDATE graph_nodes SET properties=jsonb_set(properties,'{n}',CAST(:n AS jsonb)) "
                       "WHERE node_id='law:A' RETURNING properties->>'n'", n=number)
        assert saved == [(number,)]
        hashes.append(pg.verify(case.target)['digest']['tables']['graph_nodes']['sha256'])
    assert len(set(hashes)) == len(hashes)


@pytest.mark.parametrize(('table', 'column', 'trigger', 'key'), [
    ('version_states', 'attrs', 'ver_trg_state_upd', 'version_states'),
    ('vecs', 'metadata', 'ver_vtrg_upd', 'vectors'),
])
def test_digest_preserves_nested_jsonb_precision(populated, table, column, trigger, key):  # noqa: F811
    from tests.test_versions_protection_pg import mutation

    hashes = []
    for number in ('1.0', '1.0000000000000001'):
        sql = (f"UPDATE {table} SET {column}=jsonb_set({column}, '{{n}}', "  # noqa: S608
               f"CAST('[{number}]' AS jsonb))")
        with mutation(populated, table, trigger, sql) as report:
            hashes.append(report['digest']['tables'][key]['sha256'])
    assert hashes[0] != hashes[1]


@pytest.mark.parametrize('method', ['metadata', 'delete'])
def test_pack_writes_require_vector_protection(env, method):  # noqa: F811
    table = 'unprotected_vectors'
    vec = PgVectorStore(env.engine, embed, dim=DIM, collection_name=table)
    env.q("INSERT INTO unprotected_vectors(node_id,pack_id,embedding,metadata) VALUES ('n','p','[1,2,3]','{}')")

    def write():
        if method == 'metadata':
            return _vec_meta_update(vec, 'n', {'pack_id': 'p'}, 'p')
        return _delete_pack_vectors('p', vec, True)[2]

    assert not write()
    assert env.q('SELECT node_id,metadata FROM unprotected_vectors') == [('n', {})]
    assert pg.install_apply(replace(env.target, vector_table=table))['result'] == 'completed'
    assert write()
