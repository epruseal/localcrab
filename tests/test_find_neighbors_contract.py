"""``find_neighbors()`` contract for LocalGraphStore and PGGraphStore.

Every test runs against both backends. Pack-filter parity has its own suites
(test_pg_graph_doc_parity.py, test_graph_pack_filter.py).

    - local: always runs (tmp_path sqlite file).
    - pg: skipped unless OPENCRAB_PG_TEST_URL is set (mirrors
      test_pg_graph_doc_parity.py / test_pg_stores_direct.py), own uuid
      schema per test, dropped in teardown.
"""

from __future__ import annotations

import os
import uuid

import pytest

BACKENDS = ["local", "pg"]


def _make_local(tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore

    return LocalGraphStore(str(tmp_path / "graph.db"))


def _make_pg():
    pg_url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not pg_url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set — PG find_neighbors contract skipped")
    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"t4fn_{uuid.uuid4().hex[:8]}"
    return PGGraphStore(pg_url, schema=schema), pg_url, schema


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path):
    """Yields (backend_name, store) for each of local/pg.

    D1/D2 adopting this suite for the _expand extraction only need to keep
    this fixture (or their own equivalent) producing a fresh store per test
    — the seeding + assertions below are shared and backend-agnostic.
    """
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
# Shared graph-seeding helpers
# ---------------------------------------------------------------------------


def _seed_chain(store) -> None:
    """Linear chain n0 -> n1 -> n2 -> n3 -> n4 (relation 'next')."""
    for i in range(5):
        store.upsert_node("Chain", f"n{i}", {"name": f"n{i}"})
    for i in range(4):
        store.upsert_edge("Chain", f"n{i}", "next", "Chain", f"n{i + 1}", {})


def _seed_ring(store, size: int = 4) -> None:
    """Directed ring r0 -> r1 -> ... -> r(size-1) -> r0 (relation 'next')."""
    for i in range(size):
        store.upsert_node("Ring", f"r{i}", {"name": f"r{i}"})
    for i in range(size):
        store.upsert_edge("Ring", f"r{i}", "next", "Ring", f"r{(i + 1) % size}", {})


def _seed_hub(store, fanout: int = 5) -> None:
    store.upsert_node("Hub", "h", {"name": "h"})
    for i in range(fanout):
        store.upsert_node("Leaf", f"l{i}", {"name": f"l{i}"})
        store.upsert_edge("Hub", "h", "touches", "Leaf", f"l{i}", {})


def _ids(rows: list[dict]) -> set[str]:
    return {r["properties"].get("id") for r in rows}


# ---------------------------------------------------------------------------
# Normal — direction x depth combinations on a linear chain
# ---------------------------------------------------------------------------


class TestFindNeighborsNormal:
    def test_out_direction_depth1(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n1", direction="out", depth=1)
        assert _ids(rows) == {"n2"}

    def test_in_direction_depth1(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n1", direction="in", depth=1)
        assert _ids(rows) == {"n0"}

    def test_both_direction_depth1(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n1", direction="both", depth=1)
        assert _ids(rows) == {"n0", "n2"}

    def test_out_direction_depth2(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n0", direction="out", depth=2)
        assert _ids(rows) == {"n1", "n2"}
        by_id = {r["properties"]["id"]: r["depth"] for r in rows}
        assert by_id == {"n1": 1, "n2": 2}

    def test_in_direction_depth2(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n4", direction="in", depth=2)
        assert _ids(rows) == {"n3", "n2"}
        by_id = {r["properties"]["id"]: r["depth"] for r in rows}
        assert by_id == {"n3": 1, "n2": 2}

    def test_both_direction_depth2(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n2", direction="both", depth=2)
        assert _ids(rows) == {"n0", "n1", "n3", "n4"}
        by_id = {r["properties"]["id"]: r["depth"] for r in rows}
        assert by_id == {"n1": 1, "n3": 1, "n0": 2, "n4": 2}

    def test_result_shape_has_expected_keys(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n0", direction="out", depth=1)
        assert len(rows) == 1
        row = rows[0]
        assert set(row) == {
            "properties",
            "labels",
            "relation_type",
            "relationship_types",
            "depth",
            # Canonical endpoints of the traversed edge — the only place the
            # edge's direction survives (direction="both" and depth > 1 both
            # make the caller's anchor an unreliable stand-in for the source).
            "from_id",
            "to_id",
        }
        assert row["labels"] == ["Chain"]
        assert row["relation_type"] == "next"
        assert row["relationship_types"] == ["next"]
        assert (row["from_id"], row["to_id"]) == ("n0", "n1")


# ---------------------------------------------------------------------------
# Error — unknown anchor id
# ---------------------------------------------------------------------------


class TestFindNeighborsError:
    def test_unknown_anchor_returns_empty_list_not_raise(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("does-not-exist", direction="both", depth=2)
        assert rows == []

    def test_unknown_anchor_empty_graph_returns_empty_list(self, backend):
        _name, store = backend
        rows = store.find_neighbors("nothing-seeded", direction="both", depth=1)
        assert rows == []


# ---------------------------------------------------------------------------
# Edge — depth 0, self-loop, max-depth ring closure, limit boundary, pack filter
# ---------------------------------------------------------------------------


class TestFindNeighborsEdge:
    def test_depth_zero_returns_empty(self, backend):
        _name, store = backend
        _seed_chain(store)
        rows = store.find_neighbors("n1", direction="both", depth=0)
        assert rows == []

    def test_self_loop_excludes_anchor_from_results(self, backend):
        """The BFS seeds ``visited`` with the anchor, so a self-loop never reports it."""
        _name, store = backend
        store.upsert_node("Loop", "x", {"name": "x"})
        store.upsert_edge("Loop", "x", "self", "Loop", "x", {})

        rows = store.find_neighbors("x", direction="both", depth=1)
        assert rows == []

    @pytest.mark.parametrize("incoming_first", [False, True])
    def test_two_way_pair_reports_the_outgoing_edge(self, backend, incoming_first):
        """#92: a pair joined in both directions yields one row, and that row is
        the anchor's outgoing edge. The order of the writes does not matter."""
        _name, store = backend
        store.upsert_node("Pair", "x", {})
        store.upsert_node("Pair", "y", {})
        edges = [("x", "sends", "y"), ("y", "replies", "x")]
        for source, relation, target in reversed(edges) if incoming_first else edges:
            store.upsert_edge("Pair", source, relation, "Pair", target, {})

        both = store.find_neighbors("x", direction="both", depth=1)
        assert [(r["relation_type"], r["from_id"], r["to_id"]) for r in both] == [("sends", "x", "y")]
        incoming = store.find_neighbors("x", direction="in", depth=1)
        assert [(r["relation_type"], r["from_id"], r["to_id"]) for r in incoming] == [("replies", "y", "x")]

    def test_exactly_max_depth_ring_does_not_reintroduce_anchor(self, backend):
        _name, store = backend
        _seed_ring(store, size=4)
        rows = store.find_neighbors("r0", direction="out", depth=4)
        # The ring closes back to r0 exactly at hop 4; r0 (the anchor) must
        # not reappear as its own neighbour.
        assert _ids(rows) == {"r1", "r2", "r3"}
        by_id = {r["properties"]["id"]: r["depth"] for r in rows}
        assert by_id == {"r1": 1, "r2": 2, "r3": 3}

    def test_limit_boundary_caps_result_count(self, backend):
        _name, store = backend
        _seed_hub(store, fanout=5)
        rows = store.find_neighbors("h", direction="out", depth=1, limit=2)
        assert len(rows) == 2
        # Every returned id must be a real leaf of the hub (no fabricated rows).
        assert _ids(rows) <= {f"l{i}" for i in range(5)}

    def test_limit_larger_than_available_returns_all(self, backend):
        _name, store = backend
        _seed_hub(store, fanout=5)
        rows = store.find_neighbors("h", direction="out", depth=1, limit=50)
        assert _ids(rows) == {f"l{i}" for i in range(5)}

    def test_pack_ids_filter_excludes_foreign_and_unpackaged(self, backend):
        _name, store = backend
        store.upsert_node("Claim", "a", {"pack_id": "A"})
        store.upsert_node("Claim", "b", {"pack_id": "A"})
        store.upsert_node("Claim", "c", {})  # unpackaged
        store.upsert_edge("Claim", "a", "rel", "Claim", "b", {})
        store.upsert_edge("Claim", "a", "rel", "Claim", "c", {})

        rows = store.find_neighbors("a", pack_ids=["A"])
        assert _ids(rows) == {"b"}

    def test_include_unpackaged_allows_legacy_nodes(self, backend):
        _name, store = backend
        store.upsert_node("Claim", "a", {"pack_id": "A"})
        store.upsert_node("Claim", "b", {"pack_id": "A"})
        store.upsert_node("Claim", "c", {})  # unpackaged
        store.upsert_edge("Claim", "a", "rel", "Claim", "b", {})
        store.upsert_edge("Claim", "a", "rel", "Claim", "c", {})

        rows = store.find_neighbors("a", pack_ids=["A"], include_unpackaged=True)
        assert _ids(rows) == {"b", "c"}

    def test_anchor_outside_pack_filter_returns_empty(self, backend):
        _name, store = backend
        store.upsert_node("Claim", "a", {"pack_id": "B"})
        store.upsert_node("Claim", "b", {"pack_id": "A"})
        store.upsert_edge("Claim", "a", "rel", "Claim", "b", {})

        rows = store.find_neighbors("a", pack_ids=["A"])
        assert rows == []

    def test_pack_filter_survives_hub_fanout_beyond_limit(self, backend):
        """Issue #62: the pack filter must apply BEFORE limit, not after.

        ``_seed_hub``'s fanout=5 is too small to expose this — it never
        exceeds ``limit`` (default 50), so a LIMIT-before-filter bug and a
        filter-before-LIMIT fix return identical results either way. Here
        fan-out (105) is far larger than ``limit`` (10), and the 5 in-pack
        edges are upserted LAST, after 100 foreign-pack edges, so they land
        past the limit boundary in insertion/scan order. A backend that
        applies ``LIMIT 10`` before the pack filter sees only foreign-pack
        rows and returns nothing; one that filters first finds all 5.
        """
        _name, store = backend
        store.upsert_node("Hub", "h", {"pack_id": "A"})
        for i in range(100):
            store.upsert_node("Other", f"o{i}", {"pack_id": "OTHER"})
            store.upsert_edge("Hub", "h", "touches", "Other", f"o{i}", {})
        for i in range(5):
            store.upsert_node("Target", f"p{i}", {"pack_id": "A"})
            store.upsert_edge("Hub", "h", "touches", "Target", f"p{i}", {})

        rows = store.find_neighbors("h", direction="out", depth=1, limit=10, pack_ids=["A"])
        assert _ids(rows) == {f"p{i}" for i in range(5)}


# ---------------------------------------------------------------------------
# Issue #118: space_id (column) vs properties["space"] (JSON) divergence
# ---------------------------------------------------------------------------


class TestFindNeighborsSpaceMismatch:
    def test_space_mismatch_no_longer_starves_valid_neighbors(self, backend):
        """Issue #118: upsert_node used to store space_id (column) and
        properties["space"] (JSON) independently, so a caller passing
        different values for each produced a genuinely divergent row.
        find_neighbors' SQL pushdown filtered candidate edges on the
        space_id COLUMN ahead of LIMIT, while the Python post-filter
        (_space_passes, fed by _merge_space) ran AFTER LIMIT -- so `limit`
        column-matching-but-JSON-mismatched rows consumed the whole limit
        and were then all rejected, starving genuinely valid neighbours
        further down the scan.

        Root-cause fix (_graph_common.py's _normalize_space -- the explicit
        space_id ARGUMENT wins over properties["space"], see its docstring
        for why): upsert_node now reconciles space_id/properties["space"]
        at WRITE time, so the "mismatched" nodes seeded below can no longer
        be stored divergent at all post-fix -- properties["space"] is
        forced to match the space_id argument the caller actually passed
        ("target"), so they become genuine, correctly-INCLUDED space=
        "target" nodes. There is no longer any way to construct the
        pre-fix divergent row shape through this store's public write API
        at all, which is exactly why find_neighbors is never starved by it
        again -- not just for the always-valid nodes seeded after the
        mismatched batch, but for the (now also valid) mismatched batch
        itself, since it is impossible to tell them apart anymore.
        """
        _name, store = backend
        store.upsert_node("Hub", "h", {}, space_id="target")
        # First 10 (== limit): caller passes space_id="target" but
        # properties["space"]="other" -- pre-fix these are stored genuinely
        # divergent and consume the whole SQL LIMIT before Python ever
        # rejects them.
        for i in range(10):
            store.upsert_node("Leaf", f"m{i}", {"space": "other"}, space_id="target")
            store.upsert_edge("Hub", "h", "touches", "Leaf", f"m{i}", {})
        # 5 more, always-valid (no divergence), inserted AFTER the mismatched
        # batch so a LIMIT-before-effective-filter bug never reaches them.
        for i in range(5):
            store.upsert_node("Leaf", f"v{i}", {}, space_id="target")
            store.upsert_edge("Hub", "h", "touches", "Leaf", f"v{i}", {})

        rows = store.find_neighbors("h", direction="out", depth=1, limit=10, spaces=["target"])

        assert rows, "starved: 15 real space=target neighbours exist but find_neighbors returned none"
        assert len(rows) == 10  # limit boundary reached -- not starved down to 0 or 5
        assert _ids(rows) <= {f"m{i}" for i in range(10)} | {f"v{i}" for i in range(5)}
        assert all(r["properties"].get("space") == "target" for r in rows)
