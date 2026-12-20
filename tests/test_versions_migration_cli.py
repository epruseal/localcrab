"""이관 명령의 읽기 전용 계획, 명시적 적용과 마감 경계(#849)."""

import hashlib
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from opencrab import cli
from opencrab.pack import load
from opencrab.versions import admin
from opencrab.versions.errors import VersionWriteError
from tests._version_env import PACK, VersionEnv
from tests.test_versions_migration import apply, build, legacy, plan, source


def test_cli_plan_and_approved_migration(tmp_path, monkeypatch, store):
    world = store
    monkeypatch.setattr(admin, 'bound_store', lambda settings: nullcontext((world.path, None)))
    monkeypatch.setattr(cli, '_versions_principal', lambda: world.principal)
    monkeypatch.setattr(cli, '_versions_write_stores', lambda: SimpleNamespace(
        graph=world.graph, doc=world.docs, vector=world.vec, sql=world.sql))
    path = build(world, legacy(world, text='sensitive-body'))
    args = ['--input', str(path), '--pack', PACK]
    runner = CliRunner()
    before = hashlib.sha256(world.path.read_bytes()).digest()
    preview = runner.invoke(cli.main, ['versions', 'plan', *args])
    assert preview.exit_code == 0, preview.output
    assert 'sensitive-body' not in preview.output
    assert json.loads(preview.stdout)['ok']
    assert hashlib.sha256(world.path.read_bytes()).digest() == before
    approval = tmp_path / 'approval.json'
    approval.write_text(preview.stdout, encoding='utf-8')
    cmd = ['versions', 'migrate', *args, '--plan', str(approval)]
    refused = runner.invoke(cli.main, cmd)
    assert refused.exit_code != 0
    assert world.scalar('SELECT count(*) FROM versions') == 0
    applied = runner.invoke(cli.main, [*cmd, '--apply'])
    assert applied.exit_code == 0, applied.output
    assert 'sensitive-body' not in applied.output and json.loads(applied.stdout)['ok']
    assert world.scalar('SELECT recorded_by FROM record_tx WHERE seq=1') == world.user_id
    resumed = runner.invoke(cli.main, [*cmd, '--apply', '--restart'])
    assert resumed.exit_code == 0, resumed.output
    assert world.scalar('SELECT last_seq FROM record_clock') == 1


def test_real_cli_preflight(tmp_path, monkeypatch):
    from opencrab import config
    from tests._version_env import law_item
    from tests._versions_admin_env import AdminWorld

    world = AdminWorld(tmp_path, monkeypatch)
    monkeypatch.setattr(config, 'get_settings', lambda: world.settings)
    world.create_packs(PACK)
    world.open()
    try:
        world.seed_node('x', props={'title': 'x', 'degree': 0, 'text': 'sensitive-body'})
    finally:
        world.close()
    path = build(SimpleNamespace(d=tmp_path), law_item('x', body='sensitive-body'))
    args = ['--input', str(path), '--pack', PACK]
    runner = CliRunner()
    before = hashlib.sha256(world.db.read_bytes()).digest()
    preview = runner.invoke(cli.main, ['versions', 'plan', *args])
    assert preview.exit_code == 0, preview.output
    assert 'sensitive-body' not in preview.output and json.loads(preview.stdout)['ok']
    assert hashlib.sha256(world.db.read_bytes()).digest() == before
    approval = tmp_path / 'approved.json'
    approval.write_text(preview.stdout, encoding='utf-8')
    installed = runner.invoke(cli.main, ['versions', 'install', '--apply'])
    assert installed.exit_code == 0, installed.output
    applied = runner.invoke(cli.main, ['versions', 'migrate', *args, '--plan', str(approval), '--apply'])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)['ok']
    assert world.scalar('SELECT recorded_by FROM record_tx WHERE seq=1') == world.user_id


@pytest.fixture
def store(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / 'store', monkeypatch)
    try:
        yield e
    finally:
        e.close()


def test_finalize_after_conversion_has_empty_candidates(store, monkeypatch):
    path = build(store, legacy(store))
    approved = plan(store, path)
    seen = []
    original = load.incremental_finalize

    def observe(*args, **kwargs):
        assert store.docs.get_source('x') is None
        assert store.scalar('SELECT count(*) FROM content_sources') == 1
        seen.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(load, 'incremental_finalize', observe)
    assert apply(store, path, approved)['ok']
    assert seen == [True]
    assert store.violations() == {}


def test_finalize_rejects_unapproved_candidate(store, monkeypatch):
    path = build(store, legacy(store))
    approved = plan(store, path)
    original = load.live_pack_state

    def inject(*args, **kwargs):
        if store.scalar('SELECT count(*) FROM versions'):
            source(store, 'late', 'not approved', 'another')
        return original(*args, **kwargs)

    monkeypatch.setattr(load, 'live_pack_state', inject)
    with pytest.raises(VersionWriteError, match='legacy_changed|migration_plan_changed'):
        apply(store, path, approved)
    assert store.docs.get_source('late')['text'] == 'not approved'
    assert store.scalar('SELECT count(*) FROM versions') == 1


def test_finalize_never_runs_on_failed_transition(store, monkeypatch):
    from opencrab.versions import write

    path = build(store, legacy(store))
    approved = plan(store, path)
    original = write.record_versions

    def interleave(*args, **kwargs):
        source(store, 'x', 'changed', 'x')
        return original(*args, **kwargs)

    monkeypatch.setattr(write, 'record_versions', interleave)
    monkeypatch.setattr(load, 'incremental_finalize', lambda *a, **kw: pytest.fail('거부 뒤 마감 실행'))
    with pytest.raises(VersionWriteError, match='legacy_changed'):
        apply(store, path, approved)
    assert store.docs.get_source('x')['text'] == 'changed'
    assert store.scalar('SELECT count(*) FROM versions') == 0
