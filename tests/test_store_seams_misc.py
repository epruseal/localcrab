"""Seam tests for the S3-mechanical C3 adopter: pg_graph_store/pg_doc_store
(``_graph_common`` helper adoption), and the ``_require_available()``
guard-message contracts for sql_store.

The vector-store ``count()`` swallow bug (formerly inherited
judgment ①, xfail(strict)) is now fixed in sqlite_vec_store.py/
pg_vector_store.py; the pinning tests below are plain green.
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# Guard-message contracts (_require_available dedup) — pin the exact
# RuntimeError text per store so the mechanical swap can't silently drift.
# ---------------------------------------------------------------------------


class TestSQLGuardContracts:
    def _store(self):
        from opencrab.stores.sql_store import SQLStore

        return SQLStore("postgresql://invalid:invalid@invalid-host:5432/invalid")

    def test_register_node_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().register_node("s", "User", "u1")

    def test_register_edge_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().register_edge("s", "u1", "owns", "s", "p1")

    def test_save_impact_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().save_impact("n1", "update", {})

    def test_get_impacts_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().get_impacts("n1")

    def test_save_simulation_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().save_simulation("l1", "raises", 0.5, {})

    def test_set_policy_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().set_policy("u1", "view", "r1")

    def test_check_policy_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().check_policy("u1", "view", "r1")

    def test_list_policies_raises(self):
        with pytest.raises(RuntimeError, match="SQL store is not available"):
            self._store().list_policies("u1")

    def test_table_counts_soft_returns_empty_dict(self):
        """Different pattern (soft {}) — must stay untouched by the dedup."""
        assert self._store().table_counts() == {}


class TestPgGraphDocGuardMessagesUnchanged:
    """PGGraphStore/PgDocStore already own `_require_available`
    (test_pg_stores_direct.py pins the full PG-connected contract); this only
    confirms the `_graph_common` helper-dedup (item 2) leaves the
    schema-identifier validation message intact — no live PG needed."""

    def test_pg_graph_store_invalid_schema_message_unchanged(self):
        from opencrab.stores.pg_graph_store import PGGraphStore

        with pytest.raises(ValueError, match="Invalid schema identifier"):
            PGGraphStore("postgresql://x/y", schema="bad-schema; drop table")

    def test_pg_doc_store_invalid_schema_message_unchanged(self):
        from opencrab.stores.pg_doc_store import PgDocStore

        with pytest.raises(ValueError, match="Invalid schema identifier"):
            PgDocStore("postgresql://x/y", schema="bad-schema; drop table")


# ---------------------------------------------------------------------------
# FIXED (was INHERITED JUDGMENT ①, escalated to C2): sqlite_vec_store.count()
# and pg_vector_store.count() used to wrap the *live query* in
# `except Exception: return 0` — not just the `if not self._available:
# return 0` early return that test_stores.py:97-101 pins as an intentional,
# tested contract. A genuine failure (locked DB, dropped table, connection
# drop) during the count query was therefore indistinguishable from "0 rows",
# unlike graph stores' count_nodes() (raises) or chroma_store.count() (no such
# swallow around its own live `.count()` call — only the availability
# early-return). Both vector stores now let a real query exception propagate;
# these tests pin that contract (red→green).
# ---------------------------------------------------------------------------


def test_sqlite_vec_count_surfaces_real_query_errors_not_just_unavailable(tmp_path):
    from _vec_helpers import build_vector_store

    store = build_vector_store("sqlite-vec", tmp_path, dim=8)
    try:
        store.add_texts(texts=["a"], metadatas=[{}], ids=["n1"])
        # Still `available=True` — this is a genuine query-time failure, not
        # the unavailable-store case test_stores.py:97-101 already pins.
        store._conn.execute(f"DROP TABLE {store._table}")
        with pytest.raises(Exception):
            store.count()
    finally:
        store.close()


def test_pg_vector_count_surfaces_real_query_errors_not_just_unavailable(tmp_path):
    from _vec_helpers import build_vector_store

    store = build_vector_store("pg", tmp_path, dim=8)
    try:
        store.add_texts(texts=["a"], metadatas=[{}], ids=["n1"])
        # Still `available=True` — this is a genuine query-time failure, not
        # the unavailable-store case test_stores.py:97-101 already pins.
        from sqlalchemy import text

        with store._engine.begin() as conn:
            conn.execute(text(f"DROP TABLE {store._table}"))
        with pytest.raises(Exception):
            store.count()
    finally:
        store.close()
