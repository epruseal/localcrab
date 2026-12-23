"""#808 13.3절: 실제 PostgreSQL 연결 둘의 판본 기록과 팩 삭제 경합."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from opencrab.pack.ownership import PackNotFoundError
from opencrab.versions import pg_delete, pg_write
from opencrab.versions.request import parse_batch
from tests._version_env import PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_versions_write_pg import db  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason='OPENCRAB_PG_TEST_URL not set')


def _wait_for_blocker(env, holder, waiter):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if env.q('SELECT :holder=ANY(pg_blocking_pids(:waiter))', holder=holder, waiter=waiter) == [(True,)]:
            return
        threading.Event().wait(0.05)
    pytest.fail('the second connection did not wait for the first')


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('delete_first', [False, True])
def test_pack_lock_order(db, existing, delete_first):  # noqa: F811
    if existing:
        db.record(batch(law_item('old')))
    locked, waiting, release = threading.Event(), threading.Event(), threading.Event()
    pids = {}
    holder = 'FOR UPDATE' if delete_first else 'FOR NO KEY UPDATE'

    def before(conn, cursor, statement, parameters, context, many):
        # 두 쓰기는 팩 행보다 먼저 그래프 쓰기 잠금을 잡는다(#504). 나중에 온 쪽은 거기서 기다린다.
        if statement.startswith('SELECT pg_advisory_xact_lock') and locked.is_set():
            pids['waiter'] = conn.connection.driver_connection.get_backend_pid()
            waiting.set()

    def after(conn, cursor, statement, parameters, context, many):
        if 'SELECT incarnation FROM packs' in statement and statement.endswith(holder):
            pids['holder'] = conn.connection.driver_connection.get_backend_pid()
            locked.set()
            if not release.wait(20):
                raise RuntimeError('lock holder timed out')

    def record():
        return db.record(batch(law_item('new')))

    def delete():
        return pg_delete.delete(db.graph, db.docs, db.vec, db.sql, db.principal, PACK)

    event.listen(db.engine, 'before_cursor_execute', before)
    event.listen(db.engine, 'after_cursor_execute', after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                first = pool.submit(delete if delete_first else record)
                assert locked.wait(10)
                second = pool.submit(record if delete_first else delete)
                assert waiting.wait(10)
                _wait_for_blocker(db, **pids)
            finally:
                release.set()
            first.result(timeout=15)
            if delete_first:
                with pytest.raises(PackNotFoundError):
                    second.result(timeout=15)
            else:
                assert second.result(timeout=15)[0] == (4 if existing else 2)
    finally:
        event.remove(db.engine, 'before_cursor_execute', before)
        event.remove(db.engine, 'after_cursor_execute', after)
    assert not db.q('SELECT 1 FROM packs WHERE pack_id=:p', p=PACK)
    for table, rows in db.snapshot().items():
        if table not in ('packs', 'record_clock', 'record_tx'):
            assert not rows, table
    assert db.q('SELECT last_seq FROM record_clock') == [(int(existing) + int(not delete_first),)]


@pytest.mark.parametrize('reverse', [False, True])
def test_reserved_upsert_does_not_wait_for_writer(db, reverse):  # noqa: F811
    data = batch(law_item(chunks=['two']))
    ids = parse_batch(data).items[0].content.source_ids()
    if reverse:
        ids = ids[::-1]
    paused, release = threading.Event(), threading.Event()

    def after(conn, cursor, statement, parameters, context, many):
        if statement.startswith('INSERT INTO vecs ') and not paused.is_set():
            paused.set()
            if not release.wait(15):
                raise RuntimeError('writer timed out')

    event.listen(db.engine, 'after_cursor_execute', after)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(db.record, data)
            try:
                assert paused.wait(10)
                other = pg_write.stores_for_call(db.graph, db.docs, db.vec, db.sql)
                with other.sql._pg_uow.unit_of_work() as conn:
                    conn.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
                    with pytest.raises(DBAPIError, match='reserved_id'):
                        other.vec.upsert_texts(['one', 'two'], [{'pack_id': PACK}] * 2, ids)
            finally:
                release.set()
            assert writer.result(timeout=15)['seq'] == 1
    finally:
        event.remove(db.engine, 'after_cursor_execute', after)
    assert {r[0] for r in db.q('SELECT node_id FROM vecs')} == set(ids)
    with pytest.raises(DBAPIError, match='version_content_immutable'):
        db.vec.delete(ids)
    with pytest.raises(DBAPIError, match='reserved_id'):
        db.vec.upsert_texts(['one', 'two'], [{'pack_id': PACK}] * 2, ids)


def test_reverse_control_without_triggers(db):  # noqa: F811
    """고유 시험 스키마의 비보호 표에서 두 실제 upsert가 각자 상대 행을 기다린다."""
    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_pg_env import DIM, embed

    db.q('CREATE TABLE control_vecs (LIKE vecs INCLUDING ALL)')
    ids = parse_batch(batch(law_item(chunks=['two']))).items[0].content.source_ids()
    # 보호되지 않은 대조군은 판본 설치 전 표와 같아야 한다. 트리거 설치 검사는 별도 시험에서 다룬다.
    units = [pg_write.stores_for_call(db.graph, db.docs, db.vec, db.sql).sql._pg_uow for _ in ids]
    vectors = [PgVectorStore(db.engine, embed, dim=DIM, collection_name='control_vecs', pg_uow=u) for u in units]
    for vec in vectors:
        vec._require_version_protection = lambda conn: None
    with units[0].unit_of_work() as a, units[1].unit_of_work() as b:
        for conn, vec, ident in zip((a, b), vectors, ids, strict=True):
            conn.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
            vec.upsert_texts(['first'], [{'pack_id': PACK}], [ident])
        for vec, ident in zip(vectors, reversed(ids), strict=True):
            with pytest.raises(DBAPIError) as caught:
                vec.upsert_texts(['second'], [{'pack_id': PACK}], [ident])
            assert caught.value.orig.pgcode == '55P03'


def test_reverse_control_deadlocks_concurrently(db):  # noqa: F811
    """트리거 없는 대조 표에서 두 upsert가 동시에 상대 행을 기다리면 서버가 교착으로 하나를 끝낸다."""
    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_pg_env import DIM, embed

    db.q('CREATE TABLE control_vecs (LIKE vecs INCLUDING ALL)')
    ids = parse_batch(batch(law_item(chunks=['two']))).items[0].content.source_ids()
    barrier = threading.Barrier(2, timeout=10)
    # 저장소 생성의 DDL이 상대 트랜잭션을 기다리지 않게 두 사본을 미리 만든다.
    units = [pg_write.stores_for_call(db.graph, db.docs, db.vec, db.sql).sql._pg_uow for _ in ids]
    vectors = [PgVectorStore(db.engine, embed, dim=DIM, collection_name='control_vecs', pg_uow=u) for u in units]
    for vec in vectors:
        vec._require_version_protection = lambda conn: None

    def race(unit, vec, first, second):
        try:
            with unit.unit_of_work() as conn:
                conn.exec_driver_sql("SET LOCAL lock_timeout = '20s'")
                vec.upsert_texts(['first'], [{'pack_id': PACK}], [first])
                barrier.wait()
                vec.upsert_texts(['second'], [{'pack_id': PACK}], [second])
        except DBAPIError as exc:
            return exc.orig.pgcode
        return 'committed'

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(race, units[0], vectors[0], ids[0], ids[1]),
                   pool.submit(race, units[1], vectors[1], ids[1], ids[0])]
        outcomes = sorted(future.result(timeout=40) for future in futures)
    assert outcomes == ['40P01', 'committed']
    # 이긴 쪽의 두 행만 확정된다. 진 쪽은 자기 첫 행까지 되돌린다.
    assert sorted(r[0] for r in db.q('SELECT node_id FROM control_vecs')) == sorted(ids)
