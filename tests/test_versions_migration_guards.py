"""승인 대조와 전환 중에 놓치기 쉬운 경계(#849)."""

import json

import pytest
from click.testing import CliRunner

from opencrab import cli, config
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import write
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.request import parse_item
from tests._version_env import PACK, VersionEnv, event_item, law_item
from tests.test_versions_migration import apply, build, legacy, node, plan


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = VersionEnv(tmp_path / 'store', monkeypatch)
    try:
        yield store
    finally:
        store.close()


def validate(env):
    env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
    env.shared._uow.requested_pack = PACK


def test_slot_ownership_uses_the_snapshot(env):
    """쓰기 가드는 이관이 이미 읽은 행으로만 소유를 확인한다."""
    from opencrab.versions.legacy import Slots

    empty = Slots(env.conn, env.vec._table, 'x')
    env.seed_node('x')
    saved = Slots(env.conn, env.vec._table, 'x')
    assert list(saved.conflicts('x', PACK)) == []
    assert empty.foreign_node_ids(['x'], 'other', graph=False) == set()
    assert saved.foreign_node_ids(['x', 'y'], 'other', graph=False) == {'x'}


def test_build_advances_without_a_new_revision(env):
    path = build(env, legacy(env))
    apply(env, path, plan(env, path))
    file = path / 'versions.jsonl'
    row = json.loads(file.read_text())
    row['build'] = {'id': 'new', 'built_at': '2026-12-03T00:00:00Z'}
    file.write_text(json.dumps(row) + '\n')
    assert apply(env, path, plan(env, path))['unchanged'] == 1
    assert env.loader_rows()[0][1] == 'new'
    assert env.counts()['last_seq'] == 1
    row['build'] = {'id': 'stale', 'built_at': '2026-12-02T00:00:00Z'}
    file.write_text(json.dumps(row) + '\n')
    with pytest.raises(VersionWriteError, match='version_build_stale'):
        plan(env, path)


def test_preserve_document_types(env):
    path = build(env, legacy(env))
    with shared_write_unit(env.sql):
        validate(env)
        props = env.docs.get_node_doc('resource', 'x')['properties']
        env.docs.upsert_node_doc('concept', 'Concept', 'x', props)
    approved = plan(env, path)
    apply(env, path, approved)
    assert apply(env, path, approved, restart=True)['committed'] == 0
    assert env.scalar("SELECT node_type FROM doc_nodes WHERE node_id='x' AND space='concept'") == 'Concept'


def test_source_fallback_and_anchor(env):
    item = legacy(env)
    env.seed_node('dataset:keep', props={'title': 'old', 'degree': 0})
    with shared_write_unit(env.sql):
        validate(env)
        env.docs.upsert_source('old', 'unchanged', {'source': PACK})
    args = {'chunks': [{'id': 'old', 'text': 'unchanged'}]}
    path = build(env, item, **args)
    approved = plan(env, path)
    assert approved['ok'], approved
    changed = build(env, item, nodes=[node('x'), node('dataset:keep')], **args)
    assert 'preserved_row_changed' in plan(env, changed)['errors']
    omitted = build(env, item)
    assert 'preserved_row_missing' in plan(env, omitted)['errors']
    with pytest.raises(VersionWriteError):
        apply(env, omitted, approved)
    assert env.counts()['last_seq'] == 0
    apply(env, build(env, item, **args), approved)
    assert env.docs.get_source('old')['text'] == 'unchanged'


def test_event_slot_cannot_be_added_as_an_ordinary_node(env):
    item = event_item('event')
    key = parse_item(item, 0).logical_id
    assert not plan(env, build(env, item, nodes=[node(key)]))['ok']
    env.direct({'pack_id': PACK, 'items': [item]})
    path = build(env, legacy(env))
    assert plan(env, path)['ok']


def test_unlinked_ordinary_source_during_embedding(env, monkeypatch):
    path = build(env, legacy(env))
    approved = plan(env, path)
    original = write._embed

    def insert(*a, **kw):
        with shared_write_unit(env.sql):
            validate(env)
            env.docs.upsert_source('late', 'other', {'pack_id': PACK})
        return original(*a, **kw)

    monkeypatch.setattr(write, '_embed', insert)
    with pytest.raises(VersionWriteError, match='legacy_changed'):
        apply(env, path, approved)
    assert env.counts()['last_seq'] == 0
    assert env.docs.get_source('x')['text'] == 'original'
    assert env.docs.get_source('late')['text'] == 'other'


def test_time_errors_preserve_the_other_items(env):
    x = legacy(env)
    bad = legacy(env, 'y')
    bad['source_dates'] = {'promulgated': 'bad'}
    path = build(env, x, bad)
    report = plan(env, path)
    assert not report['ok'] and report['undecidable']['invalid_time_value'] == 1
    assert report['targets'][0]['items'][0]['result'] == 'recorded'
    unknown = {'kind': 'unknown', 'inclusive': False}
    report = plan(env, build(env, law_item('x', body='original', valid_from=unknown, valid_to=unknown), bad))
    assert report['classes']['record_unknown'] == 1
    env.direct({'pack_id': PACK, 'items': [law_item('x', body='different')]})
    report = plan(env, build(env, x, legacy(env, 'z'), nodes=[node('x'), node('z'), node('y')]))
    assert 'version_precondition_required' in report['errors'] and not report['undecidable']


def test_copy_preserved_vector_and_ignore_log_failure(env, monkeypatch):
    from opencrab.pack import load_versions
    item = legacy(env)
    item['content']['chunks'] = ['copy']
    env.seed_node('y', props={'degree': 0, 'title': 'y'})
    with shared_write_unit(env.sql):
        validate(env)
        env.vec.upsert_precomputed(['copy'], [{'pack_id': PACK}], ['y'], [[0.5] * 4])
    path = build(env, item, nodes=[node('x'), node('y')])
    approved = plan(env, path)
    monkeypatch.setattr(env.vec, 'prepare_upsert_vectors', lambda texts: pytest.fail('같은 벡터를 재계산했다'))
    monkeypatch.setattr(load_versions.logger, 'log', lambda *a: (_ for _ in ()).throw(RuntimeError('log')))
    assert apply(env, path, approved)['ok']
    cid = parse_item(item, 0).content_id
    table = env.vec._table
    assert env.scalar(f'SELECT embedding FROM {table} WHERE node_id=?', (cid + '#1',)) == env.scalar(
        f'SELECT embedding FROM {table} WHERE node_id=?', ('y',))


def test_retained_body_and_unverified_dates(env):
    x = legacy(env)
    bad = node('x')
    bad['properties']['text'] = 'original'
    assert 'legacy_text_retained' in plan(env, build(env, x, nodes=[bad]))['errors']
    env.seed_node('plain', props={'degree': 0, 'title': 'plain', 'date': '2026-01-01 02:00'})
    plain = node('plain')
    plain['properties']['date'] = '2026-01-01 02:00'
    x['time']['basis_kind'] = 'law_default_unchecked'
    report = plan(env, build(env, x, nodes=[node('x'), plain]))
    assert report['ok'] and report['undecidable']['unverified_date'] == 1
    assert report['targets'][0]['items'][0]['basis_kind'] == 'law_default_unchecked'


def test_overlap_refuses_the_target_and_preserves_earlier_commit(env):
    x, y = legacy(env), legacy(env, 'y')
    path = build(env, x, y, law_item('y', 'other'))
    approved = plan(env, path)
    with pytest.raises(VersionWriteError, match='version_period_overlap'):
        apply(env, path, approved)
    assert env.counts()['last_seq'] == 1 and env.docs.get_source('x') is None
    assert env.docs.get_source('y')['text'] == 'original'


def test_lock_timeout_reports_contention(env, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from opencrab import locking
    from opencrab.versions import admin

    path = build(env, legacy(env))
    approved = path / 'approved.json'
    approved.write_text(json.dumps(plan(env, path)))
    monkeypatch.setattr(admin, 'bound_store', lambda settings: nullcontext((env.path, None)))
    monkeypatch.setattr(cli, '_versions_principal', lambda: env.principal)
    monkeypatch.setattr(cli, '_versions_write_stores', lambda: SimpleNamespace())
    monkeypatch.setattr(locking, 'write_lock', lambda: (_ for _ in ()).throw(TimeoutError()))
    out = CliRunner().invoke(cli.main, ['versions', 'migrate', '--pack', PACK, '--input', str(path),
                                        '--plan', str(approved), '--apply'])
    assert out.exit_code == 1 and json.loads(out.stdout)['error'] == 'store_in_use'
    assert env.counts()['last_seq'] == 0


def test_unsupported_layout_opens_no_store(env, monkeypatch):
    path = build(env, legacy(env))
    approved = path / 'approved.json'
    approved.write_text(json.dumps(plan(env, path)))
    monkeypatch.setattr(config, 'get_settings', lambda: object())
    monkeypatch.setattr(cli, '_versions_principal', lambda: pytest.fail('지원하지 않는 배치에서 등록부를 열었다'))
    out = CliRunner().invoke(cli.main, ['versions', 'migrate', '--pack', PACK, '--input', str(path),
                                        '--plan', str(approved), '--apply'])
    assert out.exit_code == 2 and json.loads(out.stdout)['error'] == 'unsupported_backend'
