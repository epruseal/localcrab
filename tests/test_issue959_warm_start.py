"""#959: ``serve --transport http``가 시작한 뒤 뒤에서 검색 캐시를 만든다.

앞부분은 저장소의 ``warm()``과 행 지도의 구축 잠금을 본다. 뒷부분은 도구 저장소를 앞당겨 여는 규칙과 서버의
기동, 정지를 본다. 시험의 기본 환경은 데우기를 끄므로(conftest) 켜는 시험이 직접 켠다.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from _vec_helpers import MockEF

from opencrab import locking
from opencrab.config import get_settings
from opencrab.mcp import http_app as http_mod
from opencrab.mcp import tools as tools_mod
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sqlite_vec_store import _PACK_KNN_MAX, SqliteVecStore
from tests.test_factory_single_file import (  # noqa: F401 -- fixture
    _authorized_and_pointed,
    _fresh_single_registry,
    _single_env,
)
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    _CLOSED,
    _five_files,
    embedding,
    serve,
)

_WAIT = 30.0
_FINISHED = "MCP warm start finished in"


def _until(pred, what: str) -> None:
    deadline = time.monotonic() + _WAIT
    while not pred():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# 원문 검색의 행 지도
# ---------------------------------------------------------------------------


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "docs.db"
    with contextlib.closing(LocalSQLDocStore(str(path))) as store:
        for i in range(30):
            store.upsert_source(f"s{i}", f"alpha {'beta ' * (i % 4)}word{i % 7}", {"pack_id": "pq"[i % 2]})
    return path


@pytest.fixture
def docs(path):
    with contextlib.closing(LocalSQLDocStore(str(path))) as store:
        yield store


def _found(store, query="alpha word3", packs=("p",)):
    return [(h["source_id"], h["score"], h["text"]) for h in store.keyword_search(query, pack_ids=list(packs))]


@pytest.fixture
def builds(monkeypatch):
    """행 지도의 전체 구축을 센다. ``hold``를 세우면 첫 구축이 읽은 뒤에 ``release``까지 멈춘다."""
    seen = SimpleNamespace(count=0, hold=False, entered=threading.Event(), release=threading.Event())
    real = frank._all_rows

    def build(conn, pack_expr):
        seen.count += 1
        rows = real(conn, pack_expr)
        if seen.hold:
            seen.entered.set()
            assert seen.release.wait(_WAIT)
        return rows

    monkeypatch.setattr(frank, "_all_rows", build)
    yield seen
    seen.release.set()


def test_a_search_after_the_warm_start_builds_no_row_map(path, docs, builds):
    want = _found(docs)
    assert want and builds.count == 1
    with contextlib.closing(LocalSQLDocStore(str(path))) as warmed:
        assert warmed.warm() is True
        assert builds.count == 2
        assert _found(warmed) == want
        assert _found(warmed, packs=("p", "q")) == _found(docs, packs=("p", "q"))
        assert builds.count == 2
        assert not warmed._conn.in_transaction and not warmed._fts_read_conn().in_transaction


def test_a_search_during_the_warm_start_waits_for_the_same_map(docs, builds, monkeypatch):
    builds.hold = True
    pinned = []
    totals = frank._whole_totals
    monkeypatch.setattr(frank, "_whole_totals", lambda conn, **kw: (totals(conn, **kw), pinned.append(1))[0])
    warm = threading.Thread(target=docs.warm)
    warm.start()
    assert builds.entered.wait(_WAIT)
    found = []
    search = threading.Thread(target=lambda: found.append(_found(docs)))
    search.start()
    _until(lambda: len(pinned) == 2, "the search has its snapshot")
    time.sleep(0.2)
    assert not found
    builds.release.set()
    warm.join(_WAIT)
    search.join(_WAIT)
    assert builds.count == 1
    assert found == [_found(docs)] and found[0]


def test_a_write_during_the_warm_start_is_found(path, docs, builds):
    builds.hold = True
    warm = threading.Thread(target=docs.warm)
    warm.start()
    assert builds.entered.wait(_WAIT)
    with contextlib.closing(LocalSQLDocStore(str(path))) as other:
        other.upsert_source("late", "alpha late", {"pack_id": "p"})
    builds.release.set()
    warm.join(_WAIT)
    builds.hold = False
    assert [hit[0] for hit in _found(docs, "late")] == ["late"]
    with contextlib.closing(LocalSQLDocStore(str(path))) as fresh:
        assert _found(docs) == _found(fresh)


def test_a_failed_build_frees_the_lock(docs, monkeypatch):
    real = frank._all_rows

    def broken(conn, pack_expr):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(frank, "_all_rows", broken)
    with pytest.raises(sqlite3.OperationalError):
        docs.warm()
    monkeypatch.setattr(frank, "_all_rows", real)
    assert _found(docs)


_EXIT_WHILE_READING = """
import atexit, sys, threading
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

seen = []
def look():
    try:
        for conn in seen:
            conn.execute("SELECT 1")
        print("open")
    except Exception as exc:
        print(type(exc).__name__)

atexit.register(look)  # weakref보다 먼저 등록하므로 그 뒤에 돈다.
store = LocalSQLDocStore(sys.argv[1])
ready, never = threading.Event(), threading.Event()

def read():
    conn = store._fts_read_conn()
    conn.execute("BEGIN")
    conn.execute("SELECT count(*) FROM doc_sources").fetchone()
    seen.extend([conn, store._conn])
    ready.set()
    never.wait()

threading.Thread(target=read, daemon=True).start()
assert ready.wait(30)
"""


def test_the_end_of_the_process_closes_no_connection_that_a_thread_reads(path):
    """데우는 스레드는 데몬이라 인터프리터가 끝날 때도 읽는다. 그때 연결을 닫으면 프로세스가 죽을 수 있다."""
    done = subprocess.run([sys.executable, "-c", _EXIT_WHILE_READING, str(path)],
                          capture_output=True, text=True, timeout=120)
    assert (done.returncode, done.stdout.strip()) == (0, "open"), done.stderr


def test_the_source_warm_start_has_nothing_to_do(path, docs, builds, monkeypatch):
    docs._conn.execute("BEGIN")
    assert docs.warm() is False
    docs._conn.rollback()
    docs._fts_ok = False
    assert docs.warm() is False
    monkeypatch.setenv("OPENCRAB_BM25_CACHE", "0")
    with contextlib.closing(LocalSQLDocStore(str(path))) as uncached:
        assert uncached.warm() is False
    assert builds.count == 0


# ---------------------------------------------------------------------------
# 벡터의 행 배열
# ---------------------------------------------------------------------------


class _CountingEF(MockEF):
    calls = 0

    def __call__(self, input):  # noqa: A002
        self.calls += 1
        return super().__call__(input)


@pytest.fixture
def vectors(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    opened = []

    def make(mode, packs, *, ann="binary", seed=True):
        path = str(tmp_path / "vec.db")
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = SqliteVecStore(path, embedding_function=_CountingEF(64), dim=64, ann=ann, shared=shared)
        opened.append(store)
        if seed:
            ids = [f"n{i:03d}" for i in range(120)]
            store.upsert_texts(texts=[f"document {i}" for i in ids], ids=ids,
                               metadatas=[{"pack_id": packs[i % len(packs)], "space": "s"} for i in range(120)])
        store._ef.calls = 0
        return store

    yield make
    for store in reversed(opened):
        store.close()


@pytest.mark.parametrize("mode", ["five", "single"])
def test_a_query_after_the_warm_start_loads_no_ann_cache(vectors, monkeypatch, mode):
    packs = [f"p{i:02d}" for i in range(_PACK_KNN_MAX + 1)]
    where = {"pack_id": {"$in": packs}}
    want = vectors(mode, packs).query("document n003", n_results=8, where=where)
    store = vectors(mode, packs, seed=False)
    assert store.warm() is True
    assert store._ef.calls == 0
    assert not store._conn.in_transaction
    for name in ("_build_ann_cache", "_load_ann_cache", "_update_ann_cache"):
        monkeypatch.setattr(store, name, lambda *a, name=name: pytest.fail(name))
    ranked = []
    rerank = store._knn_bit_rerank
    monkeypatch.setattr(store, "_knn_bit_rerank", lambda *a, **kw: ranked.append(rerank(*a, **kw)) or ranked[-1])
    assert store.query("document n003", n_results=8, where=where) == want
    assert ranked and ranked[0]


@pytest.mark.parametrize("mode", ["five", "single"])
def test_the_vector_warm_start_has_nothing_to_do(vectors, mode):
    store = vectors(mode, ["p"])
    store._conn.execute("BEGIN")
    assert store.warm() is False
    assert store._conn.in_transaction  # 호출자의 트랜잭션은 그대로다.
    store._conn.rollback()
    assert vectors(mode, ["p"], ann="", seed=False).warm() is False


@pytest.mark.parametrize("mode", ["five", "single"])
def test_the_vector_warm_start_does_not_go_by_the_packs_of_the_table(vectors, monkeypatch, mode):
    """질의는 읽을 수 있는 팩의 수로 정한다. 그 팩에 벡터가 있는지는 묻지 않는다."""
    store = vectors(mode, ["p"])
    assert store.warm() is True
    monkeypatch.setattr(store, "_build_ann_cache", lambda: pytest.fail("build"))
    monkeypatch.setattr(store, "_load_ann_cache", lambda: pytest.fail("load"))
    readable = ["p", *(f"empty{i}" for i in range(_PACK_KNN_MAX))]
    assert store.query("document n003", n_results=3, where={"pack_id": {"$in": readable}})


# ---------------------------------------------------------------------------
# 잠금을 짧게 기다린다
# ---------------------------------------------------------------------------


def test_short_waits_bound_only_the_default_of_this_thread(monkeypatch):
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "50")
    get_settings.cache_clear()
    other = []
    with contextlib.suppress(ValueError), locking.short_lock_waits(0.5):
        assert locking.default_lock_wait_timeout() == 0.5
        assert locking._resolve_timeout(None) == 0.5
        assert locking._resolve_timeout(9.0) == 9.0
        with locking.short_lock_waits(0.1):
            assert locking.default_lock_wait_timeout() == 0.1
        assert locking.default_lock_wait_timeout() == 0.5
        thread = threading.Thread(target=lambda: other.append(locking.default_lock_wait_timeout()))
        thread.start()
        thread.join(_WAIT)
        raise ValueError
    assert other == [50.0]
    assert locking.default_lock_wait_timeout() == 50.0


@pytest.fixture
def five(tmp_path, monkeypatch):
    """다섯 파일 폴더. 도구 저장소는 아직 열지 않았다."""
    data, _secret = _five_files(tmp_path)
    for name, value in {"LOCAL_DATA_DIR": str(data), "STORAGE_MODE": "sqlite", "VECTOR_BACKEND": "sqlite-vec",
                        "EMBED_DIM": "8", "OPENCRAB_WARM_START": "1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr(tools_mod, "_context", {})
    yield data
    tools_mod.close_context(_WAIT)


def test_an_early_initialisation_leaves_a_busy_write_lock_soon(five, monkeypatch):
    """먼저 온 호출이 데우기가 기다린 시간까지 기다리지 않는다. 그 뒤의 호출은 저장소를 연다."""
    monkeypatch.setattr(tools_mod, "EARLY_LOCK_WAIT_SECONDS", 0.2)
    (five / "write.lock").touch()
    with (five / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            tools_mod._get_context(early=True)
        assert time.monotonic() - started < _WAIT  # WRITE_LOCK_TIMEOUT은 120초다.
        assert tools_mod._context == {}
    assert tools_mod._get_context()["docs"].available


def test_an_early_initialisation_does_not_publish_an_unavailable_store(five, monkeypatch):
    from opencrab.stores import factory

    real, closed = factory.make_doc_store, []

    def unavailable(cfg):
        store = real(cfg)
        store._available = False
        close = store.close
        monkeypatch.setattr(store, "close", lambda: (closed.append(1), close()))
        return store

    monkeypatch.setattr(factory, "make_doc_store", unavailable)
    with pytest.raises(tools_mod.StoreUnavailableError):
        tools_mod._get_context(early=True)
    assert tools_mod._context == {} and closed == [1]
    monkeypatch.setattr(factory, "make_doc_store", real)
    ctx = tools_mod._get_context()
    assert ctx["docs"].available
    assert tools_mod._get_context(early=True) is ctx


def test_an_early_initialisation_does_not_publish_billing_without_its_table(five, monkeypatch):
    """사용량 표는 이때만 만든다. 없는 채로 게시하면 그 프로세스의 사용량 기록이 모두 빠진다."""
    monkeypatch.setattr(tools_mod, "EARLY_LOCK_WAIT_SECONDS", 0.2)
    lock = five / "billing.db.lock"
    lock.touch()
    with lock.open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(tools_mod.StoreUnavailableError):
            tools_mod._get_context(early=True)
        assert tools_mod._context == {}
    assert tools_mod._get_context()["billing"].emit("query")["ok"]


# ---------------------------------------------------------------------------
# 서버가 띄우는 스레드
# ---------------------------------------------------------------------------


def _warm_context(monkeypatch, **warms):
    ctx = {name: SimpleNamespace(warm=warm) for name, warm in warms.items()}
    monkeypatch.setattr(tools_mod, "_get_context", lambda *, early: ctx)


def test_one_failed_store_does_not_stop_the_other(monkeypatch, caplog):
    calls = []

    def broken():
        raise RuntimeError("driver text with a value")

    _warm_context(monkeypatch, docs=broken, vector=lambda: calls.append(1))
    with caplog.at_level(logging.INFO):
        http_mod._warm_stores(lambda: False)
    assert calls == [1]
    assert "driver text" not in caplog.text
    lines = [r.getMessage() for r in caplog.records if _FINISHED in r.getMessage()]
    assert len(lines) == 1
    assert "open=ok:" in lines[0] and "sources=failed:" in lines[0] and "vectors=ok:" in lines[0]


def test_a_failed_initialisation_ends_the_warm_start(monkeypatch, caplog):
    def broken(*, early):
        raise locking.StoreBootstrapLockTimeoutError("a lock file path")

    monkeypatch.setattr(tools_mod, "_get_context", broken)
    with caplog.at_level(logging.INFO):
        http_mod._warm_stores(lambda: False)
    assert "open=failed:" in caplog.text and "sources=" not in caplog.text
    assert "a lock file path" not in caplog.text


def test_a_store_without_warm_is_left_alone(monkeypatch, caplog):
    monkeypatch.setattr(tools_mod, "_get_context", lambda *, early: {
        "docs": SimpleNamespace(), "vector": SimpleNamespace(warm=lambda: False)})
    with caplog.at_level(logging.INFO):
        http_mod._warm_stores(lambda: False)
    assert "sources=" not in caplog.text and "vectors=skipped:" in caplog.text


@pytest.fixture
def app_scope(monkeypatch):
    """저장소를 열지 않는 MCP HTTP 앱의 lifespan."""
    monkeypatch.setenv("OPENCRAB_WARM_START", "1")
    get_settings.cache_clear()
    monkeypatch.setattr(tools_mod, "_context", {})
    monkeypatch.setattr("opencrab.pack.read_scope.assert_registry_covers_graph", lambda *a: None)
    for name in ("refuse_unready_folder", "make_sql_store", "make_graph_store"):
        monkeypatch.setattr(f"opencrab.stores.factory.{name}", lambda cfg: None)
    yield lambda: http_mod._startup_registry_check(SimpleNamespace())
    http_mod._stopping = False
    locking.cancel_write_lock_waits(False)
    assert not http_mod._running


def _serve_once(scope, inside=lambda: None) -> None:
    async def run() -> None:
        async with scope():
            await asyncio.to_thread(inside)

    asyncio.run(run())


def test_a_stop_does_not_wait_for_the_warm_start(app_scope, monkeypatch, caplog):
    """저장소는 읽는 동안 닫히지 않는다. 다음 서버가 정지 표시를 지워도 앞 데우기는 이어지지 않는다."""
    entered, release, later, closes = threading.Event(), threading.Event(), [], []
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: closes.append(1))
    _warm_context(monkeypatch, docs=lambda: (entered.set(), release.wait(_WAIT)), vector=lambda: later.append(1))
    try:
        with caplog.at_level(logging.INFO):
            started = time.monotonic()
            _serve_once(app_scope, lambda: entered.wait(_WAIT))
            assert time.monotonic() - started < _WAIT / 2
            assert closes == [] and "still running after the graceful timeout: warm start (" in caplog.text
            monkeypatch.setenv("OPENCRAB_WARM_START", "0")
            get_settings.cache_clear()
            _serve_once(app_scope, lambda: (release.set(), _until(lambda: not http_mod._running, "the end")))
            assert not http_mod._stopping
    finally:
        release.set()
    assert later == [] and "MCP warm start stopped in" in caplog.text
    assert closes == [1]


@pytest.mark.parametrize("env", [
    {"OPENCRAB_WARM_START": "0"},
    {"STORAGE_MODE": "pg", "VECTOR_BACKEND": ""},
], ids=["off", "postgresql"])
def test_nothing_opens_without_a_warm_start(app_scope, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    monkeypatch.setattr(http_mod, "_warm_stores", lambda stopped: pytest.fail("warm start"))
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: None)
    _serve_once(app_scope, lambda: [t.name for t in threading.enumerate() if t.name == "mcp-warm"] == [] or 1 / 0)


def test_a_server_without_a_thread_still_serves(app_scope, monkeypatch, caplog):
    closes, real = [], threading.Thread.start
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: closes.append(1))

    def start(thread):
        if thread.name == "mcp-warm":
            raise RuntimeError("can't start new thread")
        real(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    with caplog.at_level(logging.WARNING):
        _serve_once(app_scope)
    assert "MCP warm start: no thread (RuntimeError)" in caplog.text
    assert closes == [1]


@pytest.mark.parametrize("step", ["docs", "vector"])
def test_the_next_server_of_a_process_starts_while_the_first_one_still_warms(
    tmp_path, monkeypatch, _fresh_single_registry, step,  # noqa: F811
):
    """단일 파일에서 앞 데우기가 읽기 트랜잭션을 열고 있다. 다음 서버의 기동 검사도 저장소를 연다(#1245)."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    with contextlib.closing(sqlite3.connect(built.root / "billing.db")) as conn:  # 지어낸 표에는 tenant_id가 없다.
        conn.execute("DROP TABLE billing_events")
    _single_env(monkeypatch, built.root)
    monkeypatch.setenv("OPENCRAB_WARM_START", "1")
    monkeypatch.setenv("VECTOR_ANN", "")
    get_settings.cache_clear()
    monkeypatch.setattr(tools_mod, "_context", {})
    entered, release, seen = threading.Event(), threading.Event(), []

    def hold(store):
        conn = store._conn
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        entered.set()
        release.wait(_WAIT)
        conn.rollback()

    target = LocalSQLDocStore if step == "docs" else SqliteVecStore
    monkeypatch.setattr(target, "warm", hold)
    scope = lambda: http_mod._startup_registry_check(SimpleNamespace())  # noqa: E731
    try:
        _serve_once(scope, lambda: seen.append(entered.wait(_WAIT)))
        monkeypatch.setenv("OPENCRAB_WARM_START", "0")
        get_settings.cache_clear()
        _serve_once(scope, lambda: seen.append(entered.is_set() and not release.is_set()))
    finally:
        release.set()
        _until(lambda: not http_mod._running, "the end of the warm start")
        tools_mod.close_context(_WAIT)
    assert seen == [True, True]


# ---------------------------------------------------------------------------
# 실제 서버
# ---------------------------------------------------------------------------


def test_the_real_server_warms_up_and_closes(serve, embedding):  # noqa: F811
    embedding.hold.set()  # 임베딩을 부르면 표시가 남는다.
    server = serve(OPENCRAB_WARM_START="1", VECTOR_ANN="binary")
    server.until(lambda: _FINISHED in server.text(), "the end of the warm start")
    line = next(row for row in server.text().splitlines() if _FINISHED in row)
    assert "open=ok:" in line and "sources=ok:" in line and "vectors=ok:" in line
    assert str(server.data) not in line
    assert not embedding.entered.is_set()
    embedding.hold.clear()
    status, answer = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "ontology_query", "arguments": {"question": "alpha"}}})
    assert status == 200 and "isError" not in answer["result"], answer
    server.stop()
    assert _CLOSED in server.text()


def test_the_real_server_opens_nothing_early_when_it_is_off(serve):  # noqa: F811
    server = serve(OPENCRAB_WARM_START="0")
    assert server.post({"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 200
    assert not (server.data / "vectors.db").exists() and not (server.data / "doc_store.db").exists()
    assert "MCP warm start" not in server.text()
    server.stop()
