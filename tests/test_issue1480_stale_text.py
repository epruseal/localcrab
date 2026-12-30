"""색인이 지금 글과 어긋난 노드가 있어도 답이 색인의 수로 센 것과 같다(#1480)."""

import sqlite3

import pytest

from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.bm25_reference import in_use as reference_in_use
from tests.test_issue914_node_bm25_bounds import _node, _write

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="SQLite 3.43 이상이 필요하다.")


@pytest.fixture(params=["five files", "one file"])
def store(tmp_path, request):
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


def _full(store, *args, **kwargs):
    with reference_in_use():
        return _ask(store, *args, **kwargs)


def _statements(store, call):
    seen: list[str] = []
    conn = store._fts_read_conn()
    conn.set_trace_callback(seen.append)
    try:
        call()
    finally:
        conn.set_trace_callback(None)
    return seen


@pytest.mark.parametrize("cache", ["1", "0"])
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("now", [
    "quartz",                # 길이가 다르다.
    "quartz spare spare",    # 길이는 같고 처음 읽은 낱말의 수가 다르다.
    "spare spare spare",     # 길이는 같고 찾은 낱말이 글에 하나도 없다.
    "quartz quartz spare",   # 길이와 처음 읽은 낱말의 수가 같다.
])
def test_the_answer_is_that_of_the_reference(store, now, count, cache):
    _write(store, [_node(f"old{i}", "quartz quartz steel", "pa") for i in range(count)])
    _write(store, [_node(f"new{i}", "steel", "pa" if i < 6 else "pb", "claim") for i in range(40)])
    _change(store, {f"old{i}": now for i in range(count)})
    for packs, spaces in [(["pa", "pb"], None), (["pa"], None), (["pa"], ["evidence"])]:
        store._bm25_cache = cmod.PostingCache() if cache == "1" else None
        expected = _full(store, "quartz steel", packs, spaces=spaces)
        assert {f"old{i}" for i in range(count)} <= {hit["node_id"] for hit in expected[0]}
        got = []
        for _ in range(2):   # 둘째 검색은 첫 검색이 둔 배열을 쓴다.
            sql = _statements(store, lambda: got.append(_ask(store, "quartz steel", packs, spaces=spaces)))  # noqa: B023
            occurrences = [s for s in sql if f"FROM {nbm.VINST} WHERE term=" in s]
            assert bool(occurrences) is (not got[1:] or cache == "0")
            assert len(occurrences) == len(set(occurrences))
        assert got == [expected] * 2


@pytest.mark.parametrize("limit", [1, 3])
@pytest.mark.parametrize("now", [{"a": "rare spare"}, {"a": "rare spare", "b": "rare"}])
def test_a_changed_text_does_not_move_its_node(store, now, limit):
    """``a``는 길이와 ``rare``의 수가 색인과 같다. 글로 세면 ``steel``의 몫이 없어져 차례가 바뀐다."""
    _write(store, [_node("a", "rare steel", "pa"), _node("b", "rare steel", "pa"), _node("c", "steel", "pa")])
    _change(store, now)
    expected = _full(store, "rare steel", limit=limit)
    assert _ask(store, "rare steel", limit=limit) == expected
    assert [hit["node_id"] for hit in expected[0]] == ["a", "b", "c"][:limit]


@pytest.mark.parametrize("now", ["spare", "steel", "KT-4417", "KT4417 steel"])
def test_a_stale_text_with_a_respelled_code_leaves_its_place_to_the_next(store, now):
    """다른 표기로 적은 글은 지금 글의 점수로 바뀐다(#1332). 그 점수가 낮으면 다음 글이 그 자리에 온다."""
    _write(store, [_node("a", "KT-4417 steel steel steel", "pa"), _node("b", "steel steel", "pa"), _node("c", "steel", "pa"),
                   _node("d", "spare", "pa")])
    _change(store, {"a": now})
    for limit in (1, 2, 3):
        expected = _full(store, "KT4417 steel", limit=limit)
        assert len(expected[0]) == min(limit, 2 if now == "spare" else 3)
        assert _ask(store, "KT4417 steel", limit=limit) == expected


def test_a_posting_list_past_the_text_limit_of_sqlite_is_read_as_rows(store):
    """좁은 팩의 검색도 색인 전체의 출현 목록을 읽는다."""
    _write(store, [_node("a", "steel", "pa"), *[_node(f"b{i}", "steel " * 600, "pb") for i in range(40)]])
    expected = _full(store, "steel", limit=1)
    assert expected[0] and not expected[2]
    conn = store._fts_read_conn()
    before = conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 40_000)
    try:
        assert _ask(store, "steel", limit=1) == expected
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, before)


def test_moved_node_does_not_change_the_old_pack_score(store, monkeypatch):
    """다른 팩으로 옮긴 행의 새 글은 옛 팩의 코드 빈도를 바꾸지 않는다."""
    _write(store, [_node("kept", "KT4417", "pa"), _node("moved", "KT-4417", "pa")])
    monkeypatch.setattr(store, "_node_bm25_try_drain", lambda *args, **kw: None)

    def score(text):
        _write(store, [_node("moved", text, "pb")], drain=False)
        hits, _, warnings = _ask(store, "KT4417")
        assert warnings and [h["node_id"] for h in hits] == ["kept"]
        return hits[0]["score"]

    assert score("KT-4417") == score("안내")
