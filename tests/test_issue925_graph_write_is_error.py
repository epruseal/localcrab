"""#925: a graph write that did not land is a tool failure on both eras.

``OntologyBuilder.add_node`` and ``add_edge`` never raise for a per-store
failure. They put a status string in ``stores`` and return the receipt.
``ontology_add_node`` and ``ontology_add_edge`` returned that receipt without a
top-level ``error``, so ``tools/call`` sent an unsaved write as a success.

The graph is the system of record. A graph status that does not confirm the
write adds a fixed top-level ``error`` to the receipt, and every earlier field
stays. A failure of only an optional store (docs, sql, vector) is a partial
success. Its response does not change.

The tests call ``handle_request`` with the real tools, the real builder and
real local stores. Only the failing store call is replaced.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.ownership import create_pack
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests._pack_fixtures import ensure_test_user

pytestmark = pytest.mark.usefixtures("bind_test_principal")

MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
ERAS = ["legacy", "modern"]
PACK = "issue925-pack"
# Literal on purpose: this text is the response contract.
NOT_CONFIRMED = "the graph store did not confirm this write; see stores for the status of each store"
# A store exception text must not reach the response.
SECRET = "secret-925 /srv/private/graph.db"

NODE_ARGS = {
    "space": "resource", "node_type": "Document", "node_id": "n925",
    "properties": {"title": "t925"},
}
EDGE_ARGS = {
    "from_space": "resource", "from_id": "from925", "relation": "cites",
    "to_space": "resource", "to_id": "to925",
}
TOOLS = [
    ("ontology_add_node", NODE_ARGS, "add_node"),
    ("ontology_add_edge", EDGE_ARGS, "add_edge"),
]


class Env:
    def __init__(self, server, ctx, builder, pack_id):
        self.server = server
        self.ctx = ctx
        self.builder = builder
        self.pack_id = pack_id
        self.graph = ctx["graph"]
        self.docs = ctx["docs"]

    def call(self, era, name, arguments):
        params = {"name": name, "arguments": {**arguments, "pack_id": self.pack_id}}
        if era == "modern":
            params["_meta"] = MODERN_META
        response = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        )
        assert "error" not in response, response
        return response["result"]

    def seed_endpoints(self):
        for node_id in ("from925", "to925"):
            receipt = self.builder.add_node(
                "resource", "Document", node_id, {"title": node_id}, pack_id=self.pack_id
            )
            assert receipt["stores"]["graph"] == "ok"


def _build_env(monkeypatch, tmp_path, *, shared=None):
    from opencrab.mcp.server import MCPServer

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    kwargs = {"shared": shared} if shared is not None else {}
    path = str(tmp_path / "single.db")
    graph = LocalGraphStore(path if shared else str(tmp_path / "graph.db"), **kwargs)
    docs = LocalSQLDocStore(path if shared else str(tmp_path / "doc_store.db"), **kwargs)
    sql = SQLStore(f"sqlite:///{path if shared else tmp_path / 'opencrab.db'}", **kwargs)
    ensure_test_user(sql, "test-user")
    pack_id = create_pack(sql, "test-user", PACK)
    builder = OntologyBuilder(graph, docs, sql)
    billing = MagicMock()
    billing.on_node_write.return_value = {"ok": True}
    billing.on_edge_write.return_value = {"ok": True}
    ctx = {"graph": graph, "docs": docs, "sql": sql, "builder": builder,
           "hybrid": MagicMock(), "billing": billing}
    with patch("opencrab.mcp.server.get_settings") as cfg:
        cfg.return_value = MagicMock(
            mcp_server_name="opencrab-test", mcp_server_version="0.0.1", mcp_protocol_versions=None
        )
        server = MCPServer()
    monkeypatch.setattr("opencrab.mcp.tools._get_context", lambda: ctx)
    return Env(server, ctx, builder, pack_id)


def _close(env):
    for key in ("graph", "docs", "sql"):
        env.ctx[key].close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = _build_env(monkeypatch, tmp_path)
    yield built
    _close(built)


@pytest.fixture
def single_env(tmp_path, monkeypatch):
    """Single SQLite file: the stores share one transaction."""
    built = _build_env(monkeypatch, tmp_path, shared=SharedSqliteFile(str(tmp_path / "single.db")))
    yield built
    _close(built)


def _body(result):
    return json.loads(result["content"][0]["text"])


def _assert_failure(result):
    assert result.get("isError") is True, result
    body = _body(result)
    assert body["error"] == NOT_CONFIRMED
    assert "secret-925" not in result["content"][0]["text"]
    return body


def _assert_success(result, era):
    if era == "legacy":
        assert set(result) == {"content"}
    else:
        assert result["isError"] is False
    body = _body(result)
    assert "error" not in body
    return body


def lose_transaction(sql):
    """An audit write during which SQLite ends the whole shared transaction (#822). It is the last write of an edge."""
    def lose(*_args, **_kwargs):
        with sql.shared_file.joined_tx() as conn:
            conn.rollback()
            raise sqlite3.OperationalError(SECRET)

    return lose


def _raise(*_args, **_kwargs):
    raise RuntimeError(SECRET)


class _Vec:
    """Vector store double of a separate-file deployment."""

    available = True

    def get_by_id(self, node_id):  # noqa: ARG002
        return None

    def upsert_texts(self, texts, ids, metadatas):  # noqa: ARG002
        return ids


NODE_KEYS = {"node_id", "space", "node_type", "properties", "receipt_id", "receipt_ts", "stores"}
EDGE_KEYS = {"from", "relation", "to", "receipt_id", "receipt_ts", "stores"}


# ---------------------------------------------------------------------------
# Normal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
class TestLandedWriteIsUnchanged:
    def test_node(self, env, era):
        body = _assert_success(env.call(era, "ontology_add_node", NODE_ARGS), era)
        assert set(body) == NODE_KEYS | {"node_data"}
        assert body["stores"]["graph"] == "ok"
        # No vector store is configured. An absent optional store is normal.
        assert body["stores"]["vector"] == "unavailable"
        env.ctx["billing"].on_node_write.assert_called_once()

    def test_edge(self, env, era):
        env.seed_endpoints()
        body = _assert_success(env.call(era, "ontology_add_edge", EDGE_ARGS), era)
        assert set(body) == EDGE_KEYS
        assert body["stores"]["graph"] == "ok"
        env.ctx["billing"].on_edge_write.assert_called_once()

    @pytest.mark.parametrize(("tool", "arguments", "method"), TOOLS)
    def test_response_is_the_builder_receipt(self, env, era, tool, arguments, method):
        """The handler adds nothing to a landed receipt."""
        receipt = {"receipt_id": "r925", "stores": {"graph": "ok", "docs": "skipped (no text)"}}
        env.ctx["builder"] = MagicMock()
        getattr(env.ctx["builder"], method).return_value = receipt
        result = env.call(era, tool, arguments)
        assert result["content"][0]["text"] == json.dumps(receipt)
        _assert_success(result, era)


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
class TestGraphFailureIsAnError:
    def test_edge_with_a_missing_endpoint(self, env, era):
        body = _assert_failure(env.call(era, "ontology_add_edge", EDGE_ARGS))
        assert set(body) == EDGE_KEYS | {"error", "missing_nodes"}
        assert body["stores"]["graph"] == "no match (missing node: resource/from925, resource/to925)"
        assert body["missing_nodes"] == ["resource/from925", "resource/to925"]
        env.ctx["billing"].on_edge_write.assert_not_called()

    def test_node_when_the_graph_raises(self, env, era, monkeypatch):
        monkeypatch.setattr(env.graph, "upsert_node", _raise)
        body = _assert_failure(env.call(era, "ontology_add_node", NODE_ARGS))
        assert set(body) == NODE_KEYS | {"error"}
        assert body["stores"]["graph"] == "error: RuntimeError"
        assert body["stores"]["docs"] == "skipped (graph write failed)"
        env.ctx["billing"].on_node_write.assert_not_called()

    def test_edge_when_the_graph_raises(self, env, era, monkeypatch):
        env.seed_endpoints()
        monkeypatch.setattr(env.graph, "upsert_edge", _raise)
        body = _assert_failure(env.call(era, "ontology_add_edge", EDGE_ARGS))
        assert body["stores"]["graph"] == "error: RuntimeError"
        env.ctx["billing"].on_edge_write.assert_not_called()

    @pytest.mark.parametrize(("tool", "arguments", "method"), TOOLS)
    def test_graph_unavailable(self, env, era, tool, arguments, method):  # noqa: ARG002
        graph = MagicMock(wraps=env.graph)
        graph.available = False
        env.builder._graph = graph
        body = _assert_failure(env.call(era, tool, arguments))
        assert body["stores"]["graph"] == "unavailable"
        # The cache is invalidated on a failure too: a commit can have landed.
        env.ctx["hybrid"].invalidate_bm25_cache.assert_called_once_with()

    def test_single_file_rollback_of_a_node(self, single_env, era, monkeypatch):
        """In one shared transaction a docs failure rolls the graph back."""
        monkeypatch.setattr(single_env.docs, "upsert_node_doc", _raise)
        body = _assert_failure(single_env.call(era, "ontology_add_node", NODE_ARGS))
        assert body["stores"]["graph"] == "error: rolled back"
        assert single_env.graph.get_node("Document", "n925") is None

    def test_single_file_embedding_failure_of_a_node(self, single_env, era):
        """The embedding runs before the shared transaction. Nothing is saved."""
        shared = single_env.ctx["sql"].shared_file
        vec = SqliteVecStore(shared.db_path, embedding_function=_raise, dim=4, shared=shared)
        single_env.builder._vec = vec
        try:
            body = _assert_failure(single_env.call(era, "ontology_add_node", NODE_ARGS))
            assert body["stores"]["graph"] == "error: rolled back"
            assert body["stores"]["vector"].startswith("error:")
            assert single_env.graph.get_node("Document", "n925") is None
        finally:
            vec.close()

    def test_single_file_rollback_of_an_edge(self, single_env, era, monkeypatch):
        single_env.seed_endpoints()
        monkeypatch.setattr(single_env.docs, "log_event", lose_transaction(single_env.ctx["sql"]))
        body = _assert_failure(single_env.call(era, "ontology_add_edge", EDGE_ARGS))
        assert body["stores"]["graph"] == "error: rolled back"
        assert single_env.graph.get_edge(
            "Document", "from925", "cites", "Document", "to925") is None


# ---------------------------------------------------------------------------
# Edge
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
class TestBoundary:
    @pytest.mark.parametrize("leg", ["docs", "audit", "vector"])
    def test_optional_store_failure_alone_of_a_node_is_not_an_error(
        self, env, era, monkeypatch, leg
    ):
        """Separate files: the node is in the graph, so the write landed. The
        receipt still reports the failed store."""
        env.builder._vec = _Vec()
        owner, method = {
            "docs": (env.docs, "upsert_node_doc"),
            "audit": (env.docs, "log_event"),
            "vector": (env.builder._vec, "upsert_texts"),
        }[leg]
        monkeypatch.setattr(owner, method, _raise)
        body = _assert_success(env.call(era, "ontology_add_node", NODE_ARGS), era)
        assert body["stores"]["graph"] == "ok"
        assert body["stores"][leg] == "error: RuntimeError"
        assert env.graph.get_node("Document", "n925") is not None

    def test_audit_failure_alone_of_an_edge_is_not_an_error(self, env, era, monkeypatch):
        env.seed_endpoints()
        monkeypatch.setattr(env.docs, "log_event", _raise)
        body = _assert_success(env.call(era, "ontology_add_edge", EDGE_ARGS), era)
        assert body["stores"]["graph"] == "ok"
        assert body["stores"]["docs"] == "error: RuntimeError"
        assert env.graph.get_edge("Document", "from925", "cites", "Document", "to925") is not None

    def test_node_commit_then_raise_is_not_confirmed(self, env, era, monkeypatch):
        """The graph holds the row, but the call raised. The status stays
        ``error: ...`` (#495), so the response does not claim a success. The
        graph accepts a resend of the same write."""
        real = env.graph.upsert_node

        def commit_then_raise(*args, **kwargs):
            real(*args, **kwargs)
            raise sqlite3.OperationalError(SECRET)

        monkeypatch.setattr(env.graph, "upsert_node", commit_then_raise)
        body = _assert_failure(env.call(era, "ontology_add_node", NODE_ARGS))
        assert body["stores"]["graph"] == "error: OperationalError"
        assert body["stores"]["docs"].startswith("ok (")
        monkeypatch.setattr(env.graph, "upsert_node", real)
        _assert_success(env.call(era, "ontology_add_node", NODE_ARGS), era)

    def test_edge_commit_then_raise_is_not_confirmed(self, env, era, monkeypatch):
        env.seed_endpoints()
        real = env.graph.upsert_edge

        def commit_then_raise(*args, **kwargs):
            real(*args, **kwargs)
            raise sqlite3.OperationalError(SECRET)

        monkeypatch.setattr(env.graph, "upsert_edge", commit_then_raise)
        body = _assert_failure(env.call(era, "ontology_add_edge", EDGE_ARGS))
        assert body["stores"]["graph"] == "error: OperationalError"
        monkeypatch.setattr(env.graph, "upsert_edge", real)
        _assert_success(env.call(era, "ontology_add_edge", EDGE_ARGS), era)

    @pytest.mark.parametrize(("tool", "arguments", "method"), TOOLS)
    @pytest.mark.parametrize("receipt", [
        {"receipt_id": "r925", "stores": {"sql": "ok"}},
        {"receipt_id": "r925", "stores": {}},
        {"receipt_id": "r925"},
        {"receipt_id": "r925", "stores": {"graph": None}},
    ])
    def test_receipt_without_a_graph_confirmation_is_an_error(
        self, env, era, receipt, tool, arguments, method
    ):
        env.ctx["builder"] = MagicMock()
        getattr(env.ctx["builder"], method).return_value = receipt
        body = _assert_failure(env.call(era, tool, arguments))
        assert {k: v for k, v in body.items() if k != "error"} == receipt


def test_builder_receipt_has_no_error_key(env):
    """REST and CLI call the builder directly. Their receipts do not change."""
    receipt = env.builder.add_edge(**EDGE_ARGS, pack_id=env.pack_id)
    assert set(receipt) == EDGE_KEYS | {"missing_nodes"}
