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
