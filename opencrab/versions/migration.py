"""판본 이관 계획, 승인 대조와 대상별 전환(#811 7절)."""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from time import monotonic

from opencrab.pack import load, write_gate
from opencrab.pack.live_data import require_live_data
from opencrab.pack.load_versions import _elapsed_ms, _event
from opencrab.versions import admin, legacy, loader_build, schema, write
from opencrab.versions.errors import VersionOwnedRowError, VersionWriteError
from opencrab.versions.legacy import canonical, digest
from opencrab.versions.migration_build import Build, source_snapshot

_ACCEPT = {'recorded', 'corrected', 'unchanged'}


def _prepare(conn, build):
    state = schema.schema_state(conn)
    if state == schema.VersionSchemaState.ABSENT:
        # 설치 전 계획만 사용한다. 읽기 전용 파일을 바꾸지 않고 빈 판본 표를 연결 안에 둔다.
        if admin.reserved_counts(conn, owned=False)['row_ids_total']:
            raise VersionWriteError('reserved_id')
        for ddl in schema.TABLE_DDL:
            if ddl.startswith('CREATE TABLE '):
                conn.execute(ddl.replace('CREATE TABLE ', 'CREATE TEMP TABLE ', 1))
        conn.execute("INSERT INTO temp.record_clock VALUES(1,'',0,0)")
    elif state == schema.VersionSchemaState.INSTALLED:
        loader_build.check(conn, build.pack, build.build)
    else:
        raise VersionWriteError('version_write_unavailable')
    row = conn.execute("SELECT incarnation,owner_id FROM packs WHERE pack_id=? AND status='ready'", (build.pack,)).fetchone()
    if not row or not row[0]:
        raise VersionWriteError('pack_not_found')
    return digest(list(row))


def _classification(item):
    if any(isinstance(value, dict) and value.get('kind') == 'unknown'
           for value in (item.time.get(k) for k in ('event_at', 'valid_from', 'valid_to'))):
        return 'record_unknown'
    return 'record_with_evidence'


def _preview(conn, build, principal):
    # 전체 묶음으로 조회해야 뒤 줄의 근거와 내용 엣지도 저장 전부터 해석할 수 있다.
    result = write._dry_run(conn, build.parsed, principal)
    for entry, item in zip(result['items'], build.parsed.items, strict=True):
        entry.pop('detail', None)
        if item.index in build.time_errors:
            entry['result'] = build.time_errors[item.index]
        code = entry['result']
        if code.startswith(('time_', 'invalid_time_', 'invalid_period_', 'end_', 'inclusive_end_')):
            entry['classification'] = 'not_migrated'
            entry['time_error'] = code
        else:
            entry['classification'] = _classification(item)
        if item.time.get('basis_kind') == 'law_default_unchecked':
            entry['basis_kind'] = 'law_default_unchecked'
        state = entry.get('state', {})
        if state.get('kind') == 'absent':
            entry['expected'] = 'absent'
        elif 'epoch' in state:
            entry['expected'] = {k: v for k, v in state.items() if k not in ('kind', 'state_digest')}
    return result


def _texts(items):
    return {text for it in items for text in it.content.texts()}


def _total(targets):
    """대상마다 센 없어질 속성의 합계. 앞 판의 코드가 만든 계획에는 이 키가 없다."""
    total = Counter()
    for target in targets:
        total.update(target.get('attributes_lost'))
    return dict(sorted(total.items()))


def _inspect(conn, table, build, key):
    item = build.groups[key][0]
    wanted = build.nodes.get(key)
    if not wanted and item.event:
        wanted = (item.space, item.node_type, {**(item.target_properties or {}), 'pack_id': build.pack})
    old = legacy.inspect(conn, table, build.pack, key, wanted, build.chunks)
    if old.nodes and any(old.keep.get(k) for k in ('text', 'body', 'content')):
        old.errors.add('legacy_text_retained')
    if not old.nodes:
        if key in build.nodes:
            old.errors.add('ordinary_addition')
        if not item.event:
            old.errors.add('logical_target_mismatch')
        else:
            owner = conn.execute('SELECT owner_id FROM packs WHERE pack_id=?', (build.pack,)).fetchone()[0]
            old.keep = {**(item.target_properties or {}), 'pack_id': build.pack, 'owner_id': owner}
            old.created = (item.space, item.node_type)
    return old


def _plan(conn, build, principal=None):
    store = _prepare(conn, build)
    table = admin._primary_vec_table(conn, None)
    if not table or not table.isidentifier():
        raise VersionWriteError('version_write_unavailable')
    if principal is None:
        from opencrab.auth import Principal
        owner = conn.execute('SELECT owner_id FROM packs WHERE pack_id=?', (build.pack,)).fetchone()[0]
        principal = Principal(user_id=owner, is_local=True, disabled=False)
    preview = _preview(conn, build, principal)
    errors, targets, legacy_rows = [], [], []
    classes = Counter()
    for key in build.order:
        items = build.groups[key]
        old = _inspect(conn, table, build, key)
        legacy_rows.append(old)
        entries = [preview['items'][it.index] for it in items]
        classes.update(e['classification'] for e in entries)
        refused = [e['result'] for e in entries if e['result'] not in _ACCEPT]
        lost = old.lost(set() if refused else _texts(items))
        if lost:
            old.errors.add('legacy_text_not_preserved')
        reasons = sorted(old.errors) + refused
        errors.extend(reasons)
        targets.append({'items': entries, 'legacy_digest': old.fingerprint, 'delete': old.counts,
                        'retained': old.retained,
                        'not_preserved': lost, 'attributes_lost': old.attributes_lost([it.content for it in items]),
                        'errors': reasons, 'target': digest(key)})
    preserved = build.check_preserved(conn, table, legacy_rows)
    classes['not_migrated'] += preserved['not_migrated']
    errors.extend(preserved['errors'])
    undecidable = Counter(e['time_error'] for e in preview['items'] if 'time_error' in e)
    # 일반 행의 날짜는 시간 축으로 추정하지 않는다. 검토할 키 수만 보고한다.
    dates = {'date', 'timestamp', 'started_at', 'ended_at', 'promulgated', 'effective_date'}
    fields = [props for key, (_, _, props) in build.nodes.items() if key not in build.groups]
    fields.extend(row.get('metadata') or {} for row in build.chunks.values())
    count = sum(len(dates.intersection(props)) for props in fields)
    if count:
        undecidable['unverified_date'] = count
    return {'ok': not errors, 'input': build.fingerprint, 'store': store, 'epoch': preview['epoch'] or None,
            'clock': write._clock(conn)[1],
            'targets': targets, 'classes': dict(classes), 'preserved': preserved, 'finalize': preserved['missing'],
            'delete_sources': sum(len(r.sources) for r in legacy_rows), 'attributes_lost': _total(targets),
            'errors': sorted(set(errors)),
            'undecidable': dict(undecidable)}


def plan_file(path, pack, folder):
    build = Build(pack, folder)
    with closing(admin.connect_read(path, immutable=False)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        admin._require_layout(conn)
        return _plan(conn, build)


def _completed(before, now):
    if (any(now['delete'].values()) or now['errors'] or now['target'] != before['target']
            or before['retained'] != now['retained']):
        return False
    pairs = zip(before['items'], now['items'], strict=True)
    return all(b['result'] == 'unchanged' and a['version_id'] == b['version_id'] and
               a['content_id'] == b['content_id'] and (a['result'] != 'unchanged' or a == b) for a, b in pairs)


def _compare(approved, actual, restart):
    if not actual['ok'] or not approved.get('ok'):
        raise VersionWriteError('migration_refused')
    check = dict(actual)
    if approved.get('epoch') is None:
        check['epoch'] = None
    done = set()
    if restart:
        previous = approved['targets']
        if len(previous) != len(actual['targets']):
            raise VersionWriteError('migration_plan_changed')
        for index, (a, b) in enumerate(zip(previous, actual['targets'], strict=True)):
            if index == len(done) and _completed(a, b):
                done.add(index)
            elif a != b:
                raise VersionWriteError('migration_plan_changed')
        seq = approved['clock']
        for i in sorted(done):
            changed = [row['result'] != 'unchanged' for row in previous[i]['items']]
            seq += int(any(changed))
            for row, new in zip(actual['targets'][i]['items'], changed, strict=True):
                if new and row['state']['recorded_from_seq'] != seq:
                    raise VersionWriteError('migration_plan_changed')
        if seq != actual['clock']:
            raise VersionWriteError('migration_plan_changed')
        check['clock'] = approved['clock']
        check['targets'] = previous
        check['delete_sources'] = sum(t['delete']['sources'] for t in previous)
        check['attributes_lost'] = _total(previous)
    if canonical(check) != canonical(approved):
        raise VersionWriteError('migration_plan_changed')
    return done


@dataclass
class Transition:
    """지정한 묶음의 쓰기 트랜잭션 안에서 승인과 옛 본문을 다시 확인한다."""

    build: Build
    key: str
    approved: dict
    table: str
    store: str
    epoch: str
    clock: int
    sources: dict

    def check(self, conn, batch, principal):
        if (batch.pack_id != self.build.pack or _prepare(conn, self.build) != self.store
                or write._clock(conn)[:2] != (self.epoch, self.clock)):
            raise VersionWriteError('migration_plan_changed')
        old = _inspect(conn, self.table, self.build, self.key)
        if old.errors - {'preserved_row_changed', 'logical_target_mismatch'}:
            raise VersionWriteError(sorted(old.errors)[0])
        if source_snapshot(conn, self.build.pack) != self.sources:
            raise VersionWriteError('legacy_changed')
        if old.fingerprint != self.approved['legacy_digest'] or old.counts != self.approved['delete']:
            raise VersionWriteError('legacy_changed')
        if old.errors:
            raise VersionWriteError(sorted(old.errors)[0])
        if old.lost(_texts(batch.items)):
            raise VersionWriteError('legacy_text_not_preserved')
        result = write._dry_run(conn, batch, principal)
        for expected, row in zip(self.approved['items'], result['items'], strict=True):
            if row['result'] not in _ACCEPT:
                raise VersionWriteError(row['result'])
            if any(row.get(k) != expected.get(k) for k in ('version_id', 'content_id', 'result', 'state')):
                raise VersionWriteError('migration_plan_changed')
        return old


def apply_plan(pack, folder, approved, *, graph, docs, vec, sql, restart=False, hybrid=None):
    """일반 행은 쓰지 않는다. 완료한 접두 묶음만 재시작에서 건너뛴다."""
    require_live_data('versions migrate')
    principal = load._require_bound_principal()
    shared = write._shared_file(graph, docs, vec, sql)
    if shared.in_unit_of_work or shared.connection().in_transaction:
        raise VersionWriteError('version_write_unavailable')
    run, start = uuid.uuid4().hex[:12], monotonic()
    _event(logging.INFO, 'versions migrate start run=%s restart=%s', run, restart)
    committed = 0
    try:
        build = Build(pack, folder)
        with shared.read_transaction() as conn:
            write_gate.authorize(sql, principal, pack, snapshot=conn)
            write.require_enabled(conn)
            actual = _plan(conn, build, principal)
            done = _compare(approved, actual, restart)
            sources = source_snapshot(conn, pack)
            claimed = loader_build.recorded(conn, pack)
            current = claimed is not None and claimed['id'] == build.build.id and claimed['built_at_us'] == build.build.built_at_us
        clock = actual['clock']
        for index, key in enumerate(build.order):
            target = actual['targets'][index]
            noop = not any(target['delete'].values()) and all(it['result'] == 'unchanged' for it in target['items'])
            if current and (index in done or noop):
                continue
            transition = Transition(build, key, target, vec._table, actual['store'], actual['epoch'], clock, sources)
            result = write.record_versions(build.batch(key), graph=graph, docs=docs, vec=vec, sql=sql,
                                           principal=principal, channel='loader', loader_build=build.build,
                                           hybrid=hybrid, migration=transition)
            if result['seq'] is not None:
                clock = result['seq']
            current = True
            committed += int(not noop)
            _event(logging.INFO, 'versions migrate target run=%s index=%d seq=%s elapsed_ms=%d',
                   run, index, result['seq'], _elapsed_ms(start))
        with shared.read_transaction() as conn:
            final = _plan(conn, build, principal)
            if len(_compare(approved, final, True)) != len(build.order) or final['finalize']:
                raise VersionWriteError('legacy_changed')
        live = load.live_pack_state(pack, graph, docs, vec)
        load.incremental_finalize(pack, graph, docs, vec, live, set(build.nodes), set(build.chunks),
                                  set(build.edges), False, len(build.nodes), len(build.chunks),
                                  sql=sql, version_input={it.version_id for it in build.parsed.items}, migration=True)
        _event(logging.INFO, 'versions migrate done run=%s committed=%d elapsed_ms=%d', run, committed, _elapsed_ms(start))
        return {'ok': True, 'run_id': run, 'committed': committed,
                'unchanged': len(build.order) - committed, 'finalize': []}
    except BaseException as exc:
        _event(logging.WARNING, 'versions migrate %s run=%s committed=%d error=%s elapsed_ms=%d',
               'failed' if isinstance(exc, Exception) else 'cancelled', run, committed,
               exc.error if isinstance(exc, (VersionWriteError, VersionOwnedRowError)) else type(exc).__name__,
               _elapsed_ms(start))
        raise
