"""#933, #943 -- the REST server ends by itself after a stop signal.

The first part runs the real servers as child processes on synthetic stores and
sends SIGTERM. The second part checks, in this process, which requests keep the
stores open (#933) and which lifetime lock waits a stop ends (#943).
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import http.client
import json
import logging
import os
import re
import signal
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.api import main as api
from opencrab import locking
from opencrab.mcp import http_app as http_mod
from opencrab.mcp import tools as tools_mod
from tests.test_factory_single_file import _authorized_and_pointed
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    _EXIT_BOUND,
    _WAIT,
    clean_state,
    embedding,
    serve,
)
from tests.test_single_mode_auth_lock_order import _add_token

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CUT = "still running after the graceful timeout"
_LIFETIME = "single.db.lifetime.lock"

# ``python -m apps.api.main`` on the loopback address and the port of the harness (its last
# argument). The other arguments of ``uvicorn.run`` stay.
_REST_ENTRY = ("-c", (
    "import os, runpy, sys, uvicorn; "
    "os.environ['PORT'] = sys.argv[-1]; "
    "run = uvicorn.run; "
    "uvicorn.run = lambda app, **k: run(app, **{**k, 'host': '127.0.0.1'}); "
    "runpy.run_module('apps.api.main', run_name='__main__')"
))


# ---------------------------------------------------------------------------
# SIGTERM on the real servers
# ---------------------------------------------------------------------------


def _ingest_later(server) -> dict:
    out: dict = {}

    def run() -> None:
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=_WAIT * 4)
        try:
            with contextlib.closing(conn):
                conn.request("POST", "/api/ingest", json.dumps({"text": "sentinel933 text", "source_id": "s-933"}), {
                    "authorization": f"Bearer {server.secret}", "content-type": "application/json",
                })
                resp = conn.getresponse()
                out["status"], out["body"] = resp.status, resp.read()
        except Exception as exc:  # noqa: BLE001 -- a cut connection is an outcome
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    server._threads.append(thread)
    return out


def test_sigterm_ends_the_rest_server_while_a_request_runs(serve, embedding):  # noqa: F811
    server = serve(entry=_REST_ENTRY, PYTHONPATH=str(_REPO_ROOT), MCP_HTTP_SHUTDOWN_TIMEOUT="2")
    embedding.hold.set()
    answer = _ingest_later(server)
    server.until(embedding.entered.is_set, "embedding request")
    server.stop()  # the embedding answer is still held here

    log = server.text()
    assert server.proc.returncode == -signal.SIGTERM
    named = [line.split(_CUT, 1)[1] for line in log.splitlines() if _CUT in line]
    assert len(named) == 1 and re.fullmatch(r": POST /api/ingest \(\d+\.\ds\); stores stay open", named[0]), log[-3000:]
    assert "sentinel933" not in log
    assert "status" not in answer and isinstance(answer["error"], (http.client.HTTPException, OSError)), answer


def test_a_rest_request_that_ends_in_time_is_answered(serve, embedding):  # noqa: F811
    server = serve(entry=_REST_ENTRY, PYTHONPATH=str(_REPO_ROOT))
    embedding.hold.set()
    answer = _ingest_later(server)
    server.until(embedding.entered.is_set, "embedding request")
    server.proc.send_signal(signal.SIGTERM)
    server.until(lambda: "Shutting down" in server.text(), "shutdown")
    embedding.release.set()
    server.proc.wait(_EXIT_BOUND)
    server._threads[-1].join(_WAIT)

    assert answer.get("status") == 200, answer
    assert _CUT not in server.text()


@pytest.mark.parametrize("surface", ["mcp_http", "rest"])
def test_sigterm_ends_a_server_whose_startup_waits_for_the_lifetime_lock(
    surface, serve, embedding, tmp_path, monkeypatch,  # noqa: F811
):
    """A restore holds this lock. The default ``WRITE_LOCK_TIMEOUT`` is far above ``_EXIT_BOUND``."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    embedding.dim = 4
    secret = _add_token(built.root, built.owner)
    options = {"entry": _REST_ENTRY, "PYTHONPATH": str(_REPO_ROOT)} if surface == "rest" else {}
    with (built.root / _LIFETIME).open("ab") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        server = serve(
            built.root, secret, ready="Waiting for application startup",
            SINGLE_SQLITE_FILE=str(built.root / "single.db"), **options,
        )
        server.until(lambda: server.has_open(_LIFETIME), "lifetime lock wait")
        server.stop()  # the lock is still held here
    log = server.text()
    assert "Application startup complete" not in log
    assert "LifetimeLockWaitCancelledError" in log, log[-3000:]


# ---------------------------------------------------------------------------
# #933 -- which requests keep the stores open
# ---------------------------------------------------------------------------


@pytest.fixture
def running(clean_state, monkeypatch):  # noqa: F811
    """An empty table of running calls, and the order in which the contexts close."""
    monkeypatch.setattr(http_mod, "_running", {})
    monkeypatch.setattr(http_mod, "_cut", [])
    closed: list[str] = []
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: closed.append("mcp"))
    monkeypatch.setattr(api, "_close_context", lambda ctx: closed.append(ctx))
    monkeypatch.setattr(api, "refuse_unready_folder", lambda cfg: None)
    monkeypatch.setattr(api, "_build_context", lambda: SimpleNamespace(sql=None, graph=None, records=api._RecordQueue()))
    monkeypatch.setattr(api, "assert_registry_covers_graph", lambda *a: None)
    return closed


async def _call(method: str, path: str, *, app=api.app, reading: asyncio.Event | None = None) -> list:
    """Send one request to the ASGI app. ``reading`` is set when the app waits for a body that never comes."""
    sent: list = []

    async def receive():
        if reading is not None:
            reading.set()
            await asyncio.Event().wait()
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"content-type", b"application/json")], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 2),
    }, receive, send)
    return sent


_VISIBILITY = ("POST", "/api/packs/sentinel-pack/visibility")
_VISIBILITY_CUT = f"1 call(s) {_CUT}: POST /api/packs/{{pack_id}}/visibility ("


def test_a_cancelled_rest_request_keeps_every_store_open_while_its_thread_runs(running, monkeypatch, caplog):
    """The log names the route, not the path. The next lifespan closes its stores: the entry is gone."""
    entered, release = threading.Event(), threading.Event()

    def held_dependency():
        entered.set()
        release.wait(_WAIT)
        raise RuntimeError("the thread is over")

    monkeypatch.setitem(api.app.dependency_overrides, api.get_context, held_dependency)
    lifespan = SimpleNamespace(state=SimpleNamespace())

    async def run() -> None:
        async with api.lifespan(lifespan):
            task = asyncio.create_task(_call(*_VISIBILITY))
            await asyncio.to_thread(entered.wait, _WAIT)
            task.cancel()
            for _ in range(20):  # let the cancellation reach every layer
                await asyncio.sleep(0)
        try:
            assert running == []
            assert _VISIBILITY_CUT in caplog.text
        finally:
            release.set()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await task
        async with api.lifespan(lifespan):
            pass
        assert running == [lifespan.state.context, "mcp"]

    with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
        asyncio.run(run())
    assert "sentinel-pack" not in caplog.text


@pytest.mark.parametrize("stopping", [True, False])
def test_a_request_that_ends_by_cancellation_counts_only_while_the_server_stops(
    stopping, running, monkeypatch, caplog
):
    """No thread runs here: the body never came. A stopping server cancels only at its timeout.

    The next server of this process closes its stores in both cases.
    """
    # The app reads the body only after the token check (#1285).
    monkeypatch.setitem(api.app.dependency_overrides, api.require_auth, lambda: None)

    async def run() -> None:
        async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
            reading = asyncio.Event()
            task = asyncio.create_task(_call(*_VISIBILITY, reading=reading))
            await asyncio.wait_for(reading.wait(), _WAIT)
            if stopping:
                http_mod._begin_shutdown()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
        asyncio.run(run())
    assert (_VISIBILITY_CUT in caplog.text) is stopping
    assert len(running) == (0 if stopping else 2)
    running.clear()
    caplog.clear()

    async def next_server() -> None:
        async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
            pass

    asyncio.run(next_server())
    assert len(running) == 2
    assert _CUT not in caplog.text


def test_a_refused_startup_closes_the_stores(running, monkeypatch):
    def refuse(*args):
        raise RuntimeError("probe")

    monkeypatch.setattr(api, "assert_registry_covers_graph", refuse)
    app = SimpleNamespace(state=SimpleNamespace())

    async def run() -> None:
        async with api.lifespan(app):
            pytest.fail("the app started")

    with pytest.raises(RuntimeError):
        asyncio.run(run())
    assert running == [app.state.context, "mcp"]


def test_a_request_without_a_route_shows_no_path():
    assert http_mod._running_label({"method": "GET", "path": "/sentinel"}) == "unrouted request"


@pytest.mark.parametrize(("path", "counted"), [("/api/status", 1), ("/mcp", 0), ("/mcp/", 0)])
def test_a_request_counts_once(path, counted, running):  # noqa: ARG001
    """The pool counts the tool calls of /mcp by their own names."""
    seen: list[int] = []

    async def inner(scope, receive, send):  # noqa: ARG001
        seen.append(len(http_mod._running))

    asyncio.run(_call("POST", path, app=http_mod.RunningRequests(inner)))
    assert seen == [counted]
    assert http_mod._running == {}


def test_a_running_mcp_call_keeps_the_rest_stores_open(running, caplog):
    started, release = threading.Event(), threading.Event()
    thread = threading.Thread(
        target=http_mod._run_call, args=("write:probe", lambda: (started.set(), release.wait(_WAIT)))
    )

    async def run() -> None:
        async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
            thread.start()
            await asyncio.to_thread(started.wait, _WAIT)

    try:
        with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
            asyncio.run(run())
    finally:
        release.set()
        thread.join(_WAIT)
    assert running == []
    assert f"1 call(s) {_CUT}: write:probe (" in caplog.text


@pytest.mark.parametrize("ending", ["answer", "error"])
def test_ended_rest_requests_let_the_stores_close(ending, running, monkeypatch, caplog):
    """The REST context closes first, then the /mcp context."""
    if ending == "error":
        def failing_dependency():
            raise RuntimeError("probe")

        monkeypatch.setitem(api.app.dependency_overrides, api.get_context, failing_dependency)
    app = SimpleNamespace(state=SimpleNamespace())

    async def run() -> None:
        async with api.lifespan(app):
            if ending == "error":
                with pytest.raises(RuntimeError, match="probe"):  # uvicorn turns it into a 500
                    await _call("GET", "/api/status")
            else:
                assert (await _call("GET", "/healthz"))[0]["status"] == 200
            assert running == []

    with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
        asyncio.run(run())
    assert running == [app.state.context, "mcp"]
    assert _CUT not in caplog.text


def test_a_blocked_rest_cleanup_has_a_limit(running, monkeypatch, caplog):
    """The BM25 worker wait of the REST context has no limit of its own (#568).

    When it ends after the limit, the tool context can belong to the next server.
    """
    release = threading.Event()
    closers: list[threading.Thread] = []

    def blocked(ctx) -> None:  # noqa: ARG001
        closers.append(threading.current_thread())
        release.wait(_WAIT)

    monkeypatch.setattr(api, "_close_context", blocked)
    monkeypatch.setattr(http_mod, "_CLEANUP_SECONDS", 0.1)

    async def run() -> None:
        async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
            pass

    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
            asyncio.run(run())
        assert time.monotonic() - started < _WAIT / 2
        assert running == []
    finally:
        release.set()
        for thread in closers:
            thread.join(_WAIT)
    assert "store cleanup still running" in caplog.text
    assert running == []


# ---------------------------------------------------------------------------
# #943 -- which lifetime lock waits a stop ends
# ---------------------------------------------------------------------------


@pytest.fixture
def busy_lifetime(tmp_path, clean_state):  # noqa: F811
    with (tmp_path / _LIFETIME).open("ab") as holder:
        os.chmod(holder.name, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)
        yield tmp_path
    locking.cancel_write_lock_waits(False)


def test_a_stop_ends_a_lifetime_lock_wait(busy_lifetime, monkeypatch):
    outcome: list[BaseException] = []
    waiting = threading.Event()

    def poll(seconds: float) -> None:
        waiting.set()  # the lock was busy once
        time.sleep(seconds)

    monkeypatch.setattr(locking, "sleep", poll)

    def wait() -> None:
        try:
            locking.release_file_lock(
                locking.acquire_file_lock(_LIFETIME, str(busy_lifetime), shared=True, timeout=_WAIT)
            )
        except TimeoutError as exc:
            outcome.append(exc)

    thread = threading.Thread(target=wait)
    thread.start()
    assert waiting.wait(_WAIT)
    assert outcome == []
    locking.cancel_write_lock_waits()
    thread.join(_WAIT / 3)
    assert not thread.is_alive()
    assert type(outcome[0]) is locking.LifetimeLockWaitCancelledError
    assert "write.lock" not in str(outcome[0])


def test_a_stop_does_not_cut_a_lifetime_wait_under_another_lock(busy_lifetime):
    locking.cancel_write_lock_waits()
    with locking.file_lock("other.lock", str(busy_lifetime)), pytest.raises(TimeoutError) as info:
        locking.acquire_file_lock(_LIFETIME, str(busy_lifetime), shared=True, timeout=0.2)
    assert type(info.value) is TimeoutError


@pytest.mark.parametrize(("name", "shared"), [(_LIFETIME, False), ("other.lock", True)])
def test_a_stop_ends_no_other_handle_lock_wait(name, shared, tmp_path, clean_state):  # noqa: F811
    """A restore takes the lifetime lock exclusively."""
    with (tmp_path / name).open("ab") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        locking.cancel_write_lock_waits()
        with pytest.raises(TimeoutError) as info:
            locking.acquire_file_lock(name, str(tmp_path), shared=shared, timeout=0.2)
    assert type(info.value) is TimeoutError


def test_a_stop_does_not_refuse_a_free_lifetime_lock(tmp_path, clean_state):  # noqa: F811
    locking.cancel_write_lock_waits()
    locking.release_file_lock(locking.acquire_file_lock(_LIFETIME, str(tmp_path), shared=True, timeout=0.2))
