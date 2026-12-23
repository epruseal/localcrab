"""#960: the REST usage numbers count every row of the user.

``/api/usage``, the usage of ``/api/ingest`` and the limit of the free tier read a
listing of the store and then selected the rows of the user. The listing has a limit, so
the rows of other users could hide all rows of this user.

Each test fills the store with more rows of another user than the old limits read, and
checks first that the old listing does not have all rows of this user.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from apps.api import main as api
from opencrab.auth import Principal
from tests._document_indexes import drop_document_indexes
from tests.test_issue948_rest_source_write_status import _rest

pytestmark = pytest.mark.usefixtures("bind_test_principal")

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
ME, OTHER = "test-user", "other960"
OWN_NODES, OWN_SOURCES, OWN_QUERIES = 3, 2, 4


def _insert(store, table, rows):
    """Write rows directly: the store methods would write an audit row or a digest for each."""
    names = list(rows[0])
    sql = store._dialect.insert(store._table(table), names,
                                json_columns=[n for n in names if n in {"properties", "metadata", "details"}])
    store._exec_write_many([(sql, row) for row in rows])


@pytest.fixture
def local_store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    yield store
    store.close()


@pytest.fixture
def pg_store():
    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from opencrab.stores.pg_doc_store import PgDocStore

    schema = f"usage960_{uuid.uuid4().hex[:12]}"
    engine = create_engine(PG_URL)
    try:
        yield PgDocStore(engine, schema=schema)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture(params=["local_store", "pg_store"])
def store(request):
    return request.getfixturevalue(request.param)


def _fill(store):
    """The rows of the other user are the rows that each listing returns first."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def rows(owner, count, offset, make):
        return [make(owner, i, store._dialect.bind_value_for_timestamp(start + timedelta(seconds=offset + i)))
                for i in range(count)]

    def node(owner, i, at):
        return {"space": "resource", "node_id": f"{owner}-{i}", "node_type": "Document",
                "properties": f'{{"owner_id": "{owner}"}}', "updated_at": at}

    def source(owner, i, at):
        return {"source_id": f"{owner}-{i}", "text": "t", "metadata": f'{{"user_id": "{owner}"}}',
                "ingested_at": at}

    def event(kind):
        return lambda owner, i, at: {
            "event_id": f"{kind}-{owner}-{i}", "event_type": kind, "subject_id": owner,
            "details": f'{{"n": {i}}}', "timestamp": at}

    _insert(store, "doc_nodes", rows(ME, OWN_NODES, 0, node) + rows(OTHER, 120, 1000, node))
    _insert(store, "doc_sources", rows(OTHER, 120, 0, source) + rows(ME, OWN_SOURCES, 1000, source))
    _insert(store, "audit_log", rows(ME, OWN_QUERIES, 0, event("query")) + rows(ME, 6, 100, event("api_meter"))
            + rows(OTHER, 520, 1000, event("query")))
    # The old code read these rows and no more.
    assert not [row for row in store.list_nodes() if row["properties"]["owner_id"] == ME]
    assert not [row for row in store.list_sources() if row["metadata"]["user_id"] == ME]
    assert not [row for row in store.get_audit_log(limit=500) if row["subject_id"] == ME]


@pytest.fixture
def client(store):
    """The real app on the store. ``client.tier`` sets the tier of the caller."""
    holder = SimpleNamespace(http=TestClient(api.app, raise_server_exceptions=False), tier="pro", user=ME)
    nothing = SimpleNamespace(available=False, ping=lambda: False)
    ctx = SimpleNamespace(graph=nothing, docs=store, sql=nothing, vector=nothing, hybrid=None)
    api.app.dependency_overrides[api.get_context] = lambda: ctx
    api.app.dependency_overrides[api.require_auth] = lambda: api.AuthContext(
        user_id=holder.user, tier=holder.tier,
        principal=Principal(user_id=holder.user, is_local=False, disabled=False))
    yield holder
    api.app.dependency_overrides.pop(api.get_context, None)
    api.app.dependency_overrides.pop(api.require_auth, None)


def test_usage_counts_every_row_of_the_user(store, client):
    _fill(store)
    body = client.http.get("/api/usage").json()
    assert {key: body["usage"][key] for key in ("nodes", "sources", "vectors", "queries")} == {
        "nodes": {"value": OWN_NODES, "status": "ok"},
        "sources": {"value": OWN_SOURCES, "status": "ok"},
        "vectors": {"value": OWN_SOURCES, "status": "ok"},
        "queries": {"value": OWN_QUERIES, "status": "ok"},
    }


def test_the_activity_has_the_newest_rows_of_the_user(store, client):
    _fill(store)
    activity = client.http.get("/api/usage").json()["recent_activity"]
    assert [(row["event_type"], row["details"]["n"]) for row in activity] == [
        *(("api_meter", n) for n in (5, 4, 3, 2, 1, 0)), ("query", 3), ("query", 2),
    ]


def test_the_free_tier_limit_sees_every_source(store, client):
    _fill(store)
    client.tier = "free"
    response = client.http.post("/api/ingest", json={"text": "new", "source_id": "new960"})
    assert response.status_code == 429, response.text
    assert store.get_source("new960") is None


# Rows that belong to no user. The writers cannot save the first two.
_NOT_OWNED = ["[]", '"1"', "{}", '{"KEY": null}', '{"KEY": 1}', '{"KEY": ["1"]}', '{"KEY": ""}']


@pytest.mark.parametrize("raw", _NOT_OWNED)
def test_a_value_that_is_not_the_same_string_is_not_counted(store, raw):
    at = store._dialect.bind_value_for_timestamp(datetime(2026, 1, 1, tzinfo=UTC))
    _insert(store, "doc_nodes", [
        {"space": "s", "node_id": name, "node_type": "T", "properties": value, "updated_at": at}
        for name, value in (("bad", raw.replace("KEY", "owner_id")), ("good", '{"owner_id": "1"}'))])
    _insert(store, "doc_sources", [
        {"source_id": name, "text": "t", "metadata": value, "ingested_at": at}
        for name, value in (("bad", raw.replace("KEY", "user_id")), ("good", '{"user_id": "1"}'))])
    assert store.count_nodes_by_owner("1") == 1
    assert store.count_sources_by_user("1") == 1


def test_a_row_without_valid_json_does_not_stop_the_count(local_store):
    """PostgreSQL cannot hold such a row. A SQLite store holds one only without the document indexes."""
    drop_document_indexes(local_store._conn)
    _insert(local_store, "doc_nodes", [
        {"space": "s", "node_id": name, "node_type": "T", "properties": value, "updated_at": "2026"}
        for name, value in (("bad", '{"owner_id": "1"'), ("good", '{"owner_id": "1"}'))])
    assert local_store.count_nodes_by_owner("1") == 1


def test_an_empty_subject_is_a_filter(store):
    store.log_event("query", "", {"n": 1})
    store.log_event("query", ME, {"n": 2})
    store.log_event("query", None, {"n": 3})
    assert [row["details"]["n"] for row in store.get_audit_log(subject_id="")] == [1]
    assert [row["details"]["n"] for row in store.get_audit_log(event_type="query", subject_id=ME)] == [2]
    assert len(store.get_audit_log()) == 3
    assert store.count_audit_events("", "query") == 1
    assert store.count_audit_events(ME, "ingest") == 0


# ---------------------------------------------------------------------------
# A real write on real local stores
# ---------------------------------------------------------------------------


@pytest.fixture(params=["five-files", "single-file"])
def rest(request, tmp_path, monkeypatch):
    yield from _rest(monkeypatch, tmp_path, single=request.param == "single-file")


def test_the_first_free_source_is_saved_and_the_second_is_refused(rest):
    path = rest.tmp_path / ("single.db" if rest.single else "doc_store.db")
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany("INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 't', ?, '2026')",
                         [(f"{OTHER}-{i}", f'{{"user_id": "{OTHER}"}}') for i in range(120)])
    principal = Principal(user_id=ME, is_local=True, disabled=False)
    api.app.dependency_overrides[api.require_auth] = lambda: api.AuthContext(
        user_id=ME, tier="free", principal=principal)
    first = rest.ingest()
    assert first.status_code == 200, first.text
    assert first.json()["usage"]["user_sources"] == {"value": 1, "status": "ok"}
    assert rest.ingest(source_id="second").status_code == 429
    assert rest.docs.get_source("second") is None
    # The same source again is not a new source.
    assert rest.ingest(text="changed").status_code == 200


@pytest.mark.parametrize(("tier", "counted_in_lock"), [("free", 1), ("pro", 0), ("api", 0)])
def test_only_the_free_tier_counts_inside_the_write_lock(rest, monkeypatch, tier, counted_in_lock):
    """The count reads the full table, so it must not make other writers wait."""
    held, counts = [], []
    real_lock, real_count = api.write_lock, rest.docs.count_sources_by_user

    @contextlib.contextmanager
    def lock(*args, **kwargs):
        with real_lock(*args, **kwargs) as value:
            held.append(True)
            try:
                yield value
            finally:
                held.pop()

    def count(user_id):
        counts.append(bool(held))
        return real_count(user_id)

    monkeypatch.setattr(api, "write_lock", lock)
    monkeypatch.setattr(rest.docs, "count_sources_by_user", count)
    rest.set_tier(tier)
    assert rest.ingest().status_code == 200
    assert counts.count(True) == counted_in_lock
    # The usage in the response is counted after the lock. The free tier also counts before the
    # request embeds its text, and that count does not hold the lock (#331).
    assert counts.count(False) == 1 + counted_in_lock
