"""Contract tests that both graph backends share.

B1 ``find_path(from_id, to_id, max_depth)``: ``max_depth`` is the maximum number
of hops, and the search follows outgoing edges only.

B2 ``delete_node(node_type, node_id) -> bool``: True only when the node itself was
deleted. The number of deleted edges does not change the answer.
"""

from __future__ import annotations

import os
import uuid

import pytest

from opencrab.stores.local_graph_store import LocalGraphStore

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
requires_pg = pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set -- PG contract tests skipped"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def local_store(tmp_path):
    store = LocalGraphStore(str(tmp_path / "graph.db"))
    yield store
    store.close()


@pytest.fixture
def pg_engine():
    if not PG_URL:
        yield None
        return
    from sqlalchemy import create_engine

    engine = create_engine(PG_URL)
    yield engine
    engine.dispose()


@pytest.fixture
def pg_store(pg_engine):
    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set -- PG contract tests skipped")
    from sqlalchemy import text

    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"t{uuid.uuid4().hex[:12]}_c"
    store = PGGraphStore(pg_engine, schema=schema)
    yield store
    with pg_engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


def _make_chain(store, length: int, prefix: str = "n") -> None:
    """Create a directed chain prefix0 -> prefix1 -> ... -> prefix{length}."""
    for i in range(length + 1):
        store.upsert_node("Item", f"{prefix}{i}", {})
    for i in range(length):
        store.upsert_edge("Item", f"{prefix}{i}", "next", "Item", f"{prefix}{i + 1}")


# ---------------------------------------------------------------------------
# B1 -- find_path: max_depth hops, out-edges only
# ---------------------------------------------------------------------------


class TestFindPathLocal:
    def test_path_of_exactly_max_depth_hops_is_found(self, local_store):
        _make_chain(local_store, 4)
        path = local_store.find_path("n0", "n4", max_depth=4)
        assert [step["relation"] for step in path] == ["next"] * 4
        assert path[-1]["node"]["id"] == "n4"

    def test_path_requiring_max_depth_plus_one_hops_not_found(self, local_store):
        """RED today: local allows up to 2*max_depth hops, so a 5-hop chain
        is (wrongly) found with max_depth=4."""
        _make_chain(local_store, 5)
        assert local_store.find_path("n0", "n5", max_depth=4) == []

    def test_single_hop(self, local_store):
        _make_chain(local_store, 1)
        path = local_store.find_path("n0", "n1", max_depth=4)
        assert path == [{"node": {"id": "n1"}, "relation": "next"}]

    def test_no_path(self, local_store):
        local_store.upsert_node("Item", "a", {})
        local_store.upsert_node("Item", "b", {})
        assert local_store.find_path("a", "b", max_depth=4) == []

    def test_unknown_src_or_dst_returns_empty(self, local_store):
        _make_chain(local_store, 2)
        assert local_store.find_path("does_not_exist", "n2", max_depth=4) == []
        assert local_store.find_path("n0", "does_not_exist", max_depth=4) == []

    def test_reverse_edge_not_reachable_out_only(self, local_store):
        """B1 is out-edges only: a<-b must NOT be reachable as a->b."""
        local_store.upsert_node("Item", "a", {})
        local_store.upsert_node("Item", "b", {})
        local_store.upsert_edge("Item", "b", "next", "Item", "a")
        assert local_store.find_path("a", "b", max_depth=4) == []


@requires_pg
class TestFindPathPg:
    def test_path_of_exactly_max_depth_hops_is_found(self, pg_store):
        _make_chain(pg_store, 4)
        path = pg_store.find_path("n0", "n4", max_depth=4)
        assert [step["relation"] for step in path] == ["next"] * 4
        assert path[-1]["node"]["id"] == "n4"

    def test_path_requiring_max_depth_plus_one_hops_not_found(self, pg_store):
        """RED today: pg allows up to 2*max_depth hops, same as local."""
        _make_chain(pg_store, 5)
        assert pg_store.find_path("n0", "n5", max_depth=4) == []

    def test_single_hop(self, pg_store):
        _make_chain(pg_store, 1)
        path = pg_store.find_path("n0", "n1", max_depth=4)
        assert path == [{"node": {"id": "n1"}, "relation": "next"}]

    def test_no_path(self, pg_store):
        pg_store.upsert_node("Item", "a", {})
        pg_store.upsert_node("Item", "b", {})
        assert pg_store.find_path("a", "b", max_depth=4) == []

    def test_unknown_src_or_dst_returns_empty(self, pg_store):
        _make_chain(pg_store, 2)
        assert pg_store.find_path("does_not_exist", "n2", max_depth=4) == []
        assert pg_store.find_path("n0", "does_not_exist", max_depth=4) == []


# ---------------------------------------------------------------------------
# B2 -- delete_node: True iff the node itself was deleted
# ---------------------------------------------------------------------------


class TestDeleteNodeLocal:
    def test_node_with_edges_deleted_true(self, local_store):
        local_store.upsert_node("Item", "a", {})
        local_store.upsert_node("Item", "b", {})
        local_store.upsert_edge("Item", "a", "next", "Item", "b")
        assert local_store.delete_node("Item", "a") is True

    def test_nonexistent_node_false(self, local_store):
        assert local_store.delete_node("Item", "never_existed") is False

    def test_node_with_zero_edges_deleted_true(self, local_store):
        """RED today: LocalGraphStore's delete_node returns the *edge*-DELETE
        rowcount, so a node with no incident edges deletes silently but
        returns False."""
        local_store.upsert_node("Item", "lonely", {})
        assert local_store.delete_node("Item", "lonely") is True
        assert local_store.get_node("Item", "lonely") is None


@requires_pg
class TestDeleteNodePg:
    def test_node_with_edges_deleted_true(self, pg_store):
        pg_store.upsert_node("Item", "a", {})
        pg_store.upsert_node("Item", "b", {})
        pg_store.upsert_edge("Item", "a", "next", "Item", "b")
        assert pg_store.delete_node("Item", "a") is True

    def test_nonexistent_node_false(self, pg_store):
        assert pg_store.delete_node("Item", "never_existed") is False

    def test_node_with_zero_edges_deleted_true(self, pg_store):
        """RED today: same QUIRK as local (PGGraphStore.delete_node's
        docstring names it "QUIRK PRESERVED ON PURPOSE")."""
        pg_store.upsert_node("Item", "lonely", {})
        assert pg_store.delete_node("Item", "lonely") is True
        assert pg_store.get_node("Item", "lonely") is None


class TestDeleteNodeTypeMismatch:
    """delete_node(node_type, node_id) must match on the (node_type, node_id)
    PAIR, not node_id alone — a wrong node_type must be a no-op (return
    False, node stays)."""

    def test_local_wrong_type_is_noop(self, local_store):
        local_store.upsert_node("Item", "a", {})
        assert local_store.delete_node("WrongType", "a") is False
        assert local_store.get_node_by_id("a") is not None

    @requires_pg
    def test_pg_wrong_type_is_noop(self, pg_store):
        pg_store.upsert_node("Item", "a", {})
        assert pg_store.delete_node("WrongType", "a") is False
        assert pg_store.get_node_by_id("a") is not None
