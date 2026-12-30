"""문서 표를 잇는 검색의 문장은 낱말의 행이나 문서의 번호에서 시작한다(#1193, #1427).

SQLite가 문서 표의 (space, node_id) 색인에서 시작하면 그 공간의 노드마다 전문 검색을 다시 연다.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.bm25_reference import in_use as reference_in_use
from tests.test_issue914_node_bm25_bounds import (
    _PACKS,
    _QUESTIONS,
    _corpus,
    _node,
    _search,
    _write,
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
    _write(first, [*_corpus(), *(_node(f"code{i}", "zx90r steel", _PACKS[0]) for i in range(3))])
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
        first = next(i for i, line in enumerate(plan) if line.startswith(("SCAN j VIRTUAL", "SCAN v VIRTUAL")))
        rows, = (i for i, line in enumerate(plan) if line.startswith(("SEARCH d ", "SCAN d ")))
        assert first < rows and plan[rows].startswith("SEARCH d USING INTEGER PRIMARY KEY"), (sql, plan)
        # 지금의 통계에서 순서가 맞은 것만으로는 모자란다. 순서가 고정되어 있어야 한다.
        assert f" CROSS JOIN {nbm.DOCS} d " in sql


@pytest.mark.parametrize("packs", [_PACKS[:1], _PACKS[:7]], ids=["one-pack", "packs"])
@pytest.mark.parametrize("case", CASES, ids=_name)
def test_no_statement_starts_at_the_space(store, packs, case):
    """판본의 조건과 고른 문서의 줄은 문서의 번호에서, 뒤에 붙는 고유 이름의 글(#1322)은 낱말에서 시작한다."""
    conn, answers = store._fts_read_conn(), []
    statements = _joins(conn, lambda: answers.append(_search(store, "ZX90R steel", packs, limit=1, **case)))
    assert ["json_each" in sql.split(" CROSS JOIN ")[0] for sql in statements] == [True] * (case["version"] is not None) + [True, False]
    _check(conn, statements)
    assert len(answers[0][0].more) == (2 if case["spaces"] != ["concept"] else 0)


@pytest.mark.parametrize("case", CASES[2:], ids=_name)
def test_the_result_with_spaces_equals_the_reference(store, case):
    packs = _PACKS[:7]
    asks = [(question, limit) for question in _QUESTIONS for limit in (3, 500)]
    got = [_search(store, question, packs, limit=limit, **case) for question, limit in asks]
    with reference_in_use():
        assert got == [_search(store, question, packs, limit=limit, **case) for question, limit in asks]
    assert all(hits for hits, _warnings in got)
