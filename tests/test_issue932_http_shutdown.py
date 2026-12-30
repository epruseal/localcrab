"""#932, #590 -- the MCP server ends by itself after a stop signal.

The first part runs the real ``opencrab serve --transport http`` as a child
process and sends SIGTERM. The second part checks the cleanup order, the lock
wait and the batch stop in this process.

A wait bound here is a termination condition of the harness. The exception is
``_EXIT_BOUND``: it is the claim of the test. It is far below
``WRITE_LOCK_TIMEOUT`` (120 seconds), which is how long the unfixed server waits,
and below the default ``MCP_HTTP_SHUTDOWN_TIMEOUT``.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import http.client
import io
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab import locking
from opencrab.auth import bootstrap_local_user
from opencrab.mcp import http_app as http_mod
from opencrab.mcp import tools as tools_mod
from opencrab.mcp.server import MCPServer
from opencrab.ontology.query import HybridQuery
from opencrab.stores.sql_store import SQLStore

_WAIT = 30.0
_EXIT_BOUND = 40.0
_CLOSED = "MCP shutdown: BM25 worker stopped and stores closed"
# uvicorn logs "Application startup complete" before it opens the port.
_LISTENING = "Uvicorn running on"


# ---------------------------------------------------------------------------
# Child process harness
# ---------------------------------------------------------------------------


class _Embedding(BaseHTTPRequestHandler):
    """An OpenAI style embedding endpoint. A test can hold its answers."""

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        if self.server.hold.is_set():
            self.server.entered.set()
            self.server.release.wait(_WAIT * 2)
        payload = {"data": [{"index": i, "embedding": [0.1] * self.server.dim} for i, _ in enumerate(texts)]}
        self._answer(json.dumps(payload).encode())

    def do_GET(self):  # noqa: N802
        self._answer(b"{}")

    def _answer(self, out: bytes) -> None:
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    def log_message(self, *args):  # noqa: ARG002
        pass


@pytest.fixture
def embedding():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Embedding)
    server.daemon_threads = True
    server.dim = 8
    server.hold, server.entered, server.release = threading.Event(), threading.Event(), threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(_WAIT)


def _five_files(tmp_path) -> tuple[Path, str]:
    data = tmp_path / "data"
    data.mkdir()
    sql = SQLStore(f"sqlite:///{data}/opencrab.db")
    try:
        return data, bootstrap_local_user(sql)[1]
    finally:
        sql.close()


class _Served:
    def __init__(
        self, tmp_path, embedding, data: Path, secret: str, *,
        ready: str = _LISTENING, entry: tuple[str, ...] = ("-m", "opencrab.cli"), **env: str,
    ) -> None:
        self.data, self.secret = data, secret
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.log = tmp_path / f"server-{self.port}.log"
        dropped = ("OPENCRAB_", "LOCAL_", "MCP_", "OPENAI_", "EMBED", "VECTOR_", "SINGLE_", "WRITE_LOCK")
        self._handle = self.log.open("wb")
        self.proc = subprocess.Popen(
            [sys.executable, *entry, "serve", "--transport", "http",
             "--host", "127.0.0.1", "--port", str(self.port)],
            stdout=self._handle, stderr=self._handle, cwd=str(tmp_path),
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith(dropped)},
                "HOME": str(tmp_path), "PYTHONUNBUFFERED": "1", "LOCALCRAB_ENV_FILE": os.devnull,
                "STORAGE_MODE": "sqlite", "LOCAL_DATA_DIR": str(self.data), "LOG_LEVEL": "INFO",
                "EMBEDDING_BACKEND": "openai", "VECTOR_BACKEND": "sqlite-vec", "EMBED_DIM": str(embedding.dim),
                "OPENAI_API_BASE": f"http://127.0.0.1:{embedding.server_port}/v1", "OPENAI_TIMEOUT": "100",
                "OPENCRAB_WARM_START": "0",
                **env,
            },
        )
        self._threads: list[threading.Thread] = []
        try:
            self.until(lambda: ready in self.text(), "startup", 90.0)
        except BaseException:
            self.close()  # the fixture does not know this server yet
            raise

    def text(self) -> str:
        return self.log.read_text(errors="replace")

    def until(self, pred, what: str, timeout: float = _WAIT) -> None:
        deadline = time.monotonic() + timeout
        while not pred():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"no {what}: {self.text()[-3000:]}")
            time.sleep(0.02)

    def polls_write_lock(self) -> bool:
        return self.has_open("write.lock")

    def has_open(self, name: str) -> bool:
        """True while the process has the lock file open: it holds it or waits for it."""
        fds = Path(f"/proc/{self.proc.pid}/fd")
        if not fds.exists():  # no procfs: give the server time instead
            time.sleep(3.0)
            return True
        for fd in fds.iterdir():
            with contextlib.suppress(OSError):
                if os.readlink(fd).endswith(name):
                    return True
        return False

    def post(self, body: Any, conn: http.client.HTTPConnection | None = None):
        conn = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=_WAIT * 4)
        conn.request("POST", "/mcp", json.dumps(body), {
            "authorization": f"Bearer {self.secret}", "content-type": "application/json",
        })
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read() or b"null")

    def post_later(self, body: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}

        def run() -> None:
            try:
                out["status"], out["body"] = self.post(body)
            except Exception as exc:  # noqa: BLE001 -- a cut connection is an outcome
                out["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self._threads.append(thread)
        return out

    def stop(self) -> float:
        """Send SIGTERM. Return the seconds until the process ended by itself."""
        started = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(_EXIT_BOUND)
        except subprocess.TimeoutExpired:
            pytest.fail(f"still running {_EXIT_BOUND:.0f}s after SIGTERM: {self.text()[-3000:]}")
        for thread in self._threads:
            thread.join(_WAIT)
        return time.monotonic() - started

    def nodes(self) -> set[str]:
        with contextlib.closing(sqlite3.connect(self.data / "graph.db")) as conn:
            return {row[0] for row in conn.execute("SELECT node_id FROM graph_nodes")}

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(_WAIT)
        self._handle.close()


@pytest.fixture
def serve(tmp_path, embedding):
    servers: list[_Served] = []

    def start(data: Path | None = None, secret: str = "", **options: Any) -> _Served:
        if data is None:
            data, secret = _five_files(tmp_path)
        servers.append(_Served(tmp_path, embedding, data, secret, **options))
        return servers[-1]

    yield start
    for server in servers:
        server.close()
        print(f"--- {server.log.name}\n{server.text()[-3000:]}")  # pytest shows it for a failed test


def _node(n: int) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0", "id": n, "method": "tools/call",
        "params": {"name": "ontology_add_node", "arguments": {
            "space": "resource", "node_type": "Document", "node_id": f"doc-{n}",
            "properties": {"title": f"title {n}", "text": f"text {n}"},
        }},
    }


# ---------------------------------------------------------------------------
# SIGTERM on the real server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_sigterm_ends_the_server_while_writes_wait_for_a_busy_write_lock(serve, batch):
    """The deadlock of #932: the holder of write.lock waits for the server to end."""
    server = serve()
    status, first = server.post(_node(0))
    assert status == 200 and "isError" not in first["result"], first
    idle = http.client.HTTPConnection("127.0.0.1", server.port, timeout=_WAIT)
    assert server.post({"jsonrpc": "2.0", "id": 9, "method": "ping"}, idle)[0] == 200

    with (server.data / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        if batch:
            answers = [server.post_later([_node(1), _node(2)])]
        else:
            answers = [server.post_later(_node(1)), server.post_later(_node(2))]
        # One write polls the lock. The other one waits behind it, in whatever
        # order they came. Give it time to pass the token check.
        server.until(server.polls_write_lock, "write.lock wait")
        time.sleep(1.0)
        assert not any(answers), answers
        server.stop()  # the lock is still held here

    log = server.text()
    assert _CLOSED in log, log[-3000:]
    if batch:
        assert answers[0]["status"] == 200, answers
        waited, skipped = answers[0]["body"]
        assert "was not run" in skipped["error"]["message"]
    else:
        polled, queued = sorted(answers, key=lambda a: a["status"])
        assert (polled["status"], queued["status"]) == (200, 503), answers
        waited = polled["body"]
    assert waited["result"]["isError"] is True
    assert "WriteLockWaitCancelledError: the write did not start; send it again" in waited["result"]["content"][0]["text"]
    assert not {"doc-1", "doc-2"} & server.nodes()
    idle.close()


def test_a_running_write_completes_before_the_server_ends(serve, embedding):
    server = serve()
    assert server.post(_node(0))[0] == 200
    embedding.hold.set()
    running = server.post_later(_node(1))
    server.until(embedding.entered.is_set, "embedding request")
    threading.Timer(2.0, embedding.release.set).start()
    server.stop()

    assert running.get("status") == 200, running
    assert "isError" not in running["body"]["result"], running
    assert "doc-1" in server.nodes()
    assert _CLOSED in server.text()


# The write of doc-1 stops for good inside its unit of work, after its last row.
_HELD_UNIT = """
import pathlib, sys, time
from opencrab.stores.sqlite_vec_store import SqliteVecStore

real = SqliteVecStore.upsert_precomputed

def held(self, *args, **kwargs):
    out = real(self, *args, **kwargs)
    if "doc-1" in repr((args, kwargs)):
        pathlib.Path("inside-unit").touch()
        time.sleep(600)
    return out

SqliteVecStore.upsert_precomputed = held
from opencrab.cli import main
main(sys.argv[1:])
"""


def _tables_with(db: Path, text: str) -> set[str]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL%'"
        )]
        return {n for n in names if any(text in repr(row) for row in conn.execute(f'SELECT * FROM "{n}"'))}


def test_an_ingest_past_the_deadline_is_named_rolled_back_and_resumable(serve, embedding, tmp_path, monkeypatch):
    """Each ingest item is one unit of work in single-file mode.

    The item before the cut stays whole, the item that was cut leaves no row, the
    client gets no answer that reads as a success, and a resend completes it.
    """
    from tests.test_factory_single_file import _authorized_and_pointed
    from tests.test_single_mode_auth_lock_order import _add_token

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    embedding.dim = 4
    secret, single = _add_token(built.root, built.owner), built.root / "single.db"
    ingest = {
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "pack_ingest", "arguments": {
            "pack_id": built.pack_id, "text": "source text", "source_id": "source-1",
            "nodes": [_node(n)["params"]["arguments"] for n in (0, 1)],
        }},
    }
    server = serve(
        built.root, secret, entry=("-c", _HELD_UNIT),
        SINGLE_SQLITE_FILE=str(single), MCP_HTTP_SHUTDOWN_TIMEOUT="2",
    )
    answer = server.post_later([ingest, _node(2)])
    server.until((tmp_path / "inside-unit").exists, "unit of work")
    server.stop()

    log = server.text()
    # The item that runs is named, not the batch around it.
    assert "1 call(s) still running after the graceful timeout: write:pack_ingest (" in log, log[-3000:]
    assert _CLOSED not in log
    assert "status" not in answer and isinstance(answer["error"], (http.client.HTTPException, OSError)), answer
    whole = _tables_with(single, "doc-0")
    assert whole >= {"graph_nodes", "doc_nodes"}
    for missing in ("doc-1", "doc-2", "source-1"):
        assert _tables_with(single, missing) == set()

    status, resent = serve(built.root, secret, SINGLE_SQLITE_FILE=str(single)).post(ingest)
    assert status == 200 and "isError" not in resent["result"], resent
    assert _tables_with(single, "doc-1") == whole
    assert _tables_with(single, "source-1")


# The first query builds the ANN cache and stops between two parts of its row file (#956).
_HELD_ANN_FILE = """
import os, pathlib, sys, time
from opencrab.stores import _ann_rows, sqlite_vec_store

sqlite_vec_store._PACK_KNN_MAX = 0
sqlite_vec_store.SqliteVecStore._ANN_FILE_MIN_ROWS = 1
real = _ann_rows.AnnFileWriter.append

def held(self, *args):
    out = real(self, *args)
    pathlib.Path("inside-ann-file").touch()
    time.sleep(float(os.environ["TEST_HELD_SECONDS"]))
    return out

_ann_rows.AnnFileWriter.append = held
from opencrab.cli import main
main(sys.argv[1:])
"""


@pytest.mark.parametrize("held", ["2", "600"], ids=["ends_in_time", "past_the_deadline"])
def test_sigterm_while_the_first_query_writes_the_ann_row_file(serve, tmp_path, held):
    """#956: the file is part of the query call, so the call deadline covers it. A cut call leaves no
    file under the published name, and the next server answers."""
    options = {"VECTOR_ANN": "binary", "TEST_HELD_SECONDS": held, "MCP_HTTP_SHUTDOWN_TIMEOUT": "10"}
    question = {
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "ontology_query", "arguments": {"question": "text 0"}},
    }
    server = serve(entry=("-c", _HELD_ANN_FILE), **options)
    assert server.post(_node(0))[0] == 200
    answer = server.post_later(question)
    server.until((tmp_path / "inside-ann-file").exists, "row file write")
    server.stop()

    names = [p.name for p in server.data.iterdir() if ".anncache" in p.name]
    if held == "2":
        assert answer.get("status") == 200 and "isError" not in answer["body"]["result"], answer
        assert "doc-0" in json.dumps(answer["body"])
        assert _CLOSED in server.text()
        assert len(names) == 1 and names[0].endswith(".anncache"), names
    else:
        assert "status" not in answer, answer
        assert len(names) == 1 and ".anncache.tmp-" in names[0], names
    again = serve(server.data, server.secret, entry=("-c", _HELD_ANN_FILE), **{**options, "TEST_HELD_SECONDS": "0"})
    status, body = again.post(question)
    assert status == 200 and "doc-0" in json.dumps(body), body
    assert ("code=ann_cache_loaded" in again.text()) == (held == "2")


def test_sigterm_ends_a_server_whose_startup_waits_for_write_lock(serve, tmp_path):
    data, secret = _five_files(tmp_path)
    with (data / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        server = serve(data, secret, ready="Waiting for application startup")
        server.until(server.polls_write_lock, "write.lock wait")
        assert "Application startup complete" not in server.text()
        server.stop()
    assert "Application startup complete" not in server.text()
    assert "StoreBootstrapLockTimeoutError" in server.text()


# ---------------------------------------------------------------------------
# #590 -- the worker ends before a store closes
# ---------------------------------------------------------------------------


class _Store:
    def __init__(self, name: str, closed: list[tuple[str, bool]], worker) -> None:
        self._name, self._closed, self._worker = name, closed, worker

    def close(self) -> None:
        self._closed.append((self._name, self._worker().is_alive()))


@pytest.fixture
def blocked_worker(monkeypatch):
    """An MCP context whose BM25 worker is in the middle of a store read."""
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    entered, release = threading.Event(), threading.Event()

    def observe(self, doc_store):  # noqa: ARG001
        entered.set()
        release.wait(_WAIT)
        raise RuntimeError("the read is over")

    from opencrab.ontology import query as query_mod

    monkeypatch.setattr(query_mod._Bm25CacheWorker, "_observe", observe)
    hybrid = HybridQuery(MagicMock(), MagicMock(), doc_store=object())
    closed: list[tuple[str, bool]] = []
    stores = {n: _Store(n, closed, lambda: hybrid._bm25_worker) for n in ("graph", "vector", "docs", "sql", "billing")}
    context = {
        **{n: stores[n] for n in ("graph", "vector", "docs", "sql")},
        "hybrid": hybrid, "billing": SimpleNamespace(_sql=stores["billing"]),
    }
    monkeypatch.setattr(tools_mod, "_context", context)
    hybrid._bm25.invalidate()
    assert entered.wait(_WAIT), "the worker never read the store"
    try:
        yield SimpleNamespace(hybrid=hybrid, closed=closed, release=release, context=context)
    finally:
        release.set()
        hybrid.shutdown_bm25(_WAIT)


def test_close_context_closes_the_stores_after_the_worker_ends(blocked_worker, monkeypatch):
    in_second_wait = threading.Event()
    real_join = blocked_worker.hybrid._bm25_join

    def join(timeout=None):
        in_second_wait.set()
        real_join(timeout)

    monkeypatch.setattr(blocked_worker.hybrid, "_bm25_join", join)
    result: list[Any] = []
    closer = threading.Thread(target=lambda: result.append(tools_mod.close_context(_WAIT)))
    closer.start()
    try:
        assert in_second_wait.wait(_WAIT), "close_context did not wait for the worker"
        assert blocked_worker.closed == []
    finally:
        blocked_worker.release.set()
        closer.join(_WAIT)
    assert result == [True]
    # Newest first, and the worker was dead at every close.
    assert blocked_worker.closed == [(n, False) for n in ("billing", "sql", "docs", "vector", "graph")]
    assert tools_mod._context == {}


def test_close_context_leaves_the_stores_open_under_a_live_worker(blocked_worker, monkeypatch):
    real = blocked_worker.hybrid.shutdown_bm25
    monkeypatch.setattr(blocked_worker.hybrid, "shutdown_bm25", lambda timeout=0.05: real(timeout))
    assert tools_mod.close_context(0.05) is False
    assert blocked_worker.closed == []
    assert tools_mod._context is blocked_worker.context


def test_close_context_without_a_context_does_nothing(monkeypatch):
    monkeypatch.setattr(tools_mod, "_context", {})
    assert tools_mod.close_context(0.1) is None


def test_close_context_closes_a_shared_billing_store_once(monkeypatch):
    sql = MagicMock()
    monkeypatch.setattr(tools_mod, "_context", {"sql": sql, "billing": SimpleNamespace(_sql=sql)})
    assert tools_mod.close_context(0.1) is True
    sql.close.assert_called_once_with()


def test_a_failed_close_is_reported_without_the_error_text(monkeypatch, caplog):
    graph, sql = MagicMock(), MagicMock()
    sql.close.side_effect = RuntimeError("driver text with a value")
    monkeypatch.setattr(tools_mod, "_context", {"graph": graph, "sql": sql})
    with caplog.at_level(logging.INFO):
        http_mod._close_mcp_stores()
    graph.close.assert_called_once_with()
    assert "Failed to close MagicMock during context cleanup: RuntimeError" in caplog.text
    assert "driver text" not in caplog.text
    assert _CLOSED not in caplog.text


@pytest.mark.parametrize("failed", [True, False])
def test_rest_close_checks_all_stores_before_reporting_success(monkeypatch, caplog, failed):
    """한 저장소가 실패해도 나머지를 닫고 오류 원문과 잘못된 완료 기록을 남기지 않는다."""
    ctx = MagicMock()
    order = []
    for store in ("graph", "docs", "vector", "sql"):
        getattr(ctx, store).close.side_effect = lambda name=store: order.append(name)
    if failed:
        error = sqlite3.OperationalError("private value")
        error.sqlite_errorname = "SQLITE_BUSY"

        def fail():
            order.append("graph")
            raise error

        ctx.graph.close.side_effect = fail
    mcp = MagicMock()
    mcp.close.side_effect = lambda: order.append("mcp")

    async def run():
        async with _lifespan("rest", monkeypatch, lambda: ctx):
            monkeypatch.setattr(tools_mod, "_context", {"sql": mcp})

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    for store in (ctx.graph, ctx.docs, ctx.vector, ctx.sql, mcp):
        store.close.assert_called_once_with()
    assert order == ["graph", "docs", "vector", "sql", "mcp"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "close" in r.getMessage()]
    expected = "Failed to close MagicMock during context cleanup: OperationalError [SQLITE_BUSY]"
    assert warnings == ([expected] if failed else [])
    assert "private value" not in caplog.text
    assert (_CLOSED in caplog.text) == (not failed)


@pytest.fixture
def server_handler():
    """Stand in for the SIGTERM handler that uvicorn installs before startup."""
    seen: list[tuple[int, bool, bool]] = []

    def handler(sig, frame):  # noqa: ARG001
        seen.append((sig, http_mod._stopping, locking._write_lock_waits_cancelled))

    original = signal.signal(signal.SIGTERM, handler)
    try:
        yield SimpleNamespace(handler=handler, seen=seen)
        assert signal.getsignal(signal.SIGTERM) is handler
    finally:
        signal.signal(signal.SIGTERM, original)
        http_mod._stopping = False
        locking.cancel_write_lock_waits(False)


def _lifespan(surface: str, monkeypatch, at_startup):
    """The lifespan of one app. ``at_startup`` runs in place of the store builds."""
    monkeypatch.setattr(tools_mod, "_context", {})
    monkeypatch.setattr("opencrab.pack.read_scope.assert_registry_covers_graph", lambda *a: None)
    if surface == "mcp_http":
        monkeypatch.setattr("opencrab.stores.factory.refuse_unready_folder", lambda cfg: None)
        monkeypatch.setattr("opencrab.stores.factory.make_sql_store", lambda cfg: at_startup())
        monkeypatch.setattr("opencrab.stores.factory.make_graph_store", lambda cfg: None)
        return http_mod._startup_registry_check(SimpleNamespace())
    import apps.api.main as api

    monkeypatch.setattr(api, "refuse_unready_folder", lambda cfg: None)
    monkeypatch.setattr(api, "assert_registry_covers_graph", lambda *a: None)
    monkeypatch.setattr(api, "_build_context", lambda: at_startup() or SimpleNamespace(sql=None, graph=None, records=api._RecordQueue()))
    return api.lifespan(SimpleNamespace(state=SimpleNamespace()))


@pytest.mark.parametrize("surface", ["mcp_http", "rest"])
def test_a_stop_signal_during_startup_reaches_the_flags(surface, monkeypatch, server_handler):
    lifespan = _lifespan(surface, monkeypatch, lambda: signal.raise_signal(signal.SIGTERM))

    async def run() -> None:
        async with lifespan:
            pass

    asyncio.run(run())
    assert server_handler.seen == [(signal.SIGTERM, True, True)]


def test_a_stop_signal_before_the_scope_is_not_lost(server_handler, monkeypatch):
    """uvicorn catches signals before it starts the lifespan. It then only sets a flag."""
    class Server:
        should_exit = True

        def handle_exit(self, sig, frame):  # noqa: ARG002
            pass

    monkeypatch.setattr(tools_mod, "_context", {})
    signal.signal(signal.SIGTERM, Server().handle_exit)

    async def run() -> None:
        async with http_mod.mcp_shutdown_scope():
            assert http_mod._stopping and locking._write_lock_waits_cancelled

    asyncio.run(run())
    signal.signal(signal.SIGTERM, server_handler.handler)


@pytest.mark.parametrize("surface", ["mcp_http", "rest"])
def test_both_apps_close_the_mcp_context_at_lifespan_shutdown(surface, monkeypatch):
    calls: list[float] = []

    def close(timeout: float) -> None:
        assert http_mod._stopping, "a call can start under the cleanup"
        calls.append(timeout)

    monkeypatch.setattr(tools_mod, "close_context", close)
    lifespan = _lifespan(surface, monkeypatch, lambda: None)

    async def run() -> None:
        async with lifespan:
            assert calls == []

    asyncio.run(run())
    assert calls == [tools_mod.CONTEXT_CLOSE_SECONDS]
    # No signal came, so the host process can start the next app.
    assert not http_mod._stopping and not locking._write_lock_waits_cancelled


def test_stdio_server_closes_the_context_at_eof(monkeypatch):
    calls: list[float] = []
    monkeypatch.setattr("opencrab.mcp.server.close_context", lambda timeout: calls.append(timeout))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    MCPServer().run()
    assert calls == [tools_mod.CONTEXT_CLOSE_SECONDS]


# ---------------------------------------------------------------------------
# Stop signal, running calls and cleanup limits in this process
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_state():
    yield
    http_mod._stopping = False
    locking.cancel_write_lock_waits(False)


def test_a_running_call_keeps_the_stores_open(clean_state, monkeypatch, caplog):
    calls: list[float] = []
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: calls.append(timeout))
    started, release = threading.Event(), threading.Event()
    thread = threading.Thread(
        target=http_mod._run_call, args=("read:probe", lambda: (started.set(), release.wait(_WAIT)))
    )
    thread.start()
    try:
        assert started.wait(_WAIT)
        with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
            asyncio.run(http_mod._close_after_last_call())
    finally:
        release.set()
        thread.join(_WAIT)
    assert calls == []
    assert "1 call(s) still running after the graceful timeout: read:probe (" in caplog.text
    asyncio.run(http_mod._close_after_last_call())
    assert calls == [tools_mod.CONTEXT_CLOSE_SECONDS]


def test_a_blocked_cleanup_has_a_limit(clean_state, monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: release.wait(_WAIT) and None)
    monkeypatch.setattr(http_mod, "_CLEANUP_SECONDS", 0.1)
    try:
        with caplog.at_level(logging.WARNING, logger=http_mod.__name__):
            asyncio.run(http_mod._close_after_last_call())
    finally:
        release.set()
    assert "store cleanup still running" in caplog.text


# ---------------------------------------------------------------------------
# write.lock wait
# ---------------------------------------------------------------------------


@pytest.fixture
def busy_lock(tmp_path):
    with locking.write_lock(str(tmp_path)):
        pass
    with (tmp_path / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        yield tmp_path


def test_a_stop_ends_a_write_lock_wait(busy_lock, clean_state):
    outcome: list[BaseException] = []
    waiting = threading.Event()

    def wait() -> None:
        waiting.set()
        try:
            with locking.write_lock(str(busy_lock), timeout=_WAIT):
                pass
        except TimeoutError as exc:
            outcome.append(exc)

    thread = threading.Thread(target=wait)
    thread.start()
    assert waiting.wait(_WAIT)
    time.sleep(0.3)
    assert outcome == []
    locking.cancel_write_lock_waits()
    thread.join(_WAIT / 3)
    assert not thread.is_alive()
    assert type(outcome[0]) is locking.WriteLockWaitCancelledError
    # The message says that nothing was written, not that the wait timed out.
    assert "before it started" in str(outcome[0])
    # The store bootstrap keeps its own class for a busy lock (#578).
    with pytest.raises(locking.StoreBootstrapLockTimeoutError), locking.store_bootstrap_lock(
        locking.write_lock(str(busy_lock), timeout=_WAIT)
    ):
        pass


def test_a_stop_does_not_cut_a_thread_that_holds_another_lock(busy_lock, clean_state):
    locking.cancel_write_lock_waits()
    with locking.file_lock("other.lock", str(busy_lock)):
        with pytest.raises(TimeoutError) as info, locking.write_lock(str(busy_lock), timeout=0.2):
            pass
    assert type(info.value) is TimeoutError


def test_a_stop_does_not_refuse_a_free_write_lock(tmp_path, clean_state):
    locking.cancel_write_lock_waits()
    with locking.write_lock(str(tmp_path), timeout=0.2):
        pass
