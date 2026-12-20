"""PostgreSQL 판본 fork의 내부 경로와 공개 거부(#847)."""

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import fork
from opencrab.versions import admin_pg, pg_delete
from opencrab.versions.errors import VersionWriteError
from tests._version_env import PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_versions_write_pg import db  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


def run(env, action):
    with principal_scope(env.principal):
        return action(env.sql, env.graph, env.docs, env.vec, None,
                      OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec), principal=env.principal,
                      src_pack_id=PACK, new_pack_id='copy')


def test_public_fork_refuses_without_reservation(db):  # noqa: F811
    db.record(batch(law_item()))
    before = db.snapshot()
    assert run(db, fork.fork_pack)['error'] == 'version_fork_unsupported'
    assert db.snapshot() == before


def test_fork_current_only_and_lineage(db, monkeypatch):  # noqa: F811
    original = db.record(batch(law_item('law:X', body='old')))
    expected = {'epoch': original['epoch'], 'recorded_from_seq': original['seq']}
    db.record(batch(law_item('law:X', body='new', expected=expected, evidence=[{'purpose': 'basis', 'ordinal': 0}])))
    monkeypatch.setattr(fork, '_after_snapshot_hook', lambda: db.record(batch(law_item('law:late'))))
    result = run(db, fork._fork_pg_versions)
    assert result.get('status') == 'ok', result
    assert db.q("SELECT forked_from_id FROM logical_targets WHERE pack_id='copy'") == [('law:X',)]
    assert db.q("SELECT text FROM doc_sources WHERE metadata->>'pack_id'='copy' AND metadata ? 'content_id'") == [('new',)]
    assert db.q("SELECT count(*) FROM versions WHERE pack_id='copy'") == [(1,)]
    pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, PACK)
    assert admin_pg.verify(db.target)['ok']
    with pytest.raises(VersionWriteError, match='fork_copy_reingest_forbidden'):
        db.record(batch(law_item('law:X'), pack='copy'))


def test_replaced_reservation_is_untouched(db, monkeypatch):  # noqa: F811
    from opencrab.versions import pg_fork

    db.record(batch(law_item()))
    original = pg_fork.Reservation.row
    replacements = []

    def replace(reservation):
        if not replacements:
            db.q("DELETE FROM packs WHERE pack_id='copy'")
            replacements.extend(db.q("INSERT INTO packs (pack_id,owner_id,status,forked_from,visibility) "
                                     "VALUES ('copy',:u,'creating',:p,'private') RETURNING incarnation",
                                     u=db.user_id, p=PACK))
            assert replacements[0][0] != reservation.generation
        return original(reservation)

    monkeypatch.setattr(pg_fork.Reservation, 'row', replace)
    assert 'error' in run(db, fork._fork_pg_versions)
    assert db.q("SELECT incarnation FROM packs WHERE pack_id='copy' AND status='creating'") == replacements
    assert not db.q("SELECT 1 FROM graph_nodes WHERE properties->>'pack_id'='copy'")


def test_fork_group_failure_is_partial(db, monkeypatch):  # noqa: F811
    from opencrab.versions import fork as versions

    db.record(batch(law_item()))

    def fail(*args, **kwargs):
        raise VersionWriteError('version_digest_mismatch')

    monkeypatch.setattr(versions, '_write_group', fail)
    result = run(db, fork._fork_pg_versions)
    assert result['status'] == 'partial', result
    assert db.q("SELECT status FROM packs WHERE pack_id='copy'") == [('partial',)]
    assert not db.q("SELECT 1 FROM versions WHERE pack_id='copy'")
    pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, 'copy')
    assert admin_pg.verify(db.target)['ok']
