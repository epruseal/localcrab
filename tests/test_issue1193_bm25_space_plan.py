"""공간을 지정한 노드 BM25 검색도 낱말의 행에서 시작한다(#1193).

SQLite가 문서 표의 (space, node_id) 색인에서 시작하면 그 공간의 노드마다 전문 검색을 다시 연다.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_scope as scope_mod
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_issue914_node_bm25_bounds import (  # noqa: F401
    _PACKS,
    _QUESTIONS,
    _corpus,
    _no_latency_warning,
    _node,
    _search,
    _write,
    path,
)

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

# 판본 조건은 문서의 id로 다른 표를 찾는 부분 질의다. 여기서는 그 모양만 있으면 된다.
_VERSION = SimpleNamespace(
    present=True,
    check_epoch=lambda _conn: None,
    row_sql=lambda expr, _kind: f"NOT EXISTS (SELECT 1 FROM doc_nodes x WHERE x.node_id = {expr} AND x.space = 'gone')",
)
CASES = [
    {"spaces": spaces, "version": version}
    for spaces in (None, ["evidence"], ["concept", "evidence"])
    for version in (None, _VERSION)
]


def _name(case):
    """실행마다 같은 시험 id를 만든다."""
    return "-".join([str(len(case["spaces"] or [])), "version" if case["version"] else "now"])


@pytest.fixture(params=[False, True], ids=["plain", "analyzed"])
def store(request, tmp_path):
    name = str(tmp_path / "doc.db")
    first = LocalSQLDocStore(name)
    _write(first, _corpus())
    first.close()
    if request.param:
        with sqlite3.connect(name) as conn:
            conn.execute("ANALYZE")
            assert conn.execute("SELECT count(*) FROM sqlite_stat1").fetchone()[0]
        conn.close()
    again = LocalSQLDocStore(name)  # 통계는 연결을 열 때 읽는다.
    yield again
    again.close()


def _joins(conn, call):
    """``call``이 실행한 문장 가운데 낱말의 표와 문서 표를 잇는 것. 값이 채워진 글이다."""
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        call()
    finally:
        conn.set_trace_callback(None)
    return [sql for sql in seen if sql.startswith("SELECT") and f"JOIN {nbm.DOCS} d" in sql]


def _check(conn, statements):
    for sql in statements:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        words = next(i for i, line in enumerate(plan) if line.startswith(("SCAN f VIRTUAL", "SCAN v VIRTUAL")))
        rows, = (i for i, line in enumerate(plan) if line.startswith(("SEARCH d ", "SCAN d ")))
        assert words < rows and plan[rows].startswith("SEARCH d USING INTEGER PRIMARY KEY"), (sql, plan)
        # 지금의 통계에서 순서가 맞은 것만으로는 모자란다. 순서가 고정되어 있어야 한다.
        assert f" CROSS JOIN {nbm.DOCS} d " in sql


@pytest.mark.parametrize("packs", [_PACKS[:1], _PACKS[:7]], ids=["one-pack", "packs"])
@pytest.mark.parametrize("case", CASES, ids=_name)
def test_every_term_statement_starts_at_the_term(store, monkeypatch, path, packs, case):  # noqa: F811
    # 좁은 범위는 두 표를 잇지 않는다(#1215). 여기서는 넓은 범위의 문장을 본다.
    monkeypatch.setattr(scope_mod, "WIDE_PART", 10**9)
    conn = store._fts_read_conn()
    terms = [term for question in _QUESTIONS for term in question.split()]
    statements = _joins(conn, lambda: [_search(store, question, packs, **case) for question in _QUESTIONS])
    # 낱말마다 범위 통계의 문장 하나와 문서를 읽는 문장 하나다. 가지치기는 끝의 낱말을 읽지 않을 수 있다.
    assert len(statements) > len(terms)
    _check(conn, statements)


def test_the_recount_starts_at_the_term(store):
    conn = store._fts_read_conn()
    df = conn.execute(f"SELECT doc FROM {nbm.VROW} WHERE term='steel'").fetchone()[0]
    statements = _joins(conn, lambda: nbm._scope_frequencies(conn, None, tuple(_PACKS), {"steel": df + 1}, {"steel": 1}))
    assert [nbm.VINST in sql for sql in statements] == [False, True]
    _check(conn, statements)


@pytest.mark.parametrize("case", CASES[2:], ids=_name)
def test_the_result_with_spaces_equals_the_full_computation(store, monkeypatch, case):
    packs = _PACKS[:7]
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
    pruned = [_search(store, question, packs, limit=limit, **case) for question in _QUESTIONS for limit in (3, 500)]
    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    assert pruned == [
        _search(store, question, packs, limit=limit, **case) for question in _QUESTIONS for limit in (3, 500)]
    assert all(hits for hits, _warnings in pruned)


def test_more_nodes_in_the_space_do_not_make_one_term_slower(tmp_path):
    """한 낱말의 문장이 실행하는 SQLite 연산의 수를 센다. 시간은 재지 않는다."""
    counts = []
    for others in (50, 1000):
        made = LocalSQLDocStore(str(tmp_path / f"{others}.db"))
        _write(made, [_node(f"hit{i}", "qxrare steel", "p") for i in range(5)]
               + [_node(f"other{i}", "beam column", "p") for i in range(others)])
        conn, steps = made._fts_read_conn(), [0]

        def step(steps=steps):
            steps[0] += 1

        conn.set_progress_handler(step, 1)
        keys, _dl = prune._match_docs(conn, nbm.FTS, nbm.DOCS, "qxrare", ["p"], ["evidence"], 5)
        conn.set_progress_handler(None, 1)
        made.close()
        assert keys.size == 5
        counts.append(steps[0])
    assert counts[1] < counts[0] * 2, counts
