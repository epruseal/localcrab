"""#945: a REST request whose audit or metering row is lost leaves a WARNING.

``POST /api/query`` writes two ``audit_log`` rows after the search. In single SQLite
file mode that write waits for ``write.lock``. When the wait ended without the lock,
both rows were lost, the client got a 200, and only a DEBUG line said so. Since #949
the answer does not wait for these rows, so the tests wait for them.

The first part runs the real REST app as a child process on synthetic stores. The
search answer must be the same as with a free lock. The second part checks the log
line in this process.
"""

from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.api import main as api
from tests.test_factory_single_file import _authorized_and_pointed
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- embedding and serve are fixtures
    _WAIT,
    embedding,
    serve,
)
from tests.test_single_mode_auth_lock_order import _add_token

_REPO_ROOT = Path(__file__).resolve().parent.parent
_LOST = "REST audit record lost"
_QUESTION = "sentinel945 private question"

# The app of ``python -m apps.api.main``, on the loopback address. No ``.env`` file is
# read. The port is the last argument of the harness.
_RUNNER = (
    "import sys, dotenv; "
    "dotenv.load_dotenv = lambda *a, **k: False; "
    "import uvicorn; "
    "uvicorn.run('apps.api.main:app', host='127.0.0.1', port=int(sys.argv[-1]))"
)


class _Rest:
    def __init__(self, serve, root, secret, pack_id, **env):  # noqa: F811
        self.db, self.secret, self.pack_id = root / "single.db", secret, pack_id
        self.server = serve(
            root, secret, entry=("-c", _RUNNER), PYTHONPATH=str(_REPO_ROOT),
            SINGLE_SQLITE_FILE=str(self.db), OPENCRAB_TIER="api", **env,
        )

    def send(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=_WAIT * 4)
        with contextlib.closing(conn):
            conn.request("POST", path, json.dumps(body), {
                "authorization": f"Bearer {self.secret}", "content-type": "application/json",
            })
            response = conn.getresponse()
            return response.status, response.headers, json.loads(response.read())

    def post(self, path, body):
        status, _, answer = self.send(path, body)
        return status, answer

    def query(self):
        return self.post("/api/query", {"question": _QUESTION, "pack_ids": [self.pack_id]})

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return [
                conn.execute("SELECT COUNT(*) FROM audit_log WHERE event_type = ?", (event,)).fetchone()[0]
                for event in ("query", "api_meter")
            ]


@pytest.fixture
def start(tmp_path, monkeypatch, serve, embedding):  # noqa: F811
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    embedding.dim = 4
    secret = _add_token(built.root, built.owner)

    def run(**env):
        rest = _Rest(serve, built.root, secret, built.pack_id, **env)
        status, body = rest.post("/api/nodes", {
            "space": "resource", "node_type": "Document", "node_id": "doc-945",
            "properties": {"title": _QUESTION, "text": _QUESTION}, "pack_id": built.pack_id,
        })
        assert status == 200 and body["stores"]["graph"] == "ok", body
        return rest

    return run


@pytest.mark.parametrize(("ending", "error"), [
    ("stop", "WriteLockWaitCancelledError"),
    ("timeout", "WriteLockBusyError"),
])
def test_a_busy_write_lock_leaves_a_warning_and_the_same_answer(start, ending, error):
    rest = start(**({"WRITE_LOCK_TIMEOUT": "1"} if ending == "timeout" else {}))
    server = rest.server
    free = rest.query()
    assert free[0] == 200 and free[1]["total"] > 0, free
    before = [1, 2]  # one query; the node write and the query are metered
    server.until(lambda: rest.rows() == before, "rows of the first query")
    assert _LOST not in server.text()

    with (rest.db.parent / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert rest.query() == free
        if ending == "stop":
            server.until(server.polls_write_lock, "write.lock wait")
            server.stop()  # the lock is still held here
        else:
            server.until(lambda: server.text().count(_LOST) == 2, "warnings")

    assert rest.rows() == before
    log = server.text()
    lost = [line.split(_LOST, 1)[1] for line in log.splitlines() if _LOST in line and " WARNING " in line]
    assert lost == [
        f": event=query endpoint=- error={error}",
        f": event=api_meter endpoint=/api/query error={error}",
    ], log[-3000:]
    assert "sentinel945" not in log and rest.secret not in log
    assert "timed out waiting" not in log


def test_a_write_that_cannot_get_the_lock_is_refused_with_the_fixed_body(start):
    """#1054: the caller can send it again. A request without a pack_id waits before the builder runs."""
    rest = start(WRITE_LOCK_TIMEOUT="1")
    node = {"space": "resource", "node_type": "Document", "node_id": "doc-927", "properties": {"title": "t"}}
    edge = {"from_space": "resource", "from_id": "doc-945", "relation": "cites",
            "to_space": "resource", "to_id": "doc-945"}
    before = rest.rows()
    with (rest.db.parent / "write.lock").open("rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        for path, body in (("/api/nodes", node), ("/api/edges", edge)):
            for pack in ({}, {"pack_id": rest.pack_id}):
                status, headers, answer = rest.send(path, {**body, **pack})
                assert (status, headers["Retry-After"]) == (503, "5"), answer
                assert answer == {"detail": {"error": "the write did not start; send it again", "stores": {}}}
    assert rest.rows() == before


# ---------------------------------------------------------------------------
# The log line
# ---------------------------------------------------------------------------

_SECRET = "secret-945 /srv/private/single.db"


class _Docs:
    def __init__(self, error=None, available=True):
        self.error, self.available, self.rows = error, available, []

    def log_event(self, event_type, subject_id, details, timestamp=None):  # noqa: ARG002
        if self.error is not None:
            raise self.error
        self.rows.append((event_type, subject_id, details))


def _record(docs, tier="api"):
    auth = SimpleNamespace(user_id="user-945", tier=tier)
    api._log_event(docs, "query", auth.user_id, {"question": _QUESTION})
    api._meter_call(SimpleNamespace(docs=docs), auth, "/api/query", in_write_lock=True)


@pytest.mark.parametrize(("docs", "reason"), [
    (_Docs(TimeoutError(_SECRET)), "TimeoutError"),
    (_Docs(sqlite3.OperationalError(_SECRET)), "OperationalError"),
    (_Docs(TypeError(_SECRET)), "TypeError"),
    (_Docs(available=False), "unavailable"),
    (object(), "unavailable"),
])
def test_each_lost_record_leaves_one_warning_without_content(caplog, docs, reason):
    with caplog.at_level(logging.DEBUG, logger="opencrab.api"):
        _record(docs)
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", f"{_LOST}: event=query endpoint=- error={reason}"),
        ("WARNING", f"{_LOST}: event=api_meter endpoint=/api/query error={reason}"),
    ]
    for text in ("sentinel945", "secret-945", "/srv/private", "user-945"):
        assert text not in caplog.text


def test_a_written_record_leaves_no_warning(caplog):
    docs = _Docs()
    with caplog.at_level(logging.DEBUG, logger="opencrab.api"):
        _record(docs)
    assert [row[0] for row in docs.rows] == ["query", "api_meter"]
    assert caplog.records == []


def test_an_unmetered_tier_loses_no_metering_record(caplog):
    with caplog.at_level(logging.DEBUG, logger="opencrab.api"):
        _record(_Docs(available=False), tier="pro")
    assert [r.getMessage() for r in caplog.records] == [f"{_LOST}: event=query endpoint=- error=unavailable"]
