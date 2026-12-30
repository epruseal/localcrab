"""#1450. 스레드가 끝나면 그 스레드가 연 파일 연결만 닫는다."""

import asyncio
import contextvars
import gc
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import anyio.to_thread
import httpx
import pytest

from apps.api import main as api
from opencrab import auth
from opencrab.config import get_settings
from opencrab.stores import single_create
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore


def _store(tmp_path, single):
    path = tmp_path / "docs.db"
    path.touch()
    shared = SharedSqliteFile(str(path), checked=True) if single else None
    return LocalSQLDocStore(str(path), shared=shared)


@pytest.mark.parametrize("single", [False, True])
def test_exit_rolls_back_only_the_worker(tmp_path, single):
    with closing(_store(tmp_path, single)) as store:
        main = store._conn
        main.execute("CREATE TABLE sample(value)")
        main.execute("PRAGMA busy_timeout=0")
        before = list(store._all_conns)

        def write():
            conn = store._conn
            conn.execute("INSERT INTO sample VALUES (1)")
            assert conn.in_transaction
            return conn

        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(write).result()
        main.execute("INSERT INTO sample VALUES (2)")
        main.commit()
        assert [r[0] for r in main.execute("SELECT * FROM sample")] == [2]
        assert store._all_conns == before
        with pytest.raises(sqlite3.ProgrammingError):
            worker.execute("SELECT 1")


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("first", ["close", "exit", "both"])
def test_close_and_exit(tmp_path, monkeypatch, single, first):
    """마지막 사용이 끝난 뒤 두 정리 경로를 겹친다. 두 번 닫아도 성공하는 SQLite 대신 횟수를 센다."""
    store = _store(tmp_path, single)
    shared = store.shared_file
    connect = sqlite3.connect
    closed = []

    class Counted(sqlite3.Connection):
        def close(self):
            super().close()
            closed.append(self)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Counted, **kw))
    ready = threading.Event()
    leave = threading.Barrier(2)
    opened = []

    def read():
        opened.extend([store._conn, store._fts_read_conn()])
        for conn in opened:
            assert conn.execute("SELECT 1").fetchone()[0] == 1
        ready.set()
        leave.wait(10)

    thread = threading.Thread(target=read)
    thread.start()
    try:
        assert ready.wait(10)
        if first == "close":
            store.close()
        leave.wait(10)
        if first == "exit":
            thread.join(10)
            assert all(conn not in store._all_conns for conn in opened)
            if shared:
                assert shared._lifetime_lock is not None
    finally:
        store.close()
        thread.join(10)
    assert not thread.is_alive()
    assert len(closed) == len(opened) == 2
    assert all(conn in closed for conn in opened)
    assert not store._all_conns and not store._fts_read_conns
    if shared:
        assert shared._lifetime_lock is None


def test_private_and_borrowed_connections_stay_open(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # 메모리 DB의 부트스트랩 잠금은 현재 폴더에 생긴다.
    with closing(LocalSQLDocStore(":memory:")) as store, closing(sqlite3.connect(
        tmp_path / "snapshot.db", check_same_thread=False
    )) as snapshot:
        def read():
            with closing(store.read_view(snapshot)) as view:
                assert view._conn is snapshot
            return store._conn

        with ThreadPoolExecutor(1) as pool:
            private = pool.submit(read).result()
        for conn in (private, snapshot):
            assert conn.execute("SELECT 1").fetchone()[0] == 1


@pytest.mark.parametrize("single", [False, True])
def test_rest_workers_leave_no_connections(tmp_path, monkeypatch, mock_embedding, single):
    """같은 저장소로 요청을 보낸다. 워커의 수명은 AnyIO 판마다 다르므로 부를 때마다 새 스레드에서 돌린다."""
    threads = []

    async def run_sync(func, *args, **_):
        done = asyncio.get_running_loop().create_future()
        loop, context = done.get_loop(), contextvars.copy_context()

        def run():
            try:
                result, error = context.run(func, *args), None
            except BaseException as exc:  # noqa: BLE001 - 기다리는 쪽에 전한다.
                result, error = None, exc
            loop.call_soon_threadsafe(lambda: done.set_exception(error) if error else done.set_result(result))

        threads.append(threading.Thread(target=run))
        threads[-1].start()
        return await done

    monkeypatch.setattr(anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("SINGLE_SQLITE_FILE", "")
    ctx = None
    get_settings.cache_clear()
    try:
        settings = get_settings()
        if single:
            _, secret = single_create.create_root(settings, issue_token=True)
        else:
            with single_create.separate_stores(settings) as sql:
                _, secret = auth.bootstrap_local_user(sql, issue_token=True)
        ctx = api._build_context()
        monkeypatch.setattr(api.app.state, "context", ctx, raising=False)
        workers = {}
        export = ctx.graph.export_nodes_scoped

        def track(*args, **kwargs):
            workers[threading.current_thread()] = ctx.graph._conn
            return export(*args, **kwargs)

        monkeypatch.setattr(ctx.graph, "export_nodes_scoped", track)

        async def wave():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test",
                                         headers={"Authorization": f"Bearer {secret}"}) as client:
                replies = await asyncio.gather(*(client.get("/api/nodes") for _ in range(3)))
                assert all(r.status_code == 200 for r in replies)

        for _ in range(3):
            workers.clear()
            asyncio.run(wave())
            assert workers and workers.keys() <= set(threads)
            for thread, conn in workers.items():
                thread.join(10)
                assert not thread.is_alive()
                assert conn not in ctx.graph._all_conns
                with pytest.raises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
    finally:
        if ctx is not None:
            api._close_context(ctx)
        get_settings.cache_clear()


@pytest.mark.parametrize("first", ["worker", "owner"])
def test_failed_close_is_retried_and_frees_the_lifetime_lock(tmp_path, monkeypatch, first):
    """워커의 연결이 한 번 닫히지 않아도, 다시 닫으면 수명 잠금이 풀리고 파일을 다시 열 수 있다."""
    store = _store(tmp_path, True)
    shared = store.shared_file
    connect = sqlite3.connect
    attempts = []

    class Retry(sqlite3.Connection):
        def close(self):
            attempts.append(shared._lifetime_lock)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("busy")
            super().close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Retry, **kw))
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(shared.connection).result()
        if first == "owner":
            with pytest.raises(RuntimeError, match="close failed"):
                store.close()
    # 워커가 끝났다. 먼저 실패한 쪽이 워커면 연결이 목록에 남고, 소유자면 워커가 닫았다.
    assert (worker in shared.all_conns) == (first == "worker")
    assert shared._lifetime_lock is not None
    store.close()
    assert len(attempts) == 2 and all(attempts)
    assert shared._lifetime_lock is None and not shared.all_conns
    SharedSqliteFile(shared.db_path, checked=True).close()


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("first", ["worker", "owner"])
def test_an_interrupted_close_is_retried(tmp_path, monkeypatch, single, first):
    """닫는 도중의 중단은 그대로 전하고, 연결은 다음 닫기를 위해 목록에 남는다."""
    connect = sqlite3.connect
    interrupted, unraisable = [], []

    class Interrupted(sqlite3.Connection):
        def close(self):
            if self in target and not interrupted:
                interrupted.append(self)
                raise KeyboardInterrupt
            super().close()

    target = []
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Interrupted, **kw))
    monkeypatch.setattr(sys, "unraisablehook", lambda info: unraisable.append(info.exc_type))
    store = _store(tmp_path, single)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(lambda: store._conn).result()
        target.append(worker if first == "worker" else store._conn)
    if first == "owner":
        with pytest.raises(KeyboardInterrupt):
            store.close()
    assert unraisable == ([KeyboardInterrupt] if first == "worker" else [])
    assert interrupted == target and target[0] in store._all_conns
    target[0].execute("SELECT 1")
    store.close()
    assert not store._all_conns
    with pytest.raises(sqlite3.ProgrammingError):
        target[0].execute("SELECT 1")
    if single:
        assert store.shared_file._lifetime_lock is None


@pytest.mark.parametrize("fails", [False, True])
def test_the_owner_waits_for_a_close_in_progress(tmp_path, monkeypatch, fails):
    """워커가 연결을 닫는 동안 저장소를 닫으면, 그 닫기가 끝난 뒤에 수명 잠금을 푼다."""
    store = _store(tmp_path, True)
    shared = store.shared_file
    connect = sqlite3.connect
    closing_now, go = threading.Event(), threading.Event()
    calls = []

    class Slow(sqlite3.Connection):
        def close(self):
            calls.append(1)
            if len(calls) == 1:
                closing_now.set()
                assert go.wait(20)
                if fails:
                    raise sqlite3.OperationalError("busy")
            super().close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Slow, **kw))
    worker = threading.Thread(target=lambda: store._conn)
    owner = threading.Thread(target=store.close)
    worker.start()
    try:
        assert closing_now.wait(20)
        owner.start()
        owner.join(0.5)
        waited = owner.is_alive() and shared._lifetime_lock is not None
    finally:
        go.set()
        worker.join(20)
        owner.join(20)
    assert waited and not worker.is_alive() and not owner.is_alive()
    assert shared._lifetime_lock is None and not shared.all_conns
    assert len(calls) == (2 if fails else 1)


@pytest.mark.parametrize("single", [False, True])
def test_repeated_workers_release_file_descriptors(tmp_path, single):
    """이 시험이 연 DB와 WAL의 파일 기술자만 센다."""
    with closing(_store(tmp_path, single)) as store:
        def wave():
            with ThreadPoolExecutor(1) as pool:
                pool.submit(lambda: (store._conn, store._fts_read_conn())).result()
                # 연결을 열었을 때 빈 번호를 구한다. 워커가 끝나면 중간에 빈 번호가 생긴다.
                with (tmp_path / "probe").open("wb") as probe:
                    limit = probe.fileno()
            files = {path.stat().st_ino for path in tmp_path.glob("docs.db*")}
            count = 0
            for fd in range(limit):
                try:
                    count += os.fstat(fd).st_ino in files
                except OSError:
                    continue
            return count

        # 다른 연결이 잠금을 쥐면 SQLite가 첫 작업의 DB 기술자를 다음 작업에 다시 쓴다.
        first = wave()
        assert first > 0
        assert wave() == wave() == first


@pytest.mark.parametrize("single", [False, True])
def test_gc_can_release_a_holder_inside_registration(tmp_path, single):
    """순환 참조에 남은 스레드 값을 연결 목록 잠금 안에서 수거한다."""
    with closing(_store(tmp_path, single)) as store:
        cycle = []

        def read():
            conn = store._conn
            cycle.extend([cycle, store._local.holder])
            return conn

        with ThreadPoolExecutor(1) as pool:
            conn = pool.submit(read).result()
        with store._conns_lock:
            # 같은 스레드가 다시 잠글 수 없는 구현은 멈추기 전에 실패한다.
            assert store._conns_lock.acquire(False)
            store._conns_lock.release()
            cycle = None
            gc.collect()
            assert conn not in store._all_conns
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_gc_during_registration_keeps_every_connection_open(tmp_path):
    """이미 열린 연결을 설정하는 도중 수거가 돌아도, 끝난 스레드의 연결은 설정이 끝난 뒤에 닫는다."""
    path = tmp_path / "docs.db"
    shared = SharedSqliteFile(str(path))
    cycle = []

    def read():
        cycle.extend([cycle, shared.connection(), shared.local.holder])

    with ThreadPoolExecutor(1) as pool:
        pool.submit(read).result()
    live = shared.connection()
    ended = cycle[1]
    assert shared.all_conns == [ended, live]
    configured = []

    def hook(conn):
        nonlocal cycle
        configured.append(conn)
        cycle = None
        gc.collect()
        conn.execute("SELECT 1")

    owner = object()
    shared.acquire(owner, hook)
    try:
        assert configured == [ended, live]
        gc.collect()
        assert shared.all_conns == [live]
        with pytest.raises(sqlite3.ProgrammingError):
            ended.execute("SELECT 1")
    finally:
        shared.release(owner)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("first", ["store", "worker"])
def test_gc_during_a_close_does_not_close_twice(tmp_path, monkeypatch, single, first):
    """연결 하나를 닫는 동안 수거가 다른 연결이나 같은 연결의 마무리 함수를 불러도 연결마다 한 번 닫는다."""
    connect = sqlite3.connect
    closed = []
    cycle = []
    trigger = None

    class Counted(sqlite3.Connection):
        def close(self):
            nonlocal cycle
            closed.append(self)
            if self is trigger:
                cycle = None
                gc.collect()
            super().close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Counted, **kw))
    store = _store(tmp_path, single)
    closed.clear()  # 저장소를 여는 동안 닫은 검사용 연결은 세지 않는다.
    cycle = []

    def read():
        cycle.extend([cycle, store._conn, store._local.holder, store._fts_read_conn(), store._fts_read.holder])

    with ThreadPoolExecutor(1) as pool:
        pool.submit(read).result()
    ended = {cycle[1], cycle[3]}
    opened = set(store._all_conns)
    assert ended < opened
    if first == "worker":
        trigger = cycle[3]
        store._drop_read_conn(trigger)
        assert set(closed) == ended
    else:
        store._drop_read_conn(cycle[3])  # ``close``가 닫을 것 가운데 앞의 연결에서 뒤의 연결을 수거한다.
        trigger = store._all_conns[0]
        assert trigger is not cycle[1]
    store.close()
    assert len(closed) == len(opened) and set(closed) == opened
    assert not store._all_conns and not store._fts_read_conns
