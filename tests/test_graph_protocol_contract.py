"""Pins that LocalGraphStore and PGGraphStore satisfy the ``GraphStore`` and
``GraphStoreExtended`` Protocols declared in opencrab/stores/_graph_protocol.py.
"""

from __future__ import annotations

import os
import uuid

import pytest

from opencrab.common.graph_identity import GraphPropertyValidationError
from opencrab.stores._graph_protocol import GraphStore, GraphStoreExtended

BACKENDS = ["local", "pg"]


# ---------------------------------------------------------------------------
# Backend fixtures — local/pg real stores.
# ---------------------------------------------------------------------------


def _make_local(tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore

    return LocalGraphStore(str(tmp_path / "graph.db"))


def _make_pg():
    pg_url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not pg_url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set — PG protocol contract skipped")
    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"t4gp_{uuid.uuid4().hex[:8]}"
    return PGGraphStore(pg_url, schema=schema), pg_url, schema


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path):
    """Yields (backend_name, store) for local/pg — mirrors
    test_find_neighbors_contract.py's fixture of the same name/shape."""
    name = request.param
    if name == "local":
        store = _make_local(tmp_path)
        yield name, store
        store.close()
    elif name == "pg":
        store, pg_url, schema = _make_pg()
        yield name, store
        store.close()
        from sqlalchemy import create_engine, text

        engine = create_engine(pg_url)
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
# ---------------------------------------------------------------------------
# Normal — Protocol conformance (isinstance runtime-checkable)
# ---------------------------------------------------------------------------


class TestProtocolConformanceNormal:
    def test_backend_satisfies_graph_store(self, backend):
        _name, store = backend
        assert isinstance(store, GraphStore)

    def test_backend_satisfies_graph_store_extended(self, backend):
        _name, store = backend
        assert isinstance(store, GraphStoreExtended)

# ---------------------------------------------------------------------------
# Normal — extended methods' happy path
# ---------------------------------------------------------------------------


class TestExtendedMethodsNormal:
    def test_get_node_by_id_returns_props_with_node_type(self, backend):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {"name": "Lever One"})

        node = store.get_node_by_id("lv1")

        assert node is not None
        assert node["node_type"] == "Lever"
        assert node["name"] == "Lever One"

    def test_list_packs_aggregates_by_pack_id(self, backend):
        _name, store = backend
        for i in range(3):
            store.upsert_node("Doc", f"a{i}", {"pack_id": "packA"})
        store.upsert_node("Doc", "b0", {"pack_id": "packB"})

        rows = store.list_packs(min_nodes=1)

        by_pack = {r["pack_id"]: r["node_count"] for r in rows}
        assert by_pack == {"packA": 3, "packB": 1}

    def test_pack_anchor_texts_reads_only_the_own_anchor(self, backend):
        """#91: ``dataset:<pack_id>`` nodes that belong to the pack, on both backends."""
        _name, store = backend
        store.upsert_node("Dataset", "dataset:p1", {"pack_id": "p1", "title": "T1", "description": "D1"},
                          space_id="resource")
        store.upsert_node("Dataset", "dataset:p2", {"pack_id": "p1", "title": "foreign"}, space_id="resource")
        store.upsert_node("Dataset", "dataset:p3", {"pack_id": "p3", "title": 42}, space_id="resource")
        store.upsert_node("Document", "d4", {"pack_id": "p4", "source_package_title": "T4"}, space_id="resource")
        # A falsy JSON pack_id is no pack. It must not stand for the pack with that text as its id.
        store.upsert_node("Dataset", "dataset:0", {"pack_id": 0, "title": "zero"}, space_id="resource")
        store.upsert_node("Dataset", "dataset:false", {"pack_id": False, "title": "false"}, space_id="resource")
        asked = ["p1", "p2", "p3", "p4", "p5", "0", "false"]
        assert store.pack_anchor_texts(asked) == {"p1": ("T1", "D1"), "p3": ("42", "")}

    def test_list_packs_min_nodes_filters_small_packs(self, backend):
        _name, store = backend
        for i in range(3):
            store.upsert_node("Doc", f"a{i}", {"pack_id": "packA"})
        store.upsert_node("Doc", "b0", {"pack_id": "packB"})

        rows = store.list_packs(min_nodes=2)

        assert {r["pack_id"] for r in rows} == {"packA"}

    def test_find_by_relations_filters_to_requested_relation_types(self, backend):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_node("Outcome", "o2", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "unrelated", "Outcome", "o2", {})

        rows = store.find_by_relations("lv1", ["raises", "lowers"], "out", 20)

        assert {r["properties"]["id"] for r in rows} == {"o1"}
        assert rows[0]["relation_type"] == "raises"

    def test_export_nodes_filters_by_pack_id(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        store.upsert_node("Doc", "b0", {"pack_id": "packB"})

        rows = store.export_nodes(pack_id="packA")

        assert len(rows) == 1
        assert rows[0]["props"]["id"] == "a0"
        assert rows[0]["labels"] == ["Doc"]

    def test_export_edges_filters_by_pack_id_on_endpoint(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        store.upsert_node("Doc", "a1", {"pack_id": "packA"})
        store.upsert_node("Doc", "b0", {"pack_id": "packB"})
        store.upsert_node("Doc", "b1", {"pack_id": "packB"})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})
        store.upsert_edge("Doc", "b0", "rel", "Doc", "b1", {})

        rows = store.export_edges(pack_id="packA")

        assert len(rows) == 1
        assert rows[0]["source_props"]["id"] == "a0"
        assert rows[0]["target_props"]["id"] == "a1"
        assert rows[0]["relation"] == "rel"

    def test_upsert_nodes_batch_writes_all_and_returns_count(self, backend):
        _name, store = backend
        nodes = [
            {"node_type": "Doc", "node_id": f"n{i}", "properties": {"i": i}}
            for i in range(3)
        ]

        count = store.upsert_nodes_batch(nodes)

        assert count == 3
        assert store.get_node("Doc", "n1") is not None

    def test_upsert_edges_batch_writes_all_and_returns_count(self, backend):
        _name, store = backend
        for i in range(3):
            store.upsert_node("Doc", f"n{i}", {})
        edges = [
            {
                "from_type": "Doc",
                "from_id": f"n{i}",
                "relation": "next",
                "to_type": "Doc",
                "to_id": f"n{i + 1}",
                "properties": {},
            }
            for i in range(2)
        ]

        count = store.upsert_edges_batch(edges)

        assert count == 2
        assert {r["properties"]["id"] for r in store.find_by_relations("n0", ["next"], "out")} == {"n1"}


# ---------------------------------------------------------------------------
# issue #120: export_nodes must treat
# ``limit <= 0`` as "return nothing", checked BEFORE any row is collected --
# not after. Negative limit gets the
# same "return nothing" treatment, since it otherwise has backend-specific
# meaning (e.g. SQLite maps a bound LIMIT -1 to "unlimited").
# ---------------------------------------------------------------------------


class TestExportNodesLimitContract:
    def test_limit_zero_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})

        assert store.export_nodes(limit=0) == []

    def test_limit_zero_with_pack_id_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        store.upsert_node("Doc", "a1", {"pack_id": "packA"})

        assert store.export_nodes(pack_id="packA", limit=0) == []

    def test_negative_limit_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})

        assert store.export_nodes(limit=-1) == []

    def test_negative_limit_with_pack_id_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        store.upsert_node("Doc", "a1", {"pack_id": "packA"})

        assert store.export_nodes(pack_id="packA", limit=-1) == []


# ---------------------------------------------------------------------------
# issue #131: export_edges' guard was MISSING entirely on the SQL shared
# base before this round (unlike export_nodes, which #120
# already fixed). It now checks ``limit <= 0`` immediately after
# ``self._require_available()``, before any table/SQL construction --
# mirrors ``export_edges_scoped``'s pre-existing, already-correct guard
# placement. ``_fetch_all`` is monkeypatched (same pattern as
# ``test_doc_sources_scoped.py``) to prove no query is issued, not merely
# that the result happens to be empty.
# ---------------------------------------------------------------------------


class TestExportEdgesLimitContract:
    def test_limit_zero_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})

        assert store.export_edges(limit=0) == []

    def test_negative_limit_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})

        assert store.export_edges(limit=-1) == []

    def test_limit_zero_returns_empty_list_without_querying(self, backend, monkeypatch):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.export_edges(limit=0) == []
        assert calls == []

    def test_negative_limit_returns_empty_list_without_querying(self, backend, monkeypatch):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.export_edges(limit=-1) == []
        assert calls == []

    def test_the_spy_is_not_a_dead_mock_a_real_call_does_query(self, backend, monkeypatch):
        """Negative control for the two tests above: with a positive
        limit, the same ``_fetch_all`` spy DOES observe a call -- proving
        it actually intercepts, rather than being wired to something that
        never fires either way."""
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        store.export_edges(limit=20)
        assert calls != []


# ---------------------------------------------------------------------------
# issue #131: find_by_relations had the same missing-guard defect as
# export_edges above. Spying on ``_fetch_all`` alone is sufficient even
# though ``find_by_relations`` also calls ``get_node`` (which uses
# ``_fetch_one``, not ``_fetch_all``) per matched row: if ``_fetch_all``
# returns 0 calls, no relation rows exist to iterate, so ``get_node`` /
# ``_fetch_one`` cannot execute either.
# ---------------------------------------------------------------------------


class TestFindByRelationsLimitContract:
    def test_limit_zero_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})

        assert store.find_by_relations("lv1", ["raises"], "out", 0) == []

    def test_negative_limit_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})

        assert store.find_by_relations("lv1", ["raises"], "out", -1) == []

    def test_limit_zero_returns_empty_list_without_querying(self, backend, monkeypatch):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.find_by_relations("lv1", ["raises"], "out", 0) == []
        assert calls == []

    def test_negative_limit_returns_empty_list_without_querying(self, backend, monkeypatch):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.find_by_relations("lv1", ["raises"], "out", -1) == []
        assert calls == []

    def test_the_spy_is_not_a_dead_mock_a_real_call_does_query(self, backend, monkeypatch):
        """Negative control for the two tests above: with a positive
        limit, the same ``_fetch_all`` spy DOES observe a call -- proving
        it actually intercepts, rather than being wired to something that
        never fires either way."""
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        store.upsert_node("Outcome", "o1", {})
        store.upsert_edge("Lever", "lv1", "raises", "Outcome", "o1", {})
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        store.find_by_relations("lv1", ["raises"], "out", 20)
        assert calls != []


# ---------------------------------------------------------------------------
# Error — not-found paths
# ---------------------------------------------------------------------------


class TestExtendedMethodsError:
    def test_get_node_by_id_unknown_id_returns_none(self, backend):
        _name, store = backend
        assert store.get_node_by_id("does-not-exist") is None

# ---------------------------------------------------------------------------
# Edge — empty results, empty batches
# ---------------------------------------------------------------------------


class TestExtendedMethodsEdge:
    def test_list_packs_empty_store_returns_empty_list(self, backend):
        _name, store = backend
        assert store.list_packs() == []

    def test_find_by_relations_empty_relations_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Lever", "lv1", {})
        assert store.find_by_relations("lv1", [], "out") == []

    def test_export_nodes_no_match_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        assert store.export_nodes(pack_id="does-not-exist") == []

    def test_export_edges_no_match_returns_empty_list(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {"pack_id": "packA"})
        store.upsert_node("Doc", "a1", {"pack_id": "packA"})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})
        assert store.export_edges(pack_id="does-not-exist") == []

    def test_upsert_nodes_batch_empty_list_returns_zero(self, backend):
        _name, store = backend
        assert store.upsert_nodes_batch([]) == 0

    def test_upsert_edges_batch_empty_list_returns_zero(self, backend):
        _name, store = backend
        assert store.upsert_edges_batch([]) == 0


# ---------------------------------------------------------------------------
# get_edge (#146 P1(a)) -- probe read using each backend's own upsert
# conflict key; see GraphStore.get_edge's docstring for the cross-backend
# contract (all 5 args are the key).
# ---------------------------------------------------------------------------


class TestGetEdgeContract:
    def test_existing_edge_returns_parsed_properties_dict(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {"weight": 3})

        edge = store.get_edge("Doc", "a0", "rel", "Doc", "a1")

        assert isinstance(edge, dict)
        assert edge["weight"] == 3

    def test_absent_edge_returns_none(self, backend):
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})

        assert store.get_edge("Doc", "a0", "rel", "Doc", "a1") is None

    def test_wrong_relation_key_returns_none(self, backend):
        """A different relation is a different conflict key on every
        backend -- proves get_edge does not match on endpoints alone."""
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel-a", "Doc", "a1", {})

        assert store.get_edge("Doc", "a0", "rel-b", "Doc", "a1") is None

    def test_reversed_endpoints_returns_none(self, backend):
        """Directionality matters -- get_edge must not match the reverse edge."""
        _name, store = backend
        store.upsert_node("Doc", "a0", {})
        store.upsert_node("Doc", "a1", {})
        store.upsert_edge("Doc", "a0", "rel", "Doc", "a1", {})

        assert store.get_edge("Doc", "a1", "rel", "Doc", "a0") is None


# ---------------------------------------------------------------------------
# export_* must carry `space` inside props (regression: space_id column dropped)
#
# The SQL backends keep space in a dedicated `space_id` column while
# upsert_node only injects `id` into properties. export_nodes/export_edges used
# to select `properties` alone, so the exported props had no `space` key unless
# a caller had put one there -- measured 2026-07-29 on a live store, most
# nodes lacked it. Every props-only consumer broke silently:
# the BM25 space filter in ontology/query.py discarded most of its candidates,
# ontology_list_nodes and pack export emitted an empty space, and the graph API
# fell back to "concept".
#
# The protocol documents the export shape as {"props": dict, "labels": [str]}
# with space inside props, so these pin
# that contract for every backend.
# ---------------------------------------------------------------------------


class TestExportCarriesSpace:
    def test_export_nodes_props_carry_space_from_column(self, backend):
        _name, store = backend
        store.upsert_node("TextUnit", "n-space-1", {"text": "body"}, space_id="evidence")

        rows = store.export_nodes()
        row = next(r for r in rows if (r["props"].get("id") == "n-space-1"))

        assert row["props"]["space"] == "evidence"
        assert row["labels"] == ["TextUnit"]

    @pytest.mark.parametrize("given", ["claim", "", None, 3])
    def test_a_props_space_that_differs_from_the_argument_is_refused(self, backend, given):
        """#1169: the argument used to replace the value here only, so the document and the vector kept the other one."""
        _name, store = backend
        with pytest.raises(GraphPropertyValidationError, match="'space'"):
            store.upsert_node("TextUnit", "n-space-2", {"text": "body", "space": given}, space_id="evidence")
        assert store.get_node("TextUnit", "n-space-2") is None

        store.upsert_node("TextUnit", "n-space-2", {"text": "body", "space": "evidence"}, space_id="evidence")
        assert store.get_node("TextUnit", "n-space-2")["space"] == "evidence"

    def test_export_edges_both_endpoints_carry_space(self, backend):
        _name, store = backend
        store.upsert_node("Document", "e-src", {"title": "Doc"}, space_id="resource")
        store.upsert_node("TextUnit", "e-dst", {"text": "body"}, space_id="evidence")
        store.upsert_edge("Document", "e-src", "contains", "TextUnit", "e-dst")

        rows = store.export_edges()
        row = next(
            r for r in rows
            if r["source_props"].get("id") == "e-src" and r["target_props"].get("id") == "e-dst"
        )

        assert row["source_props"]["space"] == "resource"
        assert row["target_props"]["space"] == "evidence"
        assert row["relation"] == "contains"

    def test_missing_space_id_leaves_props_untouched(self, backend):
        """No space column value -> no invented key (callers keep distinguishing).
        """
        _name, store = backend
        store.upsert_node("TextUnit", "n-space-3", {"text": "body"})

        rows = store.export_nodes()
        row = next(r for r in rows if (r["props"].get("id") == "n-space-3"))

        assert "space" not in row["props"]

    def test_empty_props_space_without_an_argument_is_dropped(self, backend):
        """With no ``space_id`` an empty space in props is absent, not a value."""
        _name, store = backend
        store.upsert_node("TextUnit", "n-space-4", {"text": "body", "space": ""})

        rows = store.export_nodes()
        row = next(r for r in rows if (r["props"].get("id") == "n-space-4"))

        assert "space" not in row["props"]


# ---------------------------------------------------------------------------
# The same fold must apply to the single-node reads, not just the bulk exports
#
# get_node is the funnel for find_path; find_neighbors folds the same way in
# _confirm_neighbors. get_node_by_id backs lookup_node_type and
# ontology/impact.py. Leaving them unfolded kept the defect alive on those
# paths after export_nodes was fixed -- impact.py:126/:170 read props["space"]
# and fell back to a node-type label guess.
# ---------------------------------------------------------------------------


class TestSingleNodeReadsCarrySpace:
    def test_get_node_carries_space(self, backend):
        _name, store = backend
        store.upsert_node("TextUnit", "g-1", {"text": "body"}, space_id="evidence")

        assert store.get_node("TextUnit", "g-1")["space"] == "evidence"

    def test_get_node_by_id_carries_space(self, backend):
        _name, store = backend
        store.upsert_node("TextUnit", "g-2", {"text": "body"}, space_id="evidence")

        props = store.get_node_by_id("g-2")
        assert props["space"] == "evidence"
        assert props["node_type"] == "TextUnit"

    def test_find_neighbors_props_carry_space(self, backend):
        _name, store = backend
        store.upsert_node("Document", "g-anchor", {"title": "Doc"}, space_id="resource")
        store.upsert_node("TextUnit", "g-nb", {"text": "body"}, space_id="evidence")
        store.upsert_edge("Document", "g-anchor", "contains", "TextUnit", "g-nb")

        hits = store.find_neighbors("g-anchor", direction="both", depth=1, limit=10)
        nb = next(h for h in hits if (h.get("properties") or h).get("id") == "g-nb")
        props = nb.get("properties") or nb

        assert props["space"] == "evidence"


# ---------------------------------------------------------------------------
# Exhaustive sweep: EVERY node-returning read must carry space
#
# Two rounds of this fix were scoped by reasoning about call funnels rather than
# by enumerating the readers, and both times a sibling path survived: first the
# single-node reads (after export_* was fixed), then find_by_relations /
# find_path. This sweep is the enumeration -- every method that returns node
# properties is exercised against the same fixture, so a newly added or
# refactored reader that forgets the fold fails here instead of silently
# degrading a consumer.
# ---------------------------------------------------------------------------


def _space_of(entry):
    """Node props out of whichever shape a reader returns."""
    if entry is None:
        return None
    props = entry.get("properties") or entry.get("props") or entry
    return props.get("space")


class TestEveryNodeReadCarriesSpace:
    @pytest.fixture
    def seeded(self, backend):
        _name, store = backend
        store.upsert_node("Document", "s-anchor", {"title": "Doc"}, space_id="resource")
        store.upsert_node("TextUnit", "s-far", {"text": "body"}, space_id="evidence")
        store.upsert_edge("Document", "s-anchor", "contains", "TextUnit", "s-far")
        return store

    def test_get_node(self, seeded):
        assert _space_of(seeded.get_node("TextUnit", "s-far")) == "evidence"

    def test_get_node_by_id(self, seeded):
        assert _space_of(seeded.get_node_by_id("s-far")) == "evidence"

    def test_find_neighbors(self, seeded):
        hits = seeded.find_neighbors("s-anchor", direction="both", depth=1, limit=10)
        far = next(h for h in hits if _space_of(h) is not None or True)
        assert _space_of(far) == "evidence"

    def test_find_by_relations(self, seeded):
        hits = seeded.find_by_relations("s-anchor", ["contains"], "out")
        assert hits, "edge should be reachable by relation"
        assert _space_of(hits[0]) == "evidence"

    def test_find_path(self, seeded):
        path = seeded.find_path("s-anchor", "s-far", max_depth=3)
        assert path, "path should exist"
        assert _space_of(path[-1]["node"]) == "evidence"

    def test_export_nodes(self, seeded):
        rows = seeded.export_nodes()
        row = next(r for r in rows if r["props"].get("id") == "s-far")
        assert row["props"]["space"] == "evidence"

    def test_export_edges(self, seeded):
        rows = seeded.export_edges()
        row = next(r for r in rows if r["target_props"].get("id") == "s-far")
        assert row["source_props"]["space"] == "resource"
        assert row["target_props"]["space"] == "evidence"


@pytest.mark.parametrize("batch", [False, True])
def test_numeric_graph_writes(backend, batch):
    """처음 쓸 때, 다시 쓸 때와 조건부 수정 때 모두 저장된 수의 표기로 견준다."""
    from opencrab.common.graph_identity import (
        EdgeIdentityConflict,
        NodeIdentityConflict,
        canonical_json_bytes,
        normalize_edge_properties,
        prepare_node,
    )

    values = [1e16, 1.5e16, 1e23, 1e300, -1e300, -0.0, 1e15, 0.5, 1e-5, True]
    stored = [10**16, 15 * 10**15, 10**23, 10**300, -(10**300), 0.0, *values[6:]]
    props = {"pack_id": "numbers", "v": 1e23, "nested": [{"numbers": tuple(values)}]}
    original = canonical_json_bytes(props)
    name, graph = backend
    numbers = stored if name == "pg" else values
    expected = {**props, "v": numbers[2], "nested": [{"numbers": numbers}]}
    nodes = [dict(node_type="Topic", node_id=n, properties=props) for n in ("left", "right")]
    edges = [dict(from_type="Topic", from_id=a, relation="links", to_type="Topic", to_id=b,
                  properties=props) for a, b in (("left", "right"), ("right", "left"))]

    def write_nodes(rows):
        if batch:
            return graph.upsert_nodes_batch(rows, return_receipt=True)
        return [graph.upsert_node(**row, return_receipt=True) for row in rows]

    def write_edges(rows):
        if batch:
            return graph.upsert_edges_batch(rows, return_receipt=True)
        return [graph.upsert_edge(**row, return_receipt=True) for row in rows]

    for operation in ("created", "idempotent"):
        written = write_nodes(nodes)
        assert len(written) == len(nodes)
        for receipt in written:
            assert receipt.operation == operation
            assert receipt.digest == prepare_node("Topic", receipt.node_id, expected)[3]
            assert receipt.digest == graph.get_node_digest(receipt.node_id)
        written = write_edges(edges)
        assert len(written) == len(edges)
        for receipt in written:
            key = receipt.from_id, receipt.relation, receipt.to_id
            assert receipt.operation == operation
            assert canonical_json_bytes(receipt.properties) == canonical_json_bytes(normalize_edge_properties(*key, expected))
            assert receipt.digest == graph.get_edge_digest(*key)
    assert graph.node_write_conflict(**nodes[0]) is None
    changed = {**props, "v": 1e300}
    with pytest.raises(NodeIdentityConflict):
        write_nodes([{**nodes[0], "properties": changed}])
    with pytest.raises(EdgeIdentityConflict):
        write_edges([{**edges[0], "properties": changed}])
    node_digest = graph.get_node_digest("left")
    key = ("left", "links", "right")
    edge = {**edges[0], "properties": changed, "expected_current_digest": graph.get_edge_digest(*key),
            "owner_pack_id": "numbers"}
    if batch:
        node = {**nodes[0], "properties": changed, "expected_current_digest": node_digest}
        node_receipt, = graph.update_nodes_batch([node], return_receipt=True)
        edge_receipt, = graph.update_edges_batch([edge], return_receipt=True)
    else:
        node_receipt = graph.update_node("left", node_digest, "Topic", changed, return_receipt=True)
        edge_receipt = graph.update_edge(**edge, return_receipt=True)
    assert node_receipt.digest == graph.get_node_digest("left") != node_digest
    assert edge_receipt.digest == graph.get_edge_digest(*key) != edge["expected_current_digest"]
    assert canonical_json_bytes(props) == original


@pytest.mark.parametrize("owner", ["other", "mine", None])
def test_reclassification_checks_incident_owner(backend, owner):
    """다른 팩의 엣지는 유형이나 공간을 바꿀 때만 막는다. 소유자가 없는 엣지는 허용한다."""
    from opencrab.common.graph_identity import NodeIdentityConflict

    _, graph = backend
    props = {"pack_id": "mine"}
    graph.upsert_node("Topic", "topic", props, "concept")
    graph.upsert_node("Document", "doc", props, "resource")
    graph.upsert_edge("Document", "doc", "mentions", "Topic", "topic", {"pack_id": owner} if owner else {})
    graph.update_node("topic", graph.get_node_digest("topic"), "Topic", {**props, "v": 1}, "concept")
    digest = graph.get_node_digest("topic")
    if owner == "other":
        for kind, space in (("TextUnit", "evidence"), ("Topic", "evidence"), ("Entity", "concept")):
            with pytest.raises(NodeIdentityConflict, match="^an edge of another pack is at the node$"):
                graph.update_node("topic", digest, kind, props, space)
            assert graph.get_node_digest("topic") == digest
            assert graph.get_edge("Document", "doc", "mentions", "Topic", "topic")["pack_id"] == owner
    else:
        graph.update_node("topic", digest, "TextUnit", props, "evidence")
        assert graph.get_edge("Document", "doc", "mentions", "TextUnit", "topic") is not None


def test_jsonb_validation_precedes_conversion():
    """순환 값은 변환 전에 거부한다. 보통 수와 이스케이프 글은 그대로 둔다."""
    from opencrab.common.graph_identity import canonical_json_bytes
    from opencrab.stores.pg_graph_store import PGGraphStore

    cycle = {}
    cycle["v"] = [cycle]
    with pytest.raises(GraphPropertyValidationError, match="cycles"):
        PGGraphStore.stored_form(cycle)
    plain = {"v": [1.0, 1, True, 0.5, 1e-5, 1e15, "\\u0000"]}
    assert canonical_json_bytes(PGGraphStore.stored_form(plain)) == canonical_json_bytes(plain)
    sent = {"n": [1e23, -0.0]}
    assert canonical_json_bytes(PGGraphStore.stored_form(sent)) == canonical_json_bytes({"n": [10**23, 0.0]})


@pytest.mark.parametrize("space", [None, "concept"])
def test_old_space_column_does_not_block_property_changes(tmp_path, space):
    """열이 비면 속성의 공간을 본다. 둘 다 비면 유형이 달라질 때만 엣지를 본다."""
    import sqlite3

    from opencrab.common.graph_identity import NodeIdentityConflict

    graph = _make_local(tmp_path)
    try:
        props = {"pack_id": "mine"}
        graph.upsert_node("Topic", "topic", props, space)
        graph.upsert_node("Document", "doc", {"pack_id": "other"}, "resource")
        graph.upsert_edge("Document", "doc", "mentions", "Topic", "topic", {"pack_id": "other"})
        with sqlite3.connect(tmp_path / "graph.db") as conn:
            conn.execute("UPDATE graph_nodes SET space_id=NULL WHERE node_id='topic'")
        digest = graph.get_node_digest("topic")
        with pytest.raises(NodeIdentityConflict, match="another pack"):
            graph.update_node("topic", digest, "Entity", props, "concept")
        if space:
            with pytest.raises(NodeIdentityConflict, match="another pack"):
                graph.update_node("topic", digest, "Topic", props, "evidence")
        graph.update_node("topic", digest, "Topic", {**props, "v": 1}, "concept")
        assert graph.get_node("Topic", "topic")["v"] == 1
    finally:
        graph.close()
