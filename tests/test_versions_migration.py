"""#811 V2. 단일 SQLite의 합성 빌드로 계획과 전환을 검사한다."""

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import migration
from opencrab.versions.errors import VersionWriteError
from tests._version_env import OTHER, PACK, VersionEnv, law_item


@pytest.fixture
def env(tmp_path, monkeypatch):
    from tests._version_read_env import ReadEnv
    e = ReadEnv(tmp_path / 'store', monkeypatch)
    try:
        yield e
    finally:
        e.close()


def node(key):
    return {'id': key, 'space': 'resource', 'node_type': 'Document', 'properties': {'name': key, 'title': key}}


def build(env, *items, nodes=None, chunks=(), edges=()):
    path = env.d / 'build'
    path.mkdir(exist_ok=True)
    if nodes is None:
        nodes = [node(key) for key in dict.fromkeys(i['target']['logical_id'] for i in items)]
    lines = [{'build': {'id': 'test', 'built_at': '2026-12-01T00:00:00Z'}, 'items': [it]} for it in items]
    for name, rows in [('versions', lines), ('nodes', nodes), ('edges', edges), ('chunks', chunks)]:
        (path / f'{name}.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return path


def legacy(e, key='x', text='original', *, source=True, vector=True):
    e.seed_node(key, props={'text': text, 'title': key, 'degree': 0})
    with shared_write_unit(e.sql):
        e.shared.validate_pack_writes({PACK: e.shared.pack_incarnation(PACK)})
        e.shared._uow.requested_pack = PACK
        meta = {'pack_id': PACK, 'node_id': key}
        if source:
            e.docs.upsert_source(key, text, meta)
        if vector:
            e.vec.upsert_precomputed([text], [meta], [key], [[0.1, 0.2, 0.3, 0.4]])
    return law_item(key, body=text)


def source(e, key, text, owner):
    with shared_write_unit(e.sql):
        e.shared.validate_pack_writes({PACK: e.shared.pack_incarnation(PACK)})
        e.shared._uow.requested_pack = PACK
        e.docs.upsert_source(key, text, {'node_id': owner, 'pack_id': PACK})


def plan(e, path):
    return migration.plan_file(e.path, PACK, path)


def apply(e, path, approved, **kwargs):
    with principal_scope(e.principal):
        return migration.apply_plan(PACK, path, approved, graph=e.graph, docs=e.docs, vec=e.vec, sql=e.sql, **kwargs)


def test_it01_preinstall_plan(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / 'store', monkeypatch, install=False)
    try:
        path = build(e, legacy(e))
        before = e.counts()
        report = plan(e, path)
        assert report['ok'] and report['delete_sources'] == 1 and report['finalize'] == []
        assert report['targets'][0]['items'][0]['expected'] == 'absent'
        assert 'original' not in json.dumps(report)
        assert before == e.counts()
        e.install()
        apply(e, path, report)
        assert e.counts()['last_seq'] == 1
    finally:
        e.close()


def test_preinstall_nonempty_clock(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / 'store', monkeypatch, install=False)
    try:
        path = build(e, legacy(e))
        approved = plan(e, path)
        e.install()
        e.direct({'pack_id': OTHER, 'items': [law_item('unrelated')]})
        before = e.counts()
        with pytest.raises(VersionWriteError, match='migration_plan_changed'):
            apply(e, path, approved)
        assert before == e.counts()
    finally:
        e.close()


@pytest.mark.parametrize('restart', [False, True])
def test_it24_new_chunk_over_preserved_vector(env, restart):
    item = legacy(env)
    env.seed_node('y', props={'degree': 0, 'title': 'y'})
    with shared_write_unit(env.sql) as conn:
        conn.execute(env.vec._insert_sql(), env.vec._insert_params('y', 'original', {'pack_id': PACK}, [0.5] * 4))
    path = build(env, item, nodes=[node('x'), node('y')])
    approved = plan(env, path)
    assert approved['ok'], approved
    before = env.counts(), env.vec.get_by_id('y')
    path = build(env, item, nodes=[node('x'), node('y')], chunks=[{'id': 'y', 'text': 'new'}])
    refused = plan(env, path)
    assert not refused['ok'] and 'ordinary_addition' in refused['errors']
    with pytest.raises(VersionWriteError):
        apply(env, path, approved, restart=restart)
    assert before == (env.counts(), env.vec.get_by_id('y'))


def test_it09_it10_atomic_switch(env):
    path = build(env, legacy(env))
    approved = plan(env, path)
    assert approved['ok'], approved
    assert apply(env, path, approved)['ok']
    assert env.docs.get_source('x') is None and env.vec.get_by_id('x') is None
    assert 'text' not in env.graph.get_node('Document', 'x')
    assert 'text' not in env.docs.get_node_doc('resource', 'x')['properties']
    assert env.scalar('SELECT count(*) FROM content_sources') == 1
    assert env.violations() == {}
    before = env.counts()
    assert apply(env, path, approved, restart=True)['ok']
    assert env.counts() == before


@pytest.mark.parametrize('case,reason', [('props', 'legacy_text_not_preserved'), ('reused', 'legacy_id_reused'),
                                        ('chunk', 'legacy_text_not_preserved'), ('shared', 'legacy_row_shared'),
                                        ('unknown', 'legacy_owner_unknown'), ('foreign', 'legacy_owner_mismatch')])
def test_it11_it23_it26_refusal(env, case, reason):
    item = legacy(env, source=case != 'props', vector=False)
    if case == 'props':
        item['content']['body'] = 'different'
    if case in ('chunk', 'shared'):
        source(env, 'y', 'different', 'x' if case == 'chunk' else 'y')
    if case in ('shared', 'foreign', 'unknown'):
        meta = {'node_id': 'x'}
        if case != 'unknown':
            meta['pack_id'] = OTHER if case == 'foreign' else PACK
        params = env.vec._insert_params('y' if case == 'shared' else 'x', 'original', meta, [1.0] * 4)
        with shared_write_unit(env.sql) as conn:
            conn.execute(env.vec._insert_sql(), params)
        assert env.vec.get_by_id(params[0]) is not None
    path = build(env, item, chunks=[{'id': 'x', 'text': 'replacement'}] if case == 'reused' else [])
    before = env.counts()
    report = plan(env, path)
    assert not report['ok'] and reason in report['errors'], report
    with pytest.raises(VersionWriteError):
        apply(env, path, report)
    assert before == env.counts()


@pytest.mark.parametrize('changed', [True, False])
def test_it12_existing(env, changed):
    item = legacy(env)
    first = law_item('x', body='other' if changed else 'original')
    env.direct({'pack_id': PACK, 'items': [first]})
    path = build(env, item)
    report = plan(env, path)
    if changed:
        assert 'version_precondition_required' in report['errors']
        item['expected'] = report['targets'][0]['items'][0]['expected']
        path = build(env, item)
        report = plan(env, path)
    assert report['ok'] and report['targets'][0]['items'][0]['result'] == ('corrected' if changed else 'unchanged')
    apply(env, path, report)
    assert env.counts()['last_seq'] == 1 + int(changed)
    assert env.docs.get_source('x') is None


def test_it13_failure_restart(env, monkeypatch):
    from opencrab.versions import write
    path = build(env, legacy(env), legacy(env, 'y'))
    report = plan(env, path)

    def fail_second(conn):
        if conn.execute('SELECT last_seq FROM record_clock').fetchone()[0] == 2:
            raise RuntimeError('injected')

    with monkeypatch.context() as patch:
        patch.setattr(write, '_before_commit_hook', fail_second)
        with pytest.raises(RuntimeError, match='injected'):
            apply(env, path, report)
    assert env.docs.get_source('y')['text'] == 'original'
    assert env.docs.get_source('x') is None
    assert env.counts()['last_seq'] == 1
    apply(env, path, report, restart=True)
    assert env.counts()['last_seq'] == 2
    assert env.violations() == {}


@pytest.mark.parametrize('added', [True, False])
def test_it25_changed_after_start(env, monkeypatch, added):
    from opencrab.versions import write
    path = build(env, legacy(env))
    report = plan(env, path)
    original = write.record_versions

    def interleave(*args, **kwargs):
        source(env, 'new' if added else 'x', 'late', 'x')
        return original(*args, **kwargs)

    monkeypatch.setattr(write, 'record_versions', interleave)
    with pytest.raises(VersionWriteError) as exc:
        apply(env, path, report)
    assert exc.value.error == 'legacy_changed'
    assert env.docs.get_source('new' if added else 'x')['text'] == 'late'
    assert env.counts()['last_seq'] == 0


def test_event_and_rollback_after_delete(env, monkeypatch):
    from tests._version_env import event_item

    path = build(env, legacy(env), event_item('entry'), nodes=[node('x')])
    approved = plan(env, path)
    assert approved['ok'], approved
    before = env.counts()
    original = env.docs.write_version_node_doc

    def fail(space, kind, key, props):
        original(space, kind, key, props)
        if key == 'x':
            raise RuntimeError('index failure')

    with monkeypatch.context() as patch:
        patch.setattr(env.docs, 'write_version_node_doc', fail)
        with pytest.raises(RuntimeError, match='index failure'):
            apply(env, path, approved)
    assert env.counts() == before
    assert env.docs.get_source('x')['text'] == 'original'
    assert env.vec.get_by_id('x') is not None
    apply(env, path, approved)
    assert env.counts()['last_seq'] == 2
    assert env.violations() == {}


def test_it21_private_owner(env):
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import PackNotFoundError, set_visibility

    other = Principal(user_id=create_user(env.sql, 'other'), is_local=False, disabled=False)
    set_visibility(env.sql, env.principal, PACK, 'private')
    path = build(env, legacy(env))
    approved = plan(env, path)
    before = env.counts()
    with principal_scope(other), pytest.raises(PackNotFoundError):
        migration.apply_plan(PACK, path, approved, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql)
    assert before == env.counts()
    apply(env, path, approved)
    assert env.call(principal=other, mode='as_of', logical_ids=['x'])['items'][0]['status'] == 'not_found'
    assert env.call(mode='as_of', logical_ids=['x'])['items'][0]['status'] == 'selected'


def test_it24_preserve_every_row(env):
    item = legacy(env)
    env.seed_node('y', props={'degree': 0, 'title': 'y'})
    chunk = {'id': 'z', 'text': 'untouched', 'metadata': {'node_id': 'y'}}
    edge = {'from_id': 'y', 'relation': 'related_to', 'to_id': 'x', 'properties': {'rank': 1}}
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.docs.upsert_node_doc('concept', 'Document', 'y', {'pack_id': PACK, 'note': 'another space'})
        env.docs.upsert_source('z', 'untouched', {'pack_id': PACK, 'source': PACK, 'node_id': 'y'})
        env.graph.upsert_edge('Document', 'y', 'related_to', 'Document', 'x',
                              {'pack_id': PACK, 'source_label': 'related_to', 'rank': 1})

    def snapshot():
        return [list(map(tuple, env.conn.execute(sql))) for sql in (
            "SELECT rowid,* FROM doc_nodes WHERE node_id='y' ORDER BY rowid",
            "SELECT rowid,* FROM doc_sources WHERE source_id='z'",
            "SELECT rowid,* FROM graph_edges WHERE from_id='y'",
            "SELECT rowid,* FROM graph_nodes WHERE node_id='y'")]

    before = snapshot()
    args = {'nodes': [node('x'), node('y')], 'chunks': [chunk], 'edges': [edge]}
    assert plan(env, build(env, item, **{**args, 'nodes': [node('x'), {**node('y'), 'degree': 0}]}))['ok']
    path = build(env, item, **args)
    approved = plan(env, path)
    assert approved['ok'], approved
    for change, error in [({'chunks': []}, 'preserved_row_missing'),
                          ({'chunks': [{**chunk, 'text': 'changed'}]}, 'preserved_row_changed'),
                          ({'edges': []}, 'preserved_edge_missing'),
                          ({'edges': [{**edge, 'properties': {'rank': 2}}]}, 'preserved_edge_changed'),
                          ({'nodes': [node('x')], 'edges': []}, 'preserved_row_missing'),
                          ({'nodes': [node('x'), {**node('y'), 'degree': 8}]}, 'preserved_row_changed')]:
        path = build(env, item, **{**args, **change})
        assert error in plan(env, path)['errors']
        for restart in (False, True):
            with pytest.raises(VersionWriteError):
                apply(env, path, approved, restart=restart)
        assert before == snapshot() and env.counts()['last_seq'] == 0
    path = build(env, item, **args)
    apply(env, path, approved)
    assert before == snapshot() and env.vec.get_by_id('z') is None


def test_evidence_reversed_and_cycle(env):
    from opencrab.versions.request import parse_item

    x, y = legacy(env), legacy(env, 'y')
    x['evidence'] = [{'purpose': 'basis', 'source_id': parse_item(y, 0).content_id}]
    y['evidence'] = [{'purpose': 'basis', 'source_id': parse_item(x, 0).content_id}]
    with pytest.raises(VersionWriteError, match='migration_dependency_cycle'):
        plan(env, build(env, x, y))
    del y['evidence']
    path = build(env, x, y)
    approved = plan(env, path)
    assert approved['ok']
    apply(env, path, approved)
    assert [r[0] for r in env.conn.execute('SELECT logical_id FROM logical_targets ORDER BY first_recorded_seq')] == ['y', 'x']
    assert env.violations() == {}


def test_it23_foreign_reference_and_untagged_vector(env):
    item = legacy(env)
    item['content']['chunks'] = ['part']
    source(env, 'part', 'part', 'x')
    with shared_write_unit(env.sql) as conn:
        for key, meta in [('part', {'pack_id': PACK}), ('foreign', {'pack_id': OTHER, 'node_id': 'x'})]:
            conn.execute(env.vec._insert_sql(), env.vec._insert_params(key, 'part', meta, [0.5] * 4))
    path = build(env, item)
    approved = plan(env, path)
    assert approved['targets'][0]['delete']['vectors'] == 2
    apply(env, path, approved)
    assert env.vec.get_by_id('part') is None
    assert env.vec.get_by_id('foreign')['metadata']['pack_id'] == OTHER
    assert env.scalar('SELECT count(*) FROM content_sources') == 2
    assert env.violations() == {}


def test_it02_it03_it04_it07(env):
    from tests._version_read_cases import epoch, seq_iso
    from tests.test_versions_read import picked, status

    for key in ('art3', 'art5'):
        legacy(env, key)
    explicit = {'time_extra': {'basis_kind': 'article_explicit'}, 'source_dates': {'promulgated': '2026-05-15'}}
    items = [law_item('art3', 'a3', body='original', valid_to='2026-07-01', **explicit),
             law_item('art3', 'b3', valid_from='2026-07-01', **explicit),
             law_item('art5', 'a5', body='original', valid_to='2027-01-01', **explicit)]
    path = build(env, *items)
    approved = plan(env, path)
    apply(env, path, approved)
    assert env.counts()['last_seq'] == 2

    def read(date, **args):
        return env.call(mode='as_of', valid_at=date, **args)

    before = read('2026-06-01', known_at='2020-01-01T00:00:00Z', logical_ids=['art3'])
    assert status(before, 'art3', None) == 'not_recorded'
    assert picked(read('2026-06-01'), 'art3') == ['2026-01-01']
    assert picked(read('2026-06-30T23:59:59.999999+09:00'), 'art3') == ['2026-01-01']
    assert picked(read('2026-07-01'), 'art3') == ['2026-07-01']
    assert picked(read('2026-08-01'), 'art3') == ['2026-07-01']
    assert picked(read('2026-08-01'), 'art5') == ['2026-01-01']
    items[1]['time']['valid_from']['value'] = '2026-08-01'
    items[1]['expected'] = {'epoch': epoch(env), 'recorded_from_seq': 1}
    path = build(env, *items)
    apply(env, path, plan(env, path))
    assert picked(read('2026-07-15', known_at=seq_iso(env, 2)), 'art3') == ['2026-07-01']
    assert picked(read('2026-07-15', known_at=seq_iso(env, 3)), 'art3') == []
    assert env.violations() == {}


def test_it05_it06_it08_it09(tmp_path, monkeypatch):
    from opencrab.mcp import tools
    from tests._version_read_cases import never_item
    from tests._version_search_env import SearchEnv
    from tests.test_versioned_search_response import revisions, versions_tool
    from tests.test_versions_read import cands, status, units

    e = SearchEnv(tmp_path / 'store', monkeypatch)
    try:
        for key in ('never', 'future', 'conflict', 'same', 'unknown', 'partial'):
            legacy(e, key)
        e.seed_node('plain', props={'degree': 0, 'title': 'plain'})
        unknown = {'kind': 'unknown'}
        items = [never_item('never', 'end', decided='2025-01-01', body='original'),
                 law_item('future', body='original', valid_from='2031-01-01'),
                 law_item('unknown', body='original', valid_from=unknown, valid_to=unknown),
                 law_item('partial', body='original', valid_from=unknown, valid_to='2026-07-01')]
        for key in ('conflict', 'same'):
            items.extend([law_item(key, 'one', body='original', source_key='src-X'),
                          law_item(key, 'two', body='original' if key == 'same' else 'different', source_key='src-Y')])
        path = build(e, *items, nodes=[node(k) for k in ('never', 'future', 'conflict', 'same', 'unknown', 'partial', 'plain')])
        approved = plan(e, path)
        assert approved['classes'] == {'record_unknown': 2, 'record_with_evidence': 6, 'not_migrated': 1}
        apply(e, path, approved)
        response = versions_tool(e, mode='as_of', valid_at='2026-02-01')
        assert status(response, 'future') == 'not_yet_effective'
        assert status(versions_tool(e, mode='as_of', valid_at='2031-01-01'), 'future') == 'selected'
        assert status(response, 'never') == 'ended'
        assert units(response)[('never', 'KR')]['ended']['end_kinds'] == ['never_effective']
        ev = next(r for r in response['items'] if r['row'] == 'evidence' and r['purpose'] == 'end')
        with principal_scope(e.principal):
            result = tools.dispatch_tool('ontology_get_source_range', {'source_locator': ev['source_locator'],
                                                                       'offset_bytes': 0, 'length_bytes': 8})
        assert 'error' not in result and 'original' in str(result)
        assert status(response, 'conflict') == 'conflict'
        assert sorted(c['source_key'] for c in cands(response, 'conflict')) == ['src-X', 'src-Y']
        assert status(versions_tool(e, mode='as_of', valid_at='2026-02-01', source_keys=['src-X']), 'conflict') == 'selected'
        assert status(response, 'same') == 'selected' and len(cands(response, 'same')) == 2
        assert status(response, 'unknown') == status(response, 'partial') == 'indeterminate'
        assert not cands(versions_tool(e, mode='as_of', valid_at='2026-08-01'), 'partial')
        assert versions_tool(e, mode='as_of', logical_ids=['plain'])['items'][0]['status'] == 'not_applicable'
        hits = e.query('original', valid_at='2026-02-01', limit=30)
        found = revisions(hits)
        assert found and approved['targets'][0]['items'][0]['content_id'] not in found
        assert not any(r.get('node_id') in ('never', 'future', 'conflict', 'same') for r in hits['results'])
        assert e.violations() == {}
    finally:
        e.close()


def test_a_property_that_repeats_the_place_of_the_node_changes_nothing(env):
    """#1213: 파일이 노드의 id나 공간을 속성에도 적은 팩의 계획이 적지 않은 팩의 계획과 같다."""
    def repeats(key):
        return {**node(key), 'properties': {**node(key)['properties'], 'id': key, 'space': 'resource'}}

    def comparable(report):
        targets = [{k: v for k, v in target.items() if k != 'legacy_digest'} for target in report['targets']]
        preserved = {k: v for k, v in report['preserved'].items() if k != 'digest'}
        return {**report, 'input': None, 'targets': targets, 'preserved': preserved}

    def seed(own=lambda key: {}):
        env.seed_node('x', props={'text': 'original', 'title': 'x', 'degree': 0, **own('x')})
        env.seed_node('y', props={'title': 'y', **own('y')})

    item = legacy(env)
    plain = {'nodes': [node('x'), node('y')]}
    seed()
    expected = plan(env, build(env, item, **plain))
    assert expected['ok'], expected
    both = {'nodes': [repeats('x'), repeats('y')]}
    # 노드 문서에는 적재한 파일이 적은 그대로 있다.
    for own in (lambda key: {}, lambda key: {'id': key, 'space': 'resource'}):
        seed(own)
        for rows in (plain, both):
            assert comparable(plan(env, build(env, item, **rows))) == comparable(expected)
    for index, name in ((0, 'title'), (1, 'title'), (0, 'id'), (1, 'id')):
        rows = [repeats('x'), repeats('y')]
        rows[index]['properties'][name] = 'changed'
        assert 'preserved_row_changed' in plan(env, build(env, item, nodes=rows))['errors']
    # 다른 공간의 문서는 그 문서의 공간과 견준다.
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        props = env.docs.get_node_doc('resource', 'x')['properties']
        env.docs.upsert_node_doc('concept', 'Document', 'x', {**props, 'space': 'concept'})
    path = build(env, item, **both)
    approved = plan(env, path)
    apply(env, path, approved)
    assert apply(env, path, approved, restart=True)['committed'] == 0
    stored = env.graph.get_node('Document', 'x')
    assert (stored['id'], stored['space'], stored['title']) == ('x', 'resource', 'x') and 'text' not in stored
    assert env.docs.get_node_doc('resource', 'x')['properties'].keys() == {
        'name', 'title', 'degree', 'pack_id', 'owner_id'}
