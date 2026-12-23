"""거부한 쓰기 트랜잭션은 호출자의 트랜잭션을 남기고, 읽기 스냅숏은 어디서 끊겨도 닫힌다(#1066)."""

from __future__ import annotations

import contextlib
import json
import sqlite3

import pytest

from opencrab.stores import _source_fts_sqlite as sfts
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.versions.search import VersionEpochMismatchError
from tests.test_issue914_node_bm25_bounds import _InterruptAt, _Stuck

NODE = ("INSERT INTO graph_nodes(node_type, node_id, space_id, properties) VALUES ('Note', ?, 'evidence', ?)")


class _Version:
    """기록선 확인만 있는 판본 범위."""

    def __init__(self, error=None):
        self.error, self.inside = error, []

    def check_epoch(self, conn):
        self.inside.append(conn.in_transaction)
        conn.execute("SELECT count(*) FROM graph_nodes").fetchone()
        if self.error is not None:
            raise self.error

    def row_sql(self, expr, kind):
        return "1 = 1"


@pytest.fixture(params=["own", "shared", "private"])
def layout(request, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # 이름 없는 저장소는 현재 디렉터리에 write.lock을 만든다.
    return request.param


def _open(cls, tmp_path, layout="own"):
    path = ":memory:" if layout == "private" else str(tmp_path / "store.db")
    store = cls(path, shared=SharedSqliteFile(path) if layout == "shared" else None)
    if cls is LocalGraphStore:
        with store._tx() as conn:
            conn.executemany(NODE, [(f"n{i}", json.dumps({"pack_id": "p", "name": "beam"})) for i in range(3)])
    else:
        store.upsert_source("s0", "steel beam", {"pack_id": "p"})
    return store


def _report(store, version=None):
    return store.source_fts_report()


def _search(store, version=None):
    return store.search_nodes("beam", pack_ids=["p"], fields=("name",), version=version or _Version())


def _packs(store, version=None):
    return store.list_packs()


READS = [(LocalSQLDocStore, _report), (LocalGraphStore, _search), (LocalGraphStore, _packs)]


# --- 중첩한 쓰기 트랜잭션 ----------------------------------------------------------------------------


@pytest.mark.parametrize("cls", [LocalSQLDocStore, LocalGraphStore])
@pytest.mark.parametrize("mode, error", [
    ({"immediate": True}, RuntimeError),
    ({"exclusive": True}, RuntimeError),
    ({"immediate": True, "exclusive": True}, ValueError),
])
def test_a_refused_transaction_keeps_the_writes_of_the_caller(tmp_path, cls, mode, error):
    store = _open(cls, tmp_path)
    conn = store._conn
    conn.execute("CREATE TABLE mine (x)")
    conn.commit()
    conn.execute("BEGIN")
    conn.execute("INSERT INTO mine VALUES (1)")
    with pytest.raises(error, match="a transaction that has not ended|mutually exclusive"):
        with store._tx(**mode):
            raise AssertionError("the block must not run")
    assert conn.in_transaction
    conn.execute("INSERT INTO mine VALUES (2)")
    conn.commit()
    with contextlib.closing(sqlite3.connect(str(tmp_path / "store.db"))) as other:
        assert [row[0] for row in other.execute("SELECT x FROM mine ORDER BY x")] == [1, 2]
    store.close()


def test_a_method_that_opens_its_own_transaction_is_refused_without_a_loss(tmp_path):
    store = _open(LocalSQLDocStore, tmp_path)
    conn = store._conn
    conn.execute("BEGIN")
    conn.execute("DELETE FROM doc_sources")
    with pytest.raises(RuntimeError, match="nested"):
        store.node_bm25_sync_pending()
    conn.commit()
    assert store.list_sources() == []
    store.close()


@pytest.mark.parametrize("mode", [{}, {"immediate": True}, {"exclusive": True}])
def test_a_transaction_of_its_own_still_rolls_back(tmp_path, mode):
    store = _open(LocalGraphStore, tmp_path)
    with pytest.raises(ZeroDivisionError):
        with store._tx(**mode) as conn:
            conn.execute("DELETE FROM graph_nodes")
            raise ZeroDivisionError
    assert not store._conn.in_transaction
    assert store._conn.execute("SELECT count(*) FROM graph_nodes").fetchone()[0] == 3
    store.close()


# --- 읽기 스냅숏 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("cls, read", READS)
def test_a_read_stopped_at_any_step_leaves_the_connection_clean(tmp_path, layout, cls, read):
    store = _open(cls, tmp_path, layout)
    want, raised = read(store), 0
    assert want
    for k in range(1, 1_000_000):
        conn, handler = store._conn, _InterruptAt(k)
        conn.set_progress_handler(handler, 1)
        try:
            read(store)
        except sqlite3.OperationalError as exc:
            assert "interrupted" in str(exc), k
            raised += 1
        finally:
            with contextlib.suppress(sqlite3.ProgrammingError):  # 저장소가 버린 연결이다.
                conn.set_progress_handler(None, 0)
        assert not store._conn.in_transaction, k
        assert read(store) == want, k
        if handler.calls < k:
            break
    assert raised > 20
    store.close()


@pytest.mark.parametrize("cls, read", READS)
def test_a_connection_that_cannot_end_its_transaction_is_dropped(tmp_path, cls, read):
    store = _open(cls, tmp_path)
    want, old = read(store), store._conn
    store._local.conn = _Stuck(old)
    with pytest.raises(sqlite3.OperationalError, match="commit interrupted"):
        read(store)
    with pytest.raises(sqlite3.ProgrammingError):
        old.execute("SELECT 1")
    assert not store._conn.in_transaction
    assert read(store) == want
    store.close()


def test_the_first_error_reaches_the_caller_when_the_rollback_fails(tmp_path, monkeypatch):
    """기록선이 바뀐 판본 검색은 호출 전체를 ``epoch_mismatch``로 끝낸다. 되돌리기의 오류가 이를 가리지 않는다."""
    graph = _open(LocalGraphStore, tmp_path)
    graph._local.conn = _Stuck(graph._conn)
    with pytest.raises(VersionEpochMismatchError):
        _search(graph, _Version(VersionEpochMismatchError()))
    assert not graph._conn.in_transaction and len(_search(graph)) == 3
    graph.close()

    (tmp_path / "docs").mkdir()
    docs = _open(LocalSQLDocStore, tmp_path / "docs")
    docs._local.conn = _Stuck(docs._conn)
    monkeypatch.setattr(sfts, "layout_ok", lambda conn: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        docs.source_fts_report()
    assert not docs._conn.in_transaction
    docs.close()


@pytest.mark.parametrize("cls, read", READS)
def test_a_read_inside_the_transaction_of_the_caller_leaves_it_open(tmp_path, cls, read):
    store = _open(cls, tmp_path)
    conn = store._conn
    conn.execute("BEGIN")
    conn.execute("CREATE TABLE mine (x)")
    assert read(store)
    assert store._conn is conn and conn.in_transaction
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 'mine'").fetchone()[0] == 0
    store.close()


@pytest.mark.parametrize("cls, read", READS)
def test_the_statements_of_a_read_share_one_transaction(tmp_path, cls, read):
    store = _open(cls, tmp_path)
    seen: list[str] = []
    store._conn.set_trace_callback(seen.append)
    version = _Version()
    read(store, version)
    store._conn.set_trace_callback(None)
    assert [sql for sql in seen if sql in ("BEGIN", "COMMIT", "ROLLBACK")] == ["BEGIN", "COMMIT"]
    assert seen.index("BEGIN") < min(i for i, sql in enumerate(seen) if " FROM " in sql)
    assert seen[-1] == "COMMIT"
    assert version.inside == ([True] if read is _search else [])
    store.close()


def test_the_read_only_report_reads_one_state(tmp_path, monkeypatch):
    """운영자의 시험 실행은 자기 읽기 전용 연결에서 트랜잭션 하나로 읽는다."""
    docs = _open(LocalSQLDocStore, tmp_path)
    want, inside, real = docs.source_fts_report(), [], sfts.report
    monkeypatch.setattr(sfts, "report", lambda conn: inside.append(conn.in_transaction) or real(conn))
    assert sfts.read_only_report(str(tmp_path / "store.db")) == want
    assert inside == [True]
    docs.close()
