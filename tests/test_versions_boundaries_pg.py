"""#847: 이전 클라이언트와 공개 적재 입구, fork 참조의 PostgreSQL 경계를 검사한다."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.pack import fork, load
from opencrab.versions import admin_pg, pg_delete, pg_schema
from opencrab.versions.errors import VersionWriteError
from tests._version_entry import loader_line, next_build
from tests._version_env import PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_versions_admin import old_tree  # noqa: F401
from tests.test_versions_fork_pg import run
from tests.test_versions_write_pg import db  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


@pytest.mark.parametrize('options', [[], ['--fill-expected'], ['--dry-run']])
def test_cli_load_writes_on_installed_store(db, monkeypatch, tmp_path, options):  # noqa: F811
    """#882: by-pack 적재기 CLI가 판본을 설치한 PostgreSQL에 쓴다. 미리보기는 쓰지 않는다."""
    from opencrab import cli

    path = tmp_path / 'versions.jsonl'
    build = next_build(db)
    line = loader_line(batch(law_item()), build)
    path.write_text(json.dumps(line) + '\n', encoding='utf-8')
    stores = SimpleNamespace(graph=db.graph, vector=db.vec, doc=db.docs, sql=db.sql)
    monkeypatch.setattr(cli, '_versions_write_stores', lambda *, embeds: stores)
    monkeypatch.setattr(cli, '_versions_principal', lambda: db.principal)
    before = db.snapshot()
    result = CliRunner().invoke(cli.main, ['versions', 'load', '--pack', PACK, '--input', str(path), *options])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report['stopped'] is None, report
    if '--dry-run' in options:
        assert db.snapshot() == before
    else:
        assert db.q('SELECT count(*) FROM versions') == [(1,)]
        assert db.q('SELECT build_id FROM version_loader_builds WHERE pack_id = :p', p=PACK) == [(build['id'],)]


_OLD_VECTOR = '''
from pathlib import Path
import os, sys
sys.path.insert(0, sys.argv[1])
from opencrab.stores import pg_vector_store
from sqlalchemy.exc import DBAPIError
assert Path(pg_vector_store.__file__).is_relative_to(Path(sys.argv[1]))
vec = pg_vector_store.PgVectorStore(os.environ['TEST_SCOPED_URL'], lambda texts: [[1.,2.,3.] for _ in texts],
                                   dim=3, collection_name='vecs')
source, pack = sys.argv[2:4]
try:
    for action in ('delete', 'reload'):
        try:
            if action == 'delete':
                vec.delete([source])
            else:
                vec.upsert_texts(['replace'], [{'pack_id': pack}], [source])
        except DBAPIError as exc:
            print(action, exc.orig.diag.message_primary)
        else:
            raise AssertionError(action)
finally:
    vec.close()
'''


def test_old_client_delete_and_same_pack_reload(db, old_tree, tmp_path):  # noqa: F811
    db.record(batch(law_item()))
    source = db.q('SELECT source_id FROM content_sources')[0][0]
    before = db.snapshot()
    result = subprocess.run([sys.executable, '-I', '-c', _OLD_VECTOR, str(old_tree), source, PACK],
                            cwd=tmp_path, env={**os.environ, 'TEST_SCOPED_URL': db.url},
                            capture_output=True, text=True, timeout=30, check=True)
    assert result.stdout.splitlines() == ['delete version_content_immutable', 'reload reserved_id']
    assert db.snapshot() == before


_OLD_FORK = """
from pathlib import Path
import json, os, sys
sys.path.insert(0, sys.argv[1])
import opencrab
assert Path(opencrab.__file__).is_relative_to(Path(sys.argv[1]))
from opencrab.auth import Principal, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.fork import fork_pack
from opencrab.stores.pg_doc_store import PgDocStore
from opencrab.stores.pg_graph_store import PGGraphStore
from opencrab.stores.pg_vector_store import PgVectorStore
from opencrab.stores.sql_store import SQLStore
url, schema, owner, source, target = os.environ['TEST_SCOPED_URL'], *sys.argv[2:6]
made = []
try:
    made.append(SQLStore(url))
    made.append(PGGraphStore(url, schema=schema))
    made.append(PgDocStore(url, schema=schema))
    made.append(PgVectorStore(url, lambda texts: [[0.1, 0.2, 0.3] for _ in texts], dim=3, collection_name='vecs'))
    sql, graph, docs, vec = made
    principal = Principal(user_id=owner, is_local=True, disabled=False)
    with principal_scope(principal):
        try:
            result = fork_pack(sql, graph, docs, vec, None, OntologyBuilder(graph, docs, sql, vec=vec),
                               principal=principal, src_pack_id=source, new_pack_id=target)
        except Exception as exc:
            result = {'raised': type(exc).__name__}
    print(json.dumps({key: result.get(key) for key in ('status', 'error', 'raised')}))
finally:
    for store in reversed(made):
        store.close()
"""


def _old_fork(env, tree, tmp_path, target):
    result = subprocess.run([sys.executable, '-I', '-c', _OLD_FORK, str(tree), env.schema, env.user_id, PACK, target],
                            cwd=tmp_path, env={**os.environ, 'TEST_SCOPED_URL': env.url},
                            capture_output=True, text=True, timeout=120, check=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize('versioned', [True, False])
def test_old_fork_after_install_writes_no_copy(db, old_tree, tmp_path, versioned):  # noqa: F811
    """판본을 모르는 옛 fork는 설치 뒤 판본 사본과 그래프 사본을 쓰지 못한다(#811 9절, 탐침 G7).

    일반 팩 fork의 수용은 새 코드가 맡는다(test_plain_public_fork_after_install).
    """
    if versioned:
        db.record(batch(law_item()))
    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK, 'title': 'plain', 'owner_id': db.user_id}, 'resource')
    before = {table: rows for table, rows in db.snapshot().items() if table != 'packs'}
    outcome = _old_fork(db, old_tree, tmp_path, 'oldcopy')
    assert outcome['status'] != 'ok', outcome
    after = {table: rows for table, rows in db.snapshot().items() if table != 'packs'}
    assert after == before
    assert db.q("SELECT status FROM packs WHERE pack_id=:p", p=PACK) == [('ready',)]


def test_plain_public_fork_after_install(db):  # noqa: F811
    db.graph.upsert_node('Document', 'plain', {'pack_id': PACK, 'title': 'plain', 'owner_id': db.user_id}, 'resource')
    result = run(db, fork.fork_pack)
    assert result['status'] == 'ok', result
    assert db.q("SELECT status FROM packs WHERE pack_id='copy'") == [('ready',)]
    assert db.q("SELECT 1 FROM graph_nodes WHERE properties->>'pack_id'='copy' AND node_type='Document'") == [(1,)]
    assert db.q('SELECT last_seq FROM record_clock') == [(0,)]


@pytest.mark.parametrize('past', [False, True])
def test_revision_links_and_evidence(db, past):  # noqa: F811
    a = db.record(batch(law_item('law:A', body='original')))
    source = a['items'][0]['content_id']
    db.record(batch(law_item('law:B', edges=[{'relation': 'cites', 'to_id': source}],
                             evidence=[{'purpose': 'basis', 'source_id': source, 'offset_bytes': 0,
                                        'length_bytes': 3}])))
    if past:
        db.record(batch(law_item('law:A', body='corrected', expected={
            'epoch': a['epoch'], 'recorded_from_seq': a['seq']})))
        before = db.snapshot()
        assert run(db, fork.fork_pack)['error'] == 'version_fork_unresolved_reference'
        assert db.snapshot() == before
        return
    result = run(db, fork.fork_pack)
    assert result['status'] == 'ok', result
    pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, PACK)
    assert db.q('SELECT e.to_id=s.source_id, e.to_id<>:old FROM graph_edges e '
                'JOIN version_states v ON v.content_id=e.from_id JOIN state_evidence s '
                "ON v.version_id=s.version_id WHERE e.relation='cites'", old=source) == [(True, True)]
    assert admin_pg.verify(db.target)['ok']


def test_missing_vector_guard_blocks_all_mutation(db):  # noqa: F811
    name = pg_schema.vector_triggers('vecs')[0].name
    db.q(f'DROP TRIGGER {name} ON vecs')
    before = db.snapshot()
    with pytest.raises(VersionWriteError, match='version_write_unavailable'):
        db.record(batch(law_item()))
    with principal_scope(db.principal), pytest.raises(VersionWriteError, match='version_write_unavailable'):
        load.delete_pack(PACK, db.graph, db.docs, db.vec, sql=db.sql)
    assert db.snapshot() == before


@pytest.mark.parametrize('conflict', ['build', 'overlap'])
def test_writer_rechecks_committed_state(db, monkeypatch, conflict):  # noqa: F811
    """두 번째 쓰기가 임베딩을 준비하는 동안 첫 쓰기가 확정한 상태를 다시 검사한다."""
    from opencrab.versions.loader_build import parse_build

    older = parse_build({'id': 'earlier', 'built_at': '2026-02-01T00:00:00Z'})
    newer = parse_build({'id': 'later', 'built_at': '2026-02-02T00:00:00Z'})
    prepare = db.vec.prepare_upsert_vectors
    committed = []

    def concurrent(texts):
        monkeypatch.setattr(db.vec, 'prepare_upsert_vectors', prepare)
        db.record(batch(law_item('winner')), loader_build=newer)
        committed.append(db.snapshot())
        return prepare(texts)

    monkeypatch.setattr(db.vec, 'prepare_upsert_vectors', concurrent)
    error = 'version_build_stale' if conflict == 'build' else 'version_period_overlap'
    with pytest.raises(VersionWriteError, match=error):
        db.record(batch(law_item('winner', version_key='overlap')), loader_build=older if conflict == 'build' else None)
    assert committed == [db.snapshot()]
    assert db.q('SELECT last_seq FROM record_clock') == [(1,)]
    assert db.q('SELECT build_id FROM version_loader_builds') == [('later',)]


def test_no_journal_resume_and_no_partial_deletion(db):  # noqa: F811
    from opencrab.pack import delete_journal

    db.record(batch(law_item()))
    before = db.snapshot()
    with principal_scope(db.principal), pytest.raises(delete_journal.DeletePackJournalConflict):
        load.delete_pack(PACK, db.graph, db.docs, db.vec, sql=db.sql, resume=True)
    assert db.snapshot() == before
