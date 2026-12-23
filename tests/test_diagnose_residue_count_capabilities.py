"""Tests for the count-only capabilities added for issue #407's
``pack_diagnose_residue`` tool: ``count_exported_edges_scoped`` (graph),
``count_nodes_scoped``/``count_sources_scoped`` (doc stores), and
``count_pack_vectors`` (vectors).

Fixture styles mirror the existing precedents for the sibling
``*_scoped`` methods these count-only ones sit next to:
  - SQL graph: ``LocalGraphStore`` over a real ``tmp_path`` SQLite file,
    same style as ``tests/test_read_scope_isolation.py``'s store-level
    section.
  - SQL doc: ``LocalSQLDocStore`` over a real ``tmp_path`` SQLite file,
    same style as ``tests/test_doc_sources_scoped.py``.
  - Vectors: a minimal fake object with the ``_conn`` shape that
    ``opencrab.pack.fork._vec_backend`` reads. The ``_engine`` shape runs
    against PostgreSQL in ``tests/test_versions_fork_pg.py``.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.pack.fork import count_pack_vectors

PACK_A = "pack-a"
PACK_B = "pack-b"


# ---------------------------------------------------------------------------
# count_exported_edges_scoped -- SQL (Local/PG share _SqlGraphStoreBase)
# ---------------------------------------------------------------------------


@pytest.fixture
def graph_store(tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore

    return LocalGraphStore(db_path=str(tmp_path / "graph.db"))


def _node(store, node_id: str, pack_id: str, node_type: str = "Doc") -> None:
    store.upsert_node(node_type, node_id, {"pack_id": pack_id, "id": node_id})


def _edge(store, a_id: str, b_id: str, relation: str = "rel", pack_id: str | None = None,
          node_type: str = "Doc") -> None:
    props = {"pack_id": pack_id} if pack_id else {}
    store.upsert_edge(node_type, a_id, relation, node_type, b_id, props)


class TestCountExportedEdgesScopedSql:
    def test_counts_only_edges_whose_endpoints_are_both_in_scope(self, graph_store):
        _node(graph_store, "a1", PACK_A)
        _node(graph_store, "a2", PACK_A)
        _node(graph_store, "b1", PACK_B)
        _edge(graph_store, "a1", "a2")  # both endpoints in pack A
        _edge(graph_store, "a1", "b1")  # crosses packs -- excluded

        assert graph_store.count_exported_edges_scoped([PACK_A]) == 1
        assert graph_store.count_exported_edges_scoped([PACK_A, PACK_B]) == 2

    def test_edge_own_pack_id_must_also_be_in_scope(self, graph_store):
        _node(graph_store, "a1", PACK_A)
        _node(graph_store, "a2", PACK_A)
        _edge(graph_store, "a1", "a2", relation="tagged", pack_id=PACK_B)

        # Both endpoints are in PACK_A's scope, but the edge itself is
        # tagged PACK_B -- the AND rule (export_edges_scoped's own
        # predicate) excludes it from PACK_A's count.
        assert graph_store.count_exported_edges_scoped([PACK_A]) == 0
        assert graph_store.count_exported_edges_scoped([PACK_A, PACK_B]) == 1

    def test_edge_with_no_own_pack_id_counts_when_both_endpoints_in_scope(self, graph_store):
        _node(graph_store, "a1", PACK_A)
        _node(graph_store, "a2", PACK_A)
        _edge(graph_store, "a1", "a2")  # no pack_id on the edge itself

        assert graph_store.count_exported_edges_scoped([PACK_A]) == 1

    def test_matches_export_edges_scoped_length_exactly(self, graph_store):
        """The count-only method must not drift from its export sibling --
        same predicate, no LIMIT."""
        _node(graph_store, "a1", PACK_A)
        _node(graph_store, "a2", PACK_A)
        _node(graph_store, "a3", PACK_A)
        _edge(graph_store, "a1", "a2")
        _edge(graph_store, "a2", "a3")

        exported = graph_store.export_edges_scoped([PACK_A], limit=1000)
        assert graph_store.count_exported_edges_scoped([PACK_A]) == len(exported) == 2

    def test_empty_pack_ids_returns_zero_without_querying(self, graph_store, monkeypatch):
        _node(graph_store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            graph_store, "_fetch_one", lambda sql, params: calls.append((sql, params)) or None
        )
        assert graph_store.count_exported_edges_scoped([]) == 0
        assert calls == []

    def test_unavailable_store_raises(self, tmp_path):
        from opencrab.stores.local_graph_store import LocalGraphStore

        store = LocalGraphStore(db_path=str(tmp_path / "dead.db"))
        store._available = False
        with pytest.raises(RuntimeError):
            store.count_exported_edges_scoped([PACK_A])


# ---------------------------------------------------------------------------
# count_nodes_scoped / count_sources_scoped -- SQL doc store
# ---------------------------------------------------------------------------


@pytest.fixture
def doc_store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    return LocalSQLDocStore(str(tmp_path / "doc_store.db"))


def _doc_node(store, node_id: str, pack_id: str) -> None:
    store.upsert_node_doc("default", "Doc", node_id, {"pack_id": pack_id})


def _source(store, source_id: str, pack_id: str) -> None:
    store.upsert_source(source_id, f"text of {source_id}", {"pack_id": pack_id})


class TestCountNodesScopedSql:
    def test_matches_list_nodes_scoped_length_exactly(self, doc_store):
        _doc_node(doc_store, "a1", PACK_A)
        _doc_node(doc_store, "a2", PACK_A)
        _doc_node(doc_store, "b1", PACK_B)

        listed = doc_store.list_nodes_scoped([PACK_A], limit=1000)
        assert doc_store.count_nodes_scoped([PACK_A]) == len(listed) == 2
        assert doc_store.count_nodes_scoped([PACK_A, PACK_B]) == 3

    def test_no_source_fallback_unlike_doc_sources(self, doc_store):
        """doc_nodes is strict properties.pack_id-only -- a row tagged only
        via a legacy ``source`` key (the doc_sources fallback) must NOT be
        counted here, the deliberate asymmetry vs count_sources_scoped."""
        doc_store.upsert_node_doc("default", "Doc", "legacy1", {"source": PACK_A})

        assert doc_store.count_nodes_scoped([PACK_A]) == 0

    def test_empty_pack_ids_returns_zero_without_querying(self, doc_store, monkeypatch):
        _doc_node(doc_store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            doc_store, "_fetch_one", lambda sql, params: calls.append((sql, params)) or None
        )
        assert doc_store.count_nodes_scoped([]) == 0
        assert calls == []

    def test_unavailable_store_raises(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        store = LocalSQLDocStore(str(tmp_path / "dead.db"))
        store._available = False
        with pytest.raises(RuntimeError, match="not available"):
            store.count_nodes_scoped([PACK_A])


class TestCountSourcesScopedSql:
    def test_matches_list_sources_scoped_length_exactly(self, doc_store):
        _source(doc_store, "a1", PACK_A)
        _source(doc_store, "a2", PACK_A)
        _source(doc_store, "b1", PACK_B)

        listed = doc_store.list_sources_scoped([PACK_A], limit=1000)
        assert doc_store.count_sources_scoped([PACK_A]) == len(listed) == 2

    def test_legacy_source_fallback_is_counted(self, doc_store):
        """count_sources_scoped DOES reuse the pack_id-priority/source-
        fallback rule -- the opposite asymmetry from count_nodes_scoped."""
        doc_store.upsert_source("legacy1", "legacy text", {"source": PACK_A})

        assert doc_store.count_sources_scoped([PACK_A]) == 1

    def test_empty_pack_ids_returns_zero_without_querying(self, doc_store, monkeypatch):
        _source(doc_store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            doc_store, "_fetch_one", lambda sql, params: calls.append((sql, params)) or None
        )
        assert doc_store.count_sources_scoped([]) == 0
        assert calls == []

    def test_unavailable_store_raises(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        store = LocalSQLDocStore(str(tmp_path / "dead.db"))
        store._available = False
        with pytest.raises(RuntimeError, match="not available"):
            store.count_sources_scoped([PACK_A])


# ---------------------------------------------------------------------------
# count_pack_vectors
# ---------------------------------------------------------------------------


class _FakeSqlVec:
    """Mimics the sqlite-vec shape ``_vec_backend`` reads: ``.available``
    plus a DB-API-style ``._conn`` with ``.execute(sql, params).fetchone()``."""

    available = True

    def __init__(self, conn: sqlite3.Connection, table: str = "vectors_kure"):
        self._conn = conn
        self._table = table


def _sqlite_vec_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE vectors_kure (id TEXT, pack_id TEXT)")
    return conn


class TestCountPackVectors:
    def test_counts_only_the_requested_pack(self):
        conn = _sqlite_vec_conn()
        conn.executemany("INSERT INTO vectors_kure VALUES (?, ?)", [("v1", PACK_A), ("v2", PACK_A), ("v3", PACK_B)])
        assert count_pack_vectors(_FakeSqlVec(conn), PACK_A) == 2

    def test_zero_rows_is_zero_not_none(self):
        assert count_pack_vectors(_FakeSqlVec(_sqlite_vec_conn()), PACK_A) == 0

    @pytest.mark.parametrize("available", [False, True])
    def test_unavailable_or_unrecognized_backend_is_none_not_zero(self, available):
        assert count_pack_vectors(SimpleNamespace(available=available), PACK_A) is None

    def test_backend_exception_propagates(self):
        """Fork preflight must fail on a live backend read failure.

        ``vectors_axis`` converts this exception only for diagnostics, so a
        fork cannot mistake a failed count for an empty pack.
        """
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            count_pack_vectors(_FakeSqlVec(sqlite3.connect(":memory:")), PACK_A)
