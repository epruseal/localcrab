"""
R6 characterization contract: pins ``find_neighbors()`` behavior across
LocalGraphStore and PGGraphStore (env-gated).
A refactor of the traversal must keep this suite green without changes.
``TestNeighborSelection`` pins the selection and order contract (#937).

This is NOT a cross-backend equivalence suite (test_pg_graph_doc_parity.py /
test_graph_pack_filter*.py already cover pack-filter parity in depth) — it
pins each backend's *own* current behavior, including one deliberate,
already-existing divergence (self-loop handling at depth=1, see
TestFindNeighborsEdge.test_self_loop_excludes_anchor_from_results): Kuzu's
depth==1 fast path (``_find_neighbors_1hop``) does not filter the anchor id
out of results the way Local/PG's BFS ``visited`` seed does, so a self-loop
edge makes Kuzu return the anchor node as its own "neighbour" while Local/PG
do not. Verified empirically against current code before writing this file
(see Stage 4 report) — not a bug this stage fixes, just a fact this stage
must not accidentally change.

Fixtures follow the project's existing gating conventions:
    - local: always runs (tmp_path sqlite file).
    - pg: skipped unless OPENCRAB_PG_TEST_URL is set (mirrors
      test_pg_graph_doc_parity.py / test_pg_stores_direct.py), own uuid
      schema per test, dropped in teardown.
    - Kùzu is covered separately by a capability-negative assertion because
      its transaction owner is not qualified.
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

    The fixture gives a fresh store per test. The seeding and the assertions
    below are the same for every backend, except where a test checks the
    backend name (self-loop case).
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


def test_kuzu_find_neighbors_is_capability_negative():
    from opencrab.common.graph_identity import GraphReadCapabilityUnavailable
    from opencrab.stores.kuzu_graph_store import KuzuUnavailableGraphStore

    with pytest.raises(GraphReadCapabilityUnavailable):
        KuzuUnavailableGraphStore().find_neighbors("n1")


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
        """Pins a real, pre-existing cross-backend divergence.

        Local/PG's BFS seeds ``visited = {node_id}`` before expanding, so a
        self-loop edge's destination (the anchor itself) is always filtered
        out. Kuzu's depth==1 path calls ``_find_neighbors_1hop`` directly
        without that anchor-exclusion check, so a self-loop DOES show up as
        a "neighbour" of itself. This is characterization, not a bug fix —
        the assertion branches on backend name because the two behaviors
        are genuinely different today.
        """
        name, store = backend
        store.upsert_node("Loop", "x", {"name": "x"})
        store.upsert_edge("Loop", "x", "self", "Loop", "x", {})

        rows = store.find_neighbors("x", direction="both", depth=1)
        if name == "kuzu":
            assert _ids(rows) == {"x"}
        else:
            assert rows == []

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

        Local/PG apply the filter before the limit. Kuzu was deliberately
        left unfixed — its ``props``/``properties`` columns are opaque
        serialized-JSON STRING blobs, not per-field columns, so there is no
        safe way to push this into Cypher WHERE without a schema change
        (see the note in ``kuzu_graph_store.py``'s ``_find_neighbors_1hop``)
        — so this pins its still-broken behavior rather than papering over
        it with an xfail.
        """
        name, store = backend
        store.upsert_node("Hub", "h", {"pack_id": "A"})
        for i in range(100):
            store.upsert_node("Other", f"o{i}", {"pack_id": "OTHER"})
            store.upsert_edge("Hub", "h", "touches", "Other", f"o{i}", {})
        for i in range(5):
            store.upsert_node("Target", f"p{i}", {"pack_id": "A"})
            store.upsert_edge("Hub", "h", "touches", "Target", f"p{i}", {})

        rows = store.find_neighbors("h", direction="out", depth=1, limit=10, pack_ids=["A"])
        if name == "kuzu":
            assert _ids(rows) == set()
        else:
            assert _ids(rows) == {f"p{i}" for i in range(5)}


# ---------------------------------------------------------------------------
# Issue #118: space_id (column) vs properties["space"] (JSON) divergence
# ---------------------------------------------------------------------------


class TestFindNeighborsSpaceMismatch:
    def test_space_mismatch_no_longer_starves_valid_neighbors(self, backend):
        """Issue #118: upsert_node used to store space_id (column) and
        properties["space"] (JSON) independently, so a caller passing
        different values for each produced a genuinely divergent row.
        find_neighbors' SQL/Cypher pushdown filtered candidate edges on the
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


# ---------------------------------------------------------------------------
# Issue #937: a hub shares the limit between directions, relations and frontier nodes
# ---------------------------------------------------------------------------

_SCOPES = {"plain": {}, "packs": {"pack_ids": ["A"]}, "spaces": {"spaces": ["s"]}}


def _node(store, node_id: str, pack: str = "A", space: str = "s", **props) -> None:
    store.upsert_node("Item", node_id, {"pack_id": pack, **props}, space_id=space)


def _edge(store, from_id: str, relation: str, to_id: str, **props) -> None:
    store.upsert_edge("Item", from_id, relation, "Item", to_id, {"pack_id": "A", **props})


def _picked(rows: list[dict]) -> list[tuple[str, str, str, int]]:
    return [(r["from_id"], r["relation_type"], r["to_id"], r["depth"]) for r in rows]


def _raw(store, sql: str, params: dict) -> list:
    """Run one write or read on the store's own tables, below its write API."""
    if store._dialect.name == "sqlite":
        cursor = store._conn.execute(sql, params)
        rows = cursor.fetchall()
        store._conn.commit()
        return rows
    with store._engine.begin() as conn:
        result = conn.execute(store._text(sql), params)
        return result.fetchall() if result.returns_rows else []


class TestNeighborSelection:
    @pytest.mark.parametrize("scope", _SCOPES)
    def test_order_takes_one_edge_per_direction_and_relation_in_turn(self, backend, scope):
        _name, store = backend
        _node(store, "hub")
        for i in range(12):
            _node(store, f"c{i:02d}")
            _edge(store, "hub", "contains", f"c{i:02d}")
        for name, relation in (("s1", "supports"), ("s0", "supports"), ("m0", "about")):
            _node(store, name)
            _edge(store, name, relation, "hub")
        _node(store, "x0")
        _edge(store, "hub", "cites", "x0")

        rows = store.find_neighbors("hub", limit=8, **_SCOPES[scope])

        assert _picked(rows) == [
            ("hub", "cites", "x0", 1),
            ("m0", "about", "hub", 1),
            ("hub", "contains", "c00", 1),
            ("s0", "supports", "hub", 1),
            ("hub", "contains", "c01", 1),
            ("s1", "supports", "hub", 1),
            ("hub", "contains", "c02", 1),
            ("hub", "contains", "c03", 1),
        ]

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_hub_in_the_frontier_leaves_a_share_to_other_nodes(self, backend, scope):
        _name, store = backend
        for name in ("start", "a-hub", "b-quiet", "leaf", "origin"):
            _node(store, name)
        _edge(store, "start", "contains", "a-hub")
        _edge(store, "start", "contains", "b-quiet")
        for i in range(12):
            _node(store, f"h{i:02d}")
            _edge(store, "a-hub", "contains", f"h{i:02d}")
        _edge(store, "origin", "supports", "a-hub")
        _edge(store, "b-quiet", "contains", "leaf")

        rows = store.find_neighbors("start", depth=2, limit=6, **_SCOPES[scope])

        assert _picked(rows) == [
            ("start", "contains", "a-hub", 1),
            ("start", "contains", "b-quiet", 1),
            ("a-hub", "contains", "h00", 2),
            ("b-quiet", "contains", "leaf", 2),
            ("origin", "supports", "a-hub", 2),
            ("a-hub", "contains", "h01", 2),
        ]

    def test_limit_below_the_number_of_groups_reaches_both_directions(self, backend):
        _name, store = backend
        for name in ("hub", "a", "b", "c", "x"):
            _node(store, name)
        for name in "abc":
            _edge(store, "hub", "cites", name)
        _edge(store, "hub", "contains", "b")
        _edge(store, "x", "supports", "hub")

        assert [r["properties"]["id"] for r in store.find_neighbors("hub", limit=2)] == ["a", "x"]

    def test_limit_below_the_number_of_groups_reaches_every_frontier_node(self, backend):
        _name, store = backend
        for name in ("start", "a", "b", "a1", "a2", "a3", "b1"):
            _node(store, name)
        for from_id, relation, to_id in (
            ("start", "contains", "a"), ("start", "contains", "b"),
            ("a", "cites", "a1"), ("a", "contains", "a2"), ("a3", "supports", "a"), ("b1", "supports", "b"),
        ):
            _edge(store, from_id, relation, to_id)

        assert [r["properties"]["id"] for r in store.find_neighbors("start", depth=2, limit=4)] == [
            "a", "b", "a1", "b1",
        ]

    @pytest.mark.parametrize("spoiler", ["pack", "space", "bad_edge", "no_node", "already_found"])
    def test_group_keeps_its_turn_when_its_first_candidates_fail(self, backend, spoiler):
        """The incoming group's first ids fail a check, so its next id takes the same turn.

        There are more failing ids than one confirmation read covers at this limit."""
        _name, store = backend
        for name in ("hub", "a", "b", "c", "x"):
            _node(store, name)
        for name in "abc":
            _edge(store, "hub", "contains", name)
        _edge(store, "x", "supports", "hub")
        if spoiler == "already_found":
            _edge(store, "a", "supports", "hub")
        for bad in () if spoiler == "already_found" else [f"0{i}" for i in range(9)]:
            _node(store, bad, pack="B" if spoiler == "pack" else "A", space="t" if spoiler == "space" else "s")
            _edge(store, bad, "supports", "hub")
            if spoiler == "bad_edge":
                _raw(store, f"UPDATE {store._table('graph_edges')} SET properties='[1]' WHERE from_id=:i", {"i": bad})
            if spoiler == "no_node":
                _raw(store, f"DELETE FROM {store._table('graph_nodes')} WHERE node_id=:i", {"i": bad})

        rows = store.find_neighbors("hub", limit=2, pack_ids=["A"], spaces=["s"])

        assert [r["properties"]["id"] for r in rows] == ["a", "x"]

    @pytest.mark.parametrize("spoiler", ["pack", "space", "edge_pack", "bad_edge", "no_node", "already_found"])
    @pytest.mark.parametrize("hub", ["anchor", "frontier"])
    def test_group_without_a_readable_neighbour_takes_no_turn(self, backend, spoiler, hub):
        """An unreadable row must not decide which readable neighbours the limit keeps."""
        _name, store = backend
        for name in ("start", "a", "b", "c", "x", "y", "hub", "peer", "p1", "p2"):
            _node(store, name)
        # Outgoing: cites has a and c, contains has b. Incoming: supports has x, then y.
        for relation, to_id in (("cites", "a"), ("cites", "c"), ("contains", "b")):
            _edge(store, "hub", relation, to_id)
        for from_id in "xy":
            _edge(store, from_id, "supports", "hub")
        # A second node in the frontier waits for the turns of the hub.
        for from_id, to_id in (("start", "hub"), ("start", "peer"), ("peer", "p1"), ("peer", "p2")):
            _edge(store, from_id, "contains", to_id)
        call = {"node_id": "hub", "depth": 1} if hub == "anchor" else {"node_id": "start", "depth": 2}
        first = 2 if hub == "anchor" else 4

        def results():
            return [
                _picked(store.find_neighbors(**call, limit=limit, pack_ids=["A"], spaces=["s"]))
                for limit in range(first, first + 4)
            ]

        before = results()
        assert before[0][-2:] == [
            ("hub", "cites", "a", call["depth"]),
            ("start", "contains", "hub", 1) if hub == "anchor" else ("peer", "contains", "p1", 2),
        ]
        # Every new group sorts before the readable ones of its direction.
        for relation in ("about", "blocks"):
            if spoiler == "already_found":
                _edge(store, "a", relation, "hub")
                continue
            bad = f"bad-{relation}"
            _node(store, bad, pack="B" if spoiler == "pack" else "A", space="t" if spoiler == "space" else "s")
            _edge(store, "hub", relation, bad)
            _edge(store, bad, relation, "hub")
            edges, nodes = store._table("graph_edges"), store._table("graph_nodes")
            if spoiler in ("edge_pack", "bad_edge"):
                raw = '{"pack_id": "B"}' if spoiler == "edge_pack" else "[1]"
                _raw(store, f"UPDATE {edges} SET properties=:raw WHERE relation=:r", {"raw": raw, "r": relation})
            if spoiler == "no_node":
                _raw(store, f"DELETE FROM {nodes} WHERE node_id=:i", {"i": bad})

        assert results() == before

    def test_rows_outside_the_filters_do_not_change_a_random_graph(self, backend):
        """The same graph twice, once with unreadable rows. The answers must be equal."""
        import random

        _name, store = backend
        rng = random.Random(937)
        nodes, edges = {}, {}
        for i in range(18):
            nodes[f"n{i:02d}"] = (rng.choice("AAAB"), rng.choice("ssst")) if i else ("A", "s")
        while len(edges) < 90:
            a, b = rng.sample(sorted(nodes), 2)
            if rng.random() < 0.4:
                a, b = rng.sample(["n00", b], 2) if b != "n00" else (a, b)
            edges[(a, rng.choice(["about", "cites", "contains", "supports"]), b)] = rng.choice("AAAAAB")
        for prefix, clean in (("full-", False), ("only-", True)):
            kept = {n for n, scope in nodes.items() if not clean or scope == ("A", "s")}
            store.upsert_nodes_batch([
                {"node_type": "Item", "node_id": prefix + n, "properties": {"pack_id": nodes[n][0]},
                 "space_id": nodes[n][1]} for n in sorted(kept)
            ])
            store.upsert_edges_batch([
                {"from_type": "Item", "from_id": prefix + a, "relation": r, "to_type": "Item", "to_id": prefix + b,
                 "properties": {"pack_id": p}}
                for (a, r, b), p in edges.items() if {a, b} <= kept and not (clean and p == "B")
            ])

        for depth in (1, 2, 3):
            for limit in (*range(1, 16), 100):
                full, only = (
                    [
                        (a[5:], r, b[5:], hop) for a, r, b, hop in _picked(store.find_neighbors(
                            prefix + "n00", depth=depth, limit=limit, pack_ids=["A"], spaces=["s"],
                        ))
                    ]
                    for prefix in ("full-", "only-")
                )
                assert full == only, (depth, limit)

    def test_space_filter_reads_only_neighbours_in_the_space(self, backend, monkeypatch):
        """One space must not make the planner read all nodes of that space, and
        a neighbour outside the space must not leave the database. Many spaces
        must stay below the 999 variables of an old SQLite build."""
        name, store = backend
        store.upsert_nodes_batch([
            {"node_type": "Item", "node_id": f"n{i:03d}", "properties": {"pack_id": "A"}, "space_id": "s"}
            for i in range(250)
        ])
        store.upsert_edges_batch([
            {"from_type": "Item", "from_id": "n000", "relation": "contains", "to_type": "Item", "to_id": f"n{i:03d}",
             "properties": {"pack_id": "A"}} for i in range(1, 250)
        ])
        ran = []
        fetch_all = store._fetch_all

        _node(store, "rare", space="r")
        _node(store, "rare-peer", space="r")
        for i in range(1, 250):
            _edge(store, "rare", "contains", f"n{i:03d}")
        _edge(store, "rare-peer", "supports", "rare")

        def spy(sql, params):
            rows = fetch_all(sql, params)
            ran.append((sql, params, len(rows)))
            return rows

        monkeypatch.setattr(store, "_fetch_all", spy)
        for spaces in (["s"], ["s", *(f"t{i}" for i in range(1000))]):
            assert len(store.find_neighbors("n000", limit=240, pack_ids=["A"], spaces=spaces)) == 240
        before = len(ran)
        assert _ids(store.find_neighbors("rare", spaces=["r"])) == {"rare-peer"}
        monkeypatch.undo()

        assert sum(count for sql, _params, count in ran[before:] if "JOIN" in sql) == 1
        ran = [(sql, params) for sql, params, _count in ran]

        assert max(len(params) for _sql, params in ran) <= 999
        if name == "local":
            for sql, params in ran:
                plan = " ".join(row[3] for row in _raw(store, "EXPLAIN QUERY PLAN " + sql, params))
                assert "idx_nodes_space" not in plan
                assert "SCAN e" not in plan and "SCAN n" not in plan and "SCAN graph_" not in plan

    def test_a_hub_with_every_neighbour_on_both_sides_needs_few_queries(self, backend, monkeypatch):
        """Each neighbour is a candidate of two groups, so half of the rows read ahead
        are already in the result. The groups must not go on with one row per query."""
        _name, store = backend
        ids = [f"n{i:03d}" for i in range(400)]
        store.upsert_nodes_batch([
            {"node_type": "Item", "node_id": n, "properties": {"pack_id": "A"}, "space_id": "s"} for n in ["hub", *ids]
        ])
        store.upsert_edges_batch([
            {"from_type": "Item", "from_id": a, "relation": f"r{i % 7}", "to_type": "Item", "to_id": b,
             "properties": {"pack_id": "A"}}
            for i, n in enumerate(ids) for a, b in (("hub", n), (n, "hub"))
        ])
        ran = []
        fetch_all = store._fetch_all
        monkeypatch.setattr(store, "_fetch_all", lambda sql, params: ran.append(sql) or fetch_all(sql, params))

        assert len(store.find_neighbors("hub", limit=220, pack_ids=["A"])) == 220

        assert len(ran) <= 40

    def test_more_groups_than_one_confirmation_chunk(self, backend):
        from opencrab.stores._sql_graph_base import _NEIGHBOR_CHUNK

        _name, store = backend
        count = _NEIGHBOR_CHUNK + 30
        ids = [f"m{i:04d}" for i in range(count)]
        store.upsert_nodes_batch([
            {"node_type": "Item", "node_id": n, "properties": {"pack_id": "A"}, "space_id": "s"}
            for n in ["start", *ids, *(f"leaf-{m}" for m in ids)]
        ])
        store.upsert_edges_batch([
            {"from_type": "Item", "from_id": a, "relation": "contains", "to_type": "Item", "to_id": b,
             "properties": {"pack_id": "A"}}
            for m in ids for a, b in (("start", m), (m, f"leaf-{m}"))
        ])

        rows = store.find_neighbors("start", depth=2, limit=2 * count - 1, pack_ids=["A"])

        assert [r["to_id"] for r in rows] == ids + [f"leaf-{m}" for m in ids][:-1]

    def test_composite_pack_id_is_not_treated_as_no_pack(self, backend):
        """An empty JSON array or object is falsy in Python. It is a data error, not an unpackaged row."""
        _name, store = backend
        for name in ("hub", "ok", "edge-list", "edge-map", "node-list"):
            _node(store, name)
            if name != "hub":
                _edge(store, "hub", "contains", name)
        edges, nodes = store._table("graph_edges"), store._table("graph_nodes")
        for target, raw in (("edge-list", '{"pack_id": []}'), ("edge-map", '{"pack_id": {}}')):
            _raw(store, f"UPDATE {edges} SET properties=:raw WHERE to_id=:i", {"raw": raw, "i": target})
        _raw(store, f"UPDATE {nodes} SET properties=:raw WHERE node_id=:i", {
            "raw": '{"id": "node-list", "pack_id": []}', "i": "node-list",
        })

        rows = store.find_neighbors("hub", pack_ids=["A"], include_unpackaged=True)

        assert _ids(rows) == {"ok"}

    def test_rows_that_pass_only_the_sql_filter_are_excluded(self, backend):
        """The SQL filter compares the JSON text of a composite pack_id. The Python
        policy decides on the value. A space must match in the column and in the
        merged properties."""
        _name, store = backend
        for name in ("hub", "ok", "composite", "moved", "column"):
            _node(store, name)
            if name != "hub":
                _edge(store, "hub", "contains", name)
        for target, raw in (
            ("composite", '{"id": "composite", "pack_id": ["A"]}'),
            ("moved", '{"id": "moved", "pack_id": "A", "space": "t"}'),
        ):
            _raw(store, f"UPDATE {store._table('graph_nodes')} SET properties=:raw WHERE node_id=:i",
                 {"raw": raw, "i": target})
        _raw(store, f"UPDATE {store._table('graph_nodes')} SET space_id='t', properties=:raw WHERE node_id=:i",
             {"raw": '{"id": "column", "pack_id": "A", "space": "s"}', "i": "column"})

        assert _ids(store.find_neighbors("hub", pack_ids=["A", '["A"]'], spaces=["s"])) == {"ok"}

    @pytest.mark.parametrize("scope", _SCOPES)
    def test_edge_update_that_moves_the_row_keeps_the_result(self, backend, scope):
        name, store = backend
        _node(store, "hub")
        _node(store, "before")
        _edge(store, "before", "contains", "hub")
        for i in range(60):
            _node(store, f"n{i:03d}")
            _edge(store, "hub", "contains", f"n{i:03d}", note="x" * 400)
            _node(store, f"i{i:03d}")
            _edge(store, f"i{i:03d}", "supports", "hub", note="x" * 400)

        def results():
            return [
                _picked(store.find_neighbors(anchor, depth=depth, limit=5, **_SCOPES[scope]))
                for anchor, depth in (("hub", 1), ("before", 2))
            ]

        before = results()
        table = store._table("graph_edges")
        page = f"SELECT (ctid::text::point)[0] FROM {table} WHERE to_id=:t"
        old_page = _raw(store, page, {"t": "n001"}) if name == "pg" else None

        store.update_edge(
            "Item", "hub", "contains", "Item", "n001", {"pack_id": "A", "note": "y" * 1500},
            expected_current_digest=store.get_edge_digest("hub", "contains", "n001"), owner_pack_id="A",
        )

        if name == "pg":
            assert _raw(store, page, {"t": "n001"}) != old_page, "the update must move the row to another page"
        after = results()
        assert after == before
        assert ("hub", "contains", "n001", 1) in after[0]
        assert ("hub", "contains", "n001", 2) in after[1]

    def test_insertion_order_and_collation_do_not_change_the_result(self, backend):
        """The expected list is written out, so SQLite and PostgreSQL agree with
        each other as well. The ids sort differently under a locale collation."""
        _name, store = backend
        ids = ["b", "B", "a", "_x", "가", "나", "é", "-1", "Z"]
        _node(store, "hub")
        for node_id in ids:
            _node(store, node_id)
        for node_id in ids:
            _edge(store, "hub", "contains", node_id)

        rows = store.find_neighbors("hub", limit=7)

        assert [r["to_id"] for r in rows] == ["-1", "B", "Z", "_x", "a", "b", "é"]

    @pytest.mark.parametrize("spoiler", ["foreign_node", "foreign_edge", "bad_node", "bad_edge", "no_node", "space"])
    def test_skipped_candidates_do_not_use_the_limit(self, backend, spoiler):
        """The skipped rows sort first and fill more than one confirmation chunk."""
        from opencrab.stores._sql_graph_base import _NEIGHBOR_CHUNK

        _name, store = backend
        nodes = [{"node_type": "Item", "node_id": "hub", "properties": {"pack_id": "A"}, "space_id": "s"}]
        edges = []
        for i in range(_NEIGHBOR_CHUNK + 20):
            nodes.append({
                "node_type": "Item", "node_id": f"a{i:04d}",
                "properties": {"pack_id": "OTHER" if spoiler == "foreign_node" else "A"},
                "space_id": "t" if spoiler == "space" else "s",
            })
            edges.append({
                "from_type": "Item", "from_id": "hub", "relation": "contains", "to_type": "Item",
                "to_id": f"a{i:04d}", "properties": {"pack_id": "OTHER" if spoiler == "foreign_edge" else "A"},
            })
        store.upsert_nodes_batch(nodes)
        store.upsert_edges_batch(edges)
        for i in range(3):
            _node(store, f"z{i}")
            _edge(store, "hub", "contains", f"z{i}")
        edges_t, nodes_t = store._table("graph_edges"), store._table("graph_nodes")
        damage = {
            "bad_node": f"UPDATE {nodes_t} SET properties='[1]' WHERE node_id LIKE :p",
            "bad_edge": f"UPDATE {edges_t} SET properties='[1]' WHERE to_id LIKE :p",
            "no_node": f"DELETE FROM {nodes_t} WHERE node_id LIKE :p",
        }
        if spoiler in damage:
            _raw(store, damage[spoiler], {"p": "a%"})

        rows = store.find_neighbors("hub", limit=2, pack_ids=["A"], spaces=["s"])

        assert [r["to_id"] for r in rows] == ["z0", "z1"]

    def test_neighbours_already_found_do_not_use_the_limit(self, backend):
        """Both directions reach the same nodes, and the second hop points back at them."""
        _name, store = backend
        _node(store, "hub")
        for i in range(4):
            _node(store, f"n{i}")
            _node(store, f"z{i}")
            _edge(store, "hub", "contains", f"n{i}")
            _edge(store, f"n{i}", "part_of", "hub")
        for i in range(4):
            for j in range(4):
                if i != j:
                    _edge(store, f"n{i}", "contains", f"n{j}")
            _edge(store, f"n{i}", "contains", f"z{i}")

        assert _ids(store.find_neighbors("hub", limit=4)) == {"n0", "n1", "n2", "n3"}
        assert _ids(store.find_neighbors("hub", depth=2, limit=8)) == {f"{c}{i}" for c in "nz" for i in range(4)}

    def test_result_set_below_the_limit_matches_a_plain_traversal(self, backend):
        import random

        _name, store = backend
        rng = random.Random(937)
        node = {f"n{i}": (rng.choice("AAB"), rng.choice("sst")) for i in range(24)}
        edge = {}
        for _ in range(60):
            a, b = rng.sample(sorted(node), 2)
            edge[(a, rng.choice(["contains", "supports", "cites"]), b)] = rng.choice("AAAB")
        store.upsert_nodes_batch([
            {"node_type": "Item", "node_id": n, "properties": {"pack_id": p}, "space_id": s}
            for n, (p, s) in node.items()
        ])
        store.upsert_edges_batch([
            {"from_type": "Item", "from_id": a, "relation": r, "to_type": "Item", "to_id": b,
             "properties": {"pack_id": p}}
            for (a, r, b), p in edge.items()
        ])

        def expected(start, direction, depth, packs, spaces):
            def ok(n):
                return (packs is None or node[n][0] in packs) and (spaces is None or node[n][1] in spaces)

            if not ok(start):
                return {}
            found, level = {start: 0}, [start]
            for hop in range(1, depth + 1):
                nxt = []
                for (a, _r, b), p in edge.items():
                    if packs is not None and p not in packs:
                        continue
                    for here, there, way in ((a, b, "out"), (b, a, "in")):
                        if direction in ("both", way) and here in level and there not in found and ok(there):
                            found[there] = hop
                            nxt.append(there)
                level = nxt
            del found[start]
            return found

        for start in ("n0", "n1", "n2", "n3"):
            for direction in ("out", "in", "both"):
                for depth in (1, 2, 3):
                    for packs in (None, ["A"]):
                        for spaces in (None, ["s"]):
                            rows = store.find_neighbors(
                                start, direction, depth, limit=100, pack_ids=packs, spaces=spaces,
                            )
                            got = {r["properties"]["id"]: r["depth"] for r in rows}
                            assert len(got) == len(rows)
                            case = (start, direction, depth, packs, spaces)
                            assert got == expected(*case), case

    @pytest.mark.parametrize("scope", _SCOPES)
    @pytest.mark.parametrize("bounds", [{"limit": 0}, {"limit": -1}, {"depth": 0}, {"depth": -1}])
    def test_empty_bounds_return_nothing_without_a_query(self, backend, monkeypatch, bounds, scope):
        """Issue #347: the guard runs before the anchor lookup of a scoped call."""
        _name, store = backend
        _node(store, "hub")
        _node(store, "n")
        _edge(store, "hub", "contains", "n")

        def refuse(*_args, **_kwargs):
            raise AssertionError("a query ran")

        monkeypatch.setattr(store, "_fetch_all", refuse)
        monkeypatch.setattr(store, "_fetch_one", refuse)
        assert store.find_neighbors("hub", **bounds, **_SCOPES[scope]) == []

    def test_graph_leg_of_a_query_sees_the_incoming_side_of_a_hub(self, backend):
        from unittest.mock import MagicMock

        from opencrab.ontology.query import HybridQuery

        _name, store = backend
        _node(store, "hub")
        for i in range(12):
            _node(store, f"c{i:02d}")
            _edge(store, "hub", "contains", f"c{i:02d}")
        _node(store, "zz-evidence")
        _edge(store, "zz-evidence", "supports", "hub")

        found = HybridQuery(MagicMock(available=False), store)._graph_expand(["hub"], 1, 10, pack_ids=["A"])

        assert len(found) == 10
        assert "zz-evidence" in {r.node_id for r in found}
