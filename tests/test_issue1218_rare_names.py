"""#1218: 드문 식별자를 담은 BM25와 FTS의 1, 2위는 두 순위를 섞은 답에도 남는다.

섞기는 전체 순위의 앞쪽 절반만 지킨다. 낱말 검색의 1위가 전체 순위의 뒤쪽에 있으면 답에서 밀려난다. 질문의 식별자가
찾는 팩의 문서 10개 이하에만 있을 때 그 문서를 되살린다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.leg_failure import BM25_FAILED, LegFailedError
from opencrab.ontology.query import (
    _PREFERRED_PACK_FAILED,
    HybridQuery,
    QueryResult,
    _Found,
    _take_turns,
)
from opencrab.ontology.text_cues import RARE_NAME, RARE_NAME_DOCS, is_name, question_names
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

DECOYS = [f"d{n:02d}" for n in range(12)]


def _legs(pack: str = "b", **tops: list[tuple[str, bool]]) -> HybridQuery:
    """세 레그가 팩 a의 노드를 같은 차례로 찾는다. ``tops``는 레그가 그 앞에 두는 팩 ``pack``의 노드와 표시다."""
    hq = HybridQuery(MagicMock(available=False), MagicMock(available=False))
    hq._doc_store = MagicMock()

    def rows(leg: str, pack_ids: list[str]) -> list[dict[str, Any]]:
        found = [(pack, *top) for top in tops.get(leg, [])] + [("a", node, False) for node in DECOYS]
        return [{"source": leg, "node_id": node, "score": 50.0 - n, "text": f"{leg} {node}", "metadata": {"pack_id": pack},
                 **({RARE_NAME: True} if marked else {})}
                for n, (pack, node, marked) in enumerate(found) if pack in pack_ids]

    hq._vector_search = lambda *_, pack_ids, **__: [
        QueryResult(source="vector", node_id=r["node_id"], score=r["score"] / 50, text=r["text"], metadata=r["metadata"])
        for r in rows("vector", pack_ids)]
    hq._bm25_search = lambda *_, pack_ids, **__: rows("bm25", pack_ids)
    hq._fts_search = lambda *_, pack_ids, **__: rows("fts", pack_ids)
    return hq


def _ask(hq: HybridQuery, *, prefer: bool = True, limit: int = 10, packs: tuple[str, ...] = ("a", "b")) -> Any:
    return hq.query("질의", pack_ids=list(packs), limit=limit, prefer_pack=prefer)


def _ids(outcome: Any) -> list[str]:
    return [r.node_id for r in outcome.results]


def _fusion(outcome: Any) -> list[str]:
    return [w for w in outcome.warnings if "fusion: " in w]


@pytest.mark.parametrize("leg", ["bm25", "fts"])
def test_a_top_hit_with_a_rare_name_stays_in_the_answer(leg):
    plain, got = _ask(_legs(**{leg: [("gold", True)]}), prefer=False), _ask(_legs(**{leg: [("gold", True)]}))
    assert _ids(plain).index("gold") >= 5, "앞쪽 절반에 있으면 섞기만으로도 남는다"
    assert [p["pack_id"] for p in got.selected_packs] == ["a"]
    assert _ids(got) == [*DECOYS[:9], "gold"] and _fusion(got) == []
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True)
    assert RARE_NAME not in json.dumps([r.to_dict() for r in got.results])


def test_the_first_two_hits_of_both_legs_stay_and_the_third_does_not():
    got = _ask(_legs(bm25=[("b1", True), ("b2", True), ("b3", True)], fts=[("f1", True), ("f2", True), ("f3", True)]))
    assert {"b1", "b2", "f1", "f2"} <= {*_ids(got)} and not {"b3", "f3"} & {*_ids(got)}


def test_only_the_mark_of_a_first_or_second_hit_counts():
    """BM25가 표시 없이 1위로 낸 노드에 FTS가 3위로 표시를 달아도 되살리지 않는다."""
    got = _ask(_legs(bm25=[("gold", False)], fts=[("f1", False), ("f2", False), ("gold", True)]), limit=2)
    assert _ids(got) == DECOYS[:2] and _fusion(got) == []
    # 같은 노드의 표시가 2위에 있으면 되살린다.
    got = _ask(_legs(bm25=[("gold", False)], fts=[("f1", False), ("gold", True)]), limit=2)
    assert _ids(got) == [DECOYS[0], "gold"]


def _found(*nodes: str, folded: dict[str, str] | None = None, **kw: Any) -> _Found:
    return _Found([{"node_id": n, "score": 1 - i / 100, **({"_fold_bodies": frozenset("S"), "_folded_members": [{"node_id": (folded or {})[n], "_fold_bodies": frozenset("S")}]} if n in (folded or {}) else {})}
                   for i, n in enumerate(nodes)], [], **kw)


def test_the_window_is_the_rerank_limit_when_that_is_smaller():
    got = _take_turns(_found("w0", "w1", "w2", "w3", most=4, tops=["w3"]), _found("o0", "o1", "o2", "o3", most=4), 10)
    assert [i["node_id"] for i in got.items] == ["w0", "o0", "w1", "w3"] and got.warnings == []


def test_a_marked_hit_whose_copy_came_first_stays_in_the_answer():
    """고른 팩이 묶음의 다른 노드를 먼저 실으면 표시한 결과는 그 자리의 구성원이다(#1303)."""
    whole, own = _found("w0", "gold", folded={"gold": "same"}, tops=["gold"]), _found("same")
    own.items[0]["_fold_bodies"] = frozenset("S")
    got = _take_turns(whole, own, 10)
    assert [i["node_id"] for i in got.items] == ["w0", "same"] and got.warnings == []
    assert [m["node_id"] for m in got.items[1]["_folded_members"]] == ["gold"]
    got = _take_turns(_found("w0", "far", tops=["far"]), _found("same"), 1)
    assert got.warnings == ["fusion: 1 top keyword hit(s) fall outside the returned results; a larger limit can show them"]


@pytest.mark.parametrize("leg", ["bm25", "fts"])
def test_a_top_hit_without_a_rare_name_changes_nothing(leg):
    got = _ask(_legs(**{leg: [("gold", False)]}))
    assert _ids(got) == DECOYS[:10] and _fusion(got) == []


@pytest.mark.parametrize("leg", ["bm25", "fts"])
@pytest.mark.parametrize("chosen", [True, False])
def test_a_common_top_hit_takes_no_place_before_the_mix(monkeypatch, leg, chosen):
    """고른 팩의 두 목록에 모두 있는 흔한 상위다. 자리를 받으면 열째 답이 밀려난다(#1238)."""
    if not chosen:
        monkeypatch.setattr("opencrab.ontology.query._vote", lambda items, question: None)
    common, rare = (_legs("a", **{leg: [("gold", marked)]}) for marked in (False, True))
    got = _ask(common)
    assert bool(got.selected_packs) is chosen
    assert _ids(got) == DECOYS[:10] and _fusion(got) == []
    assert _ids(_ask(rare)) == [*DECOYS[:9], "gold"]
    # 한 번만 찾는 질의는 흔한 상위도 지킨다.
    for once in ({"prefer": False}, {"packs": ("a",)}):
        assert _ids(_ask(common, **once)) == [*DECOYS[:9], "gold"]


@pytest.mark.parametrize("limit", [4, 9, 10])
@pytest.mark.parametrize("cause", ["failed", "no pack"])
def test_a_rare_top_hit_stays_without_a_second_ranking(monkeypatch, limit, cause):
    """첫 검색은 10칸으로 지킨다. 그 답만 남아도 실제 ``limit`` 안에서 다시 지킨다(#1238)."""
    hq = _legs(bm25=[("gold", True)])
    if cause == "no pack":
        monkeypatch.setattr("opencrab.ontology.query._vote", lambda items, question: None)

    # 벡터와 원문의 실패는 예외이고, 낱말 검색의 실패는 경고 줄이다(#1128).
    def failing(leg: Any, failed: Any) -> Any:
        return lambda *args, pack_ids, **kw: failed() if pack_ids == ["a"] else leg(*args, pack_ids=pack_ids, **kw)

    def refuse() -> Any:
        raise LegFailedError("실패")

    hq._vector_search, hq._fts_search = failing(hq._vector_search, refuse), failing(hq._fts_search, refuse)
    hq._bm25_search_with_warnings = failing(hq._bm25_search_with_warnings, lambda: ([], [BM25_FAILED]))
    got = _ask(hq, limit=limit)
    assert _ids(got) == [*DECOYS[:limit - 1], "gold"] and _fusion(got) == []
    assert (_PREFERRED_PACK_FAILED in got.warnings) is (cause == "failed")
    # 한 칸이면 지킬 자리가 없고, 그것을 알린다.
    assert _fusion(_ask(hq, limit=1)) == ["fusion: 1 top keyword hit(s) fall outside the returned results; a larger limit can show them"]


def test_the_place_of_the_mark_gives_the_order_of_the_kept_hits():
    """BM25의 1위에 표시가 없어도 2위가 1위의 차례를 받지 않는다. 지킬 자리는 하나다."""
    got = _ask(_legs(bm25=[("common", False), ("second", True)], fts=[("first", True)]), limit=2)
    assert _ids(got) == [DECOYS[0], "first"]
    assert _fusion(got) == ["fusion: 1 top keyword hit(s) fall outside the returned results; a larger limit can show them"]


def test_a_top_hit_that_has_no_place_gives_one_line():
    """창의 절반까지만 지킨다. 한 칸이면 지킬 자리가 없다."""
    got = _ask(_legs(bm25=[("gold", True)]), limit=1)
    assert _ids(got) == DECOYS[:1] and _fusion(got) == ["fusion: 1 top keyword hit(s) fall outside the returned results; a larger limit can show them"]


def test_the_mark_does_not_change_a_query_that_prefers_no_pack():
    marked, plain = (_ask(_legs(bm25=[("gold", m)], fts=[("f1", m)]), prefer=False) for m in (True, False))
    assert [r.to_dict() for r in marked.results] == [r.to_dict() for r in plain.results]
    assert marked.warnings == plain.warnings


# -- 표시 -----------------------------------------------------------------

@pytest.mark.parametrize(("word", "expected"), [
    ("run_query", True), ("zx90", True), ("1234", True), ("ab", True), ("_a", True),
    ("a" * 200, True), ("a" * 201, False), ("a", False), ("__", False), ("측정", False), ("lg전자", False), ("café", False), ("", False)])
def test_what_an_identifier_is(word, expected):
    assert is_name(word) is expected


@pytest.mark.parametrize(("question", "names"), [
    ("Run_Query의 뜻", {"run_query"}), ("ABC-1234에서 측정", {"abc", "1234", "abc1234"}), ("오류 1234", {"1234"}), ("kq전자", {"kq"}),
    ("zx90q함수", {"zx90q"}), ("2024년 1234오류 90분 10일", set()), ("측정 방법", set())])
def test_the_identifiers_of_a_question(question, names):
    assert question_names(question) == names


needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                               reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


class _Marks:
    """같은 글을 노드와 원문으로 적고, 세 색인이 표시한 문서를 낸다."""

    def __init__(self, path: Any, texts: list[tuple[str, str]]) -> None:
        self.store = LocalSQLDocStore(str(path))
        with self.store._tx() as conn:
            conn.executemany(
                "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) VALUES ('resource', ?, 'Note', ?, '2026-01-01')",
                [(f"n{i:03d}", json.dumps({"text": text, "pack_id": pack})) for i, (pack, text) in enumerate(texts)])
        assert self.store.node_bm25_sync_pending() == 0
        for i, (pack, text) in enumerate(texts):
            self.store.upsert_source(f"n{i:03d}", text, {"pack_id": pack})

    def memory(self, question: str) -> list[dict[str, Any]]:
        return BM25Index.build(self.store.list_nodes(limit=10**9)).search(question, pack_ids=["a"], limit=500)

    def stored(self, question: str) -> list[dict[str, Any]]:
        return self.store.node_bm25_search(question, pack_ids=["a"], spaces=None, limit=500)[0]

    def fts(self, question: str) -> list[dict[str, Any]]:
        return self.store.keyword_search(question, pack_ids=["a"], limit=500)


LEGS = ["memory", "stored", "fts"]


def _marked(hits: list[dict[str, Any]]) -> list[str]:
    assert hits and all(h.get(RARE_NAME, True) is True for h in hits)
    return sorted(h["node_id"] for h in hits if RARE_NAME in h)


@needs_fts
@pytest.mark.parametrize("leg", LEGS)
@pytest.mark.parametrize("n", [RARE_NAME_DOCS, RARE_NAME_DOCS + 1])
def test_a_name_is_rare_up_to_the_limit_and_other_packs_do_not_count(tmp_path, leg, n):
    texts = [("a", f"run_query 측정 {i}") for i in range(n)] + [("a", "측정 방법")] * 3
    ask = "run_query 측정"
    want = [f"n{i:03d}" for i in range(n)] if n <= RARE_NAME_DOCS else []
    alone = getattr(_Marks(tmp_path / "one.db", texts), leg)(ask)
    assert _marked(alone) == want
    shared = getattr(_Marks(tmp_path / "two.db", texts + [("other", "run_query 측정")] * 20), leg)(ask)
    assert _marked(shared) == want and [h["score"] for h in shared] == [h["score"] for h in alone]


@needs_fts
@pytest.mark.parametrize("leg", LEGS)
@pytest.mark.parametrize(("ask", "want"), [
    ("드문말 측정", []),                      # 한글 낱말은 드물어도 식별자가 아니다
    ("zx90r에서 측정", ["n003", "n004"]),     # 조사와 붙은 꼴도 같은 이름이다
    ("zx90r 측정", ["n003", "n004"]),         # 조사가 붙은 꼴로만 적힌 문서도 이름을 담았다(#1109)
    ("zx90q에서 측정", []),                   # 비슷한 이름은 조각이 같을 뿐이다
    ("측정 x", []),
    # 한글과 붙은 낱말을 나눈 조각("zx", "023")은 질문의 낱말이 아니다.
    ("zx90q함수 측정", []), ("2023년 측정", []),
])
def test_which_hits_get_the_mark(tmp_path, leg, ask, want):
    # 이름이 든 문서는 뒤에 적히고 앞 순위로 나온다. 표시는 적힌 차례가 아니라 결과를 따라간다.
    marks = _Marks(tmp_path / "s.db", [("a", "측정"), ("a", "x 측정"), ("a", "드문말 측정"), ("a", "zx90r 측정"), ("a", "zx90r에서 측정"),
                                       ("a", "1023개 측정")])
    assert _marked(getattr(marks, leg)(ask)) == want


@needs_fts
@pytest.mark.parametrize("leg", LEGS)
def test_the_forms_of_one_name_count_together(tmp_path, leg):
    """꼴마다 10개 이하여도 이름을 담은 문서가 11개면 드물지 않다."""
    marks = _Marks(tmp_path / "s.db", [("a", f"zx90r에서 측정 {i}") for i in range(6)] + [("a", f"zx90r는 측정 {i}") for i in range(5)])
    assert _marked(getattr(marks, leg)("zx90r에서 zx90r는")) == []
    # 조사가 겹친 꼴은 질문에 적힌 것만 찾는다. 질문에 둘이 적히면 그 둘도 함께 센다.
    other = _Marks(tmp_path / "t.db", [("a", f"zx90r까지도 측정 {i}") for i in range(6)] + [("a", f"zx90r부터는 측정 {i}") for i in range(5)])
    assert len(_marked(getattr(other, leg)("zx90r까지도"))) == 6
    assert _marked(getattr(other, leg)("zx90r까지도 zx90r부터는")) == []
    # 두 낱말 검색은 질문에 적히지 않은 꼴도 찾아 함께 센다(#1109).
    assert _marked(getattr(marks, leg)("zx90r에서")) == [] == _marked(getattr(marks, leg)("zx90r 측정"))


@needs_fts
def test_a_common_name_with_few_written_forms_is_not_rare(tmp_path, monkeypatch):
    """흔한 낱말은 적힌 꼴의 문서만 읽는다(#1109). 그 수가 적어도 이름은 드물지 않다."""
    monkeypatch.setattr("opencrab.stores._source_fts_rank.COMMON_ROWS", RARE_NAME_DOCS + 1)
    marks = _Marks(tmp_path / "s.db", [("a", "zx90r 측정")] + [("a", f"zx90r을 측정 {i}") for i in range(RARE_NAME_DOCS)])
    hits = marks.fts("zx90r")
    assert [h["node_id"] for h in hits] == ["n000"] and _marked(hits) == []


@needs_fts
@pytest.mark.parametrize("leg", ["memory", "stored"])
def test_an_ascii_part_of_a_hangul_word_is_a_name(tmp_path, leg):
    marks = _Marks(tmp_path / "s.db", [("a", "kq 측정"), ("a", "측정"), ("a", "전자 측정")])
    # 두 낱말에 든 이름은 어느 한쪽의 꼴이 아니다(#1154).
    for question in ("kq전자 측정", "kq전자 kq화학 측정"):
        assert _marked(getattr(marks, leg)(question)) == ["n000"]


@needs_fts
@pytest.mark.parametrize("question", ["runner 측정", "측정"])
def test_a_name_that_only_the_source_search_finds_stays_in_the_answer(tmp_path, question):
    """저장소의 원문 검색이 단 표시가 섞은 답까지 간다."""
    store = LocalSQLDocStore(str(tmp_path / "s.db"))
    for node in DECOYS:
        store.upsert_source(node, f"측정 {node}", {"pack_id": "a"})
    store.upsert_source("gold", "측정 측정 runner", {"pack_id": "b"})
    hq = _legs()
    del hq._fts_search
    hq._doc_store = store
    ask = {"pack_ids": ["a", "b"], "limit": 10}
    assert hq._fts_search(question, None, 10, pack_ids=["a", "b"])[0]["node_id"] == "gold"
    plain = _ids(hq.query(question, **ask))
    assert plain.index("gold") >= 5, "앞쪽 절반에 있으면 섞기만으로도 남는다"
    assert ("gold" in _ids(hq.query(question, prefer_pack=True, **ask))) is (question != "측정")


@needs_fts
def test_the_pruned_search_gives_the_same_marks(tmp_path, monkeypatch):
    marks = _Marks(tmp_path / "s.db", [("a", f"zx90r 측정 {i}") for i in range(4)] + [("a", "측정 결과")] * 40)
    full = marks.stored("zx90r 측정")
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    pruned = marks.store.node_bm25_search("zx90r 측정", pack_ids=["a"], spaces=None, limit=8)[0]
    assert pruned == full[:8] and _marked(pruned) == ["n000", "n001", "n002", "n003"]


@needs_fts
def test_a_name_past_the_indexed_part_of_a_node_gives_no_mark(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "40")
    marks = _Marks(tmp_path / "s.db", [("a", "zx90r 측정"), ("a", "측정 " + "가나 " * 20 + "zx90r")])
    assert _marked(marks.stored("zx90r 측정")) == ["n000"]
