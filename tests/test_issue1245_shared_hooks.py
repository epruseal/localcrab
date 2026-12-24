"""#1245: 한 저장소 묶음이 트랜잭션을 연 동안 같은 단일 파일의 둘째 묶음을 연다.

REST 앱은 자기 묶음과 ``/mcp``의 묶음을 한 공유 파일 위에 따로 만든다. 공유 파일은 트랜잭션 도중에 처음 보는
연결 훅을 거부한다. 같은 일을 하는 훅이 저장소마다 다른 함수이면 둘째 묶음을 열지 못한다.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading

import pytest

from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests.test_factory_single_file import (  # noqa: F401 -- fixture
    _authorized_and_pointed,
    _close_all,
    _fresh_single_registry,
    _make_four,
    _single_env,
    _single_settings,
)

_WAIT = 30.0


@pytest.fixture
def busy(tmp_path, monkeypatch, _fresh_single_registry):  # noqa: F811
    """첫 묶음을 열고, 그 연결에서 트랜잭션을 연다."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    first = _make_four(_single_settings(built.root))
    yield built, first
    with contextlib.suppress(RuntimeError, sqlite3.ProgrammingError):  # 시험이 이미 닫았다.
        first[0]._conn.rollback()
    _close_all(first)


def _on_a_thread(work):
    """다른 요청의 스레드에서 돌린다. 연결은 스레드마다 다르다."""
    out = []

    def run():
        try:
            out.append((work(), None))
        except Exception as exc:  # noqa: BLE001
            out.append((None, exc))

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(_WAIT)
    result, error = out[0]
    if error is not None:
        raise error
    return result


@pytest.mark.parametrize("begin", ["BEGIN", "BEGIN IMMEDIATE"], ids=["read", "write"])
def test_the_mcp_context_opens_while_a_request_has_a_transaction(busy, monkeypatch, begin):
    from opencrab.mcp import tools

    _built, first = busy
    conn = first[0]._conn
    conn.execute(begin)
    conn.execute("SELECT count(*) FROM graph_nodes").fetchone()
    monkeypatch.setattr(tools, "_context", {})
    try:
        ctx = _on_a_thread(tools._get_context)
        assert all(ctx[name].available for name in ("graph", "vector", "docs", "sql"))
        assert ctx["graph"].shared_file is first[0].shared_file
        assert conn.in_transaction
    finally:
        assert tools.close_context(_WAIT) is True


def _lower(conn):
    return conn.execute("SELECT lower('FÜR')").fetchone()[0]


def _vec(conn):
    return conn.execute("SELECT vec_version()").fetchone()[0]


@pytest.mark.parametrize("closed", ["first", "second"])
def test_new_connections_keep_the_settings_after_one_group_closes(busy, closed):
    built, first = busy
    second = _make_four(_single_settings(built.root))
    shared = first[0].shared_file
    hooks = list(shared._hooks)
    assert len(hooks) == len(set(hooks)) == 3  # 그래프, 벡터, SQL. 묶음이 둘이어도 한 번씩이다.
    left = second if closed == "first" else first
    _close_all(first if closed == "first" else second)
    assert shared._hooks == hooks and not shared._closed
    try:
        # 새 스레드이므로 새 연결이다.
        assert _on_a_thread(lambda: (_lower(left[0]._conn), bool(_vec(left[0]._conn)))) == ("für", True)
    finally:
        _close_all(left)
    assert shared._hooks == [] and shared._closed


def test_a_new_hook_during_a_transaction_is_still_refused(busy):
    _built, first = busy
    shared = first[0].shared_file
    first[0]._conn.execute("BEGIN")
    hooks, users = list(shared._hooks), list(shared._users)
    with pytest.raises(RuntimeError, match="cannot register a connection hook during a transaction"):
        shared.acquire(object(), lambda conn: None)
    assert shared._hooks == hooks and shared._users == users


@pytest.mark.parametrize("store", [LocalGraphStore, SqliteVecStore])
def test_the_hook_of_a_store_class_is_one_function(store):
    hook = store._configure_connection
    assert isinstance(vars(store)["_configure_connection"], staticmethod)
    conn = sqlite3.connect(":memory:")
    try:
        hook(conn)
        assert _lower(conn) == ("für" if store is LocalGraphStore else "fÜr")
    finally:
        conn.close()
