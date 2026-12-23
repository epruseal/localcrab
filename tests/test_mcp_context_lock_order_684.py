"""#684: 첫 MCP 읽기와 쓰기의 초기화 잠금 순서를 시험한다."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.config import get_settings
from opencrab.locking import WriteLockBusyError
from opencrab.mcp import tools
from opencrab.stores import factory
from tests.test_factory_single_file import (
    _authorized_root,
    _edit_single_db,
    _point_at,
    _single_env,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _registry,  # noqa: F401
)
from tests.test_single_mode_auth_lock_order import (
    fresh_tool_context as _context,  # noqa: F401
)

_WAIT = 10


class _ObservedLock:
    def __init__(self):
        self.lock = threading.RLock()
        self.writer_attempted = threading.Event()
        self.reader_attempted = threading.Event()
        self.timeouts = []

    def acquire(self, *args, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        if threading.current_thread().name == "writer":
            self.writer_attempted.set()
        if threading.current_thread().name == "reader":
            self.reader_attempted.set()
        return self.lock.acquire(*args, **kwargs)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


@pytest.fixture
def local_env(monkeypatch):
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", "/dev/null")
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("SINGLE_SQLITE_FILE", "")
    monkeypatch.setenv("VECTOR_BACKEND", "sqlite-vec")
    monkeypatch.setenv("EMBEDDING_BACKEND", "openai")
    monkeypatch.setenv("EMBED_DIM", "4")
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "1")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("_context")
@pytest.mark.parametrize("mode", ["five", "single"])
@pytest.mark.parametrize("repair", [False, True], ids=["current", "bootstrap"])
@pytest.mark.parametrize("first", ["reader", "writer"])
def test_first_read_and_write_finish_without_timeout(
    tmp_path, monkeypatch, local_env, mode, repair, first
):
    built = _authorized_root(tmp_path, monkeypatch)
    if mode == "single":
        _single_env(monkeypatch, built.root)
        if repair:
            _edit_single_db(built.root, "DROP INDEX idx_packs_status")
        with sqlite3.connect(built.root / "billing.db") as conn:
            conn.execute("DROP TABLE billing_events")
    else:
        _point_at(monkeypatch, tmp_path / "live")
        if repair:
            (tmp_path / "live" / "graph.db").unlink()
    get_settings.cache_clear()
    probe = _ObservedLock()
    monkeypatch.setattr(tools, "_context_init_lock", probe)
    entered = threading.Event()
    real_graph = factory.make_graph_store

    def graph(cfg):
        entered.set()
        other = probe.writer_attempted if first == "reader" else probe.reader_attempted
        assert other.wait(_WAIT)
        return real_graph(cfg)

    monkeypatch.setattr(factory, "make_graph_store", graph)
    results, errors = {}, {}

    def call(tag, name, arguments):
        try:
            with principal_scope(Principal(user_id=built.owner, is_local=True, disabled=False)):
                results[tag] = tools.dispatch_tool(name, arguments)
        except BaseException as exc:  # noqa: BLE001 - 스레드 오류를 본문에서 단언한다.
            errors[tag] = exc

    reader = threading.Thread(target=call, name="reader", args=("read", "content_pack_list", {}))
    writer = threading.Thread(target=call, name="writer", args=(
        "write", "ontology_add_node",
        {"space": "resource", "node_type": "Dataset", "node_id": "lock-order", "properties": {}},
    ))
    first_thread, second_thread = (reader, writer) if first == "reader" else (writer, reader)
    first_thread.start()
    try:
        assert entered.wait(_WAIT)
        second_thread.start()
    finally:
        first_thread.join(_WAIT)
        if second_thread.ident is not None:
            second_thread.join(_WAIT)
    assert not reader.is_alive()
    assert not writer.is_alive()
    assert errors == {}, {key: repr(exc) for key, exc in errors.items()}
    assert any(row["pack_id"] == built.pack_id for row in results["read"]["packs"])
    assert results["write"]["node_id"] == "lock-order"
    with principal_scope(Principal(user_id=built.owner, is_local=True, disabled=False)):
        assert tools.dispatch_tool("ontology_get_node", {"node_id": "lock-order"})["node_id"] == "lock-order"


def test_same_process_writer_wait_remains_bounded(monkeypatch, tmp_path, local_env):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.1")
    get_settings.cache_clear()
    held, release = threading.Event(), threading.Event()
    errors = []

    def holder():
        try:
            with tools._write_lock():
                held.set()
                assert release.wait(_WAIT)
        except BaseException as exc:  # noqa: BLE001 - 스레드 오류를 본문에서 단언한다.
            errors.append(exc)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(_WAIT)
        with pytest.raises(TimeoutError, match="context initialisation lock"):
            with tools._write_lock():
                pytest.fail("경합 중인 쓰기가 실행됐다")
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(_WAIT)
    assert errors == []
    with tools._write_lock():
        pass


def test_context_wait_uses_the_remaining_write_budget(monkeypatch, tmp_path, local_env):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "1")
    get_settings.cache_clear()
    ticks = iter([10.0, 10.25, 10.25, 10.25])
    probe = _ObservedLock()
    monkeypatch.setattr(tools, "_context_init_lock", probe)
    import opencrab.locking as locking

    seen = []

    @contextmanager
    def write_lock(*args, **kwargs):
        seen.append(kwargs["timeout"])
        yield

    monkeypatch.setattr(locking, "write_lock", write_lock)
    monkeypatch.setattr(tools, "monotonic", lambda: next(ticks), raising=False)
    with tools._write_lock():
        pass
    assert probe.timeouts == [1.0]
    assert seen == [0.75]


def test_zero_timeout_allows_free_locks(monkeypatch, tmp_path, local_env):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0")
    get_settings.cache_clear()
    with tools._write_lock():
        with tools._write_lock():
            pass


def test_zero_timeout_refuses_a_busy_context_lock(monkeypatch, tmp_path, local_env):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0")
    get_settings.cache_clear()
    errors = []
    probe = _ObservedLock()
    monkeypatch.setattr(tools, "_context_init_lock", probe)

    def waiter():
        try:
            with tools._write_lock():
                errors.append("entered")
        except TimeoutError as exc:
            errors.append(str(exc))

    with tools._context_init_lock:
        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(_WAIT)
        assert not thread.is_alive()
    assert len(errors) == 1
    assert "context initialisation lock" in errors[0]
    assert probe.timeouts == [None, 0.0]


def test_initialized_reader_finishes_during_a_write(monkeypatch, tmp_path, local_env):
    from opencrab.mcp.tools._registry import _REGISTRY

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    context = {"ready": True}
    monkeypatch.setattr(tools, "_context", context)
    held, release, read_done = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def write(**kwargs):
        held.set()
        assert release.wait(_WAIT)
        return tools._get_context()

    def read():
        result = tools._get_context()
        read_done.set()
        return result

    monkeypatch.setitem(_REGISTRY, "pack_create", replace(_REGISTRY["pack_create"], fn=write))
    monkeypatch.setitem(_REGISTRY, "content_pack_list", replace(_REGISTRY["content_pack_list"], fn=read))

    def call(name, arguments):
        try:
            with principal_scope(Principal(user_id="actor", is_local=True, disabled=False)):
                assert tools.dispatch_tool(name, arguments) is context
        except BaseException as exc:  # noqa: BLE001 - 스레드 오류를 본문에서 단언한다.
            errors.append(exc)

    writer = threading.Thread(target=call, args=("pack_create", {"title": "title"}))
    reader = threading.Thread(target=call, args=("content_pack_list", {}))
    writer.start()
    try:
        assert held.wait(_WAIT)
        reader.start()
        assert read_done.wait(_WAIT)
        assert writer.is_alive()
    finally:
        release.set()
        writer.join(_WAIT)
        if reader.ident is not None:
            reader.join(_WAIT)
    assert errors == []
    assert not writer.is_alive() and not reader.is_alive()


def test_external_write_lock_timeout_releases_context_lock(monkeypatch, tmp_path, local_env):
    import subprocess
    import sys

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.1")
    get_settings.cache_clear()
    code = (
        "import sys; from opencrab.locking import write_lock; "
        "lock=write_lock(sys.argv[1]); lock.__enter__(); "
        "print('held', flush=True); sys.stdin.readline(); lock.__exit__(None,None,None)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(TimeoutError, match="write.lock") as caught:
            with tools._write_lock():
                pytest.fail("외부 쓰기 잠금과 겹쳐 실행됐다")
        assert type(caught.value) is WriteLockBusyError
        assert "context initialisation lock" not in str(caught.value)
    finally:
        holder.stdin.close()
        holder.wait(timeout=_WAIT)
    assert holder.returncode == 0
    acquired = []

    def retry():
        with tools._write_lock():
            acquired.append(True)

    thread = threading.Thread(target=retry)
    thread.start()
    thread.join(_WAIT)
    assert not thread.is_alive()
    assert acquired == [True]


def test_first_write_failure_releases_both_locks(
    tmp_path, monkeypatch, local_env, _context  # noqa: F811
):
    from tests.test_mcp_context_init_race import _FactoryRecorder, _install_factories

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    _install_factories(monkeypatch, _FactoryRecorder())
    attempts = []

    def graph(cfg):
        attempts.append(1)
        raise RuntimeError("factory failed")

    real = factory.make_graph_store
    monkeypatch.setattr(factory, "make_graph_store", graph)
    with principal_scope(Principal(user_id="actor", is_local=True, disabled=False)):
        with pytest.raises(RuntimeError, match="factory failed"):
            tools.dispatch_tool("ontology_add_node", {
                "space": "resource", "node_type": "Dataset", "node_id": "retry", "properties": {},
            })
    assert attempts == [1]
    assert tools._context == {}
    assert tools._context_init_owner is None
    monkeypatch.setattr(factory, "make_graph_store", real)
    results = []

    def retry():
        with tools._write_lock():
            results.append(tools._get_context())

    thread = threading.Thread(target=retry)
    thread.start()
    thread.join(_WAIT)
    assert not thread.is_alive()
    assert results and results[0] is tools._context


@pytest.mark.parametrize("name,arguments", [
    ("schema_pack_install", {"name": "../invalid"}),
    ("schema_pack_uninstall", {"name": "../invalid"}),
    ("harness_promotion_apply", {"package": {"package_id": "probe", "mission_id": "mission", "run_id": "run", "nodes": [], "edges": []}, "dry_run": True}),
])
def test_context_free_tools_do_not_initialize(monkeypatch, tmp_path, local_env, name, arguments):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()

    def unexpected():
        pytest.fail("컨텍스트가 필요 없는 도구가 초기화를 실행했다")

    monkeypatch.setattr(tools, "_get_context", unexpected)
    with principal_scope(Principal(user_id="actor", is_local=True, disabled=False)):
        result = tools.dispatch_tool(name, arguments)
        assert isinstance(result, dict)
        if name == "harness_promotion_apply":
            assert result["dry_run"] is True
            assert result["errors"] == []


@pytest.mark.parametrize("case", ["value", "no_principal", "hidden", "arguments"])
def test_rejected_calls_do_not_initialize(monkeypatch, tmp_path, local_env, case):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()

    def unexpected():
        pytest.fail("거부된 호출이 컨텍스트를 만들었다")

    monkeypatch.setattr(tools, "_get_context", unexpected)
    principal = Principal(user_id="actor", is_local=case != "hidden", disabled=False)
    if case == "no_principal":
        with pytest.raises(LookupError):
            tools.dispatch_tool("pack_create", {"title": "title"})
        return
    with principal_scope(principal):
        if case == "value":
            assert "error" in tools.dispatch_tool("pack_create", {"title": "title", "pack_id": ""})
        elif case == "hidden":
            with pytest.raises(tools.UnknownToolError):
                tools.dispatch_tool("schema_pack_install", {"name": "probe"})
        else:
            with pytest.raises(tools.ToolArgumentError):
                tools.dispatch_tool("pack_create", {"unexpected": True})
