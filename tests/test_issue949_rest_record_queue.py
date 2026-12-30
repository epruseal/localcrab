"""#949: a REST read answers before its audit and metering rows are written.

In single SQLite file mode those rows wait for ``write.lock``. A load in another
process can hold that lock for minutes, and each row made the answer wait up to
``WRITE_LOCK_TIMEOUT``.

The first part runs the real REST app as a child process while this process holds
the lock. The second part checks the queue of the rows in this process.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import http.client
import json
import logging
import sqlite3
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from apps.api import main as api
from opencrab.config import get_settings
from opencrab.mcp import http_app as http_mod
from opencrab.mcp import tools as tools_mod
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_issue644_rest_request_input import (  # noqa: F401 -- fixtures
    EDGE,
    IMPACT,
    INGEST,
    NODE,
    QUERY,
    VISIBILITY,
    data_dir,
    rest,
)
from tests.test_issue644_rest_request_input import api as client  # noqa: F401 -- a fixture
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    _WAIT,
    clean_state,
    embedding,
    serve,
)
from tests.test_issue945_rest_record_loss import _LOST, _QUESTION, start  # noqa: F401 -- start is a fixture

_READS = ("/api/manifest", "/api/usage", "/api/packs")


# ---------------------------------------------------------------------------
# A busy write.lock on the real server
# ---------------------------------------------------------------------------


def _get(app, path):
    conn = http.client.HTTPConnection("127.0.0.1", app.server.port, timeout=_WAIT)
    with contextlib.closing(conn):
        conn.request("GET", path, headers={"authorization": f"Bearer {app.secret}"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())


def _audit(app, skip=0):
    """The stored rows after the first *skip* ones, in the order in which they were written."""
    with contextlib.closing(sqlite3.connect(app.db)) as conn:
        rows = conn.execute(
            "SELECT event_type, details, timestamp FROM audit_log "
            "WHERE event_type IN ('query', 'api_meter') ORDER BY rowid"
        ).fetchall()
    return [(event, json.loads(details).get("endpoint"), stamp) for event, details, stamp in rows[skip:]]


def test_reads_answer_while_another_process_holds_the_write_lock(start):  # noqa: F811
    """One lock wait takes longer than the timeout of these requests (``_WAIT * 4`` at most)."""
    app = start(WRITE_LOCK_TIMEOUT="600")
    free = app.query()
    assert free[0] == 200 and free[1]["total"] > 0, free
    app.server.until(lambda: app.rows() == [1, 2], "rows of the first query")
    stored = len(_audit(app))

    with (app.db.parent / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        begin = datetime.now(UTC).isoformat()
        assert app.query() == free
        for path in _READS:
            assert _get(app, path)[0] == 200
        end = datetime.now(UTC).isoformat()
        app.server.until(app.server.polls_write_lock, "write.lock wait")
        assert _audit(app, stored) == []
        assert _LOST not in app.server.text()

    expected = [("query", None), *(("api_meter", path) for path in ("/api/query", *_READS))]
    app.server.until(lambda: len(_audit(app, stored)) == len(expected), "rows after the lock is free")
    written = _audit(app, stored)
    assert [row[:2] for row in written] == expected
    stamps = [row[2] for row in written]
    assert stamps == sorted(stamps)
    assert begin <= stamps[0] and stamps[-1] <= end  # the time of the request, not of the write
    assert _LOST not in app.server.text()


def test_only_requests_outside_the_write_lock_use_the_queue(client, monkeypatch):  # noqa: F811
    """A write request answers after its rows are stored, as before."""
    monkeypatch.setenv("OPENCRAB_TIER", "api")
    get_settings.cache_clear()  # the fixture has read the settings
    queued: list[str] = []
    monkeypatch.setattr(
        client.ctx.records, "add",
        lambda docs, event, user, details: queued.append(details.get("endpoint", event)),  # noqa: ARG005
    )
    for path, body in (
        ("/api/ingest", INGEST),
        ("/api/nodes", {**NODE, "node_id": "a-644", "pack_id": client.pack_id}),
        ("/api/nodes", {**NODE, "node_id": "b-644", "pack_id": client.pack_id}),
        ("/api/edges", {**EDGE, "pack_id": client.pack_id}),
    ):
        assert client.post(path, body).status_code == 200
        newest = client.ctx.docs.get_audit_log(limit=1, event_type="api_meter")
        assert [row["details"]["endpoint"] for row in newest] == [path]
    assert len(client.ctx.docs.get_audit_log(event_type="ingest")) == 1
    assert queued == []

    before = client.ctx.docs.collection_stats()["audit_log"]
    assert client.post("/api/query", QUERY).status_code == 200
    assert client.post("/api/impact", {**IMPACT, "node_id": "a-644"}).status_code == 200
    assert client.post("/api/packs/PACK/visibility", VISIBILITY).status_code == 200
    assert queued == ["query", "/api/query", "impact", "/api/impact", "/api/packs/{pack_id}/visibility"]
    assert client.ctx.docs.collection_stats()["audit_log"] == before


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


class _Docs:
    """A doc store whose writes stop until ``release`` is set."""

    available = True

    def __init__(self, held=True):
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls: list[str] = []
        self.stamps: list[datetime | None] = []
        if not held:
            self.release.set()

    def log_event(self, event_type, subject_id, details, timestamp=None):  # noqa: ARG002
        self.entered.set()
        assert self.release.wait(_WAIT)
        self.calls.append(details.get("endpoint", event_type))
        self.stamps.append(timestamp)

    def close(self):
        self.calls.append("close")


def _context(docs) -> api.ApiContext:
    return api.ApiContext(settings=None, graph=None, vector=None, docs=docs, sql=None, hybrid=None, impact=None)


_AUTH = SimpleNamespace(user_id="user-949", tier="api")


def _lost(caplog) -> list[str]:
    return [r.getMessage().split(f"{_LOST}: ", 1)[1] for r in caplog.records if _LOST in r.getMessage()]


def _unconfirmed(caplog) -> list[str]:
    text = "REST audit record not confirmed: "
    return [r.getMessage().split(text, 1)[1] for r in caplog.records if text in r.getMessage()]


@pytest.fixture
def ctx():
    made = _context(_Docs())
    yield made
    made.docs.release.set()
    made.records.close()


def test_only_valid_grammar_lookups_are_metered(ctx, monkeypatch):
    """없는 공간과 관계는 422로 거부하고 정상 조회만 한 번 기록한다."""
    from unittest.mock import Mock

    add = Mock()
    monkeypatch.setattr(ctx.records, "add", add)
    monkeypatch.setattr(api, "get_context", lambda: ctx)
    for args in ({"space": "resorce"}, {"relation": "missing"}):
        with pytest.raises(api.HTTPException) as caught:
            api.get_manifest(**args, auth=_AUTH)
        assert caught.value.status_code == 422
        assert caught.value.detail["error"] == "unknown_grammar_name"
    add.assert_not_called()
    assert api.get_manifest(space="resource", auth=_AUTH) == api.describe_grammar("resource", None)
    add.assert_called_once_with(ctx.docs, "api_meter", _AUTH.user_id, {"endpoint": "/api/manifest", "tier": "api"})


def test_the_reader_goes_on_while_the_write_waits(ctx):
    before = datetime.now(UTC)
    api._meter_call(ctx, _AUTH, "/first")
    api._meter_call(ctx, _AUTH, "/second")
    after = datetime.now(UTC)
    assert ctx.docs.entered.wait(_WAIT)
    assert ctx.docs.calls == []

    ctx.docs.release.set()
    ctx.records.close()
    assert ctx.docs.calls == ["/first", "/second"]
    first, second = ctx.docs.stamps
    assert before <= first <= second <= after


def test_a_row_under_the_write_lock_is_not_deferred(ctx):
    ctx.docs.release.set()
    api._meter_call(ctx, _AUTH, "/write", in_write_lock=True)
    assert ctx.docs.calls == ["/write"]


def test_a_full_queue_drops_the_new_row_and_warns(ctx, monkeypatch, caplog):
    monkeypatch.setattr(api, "_RECORD_LIMIT", 2)
    with caplog.at_level(logging.WARNING, logger="opencrab.api"):
        api._meter_call(ctx, _AUTH, "/first")
        assert ctx.docs.entered.wait(_WAIT)  # the thread took this one out of the queue
        for path in ("/second", "/third", "/fourth"):
            api._meter_call(ctx, _AUTH, path)
        assert _lost(caplog) == ["event=api_meter endpoint=/fourth error=queue full"]
        ctx.docs.release.set()
        ctx.records.close()
    assert ctx.docs.calls == ["/first", "/second", "/third"]
    assert len(_lost(caplog)) == 1


def test_a_thread_that_cannot_start_loses_one_row_and_no_answer(ctx, monkeypatch, caplog):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger="opencrab.api"):
        patch.setattr(threading.Thread, "start", refuse)
        api._meter_call(ctx, _AUTH, "/first")
        assert _lost(caplog) == ["event=api_meter endpoint=/first error=RuntimeError"]

    ctx.docs.release.set()
    api._meter_call(ctx, _AUTH, "/second")
    ctx.records.close()
    assert ctx.docs.calls == ["/second"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_dead_thread_is_replaced(ctx, monkeypatch):
    """A log handler can raise, and that ends the thread."""
    def broken(*args):
        raise OSError("no log file")

    ctx.docs.release.set()
    with monkeypatch.context() as patch:
        patch.setattr(ctx.docs, "available", False)
        patch.setattr(api, "_warn_event_lost", broken)
        api._meter_call(ctx, _AUTH, "/first")
        ctx.records._writer.join(_WAIT)
    api._meter_call(ctx, _AUTH, "/second")
    ctx.records.close()
    assert ctx.docs.calls == ["/second"]


def test_a_failed_write_does_not_stop_the_next_one(monkeypatch, caplog):
    docs = _Docs(held=False)
    ctx = _context(docs)
    write = docs.log_event

    def fail_first(event_type, subject_id, details, timestamp=None):
        if details["endpoint"] == "/first":
            raise TimeoutError("secret-949")
        write(event_type, subject_id, details, timestamp)

    monkeypatch.setattr(docs, "log_event", fail_first)
    with caplog.at_level(logging.WARNING, logger="opencrab.api"):
        api._meter_call(ctx, _AUTH, "/first")
        api._meter_call(ctx, _AUTH, "/second")
        ctx.records.close()
        ctx.records.abandon()  # every row has a result, so this names none
    assert docs.calls == ["/second"]
    assert _unconfirmed(caplog) == []
    assert _lost(caplog) == ["event=api_meter endpoint=/first error=TimeoutError"]
    assert "secret-949" not in caplog.text


# ---------------------------------------------------------------------------
# The end of the server
# ---------------------------------------------------------------------------


def test_the_stores_close_after_the_last_row(ctx):
    api._meter_call(ctx, _AUTH, "/first")
    api._meter_call(ctx, _AUTH, "/second")
    assert ctx.docs.entered.wait(_WAIT)
    closer = threading.Thread(target=api._close_context, args=(ctx,))
    closer.start()
    closer.join(0.3)
    assert closer.is_alive() and ctx.docs.calls == []
    ctx.docs.release.set()
    closer.join(_WAIT)
    assert ctx.docs.calls == ["/first", "/second", "close"]


def test_a_context_without_rows_closes_at_once():
    docs = _Docs()
    api._close_context(_context(docs))
    assert docs.calls == ["close"]


@pytest.mark.parametrize("reason", ["a request still runs", "the cleanup is over its limit"])
def test_rows_that_the_server_leaves_behind_are_named(reason, ctx, clean_state, monkeypatch, caplog):  # noqa: F811
    """The stores stay open. The result of the first row is not known, so it is not named as lost."""
    monkeypatch.setattr(http_mod, "_running", {})
    monkeypatch.setattr(http_mod, "_CLEANUP_SECONDS", 0.1)
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: True)  # noqa: ARG005
    monkeypatch.setattr(api, "refuse_unready_folder", lambda cfg: None)
    monkeypatch.setattr(api, "_build_context", lambda: ctx)
    monkeypatch.setattr(api, "assert_registry_covers_graph", lambda *a: None)

    async def run() -> None:
        async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
            api._meter_call(ctx, _AUTH, "/first")
            for _ in range(2):
                ctx.records.add(ctx.docs, "query", _AUTH.user_id, {"question": _QUESTION})
            api._meter_call(ctx, _AUTH, "/second")
            assert ctx.docs.entered.wait(_WAIT)
            if reason == "a request still runs":
                http_mod._running[object()] = ("read:probe", 0.0)

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
        assert ctx.docs.calls == []
        assert _unconfirmed(caplog) == ["event=api_meter endpoint=/first"]
        assert _lost(caplog) == [
            "event=query endpoint=- error=server stopped count=2",
            "event=api_meter endpoint=/second error=server stopped count=1",
        ]
        api._meter_call(ctx, _AUTH, "/late")  # a thread that outlived the server
        assert _lost(caplog)[2:] == ["event=api_meter endpoint=/late error=server stopped"]
        ctx.docs.release.set()
        ctx.records.close()
    assert ctx.docs.calls[0] == "/first" and "query" not in ctx.docs.calls  # a row that is named as lost stays lost
    assert "sentinel945" not in caplog.text and "user-949" not in caplog.text


@pytest.mark.parametrize("ending", ["stored", "failed"])
def test_a_row_that_was_named_leaves_no_second_line(ending, ctx, monkeypatch, caplog):
    """The write goes on after the server stopped to wait for it."""
    if ending == "failed":
        write = ctx.docs.log_event

        def fail(*args, **kwargs):
            write(*args, **kwargs)
            raise TimeoutError

        monkeypatch.setattr(ctx.docs, "log_event", fail)
    with caplog.at_level(logging.WARNING, logger="opencrab.api"):
        api._meter_call(ctx, _AUTH, "/first")
        assert ctx.docs.entered.wait(_WAIT)
        ctx.records.abandon()
        ctx.docs.release.set()
        ctx.records.close()
    assert ctx.docs.calls == ["/first"]
    assert _unconfirmed(caplog) == ["event=api_meter endpoint=/first"]
    assert _lost(caplog) == []


def test_a_stored_row_is_not_named_as_lost(tmp_path, monkeypatch, caplog):
    """The commit is done, but the call has not returned when the server ends."""
    docs = LocalSQLDocStore(str(tmp_path / "docs.db"))
    ctx = _context(docs)
    stored, release = threading.Event(), threading.Event()
    write = docs.log_event

    def held(*args, **kwargs):
        write(*args, **kwargs)
        stored.set()
        release.wait(_WAIT)

    monkeypatch.setattr(docs, "log_event", held)
    try:
        with caplog.at_level(logging.WARNING, logger="opencrab.api"):
            api._meter_call(ctx, _AUTH, "/first")
            assert stored.wait(_WAIT)
            ctx.records.abandon()
        assert len(docs.get_audit_log()) == 1
        assert _unconfirmed(caplog) == ["event=api_meter endpoint=/first"]
        assert _lost(caplog) == []
    finally:
        release.set()
        api._close_context(ctx)
