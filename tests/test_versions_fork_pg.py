"""PostgreSQL 판본 fork의 공개 경로(#847, #882)."""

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


def test_public_fork_refuses_an_incomplete_install_before_reservation(db):  # noqa: F811
    """#882: 판본 행이 있는데 보호가 빠진 저장소의 공개 fork는 예약 전에 거부하고 아무것도 쓰지 않는다."""
    db.record(batch(law_item()))
    db.q('DROP TRIGGER ver_trg_unit_upd ON result_units')
    before = db.snapshot()
    assert run(db, fork.fork_pack)['error'] == 'version_fork_unsupported'
    assert db.snapshot() == before


def test_public_fork_refuses_a_vector_store_on_another_engine_before_reservation(db):  # noqa: F811
    """#882: 벡터 저장소만 다른 엔진이면 계약 오류 ``version_fork_unsupported``로 예약 전에 거부한다."""
    from sqlalchemy import create_engine

    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
    from opencrab.stores.pg_vector_store import PgVectorStore

    db.record(batch(law_item()))
    before = db.snapshot()
    other = create_engine(normalize_pg_url(db.url), connect_args=pg_connect_args(db.url))
    try:
        db.vec = PgVectorStore(other, db.vec._ef, dim=db.vec._dim, collection_name=db.vec._table)
        assert run(db, fork.fork_pack)['error'] == 'version_fork_unsupported'
    finally:
        other.dispose()
    assert db.snapshot() == before


def test_public_fork_refuses_a_missing_version_table_before_reservation(db):  # noqa: F811
    """#882: ``logical_targets`` 표가 없는 불완전 설치도 판본 표를 읽기 전에 ``version_fork_unsupported``로 거부한다."""
    db.record(batch(law_item()))
    db.q('DROP TABLE logical_targets CASCADE')
    before = db.q('SELECT to_jsonb(r)::text FROM packs r ORDER BY 1')
    assert run(db, fork.fork_pack)['error'] == 'version_fork_unsupported'
    assert db.q('SELECT to_jsonb(r)::text FROM packs r ORDER BY 1') == before


def test_fork_current_only_and_lineage(db, monkeypatch):  # noqa: F811
    original = db.record(batch(law_item('law:X', body='old')))
    expected = {'epoch': original['epoch'], 'recorded_from_seq': original['seq']}
    db.record(batch(law_item('law:X', body='new', expected=expected, evidence=[{'purpose': 'basis', 'ordinal': 0}])))
    monkeypatch.setattr(fork, '_after_snapshot_hook', lambda: db.record(batch(law_item('law:late'))))
    result = run(db, fork.fork_pack)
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
    assert 'error' in run(db, fork.fork_pack)
    assert db.q("SELECT incarnation FROM packs WHERE pack_id='copy' AND status='creating'") == replacements
    assert not db.q("SELECT 1 FROM graph_nodes WHERE properties->>'pack_id'='copy'")


def test_fork_group_failure_is_partial(db, monkeypatch):  # noqa: F811
    from opencrab.versions import fork as versions

    db.record(batch(law_item()))

    def fail(*args, **kwargs):
        raise VersionWriteError('version_digest_mismatch')

    monkeypatch.setattr(versions, '_write_group', fail)
    result = run(db, fork.fork_pack)
    assert result['status'] == 'partial', result
    assert db.q("SELECT status FROM packs WHERE pack_id='copy'") == [('partial',)]
    assert not db.q("SELECT 1 FROM versions WHERE pack_id='copy'")
    pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, 'copy')
    assert admin_pg.verify(db.target)['ok']


def test_group_stops_after_reservation_is_replaced(db, monkeypatch):  # noqa: F811
    """묶음 쓰기 직전에 예약이 다른 세대로 바뀌면 새 행에 아무것도 쓰지 않는다."""
    from opencrab.versions import pg_fork

    db.record(batch(law_item()))
    original = pg_fork.Reservation.group
    replaced = []

    def replace(self, col, group, channel):
        if not replaced:
            pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, self.pack)
            replaced.extend(db.q("INSERT INTO packs (pack_id,owner_id,status,forked_from,visibility) "
                                 "VALUES (:d,:u,'creating',:p,'private') RETURNING incarnation, status",
                                 d=self.pack, u=db.user_id, p=PACK))
            assert replaced[0][0] != self.generation
        return original(self, col, group, channel)

    monkeypatch.setattr(pg_fork.Reservation, 'group', replace)
    result = run(db, fork.fork_pack)
    assert result.get('status') != 'ok', result
    assert db.q("SELECT incarnation, status FROM packs WHERE pack_id='copy'") == replaced
    assert not db.q("SELECT 1 FROM logical_targets WHERE pack_id='copy'")
    assert not db.q("SELECT 1 FROM graph_nodes WHERE properties->>'pack_id'='copy'")
    assert not db.q("SELECT 1 FROM vecs WHERE pack_id='copy'")


def test_failure_before_writes_removes_own_reservation(db, monkeypatch):  # noqa: F811
    db.record(batch(law_item()))
    original = fork._count_pack_vectors

    def count(vec, pack_id, cap):
        return 1 if pack_id == 'copy' else original(vec, pack_id, cap)

    monkeypatch.setattr(fork, '_count_pack_vectors', count)
    before = db.snapshot()
    result = run(db, fork.fork_pack)
    assert 'error' in result and 'status' not in result, result
    assert db.snapshot() == before


@pytest.mark.parametrize('rule', ['plain', 'protection'])
def test_group_failure_log_keeps_body_out(db, caplog, rule):  # noqa: F811
    marker = 'synthetic-body-for-log-check'
    db.record(batch(law_item(body=marker)))
    message = 'synthetic-error-for-log-check' if rule == 'plain' else 'version_owner_mismatch'
    db.q("CREATE FUNCTION reject_copy() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
         f"RAISE EXCEPTION '{message}'; END $$")
    db.q('CREATE TRIGGER reject_copy BEFORE INSERT ON doc_sources FOR EACH ROW EXECUTE FUNCTION reject_copy()')
    caplog.clear()
    result = run(db, fork.fork_pack)
    expected = 'version_write_failed' if rule == 'plain' else 'version_owner_mismatch'
    assert result['status'] == 'partial', result
    assert expected in str(result) and marker not in str(result)
    assert marker not in caplog.text and 'synthetic-error-for-log-check' not in caplog.text
    assert not db.q("SELECT 1 FROM versions WHERE pack_id='copy'")
