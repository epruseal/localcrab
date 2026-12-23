"""#927: a REST node or edge write that the graph did not confirm is not a 2xx.

``OntologyBuilder`` puts a store failure in the receipt and does not raise.
``POST /api/nodes`` and ``POST /api/edges`` returned that receipt with status 200 and
metered the call. The graph is the system of record (#163), so its status decides the
status code and the metering. A failure of only an optional store stays a success.

The tests send HTTP requests to the real app with the real builder and real local
stores. Only the failing store call is replaced. #925 has the same tests for MCP, and
the store setup comes from there.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from apps.api import main as api
from opencrab.auth import Principal
from opencrab.common.graph_identity import GraphSchemaMigrationRequired, GraphWriteUnavailable
from opencrab.stores._single_file import SharedSqliteFile
from tests.test_issue925_graph_write_is_error import (
    EDGE_ARGS,
    EDGE_KEYS,
    NODE_ARGS,
    NODE_KEYS,
    SECRET,
    _build_env,
    _close,
    _raise,
)

pytestmark = pytest.mark.usefixtures("bind_test_principal")

# Literal on purpose: this text is the response contract.
NOT_CONFIRMED = "the graph store did not confirm this write; see stores for the status of each store"
WRITES = [("/api/nodes", NODE_ARGS, "add_node"), ("/api/edges", EDGE_ARGS, "add_edge")]


class Rest:
    def __init__(self, env):
        self.env = env
        self.graph, self.docs, self.sql = env.graph, env.docs, env.ctx["sql"]
        self.client = TestClient(api.app, raise_server_exceptions=False)

    def post(self, path, body):
        return self.client.post(path, json={**body, "pack_id": self.env.pack_id})

    def metered(self):
        return [row["details"]["endpoint"] for row in self.docs.get_audit_log(event_type="api_meter")]

    def has_node(self):
        return self.graph.get_node("Document", "n925") is not None

    def has_edge(self):
        return self.graph.get_edge("Document", "from925", "cites", "Document", "to925") is not None


def _rest(env):
    ctx = SimpleNamespace(graph=env.graph, docs=env.docs, sql=env.ctx["sql"], vector=None, hybrid=None)
    principal = Principal(user_id="test-user", is_local=True, disabled=False)
    auth = api.AuthContext(user_id="test-user", tier="api", principal=principal)
    api.app.dependency_overrides[api.require_auth] = lambda: auth
    api.app.dependency_overrides[api.get_context] = lambda: ctx
    try:
        yield Rest(env)
    finally:
        api.app.dependency_overrides.pop(api.require_auth, None)
        api.app.dependency_overrides.pop(api.get_context, None)
        _close(env)


@pytest.fixture
def rest(tmp_path, monkeypatch):
    yield from _rest(_build_env(monkeypatch, tmp_path))


@pytest.fixture
def single(tmp_path, monkeypatch):
    """Single SQLite file: the stores share one transaction."""
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    yield from _rest(_build_env(monkeypatch, tmp_path, shared=shared))


@pytest.fixture(params=["five-files", "single-file"])
def either(request, tmp_path, monkeypatch):
    shared = SharedSqliteFile(str(tmp_path / "single.db")) if request.param == "single-file" else None
    yield from _rest(_build_env(monkeypatch, tmp_path, shared=shared))


def _assert_refused(rest, response, code):
    assert response.status_code == code, response.text
    assert set(response.json()) == {"detail"}
    detail = response.json()["detail"]
    assert set(detail) == {"error", "stores"}
    assert detail["error"] == NOT_CONFIRMED
    assert "secret-925" not in response.text and "/srv/private" not in response.text
    assert rest.metered() == []
    return detail["stores"]


# ---------------------------------------------------------------------------
# A confirmed write
# ---------------------------------------------------------------------------


def test_a_landed_node_is_a_metered_200(either):
    response = either.post("/api/nodes", NODE_ARGS)
    assert response.status_code == 200, response.text
    assert set(response.json()) == NODE_KEYS | {"node_data"}
    assert response.json()["stores"]["graph"] == "ok"
    assert either.has_node()
    assert either.metered() == ["/api/nodes"]


def test_a_landed_edge_is_a_metered_200(either):
    either.env.seed_endpoints()
    response = either.post("/api/edges", EDGE_ARGS)
    assert response.status_code == 200, response.text
    assert set(response.json()) == EDGE_KEYS
    assert response.json()["stores"]["graph"] == "ok"
    assert either.has_edge()
    assert either.metered() == ["/api/edges"]


@pytest.mark.parametrize(("path", "body", "method"), WRITES)
def test_a_landed_response_is_the_builder_receipt(rest, monkeypatch, path, body, method):
    receipt = {"receipt_id": "r927", "stores": {"graph": "ok (id=1)", "docs": "skipped (no text)"}}
    builder = MagicMock()
    getattr(builder, method).return_value = receipt
    monkeypatch.setattr(api, "OntologyBuilder", lambda *_a, **_k: builder)
    response = rest.post(path, body)
    assert (response.status_code, response.json()) == (200, receipt)
    assert rest.metered() == [path]


@pytest.mark.parametrize(("path", "body", "store", "method", "leg"), [
    ("/api/nodes", NODE_ARGS, "docs", "upsert_node_doc", "docs"),
    ("/api/nodes", NODE_ARGS, "sql", "register_node", "sql"),
    ("/api/edges", EDGE_ARGS, "sql", "register_edge", "sql"),
])
def test_an_optional_store_failure_alone_stays_a_metered_200(
    rest, monkeypatch, path, body, store, method, leg
):
    rest.env.seed_endpoints()
    monkeypatch.setattr(getattr(rest, store), method, _raise)
    response = rest.post(path, body)
    assert response.status_code == 200, response.text
    assert response.json()["stores"]["graph"] == "ok"
    assert response.json()["stores"][leg] == "error: RuntimeError"
    assert rest.metered() == [path]


# ---------------------------------------------------------------------------
# A write that the graph did not confirm
# ---------------------------------------------------------------------------


def test_an_edge_with_missing_endpoints_is_a_409(either):
    stores = _assert_refused(either, either.post("/api/edges", EDGE_ARGS), 409)
    assert stores["graph"] == "no match (missing node: resource/from925, resource/to925)"
    assert not either.has_edge()

    # The caller can correct it: write the nodes, then send the same request.
    either.env.seed_endpoints()
    assert either.post("/api/edges", EDGE_ARGS).status_code == 200
    assert either.metered() == ["/api/edges"]


def test_an_edge_that_the_graph_did_not_match_is_a_409(rest, monkeypatch):
    rest.env.seed_endpoints()
    monkeypatch.setattr(rest.graph, "upsert_edge", lambda *_a, **_k: False)
    assert _assert_refused(rest, rest.post("/api/edges", EDGE_ARGS), 409)["graph"] == "no match"


@pytest.mark.parametrize(("path", "body", "method"), [
    ("/api/nodes", NODE_ARGS, "upsert_node"), ("/api/edges", EDGE_ARGS, "upsert_edge"),
])
def test_a_graph_exception_is_a_500(either, monkeypatch, path, body, method):
    either.env.seed_endpoints()
    monkeypatch.setattr(either.graph, method, _raise)
    stores = _assert_refused(either, either.post(path, body), 500)
    assert stores["graph"] == "error: RuntimeError"
    assert not either.has_node() and not either.has_edge()


@pytest.mark.parametrize(("path", "body", "store", "method"), [
    ("/api/nodes", NODE_ARGS, "docs", "upsert_node_doc"),
    ("/api/edges", EDGE_ARGS, "sql", "register_edge"),
])
def test_a_rolled_back_unit_is_a_500(single, monkeypatch, path, body, store, method):
    """In one shared transaction the failure of another store undoes the graph write."""
    single.env.seed_endpoints()
    monkeypatch.setattr(getattr(single, store), method, _raise)
    stores = _assert_refused(single, single.post(path, body), 500)
    assert stores["graph"] == "error: rolled back"
    assert not single.has_node() and not single.has_edge()


@pytest.mark.parametrize(("path", "body", "event"), [
    ("/api/nodes", NODE_ARGS, "node_upsert"), ("/api/edges", EDGE_ARGS, "edge_upsert"),
])
def test_an_audit_failure_that_ends_the_transaction_is_a_500(single, monkeypatch, path, body, event):
    """On SQLITE_FULL, SQLite itself rolls back the whole transaction.

    The audit row is optional, so the builder keeps the status of the graph. The unit
    must still report the loss (#822). Only the audit row meets the page limit, so a
    metering row can still be written.
    """
    single.env.seed_endpoints()
    real, lost = single.docs.log_event, []

    def full(event_type, subject_id, details):
        if event_type != event:
            return real(event_type, subject_id, details)
        conn = single.sql.shared_file.connection()  # of the request thread
        limit = conn.execute("PRAGMA max_page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count={conn.execute('PRAGMA page_count').fetchone()[0]}")
        try:
            return real(event_type, subject_id, {**details, "pad": "x" * 2_000_000})
        except sqlite3.OperationalError as exc:
            lost.append((exc.sqlite_errorname, conn.in_transaction))
            raise
        finally:
            conn.execute(f"PRAGMA max_page_count={limit}")

    monkeypatch.setattr(single.docs, "log_event", full)
    stores = _assert_refused(single, single.post(path, body), 500)
    assert lost == [("SQLITE_FULL", False)]  # the fault is the intended one
    assert stores["graph"] == "error: rolled back"
    assert not single.has_node() and not single.has_edge()


def test_a_commit_then_raise_is_a_500(rest, monkeypatch):
    """The graph can hold the row (#495). The response does not claim a success."""
    real = rest.graph.upsert_node

    def commit_then_raise(*args, **kwargs):
        real(*args, **kwargs)
        raise sqlite3.OperationalError(SECRET)

    monkeypatch.setattr(rest.graph, "upsert_node", commit_then_raise)
    assert _assert_refused(rest, rest.post("/api/nodes", NODE_ARGS), 500)["graph"] == "error: OperationalError"
    assert rest.has_node()
    monkeypatch.setattr(rest.graph, "upsert_node", real)
    assert rest.post("/api/nodes", NODE_ARGS).status_code == 200


@pytest.mark.parametrize(("path", "body", "method"), WRITES)
def test_an_unavailable_graph_is_a_503(rest, monkeypatch, path, body, method):  # noqa: ARG001
    graph = MagicMock(wraps=rest.graph)
    graph.available = False
    real = api.OntologyBuilder
    monkeypatch.setattr(api, "OntologyBuilder", lambda _graph, *a, **k: real(graph, *a, **k))
    assert _assert_refused(rest, rest.post(path, body), 503)["graph"] == "unavailable"


@pytest.mark.parametrize("stores", [{"sql": "ok"}, {}, None, {"graph": None}, {"graph": "okay"}])
@pytest.mark.parametrize(("path", "body", "method"), WRITES)
def test_an_unknown_receipt_is_a_500(rest, monkeypatch, path, body, method, stores):
    builder = MagicMock()
    getattr(builder, method).return_value = {"receipt_id": "r927", "stores": stores}
    monkeypatch.setattr(api, "OntologyBuilder", lambda *_a, **_k: builder)
    assert _assert_refused(rest, rest.post(path, body), 500) == (stores or {})


# ---------------------------------------------------------------------------
# A write that raises instead of returning a receipt
# ---------------------------------------------------------------------------


# The operator log has one line for the failure. The REST handler logs the type of an
# exception that reaches it. The builder logs one that it puts in the receipt.
@pytest.mark.parametrize(("error", "code", "graph_status", "logged"), [
    (GraphSchemaMigrationRequired, 503, "unavailable (GraphSchemaMigrationRequired)",
     "GraphSchemaMigrationRequired"),
    (GraphWriteUnavailable, 503, "unavailable (GraphWriteUnavailable)", "GraphWriteUnavailable"),
    (TimeoutError, 500, "error: TimeoutError", "write failed"),
])
@pytest.mark.parametrize(("path", "body", "method"), [
    ("/api/nodes", NODE_ARGS, "upsert_node"), ("/api/edges", EDGE_ARGS, "upsert_edge"),
])
def test_a_refused_write_has_the_same_body(
    either, monkeypatch, caplog, path, body, method, error, code, graph_status, logged
):
    either.env.seed_endpoints()

    def refuse(*_args, **_kwargs):
        raise error(SECRET)

    monkeypatch.setattr(either.graph, method, refuse)
    response = either.post(path, body)
    stores = _assert_refused(either, response, code)
    assert stores["graph"] == graph_status
    assert "retry-after" not in response.headers  # only a write that did not start (#1054)
    assert not either.has_node() and not either.has_edge()
    assert logged in caplog.text


def test_an_exception_outside_the_builder_is_a_500(rest, monkeypatch, caplog):
    """The wait for write.lock can end before the builder runs."""
    monkeypatch.setattr(api, "write_lock", _raise)
    for path, body, source in WRITES:
        stores = _assert_refused(rest, rest.post(path, body), 500)
        assert stores == {"graph": "error: RuntimeError"}
        assert f"{source} failed: RuntimeError" in caplog.text


@pytest.mark.parametrize(("path", "body"), [write[:2] for write in WRITES])
def test_a_failed_default_pack_lookup_has_the_same_body(rest, monkeypatch, path, body):
    """A request without a pack_id reads or creates the default pack before the write."""
    monkeypatch.setattr("opencrab.pack.ownership.ensure_default_pack", _raise)
    stores = _assert_refused(rest, rest.client.post(path, json=body), 500)
    assert stores == {"graph": "error: RuntimeError"}


def test_an_edge_identity_conflict_is_a_422(either):
    """A resend with other properties is a caller error, as for a node."""
    either.env.seed_endpoints()
    assert either.post("/api/edges", {**EDGE_ARGS, "properties": {"note": "one"}}).status_code == 200
    response = either.post("/api/edges", {**EDGE_ARGS, "properties": {"note": "two"}})
    assert response.status_code == 422
    assert response.json() == {"detail": "edge identity conflict: (from925, cites, to925)"}
    assert either.metered() == ["/api/edges"]
