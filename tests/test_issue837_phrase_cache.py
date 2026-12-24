"""#837: 원문 검색은 같은 스냅숏에서 같은 구절의 행을 한 번만 읽는다. 요청한 팩이 달라도 같다."""

from __future__ import annotations

from collections import Counter

import numpy as np
import pytest

from opencrab.ontology.query import HybridQuery
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_fts_scope_stats import _corpus, _fill, _shape, _store

ALL = ["pa", "pb"]
ASKED = "alpha beta 건축을"


class _NoVectors:
    available = False


class _NoGraph:
    available = False


@pytest.fixture(params=[False, True], ids=["token", "change-log"])
def store(tmp_path, monkeypatch, request):
    if not request.param:
        monkeypatch.setattr(LocalSQLDocStore, "_ensure_source_change_log", lambda self, conn: None)
    made = _store(tmp_path / "doc.db")
    if made._fts_scope_cache is None:
        pytest.skip("no data_version token source")
    _fill(made, _corpus(3, 60))
    yield made
    made.close()


def _phrases_read(store) -> Counter:
    """지금부터 이 저장소의 읽기 연결이 돌리는 구절 문장의 수. 구절마다 센다."""
    seen: Counter = Counter()
    conn = store._fts_read_conn()
    conn.set_trace_callback(
        lambda sql: seen.update([sql.split("MATCH", 1)[1].strip()]) if "bm25(" in sql and "MATCH" in sql else None)
    return seen


def _ask(store, packs, question=ASKED):
    return _shape(store.keyword_search(question, pack_ids=packs, limit=500))


def _cold(store, packs, question=ASKED):
    store._fts_scope_cache.clear()
    return _ask(store, packs, question)


def test_searches_with_other_packs_read_a_phrase_once(store):
    want = {tuple(packs): _cold(store, packs) for packs in (ALL, ["pa"], ["pb"])}
    assert all(want.values()) and len({len(rows) for rows in want.values()}) > 1
    store._fts_scope_cache.clear()
    seen = _phrases_read(store)
    for packs in (ALL, ["pa"], ["pb"], ALL):
        assert _ask(store, packs) == want[tuple(packs)], packs
    assert set(seen) == {"'\"alpha\"'", "'\"beta\"'", "'\"건축을\"'"} and set(seen.values()) == {1}


def test_a_question_that_prefers_a_pack_reads_a_phrase_once(store):
    """팩을 정하지 않은 질의는 모든 팩에서 한 번, 고른 팩에서 한 번 찾는다(#1205)."""
    searched = []
    real = store.keyword_search
    store.keyword_search = lambda *a, **k: (searched.append(sorted(k["pack_ids"])), real(*a, **k))[1]
    seen = _phrases_read(store)
    got = HybridQuery(_NoVectors(), _NoGraph(), doc_store=store).query(ASKED, pack_ids=ALL, limit=5, prefer_pack=True)
    assert got.results and searched[0] == ALL and len(searched) == 2 and len(searched[1]) == 1
    assert len(seen) == 3 and set(seen.values()) == {1}


def test_a_write_between_two_searches_is_seen(store, tmp_path):
    """다른 저장소 객체의 쓰기다. 모든 구절의 행과 ``bm25()`` 값이 바뀐다."""
    _ask(store, ALL)
    writer = _store(tmp_path / "doc.db")
    writer.upsert_source("new", "alpha alpha 건축을 beta", {"pack_id": "pa"})
    writer.delete_sources_with_state(["src0001"])
    writer.close()
    seen = _phrases_read(store)
    got = _ask(store, ["pa"])
    assert set(seen.values()) == {1} and len(seen) == 3
    assert "new" in str(got) and got == _cold(store, ["pa"])


def test_a_caller_transaction_does_not_use_the_cache(store):
    _ask(store, ALL)
    kept = dict(store._fts_scope_cache._phrases)
    conn = store._conn
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM doc_sources_fts WHERE rowid IN (SELECT id FROM doc_sources_fts_content WHERE c0 = 'src0000')")
        conn.execute("DELETE FROM doc_sources WHERE source_id = 'src0000'")
        got = _ask(store, ALL)
    finally:
        conn.rollback()
    assert got != _ask(store, ALL)
    assert store._fts_scope_cache._phrases.keys() == kept.keys()


def _size(cache) -> int:
    return sum(512 + ids.nbytes + values.nbytes for ids, values in cache._phrases.values())


def test_the_cache_keeps_the_last_phrases_within_the_bytes(store, monkeypatch):
    cache = store._fts_scope_cache
    want = {word: _cold(store, ALL, word) for word in ("alpha", "beta", "gamma", "delta")}
    rows = {word: 512 + 16 * len(want[word]) for word in want}  # 모든 행이 범위 안에 있다.
    store._fts_scope_cache.clear()
    monkeypatch.setattr(frank, "PHRASE_BYTES", rows["alpha"] + rows["beta"] + rows["gamma"])
    for word in ("alpha", "beta", "gamma", "alpha", "delta"):   # alpha를 다시 써서 beta가 가장 오래됐다.
        assert _ask(store, ALL, word) == want[word]
        assert cache._phrase_bytes == _size(cache) <= frank.PHRASE_BYTES
    assert list(cache._phrases) == ["gamma", "alpha", "delta"]
    # 상한보다 큰 구절 하나는 넣지 않고, 이미 있는 것도 밀어내지 않는다.
    monkeypatch.setattr(frank, "PHRASE_BYTES", rows["alpha"] - 1)
    cache.clear()
    assert cache._phrase_bytes == 0
    for word in ("delta", "alpha"):
        assert _ask(store, ALL, word) == want[word]
    assert list(cache._phrases) == ["delta"]


def test_a_value_of_an_older_snapshot_is_not_used():
    cache = frank.ScopeCache()
    rows = (np.arange(3), np.zeros(3))
    old = cache.bind(("t", 1), 1)
    old.put_phrase("x", rows)
    assert old.phrase("x") is rows
    new = cache.bind(("t", 2), 2)
    assert new.phrase("x") is None and cache._phrase_bytes == 0
    old.put_phrase("x", rows)
    assert new.phrase("x") is None and old.phrase("x") is None
    # 같은 구절을 두 스레드가 함께 읽으면 크기를 한 번만 센다.
    new.put_phrase("x", rows)
    new.put_phrase("x", (np.arange(4), np.zeros(4)))
    assert new.phrase("x") is rows and cache._phrase_bytes == _size(cache) == 512 + 48
    assert old.phrase("x") is None


def test_phrases_without_a_row_do_not_pile_up(monkeypatch):
    monkeypatch.setattr(frank, "PHRASE_BYTES", 5000)
    cache = frank.ScopeCache()
    bound = cache.bind(("t", 1), 1)
    for i in range(100):
        bound.put_phrase(f"x{i}", (np.zeros(0, np.int64), np.zeros(0)))
    assert list(cache._phrases) == [f"x{i}" for i in range(91, 100)]
