"""#146 P1(a): cross-pack identity-ownership guard.

``_ingest_into_pack``/``pack_create`` upsert nodes/edges/sources keyed by a
CALLER-supplied identity (node_id / edge endpoints / source_id), not a
server-generated key. Before this guard, a caller writing into their own
(writable) pack could silently overwrite a slot already attributed to a
DIFFERENT pack simply by naming the same identity -- an upsert with no
ownership check (#143 invariant 4). These tests reproduce the design doc's
"재현 테스트 (신규)" list for P1(a) (items 1-13; item 14 -- the get_edge
3-backend contract itself -- lives in test_graph_protocol_contract.py).

Uses a REAL LocalGraphStore for the graph slot wherever the test needs to
prove "the original row is truly unchanged" or exercise the real upsert/get
conflict keys -- a MagicMock graph would only prove the mock was or wasn't
called, not that a write actually landed or didn't. mongo/chroma/sql/builder
stay MagicMock (this module isn't testing THEIR write paths, only whether
the identity guard gates the call to ``builder.add_node``/``add_edge``).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from opencrab.mcp.tools import _ingest_into_pack
from opencrab.stores.local_graph_store import LocalGraphStore

pytestmark = pytest.mark.usefixtures("bind_test_principal")


def _ctx(graph, **overrides):
    """A ctx with a REAL graph store (caller-provided) and MagicMock
    everything else, pre-configured to the "no conflicting store" baseline
    (see test_tools_handlers_direct.py's _base_ctx for the same convention)
    so a test only has to override the ONE slot it wants to exercise."""
    builder = MagicMock()
    builder.add_node.return_value = {"stores": {"graph": "ok"}}
    builder.add_edge.return_value = {"stores": {"graph": "ok"}}
    mongo = MagicMock()
    mongo.available = True
    mongo.get_node_doc.return_value = None
    mongo.get_source.return_value = None
    chroma = MagicMock()
    chroma.available = True
    chroma.get_by_id.return_value = None
    ctx = {
        "neo4j": graph,
        "mongo": mongo,
        "chroma": chroma,
        "sql": MagicMock(),
        "builder": builder,
        "hybrid": MagicMock(),
        "billing": MagicMock(),
    }
    ctx.update(overrides)
    return ctx


@pytest.fixture
def graph(tmp_path):
    store = LocalGraphStore(str(tmp_path / "graph.db"))
    yield store
    store.close()


# ---------------------------------------------------------------------------
# 1. Foreign node identity -> rejected, nothing written, original row intact.
# ---------------------------------------------------------------------------


def test_foreign_node_identity_rejected(graph):
    graph.upsert_node("Entity", "e1", {"pack_id": "other-pack", "name": "orig"})
    before = graph.get_node("Entity", "e1")

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 0
    assert result["node_errors"] == [
        "e1: identity is already attributed to a different pack"
    ]
    ctx["builder"].add_node.assert_not_called()
    assert graph.get_node("Entity", "e1") == before


# ---------------------------------------------------------------------------
# 2. Same-pack identity -> passes (regression guard).
# ---------------------------------------------------------------------------


def test_same_pack_identity_passes(graph):
    graph.upsert_node("Entity", "e1", {"pack_id": "my-pack"})

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 1
    assert result["node_errors"] == []
    ctx["builder"].add_node.assert_called_once()


# ---------------------------------------------------------------------------
# 3. Unattributed legacy row (no pack_id) -> passes.
# ---------------------------------------------------------------------------


def test_legacy_unattributed_node_passes(graph):
    graph.upsert_node("Entity", "e1", {})  # no pack_id at all

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 1
    assert result["node_errors"] == []


# ---------------------------------------------------------------------------
# 4. Same node_id, different node_type, foreign pack -> rejected.
#    get_node(type, id) misses (wrong type) but get_node_by_id(id) catches
#    it -- the Kuzu-MERGE-key / vector-slot reproduction case.
# ---------------------------------------------------------------------------


def test_same_node_id_different_type_foreign_pack_rejected(graph):
    graph.upsert_node("OtherType", "shared-id", {"pack_id": "other-pack"})

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "shared-id"}],
        )

    assert result["added_nodes"] == 0
    assert result["node_errors"] == [
        "shared-id: identity is already attributed to a different pack"
    ]
    ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 5. doc_nodes slot ALONE is foreign (properties.pack_id); graph/vector are
#    clean -> rejected (v2 결함 1 반례: extraction path must be
#    properties.pack_id, not top-level).
# ---------------------------------------------------------------------------


def test_doc_nodes_slot_only_foreign_rejected(graph):
    ctx = _ctx(graph)
    ctx["mongo"].get_node_doc.return_value = {"properties": {"pack_id": "other-pack"}}

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 0
    assert result["node_errors"] == [
        "e1: identity is already attributed to a different pack"
    ]
    ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 6. vector slot ALONE is foreign (metadata.pack_id) -> rejected.
# ---------------------------------------------------------------------------


def test_vector_slot_only_foreign_rejected(graph):
    ctx = _ctx(graph)
    ctx["chroma"].get_by_id.return_value = {"metadata": {"pack_id": "other-pack"}}

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 0
    assert result["node_errors"] == [
        "e1: identity is already attributed to a different pack"
    ]
    ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Foreign edge identity -> rejected, original edge properties unchanged.
# ---------------------------------------------------------------------------


def test_foreign_edge_identity_rejected(graph):
    graph.upsert_node("Entity", "a", {"pack_id": "my-pack"})
    graph.upsert_node("Entity", "b", {"pack_id": "my-pack"})
    graph.upsert_edge("Entity", "a", "related_to", "Entity", "b", {"pack_id": "other-pack"})
    before = graph.get_edge("Entity", "a", "related_to", "Entity", "b")

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[{
                "from_space": "concept", "from_id": "a", "relation": "related_to",
                "to_space": "concept", "to_id": "b",
            }],
        )

    assert result["added_edges"] == 0
    assert result["edge_errors"] == [
        "a->b: edge identity is already attributed to a different pack"
    ]
    ctx["builder"].add_edge.assert_not_called()
    assert graph.get_edge("Entity", "a", "related_to", "Entity", "b") == before


# ---------------------------------------------------------------------------
# 7b. #162: an endpoint's lookup_node_type call itself cannot answer
#     (GraphReadCapabilityUnavailable, distinct from "node absent") -- the
#     edge must be refused and that refusal must reach the caller as an
#     edge_errors entry / status="partial", not just a log line. This pins
#     the team-lead's merge condition: #41(A-4)'s store_write_failures()
#     aggregation is never even reached here, because this module's own
#     pre-add_edge endpoint probe (the `lookup(item_from_id)` call above)
#     raises before `builder.add_edge` is called, and that raise is caught
#     by this loop's bare `except Exception` and appended to edge_errors
#     directly -- so the report is confirmed for this call path.
# ---------------------------------------------------------------------------


def test_endpoint_lookup_unavailable_is_reported_not_silently_dropped(graph):
    from opencrab.common.graph_identity import GraphReadCapabilityUnavailable

    graph.upsert_node("Entity", "a", {"pack_id": "my-pack"})
    graph.upsert_node("Entity", "b", {"pack_id": "my-pack"})
    real_lookup = graph.lookup_node_type

    def _flaky_lookup(node_id):
        if node_id == "a":
            raise GraphReadCapabilityUnavailable(f"simulated read fault for {node_id!r}")
        return real_lookup(node_id)

    graph.lookup_node_type = _flaky_lookup

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[{
                "from_space": "concept", "from_id": "a", "relation": "related_to",
                "to_space": "concept", "to_id": "b",
            }],
        )

    assert result["status"] == "partial"
    assert result["added_edges"] == 0
    assert len(result["edge_errors"]) == 1
    # #895: the fault is raised outside the opencrab package (this test), so
    # the item error names the type only, not the store's message.
    assert result["edge_errors"][0] == "a->b: GraphReadCapabilityUnavailable"
    ctx["builder"].add_edge.assert_not_called()
    assert graph.get_edge("Entity", "a", "related_to", "Entity", "b") is None


# ---------------------------------------------------------------------------
# 8. source_id targets a foreign evidence/TextUnit node -> rejected,
#    stores["evidence_node"] carries the same message.
# ---------------------------------------------------------------------------


def test_foreign_evidence_textunit_rejected(graph):
    graph.upsert_node(
        "TextUnit", "victim-src", {"pack_id": "other-pack"}, space_id="evidence"
    )

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack", text="hijack attempt", source_id="victim-src",
        )

    assert result["evidence_node"] is None
    assert result["node_errors"] == [
        "victim-src: identity is already attributed to a different pack"
    ]
    assert result["stores"]["evidence_node"] == (
        "victim-src: identity is already attributed to a different pack"
    )
    assert result["text_ingested"] is False  # an identity rejection stores nothing (#470)
    ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 9. text_as_node=False + foreign source_id (doc_sources.metadata.pack_id)
#    -> rejected, hybrid.ingest AND mongo.upsert_source both skipped.
# ---------------------------------------------------------------------------


def test_legacy_text_path_foreign_source_rejected(graph):
    ctx = _ctx(graph)
    ctx["mongo"].get_source.return_value = {"metadata": {"pack_id": "other-pack"}}

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack", text="legacy text", source_id="victim-src", text_as_node=False,
        )

    assert result["text_ingested"] is False
    assert result["node_errors"] == [
        "victim-src: source identity is already attributed to a different pack"
    ]
    ctx["hybrid"].ingest.assert_not_called()
    ctx["mongo"].upsert_source.assert_not_called()


# ---------------------------------------------------------------------------
# 10. fail-closed: missing probe method / probe exception / non-dict return
#     -> each rejected, never silently treated as "no conflict".
# ---------------------------------------------------------------------------


def test_probe_method_missing_fails_closed(graph):
    """spec=["available"] makes every OTHER attribute raise AttributeError
    on access -- getattr(store, "get_node", None) must resolve that to
    "method absent", not propagate the AttributeError."""
    no_probe_graph = MagicMock(spec=["available"])
    no_probe_graph.available = True

    ctx = _ctx(no_probe_graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["node_errors"] == [
        "e1: cannot verify existing ownership on this backend"
    ]
    ctx["builder"].add_node.assert_not_called()


def test_probe_exception_fails_closed(graph):
    ctx = _ctx(graph)
    ctx["mongo"].get_node_doc.side_effect = RuntimeError("mongo down")

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["node_errors"] == [
        "e1: cannot verify existing ownership on this backend"
    ]
    ctx["builder"].add_node.assert_not_called()


def test_probe_non_dict_return_fails_closed(graph):
    ctx = _ctx(graph)
    ctx["mongo"].get_node_doc.return_value = "not-a-dict"

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["node_errors"] == [
        "e1: cannot verify existing ownership on this backend"
    ]
    ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 11. Unavailable store -> its probe is skipped (never fail-closed, never
#     consulted for a conflict).
# ---------------------------------------------------------------------------


def test_unavailable_store_probe_is_skipped(graph):
    ctx = _ctx(graph)
    ctx["mongo"].available = False
    # If this were probed despite being unavailable, it would fail-closed
    # (an exception) -- proving it is instead skipped entirely.
    ctx["mongo"].get_node_doc.side_effect = RuntimeError("would fail-close if probed")

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "e1"}],
        )

    assert result["added_nodes"] == 1
    assert result["node_errors"] == []


# ---------------------------------------------------------------------------
# 12. Kuzu get_edge returns a parsed dict (not a raw JSON string), and a
#     same-pack edge re-ingest passes end-to-end through the real guard
#     (v2 결함 2 반례).
# ---------------------------------------------------------------------------


def test_kuzu_same_pack_edge_reingest_is_capability_negative():
    from opencrab.common.graph_identity import (
        GraphReadCapabilityUnavailable,
        GraphWriteCapabilityUnavailable,
    )
    from opencrab.stores.kuzu_graph_store import KuzuUnavailableGraphStore

    kuzu_graph = KuzuUnavailableGraphStore()
    assert kuzu_graph.available is False
    with pytest.raises(GraphWriteCapabilityUnavailable):
        kuzu_graph.upsert_edge(
            "Entity", "a", "related_to", "Entity", "b", {"pack_id": "my-pack"}
        )
    with pytest.raises(GraphReadCapabilityUnavailable):
        kuzu_graph.get_edge("Entity", "a", "related_to", "Entity", "b")


# ---------------------------------------------------------------------------
# 13. pack_create + graph unavailable -> pre-blocked BEFORE the registry row
#     is created; no store written at all (v2 결함 4 반례).
# ---------------------------------------------------------------------------


def test_pack_create_graph_unavailable_blocks_before_registry_row(tmp_path):
    from opencrab.mcp.tools import pack_create
    from opencrab.pack.ownership import get_pack
    from opencrab.stores.sql_store import SQLStore

    sql = SQLStore("sqlite:///:memory:")
    unavailable_graph = MagicMock()
    unavailable_graph.available = False
    builder = MagicMock()
    ctx = {
        "neo4j": unavailable_graph,
        "mongo": MagicMock(),
        "chroma": MagicMock(),
        "sql": sql,
        "builder": builder,
        "hybrid": MagicMock(),
        "billing": MagicMock(),
    }

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = pack_create(title="Unavailable Graph", pack_id="unavail-pack")

    assert result == {"error": "graph store unavailable"}
    assert get_pack(sql, "unavail-pack") is None
    builder.add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 15-16. Grammar validation runs BEFORE any store probe.
#
# The probes hand node_type/relation to graph.get_node/get_edge, and
# Neo4jStore interpolates both into Cypher as identifiers
# (f"MATCH (n:{node_type} ...)", "-[r:{relation}]->"). Before this guard
# existed, a caller-supplied node_type/relation reached a store only after
# builder.add_node/add_edge had run the 9-space whitelist check, so an
# unvalidated identifier could never be interpolated. These tests pin that
# ordering: an item whose node_type/relation is not in the manifest must be
# rejected with ZERO probe calls, so no crafted identifier is ever passed to
# a store method at all.
# ---------------------------------------------------------------------------


_CYPHER_INJECTION_NODE_TYPE = "X) DETACH DELETE (n) //"
_CYPHER_INJECTION_RELATION = "R]->() WITH 1 AS z MATCH (n) DETACH DELETE n //"


def _spy_graph():
    """An available graph store that records every probe call. Returns real
    endpoint types from lookup_node_type so the EDGE test cannot pass for the
    wrong reason -- with the default None the edge probe is skipped even
    without validation, which would make the assertion vacuous."""
    graph = MagicMock()
    graph.available = True
    graph.get_node.return_value = None
    graph.get_node_by_id.return_value = None
    graph.get_edge.return_value = None
    graph.lookup_node_type.return_value = "Entity"
    return graph


def test_invalid_node_type_rejected_before_any_probe():
    graph = _spy_graph()
    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[
                {
                    "space": "concept",
                    "node_type": _CYPHER_INJECTION_NODE_TYPE,
                    "node_id": "n1",
                }
            ],
        )

    graph.get_node.assert_not_called()
    graph.get_node_by_id.assert_not_called()
    ctx["mongo"].get_node_doc.assert_not_called()
    ctx["chroma"].get_by_id.assert_not_called()
    ctx["builder"].add_node.assert_not_called()
    assert result["added_nodes"] == 0
    assert len(result["node_errors"]) == 1
    assert result["status"] == "partial"


def test_invalid_relation_rejected_before_any_probe():
    graph = _spy_graph()
    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": _CYPHER_INJECTION_RELATION,
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    # lookup_node_type also takes caller ids; validation gates the whole
    # block, so not even the endpoint resolution runs.
    graph.lookup_node_type.assert_not_called()
    graph.get_edge.assert_not_called()
    ctx["builder"].add_edge.assert_not_called()
    assert result["added_edges"] == 0
    assert len(result["edge_errors"]) == 1
    assert result["status"] == "partial"


# ---------------------------------------------------------------------------
# 17. The grammar rejection keeps the PRE-guard response contract: the error
#     lands in node_errors/edge_errors (not as a top-level failure) and names
#     the grammar problem, exactly as builder's own ValueError used to.
# ---------------------------------------------------------------------------


def test_grammar_rejection_reports_grammar_error_not_ownership(graph):
    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "NotAType", "node_id": "n1"}],
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": "not_a_relation",
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    assert len(result["node_errors"]) == 1
    assert len(result["edge_errors"]) == 1
    assert "NotAType" in result["node_errors"][0]
    assert "not_a_relation" in result["edge_errors"][0]
    # NOT the ownership/unverifiable wording -- a grammar problem must not be
    # reported as an identity conflict.
    assert "attributed to a different pack" not in result["node_errors"][0]
    assert "cannot verify existing ownership" not in result["node_errors"][0]


# ---------------------------------------------------------------------------
# 18. Valid items still go through untouched (the ordering change must not
#     cost anything on the happy path).
# ---------------------------------------------------------------------------


def test_valid_items_still_pass_after_validation_moved_earlier(graph):
    graph.upsert_node("Entity", "a", {"pack_id": "my-pack"})
    graph.upsert_node("Entity", "b", {"pack_id": "my-pack"})

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            nodes=[{"space": "concept", "node_type": "Entity", "node_id": "c"}],
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": "related_to",
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    assert result["node_errors"] == []
    assert result["edge_errors"] == []
    assert result["added_nodes"] == 1
    assert result["added_edges"] == 1
    assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# 19. pack_create's anchor identity conflict takes the existing "anchor
#     failed" branch: compensating delete_pack_row, error response, and NO
#     registry row left behind.
# ---------------------------------------------------------------------------


def test_pack_create_anchor_identity_conflict_compensates_registry(graph):
    from opencrab.mcp.tools import pack_create
    from opencrab.pack.ownership import get_pack
    from opencrab.stores.sql_store import SQLStore

    # A pre-existing anchor node for the slug pack_create is about to take,
    # attributed to a pack the caller does not own.
    graph.upsert_node("Dataset", "dataset:anchor-pack", {"pack_id": "other-pack"})
    before = graph.get_node("Dataset", "dataset:anchor-pack")

    sql = SQLStore("sqlite:///:memory:")
    from tests._pack_fixtures import ensure_test_user

    ensure_test_user(sql, "test-user")
    ctx = _ctx(graph, sql=sql)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = pack_create(title="Anchor Pack", pack_id="anchor-pack")

    assert "error" in result
    assert "attributed to a different pack" in result["error"]
    # The compensating delete ran: no orphaned registry row pointing at an
    # anchor that was never written.
    assert get_pack(sql, "anchor-pack") is None
    ctx["builder"].add_node.assert_not_called()
    assert graph.get_node("Dataset", "dataset:anchor-pack") == before


# ---------------------------------------------------------------------------
# 20. SQL get_edge keys on all five columns: a wrong endpoint TYPE misses,
#     the same way a wrong relation or reversed direction does.
# ---------------------------------------------------------------------------


def test_sql_get_edge_wrong_endpoint_type_returns_none(graph):
    graph.upsert_node("Entity", "a", {})
    graph.upsert_node("Entity", "b", {})
    graph.upsert_edge("Entity", "a", "relates_to", "Entity", "b", {"pack_id": "p"})

    assert graph.get_edge("Entity", "a", "relates_to", "Entity", "b") == {
        "from_id": "a",
        "relation": "relates_to",
        "to_id": "b",
        "pack_id": "p",
    }
    assert graph.get_edge("Concept", "a", "relates_to", "Entity", "b") is None
    assert graph.get_edge("Entity", "a", "relates_to", "Concept", "b") is None


# ---------------------------------------------------------------------------
# 21. #177 R4-A: an unresolvable edge endpoint type (lookup_node_type
#     returning None) must REJECT the edge, not skip the ownership probe.
#     `None` from lookup_node_type is ambiguous -- "node doesn't exist" and
#     "the lookup query itself failed" (Neo4jStore.lookup_node_type
#     swallows transient errors and returns None for both) look identical.
#     Treating it as "no conflict, skip the check" let a transient failure
#     that clears before builder.add_edge's own lookup runs slip a foreign
#     edge through with no pack_id check at all.
# ---------------------------------------------------------------------------


def test_unresolvable_edge_endpoint_type_rejected():
    graph = MagicMock()
    graph.available = True
    graph.get_node.return_value = None
    graph.get_edge.return_value = None
    graph.lookup_node_type.return_value = None  # every lookup "fails"

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": "related_to",
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    ctx["builder"].add_edge.assert_not_called()
    assert result["added_edges"] == 0
    assert result["edge_errors"] == [
        "a->b: cannot verify existing ownership on this backend"
    ]
    assert result["status"] == "partial"


def test_unresolvable_edge_endpoint_race_still_rejected():
    """Reproduces the race the review flagged: lookup_node_type fails
    (returns None) on its first call, then "recovers" and returns a valid
    type on every call after -- exactly what a transient query error that
    clears mid-request would look like. Before this fix, the endpoint
    probe skipped on the first None, then builder.add_edge ran its OWN
    lookup_node_type call, which by then returned a valid type, resolved
    both endpoints, and let the write through with no pack_id check at all.
    The fix must reject on the FIRST unresolved lookup, before add_edge
    ever gets a chance to re-resolve and let it through."""
    call_count = {"n": 0}

    def flaky_lookup(node_id):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return None
        return "Entity"

    graph = MagicMock()
    graph.available = True
    graph.get_node.return_value = None
    graph.get_edge.return_value = None
    graph.lookup_node_type.side_effect = flaky_lookup

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": "related_to",
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    ctx["builder"].add_edge.assert_not_called()
    assert result["added_edges"] == 0
    assert result["edge_errors"] == [
        "a->b: cannot verify existing ownership on this backend"
    ]
    assert result["status"] == "partial"


def test_resolvable_edge_endpoints_no_conflict_passes():
    """Regression guard: when both endpoints resolve to a real type and
    there is no conflicting pack_id, the edge still goes through -- the
    fail-closed-on-None change must not reject edges whose endpoints DO
    resolve."""
    graph = MagicMock()
    graph.available = True
    graph.get_node.return_value = None
    graph.get_edge.return_value = None
    graph.lookup_node_type.return_value = "Entity"

    ctx = _ctx(graph)
    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            "my-pack",
            edges=[
                {
                    "from_space": "concept",
                    "from_id": "a",
                    "relation": "related_to",
                    "to_space": "concept",
                    "to_id": "b",
                }
            ],
        )

    ctx["builder"].add_edge.assert_called_once()
    assert result["added_edges"] == 1
    assert result["edge_errors"] == []
    assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# 21-22. The identity guard is a read-then-write pair. It is only race-free
#     because dispatch_tool holds the cross-process write lock around the
#     WHOLE handler call, so a concurrent ingest of the same previously-absent
#     identity cannot observe "no row" twice. That safety rests entirely on
#     these two facts, neither of which is visible from pack.py itself:
#       - pack_create/pack_ingest are registered with writes=True
#       - dispatch_tool wraps writes=True handlers in _write_lock()
#     Pin both, so dropping the flag (or the lock) fails here instead of
#     silently making the guard racy. See PR #177 review round 5.
# ---------------------------------------------------------------------------


def test_pack_write_tools_declare_writes_so_dispatch_locks_them():
    from opencrab.mcp.tools._registry import _REGISTRY

    for name in ("pack_create", "pack_ingest", "pack_publish"):
        assert _REGISTRY[name].writes is True, (
            f"{name} must stay writes=True: the cross-pack identity guard is a "
            "read-then-write pair and relies on dispatch_tool's write lock"
        )


def test_dispatch_tool_holds_the_write_lock_around_pack_ingest():
    """The lock must be HELD while the handler runs, not merely acquired
    somewhere -- assert the handler observes it as entered."""
    from contextlib import contextmanager

    from opencrab.mcp.tools import dispatch_tool

    state = {"depth": 0, "seen_inside": None}

    @contextmanager
    def _spy_lock(*args, **kwargs):
        # dispatch_tool now calls _write_lock(purpose=...) (#352). This spy
        # only pins that the lock is held around the handler call -- not
        # what purpose string dispatch_tool passes -- so it accepts and
        # ignores any arguments rather than pinning that unrelated detail.
        state["depth"] += 1
        try:
            yield
        finally:
            state["depth"] -= 1

    sql = MagicMock()
    graph = MagicMock()
    graph.available = True

    def _record_and_fail(*args, **kwargs):
        # Runs inside the handler: capture whether the lock is held right now.
        state["seen_inside"] = state["depth"]
        raise RuntimeError("stop here -- lock observation is all this test needs")

    with (
        patch("opencrab.mcp.tools._write_lock", _spy_lock),
        patch("opencrab.mcp.tools._get_context", return_value=_ctx(graph, sql=sql)),
        patch("opencrab.pack.ownership.assert_writable", side_effect=_record_and_fail),
    ):
        with pytest.raises(RuntimeError):
            dispatch_tool("pack_ingest", {"pack_id": "p", "nodes": []})

    assert state["seen_inside"] == 1, "handler ran outside the write lock"
    assert state["depth"] == 0, "write lock was not released"


# ---------------------------------------------------------------------------
# 23. No user-facing pack string may name a tool that is not registered.
#
# Round 7 of review found `hint: "use pack_fork to copy this pack into your
# own"` on two error paths. No pack_fork handler existed then, so every caller
# who followed the advertised recovery path got an unknown-tool error. A
# hand-fixed string can regress the same way, so pin the invariant instead of
# the wording: every `<name>_<name>`-shaped tool reference appearing in
# pack.py's user-facing strings must exist in _REGISTRY.
# ---------------------------------------------------------------------------


def test_pack_tool_strings_never_name_an_unregistered_tool():
    import re

    from opencrab.mcp.tools import _registry
    from opencrab.mcp.tools._registry import _REGISTRY

    source = __import__("pathlib").Path(_registry.__file__).parent.joinpath("pack.py").read_text(
        encoding="utf-8"
    )
    # Tool-name shaped tokens this package actually uses as prefixes.
    candidates = set(re.findall(r"\b(?:pack|ontology|content|schema|harness)_[a-z_]+\b", source))
    # Not tool names: private helpers, dict keys, and store/attr names.
    ignored_prefixes = ("pack_id", "pack_ids", "pack_provenance", "ontology_builder")
    referenced = {
        name
        for name in candidates
        if not name.startswith(ignored_prefixes)
        and not name.startswith("_")
    }
    # Anything left that LOOKS like a tool must either be registered or be a
    # module-level helper defined in this package (not advertised to callers).
    unknown = {
        name
        for name in referenced
        if name not in _REGISTRY and not hasattr(_registry, name)
    }
    # Whitelist of non-tool identifiers that share the prefix shape.
    unknown -= {
        "pack_registry",
        "pack_create_or_ingest",
        "content_pack_list_query",
        # opencrab.common.pack_tags -- the ownership-tag canonicalizer module
        # this file imports (#159/#171). A module path, not a tool name, same
        # category as pack_registry above.
        "pack_tags",
        # builder.add_node(..., pack_anchor=True)'s keyword argument name
        # (#170, design v4 §3.5) -- an opt-in flag for writing a pack's own
        # anchor node while its registry row is still 'creating', not a tool
        # name. Same category as pack_registry/pack_tags above.
        "pack_anchor",
        # pack_diagnose_residue's (#407) four classification labels, named
        # in its tool description prose (e.g. "content_residue (potential
        # loss...)"). A classification value, never a recovery hint pointing
        # at a `tools/call` name -- same category as the entries above.
        "content_residue",
    }
    assert unknown == set(), (
        f"pack.py references tool-shaped names that are not registered tools: "
        f"{sorted(unknown)} -- if one is a recovery hint, it will produce an "
        f"unknown-tool error for every caller who follows it"
    )
