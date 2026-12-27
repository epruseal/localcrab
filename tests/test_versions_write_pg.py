"""#847 B, #882: 실제 PostgreSQL 기록과 공개 입구의 기록과 거부를 검사한다."""

from __future__ import annotations

import copy

import pytest

from opencrab.auth import Principal, create_user
from opencrab.pack.ownership import PackNotFoundError, create_pack
from opencrab.versions import admin_pg, write
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.loader_build import parse_build
from tests._version_entry import ADAPTERS, CHANNELS
from tests._version_env import PACK, VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL, PgVersionEnv, only_sessions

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
        """#882: 공개 쓰기 함수로 쓴다. 판본을 설치한 PostgreSQL에서는 ``pg_write.record``로 간다."""
        return write.record_versions(copy.deepcopy(data), graph=self.graph, docs=self.docs, vec=self.vec,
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


def _public(db, entry, data):
    if entry == 'direct':
        return write.record_versions(data, graph=db.graph, docs=db.docs, vec=db.vec, sql=db.sql,
                                     principal=db.principal, channel='loader')
    return ADAPTERS[entry](db, data)


@pytest.mark.parametrize('entry', ['direct', *ADAPTERS])
def test_public_write_records_on_installed_store(db, entry):
    """#882: 판본을 설치한 PostgreSQL에서는 모든 공개 입구가 판본을 기록한다."""
    out = _public(db, entry, batch(law_item()))
    assert out['seq'] is not None and out['items'][0]['result'] == 'recorded'
    assert db.q('SELECT count(*) FROM versions') == [(1,)]
    assert db.q('SELECT channel FROM record_tx WHERE seq = :s', s=out['seq'])[0][0] == CHANNELS[entry]


@pytest.mark.parametrize('entry', ['direct', *ADAPTERS])
def test_public_write_refuses_without_install(db, entry):
    """판본을 설치하지 않은 PostgreSQL은 공개 입구가 쓰기 없이 거부한다."""
    with only_sessions(set()):
        assert admin_pg.uninstall_apply(db.target)['schema_state'] == 'absent'
    plain = ['packs', 'graph_nodes', 'graph_edges', 'doc_nodes', 'doc_sources', 'doc_source_integrity', 'vecs',
             'ontology_nodes', 'ontology_edges']

    def rows():
        return {t: db.q(f'SELECT to_jsonb(r)::text FROM {t} r ORDER BY 1') for t in plain}  # noqa: S608

    before = rows()
    with pytest.raises(VersionWriteError, match='version_write_unavailable'):
        _public(db, entry, batch(law_item()))
    assert rows() == before
    assert db.state() == 'absent'


def test_public_write_refuses_migration_on_postgresql(db):
    """이관 인자는 단일 SQLite 전용이다(#850 범위)."""
    before = db.snapshot()
    with pytest.raises(VersionWriteError, match='version_write_unavailable'):
        write.record_versions(batch(law_item()), graph=db.graph, docs=db.docs, vec=db.vec, sql=db.sql,
                              principal=db.principal, channel='loader', loader_build=parse_build({'id': 'b', 'built_at': '2026-01-01T00:00:00Z'}),
                              migration=object())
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


def test_causal_content_warning_on_postgres(db):
    from tests.test_issue1091_causal_basis import _concept, _influences

    db.record(batch(_concept("b")))
    data = batch(_concept("a", _influences("b")))
    first = _public(db, "mcp", data)
    again = _public(db, "rest", data)
    assert first["seq"] is not None and again["seq"] is None
    assert first["warnings"] == again["warnings"]
    assert "no valid method and no valid evidence_ids" in first["warnings"][0]


def test_numeric_revision_replay(db):
    """노드와 엣지의 수가 저장된 표기로 돌아와도 같은 개정본이다."""
    with pytest.raises(VersionWriteError, match="content.body must not contain U[+]0000"):
        db.record(batch(law_item(body="a\x00")))
    db.record(batch(law_item("article")))
    item = law_item(edges=[{"relation": "cites", "to_id": "article", "properties": {"v": [-0.0, 1e23]}}])
    item["content"]["properties"]["v"] = [1e300, -0.0]
    assert db.record(batch(item))["items"][0]["result"] == "recorded"
    assert db.record(batch(item))["seq"] is None
    item["content"]["properties"]["v"] = [10**300, 0.0]
    item["content"]["edges"][0]["properties"]["v"] = [0.0, 10**23]
    assert db.record(batch(item))["seq"] is None
