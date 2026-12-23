"""노드 BM25 읽기의 두 경계를 확인한다.

#914: 요청 팩의 수는 SQLite 변수 한도와 관계없다. 한도에 닿은 범위도 결과를 내고, 결과와 경고가 범위 밖
팩에 용어가 있는지를 드러내지 않는다.
#832: 읽기의 어느 연산에서 중단해도 연결이 트랜잭션에 남지 않고 ``busy_timeout``이 원래 값이다.
"""

from __future__ import annotations

import itertools
import json
import random
import sqlite3

import pytest

from opencrab.stores import _node_bm25_cache as ncache
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

_LIMIT = 24
_PACKS = [f"p{i:03d}" for i in range(_LIMIT * 3)]
_WORDS = ["beam", "column", "load", "steel", "건축", "설계"]
_QUESTIONS = ["qxrare steel", "steel beam load", "건축"]


@pytest.fixture(autouse=True)
def _no_latency_warning(monkeypatch):
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)


@pytest.fixture(params=["pruned", "full"])
def path(request, monkeypatch):
    """가지치기를 늘 거치는 경로와 전체 계산만 하는 경로."""
    if request.param == "pruned":
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
        monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
    else:
        monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    return request.param


def _node(node_id, text, pack_id, space="evidence"):
    return (space, node_id, "Note", json.dumps({"text": text, "pack_id": pack_id}), "2026-01-01T00:00:00+00:00")


def _write(store, rows, *, drain=True):
    with store._tx() as conn:
        conn.executemany("INSERT OR REPLACE INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                         "VALUES (?, ?, ?, ?, ?)", rows)
    if drain:
        assert store.node_bm25_sync_pending() == 0


def _corpus():
    """요청할 수 있는 모든 팩에 문서가 있다."""
    rng = random.Random(914)
    return [_node(f"n{i:03d}", " ".join(rng.choices(_WORDS, k=rng.randint(2, 12)) + ["qxrare"] * (i % 5 == 0)),
                  _PACKS[i % len(_PACKS)], "concept" if i % 4 == 0 else "evidence")
            for i in range(len(_PACKS) * 2)]


def _search(store, question, packs, **kwargs):
    """캐시를 비우고 찾는다. 범위 통계의 문장이 매번 실제로 돈다."""
    if store._bm25_cache is not None:
        store._bm25_cache = ncache.PostingCache()
    out = store.node_bm25_search(question, pack_ids=packs, limit=kwargs.pop("limit", 500), **kwargs)
    assert out is not None
    return out


def _limit(store):
    for conn in {id(c): c for c in (store._conn, store._fts_read_conn())}.values():
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _LIMIT)


# --- 팩 수와 변수 한도(#914) ------------------------------------------------------------------------


@pytest.mark.parametrize("count", [_LIMIT - 1, _LIMIT, len(_PACKS)])
@pytest.mark.parametrize("pending", [False, True])
def test_the_pack_count_does_not_meet_the_variable_limit(tmp_path, monkeypatch, path, count, pending):
    """한도를 낮춘 연결이 낮추지 않은 연결과 같은 결과와 경고를 낸다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    _write(store, _corpus())
    if pending:
        monkeypatch.setattr(store, "_node_bm25_try_drain", lambda *a, **k: None)
        _write(store, [_node("n001", "steel changed", _PACKS[1])], drain=False)
    packs = _PACKS[:count]
    cases = [(q, {"per_pack": per_pack, "spaces": spaces, "limit": limit})
             for q in _QUESTIONS for per_pack in (False, True) for spaces in (None, ["concept", "evidence"])
             for limit in (3, 500)]
    want = [_search(store, q, packs, **case) for q, case in cases]
    _limit(store)
    with pytest.raises(sqlite3.OperationalError, match="too many SQL variables"):
        store._fts_read_conn().execute("SELECT " + ",".join("?" * (_LIMIT + 1)), [1] * (_LIMIT + 1))
    for (question, case), expected in zip(cases, want):
        assert expected[0] and expected[1] == ([nbm.PENDING_WARNING.format(n=1)] if pending else [])
        assert _search(store, question, packs, **case) == expected, (question, case)
    store.close()


def test_the_search_time_drain_takes_a_wide_scope(tmp_path):
    """소진이 범위의 대기 키를 찾는 문장도 팩 수와 관계없다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    _write(store, _corpus())
    _write(store, [_node("n001", "qxfresh steel", _PACKS[1])], drain=False)
    _limit(store)
    assert nbm.scope_pending_keys(store._conn, store._row_to_node, _PACKS) == [("evidence", "n001")]
    hits, warnings = _search(store, "qxfresh", _PACKS)
    assert [h["node_id"] for h in hits] == ["n001"] and warnings == []
    assert store.node_bm25_status()["pending"] == 0
    store.close()


def test_the_vocabulary_recount_takes_a_wide_scope(tmp_path):
    """전체 df가 MATCH 수와 다르면 어휘 표에서 다시 센다. 그 문장도 팩 수와 관계없다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    _write(store, _corpus())
    _limit(store)
    conn, packs = store._fts_read_conn(), tuple(_PACKS[:_LIMIT + 5])
    df = conn.execute(f"SELECT doc FROM {nbm.VROW} WHERE term='steel'").fetchone()[0]
    right, recounted = (nbm._scope_frequencies(conn, None, packs, {"steel": n}, {"steel": n}) for n in (df, df + 1))
    assert right == recounted and 0 < right["steel"] < df
    store.close()


@pytest.mark.parametrize("count", [_LIMIT - 1, _LIMIT, len(_PACKS)])
def test_a_term_outside_the_scope_does_not_show_at_the_limit(tmp_path, path, count):
    """용어가 범위 밖 팩에만 있을 때와 아무 데도 없을 때의 결과와 경고가 같다."""
    answers = []
    for name, extra in (("with", [_node("s0", "qxsecret " * 5, "outside")]), ("without", [])):
        store = LocalSQLDocStore(str(tmp_path / f"{name}.db"))
        _write(store, _corpus() + extra)
        _limit(store)
        answers.append([_search(store, q, _PACKS[:count], per_pack=per_pack)
                        for q in ("qxsecret", "qxsecret steel") for per_pack in (False, True)])
        store.close()
    assert answers[0] == answers[1]
    assert answers[0][0] == ([], []) and answers[0][2][0]


def test_one_pack_is_compared_with_equality():
    """팩 하나인 범위는 행마다 배열을 찾지 않는다. 그 비용이 검색 시간에 그대로 더해진다."""
    assert prune.pack_member("d.pack_id", "?2", ["p0"]) == ("d.pack_id = ?2", "p0")
    cond, value = prune.pack_member("d.pack_id", "?2", ["p0", "p1"])
    assert cond.count("?") == 1 and json.loads(value) == ["p0", "p1"]


# --- 중단한 읽기(#832) -------------------------------------------------------------------------------


class _InterruptAt:
    """k번째 부름에서 한 번 중단한다."""

    def __init__(self, k):
        self.k, self.calls = k, 0

    def __call__(self):
        self.calls += 1
        return int(self.calls == self.k)


_serial = itertools.count()


def _timeout(conn):
    """지금 값. SQLite는 이 문장의 값을 준비할 때 정하므로, 연결의 문장 캐시를 피해 매번 새 문장을 쓴다."""
    return conn.execute(f"PRAGMA busy_timeout -- {next(_serial)}").fetchone()[0]


@pytest.fixture(params=["own", "shared", "private"])
def layout(request, tmp_path, monkeypatch):
    """저장소가 자기 파일을 쓰는 배치, 한 파일을 나눠 쓰는 배치, 이름 없는 DB."""
    monkeypatch.chdir(tmp_path)  # 이름 없는 저장소는 현재 디렉터리에 write.lock을 만든다.
    return request.param


def _small(tmp_path, layout="own"):
    if layout == "private":
        store = LocalSQLDocStore(":memory:")
    else:
        path = str(tmp_path / "doc.db")
        store = LocalSQLDocStore(path, shared=SharedSqliteFile(path) if layout == "shared" else None)
    _write(store, [_node(f"n{i}", "steel beam", f"p{i % 2}") for i in range(4)])
    store.upsert_source("s0", "steel beam", {"pack_id": "p0"})
    return store


def _sweep(store, run, before=lambda: None):
    """모든 연산 지점에서 한 번씩 중단한다. 중단이 더 일어나지 않으면 끝낸다. 오류가 나온 횟수를 돌려준다."""
    normal = _timeout(store._conn)
    want, raised = run(), 0
    for k in range(1, 1_000_000):
        before()
        conns = {id(c): c for c in (store._conn, store._fts_read_conn())}.values()
        handler = _InterruptAt(k)
        for conn in conns:
            conn.set_progress_handler(handler, 1)
        try:
            run()
        except sqlite3.OperationalError as exc:
            assert "interrupted" in str(exc), k
            raised += 1
        finally:
            for conn in conns:
                try:
                    conn.set_progress_handler(None, 0)
                except sqlite3.ProgrammingError:
                    pass  # 저장소가 버린 연결이다.
        for conn in (store._conn, store._fts_read_conn()):
            assert not conn.in_transaction, k
            assert _timeout(conn) == normal, k
        assert run() == want, k
        if handler.calls < k:
            return raised
    raise AssertionError("the sweep did not end")


@pytest.mark.parametrize("pending", [False, True])
def test_a_node_search_stopped_at_any_step_leaves_the_connections_clean(tmp_path, monkeypatch, layout, pending):
    """중단한 뒤의 소진도 잠금을 짧게만 기다린다."""
    store = _small(tmp_path, layout)
    waits, drain = set(), store._node_bm25_drain_tx

    def spy(conn, step):
        waits.add(_timeout(conn))
        return drain(conn, step)

    monkeypatch.setattr(store, "_node_bm25_drain_tx", spy)
    before = (lambda: _write(store, [_node("n0", "steel beam", "p0")], drain=False)) if pending else (lambda: None)
    assert _sweep(store, lambda: store.node_bm25_search("steel", pack_ids=["p0"]), before) > 20
    short = {_timeout(store._conn)} if layout == "private" else {store._NODE_BM25_DRAIN_BUSY_MS}
    assert waits == (short if pending else set())
    store.close()


def test_a_verification_stopped_at_any_step_leaves_the_connection_clean(tmp_path, layout):
    store = _small(tmp_path, layout)
    assert _sweep(store, store.node_bm25_verify) > 20
    assert store.node_bm25_verify()["ok"]
    store.close()


def test_a_source_search_stopped_at_any_step_leaves_the_connections_clean(tmp_path, layout):
    store = _small(tmp_path, layout)
    assert _sweep(store, lambda: store.keyword_search("steel", pack_ids=["p0"])) > 20
    store.close()


class _Stuck:
    """``commit``과 ``rollback``이 실패하는 연결. 트랜잭션이 열린 채로 남는다."""

    def __init__(self, conn):
        self.conn, self.stuck = conn, True

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def commit(self):
        if self.stuck:
            raise sqlite3.OperationalError("commit interrupted")
        self.conn.commit()

    def rollback(self):
        if self.stuck:
            raise sqlite3.OperationalError("rollback interrupted")
        self.conn.rollback()


@pytest.mark.parametrize("read", ["node", "source"])
def test_a_read_connection_that_cannot_end_its_transaction_is_dropped(tmp_path, read):
    """첫 오류가 호출자에게 가고, 다음 검색은 새 연결로 같은 결과를 낸다."""
    store = _small(tmp_path)

    def run():
        if read == "node":
            return store.node_bm25_search("steel", pack_ids=["p0"])
        return store.keyword_search("steel", pack_ids=["p0"])

    want = run()
    old = store._fts_read_conn()
    broken = _Stuck(old)
    store._fts_read.holder.conn = broken
    store._fts_read_conns = [broken]
    with pytest.raises(sqlite3.OperationalError, match="commit interrupted"):
        run()
    with pytest.raises(sqlite3.ProgrammingError):
        old.execute("SELECT 1")
    assert store._fts_read_conns == []
    assert run() == want
    assert store._fts_read_conn() is not broken and len(store._fts_read_conns) == 1
    store.close()


def test_a_thread_connection_that_cannot_end_its_transaction_is_dropped(tmp_path):
    """검증의 연결과 소진의 연결이다. 소진의 실패는 검색을 막지 않는다."""
    store = _small(tmp_path)
    want = store.node_bm25_search("steel", pack_ids=["p0"])
    for run in (store.node_bm25_verify, lambda: store.node_bm25_search("steel", pack_ids=["p0"])):
        _write(store, [_node("n0", "steel beam", "p0")], drain=False)
        old = store._conn
        store._local.conn = _Stuck(old)
        if run == store.node_bm25_verify:
            with pytest.raises(sqlite3.OperationalError, match="commit interrupted"):
                run()
        else:
            hits, warnings = run()
            assert hits == want[0][1:] and warnings == [nbm.PENDING_WARNING.format(n=1)]
        with pytest.raises(sqlite3.ProgrammingError):
            old.execute("SELECT 1")
        assert not store._conn.in_transaction
        assert store.node_bm25_search("steel", pack_ids=["p0"])[1] == []
    store.close()


def test_a_rollback_that_fails_after_it_ended_the_transaction_keeps_the_connection(tmp_path):
    store = _small(tmp_path)
    real = store._conn

    class Late(_Stuck):
        def rollback(self):
            self.conn.rollback()
            raise sqlite3.OperationalError("rollback interrupted")

    store._local.conn = late = Late(real)
    with pytest.raises(sqlite3.OperationalError, match="commit interrupted"):
        store.node_bm25_verify()
    assert store._conn is late and real.execute("SELECT 1").fetchone()[0] == 1 and not real.in_transaction
    store._local.conn = real
    store.close()


def test_a_store_closed_during_a_verification_stays_closed(tmp_path, monkeypatch):
    """다른 스레드가 검증 도중에 저장소를 닫아도 정리가 새 연결을 열게 하지 않는다."""
    store = _small(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(nbm, "verify", lambda conn, row_to_node: (store.close(), conn.execute("SELECT 1")))
        with pytest.raises(sqlite3.ProgrammingError):
            store.node_bm25_verify()
    with pytest.raises(sqlite3.ProgrammingError):
        store.node_bm25_verify()
    assert store._all_conns == []


@pytest.mark.parametrize("pending", [False, True])
def test_a_private_database_keeps_its_only_connection(tmp_path, monkeypatch, pending):
    """이름 없는 DB의 데이터는 연결 하나에만 있다. 정리가 실패해도 그 연결을 버리지 않는다.

    소진이 자기 트랜잭션을 닫지 못했으면 검색이 그 안의 색인을 읽지 않고 첫 오류를 올린다.
    """
    monkeypatch.chdir(tmp_path)
    store = LocalSQLDocStore(":memory:")
    _write(store, [_node("n0", "steel", "p0")])
    want = store.node_bm25_search("steel", pack_ids=["p0"])
    assert want[0]
    if pending:
        _write(store, [_node("n0", "steel", "p0")], drain=False)
    real = store._conn
    store._local.conn = broken = _Stuck(real)
    with pytest.raises(sqlite3.OperationalError, match="commit interrupted"):
        store.node_bm25_search("steel", pack_ids=["p0"])
    assert store._conn is broken and real.in_transaction
    assert store.node_bm25_status()["pending"] == 0
    real.rollback()
    assert store.node_bm25_status()["pending"] == int(pending)
    store._local.conn = real
    assert store.node_bm25_search("steel", pack_ids=["p0"]) == want
    store.close()


def test_a_search_in_the_callers_transaction_changes_neither_it_nor_the_timeout(tmp_path, monkeypatch):
    """소진은 ``BEGIN``을 열 수 없으므로 연결에 손대기 전에 돌아간다."""
    store = _small(tmp_path)
    touched = []  # 소진은 오류를 삼키므로 부른 사실을 남겨 두고 본다.
    monkeypatch.setattr(store, "_restore_busy_timeout", lambda *args: touched.append(args))
    conn = store._conn
    conn.execute("BEGIN")
    conn.execute("INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) VALUES (?, ?, ?, ?, ?)",
                 _node("mine", "steel", "p0"))
    hits, warnings = store.node_bm25_search("steel", pack_ids=["p0"])
    assert hits and warnings == [nbm.PENDING_WARNING.format(n=1)]
    with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
        store.node_bm25_verify()
    assert store._conn is conn and conn.in_transaction and touched == []
    conn.commit()
    monkeypatch.undo()
    assert "mine" in [h["node_id"] for h in store.node_bm25_search("steel", pack_ids=["p0"])[0]]
    store.close()
