"""색인이 지금 글과 어긋난 노드가 있어도 가지치기가 전체 계산과 같은 답을 낸다(#1480)."""

import sqlite3
import threading

import pytest

from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_issue914_node_bm25_bounds import _node, _write
from tests.test_issue1215_match_once import _statements

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="SQLite 3.43 이상이 필요하다.")


@pytest.fixture(params=["five files", "one file"])
def store(tmp_path, monkeypatch, request):
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "1")
    path = str(tmp_path / "doc.db")
    file = SharedSqliteFile(path) if request.param == "one file" else None
    made = LocalSQLDocStore(path, shared=file)
    yield made
    made.close()
    if file:
        file.close()


def _change(store, texts):
    """노드의 글만 바꾸고 색인은 앞의 글에 둔다."""
    with store._tx() as conn:
        for node_id, text in texts.items():
            conn.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.text', ?) WHERE node_id=?", (text, node_id))
        conn.execute(f"DELETE FROM {nbm.PENDING}")


def _ask(store, question, packs=("pa",), limit=5, **kwargs):
    hits, warnings = store.node_bm25_search(question, pack_ids=list(packs), limit=limit, **kwargs)
    return list(hits), vars(hits), warnings


def _full(store, monkeypatch, *args, **kwargs):
    with monkeypatch.context() as m:
        m.setenv("OPENCRAB_BM25_PRUNE", "0")
        return _ask(store, *args, **kwargs)


def _logged(caplog):
    return [r.getMessage().removeprefix("node BM25 ") for r in caplog.records if r.getMessage().startswith("node BM25 ")]


def _batches(monkeypatch):
    """가지치기가 글을 읽은 묶음마다 후보의 수."""
    batches = []
    real = prune._doc_rows

    def rows(conn, docs, columns, keys):
        if columns == "space, node_id":
            batches.append(len(keys))
        return real(conn, docs, columns, keys)

    monkeypatch.setattr(prune, "_doc_rows", rows)
    return batches


def _index_only(count):
    return f"search uses the index only: the text of {count} candidates differs from it"


@pytest.mark.parametrize("cache", ["1", "0"])
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("now, scan_us", [
    ("quartz", 1e9),                 # 길이가 다르다.
    ("quartz spare spare", 0.25),    # 길이는 같고 이미 읽은 낱말의 수가 다르다.
    ("spare spare spare", 1e9),      # 길이는 같고 후보를 찾은 낱말이 글에 없다.
])
def test_the_answer_is_that_of_the_full_scan(store, monkeypatch, caplog, now, scan_us, count, cache):
    monkeypatch.setattr(prune, "SCAN_US", scan_us)
    store._bm25_cache = cmod.PostingCache() if cache == "1" else None
    _write(store, [_node(f"old{i}", "quartz quartz steel", "pa") for i in range(count)])
    _write(store, [_node(f"new{i}", "steel", "pa" if i < 6 else "pb", "claim") for i in range(40)])
    _change(store, {f"old{i}": now for i in range(count)})
    batches = _batches(monkeypatch)
    for packs, spaces in [(["pa", "pb"], None), (["pa"], None), (["pa"], ["evidence"])]:
        expected = _full(store, monkeypatch, "quartz steel", packs, spaces=spaces)
        assert {f"old{i}" for i in range(count)} <= {hit["node_id"] for hit in expected[0]}
        caplog.clear()
        batches.clear()
        got = []
        sql = _statements(store, lambda: got.append(_ask(store, "quartz steel", packs, spaces=spaces)))  # noqa: B023
        assert got == [expected]
        # 같은 판에서는 한 번만 어긋남을 찾고, 그 뒤의 검색은 처음부터 글을 읽지 않는다.
        first = cache == "0" or (len(packs), spaces) == (2, None)
        assert _logged(caplog) == [_index_only(count)] * first
        assert bool(batches) is first
        if not first:
            occurrences = [s for s in sql if f"FROM {nbm.VINST} WHERE term=" in s]
            assert len(occurrences) == len(set(occurrences))


@pytest.mark.parametrize("limit", [1, 3])
def test_a_changed_text_that_passes_the_checks_is_not_trusted_beside_one_that_fails(store, monkeypatch, caplog, limit):
    """첫 글은 길이와 읽은 낱말의 수가 색인과 같아 ``steel``이 없어진 것이 드러나지 않는다."""
    monkeypatch.setattr(prune, "SCAN_US", 1e9)
    _write(store, [_node("a", "rare steel", "pa"), _node("b", "rare steel", "pa"), _node("c", "steel", "pa")])
    _change(store, {"a": "rare spare", "b": "rare"})
    expected = _full(store, monkeypatch, "rare steel", limit=limit)
    assert _ask(store, "rare steel", limit=limit) == expected
    assert [hit["node_id"] for hit in expected[0]] == ["a", "b", "c"][:limit]
    assert _logged(caplog) == [_index_only(1)]


def _two_stale(store, monkeypatch):
    """``a``는 검사를 통과하고 ``b``는 길이가 달라 드러난다. ``rare``의 배열이 캐시에 있으면 ``b``의 글을 읽지 않는다."""
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 1000)
    store._bm25_cache = cmod.PostingCache()
    _write(store, [_node("a", "rare steel " + "pad " * 6, "pa"), _node("b", "rare steel " + "pad " * 7, "pa"),
                   _node("c", "steel " + "pad " * 6, "pa"), _node("far", "rare " * 3000, "pb")])
    _change(store, {"a": "rare spare " + "pad " * 6, "b": "rare steel " + "pad " * 6})
    expected = _full(store, monkeypatch, "rare steel", limit=1)
    assert [hit["node_id"] for hit in expected[0]] == ["a"]
    return expected


def test_the_same_question_again_gives_the_same_answer(store, monkeypatch):
    """앞 검색이 남긴 출현 목록이 다음 검색에서 읽을 글을 바꾸지 않는다."""
    expected = _two_stale(store, monkeypatch)
    assert [_ask(store, "rare steel", limit=1) for _ in range(3)] == [expected] * 3


@pytest.mark.parametrize("then", ["nothing", "a write"])
def test_a_search_of_another_thread_does_not_change_the_answer(store, monkeypatch, then):
    """첫 검색이 가지치기에 들어선 뒤 다른 스레드의 검색이 배열을 캐시에 둔다. 쓰기까지 오면 세대도 바뀐다."""
    expected = _two_stale(store, monkeypatch)
    real, others = prune.select, []

    def other():
        others.append(_ask(store, "rare steel", limit=1))

    def second(*args, **kwargs):
        if not others:
            others.append(None)
            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
        out = real(*args, **kwargs)
        if then == "a write" and threading.current_thread() is threading.main_thread():
            store._bm25_cache.open_session("a later version", 10**9)
        return out

    monkeypatch.setattr(prune, "select", second)
    assert _ask(store, "rare steel", limit=1) == expected
    assert others == [None, expected]


def test_a_full_cache_still_keeps_the_mark(store, monkeypatch):
    """범위 통계의 자리가 차도 표시는 남는다. 없으면 다시 고른 검색의 배열이 ``alpha``와 ``beta`` 하나를 밀어낸다."""
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 50_000)
    common = [f"zeta{i}" for i in range(3)]
    heavy = " ".join(["alpha", "beta", *common])
    _write(store, [_node("a", "alpha beta beta beta pad", "pa"), _node("c", "alpha alpha alpha pad pad", "pa"),
                   _node("b", "lost " + " ".join(common), "pa"), *[_node(f"d{i}", "beta" + " pad" * 30, "pa") for i in range(3)],
                   *[_node(f"g{i}", " ".join(common) + " pad" * 9, "pa") for i in range(4)],
                   *[_node(f"pc{i}", heavy, "pc") for i in range(3)], *[_node(f"far{i}", f"{heavy} " * 1000, "pb") for i in range(60)]])
    _change(store, {"a": "alpha spare spare spare pad", "b": "lost " + " ".join(common) + " pad"})
    asks = [(heavy, ["pa"], 3), ("alpha beta", ["pb"], 3), *[(f"lost {word}", ["pa"], 3) for word in common],
            ("alpha beta", ["pc"], 1), ("alpha beta", ["pa"], 1)]
    expected = [_full(store, monkeypatch, *ask) for ask in asks]
    store._bm25_cache = cmod.PostingCache(max_stats=6)
    assert [_ask(store, *ask) for ask in asks] == expected


@pytest.mark.parametrize("scan_us", [1e9, 0])
@pytest.mark.parametrize("now", ["spare", "steel", "KT-4417", "KT4417 steel"])
def test_a_stale_text_with_a_respelled_code_leaves_its_place_to_the_next(store, monkeypatch, caplog, now, scan_us):
    """다른 표기로 적은 글은 지금 글의 점수로 바뀐다(#1332). 그 점수가 낮으면 가지치기가 버린 글이 필요하다."""
    monkeypatch.setattr(prune, "SCAN_US", scan_us)
    monkeypatch.setattr(prune, "SEED_BUDGET_US", scan_us)
    _write(store, [_node("a", "KT-4417 steel steel steel", "pa"), _node("b", "steel steel", "pa"), _node("c", "steel", "pa"),
                   _node("d", "spare", "pa")])
    _change(store, {"a": now})
    for limit in (1, 2, 3):
        expected = _full(store, monkeypatch, "KT4417 steel", limit=limit)
        assert len(expected[0]) == min(limit, 2 if now == "spare" else 3)
        assert _ask(store, "KT4417 steel", limit=limit) == expected
    assert ("pruned search fell back to the full scan: respelled score" in _logged(caplog)) is (now != "KT-4417")


@pytest.mark.parametrize("marked", [False, True])
def test_a_document_that_a_scan_missed_is_an_index_fault(store, monkeypatch, caplog, marked):
    """앞 낱말의 출현 목록에 있는 문서가 뒤 낱말에서 처음 나오면 전체 계산으로 간다(#1215). 글을 읽지 않는 검색도 그렇다."""
    monkeypatch.setattr("opencrab.stores._node_bm25_scope.WIDE_PART", 10**9)
    _write(store, [_node(f"n{i}", "rare steel" if i < 3 else "steel joint", "pa") for i in range(8)] + [_node("old", "orange", "pa")])
    if marked:
        _change(store, {"old": "orange spare"})
        with monkeypatch.context() as m:
            m.setattr(prune, "SCAN_US", 1e9)
            assert _ask(store, "orange") == _full(store, monkeypatch, "orange")
        assert _logged(caplog) == [_index_only(1)]
        caplog.clear()
    expected = _full(store, monkeypatch, "rare steel", limit=20)
    real = prune._match_docs

    def without_the_first(conn, fts, docs, term, *args, **kwargs):
        keys, dl = real(conn, fts, docs, term, *args, **kwargs)
        costs = 1e12 if term == "rare" else 0.0
        monkeypatch.setattr(prune, "RETOK_BASE_US", costs)
        monkeypatch.setattr(prune, "RETOK_TOKEN_US", costs)
        return (keys[1:], dl[1:]) if term == "rare" else (keys, dl)

    monkeypatch.setattr(prune, "RETOK_BASE_US", 1e12)
    monkeypatch.setattr(prune, "_match_docs", without_the_first)
    assert _ask(store, "rare steel", limit=20) == expected
    assert _logged(caplog) == ["pruned search fell back to the full scan: tf"]


def test_many_stale_nodes_stop_the_reading_of_texts(store, monkeypatch, caplog):
    """어긋난 노드가 아주 많아도 첫 묶음 하나만 글을 읽고 멈춘다."""
    _write(store, [_node(f"n{i:03}", "quartz steel joint joint" if i % 5 == 0 else "steel joint", "pa") for i in range(300)])
    _change(store, {f"n{i:03}": "spare" for i in range(300)})
    batches = _batches(monkeypatch)
    expected = _full(store, monkeypatch, "quartz steel joint")
    assert _ask(store, "quartz steel joint") == expected
    assert len(batches) == 1 and _logged(caplog) == [_index_only(batches[0])]
