"""#1011, #993: an MCP write result says what the stores have and why a write was refused.

``pack_ingest`` returned ``text_ingested: true`` for every text that it tried to write.
A rolled-back text and a failed text were also true, and nothing named the reason when the
pack was being deleted (#1011). ``ontology_add_edge`` hid an edge identity conflict behind
the exception type (#993).

The tests call ``handle_request`` with the real tools, the real builder and real local
stores. Only the failing store call is replaced. ``five-files`` commits each store
separately. ``single-file`` has one shared transaction.
"""

from __future__ import annotations

import pytest

from opencrab.common.graph_identity import GraphWriteUnavailable
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET
from opencrab.pack.ownership import create_pack
from tests.test_issue925_graph_write_is_error import (
    EDGE_ARGS,
    ERAS,
    NODE_ARGS,
    SECRET,
    _body,
    _raise,
)
from tests.test_issue948_rest_source_write_status import _rest, _without_docs

pytestmark = pytest.mark.usefixtures("bind_test_principal")

BODY = "body 1011"
SID = "s1011"
DERIVED = f"{SID}#text"
CONFLICT = "edge identity conflict: (from925, cites, to925)"
# How the text gets to the stores. ``derived``: a LogEntry already has the source id.
ROUTES = ["direct", "derived", "source"]


class Mcp:
    def __init__(self, rest):
        self.rest, self.env, self.pack_id = rest, rest.env, rest.env.pack_id
        self.graph, self.docs, self.vec, self.sql = rest.graph, rest.docs, rest.vec, rest.sql
        self.billing = rest.env.ctx["billing"]
        self.billing.on_ingest.return_value = {"ok": True}
        self.env.builder = OntologyBuilder(self.graph, self.docs, rest.sql, vec=self.vec)
        self.env.ctx["builder"] = self.env.builder

    def prepare(self, route):
        """Store the LogEntry that sends the text to a derived id."""
        if route == "derived":
            receipt = self.env.builder.add_node(
                "evidence", "LogEntry", SID, {"message": "turn"}, pack_id=self.pack_id)
            assert receipt["stores"]["graph"] == "ok"

    def ingest(self, route="direct", era="modern", **fields):
        """Send the text through one route. Return the body of the result."""
        arguments = {"text": BODY, "source_id": SID, "text_as_node": route != "source", **fields}
        result = self.env.call(era, "pack_ingest", arguments)
        body = _body(result)
        assert (result.get("isError") is True) == (body["status"] == "partial"), result
        assert "secret-925" not in result["content"][0]["text"]
        return body

    def has_text(self, node_id):
        """The stores that have the text. This is the fact ``text_ingested`` reports."""
        node = self.graph.get_node("TextUnit", node_id) or {}
        doc = self.docs.get_node_doc("evidence", node_id) or {}
        source = self.docs.get_source(node_id) or {}
        vector = self.vec.get_by_id(node_id) or {}
        found = {
            "graph": node.get("text"),
            "docs": (doc.get("properties") or {}).get("text"),
            "documents": source.get("text"),
            "vector": vector.get("document"),
        }
        return {name for name, text in found.items() if text and BODY in text}


def _node_id(route):
    return DERIVED if route == "derived" else SID


def _mcp(monkeypatch, tmp_path, *, single):
    for rest in _rest(monkeypatch, tmp_path, single=single):
        yield Mcp(rest)


@pytest.fixture
def five(tmp_path, monkeypatch):
    yield from _mcp(monkeypatch, tmp_path, single=False)


@pytest.fixture
def single(tmp_path, monkeypatch):
    yield from _mcp(monkeypatch, tmp_path, single=True)


@pytest.fixture(params=["five-files", "single-file"])
def either(request, tmp_path, monkeypatch):
    yield from _mcp(monkeypatch, tmp_path, single=request.param == "single-file")


# ---------------------------------------------------------------------------
# #1011: a text that a store has
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_saved_text_is_ingested(either, route):
    either.prepare(route)
    body = either.ingest(route)
    assert body["status"] == "ok" and body["text_ingested"] is True, body
    assert body["evidence_node"] == _node_id(route)
    assert not {"refused", "retryable", "reject_codes"} & set(body)
    assert either.has_text(_node_id(route)) >= {"graph", "docs", "vector"}
    either.billing.on_ingest.assert_called_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(("store", "method"), [("docs", "upsert_node_doc"), ("vec", "upsert_texts")])
def test_a_failed_optional_store_keeps_the_text_in_separate_files(five, monkeypatch, route, store, method):
    five.prepare(route)
    monkeypatch.setattr(getattr(five, store), method, _raise)
    body = five.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is True, body
    assert body["retryable"] is True and "refused" not in body
    five.billing.on_ingest.assert_called_once()


def test_a_long_id_is_ingested_without_a_graph_node(five):
    source_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    body = five.ingest("source", source_id=source_id)
    assert body["status"] == "ok" and body["text_ingested"] is True, body
    assert five.has_text(source_id) == {"documents", "vector"}
    five.billing.on_ingest.assert_called_once()


@pytest.mark.parametrize("saved_in", ["documents", "vector"])
def test_one_store_confirms_a_text_without_a_graph_node(five, monkeypatch, saved_in):
    source_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    if saved_in == "documents":
        monkeypatch.setattr(five.vec, "upsert_texts", _raise)
    else:
        _without_docs(five.rest, monkeypatch)
    body = five.ingest("source", source_id=source_id)
    assert body["text_ingested"] is True, body
    assert five.has_text(source_id) == {saved_in}
    five.billing.on_ingest.assert_called_once()


# ---------------------------------------------------------------------------
# #1011: a graph write that raises, before and after its commit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_graph_exception_before_the_commit_is_not_ingested(either, monkeypatch, route):
    either.prepare(route)
    monkeypatch.setattr(either.graph, "upsert_node", _raise_for_text_unit(either, commit=False))
    body = either.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is False, body
    assert body["retryable"] is True and body["evidence_node"] is None
    assert either.has_text(SID) == either.has_text(DERIVED) == set()
    either.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize("route", ROUTES)
def test_a_graph_exception_after_the_commit_is_ingested(five, monkeypatch, route):
    """The builder finds the node, so the node document has the text (#495)."""
    five.prepare(route)
    monkeypatch.setattr(five.graph, "upsert_node", _raise_for_text_unit(five, commit=True))
    body = five.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is True, body
    assert body["retryable"] is True
    assert five.has_text(_node_id(route)) >= {"graph", "docs"}
    # The graph did not confirm the write, so it is not billed.
    five.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize("route", ROUTES)
def test_a_committed_node_is_ingested_when_its_document_fails(five, monkeypatch, route):
    """The registry is written only when the graph has the node, so it confirms the text."""
    five.prepare(route)
    monkeypatch.setattr(five.graph, "upsert_node", _raise_for_text_unit(five, commit=True))
    monkeypatch.setattr(five.docs, "upsert_node_doc", _raise)
    monkeypatch.setattr(five.vec, "upsert_texts", _raise)
    body = five.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is True, body
    assert five.has_text(_node_id(route)) == {"graph"}
    five.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize("only", ["graph", "docs", "vector"])
def test_one_store_confirms_a_committed_node(five, monkeypatch, only):
    """Every other status is an error."""
    if only != "graph":
        monkeypatch.setattr(five.graph, "upsert_node", _raise_for_text_unit(five, commit=True))
    if only != "docs":
        monkeypatch.setattr(five.docs, "upsert_node_doc", _raise)
    if only != "vector":
        monkeypatch.setattr(five.vec, "upsert_texts", _raise)
    monkeypatch.setattr(five.sql, "register_node", _raise)
    body = five.ingest("direct")
    assert body["status"] == "partial" and body["text_ingested"] is True, body
    assert five.has_text(SID) == {"graph", only}


def test_a_committed_node_that_no_store_confirms_is_not_ingested(five, monkeypatch):
    """The known limit: every status is an error. The same request then confirms the node."""
    with monkeypatch.context() as patch:
        patch.setattr(five.graph, "upsert_node", _raise_for_text_unit(five, commit=True))
        patch.setattr(five.docs, "upsert_node_doc", _raise)
        patch.setattr(five.sql, "register_node", _raise)
        patch.setattr(five.vec, "upsert_texts", _raise)
        body = five.ingest("direct")
    assert body["text_ingested"] is False and body["retryable"] is True, body
    assert five.has_text(SID) == {"graph"}
    body = five.ingest("direct")
    assert body["status"] == "ok" and body["text_ingested"] is True, body


def _raise_for_text_unit(mcp, *, commit):
    """``upsert_node`` that raises a driver error for a TextUnit it accepts."""
    real = mcp.graph.upsert_node

    def upsert_node(node_type, node_id, *args, **kwargs):
        if commit or mcp.graph.lookup_node_type(node_id) is not None:
            real(node_type, node_id, *args, **kwargs)
        raise RuntimeError(SECRET)

    return upsert_node


# ---------------------------------------------------------------------------
# #1011: a text that no store has
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_failed_embedding_that_rolls_back_is_not_ingested(single, monkeypatch, route):
    single.prepare(route)
    monkeypatch.setattr(single.vec, "_ef", _raise)
    body = single.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is False, body
    assert body["retryable"] is True and "refused" not in body
    assert single.has_text(SID) == single.has_text(DERIVED) == set()
    single.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize(("route", "store", "method"), [
    ("direct", "docs", "upsert_node_doc"),
    ("direct", "sql", "register_node"),
    ("source", "docs", "upsert_source"),
    ("source", "vec", "upsert_precomputed"),
])
def test_a_late_failure_that_rolls_back_is_not_ingested(single, monkeypatch, route, store, method):
    """The graph and maybe other stores wrote the text before this failure."""
    monkeypatch.setattr(getattr(single, store), method, _raise)
    body = single.ingest(route)
    assert body["status"] == "partial" and body["text_ingested"] is False, body
    assert single.has_text(SID) == set()
    single.billing.on_ingest.assert_not_called()


def test_a_failed_source_row_with_a_long_id_is_not_ingested(five, monkeypatch):
    """A long id has no graph node, and the vector follows the source row."""
    source_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    monkeypatch.setattr(five.docs, "upsert_source", _raise)
    body = five.ingest("source", source_id=source_id)
    assert body["status"] == "partial" and body["text_ingested"] is False, body
    assert five.has_text(source_id) == set()
    five.billing.on_ingest.assert_not_called()


# ---------------------------------------------------------------------------
# #1011: the reason of the refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("route", ROUTES)
def test_a_text_for_a_pack_in_deletion_says_why(single, monkeypatch, route, era):
    single.prepare(route)
    if route == "derived":
        # An earlier deletion stops the write to the source id. This one starts after it.
        real = single.env.builder.add_node

        def add_node(*args, **kwargs):
            if kwargs.get("node_id") == DERIVED:
                single.rest.start_deletion(single.pack_id)
            return real(*args, **kwargs)

        monkeypatch.setattr(single.env.builder, "add_node", add_node)
    else:
        single.rest.start_deletion(single.pack_id)
    body = single.ingest(route, era)
    assert body["status"] == "partial" and body["text_ingested"] is False, body
    assert body["refused"] == "pack_changed"
    # The deletion ends without a change to the input, so a resend can succeed.
    assert body["retryable"] is True and "reject_codes" not in body
    assert single.has_text(SID) == single.has_text(DERIVED) == set()
    single.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize("items", [{"nodes": [NODE_ARGS]}, {"edges": [EDGE_ARGS]}])
def test_an_item_for_a_pack_in_deletion_says_why(single, items):
    single.env.seed_endpoints()
    single.rest.start_deletion(single.pack_id)
    body = _body(single.env.call("modern", "pack_ingest", items))
    assert body["status"] == "partial" and body["refused"] == "pack_changed", body
    assert body["retryable"] is True and body["added_nodes"] == body["added_edges"] == 0


def _refuse_all_writes(*_args, **_kwargs):
    raise GraphWriteUnavailable("secret-925")


def test_a_graph_that_refuses_all_writes_has_its_own_reason(five, monkeypatch):
    monkeypatch.setattr(five.graph, "upsert_node", _refuse_all_writes)
    body = five.ingest("source")
    assert body["refused"] == "graph_unavailable" and body["text_ingested"] is False, body
    assert body["retryable"] is True


def test_the_first_reason_in_the_order_nodes_edges_text_is_reported(five, monkeypatch):
    """A request can have two reasons. The response has one."""
    real = five.env.builder.add_node

    def add_node(*args, **kwargs):
        return {**real(*args, **kwargs), "refused": "pack_changed"}

    monkeypatch.setattr(five.env.builder, "add_node", add_node)
    monkeypatch.setattr(five.graph, "upsert_node", _refuse_text_unit(five.graph.upsert_node))
    body = five.ingest("source", nodes=[NODE_ARGS])
    assert body["refused"] == "pack_changed" and body["status"] == "partial", body


def _refuse_text_unit(real):
    def upsert_node(node_type, *args, **kwargs):
        if node_type == "TextUnit":
            raise GraphWriteUnavailable("secret-925")
        return real(node_type, *args, **kwargs)

    return upsert_node


def test_pack_create_does_not_repeat_the_field(five, monkeypatch):
    monkeypatch.setattr(five.graph, "upsert_node", _refuse_text_unit(five.graph.upsert_node))
    response = five.env.server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pack_create",
            "arguments": {"title": "New", "text": BODY, "text_as_node": False},
        }})
    body = _body(response["result"])
    assert body["text_ingested"] is False and body["status"] == "partial", body
    assert not {"refused", "retryable", "reject_codes"} & set(body)


# ---------------------------------------------------------------------------
# #993: an edge identity conflict
# ---------------------------------------------------------------------------


def _seed_edge(mcp):
    mcp.env.seed_endpoints()
    mcp.env.builder.add_edge(**EDGE_ARGS, properties={"note": "stored-993"}, pack_id=mcp.pack_id)
    return _edge(mcp)


def _edge(mcp):
    return mcp.graph.get_edge("Document", "from925", "cites", "Document", "to925")


CHANGED_EDGE = {**EDGE_ARGS, "properties": {"note": "sent-993"}}


@pytest.mark.parametrize("era", ERAS)
def test_add_edge_says_that_the_edge_conflicts(either, era):
    before = _seed_edge(either)
    result = either.env.call(era, "ontology_add_edge", CHANGED_EDGE)
    assert result["isError"] is True
    assert _body(result) == {"error": CONFLICT, "valid": False}
    assert "stored-993" not in result["content"][0]["text"]
    assert _edge(either) == before
    either.billing.on_edge_write.assert_not_called()


@pytest.mark.parametrize("era", ERAS)
def test_pack_ingest_says_that_the_edge_conflicts(either, era):
    before = _seed_edge(either)
    result = either.env.call(era, "pack_ingest", {"edges": [CHANGED_EDGE]})
    body = _body(result)
    assert result["isError"] is True
    assert body["edge_errors"] == [f"from925→to925: {CONFLICT}"], body
    assert body["retryable"] is False and body["reject_codes"] == ["edge_identity_conflict"], body
    assert body["added_edges"] == 0
    assert "stored-993" not in result["content"][0]["text"]
    assert _edge(either) == before
    either.billing.on_ingest.assert_not_called()


@pytest.mark.parametrize(("tool", "arguments"), [
    ("ontology_add_edge", CHANGED_EDGE), ("pack_ingest", {"edges": [CHANGED_EDGE]}),
])
def test_an_edge_of_another_pack_stays_unnamed(either, tool, arguments):
    """The ownership check answers first, with one text for every foreign pack."""
    _seed_edge(either)
    either.env.pack_id = create_pack(either.rest.sql, "test-user", "issue993-other")
    result = either.env.call("modern", tool, arguments)
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert either.pack_id not in text and "stored-993" not in text


@pytest.mark.parametrize(("tool", "arguments"), [
    ("ontology_add_edge", EDGE_ARGS), ("pack_ingest", {"edges": [EDGE_ARGS]}),
])
def test_a_conflict_raised_outside_the_package_keeps_the_type_name_only(
        five, monkeypatch, tool, arguments):
    from opencrab.common.graph_identity import EdgeIdentityConflict

    def conflict(*_args, **_kwargs):
        raise EdgeIdentityConflict(SECRET)

    five.env.seed_endpoints()
    monkeypatch.setattr(five.graph, "upsert_edge", conflict)
    result = five.env.call("modern", tool, arguments)
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert "EdgeIdentityConflict" in text and "secret-925" not in text
    if tool == "pack_ingest":
        # A request can have more than one edge.
        assert _body(result)["edge_errors"][0].startswith("from925→to925: ")
