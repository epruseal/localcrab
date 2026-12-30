"""
Tests for LocalSQLDocStore — 100% coverage target.

Fixture: tmp_path creates a fresh DB file per test; no shared state.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

import pytest

from tests._document_indexes import drop_document_indexes


@pytest.fixture
def store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    return LocalSQLDocStore(str(tmp_path / "doc_store.db"))


# ---------------------------------------------------------------------------
# Initialisation & availability
# ---------------------------------------------------------------------------


def _state_rows(store, source_id):
    conn = store._conn
    source = conn.execute(
        "SELECT source_id, text, metadata FROM doc_sources WHERE source_id=?", (source_id,)
    ).fetchall()
    helper = conn.execute(
        "SELECT source_id, source_integrity FROM doc_source_integrity WHERE source_id=?", (source_id,)
    ).fetchall()
    fts = (
        conn.execute("SELECT source_id, text FROM doc_sources_fts WHERE source_id=?", (source_id,)).fetchall()
        if store._fts_ok
        else []
    )
    return [tuple(r) for r in source], [tuple(r) for r in helper], [tuple(r) for r in fts]


def test_rewrite_state_change_rolls_back_without_overwrite(tmp_path):
    """#516 G4/G8: a metadata rewrite with a stale state is refused and leaves the
    other writer's state. Two stores use two real connections. The trace of each
    connection shows the real order: writer DML, writer COMMIT, rewrite BEGIN
    IMMEDIATE."""
    from opencrab.stores._source_integrity import strict_utf8_digest
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    path = str(tmp_path / "shared.db")
    store_a = LocalSQLDocStore(path)  # the rewriting store, this thread's connection
    store_b = LocalSQLDocStore(path)  # the writer store, its connection is made in the writer thread
    store_a.upsert_source("source", "old", {"pack_id": "pack"})
    stale = store_a.read_source_state_exact("source")
    assert stale is not None and stale.text == "old"

    events: list[tuple[str, int, str]] = []
    lock = threading.Lock()

    def observe(who: str, conn_id: int, sql: str) -> None:
        kind = None
        if sql.startswith("INSERT INTO doc_sources ") or sql.startswith("INSERT INTO doc_sources("):
            kind = "DML"
        elif sql in ("COMMIT", "ROLLBACK", "BEGIN IMMEDIATE"):
            kind = sql
        if kind is not None:
            with lock:
                events.append((who, conn_id, kind))

    writer_conn_ids: list[int] = []
    writer_done = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            conn = store_b._conn  # this thread's own connection
            writer_conn_ids.append(id(conn))
            conn.set_trace_callback(lambda sql: observe("B", id(conn), sql))
            try:
                store_b.upsert_source("source", "latest", {"pack_id": "pack"})
            finally:
                conn.set_trace_callback(None)
        except BaseException as exc:  # pragma: no cover - reported by the assertion below
            errors.append(exc)
        finally:
            writer_done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert writer_done.wait(5)
    finally:
        thread.join(5)
    assert not thread.is_alive() and errors == []

    a_conn = store_a._conn
    a_conn.set_trace_callback(lambda sql: observe("A", id(a_conn), sql))
    try:
        with pytest.raises(ValueError, match="source state changed"):
            store_a.rewrite_source_metadata("source", {"pack_id": "changed"}, stale)
    finally:
        a_conn.set_trace_callback(None)

    assert writer_conn_ids and writer_conn_ids[0] != id(a_conn), "the two stores must use two connections"
    order = [(who, kind) for who, _conn, kind in events]
    assert ("B", "DML") in order and ("B", "COMMIT") in order and ("A", "BEGIN IMMEDIATE") in order
    assert order.index(("B", "DML")) < order.index(("B", "COMMIT")) < order.index(("A", "BEGIN IMMEDIATE")), order
    assert not a_conn.in_transaction

    observer = LocalSQLDocStore(path)
    try:
        row = observer.get_source("source")
        assert row["text"] == "latest" and row["metadata"] == {"pack_id": "pack"}
        state = observer.read_source_state_exact("source")
        assert state is not None and state.complete is True
        assert state.text_digest == strict_utf8_digest("latest")
        _source, helper, fts = _state_rows(observer, "source")
        assert len(helper) == 1
        if observer._fts_ok:
            assert fts == [("source", "latest")]
    finally:
        observer.close()
        store_a.close()
        store_b.close()


def test_scoped_exact_reader_reads_source_and_helper_in_one_statement(tmp_path):
    """#516 F2 twin of the PG snapshot test. The reader thread traces its own
    connection. If the product reader issues a second source or helper SELECT, the
    trace waits there until the writer thread has committed the new pack and the
    complete state. A one-statement reader never reaches that point, so the writer
    runs after the read. The reader must return the whole old version from one
    statement, and the second call must return the whole new version."""
    from opencrab.stores._source_integrity import SourceCopyState, strict_utf8_digest
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "snapshot.db"))
    store.write_source_copy(
        "source", "body", {"pack_id": "old-pack"},
        SourceCopyState("sqlite", "source", "body", strict_utf8_digest("body"), False),
    )
    statements: list[str] = []
    writer_go = threading.Event()
    writer_done = threading.Event()
    results: dict[str, object] = {}
    errors: list[BaseException] = []
    connections: dict[str, object] = {}  # 끝난 스레드의 연결은 사라지므로 객체를 쥐고 견준다(#1450).

    def trace(sql: str) -> None:
        text = " ".join(sql.split())
        if text.startswith("SELECT") and ("doc_sources" in text or "doc_source_integrity" in text):
            statements.append(text)
            if len(statements) >= 2:
                writer_go.set()
                assert writer_done.wait(5), "the writer did not commit"

    def reader() -> None:
        try:
            conn = store._conn
            connections["reader"] = conn
            conn.set_trace_callback(trace)
            try:
                results["old"] = store.get_source_scoped_exact("source", ["old-pack", "new-pack"])
            finally:
                conn.set_trace_callback(None)
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors.append(exc)
            writer_go.set()

    def writer() -> None:
        try:
            assert writer_go.wait(10)
            connections["writer"] = store._conn
            store.upsert_source("source", "body", {"pack_id": "new-pack"})
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors.append(exc)
        finally:
            writer_done.set()

    started: list[threading.Thread] = []
    reader_thread: threading.Thread | None = None
    writer_thread: threading.Thread | None = None
    try:
        writer_thread = threading.Thread(target=writer)
        writer_thread.start()
        started.append(writer_thread)
        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        started.append(reader_thread)
        reader_thread.join(15)
        writer_go.set()
        writer_thread.join(15)
        assert errors == [], errors
        assert connections["reader"] is not connections["writer"], "the two threads use two connections"
        assert len(statements) == 1, statements
        old = results["old"]
        assert old is not None
        assert (old["metadata"]["pack_id"], old["_source_classification"]["complete"]) == ("old-pack", False)
        new = store.get_source_scoped_exact("source", ["old-pack", "new-pack"])
        assert new is not None
        assert (new["metadata"]["pack_id"], new["_source_classification"]["complete"]) == ("new-pack", True)
    finally:
        # Release the events, join only the threads that started, check that none is
        # alive, and close the store only then. A live thread keeps its connection.
        writer_go.set()
        writer_done.set()
        for thread in started:
            thread.join(5)
        alive = [thread for thread in started if thread.is_alive()]
        if not alive:
            store.close()
    assert not alive, "a test thread is still alive; the store was left open"


def test_delete_failure_rolls_back_source_helper_and_fts(store):
    """#516 G4: one failing statement leaves source, helper and FTS rows as they were."""
    if not store._fts_ok:
        pytest.skip("SQLite FTS5 is not available in this build")
    store.upsert_source("s1", "body one", {"pack_id": "pack"})
    store.upsert_source("s2", "body two", {"pack_id": "pack"})
    before = (_state_rows(store, "s1"), _state_rows(store, "s2"))
    assert all(all(part for part in rows) for rows in before)

    real_conn = store._conn

    class _FailFts:
        def execute(self, sql, params=()):
            if "DELETE FROM doc_sources_fts" in sql:
                raise RuntimeError("forced FTS delete failure")
            return real_conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(real_conn, name)

    store._local.conn = _FailFts()
    try:
        with pytest.raises(RuntimeError, match="forced FTS delete failure"):
            store.delete_sources_with_state(["s1", "s2"])
    finally:
        store._local.conn = real_conn

    assert (_state_rows(store, "s1"), _state_rows(store, "s2")) == before


def test_delete_removes_source_helper_and_fts_together(store):
    store.upsert_source("s1", "body one", {"pack_id": "pack"})
    store.upsert_source("s2", "body two", {"pack_id": "pack"})

    assert store.delete_sources_with_state(["s1"]) == 1

    assert _state_rows(store, "s1") == ([], [], [])
    source, helper, fts = _state_rows(store, "s2")
    assert source and helper and (fts or not store._fts_ok)


class TestInit:
    def test_init_creates_db_file(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        db_path = str(tmp_path / "doc_store.db")
        LocalSQLDocStore(db_path)
        import os

        assert os.path.exists(db_path)

    def test_available_true_on_init(self, store):
        assert store.available is True

    def test_ping_returns_true(self, store):
        assert store.ping() is True

    def test_wal_mode_enabled(self, store):
        row = store._conn.execute("PRAGMA journal_mode").fetchone()
        assert row[0] == "wal"

    def test_available_false_on_bad_path(self):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        # A path whose parent directory does not exist cannot be created.
        store = LocalSQLDocStore("/nonexistent_dir_xyz/subdir/doc.db")
        assert store.available is False

    def test_ping_false_when_unavailable(self):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        store = LocalSQLDocStore("/nonexistent_dir_xyz/subdir/doc.db")
        assert store.ping() is False


# ---------------------------------------------------------------------------
# Node document operations
# ---------------------------------------------------------------------------


class TestNodeDoc:
    def test_upsert_node_doc_stores_doc(self, store):
        store.upsert_node_doc("s1", "Person", "alice", {"name": "Alice"})
        doc = store.get_node_doc("s1", "alice")
        assert doc is not None
        assert doc["node_id"] == "alice"
        assert doc["properties"]["name"] == "Alice"

    def test_upsert_node_doc_overwrites_on_conflict(self, store):
        store.upsert_node_doc("s1", "Person", "alice", {"name": "Alice"})
        store.upsert_node_doc("s1", "Person", "alice", {"name": "Alice Updated"})
        doc = store.get_node_doc("s1", "alice")
        assert doc["properties"]["name"] == "Alice Updated"

    def test_get_node_doc_returns_none_for_missing(self, store):
        result = store.get_node_doc("s1", "nonexistent")
        assert result is None

    def test_get_node_doc_returns_correct_doc(self, store):
        store.upsert_node_doc("space_a", "Concept", "c1", {"title": "Foo"})
        doc = store.get_node_doc("space_a", "c1")
        assert doc["space"] == "space_a"
        assert doc["node_type"] == "Concept"
        assert doc["node_id"] == "c1"
        assert doc["properties"]["title"] == "Foo"
        assert "updated_at" in doc

    def test_upsert_node_doc_updated_at_refreshed(self, store):
        store.upsert_node_doc("s1", "T", "n1", {"v": 1})
        doc1 = store.get_node_doc("s1", "n1")
        time.sleep(0.01)  # ensure clock advances
        store.upsert_node_doc("s1", "T", "n1", {"v": 2})
        doc2 = store.get_node_doc("s1", "n1")
        assert doc2["updated_at"] >= doc1["updated_at"]

    def test_upsert_node_doc_returns_stored_properties(self, store):
        props = {"x": 1, "y": [1, 2, 3]}
        store.upsert_node_doc("s1", "T", "n2", props)
        doc = store.get_node_doc("s1", "n2")
        assert doc["properties"] == props

    def test_get_node_doc_marks_corrupted_properties_instead_of_coercing(self, store):
        """#402 클러스터 C(항목34, `_row_to_node`): 손상된(비객체) JSON을 조용히
        `{}`로 치환하지 않고, 행은 그대로 돌려주되 `property_decode_error`로
        마킹한다. design.md §12 관례대로 `"[1, 2, 3]"`을 손상 fixture로 쓴다."""
        store.upsert_node_doc("s1", "T", "n1", {"placeholder": True})
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:properties"
            " WHERE space=:space AND node_id=:node_id",
            {"properties": "[1, 2, 3]", "space": "s1", "node_id": "n1"},
        )

        doc = store.get_node_doc("s1", "n1")

        assert doc is not None
        assert doc["properties"] == {}
        assert doc["property_decode_error"] is True

    def test_list_nodes_marks_only_the_corrupted_row(self, store):
        """같은 손상을 `list_nodes`(다중 행 응답, 클러스터 C) 경로로도 확인 —
        정상 행은 마킹 없이, 손상 행만 마킹된 채 둘 다 생존한다."""
        store.upsert_node_doc("s1", "T", "good", {"ok": True})
        store.upsert_node_doc("s1", "T", "bad", {"placeholder": True})
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:properties"
            " WHERE space=:space AND node_id=:node_id",
            {"properties": "[1, 2, 3]", "space": "s1", "node_id": "bad"},
        )

        by_id = {n["node_id"]: n for n in store.list_nodes(space="s1", limit=100)}

        assert set(by_id) == {"good", "bad"}
        assert "property_decode_error" not in by_id["good"]
        assert by_id["bad"]["property_decode_error"] is True


# ---------------------------------------------------------------------------
# get_node_docs_by_id (issue #317, 승격 적용 시점 재확인)
# ---------------------------------------------------------------------------


class TestGetNodeDocsById:
    def test_returns_empty_list_for_missing_node_id(self, store):
        assert store.get_node_docs_by_id("nonexistent") == []

    def test_returns_single_row(self, store):
        store.upsert_node_doc("space_a", "Concept", "c1", {"title": "Foo"})
        rows = store.get_node_docs_by_id("c1")
        assert len(rows) == 1
        assert rows[0]["space"] == "space_a"
        assert rows[0]["node_type"] == "Concept"
        assert rows[0]["properties"] == {"title": "Foo"}

    def test_returns_all_rows_across_spaces(self, store):
        store.upsert_node_doc("space_a", "Concept", "shared", {"x": 1})
        store.upsert_node_doc("space_b", "Concept", "shared", {"x": 2})
        rows = store.get_node_docs_by_id("shared")
        spaces = {row["space"] for row in rows}
        assert spaces == {"space_a", "space_b"}

    def test_non_dict_properties_preserved_not_coerced_to_empty_dict(self, store):
        """#317 이중검증 2라운드 FAIL 반영: _row_to_node()/_as_dict() 를
        재사용하면 비딕셔너리 원시값이 조용히 {} 로 치환된다. 저수준 SQL
        로 properties 컬럼에 JSON 리스트 문자열을 직접 넣어, 이 메서드가
        그 값을 파싱된 리스트 그대로(딕셔너리로 치환하지 않고) 돌려줌을
        확인한다."""
        store.upsert_node_doc("s1", "T", "n1", {"placeholder": True})
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:properties"
            " WHERE space=:space AND node_id=:node_id",
            {"properties": "[1, 2]", "space": "s1", "node_id": "n1"},
        )

        rows = store.get_node_docs_by_id("n1")

        assert len(rows) == 1
        assert rows[0]["properties"] == [1, 2]
        assert rows[0]["properties"] != {}

    def test_malformed_json_preserved_as_raw_string_not_coerced(self, store):
        """같은 반례의 다른 모양: JSON 파싱 자체가 실패하는 값(닫히지 않은
        중괄호)도 {} 로 치환하지 않고 원본 문자열 그대로 돌려준다."""
        drop_document_indexes(store._conn)
        store.upsert_node_doc("s1", "T", "n1", {"placeholder": True})
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:properties"
            " WHERE space=:space AND node_id=:node_id",
            {"properties": "{not valid json", "space": "s1", "node_id": "n1"},
        )

        rows = store.get_node_docs_by_id("n1")

        assert len(rows) == 1
        assert rows[0]["properties"] == "{not valid json"
        assert rows[0]["properties"] != {}


# ---------------------------------------------------------------------------
# create_node_doc_if_absent (issue #317)
# ---------------------------------------------------------------------------


class TestCreateNodeDocIfAbsent:
    def test_creates_when_absent(self, store):
        result = store.create_node_doc_if_absent("s1", "Person", "alice", {"name": "Alice"})
        assert result == "created"
        doc = store.get_node_doc("s1", "alice")
        assert doc["node_type"] == "Person"
        assert doc["properties"] == {"name": "Alice"}

    def test_reports_exists_and_does_not_overwrite(self, store):
        store.upsert_node_doc("s1", "Person", "alice", {"name": "Alice"})
        result = store.create_node_doc_if_absent("s1", "Person", "alice", {"name": "SHOULD_NOT_LAND"})
        assert result == "exists"
        doc = store.get_node_doc("s1", "alice")
        assert doc["properties"] == {"name": "Alice"}

    def test_same_node_id_different_space_is_independent(self, store):
        store.upsert_node_doc("s1", "Person", "alice", {"name": "s1 alice"})
        result = store.create_node_doc_if_absent("s2", "Person", "alice", {"name": "s2 alice"})
        assert result == "created"
        assert store.get_node_doc("s1", "alice")["properties"] == {"name": "s1 alice"}
        assert store.get_node_doc("s2", "alice")["properties"] == {"name": "s2 alice"}


# ---------------------------------------------------------------------------
# iter_node_identities (issue #317)
# ---------------------------------------------------------------------------


class TestIterNodeIdentities:
    def test_yields_all_identity_triples(self, store):
        store.upsert_node_doc("s1", "Person", "alice", {"name": "Alice"})
        store.upsert_node_doc("s1", "Person", "bob", {"name": "Bob"})
        store.upsert_node_doc("s2", "Concept", "c1", {})
        result = sorted(store.iter_node_identities())
        assert result == [
            ("s1", "alice", "Person"),
            ("s1", "bob", "Person"),
            ("s2", "c1", "Concept"),
        ]

    def test_streams_across_multiple_pages_without_duplicates_or_gaps(self, store):
        """batch_size smaller than the row count forces keyset pagination
        (issue #317 6절): this proves the loop advances past the last page's
        final key instead of re-fetching the same page forever or skipping a
        row at a page boundary."""
        for i in range(23):
            store.upsert_node_doc("s1", "T", f"n{i:03d}", {"i": i})
        result = list(store.iter_node_identities(batch_size=5))
        node_ids = [node_id for _space, node_id, _type in result]
        assert len(node_ids) == 23
        assert len(set(node_ids)) == 23
        assert sorted(node_ids) == [f"n{i:03d}" for i in range(23)]

    def test_filters_by_space(self, store):
        store.upsert_node_doc("s1", "T", "a", {})
        store.upsert_node_doc("s2", "T", "b", {})
        result = list(store.iter_node_identities(space="s1"))
        assert result == [("s1", "a", "T")]

    def test_empty_store_yields_nothing(self, store):
        assert list(store.iter_node_identities()) == []

    def test_batch_size_zero_or_negative_yields_nothing(self, store):
        store.upsert_node_doc("s1", "T", "a", {})
        assert list(store.iter_node_identities(batch_size=0)) == []
        assert list(store.iter_node_identities(batch_size=-1)) == []



# ---------------------------------------------------------------------------
# list_nodes
# ---------------------------------------------------------------------------


class TestListNodes:
    def _seed(self, store, space: str, count: int, prefix: str = "n") -> None:
        for i in range(count):
            store.upsert_node_doc(space, "T", f"{prefix}{i}", {"i": i})

    def test_list_nodes_returns_all_when_no_space_filter(self, store):
        self._seed(store, "s1", 3)
        self._seed(store, "s2", 2)
        result = store.list_nodes(limit=100)
        assert len(result) == 5

    def test_list_nodes_filters_by_space(self, store):
        self._seed(store, "s1", 3)
        self._seed(store, "s2", 2)
        result = store.list_nodes(space="s1", limit=100)
        assert len(result) == 3
        assert all(r["space"] == "s1" for r in result)

    def test_list_nodes_respects_limit(self, store):
        self._seed(store, "s1", 10)
        result = store.list_nodes(limit=5)
        assert len(result) == 5

    def test_list_nodes_empty_store_returns_empty(self, store):
        result = store.list_nodes()
        assert result == []

    def test_list_nodes_limit_equals_total(self, store):
        self._seed(store, "s1", 3)
        result = store.list_nodes(limit=3)
        assert len(result) == 3

    def test_list_nodes_limit_exceeds_total(self, store):
        self._seed(store, "s1", 2)
        result = store.list_nodes(limit=1000)
        assert len(result) == 2

    def test_list_nodes_multiple_spaces(self, store):
        self._seed(store, "alpha", 4, "a")
        self._seed(store, "beta", 6, "b")
        assert len(store.list_nodes(space="alpha", limit=100)) == 4
        assert len(store.list_nodes(space="beta", limit=100)) == 6
        assert len(store.list_nodes(limit=100)) == 10

    def test_list_nodes_limit_zero_returns_empty(self, store):
        """issue #120 follow-up: 0 rows requested must mean 0 rows back."""
        self._seed(store, "s1", 3)
        assert store.list_nodes(limit=0) == []

    def test_list_nodes_negative_limit_returns_empty(self, store):
        """SQLite maps a bound ``LIMIT -1`` to "no limit" -- without the
        guard this would return all 3 rows instead of []."""
        self._seed(store, "s1", 3)
        assert store.list_nodes(limit=-1) == []

    def _set_updated_at(self, store, node_id: str, iso_ts: str) -> None:
        """Force a specific ``updated_at`` so ordering/selection is controlled
        deterministically in tests, rather than relying on ``datetime.now()``
        call-to-call drift."""
        store._conn.execute(
            "UPDATE doc_nodes SET updated_at=? WHERE node_id=?", (iso_ts, node_id)
        )
        store._conn.commit()

    def test_list_nodes_orders_by_updated_at_desc(self, store):
        """#63: no ORDER BY meant an under-cap LIMIT picked an arbitrary
        (physical-order) subset. The cap must pick deterministically, and
        recency ordering is what keeps the most recently changed rows
        searchable once the corpus exceeds the cap."""
        self._seed(store, "s1", 20)
        for i in range(20):
            self._set_updated_at(store, f"n{i}", f"2026-01-01T00:00:{i:02d}")

        # Cap below the corpus size: only the 10 most recently updated rows.
        result = store.list_nodes(limit=10)
        ids = [r["node_id"] for r in result]
        assert ids == [f"n{i}" for i in range(19, 9, -1)]

        # Selection is stable/deterministic across repeated calls.
        assert [r["node_id"] for r in store.list_nodes(limit=10)] == ids

    def test_list_nodes_cap_picks_up_newly_updated_row(self, store):
        """A row outside the cap window becomes visible again once it's the
        most recently updated — the whole point of ordering by recency."""
        self._seed(store, "s1", 20)
        for i in range(20):
            self._set_updated_at(store, f"n{i}", f"2026-01-01T00:00:{i:02d}")

        assert "n5" not in [r["node_id"] for r in store.list_nodes(limit=10)]
        self._set_updated_at(store, "n5", "2026-01-02T00:00:00")
        assert "n5" in [r["node_id"] for r in store.list_nodes(limit=10)]

    def test_list_nodes_tie_break_is_deterministic_at_cap_boundary(self, store):
        """codex P2 (#63 follow-up): a batch load / migration commonly gives
        many rows the exact same updated_at. If several of those tied rows
        straddle the cap boundary, ORDER BY updated_at DESC alone leaves
        their relative order unspecified by the SQL standard — repeated
        calls (or a rebuild after a physical reorg) could pick a different
        subset each time, resurrecting the non-determinism this whole PR
        exists to remove. (space, node_id) is the PK, so adding it as a
        tie-breaker guarantees a total order."""
        # 15 rows, all with the SAME updated_at, cap=10: without a
        # tie-breaker, which 10 of the 15 tied rows come back is undefined.
        # Zero-padded ids so lexicographic (space, node_id) order == numeric
        # order, keeping the expected-winners assertion below unambiguous.
        for i in range(15):
            store.upsert_node_doc("s1", "T", f"n{i:02d}", {"i": i})
            self._set_updated_at(store, f"n{i:02d}", "2026-01-01T00:00:00")

        first = [r["node_id"] for r in store.list_nodes(limit=10)]
        for _ in range(5):
            assert [r["node_id"] for r in store.list_nodes(limit=10)] == first

        # (space, node_id) ASC tie-break: lowest node_ids win the tie.
        assert first == [f"n{i:02d}" for i in range(10)]


# ---------------------------------------------------------------------------
# bm25_fingerprint
# ---------------------------------------------------------------------------


class TestBm25Fingerprint:
    """#63: the fingerprint must reflect the WHOLE table, independent of any
    cap. A capped COUNT pins at exactly the cap once the corpus exceeds it,
    so a change to a row outside the cap's selection would otherwise never
    be observed."""

    def _seed(self, store, space: str, count: int, prefix: str = "n") -> None:
        for i in range(count):
            store.upsert_node_doc(space, "T", f"{prefix}{i}", {"i": i})

    def _set_updated_at(self, store, node_id: str, iso_ts: str) -> None:
        store._conn.execute(
            "UPDATE doc_nodes SET updated_at=? WHERE node_id=?", (iso_ts, node_id)
        )
        store._conn.commit()

    def test_fingerprint_ignores_the_cap(self, store):
        self._seed(store, "s1", 20)
        # A tiny cap must not change the reported fingerprint: it always
        # reflects all 20 rows, not the capped subset.
        assert store.bm25_fingerprint(limit=5) == store.bm25_fingerprint(limit=50000)
        assert store.bm25_fingerprint(limit=5)[0] == 20

    def test_fingerprint_changes_when_row_outside_cap_is_updated(self, store):
        """Reproduces the verifier's finding: with a small cap, updating a
        node outside the first N physical/ordered rows must still move the
        fingerprint, because the fingerprint is no longer capped at all."""
        self._seed(store, "s1", 20)
        for i in range(20):
            self._set_updated_at(store, f"n{i}", f"2026-01-01T00:00:{i:02d}")

        cap = 10
        assert "n5" not in [r["node_id"] for r in store.list_nodes(limit=cap)]

        fp_before = store.bm25_fingerprint(limit=cap)
        self._set_updated_at(store, "n5", "2026-01-02T00:00:00")
        fp_after = store.bm25_fingerprint(limit=cap)

        assert fp_before != fp_after
        # Count doesn't change (no insert/delete) — the max timestamp does.
        assert fp_before[0] == fp_after[0] == 20
        assert fp_after[1] != fp_before[1]

    def test_fingerprint_count_reflects_deletes_outside_cap(self, store):
        """A capped COUNT would stay pinned at the cap after a delete outside
        the selected window; the whole-table COUNT must not."""
        self._seed(store, "s1", 20)
        for i in range(20):
            self._set_updated_at(store, f"n{i}", f"2026-01-01T00:00:{i:02d}")

        cap = 10
        assert "n5" not in [r["node_id"] for r in store.list_nodes(limit=cap)]
        fp_before = store.bm25_fingerprint(limit=cap)
        store.delete_node_doc("s1", "n5")
        fp_after = store.bm25_fingerprint(limit=cap)
        assert fp_after[0] == fp_before[0] - 1


# ---------------------------------------------------------------------------
# delete_node_doc
# ---------------------------------------------------------------------------


class TestDeleteNodeDoc:
    def test_delete_node_doc_returns_true(self, store):
        store.upsert_node_doc("s1", "T", "d1", {})
        assert store.delete_node_doc("s1", "d1") is True

    def test_delete_node_doc_missing_returns_false(self, store):
        assert store.delete_node_doc("s1", "does_not_exist") is False

    def test_delete_node_doc_removes_from_list(self, store):
        store.upsert_node_doc("s1", "T", "x1", {})
        store.upsert_node_doc("s1", "T", "x2", {})
        store.delete_node_doc("s1", "x1")
        ids = [r["node_id"] for r in store.list_nodes(limit=100)]
        assert "x1" not in ids
        assert "x2" in ids


# ---------------------------------------------------------------------------
# Source operations
# ---------------------------------------------------------------------------


class TestSource:
    def test_upsert_source_stores_source(self, store):
        store.upsert_source("src1", "hello world", {"user_id": "u1"})
        src = store.get_source("src1")
        assert src is not None
        assert src["source_id"] == "src1"
        assert src["text"] == "hello world"
        assert src["metadata"]["user_id"] == "u1"
        assert "ingested_at" in src

    def test_get_source_returns_none_for_missing(self, store):
        assert store.get_source("nope") is None

    def test_list_sources_respects_limit(self, store):
        for i in range(10):
            store.upsert_source(f"s{i}", f"text {i}", {})
        result = store.list_sources(limit=3)
        assert len(result) == 3

    def test_upsert_source_overwrites_existing(self, store):
        store.upsert_source("src1", "original", {"v": 1})
        store.upsert_source("src1", "updated", {"v": 2})
        src = store.get_source("src1")
        assert src["text"] == "updated"
        assert src["metadata"]["v"] == 2

    def test_list_sources_empty_returns_empty(self, store):
        assert store.list_sources() == []

    def test_list_sources_limit_zero_returns_empty(self, store):
        store.upsert_source("s0", "text", {})
        assert store.list_sources(limit=0) == []

    def test_list_sources_negative_limit_returns_empty(self, store):
        store.upsert_source("s0", "text", {})
        assert store.list_sources(limit=-1) == []

    def test_get_source_marks_corrupted_metadata_instead_of_coercing(self, store):
        """#402 클러스터 C(항목35, `_row_to_source`): 손상된 metadata를 `{}`로
        치환하지 않고 행을 그대로 돌려주되 `property_decode_error`로 마킹한다."""
        store.upsert_source("src1", "hello world", {"user_id": "u1"})
        store._exec_write(
            f"UPDATE {store._table('doc_sources')} SET metadata=:metadata"
            " WHERE source_id=:source_id",
            {"metadata": "[1, 2, 3]", "source_id": "src1"},
        )

        src = store.get_source("src1")

        assert src is not None
        assert src["metadata"] == {}
        assert src["property_decode_error"] is True


# ---------------------------------------------------------------------------
# issue #139: keyword_search's guard-ORDER defect. The old single guard line
# (``if not self._available or not self._fts_ok or not self._conn: return
# []``) evaluated ``self._conn`` -- which lazily creates a fresh thread's
# connection via ``_new_conn()`` (WAL/synchronous PRAGMAs) -- BEFORE the
# ``pack_ids``/``limit`` check that is supposed to guarantee no query is
# issued at all. The fix splits the guard into three sequential lines, with
# ``pack_ids``/``limit`` checked ahead of the ``self._conn`` access.
#
# ``sqlite3.Connection`` is an immutable C type (can't monkeypatch its
# ``execute`` -- see ``_FTSFailProxy``'s docstring below and
# ``_sqlite_base.py``'s ``_exec`` docstring for the same limitation), so
# these tests instead spy on ``_new_conn()`` itself -- the method whose
# PRAGMA side effects are the thing the guard-order fix must prevent from
# running at all on a fresh thread. Setting ``store._local.conn = None``
# reproduces "fresh thread, no connection yet" on the current thread without
# needing an actual ``threading.Thread``.
# ---------------------------------------------------------------------------


class TestKeywordSearchLimitContract:
    def test_limit_zero_returns_empty_list(self, store):
        store.upsert_source("s0", "keyword text", {"pack_id": "packA"})
        assert store.keyword_search("keyword", pack_ids=["packA"], limit=0) == []

    def test_negative_limit_returns_empty_list(self, store):
        store.upsert_source("s0", "keyword text", {"pack_id": "packA"})
        assert store.keyword_search("keyword", pack_ids=["packA"], limit=-1) == []

    def test_empty_pack_ids_returns_empty_list(self, store):
        store.upsert_source("s0", "keyword text", {"pack_id": "packA"})
        assert store.keyword_search("keyword", pack_ids=[], limit=20) == []

    def test_limit_zero_on_a_fresh_thread_never_creates_a_connection(self, store, monkeypatch):
        """The instrumentation itself, not a formality: this is the sole
        proof that the guard-order fix actually prevents ``_new_conn()``
        from running on a fresh thread's first call -- if the guard were
        reordered back after the ``self._conn`` access, this test would
        catch it (verified by mutation: temporarily reverting the guard
        order makes ``new_conn_calls`` go from 0 to 1)."""
        new_conn_calls = []
        real_new_conn = store._new_conn
        monkeypatch.setattr(store, "_new_conn", lambda: (new_conn_calls.append(1), real_new_conn())[1])
        store._local.conn = None  # simulate a fresh thread: no connection yet

        assert store.keyword_search("keyword", pack_ids=["packA"], limit=0) == []
        assert new_conn_calls == []

    def test_negative_limit_on_a_fresh_thread_never_creates_a_connection(self, store, monkeypatch):
        new_conn_calls = []
        real_new_conn = store._new_conn
        monkeypatch.setattr(store, "_new_conn", lambda: (new_conn_calls.append(1), real_new_conn())[1])
        store._local.conn = None

        assert store.keyword_search("keyword", pack_ids=["packA"], limit=-1) == []
        assert new_conn_calls == []

    def test_empty_pack_ids_on_a_fresh_thread_never_creates_a_connection(self, store, monkeypatch):
        new_conn_calls = []
        real_new_conn = store._new_conn
        monkeypatch.setattr(store, "_new_conn", lambda: (new_conn_calls.append(1), real_new_conn())[1])
        store._local.conn = None

        assert store.keyword_search("keyword", pack_ids=[], limit=20) == []
        assert new_conn_calls == []

    def test_the_spy_is_not_a_dead_mock_a_real_call_does_create_a_connection(self, store, monkeypatch):
        """Negative control for the three tests above: with a valid,
        non-empty ``pack_ids`` and a positive ``limit`` on a fresh thread,
        the same spy DOES observe a ``_new_conn()`` call -- proving the spy
        actually intercepts, rather than being wired to something that never
        fires either way.

        #814: a real call opens two connections on a fresh thread, the thread
        connection and the FTS read connection of that thread."""
        store.upsert_source("s0", "keyword text", {"pack_id": "packA"})
        new_conns = []
        real_new_conn = store._new_conn
        monkeypatch.setattr(store, "_new_conn", lambda: (new_conns.append(real_new_conn()), new_conns[-1])[1])
        store._local.conn = None  # simulate a fresh thread: no connection yet
        store._fts_read.holder = None

        assert store.keyword_search("keyword", pack_ids=["packA"], limit=20)
        assert new_conns == [store._local.conn, store._fts_read.holder.conn]


class _FTSFailProxy:
    """sqlite3.Connection is an immutable C type (can't monkeypatch its
    execute directly), so this thin proxy stands in for the thread-local
    connection to force the FTS5 INSERT to fail while delegating everything
    else to the real connection — including commit()/rollback(), so the
    real connection's transaction state is what gets asserted on."""

    def __init__(self, real: sqlite3.Connection, fail_marker: str = "INSERT INTO doc_sources_fts") -> None:
        self._real = real
        self._fail_marker = fail_marker

    @property
    def in_transaction(self) -> bool:
        return self._real.in_transaction

    def _check(self, sql: str) -> None:
        if self._fail_marker in sql:
            raise sqlite3.OperationalError("forced failure: " + self._fail_marker)

    def execute(self, sql, params=None):
        self._check(sql)
        return self._real.execute(sql) if params is None else self._real.execute(sql, params)

    def executemany(self, sql, params_list):
        return self._real.executemany(sql, params_list)

    def commit(self):
        return self._real.commit()

    def rollback(self):
        return self._real.rollback()


class TestUpsertSourceTransaction:
    """Issue #79: upsert_source used to write doc_sources via
    super().upsert_source() (its own commit), then sync doc_sources_fts in a
    SEPARATE commit. A failure in the FTS step left doc_sources committed but
    doc_sources_fts not — permanently inconsistent, and no rollback could fix
    it because the doc_sources commit had already happened. Now both writes
    share one _exec_write_many transaction."""

    def test_fts_failure_rolls_back_doc_sources_too(self, store):
        store.upsert_source("keep", "baseline, unrelated", {})
        real_conn = store._conn
        store._local.conn = _FTSFailProxy(real_conn)
        try:
            with pytest.raises(sqlite3.OperationalError):
                store.upsert_source("src1", "hello world", {})
        finally:
            store._local.conn = real_conn
        # doc_sources rolled back together with the FTS failure, not left as
        # an orphaned commit inconsistent with the (also-absent) FTS row.
        assert store.get_source("src1") is None
        assert store.get_source("keep") is not None

    def test_later_write_does_not_smuggle_in_failed_upsert(self, store):
        real_conn = store._conn
        store._local.conn = _FTSFailProxy(real_conn)
        try:
            with pytest.raises(sqlite3.OperationalError):
                store.upsert_source("src1", "hello world", {})
        finally:
            store._local.conn = real_conn
        # unrelated, independent successful write on the same thread connection
        store.upsert_source("src2", "second", {})
        assert store.get_source("src1") is None
        assert store.get_source("src2") is not None


class TestFtsBootstrapRollback:
    """Issue #79 adversarial-verification follow-up: _init_db's FTS5
    bootstrap (CREATE VIRTUAL TABLE + one-time backfill INSERT) commits
    unconditionally on success, but unlike the core DDL block it does NOT
    make the store unavailable on failure (_fts_ok just goes False) — so the
    store keeps accepting writes afterward on the same thread connection.

    NOTE on what actually rolls back: CREATE VIRTUAL TABLE is DDL — Python's
    sqlite3 module does not open an implicit transaction ahead of DDL (only
    ahead of DML), so it autocommits immediately regardless of _tx() and
    stays created (harmless: IF NOT EXISTS makes re-running it a no-op). The
    real risk _tx() closes is the backfill INSERT (DML): before this fix, a
    mid-INSERT failure left that statement's implicit transaction open with
    no commit/rollback, and the NEXT successful write's commit() on the same
    connection would confirm it. _tx()'s except-clause rollback() now closes
    that transaction unconditionally on any failure in the block.

    REPRO NOTE: a Python-level proxy that raises BEFORE delegating to the
    real sqlite3 connection never reaches the engine, so it never actually
    opens sqlite3's implicit transaction — asserting rollback happened would
    trivially pass even with no rollback() call at all (that was the exact
    gap an adversarial review caught in an earlier version of this test).
    This test instead corrupts a real FTS5 shadow table
    (``doc_sources_fts_docsize``, one of the internal tables FTS5 itself
    creates to track per-row bookkeeping) so ``COUNT(*)`` — a plain read —
    still succeeds and the backfill branch is taken, but the backfill INSERT
    genuinely fails INSIDE SQLite's engine ("SQL logic error", confirmed
    empirically), which is a real step-time failure and therefore DOES open
    sqlite3's implicit transaction before failing — the same class of
    failure a real disk/constraint error would cause in production."""

    def test_backfill_failure_leaves_no_dangling_transaction(self, store):
        real_conn = store._conn
        # Two source rows inserted directly (bypassing upsert_source, so
        # doc_sources_fts is never synced) — matches the legacy-DB state the
        # one-time backfill branch (n_fts == 0 and n_src > 0) exists to fix.
        real_conn.execute(
            "INSERT INTO doc_sources VALUES ('s1', 'hello world', '{}', '2020-01-01')"
        )
        real_conn.execute(
            "INSERT INTO doc_sources VALUES ('s2', 'second row', '{}', '2020-01-01')"
        )
        real_conn.commit()
        real_conn.execute("DROP TABLE doc_sources_fts_docsize")
        real_conn.commit()
        assert real_conn.in_transaction is False  # clean baseline before the repro

        store._init_db()  # re-run bootstrap; backfill INSERT fails for real

        assert store._fts_ok is False
        # _tx()'s rollback() closed the transaction the failed INSERT
        # genuinely opened inside SQLite — not left dangling for a later
        # write's commit() to sweep up.
        assert real_conn.in_transaction is False

        # a normal unrelated write on the same thread still commits cleanly
        # and only itself — nothing from the failed backfill is smuggled in.
        store.upsert_node_doc("s", "T", "n1", {})
        assert store.get_node_doc("s", "n1") is not None


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


class TestAuditLog:
    def test_log_event_stores_event(self, store):
        store.log_event("create", "u1", {"node": "n1"})
        log = store.get_audit_log(limit=10)
        assert len(log) == 1
        assert log[0]["event_type"] == "create"
        assert log[0]["subject_id"] == "u1"
        assert log[0]["details"]["node"] == "n1"

    def test_log_event_returns_event_id(self, store):
        eid = store.log_event("update", None, {})
        assert isinstance(eid, str)
        assert len(eid) == 36  # uuid4 string length

    def test_get_audit_log_sorted_desc(self, store):
        for i in range(5):
            store.log_event("ev", None, {"i": i})
            time.sleep(0.005)  # ensure distinct timestamps
        log = store.get_audit_log(limit=10)
        timestamps = [e["timestamp"] for e in log]
        assert timestamps == sorted(timestamps, reverse=True)

    def test_get_audit_log_filter_by_event_type(self, store):
        store.log_event("login", "u1", {})
        store.log_event("logout", "u1", {})
        store.log_event("login", "u2", {})
        result = store.get_audit_log(limit=100, event_type="login")
        assert all(e["event_type"] == "login" for e in result)
        assert len(result) == 2

    def test_get_audit_log_limit(self, store):
        for _ in range(20):
            store.log_event("tick", None, {})
        result = store.get_audit_log(limit=5)
        assert len(result) == 5

    def test_get_audit_log_empty(self, store):
        assert store.get_audit_log() == []

    def test_get_audit_log_limit_zero_returns_empty(self, store):
        store.log_event("tick", None, {})
        assert store.get_audit_log(limit=0) == []

    def test_get_audit_log_negative_limit_returns_empty(self, store):
        store.log_event("tick", None, {})
        assert store.get_audit_log(limit=-1) == []

    def test_get_audit_log_marks_corrupted_details_instead_of_coercing(self, store):
        """#402 클러스터 C(항목36, `_row_to_audit`): 손상된 details를 `{}`로
        치환하지 않고 행을 그대로 돌려주되 `property_decode_error`로 마킹한다."""
        event_id = store.log_event("tick", "u1", {"n": 1})
        store._exec_write(
            f"UPDATE {store._table('audit_log')} SET details=:details"
            " WHERE event_id=:event_id",
            {"details": "[1, 2, 3]", "event_id": event_id},
        )

        log = store.get_audit_log(limit=10)

        assert len(log) == 1
        assert log[0]["details"] == {}
        assert log[0]["property_decode_error"] is True


# ---------------------------------------------------------------------------
# issue #82: json.dumps(...) without allow_nan=False let NaN/Infinity reach
# the properties/metadata/details columns unguarded, where SQLite's
# json_extract() family treats the row as malformed JSON. Every write method
# on this store must reject a non-finite float before anything is written.
# ---------------------------------------------------------------------------


class TestNonFiniteJsonRejection:
    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_upsert_node_doc_rejects_non_finite(self, store, bad_value):
        with pytest.raises(ValueError):
            store.upsert_node_doc("s1", "T", "n1", {"score": bad_value})
        assert store.get_node_doc("s1", "n1") is None

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_upsert_source_rejects_non_finite(self, store, bad_value):
        with pytest.raises(ValueError):
            store.upsert_source("src1", "text", {"score": bad_value})
        assert store.get_source("src1") is None

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_log_event_rejects_non_finite(self, store, bad_value):
        with pytest.raises(ValueError):
            store.log_event("create", "u1", {"score": bad_value})
        assert store.get_audit_log(limit=10) == []


# ---------------------------------------------------------------------------
# collection_stats
# ---------------------------------------------------------------------------


class TestCollectionStats:
    def test_collection_stats_returns_counts(self, store):
        store.upsert_node_doc("s1", "T", "n1", {})
        store.upsert_node_doc("s1", "T", "n2", {})
        store.upsert_source("src1", "text", {})
        store.log_event("ev", None, {})
        stats = store.collection_stats()
        assert stats["nodes"] == 2
        assert stats["sources"] == 1
        assert stats["audit_log"] == 1

    def test_collection_stats_empty_store(self, store):
        stats = store.collection_stats()
        assert stats == {"nodes": 0, "sources": 0, "audit_log": 0}


# ---------------------------------------------------------------------------
# Edge / boundary cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_large_properties_json(self, store):
        """1 MB+ properties dict stored and retrieved correctly."""
        big_props: dict[str, Any] = {f"key_{i}": "x" * 100 for i in range(10_000)}
        store.upsert_node_doc("s1", "T", "big", big_props)
        doc = store.get_node_doc("s1", "big")
        assert doc is not None
        assert len(doc["properties"]) == 10_000
        assert doc["properties"]["key_0"] == "x" * 100

    def test_unicode_properties(self, store):
        """Korean + emoji strings round-trip through SQLite without corruption."""
        props = {"label": "안녕하세요", "emoji": "🐙"}
        store.upsert_node_doc("s1", "T", "uni", props)
        doc = store.get_node_doc("s1", "uni")
        assert doc["properties"]["label"] == "안녕하세요"
        assert doc["properties"]["emoji"] == "🐙"

    def test_node_id_with_special_chars(self, store):
        """node_id containing '::' is OK."""
        store.upsert_node_doc("s1", "T", "space::node::extra", {"ok": True})
        doc = store.get_node_doc("s1", "space::node::extra")
        assert doc is not None
        assert doc["node_id"] == "space::node::extra"

    def test_concurrent_writes_thread_safe(self, store):
        """10 threads × 100 upserts should complete without errors."""
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for i in range(100):
                    store.upsert_node_doc("s1", "T", f"t{tid}_n{i}", {"tid": tid, "i": i})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(10)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert errors == [], f"Concurrent write errors: {errors}"
        stats = store.collection_stats()
        assert stats["nodes"] == 1000

    def test_close_and_reopen(self, tmp_path):
        """Data persists after close() + re-initialisation."""
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        db_path = str(tmp_path / "persist.db")
        s1 = LocalSQLDocStore(db_path)
        s1.upsert_node_doc("s1", "T", "persistent", {"v": 42})
        s1.close()

        s2 = LocalSQLDocStore(db_path)
        doc = s2.get_node_doc("s1", "persistent")
        assert doc is not None
        assert doc["properties"]["v"] == 42


# ---------------------------------------------------------------------------
# Unavailable store — all mutating / reading methods raise RuntimeError
# ---------------------------------------------------------------------------


class TestUnavailableStore:
    """Force _available=False to cover all RuntimeError guard branches."""

    @pytest.fixture
    def dead_store(self, tmp_path):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        s = LocalSQLDocStore(str(tmp_path / "dead.db"))
        # Simulate a store that initialised fine but became unavailable.
        s._available = False
        return s

    def test_upsert_node_doc_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.upsert_node_doc("s", "T", "n", {})

    def test_get_node_doc_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.get_node_doc("s", "n")

    def test_create_node_doc_if_absent_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.create_node_doc_if_absent("s", "T", "n", {})

    def test_iter_node_identities_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            list(dead_store.iter_node_identities())

    def test_list_nodes_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.list_nodes()

    def test_delete_node_doc_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.delete_node_doc("s", "n")

    def test_upsert_source_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.upsert_source("src", "text", {})

    def test_get_source_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.get_source("src")

    def test_list_sources_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.list_sources()

    def test_log_event_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.log_event("ev", None, {})

    def test_get_audit_log_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.get_audit_log()

    def test_collection_stats_raises(self, dead_store):
        with pytest.raises(RuntimeError, match="not available"):
            dead_store.collection_stats()

    def test_close_exception_path(self, tmp_path):
        """close() swallows exceptions raised by sqlite3.Connection.close()."""
        from unittest.mock import MagicMock

        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        s = LocalSQLDocStore(str(tmp_path / "ex.db"))
        mock_conn = MagicMock()
        mock_conn.close.side_effect = Exception("forced close error")
        # 스레드-로컬 커넥션 구조: close() 는 _all_conns 를 순회하며 각 커넥션을 닫는다.
        s._all_conns.append(mock_conn)
        # Should NOT raise — exception is swallowed silently.
        s.close()
        mock_conn.close.assert_called()


# ---------------------------------------------------------------------------
# count_malformed_properties (issue #415 design.md §8 last row) -- on-demand
# diagnostic, not on any hot read path.
# ---------------------------------------------------------------------------


class TestCountMalformedProperties:
    def test_zero_on_a_clean_store(self, store):
        store.upsert_node_doc("s1", "T", "n1", {"pack_id": "p1"})
        store.upsert_source("src1", "hello", {"pack_id": "p1"})

        assert store.count_malformed_properties() == {
            store._table("doc_nodes"): 0,
            store._table("doc_sources"): 0,
        }

    def test_counts_exactly_the_corrupted_rows_per_table(self, store):
        drop_document_indexes(store._conn)
        store.upsert_node_doc("s1", "T", "good", {"pack_id": "p1"})
        store.upsert_node_doc("s1", "T", "bad1", {"pack_id": "p1"})
        store.upsert_node_doc("s1", "T", "bad2", {"pack_id": "p1"})
        store.upsert_source("src_good", "hello", {"pack_id": "p1"})
        store.upsert_source("src_bad", "hello", {"pack_id": "p1"})
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:p"
            " WHERE space=:s AND node_id=:n",
            {"p": "not valid json {", "s": "s1", "n": "bad1"},
        )
        store._exec_write(
            f"UPDATE {store._table('doc_nodes')} SET properties=:p"
            " WHERE space=:s AND node_id=:n",
            {"p": "also not json [", "s": "s1", "n": "bad2"},
        )
        store._exec_write(
            f"UPDATE {store._table('doc_sources')} SET metadata=:m"
            " WHERE source_id=:id",
            {"m": "{broken", "id": "src_bad"},
        )

        counts = store.count_malformed_properties()
        assert counts == {
            store._table("doc_nodes"): 2,
            store._table("doc_sources"): 1,
        }
