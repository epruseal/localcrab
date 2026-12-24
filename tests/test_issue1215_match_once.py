"""팩을 좁힌 노드 BM25 검색은 낱말의 MATCH 결과를 한 번만 읽는다(#1215).

넓은 범위는 앞의 문장을 그대로 쓴다. 그래서 ``WIDE_PART``로 두 길을 고르면 앞의 답과 견줄 수 있다.
"""

from __future__ import annotations

import logging
import random
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest

from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_scope as scope_mod
from opencrab.stores import _node_bm25_sqlite as nbm
from tests.test_issue914_node_bm25_bounds import _node, _write
from tests.test_node_bm25_prune import _store

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

ARRAYS, JOINS = 1, 10**9  # 모든 범위를 배열로 읽는다. 어떤 범위도 배열로 읽지 않는다.
PACKS = ["pa", "pb", "pc", "pd"]
WORDS = ["steel", "beam", "load", "joint", "qxrare", "건축", "설계", "철골"]
QUESTIONS = ["steel", "steel beam qxrare", "건축 설계 steel load", "철골 joint beam 없는말", "없는말"]
_VERSION = SimpleNamespace(
    present=True,
    check_epoch=lambda _conn: None,
    row_sql=lambda expr, _kind: f"(substr({expr}, -1) NOT IN ('3', '7') OR {expr} = ':nid')",
)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
    monkeypatch.delenv(cmod.SWITCH, raising=False)


def _rows(seed, count=160):
    rng = random.Random(seed)
    weights = [1 / (i + 1) for i in range(len(WORDS))]
    return [_node(f"n{i:03d}", " ".join(rng.choices(WORDS, weights, k=rng.randint(1, 14))),
                  rng.choice(PACKS), rng.choice(["evidence", "concept", "claim"]))
            for i in range(count)]


@pytest.fixture
def store(tmp_path):
    made = _store(tmp_path)
    _write(made, _rows(1))
    yield made
    made.close()


def _ask(store, question, packs, **kwargs):
    hits, warnings = store.node_bm25_search(question, pack_ids=packs, limit=kwargs.pop("limit", 5), **kwargs)
    return [(h["space"], h["node_id"], h["score"], h["pack_id"]) for h in hits], warnings


def _statements(store, call):
    seen: list[str] = []
    conn = store._fts_read_conn()
    conn.set_trace_callback(seen.append)
    try:
        call()
    finally:
        conn.set_trace_callback(None)
    return [sql for sql in seen if sql.startswith("SELECT")]  # FTS5가 안에서 부르는 문장은 뺀다.


def _selects(monkeypatch):
    calls: list[dict] = []
    real = prune.select

    def select(*args, **kwargs):
        calls.append({"scope": kwargs["scope"], **kwargs.setdefault("stats", {})})
        out = real(*args, **kwargs)
        calls[-1].update(kwargs["stats"])
        return out

    monkeypatch.setattr(prune, "select", select)
    return calls


@pytest.mark.parametrize("cache", ["on", "off"])
@pytest.mark.parametrize("seed", range(4))
def test_the_arrays_give_the_answer_of_the_joined_statements(tmp_path, monkeypatch, seed, cache):
    """답, 점수, 순서, 경고와 가지치기가 고른 길이 같다. 두 번째 물음은 캐시의 값을 쓴다."""
    if cache == "off":
        monkeypatch.setenv(cmod.SWITCH, "0")
    store, calls, rng = _store(tmp_path), _selects(monkeypatch), random.Random(seed)
    _write(store, _rows(seed))
    asks = [(question, sorted(rng.sample(PACKS, rng.randint(1, 4))),
             {"spaces": rng.choice([None, ["evidence"], ["concept", "claim"], ["nowhere"]]),
              "version": rng.choice([None, _VERSION]), "limit": rng.choice([1, 3, 50])})
            for question in QUESTIONS for _ in range(8)]
    answers, paths = {}, {}
    for part in (JOINS, ARRAYS):
        monkeypatch.setattr(scope_mod, "WIDE_PART", part)
        if store._bm25_cache is not None:
            store._bm25_cache = cmod.PostingCache()
        calls.clear()
        answers[part] = [_ask(store, q, packs, **case) for q, packs, case in asks + asks]
        assert calls and all((call.pop("scope") is None) == (part == JOINS) for call in calls)
        paths[part] = calls[:]
    assert answers[ARRAYS] == answers[JOINS] and any(hits for hits, _ in answers[JOINS])
    if cache == "off":
        assert paths[ARRAYS] == paths[JOINS]
    store.close()


@pytest.mark.parametrize("cache", [cmod.PostingCache, lambda: None], ids=["on", "off"])
def test_a_term_reads_its_match_set_one_time(store, monkeypatch, cache):
    """범위의 df와 후보가 같은 읽기를 쓴다. 앞의 길은 문장 둘이 MATCH를 두 번씩 읽는다."""
    counts = {}
    for part in (JOINS, ARRAYS):
        monkeypatch.setattr(scope_mod, "WIDE_PART", part)
        store._bm25_cache = cache()
        sent = _statements(store, lambda: _ask(store, "steel", ["pa"], limit=1))
        counts[part] = sum(sql.count(" MATCH ") for sql in sent)
        assert any(f"JOIN {nbm.DOCS} d ON d.doc_key = f.rowid" in sql for sql in sent) == (part == JOINS)
    assert counts == {JOINS: 4, ARRAYS: 1}


def test_a_second_search_of_the_same_version_reads_no_match_set(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    first = _ask(store, "steel beam", ["pa"])
    seen = []
    sent = _statements(store, lambda: seen.append(_ask(store, "steel beam", ["pa"])))
    assert seen == [first]
    assert not [sql for sql in sent if " MATCH " in sql or f"FROM {nbm.DOCS} WHERE pack_id" in sql]
    # 다른 범위는 제 값을 읽는다.
    other = _ask(store, "steel beam", ["pb"])
    assert {hit[3] for hit in first[0]} == {"pa"} and {hit[3] for hit in other[0]} == {"pb"}


def test_a_light_term_is_not_kept_after_the_search(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 10**9)
    _ask(store, "steel beam", ["pa"])
    assert list(store._bm25_cache._gen.postings) == [("scope", ("pa",))]


def test_a_write_hides_the_arrays_of_the_old_version(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    before = _ask(store, "qxrare", ["pa"], limit=500)
    _write(store, [_node("new", "qxrare", "pa"), _node("other", "qxrare", "pb")])
    after = _ask(store, "qxrare", ["pa"], limit=500)
    monkeypatch.setattr(scope_mod, "WIDE_PART", JOINS)
    store._bm25_cache = cmod.PostingCache()
    assert after == _ask(store, "qxrare", ["pa"], limit=500)
    assert "new" in [hit[1] for hit in after[0]] and "new" not in [hit[1] for hit in before[0]]


def test_the_arrays_count_toward_the_byte_limit(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    store._bm25_cache = cmod.PostingCache(max_bytes=2500)
    want = None
    for _ in range(2):
        got = [_ask(store, question, packs) for question in QUESTIONS for packs in (["pa"], ["pb", "pc"], PACKS)]
        gen = store._bm25_cache._gen
        held = sum(array.nbytes for arrays in gen.postings.values() for array in arrays)
        assert 0 < held == gen.bytes <= 2500
        assert want is None or got == want
        want = got


@pytest.mark.parametrize("change", ["fewer", "other-order", "repeat"])
def test_kept_numbers_that_disagree_fall_back_as_before(store, monkeypatch, caplog, change):
    """공간의 조건을 통과한 번호도 수와 차례를 본다. 빠진 문서는 이미 본 것이라 다음 낱말이 되찾지 못한다."""
    ask = {"spaces": ["evidence"], "limit": 500}
    monkeypatch.setattr(scope_mod, "WIDE_PART", JOINS)
    want = _ask(store, "steel", ["pa"], **ask)
    kept = len(want[0])
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    store._bm25_cache = cmod.PostingCache()
    real = prune._ints

    def ints(text):
        rows = real(text)
        if rows.size != kept:
            return rows
        return {"fewer": rows[1:], "other-order": rows[::-1], "repeat": np.repeat(rows, 2)[:kept]}[change]

    monkeypatch.setattr(prune, "_ints", ints)
    caplog.set_level(logging.WARNING)
    assert _ask(store, "steel", ["pa"], **ask) == want and kept > 2
    assert "fell back to the full scan: match text" in caplog.text


@pytest.mark.parametrize("change", ["fewer", "other-order", "repeat"])
def test_a_match_set_that_disagrees_falls_back_as_before(store, monkeypatch, caplog, change):
    """수나 차례가 어긋난 MATCH 결과는 쓰지 않는다. df는 낱말 표에서 세고 가지치기는 전체 계산으로 물러난다."""
    monkeypatch.setattr(scope_mod, "WIDE_PART", JOINS)
    want = _ask(store, "steel", ["pa"])
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    store._bm25_cache = cmod.PostingCache()
    df = store._fts_read_conn().execute(f"SELECT doc FROM {nbm.VROW} WHERE term='steel'").fetchone()[0]
    real = prune._ints

    def ints(text):
        rows = real(text)
        if rows.size != df:
            return rows
        return {"fewer": rows[1:], "other-order": rows[::-1], "repeat": np.repeat(rows, 2)[:df]}[change]

    monkeypatch.setattr(prune, "_ints", ints)
    caplog.set_level(logging.WARNING)
    assert _ask(store, "steel", ["pa"]) == want
    assert "node BM25 scope df read the vocabulary table: match count differs" in caplog.text
    assert "fell back to the full scan: match count" in caplog.text


def test_other_packs_do_not_stop_the_search_at_the_text_limit(tmp_path, monkeypatch):
    """다른 팩의 번호가 SQLite의 글 길이 한도를 넘겨도 답과 경고가 같다(#781)."""
    monkeypatch.setattr(scope_mod, "WIDE_PART", 4)
    store = _store(tmp_path)
    _write(store, [_node("a", "steel", "pa"), *(_node(f"b{i:03d}", "beam", "pb") for i in range(600))])
    conns = {id(c): c for c in (store._conn, store._fts_read_conn())}.values()
    before = [conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1800) for conn in conns]
    first = _ask(store, "steel", ["pa"])
    for conn, limit in zip(conns, before):
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, limit)
    _write(store, [_node(f"b{i:03d}", "steel", "pb") for i in range(600)])
    for conn in conns:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1800)
    with pytest.raises(sqlite3.DataError):
        store._fts_read_conn().execute(f"SELECT group_concat(doc_key, ' ') FROM {nbm.DOCS}").fetchone()
    assert _ask(store, "steel", ["pa"]) == first and [hit[1] for hit in first[0]] == ["a"]
    store.close()


def test_a_wide_scope_is_counted_one_time_for_a_version(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", 4)
    counts = []
    for _ in range(2):
        sent = _statements(store, lambda: _ask(store, "steel", PACKS))
        counts.append(sum("TOTAL(dl)" in sql for sql in sent))
    assert counts == [2, 0]


def test_empty_arrays_do_not_grow_the_cache_without_a_limit(store, monkeypatch):
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    store._bm25_cache = cmod.PostingCache(max_stats=6)
    for i in range(20):
        assert _ask(store, "steel beam", [f"none{i}"]) == ([], [])
    assert len(store._bm25_cache._gen.postings) == 6


def test_a_count_that_is_not_the_df_is_not_used(store):
    conn = store._fts_read_conn()
    df, cf = conn.execute(f"SELECT doc, cnt FROM {nbm.VROW} WHERE term='steel'").fetchone()
    keys = np.arange(1, 161)
    for wrong in (-1, 1):
        docs = scope_mod.ScopeDocs(conn, nbm.FTS, nbm.DOCS, ("pa",), None, keys, keys)
        assert docs.holding("steel", df + wrong, cf) is None
        assert docs.holding("steel", df + wrong, cf) is None  # 두 번째 물음도 같은 답이다.
    docs = scope_mod.ScopeDocs(conn, nbm.FTS, nbm.DOCS, ("pa",), None, keys, keys)
    assert docs.holding("steel", df, cf).size == df


@pytest.mark.parametrize("cached", [False, True])
def test_the_scope_is_read_up_to_the_limit(store, monkeypatch, cached):
    """한도의 앞뒤에서 문서 수와 길이의 합이 같고, 넓은 범위에서만 배열이 없다."""
    conn, n_docs = store._fts_read_conn(), 160
    size, length = conn.execute(f"SELECT count(*), TOTAL(dl) FROM {nbm.DOCS} WHERE pack_id='pb'").fetchone()
    for limit in (size - 1, size, size + 1):
        monkeypatch.setattr(scope_mod, "WIDE_PART", 1)
        session = cmod.PostingCache().open_session("t", 1) if cached else None
        for _ in range(2):
            n, total, docs = scope_mod.read_scope(conn, nbm.FTS, nbm.DOCS, ("pb",), limit, session)
            assert (n, total) == (size, length) and isinstance(n, int) and isinstance(total, int)
            assert (docs is None) == (limit < size)
            if docs is not None:
                rows = conn.execute(f"SELECT doc_key, dl FROM {nbm.DOCS} WHERE pack_id='pb' ORDER BY doc_key")
                assert list(zip(docs.keys.tolist(), docs.dl.tolist())) == [tuple(row) for row in rows]
    assert scope_mod.read_scope(conn, nbm.FTS, nbm.DOCS, ("none",), n_docs, None)[:2] == (0, 0)


def test_the_conditions_start_at_the_documents_of_the_packs(store, monkeypatch):
    """공간과 판본의 조건은 팩 안에 든 번호마다 기본 키로 한 줄을 읽는다(#1193)."""
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    sent = _statements(store, lambda: _ask(store, "steel beam", ["pa"], spaces=["evidence"], version=_VERSION))
    checks = [sql for sql in sent if "FROM json_each(" in sql and f"JOIN {nbm.DOCS} d" in sql]
    assert checks
    for sql in checks:
        plan = [row[3] for row in store._fts_read_conn().execute("EXPLAIN QUERY PLAN " + sql)]
        assert plan[0].startswith("SCAN j VIRTUAL") and plan[1].startswith("SEARCH d USING INTEGER PRIMARY KEY"), plan


def test_a_refused_document_is_checked_one_time(store, monkeypatch):
    """조건이 버린 문서도 본 것으로 친다. 다음 낱말이 같은 줄을 다시 읽지 않는다."""
    monkeypatch.setattr(scope_mod, "WIDE_PART", ARRAYS)
    asked: list[int] = []
    real = scope_mod.ScopeDocs.accepted

    def accepted(self, keys, spaces, row_cond):
        asked.extend(keys.tolist())
        return real(self, keys, spaces, row_cond)

    monkeypatch.setattr(scope_mod.ScopeDocs, "accepted", accepted)
    assert _ask(store, "steel beam load joint", ["pa"], spaces=["nowhere"]) == ([], [])
    assert asked and len(asked) == len(set(asked))


@pytest.mark.parametrize("seed", range(20))
def test_places_are_the_set_test(seed):
    rng = np.random.default_rng(seed)
    keys, rows = (np.unique(rng.integers(1, 60, rng.integers(0, 40))) for _ in range(2))
    assert scope_mod._places(keys, rows).tolist() == np.flatnonzero(np.isin(keys, rows)).tolist()


def test_the_list_takes_the_place_of_the_flags(monkeypatch):
    """번호가 커서 목록으로 바뀐 뒤에는 앞의 배열을 놓는다."""
    monkeypatch.setattr(prune, "SEEN_KEYS", 100)
    seen = prune._Seen()
    seen.take(np.array([3, 99]))
    assert seen.flags.size == 100
    assert seen.take(np.array([3, 100])).tolist() == [False, True]
    assert seen.flags.size == 0 and seen.flags.base is None
