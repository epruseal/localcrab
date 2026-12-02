"""Tests for `list_sources_scoped` (issue #201 §4-B).

Two backends, two fixture styles -- matching the precedents already in this
suite:
  - `_SqlDocStoreBase`'s shared implementation, exercised through the real
    SQLite subclass (`LocalSQLDocStore`), same `tmp_path` fixture pattern as
    `test_local_sql_doc_store.py`.
  - `MongoStore`, via a mocked `find().limit()` collection double -- there is
    no Mongo server in this environment, matching
    `test_read_scope_isolation.py::TestMongoDocStoreScoping`'s approach for
    `list_nodes_scoped`.
"""

from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest

PACK_A = "pack-a"
PACK_B = "pack-b"


@pytest.fixture
def store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    return LocalSQLDocStore(str(tmp_path / "doc_store.db"))


def _source(store, source_id: str, pack_id: str) -> None:
    store.upsert_source(source_id, f"text of {source_id}", {"pack_id": pack_id})


class TestListSourcesScopedSql:
    @pytest.mark.parametrize("depth", [20, 995])
    def test_nested_metadata_preserves_normal_source(self, store, depth):
        _source(store, "good", PACK_A)
        _source(store, "nested", PACK_A)
        raw = '{"pack_id":"pack-a","nested":' + "[" * depth + "0" + "]" * depth + "}"
        assert store._conn.execute("SELECT json_valid(?)", (raw,)).fetchone()[0] == 1
        store._exec_write(
            "UPDATE doc_sources SET metadata=:raw WHERE source_id=:id",
            {"raw": raw, "id": "nested"},
        )
        rows = {row["source_id"]: row for row in store.list_sources_scoped([PACK_A])}
        assert set(rows) == {"good", "nested"}
        assert rows["good"]["metadata"] == {"pack_id": PACK_A}
        assert rows["good"]["text"] == "text of good"
        assert "property_decode_error" not in rows["good"]
        if depth == 995:
            assert rows["nested"]["metadata"] == {}
            assert rows["nested"]["property_decode_error"] is True
        else:
            assert "nested" in rows["nested"]["metadata"]
            assert "property_decode_error" not in rows["nested"]

    def test_returns_only_sources_for_the_requested_packs(self, store):
        _source(store, "a1", PACK_A)
        _source(store, "a2", PACK_A)
        _source(store, "b1", PACK_B)

        got_a = {s["source_id"] for s in store.list_sources_scoped([PACK_A], limit=100)}
        assert got_a == {"a1", "a2"}

        got_both = {
            s["source_id"] for s in store.list_sources_scoped([PACK_A, PACK_B], limit=100)
        }
        assert got_both == {"a1", "a2", "b1"}

    def test_empty_pack_ids_returns_empty_without_querying(self, store, monkeypatch):
        _source(store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.list_sources_scoped([], limit=100) == []
        assert calls == []

    def test_limit_zero_or_negative_returns_empty_without_querying(self, store, monkeypatch):
        _source(store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.list_sources_scoped([PACK_A], limit=0) == []
        assert store.list_sources_scoped([PACK_A], limit=-1) == []
        assert calls == []

    def test_limit_is_honoured(self, store):
        """`pack_fork`'s truncation detection (design §5-1 step 4) reads
        `CAP+1` rows and checks whether it got exactly that many back --
        insert N+1, request N, must get back exactly N."""
        n = 5
        for i in range(n + 1):
            _source(store, f"a{i}", PACK_A)

        got = store.list_sources_scoped([PACK_A], limit=n)
        assert len(got) == n

    def test_legacy_source_fallback_when_pack_id_is_absent_or_falsy(self, store):
        # Canon row: proper pack_id tag.
        _source(store, "a1", PACK_A)
        # Legacy row: pack_id key absent entirely, `source` names the pack
        # instead -- `_doc_owner_pred`'s fallback branch. A plain `pack_id
        # ==` predicate would miss this row; that asymmetry is documented,
        # relied-upon behaviour `pack_fork` depends on for source discovery.
        store.upsert_source("legacy1", "legacy text", {"source": PACK_A})
        # Falsy (present but empty), not merely absent -- json_truthy_text
        # treats "" the same as missing.
        store.upsert_source("legacy2", "legacy text 2", {"pack_id": "", "source": PACK_A})

        got = {s["source_id"] for s in store.list_sources_scoped([PACK_A], limit=100)}
        assert got == {"a1", "legacy1", "legacy2"}

    def test_mixed_tagged_row_is_not_pulled_into_the_wrong_pack(self, store):
        # pack_id="B", source="A": must stay B's, never leak into A's scope
        # via the source fallback -- the exact bug `_doc_owner_pred`'s
        # docstring documents fixing (an unconditional OR would reintroduce
        # it here independently of that fix).
        store.upsert_source("mixed", "mixed text", {"pack_id": PACK_B, "source": PACK_A})

        got_a = {s["source_id"] for s in store.list_sources_scoped([PACK_A], limit=100)}
        assert "mixed" not in got_a
        got_b = {s["source_id"] for s in store.list_sources_scoped([PACK_B], limit=100)}
        assert "mixed" in got_b

    def test_unavailable_store_raises(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        s = LocalSQLDocStore(str(tmp_path / "dead.db"))
        s._available = False
        with pytest.raises(RuntimeError, match="not available"):
            s.list_sources_scoped([PACK_A], limit=100)

    def test_unavailable_store_raises_even_for_empty_scope(self, tmp_path):
        """`_require_available()` runs BEFORE the empty-pack_ids/limit<=0
        short-circuit (same order as `list_nodes_scoped`) -- an outage must
        raise regardless of what the caller passed, never quietly agree
        with an empty-scope `[]` return."""
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        s = LocalSQLDocStore(str(tmp_path / "dead2.db"))
        s._available = False
        with pytest.raises(RuntimeError, match="not available"):
            s.list_sources_scoped([], limit=0)


class TestListSourcesScopedSurvivesMalformedMetadata:
    """issue #415 design.md §8 row 3: `_doc_owner_pred_scoped` (via
    `_json_str_in`'s CASE guard) used to die with `OperationalError:
    malformed JSON` the moment ANY `doc_sources` row had syntactically
    broken `metadata` text -- for every caller, not just the one touching
    the bad row. The fix lives directly in `_json_str_in`/`_json_
    string_present` (no `safe=`/retry toggle the way the graph store has),
    so RED must be reproduced by hand-building the pre-#415 unguarded
    fragment, not by flipping a kwarg."""

    def _assert_unguarded_predicate_raises(self, store) -> None:
        from opencrab.stores._sql_dialect import SQLITE

        bare = (
            f"json_type(metadata, '$.pack_id') = 'text'"
            f" AND {SQLITE.json_get('metadata', 'pack_id')} = 'irrelevant'"
        )
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            store._conn.execute(
                f"SELECT source_id FROM {store._table('doc_sources')} WHERE {bare}"
            ).fetchall()

    def test_list_sources_scoped_survives_one_malformed_metadata_row(self, store):
        _source(store, "good", PACK_A)
        store.upsert_source("bad", "bad text", {"pack_id": PACK_A})
        store._exec_write(
            f"UPDATE {store._table('doc_sources')} SET metadata=:metadata"
            " WHERE source_id=:source_id",
            {"metadata": "not valid json {", "source_id": "bad"},
        )

        self._assert_unguarded_predicate_raises(store)

        got = {s["source_id"] for s in store.list_sources_scoped([PACK_A], limit=100)}
        assert got == {"good"}, "malformed metadata row must be excluded, not raise"

    def test_count_sources_scoped_survives_one_malformed_metadata_row(self, store):
        _source(store, "good", PACK_A)
        store.upsert_source("bad", "bad text", {"pack_id": PACK_A})
        store._exec_write(
            f"UPDATE {store._table('doc_sources')} SET metadata=:metadata"
            " WHERE source_id=:source_id",
            {"metadata": "not valid json {", "source_id": "bad"},
        )

        self._assert_unguarded_predicate_raises(store)

        assert store.count_sources_scoped([PACK_A]) == 1


class TestListSourcesScopedMongo:
    """No Mongo server in this environment -- a collection double is enough
    to pin that the ownership filter reaches the query at all, matching
    `test_read_scope_isolation.py::TestMongoDocStoreScoping`'s approach for
    `list_nodes_scoped`."""

    def _store(self, rows):
        from opencrab.stores.mongo_store import MongoStore

        store = MongoStore.__new__(MongoStore)
        store._available = True
        cursor = MagicMock()
        cursor.limit.return_value = rows
        collection = MagicMock()
        collection.find.return_value = cursor
        store._db = {"sources": collection}
        return store, collection

    def test_query_carries_the_pack_filter(self):
        store, collection = self._store([])
        store.list_sources_scoped([PACK_A, PACK_B], limit=10)

        query = collection.find.call_args[0][0]
        pack_clause = query["$or"][0]["metadata.pack_id"]
        assert pack_clause["$in"] == [PACK_A, PACK_B]
        assert pack_clause["$type"] == "string"
        fallback = query["$or"][1]["$and"][1]["metadata.source"]
        assert fallback["$in"] == [PACK_A, PACK_B]
        # Issue #222: `$type` on the fallback leg too. All three membership
        # legs go through one helper, so they move together -- but if anyone
        # inlines one, this is the assertion that notices.
        assert fallback["$type"] == "string"
        # Array exclusions on every leg and on the container. Without them
        # `$in`/`$type` match array ELEMENTS and the dotted path traverses an
        # array-valued `metadata`, so rows outside the pack entered fork's
        # copy range. `tests/test_mongo_owner_equivalence.py` pins the
        # verdicts these produce against a real SQL store.
        not_array = {"$type": "array"}
        assert query["metadata"] == {"$not": not_array}
        assert pack_clause["$not"] == not_array
        assert fallback["$not"] == not_array
        assert query["$or"][1]["$and"][0]["metadata.pack_id"]["$not"] == not_array

    def test_t94_projection_carries_text_matching_the_sql_sibling(self):
        """T94 (design §15-3): the scoped query's projection must match the
        SQL sibling's row shape, which includes `text` -- fork's step-16
        copy loop reads it straight off each row. Reverse-mutation: a
        `"text": 0` exclusion restored in the projection would leave the
        `"text" not in projection` assertion failing."""
        store, collection = self._store([])
        store.list_sources_scoped([PACK_A, PACK_B], limit=10)

        projection = collection.find.call_args[0][1]
        assert projection == {"_id": 0}
        assert "text" not in projection

    def test_empty_scope_never_queries(self):
        store, collection = self._store([])
        assert store.list_sources_scoped([], limit=10) == []
        collection.find.assert_not_called()

    def test_limit_zero_never_queries(self):
        store, collection = self._store([])
        assert store.list_sources_scoped([PACK_A], limit=0) == []
        collection.find.assert_not_called()

    def test_negative_limit_never_queries(self):
        store, collection = self._store([])
        assert store.list_sources_scoped([PACK_A], limit=-1) == []
        collection.find.assert_not_called()

    def test_unavailable_store_raises(self):
        from opencrab.stores.mongo_store import MongoStore

        store = MongoStore.__new__(MongoStore)
        store._available = False
        with pytest.raises(RuntimeError, match="not available"):
            store.list_sources_scoped([PACK_A], limit=10)


# ---------------------------------------------------------------------------
# list_nodes_scoped (issue #139 round: pre-existing gap-fill, not a new
# guard -- `_sql_doc_base.py`'s `list_nodes_scoped` has carried its
# `not pack_ids or limit <= 0 -> []` guard since the #120 follow-up, but no
# test in this repo exercised it before now. Local-only: no PG fixture
# exists anywhere in this file (see the module docstring's own SQL fixture,
# which is `tmp_path`-based), so even the pre-existing
# `TestListSourcesScopedSql` class above has never run its PG leg either --
# this is a pre-existing gap, not one this PR introduces, and PG-fixture
# creation for this file is out of this PR's narrow scope.
# ---------------------------------------------------------------------------


def _node(store, node_id: str, pack_id: str, space: str = "default") -> None:
    store.upsert_node_doc(space, "Doc", node_id, {"pack_id": pack_id})


class TestListNodesScopedSql:
    def test_returns_only_nodes_for_the_requested_packs(self, store):
        _node(store, "a1", PACK_A)
        _node(store, "a2", PACK_A)
        _node(store, "b1", PACK_B)

        got_a = {n["node_id"] for n in store.list_nodes_scoped([PACK_A], limit=100)}
        assert got_a == {"a1", "a2"}

        got_both = {
            n["node_id"] for n in store.list_nodes_scoped([PACK_A, PACK_B], limit=100)
        }
        assert got_both == {"a1", "a2", "b1"}

    def test_empty_pack_ids_returns_empty_without_querying(self, store, monkeypatch):
        _node(store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.list_nodes_scoped([], limit=100) == []
        assert calls == []

    def test_limit_zero_or_negative_returns_empty_without_querying(self, store, monkeypatch):
        _node(store, "a1", PACK_A)
        calls = []
        monkeypatch.setattr(
            store, "_fetch_all", lambda sql, params: calls.append((sql, params)) or []
        )

        assert store.list_nodes_scoped([PACK_A], limit=0) == []
        assert store.list_nodes_scoped([PACK_A], limit=-1) == []
        assert calls == []

    def test_unavailable_store_raises(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        s = LocalSQLDocStore(str(tmp_path / "dead3.db"))
        s._available = False
        with pytest.raises(RuntimeError, match="not available"):
            s.list_nodes_scoped([PACK_A], limit=100)


class TestListNodesScopedMongo:
    """Same collection-double approach as `TestListSourcesScopedMongo` above
    and as `test_read_scope_isolation.py::TestMongoDocStoreScoping` (that
    class already pins the pack-filter query shape for `list_nodes_scoped`;
    this class only adds the `limit <= 0` no-query coverage that neither
    file had before now)."""

    def _store(self, rows):
        from opencrab.stores.mongo_store import MongoStore

        store = MongoStore.__new__(MongoStore)
        store._available = True
        cursor = MagicMock()
        cursor.limit.return_value = rows
        collection = MagicMock()
        collection.find.return_value = cursor
        store._db = {"nodes": collection}
        return store, collection

    def test_empty_scope_never_queries(self):
        store, collection = self._store([])
        assert store.list_nodes_scoped([], limit=10) == []
        collection.find.assert_not_called()

    def test_limit_zero_never_queries(self):
        store, collection = self._store([])
        assert store.list_nodes_scoped([PACK_A], limit=0) == []
        collection.find.assert_not_called()

    def test_negative_limit_never_queries(self):
        store, collection = self._store([])
        assert store.list_nodes_scoped([PACK_A], limit=-1) == []
        collection.find.assert_not_called()

    def test_unavailable_store_raises(self):
        from opencrab.stores.mongo_store import MongoStore

        store = MongoStore.__new__(MongoStore)
        store._available = False
        with pytest.raises(RuntimeError, match="not available"):
            store.list_nodes_scoped([PACK_A], limit=10)
