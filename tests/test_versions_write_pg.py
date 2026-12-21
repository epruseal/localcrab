"""#847 B: 실제 PostgreSQL 기록과 공개 입구의 거부를 따로 검사한다."""

from __future__ import annotations

import copy

import pytest

from opencrab.auth import Principal, create_user
from opencrab.pack.ownership import PackNotFoundError, create_pack
from opencrab.versions import admin_pg, write
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.loader_build import parse_build
from tests._version_entry import ADAPTERS
from tests._version_env import PACK, VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL, PgVersionEnv

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


class PgWrites(PgVersionEnv):
    next_input_path = VersionEnv.next_input_path

    def prepare(self, path):
        self.d, self._inputs = path, 0
        self.user_id = create_user(self.sql, 'owner', is_local=True)
        self.principal = Principal(user_id=self.user_id, is_local=True, disabled=False)
        assert create_pack(self.sql, self.user_id, PACK) == PACK
        self.install()

    def record(self, data, **kwargs):
        from opencrab.versions import pg_write

        return pg_write.record(copy.deepcopy(data), graph=self.graph, docs=self.docs, vec=self.vec,
                               sql=self.sql, principal=self.principal, channel='loader', **kwargs)

    def snapshot(self):
        tables = ['packs', 'record_clock', 'record_tx', 'logical_targets', 'versions', 'content_revisions',
                  'content_sources', 'version_states', 'state_evidence', 'result_units', 'version_loader_builds',
                  'pack_version_delete_marks', 'graph_nodes', 'graph_edges', 'doc_nodes', 'doc_sources',
                  'doc_source_integrity', 'vecs', 'ontology_nodes', 'ontology_edges']
        return {t: self.q(f'SELECT to_jsonb(r)::text FROM {t} r ORDER BY 1') for t in tables}  # noqa: S608


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCAL_DATA_DIR', str(tmp_path))
    env = PgWrites(prefix='t847')
    try:
        env.prepare(tmp_path)
        yield env
    finally:
        env.close()


@pytest.mark.parametrize('entry', ['direct', *ADAPTERS])
def test_public_write_stays_closed(db, entry):
    before = db.snapshot()
    with pytest.raises(VersionWriteError, match='version_write_unavailable'):
        if entry == 'direct':
            write.record_versions(batch(law_item()), graph=db.graph, docs=db.docs, vec=db.vec, sql=db.sql,
                                  principal=db.principal, channel='loader')
        else:
            ADAPTERS[entry](db, batch(law_item()))
    assert db.snapshot() == before


def test_record_preview_repeat_and_overlap(db):
    item = law_item(body='한글 원문', chunks=['한글'], evidence=[{'purpose': 'basis', 'ordinal': 0}])
    before = db.snapshot()
    assert db.record(batch(item, dry_run=True))['items'][0]['result'] == 'recorded'
    assert db.snapshot() == before
    result = db.record(batch(item))
    assert result['seq'] == 1
    assert result['items'][0]['result'] == 'recorded'
    assert db.q('SELECT count(*) FROM vecs') == [(2,)]
    assert db.q('SELECT count(*) FROM doc_nodes') == [(2,)]
    assert db.q('SELECT count(*) FROM state_evidence') == [(1,)]
    assert admin_pg.verify(db.target)['ok']
    saved = db.snapshot()
    assert db.record(batch(item))['seq'] is None
    with pytest.raises(VersionWriteError, match='version_period_overlap'):
        db.record(batch(law_item(version_key='overlap')))
    assert db.snapshot() == saved
    assert all(store._pg_uow is None for store in (db.sql, db.graph, db.docs, db.vec))


def test_build_claim_rollback_and_stale(db, monkeypatch):
    first, second = [parse_build({'id': str(n), 'built_at': f'2026-01-0{n}T00:00:00Z'}) for n in (1, 2)]
    before = db.snapshot()

    def fail(conn):
        assert conn.execute('SELECT last_seq FROM record_clock').fetchone()[0] == 1
        raise RuntimeError('stop before commit')

    with monkeypatch.context() as m:
        m.setattr(write, '_before_commit_hook', fail)
        with pytest.raises(RuntimeError, match='stop before commit'):
            db.record(batch(law_item()), loader_build=first)
    assert db.snapshot() == before
    db.record(batch(law_item()), loader_build=first)
    assert db.record(batch(law_item()), loader_build=second)['seq'] is None
    assert db.q('SELECT build_id FROM version_loader_builds') == [('2',)]
    saved = db.snapshot()
    for preview in (True, False):
        with pytest.raises(VersionWriteError, match='version_build_stale'):
            db.record(batch(law_item(), dry_run=preview), loader_build=first)
    assert db.snapshot() == saved


def test_no_build_table(db):
    db.q('DROP TABLE version_loader_builds')
    build = parse_build({'id': 'test', 'built_at': '2026-01-01T00:00:00Z'})
    with pytest.raises(VersionWriteError, match='version_write_unavailable'):
        db.record(batch(law_item()), loader_build=build)
    assert db.record(batch(law_item()))['seq'] == 1


def test_deleted_and_recreated_during_embedding(db, monkeypatch):
    original = db.vec.prepare_upsert_vectors
    generations = []

    def replace(texts):
        generations.append(db.q('DELETE FROM packs WHERE pack_id=:p RETURNING incarnation', p=PACK))
        assert create_pack(db.sql, db.user_id, PACK) == PACK
        generations.append(db.q('SELECT incarnation FROM packs WHERE pack_id=:p', p=PACK))
        return original(texts)

    monkeypatch.setattr(db.vec, 'prepare_upsert_vectors', replace)
    with pytest.raises(PackNotFoundError):
        db.record(batch(law_item()))
    assert generations[0] and generations[1] and generations[0] != generations[1]
    assert db.q('SELECT last_seq FROM record_clock') == [(0,)]
    assert not db.q('SELECT 1 FROM graph_nodes')
