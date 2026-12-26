"""#1205: 앞세운 팩의 결과는 위로 올 뿐이고, 다른 팩의 결과를 가리지 않는다.

첫 결과들이 몰린 팩을 고르고, 모든 팩의 순위와 그 팩의 순위를 번갈아 싣는다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.ontology.leg_failure import SEARCH_FAILED, LegFailedError
from opencrab.ontology.query import (
    _PREFERRED_PACK_FAILED,
    HybridQuery,
    QueryResult,
    _Found,
    _take_turns,
    _vote,
)
from opencrab.versions.coords import ReadError
from opencrab.versions.search import VersionEpochMismatchError

ALL = ["a", "b", "c"]


class _NoGraph:
    available = False


class _Hq(HybridQuery):
    """벡터 레그만 있는 검색. ``rows``는 (팩, 노드, 글)이고 앞의 것이 더 가깝다."""

    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        super().__init__(MagicMock(), _NoGraph())  # type: ignore[arg-type]
        self._doc_store = None
        self.rows, self.searches, self.fail = rows, [], None

    def _vector_search(self, question: str, spaces: Any, limit: int, *, pack_ids: list[str], **_: Any) -> list[QueryResult]:
        self.searches.append(sorted(pack_ids))
        if self.fail is not None and len(self.searches) > 1:
            raise self.fail
        found = [row for row in self.rows if row[0] in pack_ids][:limit]
        return [QueryResult(source="vector", node_id=node, score=1 - n / 1000, text=text, metadata={"pack_id": pack, "node_id": node})
                for n, (pack, node, text) in enumerate(found)]


def _ask(hq: HybridQuery, *, limit: int = 10, packs: list[str] = ALL, prefer: bool = True, **kw: Any) -> Any:
    return hq.query("질의", pack_ids=packs, limit=limit, use_fts=False, prefer_pack=prefer, **{"use_rerank": False, **kw})


def _ids(outcome: Any) -> list[str]:
    return [r.node_id for r in outcome.results]


def _rows(packs: str) -> list[tuple[str, str, str]]:
    """글자마다 그 팩의 다음 노드 하나."""
    seen: Counter[str] = Counter()
    out = []
    for pack in packs:
        out.append((pack, f"{pack}{seen[pack]}", f"글 {pack}{seen[pack]}"))
        seen[pack] += 1
    return out


# 앞의 열 가운데 b가 가장 많다. 그 뒤로 b의 노드가 더 있다.
ROWS = _rows("abcbabbcab" + "ccaacb" * 4)


@pytest.mark.parametrize("limit", [1, 2, 3, 10, 25])
def test_the_two_rankings_take_turns(limit):
    hq = _Hq(ROWS)
    got = _ask(hq, limit=limit)
    # a0(전체 1위), b0(팩 1위), 전체 2위 b0은 이미 있어 c0, b1, ...
    assert _ids(got) == ["a0", "b0", "c0", "b1", "a1", "b2", "b3", "b4", "c1", "b5", "a2", "b6", "c2", "b7", "c3", "b8",
                         "a3", "a4", "c4", "c5", "c6", "a5", "a6", "c7", "c8"][:limit]
    assert hq.searches == [ALL, ["b"]] and [p["pack_id"] for p in got.selected_packs] == ["b"]
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True) and all(0 < s <= 1 for s in scores)


def test_the_first_half_of_both_rankings_is_in_the_answer():
    got = _ids(_ask(_Hq(ROWS)))
    plain, own = _ids(_ask(_Hq(ROWS), prefer=False)), [n for p, n, _ in ROWS if p == "b"]
    assert got[0] == plain[0] and {*plain[:5], *own[:5]} <= set(got)


@pytest.mark.parametrize(("order", "pack", "share"), [
    ("abbbbbbbbb", "b", None), ("abb", "b", None), ("ab", "a", None), ("a", "a", 1.0),
    ("aaaaaccccc" + "b" * 30, "a", None),   # 열째 뒤의 결과는 세지 않는다
])
def test_the_first_results_choose_the_pack(order, pack, share):
    [chosen] = _ask(_Hq(_rows(order))).selected_packs
    weight = {p: sum(1 / (60 + n) for n, q in enumerate(order[:10], 1) if q == p) for p in "abc"}
    assert chosen == {"pack_id": pack, "score": share or round(weight[pack] / sum(weight.values()), 4)}


def test_the_first_of_two_equal_packs_wins():
    items = [{"node_id": "x", "metadata": {"pack_id": "z"}, "_folded_members": [{"node_id": "y", "metadata": {"pack_id": "a"}}]}]
    assert _vote(items) == {"pack_id": "z", "score": 0.5}
    assert _vote([]) is None and _vote([{"node_id": "x"}]) is None


@pytest.mark.parametrize("limit", [1, 3, 9])
def test_a_small_limit_gives_the_first_results_of_a_larger_one(limit):
    small, large = _ask(_Hq(ROWS), limit=limit), _ask(_Hq(ROWS), limit=10)
    assert _ids(small) == _ids(large)[:limit] and small.selected_packs == large.selected_packs


def test_one_search_when_there_is_one_pack():
    hq = _Hq(ROWS)
    got = _ask(hq, packs=["b"], limit=3)
    plain = _ask(_Hq(ROWS), packs=["b"], limit=3, prefer=False)
    assert got.results == plain.results and got.warnings == plain.warnings and len(hq.searches) == 1
    assert got.selected_packs == [{"pack_id": "b", "score": 1.0}] and plain.selected_packs == []


@pytest.mark.parametrize(("rows", "packs"), [(ROWS, []), ([], ALL)])
def test_nothing_found_chooses_nothing(rows, packs):
    hq = _Hq(rows)
    got = _ask(hq, packs=packs)
    assert got.results == got.selected_packs == [] and len(hq.searches) == bool(packs)


def test_a_folded_result_is_the_same_result():
    """한쪽 순위에서 접힌 노드가 다른 쪽에서 따로 나와도 다시 나오지 않는다."""

    class Split(_Hq):
        def _vector_search(self, question: str, spaces: Any, limit: int, *, pack_ids: list[str], **kw: Any) -> list[QueryResult]:
            found = super()._vector_search(question, spaces, limit, pack_ids=pack_ids, **kw)
            # 팩 하나에서 찾을 때는 접는 쪽(b0)이 나오지 않는다.
            return [r for r in found if len(pack_ids) > 1 or r.node_id != "b0"]

    rows = [("b", "b0", "같은 글"), ("a", "a0", "하나"), ("b", "b1", "같은 글"), ("b", "b2", "둘")]
    got = _ask(Split(rows))
    assert _ids(got) == ["b0", "b2", "a0"]
    assert [m.node_id for m in got.results[0].folded_members] == ["b1"]


def test_a_failed_second_search_keeps_the_first_answer():
    hq = _Hq(ROWS)
    hq.fail = LegFailedError("vector: 실패")
    got = _ask(hq)
    assert _ids(got) == _ids(_ask(_Hq(ROWS), prefer=False))
    assert _PREFERRED_PACK_FAILED in got.warnings and got.selected_packs[0]["pack_id"] == "b"


@pytest.mark.parametrize("error", [VersionEpochMismatchError(), ReadError("read_scope_changed", "")])
def test_other_errors_of_the_second_search_end_the_query(error):
    hq = _Hq(ROWS)
    hq.fail = error
    with pytest.raises(type(error)) as caught:
        _ask(hq)
    assert getattr(caught.value, "error", None) != SEARCH_FAILED


def _found(*rows: tuple[str, float], warnings: tuple[str, ...] = (), **folded: str) -> _Found:
    """(노드, 점수)의 순위. ``folded``는 대표 노드에 접힌 노드다."""
    return _Found([{"node_id": node, "score": score, "metadata": {"pack_id": "a"},
                    **({"_fold_bodies": frozenset("S"), "_folded_members": [{"node_id": folded[node], "score": score, "_fold_bodies": frozenset("S")}]}
                       if node in folded else {})}
                   for node, score in rows], list(warnings))


def _shown(found: _Found) -> list[tuple[str, float]]:
    """``QueryResult``를 만드는 쪽과 같은 방법으로 점수를 읽는다."""
    return [(i["node_id"], i.get("rerank_score") or i.get("score", 0.0)) for i in found.items]


def test_the_score_is_the_higher_one_and_never_rises():
    whole, own = _found(("x", 0.9), ("y", 0.2), ("z", 0.1)), _found(("y", 0.7), ("n", 0.0), ("m", 0.6))
    assert _shown(_take_turns(whole, own, 10)) == [("x", 0.9), ("y", 0.7), ("z", 0.1), ("n", 0.0), ("m", 0.0)]
    # 한쪽이 먼저 실은 결과도 다른 쪽에 있는 더 큰 점수를 받는다.
    whole, own = _found(("x", 0.9), ("y", 0.2)), _found(("p", 0.8), ("y", 0.7))
    assert _shown(_take_turns(whole, own, 10)) == [("x", 0.9), ("p", 0.8), ("y", 0.7)]


def test_a_member_of_a_shown_group_is_not_shown_again():
    """접힌 노드가 다른 쪽에서 대표로, 또는 다른 묶음의 구성원으로 나와도 같은 결과다."""
    whole = _found(("x", 0.9), ("y", 0.5), x="m")
    assert [n for n, _ in _shown(_take_turns(whole, _found(("m", 0.8), ("p", 0.4)), 10))] == ["x", "p", "y"]
    own = _found(("q", 0.8), ("p", 0.4), q="m")
    joined = _take_turns(whole, own, 10)
    assert [n for n, _ in _shown(joined)] == ["x", "p", "y"]
    assert [m["node_id"] for m in joined.items[0]["_folded_members"]] == ["m", "q"]


def test_a_line_of_the_second_search_alone_says_so():
    whole = _found(("x", 1.0), warnings=("fusion: 1 leg top", "both"))
    own = _found(("y", 1.0), warnings=("both", "fts: 실패", "fusion: 2 leg top"))
    assert _take_turns(whole, own, 10).warnings == ["both", "in the preferred pack: fts: 실패"]


@pytest.mark.parametrize(("limit", "ranked"), [(1, 10), (9, 10), (30, 30)])
def test_both_searches_rank_enough_results_for_the_choice(monkeypatch, limit, ranked):
    asked, real = [], HybridQuery._search

    def spy(self, *args, **kwargs):
        asked.append(kwargs["limit"])
        return real(self, *args, **kwargs)

    monkeypatch.setattr(HybridQuery, "_search", spy)
    assert len(_ask(_Hq(ROWS), limit=limit).results) == limit
    _ask(_Hq(ROWS), limit=limit, prefer=False)
    assert asked == [ranked, ranked, limit]


def test_the_rerank_cap_holds():
    got = _ask(_Hq(_rows("ab" * 90)), limit=100, use_rerank=True)
    assert len(got.results) == 80 and Counter(r.node_id[0] for r in got.results)["a"] > 40
    assert sum("returns at most 80" in w for w in got.warnings) == 1


def test_the_arrivals_of_both_rankings_are_joined_by_node():
    """#1249: 전체 검색의 해석이 먼저다. 같은 해석은 한 번만 두고, 받은 목록은 바꾸지 않는다."""
    a, b, c, d = ({"from_content_id": name} for name in "abcd")
    whole, own = _found(("x", 0.9)), _found(("x", 0.8))
    whole.arrivals, own.arrivals = {"x": [a, b], "only whole": [a]}, {"x": [dict(b), c], "only own": [d]}
    joined = _take_turns(whole, own, 10).arrivals
    assert joined == {"x": [a, b, c], "only whole": [a], "only own": [d]}
    assert whole.arrivals["x"] == [a, b] and own.arrivals["x"] == [b, c]
