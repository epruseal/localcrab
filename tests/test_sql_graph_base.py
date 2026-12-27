"""Unit tests for opencrab/stores/_sql_graph_base.py (_SqlGraphStoreBase).

Exercises the shared 20-method graph-store surface against a minimal
SQLite-backed test double — no PG dependency, no adoption by
LocalGraphStore/PGGraphStore needed (this base is not yet wired into either,
per its own module docstring). Proves the shared SQL text/logic is not just
structurally plausible but actually correct against a real sqlite3
connection, mirroring test_sql_dialect.py's "executes against a real
connection" strategy for _sql_doc_base.py.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

import pytest

from opencrab.common.graph_identity import (
    EdgeIdentityConflict,
    GraphPropertyCorruptionError,
    GraphPropertyValidationError,
    GraphReadCapabilityUnavailable,
    NodeIdentityConflict,
)
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sql_graph_base import GRAPH_STORE_SCHEMA, _SqlGraphStoreBase
from opencrab.stores._sqlite_base import _SqliteConnMixin


class _SqliteGraphStoreDouble(_SqlGraphStoreBase):
    """Minimal concrete adopter — implements only the hooks, no lifecycle
    frills (thread-locals, WAL, locks) since single-threaded tests don't
    need them; proves the base's hook CONTRACT is sufficient on its own."""

    _dialect = SQLITE
    _private_db = True
    _own_tx = _SqliteConnMixin._own_tx
    _abort_tx = _SqliteConnMixin._abort_tx

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:")
        self._available = True
        for stmt in SQLITE.render_ddl(GRAPH_STORE_SCHEMA):
            self._conn.execute(stmt)
        self._conn.commit()

    def _table(self, name: str) -> str:
        return name

    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        return self._conn.execute(sql, params).fetchall()

    def _fetch_one(self, sql: str, params: dict[str, Any]) -> tuple | None:
        return self._conn.execute(sql, params).fetchone()

    def _exec_write(self, sql: str, params: dict[str, Any]) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount

    def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
        rowcounts = []
        for sql, params in statements:
            cur = self._conn.execute(sql, params)
            rowcounts.append(cur.rowcount)
        self._conn.commit()
        return rowcounts

    def _exec_write_batch(self, sql: str, params_list: list[dict[str, Any]]) -> None:
        self._conn.executemany(sql, params_list)
        self._conn.commit()

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError("not available")

    _SQLITE_MALFORMED_JSON_MESSAGES = frozenset({"malformed JSON"})

    def _is_malformed_json_error(self, exc: Exception) -> bool:
        # issue #415: exact-message match, mirrors local_graph_store.py's
        # real implementation -- must not swallow unrelated OperationalErrors
        # (e.g. "no such column").
        return (
            isinstance(exc, sqlite3.OperationalError)
            and str(exc) in self._SQLITE_MALFORMED_JSON_MESSAGES
        )


def _store() -> _SqliteGraphStoreDouble:
    return _SqliteGraphStoreDouble()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_graph_store_schema_renders_and_executes_sqlite():
    conn = sqlite3.connect(":memory:")
    try:
        for stmt in SQLITE.render_ddl(GRAPH_STORE_SCHEMA):
            conn.execute(stmt)
        conn.commit()
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"graph_nodes", "graph_edges"} <= tables
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_nodes_pack", "idx_nodes_space", "idx_edges_from", "idx_edges_to"} <= indexes
    finally:
        conn.close()


def test_graph_store_schema_postgres_pack_index_double_parens():
    stmts = SQLITE.render_ddl(GRAPH_STORE_SCHEMA)
    from opencrab.stores._sql_dialect import POSTGRES

    pg_stmts = POSTGRES.render_ddl(GRAPH_STORE_SCHEMA, schema_name="s1")
    pg_idx = next(s for s in pg_stmts if "idx_nodes_pack" in s)
    assert "((properties->>'pack_id'))" in pg_idx

    sqlite_idx = next(s for s in stmts if "idx_nodes_pack" in s)
    assert "(json_extract(properties, '$.pack_id'))" in sqlite_idx
    assert "((json_extract" not in sqlite_idx  # single parens, not double


# ---------------------------------------------------------------------------
# Node / edge CRUD
# ---------------------------------------------------------------------------


def test_upsert_and_get_node_roundtrip():
    store = _store()
    props = store.upsert_node("Person", "p1", {"name": "Alice"})
    assert props == {"name": "Alice", "id": "p1"}
    assert store.get_node("Person", "p1") == {"name": "Alice", "id": "p1"}
    assert store.get_node("Person", "nope") is None


def test_upsert_node_conflict_is_rejected_without_mutation():
    store = _store()
    store.upsert_node("Person", "p1", {"first_only": "x", "shared": "old"})
    with pytest.raises(NodeIdentityConflict):
        store.upsert_node("Person", "p1", {"shared": "new"})
    node = store.get_node("Person", "p1")
    assert node == {"first_only": "x", "shared": "old", "id": "p1"}


def test_lookup_node_type():
    store = _store()
    store.upsert_node("Person", "p1", {})
    assert store.lookup_node_type("p1") == "Person"
    assert store.lookup_node_type("nope") is None


def test_lookup_node_type_malformed_raises():
    # A row matched but node_type came back empty -- a data-integrity fault,
    # not "not found" (#162). The column is NOT NULL, so an empty string is
    # the reachable malformed shape; write it directly since upsert_node's
    # own validation would refuse it through the normal API.
    store = _store()
    store.upsert_node("Person", "p1", {})
    store._conn.execute("UPDATE graph_nodes SET node_type = '' WHERE node_id = :id", {"id": "p1"})
    store._conn.commit()

    with pytest.raises(GraphReadCapabilityUnavailable):
        store.lookup_node_type("p1")


@pytest.mark.parametrize("bad_label", ["has space", "1leadingdigit", "kebab-case"])
def test_lookup_node_type_truthy_but_invalid_label_raises(bad_label):
    # A row matched with a NON-empty node_type that is still not a legal
    # label -- the column disallows NULL and upsert_node's own validation
    # would refuse this shape through the normal API, so it is written
    # directly. The bare "not node_type" check (#162 v1/v2) let this pass
    # through as if it were a real type, and OntologyBuilder.add_edge would
    # forward it to get_node/upsert_edge, which raise a raw
    # TypeError/ValueError there instead of the intended fail-closed
    # graph-unavailable receipt (#162 codex review round 6).
    store = _store()
    store.upsert_node("Person", "p1", {})
    store._conn.execute(
        "UPDATE graph_nodes SET node_type = :nt WHERE node_id = :id", {"nt": bad_label, "id": "p1"}
    )
    store._conn.commit()

    with pytest.raises(GraphReadCapabilityUnavailable):
        store.lookup_node_type("p1")


def test_lookup_node_type_raises_when_unavailable():
    # #162: an unavailable store cannot tell "node absent" from "store
    # down" -- it must raise instead of degrading to None, so
    # OntologyBuilder.add_edge can refuse the write instead of guessing a
    # default type.
    store = _store()
    store._available = False
    with pytest.raises(GraphReadCapabilityUnavailable):
        store.lookup_node_type("p1")


@pytest.mark.parametrize(
    "exc_type", [KeyError, TypeError, AttributeError, IndexError, ValueError, AssertionError]
)
def test_lookup_node_type_propagates_programming_errors(exc_type):
    # _fetch_one is implemented differently per backend (local_graph_store.py
    # vs pg_graph_store.py, #162 v3 codex review) -- an adapter mistype or
    # signature drift there must surface as itself, not be disguised as
    # "store unavailable" (full denylist coverage round 5).
    store = _store()

    def _boom(sql, params):
        raise exc_type("boom")

    store._fetch_one = _boom
    with pytest.raises(exc_type):
        store.lookup_node_type("p1")


def test_lookup_node_type_wraps_other_errors_with_cause():
    store = _store()
    original = sqlite3.OperationalError("database is locked")

    def _boom(sql, params):
        raise original

    store._fetch_one = _boom
    with pytest.raises(GraphReadCapabilityUnavailable) as excinfo:
        store.lookup_node_type("p1")
    assert excinfo.value.__cause__ is original


def test_delete_node_matches_type_and_id_pair():
    store = _store()
    store.upsert_node("Person", "p1", {})
    # wrong node_type must NOT delete
    assert store.delete_node("WrongType", "p1") is False
    assert store.get_node("Person", "p1") is not None
    # correct pair deletes
    assert store.delete_node("Person", "p1") is True
    assert store.get_node("Person", "p1") is None
    assert store.delete_node("Person", "p1") is False


def test_delete_node_also_removes_incident_edges():
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    store.upsert_edge("Person", "a", "knows", "Person", "b")
    assert store.delete_node("Person", "a") is True
    assert store.find_by_relations("b", ["knows"], direction="in") == []


def test_delete_edge_duplicate_key_row_is_corrupted_not_silently_deleted():
    """#402 rev.6: delete_edge decodes its ownership check with _as_dict
    (plain json.loads, no object_pairs_hook), which collapses a duplicate-key
    `properties` value to its LAST key -- direct-SQL corruption only, a
    normal upsert can never serialize duplicate keys. Pre-fix: an
    owner_pack_id matching the last-written key deletes the row even though
    parse_properties_object/decode_properties -- the shared decode contract
    every other pack-ownership write path already uses (upsert_edge,
    update_edge, upsert_node, update_node) -- would reject the row outright.
    Post-fix: decode_properties rejects the duplicate key and delete_edge
    raises fail-closed instead, matching update_edge's sibling pattern."""
    store = _store()
    store.upsert_node("Person", "a", {"pack_id": "victim-pack"})
    store.upsert_node("Person", "b", {"pack_id": "victim-pack"})
    store.upsert_edge("Person", "a", "knows", "Person", "b", {"pack_id": "victim-pack"})
    _corrupt_edge_properties(
        store, "a", "b",
        raw='{"pack_id": "victim-pack", "pack_id": "attacker-pack"}',
    )

    with pytest.raises(GraphPropertyCorruptionError):
        store.delete_edge("a", "knows", "b", owner_pack_id="attacker-pack")


def test_upsert_edge_conflict_is_rejected_without_mutation():
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    store.upsert_edge("Person", "a", "knows", "Person", "b", {"since": 2020})
    with pytest.raises(EdgeIdentityConflict):
        store.upsert_edge("Person", "a", "knows", "Person", "b", {"since": 2021})
    edge = store.get_edge("Person", "a", "knows", "Person", "b")
    assert edge["since"] == 2020


def test_count_nodes():
    store = _store()
    store.upsert_node("Person", "p1", {})
    store.upsert_node("Person", "p2", {})
    store.upsert_node("Org", "o1", {})
    assert store.count_nodes() == 3
    assert store.count_nodes("Person") == 2
    assert store.count_nodes("Org") == 1
    assert store.count_nodes("Nope") == 0


# ---------------------------------------------------------------------------
# list_packs — pack_id str unification
# ---------------------------------------------------------------------------


def test_list_packs_pack_id_is_always_str():
    """Even on the SQLite dialect (json_extract preserves native JSON types),
    the base's list_packs() must coerce pack_id to str (Stage 6b Deliverable
    2 — unify to str)."""
    store = _store()
    store.upsert_node("Item", "n1", {"pack_id": 42})
    store.upsert_node("Item", "n2", {"pack_id": 42})
    packs = store.list_packs()
    assert len(packs) == 1
    assert packs[0]["pack_id"] == "42"
    assert isinstance(packs[0]["pack_id"], str)
    assert packs[0]["node_count"] == 2


def test_list_packs_gives_the_id_and_the_count():
    store = _store()
    store.upsert_node("Dataset", "dataset:packA", {"pack_id": "packA", "title": "My Pack"})
    store.upsert_node("Item", "i1", {"pack_id": "packA"})
    assert store.list_packs() == [{"pack_id": "packA", "node_count": 2}]


def test_list_packs_min_nodes_filter():
    store = _store()
    store.upsert_node("Item", "i1", {"pack_id": "small"})
    store.upsert_node("Item", "i1b", {"pack_id": "big"})
    store.upsert_node("Item", "i2b", {"pack_id": "big"})
    packs = store.list_packs(min_nodes=2)
    assert [p["pack_id"] for p in packs] == ["big"]


def test_list_packs_survives_one_malformed_row_via_json_get_safe():
    """issue #415 design.md §8 row 2: `list_packs()`'s aggregate query has no
    index-preserving fast path to protect, so it uses `json_get_safe` (not the
    retry mechanism) directly. RED: the pre-#415 bare `json_get`-built query
    dies on a malformed row. GREEN: `list_packs()` survives the identical
    data, silently excluding the malformed row (its `pack_id` resolves to SQL
    NULL, tripping the query's own `WHERE pid IS NOT NULL`) while still
    aggregating the well-formed pack normally."""
    store = _store()
    store.upsert_node("Item", "good1", {"pack_id": "p1"})
    store.upsert_node("Item", "good2", {"pack_id": "p1"})
    store.upsert_node("Item", "bad", {"pack_id": "p1"})
    _corrupt_node_properties_malformed(store, "bad")

    pid = store._dialect.json_get("properties", "pack_id")
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        store._conn.execute(
            f"SELECT {pid} AS pack_id, COUNT(*) FROM graph_nodes"
            f" WHERE {pid} IS NOT NULL GROUP BY {pid}"
        ).fetchall()

    packs = store.list_packs()  # must not raise
    assert len(packs) == 1
    assert packs[0]["pack_id"] == "p1"
    assert packs[0]["node_count"] == 2, "the malformed row must not be counted"


# ---------------------------------------------------------------------------
# find_neighbors (BFS) / find_path / find_by_relations
# ---------------------------------------------------------------------------


def _make_chain(store, length: int, prefix: str = "n") -> None:
    for i in range(length + 1):
        store.upsert_node("Item", f"{prefix}{i}", {})
    for i in range(length):
        store.upsert_edge("Item", f"{prefix}{i}", "next", "Item", f"{prefix}{i + 1}")


def test_find_neighbors_basic_bfs():
    store = _store()
    _make_chain(store, 3)
    res = store.find_neighbors("n0", direction="out", depth=1, limit=50)
    assert len(res) == 1
    assert res[0]["properties"]["id"] == "n1"
    assert res[0]["relation_type"] == "next"
    assert res[0]["depth"] == 1

    res2 = store.find_neighbors("n0", direction="out", depth=2, limit=50)
    ids = sorted(r["properties"]["id"] for r in res2)
    assert ids == ["n1", "n2"]


def test_find_neighbors_pack_filter():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p2"})
    store.upsert_edge("Item", "a", "rel", "Item", "b")
    assert store.find_neighbors("a", direction="out", pack_ids=["p1"]) == []
    res = store.find_neighbors("a", direction="out", pack_ids=["p1", "p2"])
    assert len(res) == 1


def test_find_neighbors_anchor_fails_filter_returns_empty():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    assert store.find_neighbors("a", pack_ids=["other"]) == []


def test_pack_filter_matches_node_passes_across_falsy_and_typed_pack_ids():
    """Issue #62 follow-up: the traversal must admit exactly the same nodes
    ``_node_passes`` does, for every JSON pack_id shape — not just
    null/missing. A SQL predicate can differ from Python for ``""``, ``0``,
    ``false`` and numbers.

    Contrastive by construction: for each (pack_ids, include_unpackaged)
    config, the expected admit set is computed directly from
    ``_node_passes`` (not hand-derived), so this catches either side
    drifting from the other, not just today's specific bug.
    """
    from opencrab.stores._graph_common import _node_passes

    # Every edge here carries no properties of its own, so ``_edge_passes``
    # collapses to exactly the node-side check.
    store = _store()
    variants: dict[str, dict] = {
        "n_null": {"pack_id": None},
        "n_missing": {},
        "n_empty": {"pack_id": ""},
        "n_zero": {"pack_id": 0},
        "n_real_zero": {"pack_id": 0.0},  # trap: text "0.0" != text "0", must still be falsy
        "n_false": {"pack_id": False},
        "n_own_pack": {"pack_id": "A"},
        "n_foreign": {"pack_id": "B"},
        "n_number": {"pack_id": 5},
        "n_true": {"pack_id": True},
        "n_string_zero": {"pack_id": "0"},  # trap: truthy string, must NOT be folded into falsy 0
    }
    for node_id, props in variants.items():
        store.upsert_node("Item", node_id, props)

    for case, (pack_ids, include_unpackaged) in enumerate([
        (["A"], False),
        (["A"], True),
        (["5", "True"], False),
        (["0"], False),  # n_string_zero must be admitted here, n_zero/n_real_zero must not
    ]):
        pack_set = set(pack_ids)
        expected = {
            node_id
            for node_id, props in variants.items()
            if _node_passes({**props, "id": node_id}, pack_set, include_unpackaged)
        }
        # The anchor must pass its own filter, so each case has a hub in its own pack.
        hub = f"hub{case}"
        store.upsert_node("Hub", hub, {"pack_id": pack_ids[0]})
        for node_id in variants:
            store.upsert_edge("Hub", hub, "touches", "Item", node_id)
        rows = store.find_neighbors(hub, "out", 1, 50, pack_ids, include_unpackaged)
        actual = {row["to_id"] for row in rows}
        assert actual == expected, (pack_ids, include_unpackaged, actual, expected)


def test_find_neighbors_hub_fanout_respects_limit():
    store = _store()
    store.upsert_node("Hub", "hub", {})
    for i in range(30):
        store.upsert_node("Item", f"i{i}", {})
        store.upsert_edge("Hub", "hub", "touches", "Item", f"i{i}")
    res = store.find_neighbors("hub", direction="out", depth=1, limit=10)
    assert len(res) == 10
    ids = [r["properties"]["id"] for r in res]
    assert len(ids) == len(set(ids))


def test_find_path():
    store = _store()
    _make_chain(store, 4)
    path = store.find_path("n0", "n4", max_depth=4)
    assert [step["relation"] for step in path] == ["next"] * 4
    assert path[-1]["node"]["id"] == "n4"


def test_find_path_hop_bound_not_found():
    store = _store()
    _make_chain(store, 5)
    assert store.find_path("n0", "n5", max_depth=4) == []


def test_find_path_no_path():
    store = _store()
    store.upsert_node("Item", "a", {})
    store.upsert_node("Item", "b", {})
    assert store.find_path("a", "b", max_depth=4) == []


def test_find_by_relations_direction_both():
    store = _store()
    store.upsert_node("Item", "a", {})
    store.upsert_node("Item", "b", {})
    store.upsert_node("Item", "c", {})
    store.upsert_edge("Item", "a", "next", "Item", "b")
    store.upsert_edge("Item", "c", "next", "Item", "a")
    res = store.find_by_relations("a", ["next"], direction="both")
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["b", "c"]


def test_find_by_relations_empty_relations_returns_empty():
    store = _store()
    store.upsert_node("Item", "a", {})
    assert store.find_by_relations("a", []) == []


# --- #402 round 6: find_by_relations() never fetched or decode-checked the
# EDGE's own properties column at all (unlike find_neighbors(), which always has).
# A corrupted edge row -- e.g. a duplicate-key `properties` JSON object,
# reachable only via direct-SQL writes since a normal upsert_edge/
# update_edge call can never serialize one -- was returned as an ordinary
# relationship as long as the far-side node itself decoded fine. These
# tests reproduce that gap on each leg find_by_relations builds its own SQL
# for (out, in), plus a "both" combination, each with a healthy-edge
# control so the fix cannot be over-broad and start dropping normal edges.


def test_find_by_relations_out_excludes_corrupted_edge():
    store = _store()
    store.upsert_node("Item", "a", {})
    store.upsert_node("Item", "b", {})
    store.upsert_node("Item", "c", {})
    store.upsert_edge("Item", "a", "next", "Item", "b")  # corrupted below
    store.upsert_edge("Item", "a", "next", "Item", "c")  # control: stays healthy
    _corrupt_edge_properties(store, "a", "b")

    res = store.find_by_relations("a", ["next"], direction="out")
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["c"]


def test_find_by_relations_in_excludes_corrupted_edge():
    store = _store()
    store.upsert_node("Item", "a", {})
    store.upsert_node("Item", "b", {})
    store.upsert_node("Item", "c", {})
    store.upsert_edge("Item", "b", "next", "Item", "a")  # corrupted below
    store.upsert_edge("Item", "c", "next", "Item", "a")  # control: stays healthy
    _corrupt_edge_properties(store, "b", "a")

    res = store.find_by_relations("a", ["next"], direction="in")
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["c"]


def test_find_by_relations_both_excludes_corrupted_edge_on_either_leg():
    store = _store()
    store.upsert_node("Item", "a", {})
    store.upsert_node("Item", "b", {})  # out target, corrupted
    store.upsert_node("Item", "c", {})  # out control
    store.upsert_node("Item", "d", {})  # in source, corrupted
    store.upsert_node("Item", "e", {})  # in control
    store.upsert_edge("Item", "a", "next", "Item", "b")
    store.upsert_edge("Item", "a", "next", "Item", "c")
    store.upsert_edge("Item", "d", "next", "Item", "a")
    store.upsert_edge("Item", "e", "next", "Item", "a")
    _corrupt_edge_properties(store, "a", "b")
    _corrupt_edge_properties(store, "d", "a")

    res = store.find_by_relations("a", ["next"], direction="both")
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["c", "e"]


# --- #402 round 6, scoped counterpart: find_by_relations_scoped()'s `leg()`
# only decode-checked the far-side NODE (via get_node's own
# GraphPropertyCorruptionError), never the EDGE row its own SQL selects --
# even though that SQL already fetches e.properties for the pack-membership
# predicate (edge_cond). A corrupted edge that both endpoints and the pack
# scope would otherwise authorize was returned as an ordinary relationship.
# The authorization-control-group test (an edge genuinely out of scope,
# unrelated to corruption) lives in test_read_scope_isolation.py; this pair
# isolates the corruption axis on its own with a single-pack scope so a
# regression cannot hide behind an authorization-filter coincidence.


def test_find_by_relations_scoped_excludes_corrupted_edge_out():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p1"})  # corrupted edge target
    store.upsert_node("Item", "c", {"pack_id": "p1"})  # control: healthy edge
    store.upsert_edge("Item", "a", "next", "Item", "b", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "next", "Item", "c", {"pack_id": "p1"})
    _corrupt_edge_properties(store, "a", "b", raw='{"pack_id": "p1", "pack_id": "p1"}')

    res = store.find_by_relations_scoped("a", ["next"], ["p1"], "out", 20)
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["c"]


def test_find_by_relations_scoped_excludes_corrupted_edge_in():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p1"})  # corrupted edge source
    store.upsert_node("Item", "c", {"pack_id": "p1"})  # control: healthy edge
    store.upsert_edge("Item", "b", "next", "Item", "a", {"pack_id": "p1"})
    store.upsert_edge("Item", "c", "next", "Item", "a", {"pack_id": "p1"})
    _corrupt_edge_properties(store, "b", "a", raw='{"pack_id": "p1", "pack_id": "p1"}')

    res = store.find_by_relations_scoped("a", ["next"], ["p1"], "in", 20)
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["c"]


# --- #402 round 7: find_by_relations()/find_by_relations_scoped() decode-
# checked the EDGE (round 6, above) and the far-side node (via get_node,
# pre-existing) but never the ANCHOR itself -- the node_id the caller
# passed in. A corrupted anchor's relationships were returned as if the
# anchor were healthy, unlike find_neighbors() (which already checks the
# BFS anchor, round 4 gap 2) and get_node() (which raises for the same
# node). Found by codex CLI during round 6's dual verification, then
# design-verified over two rounds before this fix (design.md's round 7
# sections). Each test pairs the corrupted anchor with a distinct healthy
# anchor of the same shape so the fix cannot be over-broad and start
# blocking every anchor.


def test_find_by_relations_out_excludes_corrupted_anchor():
    store = _store()
    store.upsert_node("Item", "a", {})  # anchor, corrupted below
    store.upsert_node("Item", "b", {})
    store.upsert_edge("Item", "a", "next", "Item", "b")
    _corrupt_node_properties(store, "a")

    store.upsert_node("Item", "x", {})  # control: healthy anchor
    store.upsert_node("Item", "y", {})
    store.upsert_edge("Item", "x", "next", "Item", "y")

    assert store.find_by_relations("a", ["next"], direction="out") == []
    res = store.find_by_relations("x", ["next"], direction="out")
    assert [r["properties"]["id"] for r in res] == ["y"]


def test_find_by_relations_in_excludes_corrupted_anchor():
    store = _store()
    store.upsert_node("Item", "a", {})  # anchor, corrupted below
    store.upsert_node("Item", "b", {})
    store.upsert_edge("Item", "b", "next", "Item", "a")
    _corrupt_node_properties(store, "a")

    store.upsert_node("Item", "x", {})  # control: healthy anchor
    store.upsert_node("Item", "y", {})
    store.upsert_edge("Item", "y", "next", "Item", "x")

    assert store.find_by_relations("a", ["next"], direction="in") == []
    res = store.find_by_relations("x", ["next"], direction="in")
    assert [r["properties"]["id"] for r in res] == ["y"]


def test_find_by_relations_both_excludes_corrupted_anchor():
    store = _store()
    store.upsert_node("Item", "a", {})  # anchor, corrupted below
    store.upsert_node("Item", "b", {})
    store.upsert_node("Item", "c", {})
    store.upsert_edge("Item", "a", "next", "Item", "b")
    store.upsert_edge("Item", "c", "next", "Item", "a")
    _corrupt_node_properties(store, "a")

    store.upsert_node("Item", "x", {})  # control: healthy anchor
    store.upsert_node("Item", "y", {})
    store.upsert_node("Item", "z", {})
    store.upsert_edge("Item", "x", "next", "Item", "y")
    store.upsert_edge("Item", "z", "next", "Item", "x")

    assert store.find_by_relations("a", ["next"], direction="both") == []
    res = store.find_by_relations("x", ["next"], direction="both")
    ids = sorted(r["properties"]["id"] for r in res)
    assert ids == ["y", "z"]


def test_find_by_relations_orphan_anchor_still_returns_relations():
    """Regression control for the fix's LEFT JOIN choice (design.md round
    7): an edge whose anchor has no matching graph_nodes row at all (never
    upserted, or removed independently of its edges) must still return
    normally -- only an anchor row that EXISTS but fails decode_properties
    is newly excluded. An INNER JOIN here would silently start dropping
    orphan-anchor edges too, a referential-integrity behavior change
    outside this fix's scope."""
    store = _store()
    store.upsert_node("Item", "y", {})
    store._conn.execute(
        "INSERT INTO graph_edges (from_type, from_id, relation, to_type, to_id, properties)"
        " VALUES ('Ghost', 'ghost-1', 'next', 'Item', 'y', '{}')"
    )
    store._conn.commit()

    res = store.find_by_relations("ghost-1", ["next"], direction="out")
    assert [r["properties"]["id"] for r in res] == ["y"]


def test_find_by_relations_scoped_excludes_corrupted_anchor_out():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})  # anchor, corrupted below
    store.upsert_node("Item", "b", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "next", "Item", "b", {"pack_id": "p1"})
    _corrupt_node_properties(store, "a", raw='{"pack_id": "p1", "pack_id": "p1"}')

    store.upsert_node("Item", "x", {"pack_id": "p1"})  # control: healthy anchor
    store.upsert_node("Item", "y", {"pack_id": "p1"})
    store.upsert_edge("Item", "x", "next", "Item", "y", {"pack_id": "p1"})

    assert store.find_by_relations_scoped("a", ["next"], ["p1"], "out", 20) == []
    res = store.find_by_relations_scoped("x", ["next"], ["p1"], "out", 20)
    assert [r["properties"]["id"] for r in res] == ["y"]


def test_find_by_relations_scoped_excludes_corrupted_anchor_in():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})  # anchor, corrupted below
    store.upsert_node("Item", "b", {"pack_id": "p1"})
    store.upsert_edge("Item", "b", "next", "Item", "a", {"pack_id": "p1"})
    _corrupt_node_properties(store, "a", raw='{"pack_id": "p1", "pack_id": "p1"}')

    store.upsert_node("Item", "x", {"pack_id": "p1"})  # control: healthy anchor
    store.upsert_node("Item", "y", {"pack_id": "p1"})
    store.upsert_edge("Item", "y", "next", "Item", "x", {"pack_id": "p1"})

    assert store.find_by_relations_scoped("a", ["next"], ["p1"], "in", 20) == []
    res = store.find_by_relations_scoped("x", ["next"], ["p1"], "in", 20)
    assert [r["properties"]["id"] for r in res] == ["y"]


# --- #402 round 7, legacy composite-key homonym cross-check (codex CLI
# BLOCKING 1 in round 7's first design-verification pass): under the
# pre-issue80 schema, graph_nodes' PK was (node_type, node_id), so the same
# node_id could be claimed by two different node_types at once. A
# type-agnostic single-row anchor lookup (LIMIT 1, no ORDER BY -- like
# _fetch_node_props_by_id(), already used elsewhere for a type-agnostic
# anchor check) could arbitrarily pick either row, so it was rejected for
# this fix. Both methods instead resolve each edge's anchor by the exact
# (node_type, node_id) that specific edge itself recorded, so a healthy
# TypeA/a and a corrupted TypeB/a are judged independently and correctly
# even though they share the id "a". LocalGraphStore's read path remains
# reachable against a legacy-schema database (_require_available() checks
# only self._available, not schema state -- only the write-path guard
# checks schema state), so this scenario is reachable in production, not
# just in this synthetic fixture.
#
# The double below is intentionally NOT _SqliteGraphStoreDouble/_store():
# that class is built from the CURRENT schema (GRAPH_STORE_SCHEMA), whose
# graph_nodes PK is node_id alone -- a true homonym cannot exist there (see
# test_get_nodes_by_id_returns_the_single_global_identity_row(), which
# documents and relies on that global uniqueness). Rows are seeded with raw
# INSERTs, not upsert_node/upsert_edge -- those assume the current
# single-column PK's ON CONFLICT target and would not apply cleanly to the
# composite-key table.


def _legacy_double() -> _SqliteGraphStoreDouble:
    store = _SqliteGraphStoreDouble.__new__(_SqliteGraphStoreDouble)
    store._conn = sqlite3.connect(":memory:")
    store._available = True
    store._conn.executescript(
        """
        CREATE TABLE graph_nodes (
            node_type TEXT NOT NULL,
            node_id TEXT NOT NULL,
            space_id TEXT,
            properties TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (node_type, node_id)
        );
        CREATE TABLE graph_edges (
            from_type TEXT NOT NULL,
            from_id TEXT NOT NULL,
            relation TEXT NOT NULL,
            to_type TEXT NOT NULL,
            to_id TEXT NOT NULL,
            properties TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (from_type, from_id, relation, to_type, to_id)
        );
        """
    )
    store._conn.commit()
    return store


def _legacy_insert_node(store, node_type: str, node_id: str, raw_properties: str) -> None:
    store._conn.execute(
        "INSERT INTO graph_nodes (node_type, node_id, properties) VALUES (:t, :i, :p)",
        {"t": node_type, "i": node_id, "p": raw_properties},
    )
    store._conn.commit()


def _legacy_insert_edge(
    store,
    from_type: str,
    from_id: str,
    relation: str,
    to_type: str,
    to_id: str,
    raw_properties: str = "{}",
) -> None:
    store._conn.execute(
        "INSERT INTO graph_edges"
        " (from_type, from_id, relation, to_type, to_id, properties)"
        " VALUES (:ft, :fi, :r, :tt, :ti, :p)",
        {"ft": from_type, "fi": from_id, "r": relation, "tt": to_type, "ti": to_id, "p": raw_properties},
    )
    store._conn.commit()


def test_find_by_relations_legacy_homonym_anchor_checked_by_the_edges_own_type():
    store = _legacy_double()
    _legacy_insert_node(store, "TypeA", "a", '{"k": "healthy"}')
    _legacy_insert_node(store, "TypeB", "a", "[1, 2, 3]")  # corrupted, unrelated homonym
    _legacy_insert_node(store, "Item", "b", '{"id": "b"}')
    _legacy_insert_edge(store, "TypeA", "a", "next", "Item", "b")

    res = store.find_by_relations("a", ["next"], direction="out")
    assert [r["properties"]["id"] for r in res] == ["b"]


@pytest.mark.parametrize("corrupted", ["TypeB", "TypeC"])
def test_find_neighbors_legacy_homonym_neighbour_uses_the_readable_row(corrupted):
    """Two edges with one (from_id, relation, to_id), one for each type of the
    neighbour. A corrupted row must not hide the healthy one (#937)."""
    store = _legacy_double()
    _legacy_insert_node(store, "TypeA", "a", '{"id": "a"}')
    for node_type in ("TypeB", "TypeC"):
        _legacy_insert_node(store, node_type, "b", "[1]" if node_type == corrupted else '{"id": "b"}')
        _legacy_insert_edge(store, "TypeA", "a", "next", node_type, "b")

    rows = store.find_neighbors("a")

    assert [(r["properties"]["id"], r["labels"]) for r in rows] == [("b", ["TypeC" if corrupted == "TypeB" else "TypeB"])]


def test_find_by_relations_scoped_legacy_homonym_out_leg_anchor_corrupted():
    """Scoped 'both': the out leg's anchor (TypeA/a) is corrupted while the
    in leg's anchor (TypeB/a) stays healthy -- only reachable under the
    legacy schema, where the two legs' anchor JOINs can resolve to
    different physical rows sharing one node_id. The out-leg relation must
    be dropped and the in-leg relation must survive."""
    store = _legacy_double()
    _legacy_insert_node(store, "TypeA", "a", '{"pack_id": "p1", "pack_id": "p1"}')  # corrupted
    _legacy_insert_node(store, "TypeB", "a", '{"pack_id": "p1"}')  # healthy
    _legacy_insert_node(store, "Item", "out-target", '{"pack_id": "p1", "id": "out-target"}')
    _legacy_insert_node(store, "Item", "in-source", '{"pack_id": "p1", "id": "in-source"}')
    _legacy_insert_edge(store, "TypeA", "a", "next", "Item", "out-target", '{"pack_id": "p1"}')
    _legacy_insert_edge(store, "Item", "in-source", "next", "TypeB", "a", '{"pack_id": "p1"}')

    res = store.find_by_relations_scoped("a", ["next"], ["p1"], "both", 20)
    assert [r["properties"]["id"] for r in res] == ["in-source"]


def test_find_by_relations_scoped_legacy_homonym_in_leg_anchor_corrupted():
    """Mirror of the above with the roles reversed: the in leg's anchor
    (TypeB/a) is corrupted while the out leg's anchor (TypeA/a) stays
    healthy. The in-leg relation must be dropped and the out-leg relation
    must survive."""
    store = _legacy_double()
    _legacy_insert_node(store, "TypeA", "a", '{"pack_id": "p1"}')  # healthy
    _legacy_insert_node(store, "TypeB", "a", '{"pack_id": "p1", "pack_id": "p1"}')  # corrupted
    _legacy_insert_node(store, "Item", "out-target", '{"pack_id": "p1", "id": "out-target"}')
    _legacy_insert_node(store, "Item", "in-source", '{"pack_id": "p1", "id": "in-source"}')
    _legacy_insert_edge(store, "TypeA", "a", "next", "Item", "out-target", '{"pack_id": "p1"}')
    _legacy_insert_edge(store, "Item", "in-source", "next", "TypeB", "a", '{"pack_id": "p1"}')

    res = store.find_by_relations_scoped("a", ["next"], ["p1"], "both", 20)
    assert [r["properties"]["id"] for r in res] == ["out-target"]


# #402 round 8 (design discarded, see design.md -- lead arbitration: the
# legacy-homonym read-path bug this round found in find_neighbors()/
# find_path() is real but out of this PR's current-schema scope, tracked as
# issue #426). This test pins the CURRENT-schema counterpart of the round-7
# legacy-homonym tests above: on GRAPH_STORE_SCHEMA (node_id alone is the
# primary key), a second node_type can never claim an id already in use --
# upsert_node() rejects it via NodeIdentityConflict before any row is
# written (see also test_get_nodes_by_id_returns_the_single_global_identity_row).
# So _fetch_node_props_by_id()'s type-agnostic `WHERE node_id=:nid` --
# find_neighbors()/find_path()'s start-anchor check -- can never match more
# than one row on this schema, and is therefore exactly as precise as a
# type-checked lookup would be. Only a legacy (pre-issue80, composite-key)
# database can create the homonym ambiguity round 8 found.
def test_start_anchor_lookup_cannot_see_a_type_homonym_on_current_schema():
    store = _store()
    store.upsert_node("TypeA", "shared", {"pack_id": "p1"})
    with pytest.raises(NodeIdentityConflict):
        store.upsert_node("TypeB", "shared", {"pack_id": "p1"})

    rows = store._fetch_all(
        f"SELECT node_type FROM {store._table('graph_nodes')} WHERE node_id=:nid",
        {"nid": "shared"},
    )
    assert [r[0] for r in rows] == ["TypeA"]

    store.upsert_node("Item", "leaf", {"pack_id": "p1"})
    store.upsert_edge("TypeA", "shared", "next", "Item", "leaf", {"pack_id": "p1"})

    _corrupt_node_properties(store, "shared")
    assert store.find_neighbors("shared", direction="out") == []
    assert store.find_path("shared", "leaf") == []


# ---------------------------------------------------------------------------
# get_node_by_id / export_nodes / export_edges / batch upserts
# ---------------------------------------------------------------------------


def test_get_node_by_id():
    store = _store()
    store.upsert_node("Person", "p1", {"name": "Alice"})
    node = store.get_node_by_id("p1")
    assert node["node_type"] == "Person"
    assert node["name"] == "Alice"
    assert store.get_node_by_id("nope") is None


def test_get_nodes_by_id_returns_the_single_global_identity_row():
    # A node_id is globally unique, independent of node_type. A second
    # logical row with the same id is rejected before any ambiguous lookup.
    store = _store()
    store.upsert_node("Document", "dup", {"pack_id": "packA"})
    with pytest.raises(NodeIdentityConflict):
        store.upsert_node("Concept", "dup", {"pack_id": "packB"})

    nodes = store.get_nodes_by_id("dup")

    assert nodes == [{"pack_id": "packA", "id": "dup", "node_type": "Document"}]


def test_get_nodes_by_id_missing_returns_empty_list():
    store = _store()
    assert store.get_nodes_by_id("nope") == []


def test_get_nodes_by_id_row_shape_matches_get_node_by_id():
    store = _store()
    store.upsert_node("Person", "p1", {"name": "Alice"}, space_id="resource")

    [node] = store.get_nodes_by_id("p1")
    single = store.get_node_by_id("p1")

    assert node == single
    assert node["node_type"] == "Person"
    assert node["space"] == "resource"


def test_export_nodes_and_edges_with_pack_filter():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p2"})
    store.upsert_edge("Item", "a", "rel", "Item", "b", {})

    all_nodes = store.export_nodes()
    assert len(all_nodes) == 2
    p1_nodes = store.export_nodes(pack_id="p1")
    assert len(p1_nodes) == 1
    assert p1_nodes[0]["props"]["id"] == "a"

    all_edges = store.export_edges()
    assert len(all_edges) == 1
    assert all_edges[0]["source_props"]["id"] == "a"
    assert all_edges[0]["target_props"]["id"] == "b"

    p2_edges = store.export_edges(pack_id="p2")
    assert len(p2_edges) == 1  # target node b carries pack_id=p2


def test_export_nodes_pack_id_and_space_pushdown_beyond_limit_boundary():
    """issue #54: pack_id + space together must not undercount when the
    matching (target-space) rows sort AFTER the limit boundary.

    Seeds one pack with 20 "noise"-space nodes inserted first, then 5
    "concept"-space nodes inserted last. With limit=10 and the old
    limit-before-filter behaviour, export_nodes(pack_id=..., limit=10) would
    fetch only the first 10 rows (all "noise") and a Python space post-filter
    would find zero matches -- undercounting 5 real matches down to 0. The
    fix pushes space into the WHERE clause ahead of LIMIT, so all 5 matches
    are returned regardless of scan order.
    """
    store = _store()
    for i in range(20):
        store.upsert_node("Item", f"a{i:02d}", {"pack_id": "p1"}, space_id="noise")
    for i in range(5):
        store.upsert_node("Item", f"z{i:02d}", {"pack_id": "p1"}, space_id="concept")

    rows = store.export_nodes(pack_id="p1", space="concept", limit=10)
    assert len(rows) == 5
    assert all(r["props"]["space"] == "concept" for r in rows)


def test_count_exported_nodes_not_capped_by_limit():
    """issue #54's actual complaint: `total` must reflect the true match
    count even when it EXCEEDS the caller's display `limit` -- not just
    "not undercounted below the real total while <= limit" (the previous
    test above). Seeds 30 matching nodes, asks export_nodes for only a
    limit=5 page, and asserts count_exported_nodes (no LIMIT) reports the
    full 30 -- something len(export_nodes(..., limit=5)) can never do
    since it is capped at 5 by construction."""
    store = _store()
    for i in range(30):
        store.upsert_node("Item", f"n{i:02d}", {"pack_id": "p1"}, space_id="concept")

    page = store.export_nodes(pack_id="p1", space="concept", limit=5)
    assert len(page) == 5  # display page still capped, as intended

    total = store.count_exported_nodes(pack_id="p1", space="concept")
    assert total == 30  # but the true count is not


def test_count_exported_nodes_query_uses_space_index_not_full_scan():
    """issue #54 audit finding [4]: adding count_exported_nodes doubles the
    number of queries ontology_list_nodes issues (one for the page, one for
    total). Measured against 250k rows / 200 packs x 3 spaces, the combined
    "(pack_id OR source OR source_id) AND space_id" predicate did a full
    `SCAN graph_nodes` (idx_nodes_pack alone can't help: SQLite won't turn a
    3-way OR across one indexed + two unindexed expressions into an index
    union) -- ~209ms per call at that scale. Adding idx_nodes_space (a
    plain column index, same idea as idx_edges_from/idx_edges_to) flips the
    plan to `SEARCH ... USING INDEX idx_nodes_space`, since space_id is
    always present in this call path and highly selective. This asserts the
    plan, not just correctness, so a future change that silently drops
    space_id from the WHERE clause (defeating the index) is caught here."""
    store = _store()
    conn = store._conn  # _SqliteGraphStoreDouble exposes the raw sqlite3 connection
    # Reuse the exact same WHERE builder count_exported_nodes calls (not a
    # hand-typed reconstruction) so this test's query can't silently drift
    # from what the implementation actually runs.
    where_sql, params = store._export_nodes_where("p1", "concept")
    sql = f"SELECT COUNT(*) FROM graph_nodes{where_sql}"
    plan = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    plan_text = " ".join(str(row) for row in plan)
    assert "SCAN graph_nodes" not in plan_text
    assert "idx_nodes_space" in plan_text


def test_search_nodes_keyword_pushed_ahead_of_any_scan_cap():
    """issue #86: HybridQuery.keyword_search used to call
    ``export_nodes(limit=_BM25_NODE_LIMIT)`` (50,000) and search only THOSE
    rows in Python -- on a much larger corpus, the other nodes were silently
    unreachable by keyword search. This is #54's limit-before-filter class
    applied to the keyword predicate instead of pack_id/space.

    Seeds 60 "noise" nodes (no keyword match) inserted first, then 5
    keyword-matching nodes inserted last -- if search_nodes truncated the
    scan to some cap before matching (the old export_nodes-based approach,
    with any cap smaller than 60), these 5 would sort past the boundary and
    never be found. search_nodes pushes the keyword predicate into the SQL
    WHERE clause instead, so it finds all 5 regardless of scan order or
    corpus size."""
    store = _store()
    for i in range(60):
        store.upsert_node("Item", f"noise{i:03d}", {"name": f"unrelated {i}", "pack_id": "p1"})
    for i in range(5):
        store.upsert_node(
            "Item", f"hit{i:02d}", {"name": f"needle-in-haystack {i}", "pack_id": "p1"}
        )

    rows = store.search_nodes("needle", pack_ids=["p1"], limit=10)

    assert len(rows) == 5
    assert all("needle" in r["props"]["name"] for r in rows)


def test_search_nodes_space_filter_pushed_ahead_of_limit():
    """spaces is pushed into the same WHERE clause as the keyword predicate
    (both ahead of LIMIT), mirroring export_nodes' space pushdown (#54)."""
    store = _store()
    store.upsert_node(
        "Item", "n-claim", {"name": "shared term", "pack_id": "p1"}, space_id="claim"
    )
    store.upsert_node(
        "Item", "n-policy", {"name": "shared term", "pack_id": "p1"}, space_id="policy"
    )

    rows = store.search_nodes("shared", pack_ids=["p1"], spaces=["claim"], limit=10)

    assert len(rows) == 1
    assert rows[0]["props"]["space"] == "claim"


def test_search_nodes_escapes_like_wildcards():
    """A literal ``%``/``_`` in the search keyword must be matched literally,
    not interpreted as a SQL LIKE wildcard -- otherwise a keyword like
    "50%" would match every row instead of only rows containing "50%"."""
    store = _store()
    store.upsert_node("Item", "n-1", {"name": "discount 50% today", "pack_id": "p1"})
    store.upsert_node("Item", "n-2", {"name": "discount fifty percent today", "pack_id": "p1"})

    rows = store.search_nodes("50%", pack_ids=["p1"], limit=10)

    assert len(rows) == 1
    assert rows[0]["props"]["name"] == "discount 50% today"


def test_search_nodes_limit_zero_returns_empty_not_unbounded():
    """issue #86 boundary check (same class as issue #120's Mongo
    ``.limit(0)`` surprise): binding ``limit`` straight into SQL ``LIMIT
    :lim`` is dialect-dependent for non-positive values -- SQLite treats a
    NEGATIVE limit as "no limit at all" (unbounded), and PostgreSQL raises
    ``LIMIT must not be negative`` for the same input. search_nodes clamps
    ``limit<=0`` to an empty result up front so both dialects agree and
    neither a full unbounded scan nor a SQL error can happen."""
    store = _store()
    for i in range(5):
        store.upsert_node("Item", f"n{i}", {"name": "matches everything", "pack_id": "p1"})

    assert store.search_nodes("matches", pack_ids=["p1"], limit=0) == []


def test_search_nodes_negative_limit_returns_empty_not_unbounded_scan():
    """The dangerous half of the above: SQLite's ``LIMIT -1`` means
    UNBOUNDED, so a negative limit reaching the raw SQL unclamped would
    silently return every matching row instead of erroring or returning
    nothing -- the same shape of surprise issue #120 flagged for Mongo's
    ``.limit(0)``. Seeds enough matching rows that "unbounded" and "empty"
    are trivially distinguishable."""
    store = _store()
    for i in range(20):
        store.upsert_node("Item", f"n{i}", {"name": "matches everything", "pack_id": "p1"})

    assert store.search_nodes("matches", pack_ids=["p1"], limit=-1) == []


def test_search_nodes_field_injection_cannot_bypass_limit_or_leak_all_rows():
    """issue #86 bot finding (SQL injection, P2 per the bot / higher per
    reviewer): unlike ``keyword`` (a bound SQL parameter), each ``fields``
    entry was interpolated directly into a JSON path expression
    (``self._dialect.json_get``) with no escaping. A crafted field like
    ``"x')) LIKE '%' OR 1=1) --"`` closes the surrounding parens early,
    ORs in an always-true predicate, and comments out everything after it
    -- including the ``LIMIT`` clause -- so every row is returned
    regardless of ``limit``. ``fields`` is now validated against
    ``KEYWORD_SEARCH_FIELDS`` before it touches any SQL, so this raises
    ``ValueError`` instead of executing attacker-controlled SQL."""
    store = _store()
    for i in range(20):
        store.upsert_node("Item", f"n{i}", {"name": f"row {i}"})

    payload = ("x')) LIKE '%' OR 1=1) --",)
    with pytest.raises(ValueError, match="fields"):
        store.search_nodes("nomatch", pack_ids=["p1"], limit=2, fields=payload)


def test_search_nodes_rejects_field_with_apostrophe():
    """A field name containing a plain apostrophe (not even a crafted
    payload -- just a legitimate-looking typo) breaks out of the quoted
    JSON path literal and previously crashed with
    ``sqlite3.OperationalError`` instead of failing predictably. The
    whitelist rejects it before it ever reaches SQL."""
    store = _store()
    store.upsert_node("Item", "n1", {"o'clock": "irrelevant"})

    with pytest.raises(ValueError, match="fields"):
        store.search_nodes("irrelevant", pack_ids=["p1"], fields=("o'clock",))


def test_search_nodes_empty_fields_returns_empty_not_a_sql_error():
    """An empty ``fields`` tuple must not reach SQL as ``WHERE ()``
    (invalid syntax) -- "search zero fields" has exactly one sane meaning
    (nothing can ever match), so it short-circuits to ``[]``."""
    store = _store()
    store.upsert_node("Item", "n1", {"name": "anything"})

    assert store.search_nodes("anything", pack_ids=["p1"], fields=()) == []


def test_upsert_nodes_batch_and_edges_batch():
    store = _store()
    n = store.upsert_nodes_batch([
        {"node_type": "Item", "node_id": "a", "properties": {"x": 1}},
        {"node_type": "Item", "node_id": "b", "properties": {"x": 2}},
    ])
    assert n == 2
    e = store.upsert_edges_batch([
        {"from_type": "Item", "from_id": "a", "relation": "r", "to_type": "Item", "to_id": "b"},
    ])
    assert e == 1
    assert store.get_node("Item", "a")["x"] == 1
    assert len(store.find_by_relations("a", ["r"], direction="out")) == 1


def test_upsert_nodes_batch_empty_returns_zero():
    store = _store()
    assert store.upsert_nodes_batch([]) == 0
    assert store.upsert_edges_batch([]) == 0


def test_upsert_nodes_batch_checks_space_same_as_upsert_node():
    """Issue #118: upsert_nodes_batch builds its params dict inline instead
    of delegating to upsert_node, so it needs the identical space rule per
    node. #1169: a different properties["space"] is refused, and the batch
    stores no node."""
    store = _store()
    batch = [{"node_type": "Item", "node_id": name, "properties": {}, "space_id": "evidence"} for name in "ab"]
    batch[1]["properties"] = {"space": "claim"}
    with pytest.raises(GraphPropertyValidationError):
        store.upsert_nodes_batch(batch)
    assert store._conn.execute("SELECT COUNT(*) FROM graph_nodes").fetchone() == (0,)

    batch[1]["properties"] = {"space": "evidence"}
    store.upsert_nodes_batch(batch)
    for row in store._conn.execute("SELECT space_id, properties FROM graph_nodes").fetchall():
        assert row[0] == "evidence" and '"space": "evidence"' in row[1]


# ---------------------------------------------------------------------------
# Issue #118: space_id (column) vs properties["space"] (JSON) divergence
# ---------------------------------------------------------------------------


def test_upsert_node_normalizes_space_id_column_to_match_props_space():
    """Direct invariant check (belt-and-suspenders alongside the
    find_neighbors/export_nodes starvation regression tests): after
    upsert_node, the space_id COLUMN must equal the effective
    properties["space"] value -- the two can no longer diverge."""
    store = _store()
    store.upsert_node("Item", "a", {}, space_id="evidence")
    row = store._conn.execute(
        "SELECT space_id, properties FROM graph_nodes WHERE node_id='a'"
    ).fetchone()
    assert row[0] == "evidence"
    assert '"space": "evidence"' in row[1]


def test_export_nodes_space_mismatch_reports_the_requested_space_not_the_stale_json():
    """Issue #118: export_nodes has no Python post-filter of its own (unlike
    ontology_list_nodes -- see test_mcp_dispatch_extended.py's
    test_space_mismatch_no_longer_desyncs_total_from_nodes for that end-to-
    end reproduction of the `total: N, nodes: []` symptom); its own
    correctness invariant is narrower but just as real: every row a
    space=X query returns must be LABELED space==X, and count_exported_nodes
    (SQL-only) must agree with len(export_nodes(..., a limit large enough
    to not truncate)). Pre-fix, a row selected by the column filter
    (space_id="target") could still be merged (via _merge_space, which
    reads whatever properties["space"] literally says) into a report
    claiming a DIFFERENT space entirely -- so a caller asking for
    space="target" got back rows self-labeled as "other". #1169: such a row
    is refused now, so no row can carry another label.
    """
    store = _store()
    for i in range(3):
        with pytest.raises(GraphPropertyValidationError):
            store.upsert_node("Item", f"mis{i}", {"pack_id": "p1", "space": "other"}, space_id="target")
        store.upsert_node("Item", f"mis{i}", {"pack_id": "p1", "space": "target"}, space_id="target")
    store.upsert_node("Item", "real", {"pack_id": "p1"}, space_id="target")

    total = store.count_exported_nodes(pack_id="p1", space="target")
    page = store.export_nodes(pack_id="p1", space="target", limit=10)

    assert total == len(page) == 4
    assert all(r["props"]["space"] == "target" for r in page)


# ---------------------------------------------------------------------------
# graph_schema_state / iter_graph_node_identities / get_node_identity_by_id (#404)
# ---------------------------------------------------------------------------


def test_graph_schema_state_matches_schema_kind():
    store = _store()
    assert store.graph_schema_state() == store._schema_kind()
    store._schema_state = "target"
    assert store.graph_schema_state() == "target"


def test_graph_schema_state_raises_when_unavailable():
    store = _store()
    store._available = False
    with pytest.raises(RuntimeError):
        store.graph_schema_state()


def test_iter_graph_node_identities_returns_empty_for_fresh_schema():
    # "unconfigured" maps to schema_kind "fresh" -- the short-circuit must
    # fire before any SELECT against graph_nodes runs (the table exists in
    # this double, but a real fresh store may not have it yet).
    store = _store()
    store.upsert_node("Person", "p1", {})
    store._schema_state = "unconfigured"
    assert list(store.iter_graph_node_identities()) == []


def test_iter_graph_node_identities_batch_size_non_positive_returns_empty():
    store = _store()
    store.upsert_node("Person", "p1", {})
    assert list(store.iter_graph_node_identities(batch_size=0)) == []
    assert list(store.iter_graph_node_identities(batch_size=-1)) == []


def test_iter_graph_node_identities_pages_via_multiple_fetch_calls():
    # Correctness alone (the boundary test below) can't distinguish paged
    # fetches from one unbounded fetchall that happens to return the right
    # rows -- count the underlying _fetch_all calls directly to prove this
    # is actually keyset pagination, not a single full-table read.
    store = _store()
    for i in range(5):
        store.upsert_node("Person", f"n{i}", {})

    calls: list[Any] = []
    original = store._fetch_all

    def counting_fetch_all(sql: str, params: dict[str, Any]) -> list[tuple]:
        calls.append(params.get("batch"))
        return original(sql, params)

    store._fetch_all = counting_fetch_all  # type: ignore[method-assign]

    list(store.iter_graph_node_identities(batch_size=2))

    # 5 rows at batch_size=2: pages of 2, 2, 1, then an empty terminating
    # fetch -- 4 calls. A single unbounded fetch would show only 2 (one
    # full read, one empty confirmation).
    assert len(calls) >= 3


def test_iter_graph_node_identities_streams_across_batch_boundaries():
    store = _store()
    ids = [f"n{i:02d}" for i in range(7)]
    for node_id in ids:
        store.upsert_node("Person", node_id, {"name": node_id})

    # batch_size smaller than the row count forces at least three pages.
    streamed = list(store.iter_graph_node_identities(batch_size=2))

    assert sorted(row.key.node_id for row in streamed) == sorted(ids)
    assert len(streamed) == len(ids)
    # Parity with a full scan: same key set, same normalized properties.
    full = store.inspect_graph_identity()
    assert {row.key for row in streamed} == {row.key for row in full.nodes}


def test_iter_graph_node_identities_does_not_drop_empty_string_node_id():
    # node_id="" is not blocked by the schema; the None-sentinel pagination
    # design must not silently skip it as an empty-string sentinel would
    # (#404 design-verification round 1 finding).
    store = _store()
    store._conn.execute(
        "INSERT INTO graph_nodes (node_type, node_id, space_id, properties) VALUES (?, ?, ?, ?)",
        ("Person", "", "space-a", "{}"),
    )
    store.upsert_node("Person", "p1", {})
    store._conn.commit()

    node_ids = {row.key.node_id for row in store.iter_graph_node_identities(batch_size=1)}

    assert node_ids == {"", "p1"}


def test_get_node_identity_by_id_missing_returns_none():
    store = _store()
    assert store.get_node_identity_by_id("nope") is None


def _corrupt_node_properties(store, node_id: str, raw: str = "[1, 2, 3]") -> None:
    """Directly writes a corrupted ``properties`` value for ``node_id``,
    bypassing ``upsert_node``'s validation (the only way to reach the
    corrupted-row paths this file's #402 tests exercise). The default is a
    JSON ARRAY, not truly malformed text: SQLite's own ``json_extract``
    raises ``OperationalError: malformed JSON`` for syntactically-broken
    text (e.g. ``"not json"``), so that shape can never reach the BFS SQL
    pushdown path at all -- it fails before Python ever sees the row. A JSON
    array is syntactically valid (``json_extract('[1,2,3]', '$.pack_id')``
    resolves to NULL, same as "key absent"), so SQL happily treats it as
    "no pack_id" while ``decode_properties``/``parse_properties_object``
    still correctly reject it (top-level value is not an object) -- this is
    exactly the shape the BFS leak (§10 item 6) is about. ``idx_nodes_pack``
    is an expression index over ``json_extract(properties, ...)`` -- SQLite
    recomputes it on every UPDATE and refuses non-JSON text outright, so it
    must be dropped first (same trick ``test_get_node_identity_by_id_reports
    _property_error_unlike_get_node`` already uses)."""
    store._conn.execute("DROP INDEX IF EXISTS idx_nodes_pack")
    store._conn.execute(
        "UPDATE graph_nodes SET properties = :raw WHERE node_id = :id", {"raw": raw, "id": node_id}
    )
    store._conn.commit()


def _corrupt_edge_properties(store, from_id: str, to_id: str, raw: str = "[1, 2, 3]") -> None:
    """Edge counterpart of ``_corrupt_node_properties`` (see its docstring
    for why the default is a JSON array, not malformed text). The issue #822
    expression index ``idx_edges_pack`` refuses malformed text, so drop it."""
    store._conn.execute("DROP INDEX IF EXISTS idx_edges_pack")
    store._conn.execute(
        "UPDATE graph_edges SET properties = :raw WHERE from_id = :fid AND to_id = :tid",
        {"raw": raw, "fid": from_id, "tid": to_id},
    )
    store._conn.commit()


# ---------------------------------------------------------------------------
# Cluster B BFS corruption leak (#402, lead's critical correction, §10 item 6)
#
# Mechanism (see design.md §4.2): a corrupted node's `properties` column
# decodes to `{}`. Pre-fix, `_batch_node_props` merged that `{}` with the
# node's own (independently valid) `space_id` COLUMN via `_merge_space`,
# producing a truthy `{"space": ...}` dict that survived `_expand`'s
# `if not other_props: continue` skip. `_node_passes` then saw no `pack_id`
# key and returned `include_unpackaged` -- i.e. corruption disguised itself
# as "unpackaged" and leaked through whenever `include_unpackaged=True`.
# The analogous edge-side leak: a corrupted edge's properties also decode to
# `{}`, which has no `pack_id` key, so `_edge_passes` falls through to
# `src_passes and dst_passes` -- exposing the edge whenever both endpoints
# already pass, with no `include_unpackaged`-style opt-out.
#
# 6a/6c were run against the pre-#402-fix `_sql_graph_base.py` (git show
# 6e1fd76:opencrab/stores/_sql_graph_base.py, the commit immediately
# preceding this fix) to confirm RED before the fix restored them to GREEN;
# see the PR description for the exact commands and captured output.
# ---------------------------------------------------------------------------


def test_find_neighbors_corrupted_node_excluded_when_include_unpackaged_true():
    """6a: RED pre-fix (the corrupted node WAS reachable here whenever its
    space_id column was set -- see mechanism note above) -> GREEN post-fix
    (always excluded)."""
    store = _store()
    store.upsert_node("Hub", "hub", {"pack_id": "p1"})
    store.upsert_node("Item", "corrupt", {}, space_id="s1")
    store.upsert_edge("Hub", "hub", "touches", "Item", "corrupt")
    _corrupt_node_properties(store, "corrupt")

    res = store.find_neighbors("hub", direction="out", pack_ids=["p1"], include_unpackaged=True)
    # `to_id` (not `properties["id"]`) is the detector: the corrupted node's
    # leaked entry has properties `{"space": "s1"}` with NO "id" key at all
    # (the corruption wiped out the id `upsert_node` normally stamps), so a
    # `properties.get("id")`-based check would silently pass either way --
    # `to_id` comes from the edge key, independent of
    # whatever the (possibly corrupted) properties decoded to.
    to_ids = {r["to_id"] for r in res}
    assert "corrupt" not in to_ids


def test_find_neighbors_corrupted_node_excluded_when_include_unpackaged_false():
    """6b control: include_unpackaged=False already excluded the corrupted
    node before this fix (no include_unpackaged escape hatch to leak
    through) and still does after -- unchanged behavior, no RED needed."""
    store = _store()
    store.upsert_node("Hub", "hub", {"pack_id": "p1"})
    store.upsert_node("Item", "corrupt", {}, space_id="s1")
    store.upsert_edge("Hub", "hub", "touches", "Item", "corrupt")
    _corrupt_node_properties(store, "corrupt")

    res = store.find_neighbors("hub", direction="out", pack_ids=["p1"], include_unpackaged=False)
    to_ids = {r["to_id"] for r in res}
    assert "corrupt" not in to_ids


def test_find_neighbors_corrupted_edge_always_excluded():
    """6c: RED pre-fix (a corrupted edge whose both endpoints already pass
    the pack filter WAS exposed -- _edge_passes saw no pack_id key on the
    decoded-to-{} edge and fell through to `src_passes and dst_passes`) ->
    GREEN post-fix (unconditionally excluded; no control group exists for
    this path, there is no include_unpackaged-style switch for edges)."""
    store = _store()
    store.upsert_node("Hub", "hub", {"pack_id": "p1"})
    store.upsert_node("Item", "leaf", {"pack_id": "p1"})
    store.upsert_edge("Hub", "hub", "touches", "Item", "leaf", {})
    _corrupt_edge_properties(store, "hub", "leaf")

    res = store.find_neighbors("hub", direction="out", pack_ids=["p1"], include_unpackaged=False)
    to_ids = {r["to_id"] for r in res}
    assert "leaf" not in to_ids


def test_find_neighbors_normal_node_and_edge_unaffected_control():
    """6d control: a normal, uncorrupted node/edge pair -- one packed, one
    unpackaged -- must surface in BFS results exactly the same whether or
    not the #402 fix is present, since decode_properties(valid_dict) is a
    passthrough with corrupted=False."""
    store = _store()
    store.upsert_node("Hub", "hub", {"pack_id": "p1"})
    store.upsert_node("Item", "packed", {"pack_id": "p1"})
    store.upsert_node("Item", "unpackaged", {})
    store.upsert_edge("Hub", "hub", "touches", "Item", "packed")
    store.upsert_edge("Hub", "hub", "touches", "Item", "unpackaged")

    res = store.find_neighbors("hub", direction="out", pack_ids=["p1"], include_unpackaged=True)
    ids = {r["properties"]["id"] for r in res}
    assert ids == {"packed", "unpackaged"}


def test_get_node_identity_by_id_matches_normal_row_shape():
    store = _store()
    store.upsert_node("Person", "p1", {"name": "Alice", "pack_id": "pack-x"}, space_id="space-a")

    row = store.get_node_identity_by_id("p1")

    assert row.key.node_type == "Person"
    assert row.key.node_id == "p1"
    assert row.space_id == "space-a"
    assert row.pack_id == "pack-x"
    assert row.property_error is None
    assert dict(row.normalized_properties) == {"name": "Alice"}


def test_get_node_identity_by_id_reports_property_error_unlike_get_node():
    # get_node_identity_by_id() reuses _node_inventory_row(), the same decode
    # path diagnose() relies on to reject a node as healable.
    store = _store()
    store.upsert_node("Person", "p1", {"name": "Alice"})
    # idx_nodes_pack is a json_extract() expression index: SQLite recomputes
    # it on every UPDATE to properties and refuses non-JSON text outright,
    # so the index must be dropped first to reach the malformed-data path
    # decode_raw_properties()/get_node_identity_by_id() exist to handle.
    store._conn.execute("DROP INDEX idx_nodes_pack")
    store._conn.execute(
        "UPDATE graph_nodes SET properties = 'not json' WHERE node_id = :id", {"id": "p1"}
    )
    store._conn.commit()

    row = store.get_node_identity_by_id("p1")
    assert row.property_error == "malformed_json"

    # Contrast (#402): the single-identity accessor now fails loud instead of
    # silently coercing to {} -- while the bulk/export-style accessor keeps
    # returning the row, only marked with property_decode_error.
    with pytest.raises(GraphPropertyCorruptionError):
        store.get_node("Person", "p1")
    node = store.get_node_by_id("p1")
    assert node["node_type"] == "Person"
    assert node["property_decode_error"] is True


# ---------------------------------------------------------------------------
# #402 alternative-review findings 1-4 (PR #420): design-verification rounds
# 1-3 plus lead arbitration (see design.md) landed on the following fixes.
# Findings 2-4 are proven against pre-fix code in the PR description's RED
# capture; finding 1's individual funnel tests below are the RED/GREEN
# evidence themselves (each raised nothing pre-fix, GraphPropertyValidation
# Error post-fix).
# ---------------------------------------------------------------------------


# --- finding 1: a fresh write must never define the property_decode_error
# marker key (a synthetic flag only a bulk/multi-row read path ever
# synthesizes for an already-corrupted row -- see decode_properties /
# get_nodes_by_id -- never a value a normal write stores). A write that let a
# caller set it would collide with that marker on the next bulk read.
#
# Scope note: the migration write paths (explicit-merge apply, migration-plan
# apply in update_node/update_nodes_batch's incident-edge handling and the
# dedicated migration-apply bodies) share the exact same
# normalize_node_properties()/normalize_edge_properties() guard exercised by
# the funnels below. They get no separate fixtures here: this file has no
# pre-existing migration-path test infrastructure to extend (that lives in
# tests/test_issue80_sql_graph.py, tests/test_issue80_migration.py, and
# tests/test_migrate_graph_identity_cli.py), and a second fixture would only
# re-exercise the identical shared branch at disproportionate setup cost.


def test_upsert_node_rejects_property_decode_error_marker():
    store = _store()
    with pytest.raises(GraphPropertyValidationError):
        store.upsert_node("Person", "p1", {"property_decode_error": True})


def test_update_node_rejects_property_decode_error_marker():
    store = _store()
    receipt = store.upsert_node("Person", "p1", {}, return_receipt=True)
    with pytest.raises(GraphPropertyValidationError):
        store.update_node("p1", receipt.digest, "Person", {"property_decode_error": True})


def test_upsert_nodes_batch_rejects_property_decode_error_marker():
    store = _store()
    with pytest.raises(GraphPropertyValidationError):
        store.upsert_nodes_batch([
            {"node_type": "Item", "node_id": "a", "properties": {"property_decode_error": True}},
        ])


def test_update_nodes_batch_rejects_property_decode_error_marker():
    store = _store()
    receipt = store.upsert_node("Item", "a", {}, return_receipt=True)
    with pytest.raises(GraphPropertyValidationError):
        store.update_nodes_batch([
            {
                "node_id": "a", "expected_current_digest": receipt.digest,
                "new_type": "Item", "new_properties": {"property_decode_error": True},
            },
        ])


def test_upsert_edge_rejects_property_decode_error_marker():
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    with pytest.raises(GraphPropertyValidationError):
        store.upsert_edge("Person", "a", "knows", "Person", "b", {"property_decode_error": True})


def test_update_edge_rejects_property_decode_error_marker():
    store = _store()
    store.upsert_node("Person", "a", {"pack_id": "p1"})
    store.upsert_node("Person", "b", {"pack_id": "p1"})
    receipt = store.upsert_edge(
        "Person", "a", "knows", "Person", "b", {"pack_id": "p1"}, return_receipt=True
    )
    with pytest.raises(GraphPropertyValidationError):
        store.update_edge(
            "Person", "a", "knows", "Person", "b",
            {"pack_id": "p1", "property_decode_error": True},
            expected_current_digest=receipt.digest, owner_pack_id="p1",
        )


def test_upsert_edges_batch_rejects_property_decode_error_marker():
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    with pytest.raises(GraphPropertyValidationError):
        store.upsert_edges_batch([
            {
                "from_type": "Person", "from_id": "a", "relation": "knows",
                "to_type": "Person", "to_id": "b",
                "properties": {"property_decode_error": True},
            },
        ])


def test_update_edges_batch_rejects_property_decode_error_marker():
    store = _store()
    store.upsert_node("Person", "a", {"pack_id": "p1"})
    store.upsert_node("Person", "b", {"pack_id": "p1"})
    receipt = store.upsert_edge(
        "Person", "a", "knows", "Person", "b", {"pack_id": "p1"}, return_receipt=True
    )
    with pytest.raises(GraphPropertyValidationError):
        store.update_edges_batch([
            {
                "from_type": "Person", "from_id": "a", "relation": "knows",
                "to_type": "Person", "to_id": "b",
                "properties": {"pack_id": "p1", "property_decode_error": True},
                "expected_current_digest": receipt.digest, "owner_pack_id": "p1",
            },
        ])


def test_get_edge_read_path_unaffected_by_marker_guard():
    """#402 finding 1, arbitration condition 2 (known limitation): a row that
    stored this key as a plain property before this fix shipped -- written
    here by direct SQL since no write path can produce it anymore -- must
    still be readable exactly as before. get_edge()'s own re-validation call
    to normalize_edge_properties() stays at the default
    reject_reserved_marker=False, so it is provably unaffected by the new
    opt-in check added only to the genuine write call sites above."""
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    store.upsert_edge("Person", "a", "knows", "Person", "b", {"pack_id": "p1"})
    store._conn.execute(
        "UPDATE graph_edges SET properties = :raw WHERE from_id='a' AND to_id='b'",
        {"raw": '{"pack_id": "p1", "property_decode_error": true}'},
    )
    store._conn.commit()

    props = store.get_edge("Person", "a", "knows", "Person", "b")
    assert props["property_decode_error"] is True


def test_backfill_pack_provenance_preserves_marker_key_documented_limitation():
    """#402 arbitration ruling (design-verification round 3 -> lead decision,
    option 2): backfill_pack_provenance() re-persists a node/edge's EXISTING
    properties unchanged except for ownership (pack_id/pack) -- its node
    branch never calls prepare_node()/normalize_node_properties(), and its
    edge branch rebuilds the persisted after_props from a plain
    dict(raw_current) copy rather than the normalized `current` value, so
    neither branch passes through the finding-1 guard. This is an accepted,
    documented exception, not a new collision vector: it takes no fresh
    `properties` payload from its caller, only an ownership assignment. A
    marker key already present on a row -- written here by direct SQL to
    stand in for a pre-fix row -- therefore survives a backfill call
    unchanged instead of being stripped or rejected; recovery of such a row
    stays manual and out of this fix's scope (see issue #416)."""
    import hashlib

    store = _store()
    store.upsert_node("Person", "p1", {})
    store._conn.execute(
        "UPDATE graph_nodes SET properties = :raw WHERE node_id='p1'",
        {"raw": '{"id": "p1", "property_decode_error": true}'},
    )
    store._conn.commit()
    target = store.graph_fingerprint()
    current_digest = store.get_node_digest("p1", node_type="Person")
    record = {
        "kind": "node", "target_fingerprint": target,
        "expected_current_digest": current_digest, "proposed_pack_id": "pack-x",
        "node_id": "p1", "node_type": "Person", "reason": "inferred",
        "dry_run_evidence_digest": hashlib.sha256(b"evidence").hexdigest(),
        "allowed_properties_delta": {"set": {"pack_id": "pack-x"}, "remove": []},
    }
    store.backfill_pack_provenance([record])

    row = store._conn.execute("SELECT properties FROM graph_nodes WHERE node_id='p1'").fetchone()
    assert '"property_decode_error": true' in row[0]
    assert '"pack_id": "pack-x"' in row[0]


# --- finding 2: delete_node() previously selected only node_type before
# deleting -- neither the node's own properties nor any incident edge's
# properties were ever inspected, so a corrupted row (or an edge alongside
# it) could be silently destroyed with no verification at all.


def test_delete_node_raises_on_corrupted_node_properties():
    store = _store()
    store.upsert_node("Person", "p1", {})
    _corrupt_node_properties(store, "p1")

    with pytest.raises(GraphPropertyCorruptionError):
        store.delete_node("Person", "p1")
    assert store._conn.execute("SELECT 1 FROM graph_nodes WHERE node_id='p1'").fetchone() is not None


def test_delete_node_raises_on_corrupted_incident_edge_properties():
    store = _store()
    store.upsert_node("Person", "a", {})
    store.upsert_node("Person", "b", {})
    store.upsert_edge("Person", "a", "knows", "Person", "b")
    _corrupt_edge_properties(store, "a", "b")

    with pytest.raises(GraphPropertyCorruptionError):
        store.delete_node("Person", "a")
    assert store._conn.execute("SELECT 1 FROM graph_nodes WHERE node_id='a'").fetchone() is not None
    assert store._conn.execute("SELECT 1 FROM graph_edges WHERE from_id='a'").fetchone() is not None


# --- finding 3: find_path() never selected/decoded the start node's, an
# intermediate node's, or an edge's properties at all -- a corrupted start
# node was invisible to it, a corrupted intermediate node was substituted
# with a bare {"id": nid} placeholder and the search kept going through it,
# and a corrupted edge was traversed exactly like a normal one.


def test_find_path_corrupted_start_node_returns_empty():
    store = _store()
    _make_chain(store, 2)
    _corrupt_node_properties(store, "n0")
    assert store.find_path("n0", "n2", max_depth=4) == []


def test_find_path_skips_corrupted_intermediate_node():
    store = _store()
    _make_chain(store, 3)  # n0 -> n1 -> n2 -> n3, single path through n1
    _corrupt_node_properties(store, "n1")
    assert store.find_path("n0", "n3", max_depth=4) == []


def test_find_path_skips_corrupted_edge():
    store = _store()
    _make_chain(store, 2)  # n0 -> n1 -> n2
    _corrupt_edge_properties(store, "n0", "n1")
    assert store.find_path("n0", "n2", max_depth=4) == []


# --- finding 4: _expand()'s corrupted-edge check used to live INSIDE the
# `if pack_set is not None:` branch, so the default
# find_neighbors(..., pack_ids=None) call path returned a corrupted edge as
# if it were a normal relationship. test_find_neighbors_corrupted_edge_
# always_excluded (6c, above) only exercises the pack_ids=["p1"] path, which
# this specific bug did NOT affect.


def test_find_neighbors_corrupted_edge_excluded_on_default_pack_ids_none_path():
    store = _store()
    store.upsert_node("Hub", "hub", {})
    store.upsert_node("Item", "leaf", {})
    store.upsert_edge("Hub", "hub", "touches", "Item", "leaf", {})
    _corrupt_edge_properties(store, "hub", "leaf")

    res = store.find_neighbors("hub", direction="out")  # pack_ids=None default
    to_ids = {r["to_id"] for r in res}
    assert "leaf" not in to_ids


# --- post-PR#420-dual-verification gap: find_neighbors() only checked the
# BFS anchor node's own properties for corruption when a pack_ids or spaces
# filter was active (see the `if pack_set is not None or space_set is not
# None:` guard around the _fetch_node_props_by_id() call). The unfiltered,
# default-args call path -- pack_ids=None, spaces=None -- never looked at
# the anchor's own row at all, so a corrupted anchor's neighbours were
# returned as if the anchor were healthy. Reproduced by execution (codex,
# read-only) against pre-fix code before this test was written.


def test_find_neighbors_corrupted_anchor_returns_empty_on_default_unfiltered_path():
    store = _store()
    store.upsert_node("Hub", "hub", {})
    store.upsert_node("Item", "leaf", {})
    store.upsert_edge("Hub", "hub", "touches", "Item", "leaf", {})
    _corrupt_node_properties(store, "hub")

    res = store.find_neighbors("hub", direction="out")  # pack_ids=None, spaces=None
    assert res == []


def test_find_neighbors_unfiltered_limit_zero_skips_anchor_corruption_query(monkeypatch):
    """Control for the fix's own regression concern: the pre-existing
    "limit<=0 -> [] with zero queries" behavior for the unfiltered path
    (see _graph_protocol.py's find_neighbors docstring, issue #347) must
    survive this fix unchanged. The new anchor-corruption check must not
    fire an avoidable query when the BFS loop would return [] regardless.
    Asserted directly by spying on _fetch_node_props_by_id, not just by
    checking the return value, since a naive always-check fix would also
    return [] here and pass a return-value-only assertion."""
    store = _store()
    store.upsert_node("Hub", "hub", {})
    calls: list[str] = []
    original = store._fetch_node_props_by_id

    def _spy(node_id):
        calls.append(node_id)
        return original(node_id)

    monkeypatch.setattr(store, "_fetch_node_props_by_id", _spy)

    assert store.find_neighbors("hub", direction="out", limit=0) == []
    assert calls == []


def test_find_neighbors_unfiltered_depth_zero_skips_anchor_corruption_query(monkeypatch):
    """Same zero-query contract for depth<=0: the BFS loop already
    short-circuits to [] via `expandable = [nid for nid, d in level if d <
    depth]`, so the new anchor-corruption check should not add an avoidable
    query in this case either (round-4 design-review refinement)."""
    store = _store()
    store.upsert_node("Hub", "hub", {})
    calls: list[str] = []
    original = store._fetch_node_props_by_id

    def _spy(node_id):
        calls.append(node_id)
        return original(node_id)

    monkeypatch.setattr(store, "_fetch_node_props_by_id", _spy)

    assert store.find_neighbors("hub", direction="out", depth=0) == []
    assert calls == []


def test_find_neighbors_corrupted_anchor_with_filter_still_returns_empty_control():
    """Control: the already-existing, already-verified filtered-path anchor
    check (pack_ids or spaces set) must be unaffected by this fix."""
    store = _store()
    store.upsert_node("Hub", "hub", {"pack_id": "p1"})
    store.upsert_node("Item", "leaf", {"pack_id": "p1"})
    store.upsert_edge("Hub", "hub", "touches", "Item", "leaf", {"pack_id": "p1"})
    _corrupt_node_properties(store, "hub")

    res = store.find_neighbors("hub", direction="out", pack_ids=["p1"])
    assert res == []


# ---------------------------------------------------------------------------
# issue #415: `_is_malformed_json_error` exact-match, `count_malformed_
# properties()`, and the `_scoped_node_where(safe=)` / `_fetch_*_json_safe`
# retry mechanism across its 7 consumers.
# ---------------------------------------------------------------------------


def test_is_malformed_json_error_matches_real_malformed_json():
    store = _store()
    store._conn.execute("CREATE TABLE _probe (properties TEXT)")
    store._conn.execute("INSERT INTO _probe VALUES ('not valid json {')")
    store._conn.commit()
    try:
        store._conn.execute("SELECT json_extract(properties, '$.k') FROM _probe").fetchall()
        pytest.fail("expected malformed JSON to raise")
    except sqlite3.OperationalError as exc:
        assert store._is_malformed_json_error(exc) is True


def test_is_malformed_json_error_does_not_match_unrelated_operational_error():
    """Regression guard (rev.3): a coincidentally-similar OperationalError
    (e.g. a bad column reference) must NOT be treated as malformed JSON --
    exact string match only, never a substring/keyword check. This is the
    exact shape codex round 2 used to demonstrate a substring check would
    misfire."""
    store = _store()
    try:
        store._conn.execute("SELECT malformed json FROM graph_nodes").fetchall()
        pytest.fail("expected 'no such column' to raise")
    except sqlite3.OperationalError as exc:
        assert "malformed json" not in str(exc) or "no such column" in str(exc)
        assert store._is_malformed_json_error(exc) is False


def test_count_malformed_properties_zero_on_clean_store():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "rel", "Item", "a", {"pack_id": "p1"})
    counts = store.count_malformed_properties()
    assert counts == {"graph_nodes": 0, "graph_edges": 0}


def test_count_malformed_properties_counts_exactly_the_corrupted_rows():
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p1"})
    store.upsert_node("Item", "c", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "rel", "Item", "b", {"pack_id": "p1"})
    _corrupt_node_properties(store, "a", raw="not valid json {")
    _corrupt_node_properties(store, "b", raw="also not json [")
    _corrupt_edge_properties(store, "a", "b", raw="{broken")

    counts = store.count_malformed_properties()
    assert counts == {"graph_nodes": 2, "graph_edges": 1}


def test_count_malformed_properties_json5_style_row_not_counted_when_simulated_on(monkeypatch):
    """JSON5 대조군(리드 재정 — 함수별 행동 시험 요구): `count_malformed_properties`
    가 JSON5 지원 시뮬레이션 하에서 트레일링 콤마 행을 손상으로 세지 않고,
    진짜 손상 행은 여전히 세는지 이 함수 자체의 실행으로 직접 확인한다."""
    from opencrab.stores._sql_dialect import sqlite_json5_valid_supported

    if not sqlite_json5_valid_supported():
        pytest.skip("this SQLite build has no JSON5 support to simulate positively")

    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1"})
    store.upsert_node("Item", "json5", {"pack_id": "p1"})
    store.upsert_node("Item", "bad", {"pack_id": "p1"})
    _corrupt_node_properties(store, "json5", raw='{"pack_id": "p1",}')  # trailing comma
    _corrupt_node_properties(store, "bad", raw="not valid json {")

    import opencrab.stores._sql_dialect as dialect_mod
    monkeypatch.setattr(dialect_mod, "_JSON5_VALID_SUPPORTED", True)
    counts = store.count_malformed_properties()
    assert counts["graph_nodes"] == 1, (
        "JSON5 행은 손상으로 세면 안 되고, 진짜 손상 행 1개만 세어져야 한다"
        f" -- got {counts}")


def test_count_malformed_properties_json5_style_row_is_a_known_limitation_when_simulated_off(
        monkeypatch):
    """알려진 한계 대조군(`count_malformed_properties` 쪽): 1-인자 엄격
    폴백에서는 JSON5 행도 진짜 손상과 구분되지 않고 세어진다."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1"})
    store.upsert_node("Item", "json5", {"pack_id": "p1"})
    _corrupt_node_properties(store, "json5", raw='{"pack_id": "p1",}')  # trailing comma

    import opencrab.stores._sql_dialect as dialect_mod
    monkeypatch.setattr(dialect_mod, "_JSON5_VALID_SUPPORTED", False)
    counts = store.count_malformed_properties()
    assert counts["graph_nodes"] == 1, (
        "알려진 한계: 폴백에서는 JSON5 행도 손상으로 세어져야 한다"
        f" -- got {counts}")


def _corrupt_node_properties_malformed(store, node_id: str) -> None:
    """issue #415 variant of ``_corrupt_node_properties`` using genuinely
    malformed (syntactically broken) JSON text, not a well-formed-but-wrong-
    shape JSON array -- the exact row shape that used to crash the ENTIRE
    query for every ``*_scoped``/``search_nodes`` consumer before the
    ``safe=``/retry mechanism existed."""
    _corrupt_node_properties(store, node_id, raw="not valid json {")


def _assert_unguarded_where_raises_malformed_json(
    store, col: str = "properties", pack_ids: list[str] | None = None
) -> None:
    """Proves the unguarded fast path (``safe=False``, byte-identical to
    pre-#415 behavior) really does raise ``OperationalError: malformed
    JSON`` against this store's seeded data -- so each GREEN assertion
    below is provably the fix for a fixture that actually exercises the
    bug, not one that happens to dodge it via query-plan shortcuts."""
    where_sql, transform = store._scoped_node_where(col, "sc_packs", safe=False)
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        store._conn.execute(
            f"SELECT node_id FROM graph_nodes WHERE {where_sql}",
            {"sc_packs": transform(pack_ids or ["p1"])},
        ).fetchall()


def _assert_exactly_one_retry_warning(caplog) -> None:
    warnings = [
        r for r in caplog.records if "retrying once via json_get_safe" in r.message
    ]
    assert len(warnings) == 1, f"expected exactly one retry warning, got {len(warnings)}"


def test_export_nodes_scoped_survives_one_malformed_row_via_retry(caplog):
    """issue #415 RED/GREEN for ``export_nodes_scoped``: a full pack-scoped
    table scan touches every node row, including a malformed one -- GREEN
    excludes that row (its pack_id can't be resolved) and returns the
    well-formed one, with exactly one retry warning logged."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1", "id": "good"})
    store.upsert_node("Item", "bad", {"pack_id": "p1", "id": "bad"})
    _corrupt_node_properties_malformed(store, "bad")

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        rows = store.export_nodes_scoped(["p1"], 20)  # must not raise
    ids = {r["props"]["id"] for r in rows}
    assert ids == {"good"}
    _assert_exactly_one_retry_warning(caplog)


def test_count_exported_nodes_scoped_survives_one_malformed_row_via_retry(caplog):
    """issue #415 RED/GREEN for ``count_exported_nodes_scoped``: same full
    table scan as export_nodes_scoped, COUNT(*) form."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1"})
    store.upsert_node("Item", "bad", {"pack_id": "p1"})
    _corrupt_node_properties_malformed(store, "bad")

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        count = store.count_exported_nodes_scoped(["p1"])  # must not raise
    assert count == 1
    _assert_exactly_one_retry_warning(caplog)


def test_search_nodes_survives_one_malformed_row_via_retry(caplog):
    """issue #415 RED/GREEN for ``search_nodes``: the keyword predicate and
    the pack-scope predicate share one WHERE clause over the whole table,
    so a malformed row anywhere still used to kill the entire search."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1", "name": "alice"})
    store.upsert_node("Item", "bad", {"pack_id": "p1", "name": "alice"})
    _corrupt_node_properties_malformed(store, "bad")

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        rows = store.search_nodes("alice", pack_ids=["p1"])  # must not raise
    assert len(rows) == 1
    assert rows[0]["props"]["name"] == "alice"
    _assert_exactly_one_retry_warning(caplog)


def _seed_edge_fixture_with_one_malformed_endpoint(store) -> None:
    """Shared fixture for the three edge-JOIN consumers below: two clean
    nodes joined by a clean edge (must survive), plus a third node whose
    properties are malformed and which is itself an edge endpoint (so the
    JOIN actually evaluates the scope predicate against it, unlike a
    malformed node that is never an edge endpoint)."""
    store.upsert_node("Item", "good1", {"pack_id": "p1", "id": "good1"})
    store.upsert_node("Item", "good2", {"pack_id": "p1", "id": "good2"})
    store.upsert_node("Item", "bad", {"pack_id": "p1", "id": "bad"})
    store.upsert_edge("Item", "good1", "rel", "Item", "good2", {"pack_id": "p1"})
    store.upsert_edge("Item", "good1", "rel", "Item", "bad", {"pack_id": "p1"})
    _corrupt_node_properties_malformed(store, "bad")


def test_export_edges_scoped_survives_one_malformed_endpoint_via_retry(caplog):
    """issue #415 RED/GREEN for ``export_edges_scoped``: the edge whose
    endpoint is malformed is correctly excluded (its endpoint's pack_id
    can't be resolved, so the AND-scope predicate can't pass) -- that is
    the pre-existing "unresolved pack_id -> excluded" contract, not a
    regression. The OTHER edge, between two clean nodes, must still
    survive, proving the retry reaches a real result rather than just
    swallowing everything."""
    store = _store()
    _seed_edge_fixture_with_one_malformed_endpoint(store)

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        rows = store.export_edges_scoped(["p1"], 20)  # must not raise
    assert len(rows) == 1
    assert rows[0]["source_props"]["id"] == "good1"
    assert rows[0]["target_props"]["id"] == "good2"
    _assert_exactly_one_retry_warning(caplog)


def test_count_exported_edges_scoped_survives_one_malformed_endpoint_via_retry(caplog):
    """issue #415 RED/GREEN for ``count_exported_edges_scoped``: same
    endpoint-scope predicate as export_edges_scoped, COUNT(*) form -- only
    the clean good1->good2 edge is counted."""
    store = _store()
    _seed_edge_fixture_with_one_malformed_endpoint(store)

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        count = store.count_exported_edges_scoped(["p1"])  # must not raise
    assert count == 1
    _assert_exactly_one_retry_warning(caplog)


def test_find_by_relations_scoped_survives_one_malformed_endpoint_via_retry(caplog):
    """issue #415 RED/GREEN for ``find_by_relations_scoped``: querying the
    CLEAN anchor's outgoing relations still touches the malformed "bad"
    node as one candidate destination (same JOIN shape as
    export_edges_scoped) -- GREEN skips that relation and returns only the
    one to the other clean node."""
    store = _store()
    _seed_edge_fixture_with_one_malformed_endpoint(store)

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        rows = store.find_by_relations_scoped("good1", ["rel"], ["p1"], "out", 20)
    assert len(rows) == 1
    assert rows[0]["properties"]["id"] == "good2"
    _assert_exactly_one_retry_warning(caplog)


def test_get_node_by_id_scoped_survives_lookup_of_the_malformed_row_itself_via_retry(caplog):
    """issue #415 RED/GREEN for ``get_node_by_id_scoped``: ``node_id`` is
    ``graph_nodes``'s primary key, so SQLite's planner seeks straight to
    the requested row and never evaluates the scope predicate against any
    OTHER row -- looking up a clean id therefore never reproduces the bug
    for this method. Looking up the malformed row's OWN id does: the
    predicate must still be evaluated against that exact (matching) row
    before the query can decide whether to return it. GREEN: the malformed
    row's pack_id can't be resolved, so it is correctly excluded from
    scope and the lookup returns ``None`` (not the corrupted row, and not
    a raised exception)."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1", "id": "good"})
    store.upsert_node("Item", "bad", {"pack_id": "p1", "id": "bad"})
    _corrupt_node_properties_malformed(store, "bad")

    _assert_unguarded_where_raises_malformed_json(store)

    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        result = store.get_node_by_id_scoped("bad", ["p1"])  # must not raise
    assert result is None
    _assert_exactly_one_retry_warning(caplog)

    # no-regression companion: the clean row is unaffected and needs no
    # retry at all (PK seek never touches the malformed row).
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        clean = store.get_node_by_id_scoped("good", ["p1"])
    assert clean is not None and clean["id"] == "good"
    assert not [r for r in caplog.records if "retrying once via json_get_safe" in r.message]


def test_export_nodes_scoped_excludes_the_malformed_row_itself():
    """Companion to the parametrized retry test above: confirms WHICH row
    survives, not just that the call didn't raise -- the malformed node
    itself must be excluded (its pack_id can't be resolved), same "unresolved
    pack_id -> excluded" contract every other unresolved-pack_id case in
    ``_scoped_node_where`` already applies."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1", "id": "good"})
    store.upsert_node("Item", "bad", {"pack_id": "p1", "id": "bad"})
    _corrupt_node_properties_malformed(store, "bad")

    rows = store.export_nodes_scoped(["p1"], 20)
    ids = {r["props"]["id"] for r in rows}
    assert ids == {"good"}


def test_count_exported_edges_scoped_counts_corrupted_edges_too_no_regression():
    """rev.3: ``count_exported_edges_scoped`` does a raw ``COUNT(*)`` with no
    decode step, so it counts a corrupted edge the same as a normal one --
    an intentional asymmetry with ``export_edges_scoped`` (which decodes and
    marks, never drops). This asserts the asymmetry is unchanged by the
    #415 retry mechanism (the retry only concerns SQL-level malformed JSON
    in NODE properties reachable via ``_scoped_node_where``, not the
    Python-level ``decode_properties`` corruption this test seeds)."""
    store = _store()
    store.upsert_node("Item", "a", {"pack_id": "p1"})
    store.upsert_node("Item", "b", {"pack_id": "p1"})
    store.upsert_node("Item", "c", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "rel", "Item", "b", {"pack_id": "p1"})
    store.upsert_edge("Item", "a", "rel", "Item", "c", {"pack_id": "p1"})
    _corrupt_edge_properties(store, "a", "c", raw="[1, 2, 3]")

    assert store.count_exported_edges_scoped(["p1"]) == 2


def test_scoped_node_where_safe_false_uses_idx_nodes_pack_on_clean_data_unaliased():
    """Companion to ``test_count_exported_nodes_query_uses_space_index_not_
    full_scan`` for the pack-scoped predicate: on a clean deployment (no
    malformed rows), the default ``safe=False`` fast path must still use
    ``idx_nodes_pack`` -- the whole point of keeping clause 1's literal text
    byte-identical to pre-#415 (unaliased case: no table alias on `col`)."""
    store = _store()
    for i in range(20):
        store.upsert_node("Item", f"n{i:02d}", {"pack_id": "p1"})

    where_sql, transform = store._scoped_node_where("properties", "sc_packs", safe=False)
    sql = f"SELECT node_id FROM graph_nodes WHERE {where_sql}"
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN " + sql, {"sc_packs": transform(["p1"])}
    ).fetchall()
    plan_text = " ".join(str(row) for row in plan)
    assert "SCAN graph_nodes" not in plan_text
    assert "idx_nodes_pack" in plan_text


def test_scoped_node_where_safe_false_uses_idx_nodes_pack_on_clean_data_aliased():
    """Aliased counterpart (``export_edges_scoped``/``find_by_relations_
    scoped``'s ``a.properties``/``b.properties`` shape) -- rev.4's
    correction: the literal text is not byte-identical to the DDL expression
    once aliased, but the index still applies via structural column-
    reference matching."""
    store = _store()
    for i in range(20):
        store.upsert_node("Item", f"n{i:02d}", {"pack_id": "p1"})

    where_sql, transform = store._scoped_node_where("a.properties", "sc_packs", safe=False)
    sql = f"SELECT a.node_id FROM graph_nodes a WHERE {where_sql}"
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN " + sql, {"sc_packs": transform(["p1"])}
    ).fetchall()
    plan_text = " ".join(str(row) for row in plan)
    assert "SCAN graph_nodes" not in plan_text
    assert "idx_nodes_pack" in plan_text


def test_clean_deployment_never_takes_the_retry_path(caplog):
    """No-regression control (design.md table row, "정상 배포는 재시도 경로를
    절대 타지 않음"): with no malformed rows at all, none of the 7 scoped
    consumers should ever log the retry warning."""
    store = _store()
    store.upsert_node("Item", "good", {"pack_id": "p1", "name": "alice"})
    store.upsert_node("Item", "other", {"pack_id": "p1", "name": "bob"})
    store.upsert_edge("Item", "good", "rel", "Item", "other", {"pack_id": "p1"})

    calls = [
        lambda s: s.export_nodes_scoped(["p1"], 20),
        lambda s: s.count_exported_nodes_scoped(["p1"]),
        lambda s: s.export_edges_scoped(["p1"], 20),
        lambda s: s.count_exported_edges_scoped(["p1"]),
        lambda s: s.get_node_by_id_scoped("good", ["p1"]),
        lambda s: s.find_by_relations_scoped("good", ["rel"], ["p1"], "out", 20),
        lambda s: s.search_nodes("alice", pack_ids=["p1"]),
    ]
    with caplog.at_level(logging.WARNING, logger="opencrab.stores._sql_graph_base"):
        for call in calls:
            call(store)
    warnings = [r for r in caplog.records if "retrying once via json_get_safe" in r.message]
    assert warnings == [], f"clean deployment must never take the retry path: {warnings}"


def test_unscoped_relation_distinguishes_missing_and_corrupt_anchor():
    """기준 노드가 없을 때만 손상 검사에서 그 노드를 뺀다."""
    store = _SqliteGraphStoreDouble()
    for key in ("a", "b"):
        store.upsert_node("Item", key, {"name": key})
    store.upsert_edge("Item", "a", "cites", "Item", "b", {})
    store._exec_write("UPDATE graph_nodes SET properties='null' WHERE node_id='a'", {})
    assert store.find_by_relations("a", ["cites"]) == []
    store._exec_write("DELETE FROM graph_nodes WHERE node_id='a'", {})
    rows = store.find_by_relations("a", ["cites"])
    assert [row["properties"]["name"] for row in rows] == ["b"]
