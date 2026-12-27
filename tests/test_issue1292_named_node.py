"""#1292: 질문이 사실상 어떤 노드의 이름이면 그 노드를 앞에 둔다.

계약은 docs/ARCHITECTURE.md의 "결합 점수"에 있다. 자료는 지어낸 것이고 임베딩은 가짜다.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.ontology import query as query_module
from opencrab.ontology.reranker import raise_named
from tests._version_env import batch, law_item
from tests._version_search_env import SearchEnv
from tests.test_issue1258_similarity import NEAR, QUESTION, _ids, _shape, env, seeded, versions  # noqa: F401

ASKED = "임대차 신고 기준 제3조 전문"
JOINED = "이사할때 전세금을돌려받는절차"  # QUESTION의 띄어쓰기가 다른 이름. 낱말 점수는 낮고 이름은 똑같다.


def _hit(node: str, name: Any = None, pack: str = "a", **props: Any) -> dict[str, Any]:
    return {"node_id": node, "pack_id": pack, "properties": {**({} if name is None else {"name": name}), **props}}


def _items(*nodes: str) -> list[dict[str, Any]]:
    return [{"node_id": node, "rerank_score": 0.9 - n / 10} for n, node in enumerate(nodes)]


def _raised(hits: list[dict[str, Any]], question: str = ASKED) -> dict[str, float]:
    """올라간 노드와 더한 값. 다른 결과의 점수와 차례, 받은 목록은 그대로여야 한다."""
    nodes = [*dict.fromkeys(hit["node_id"] for hit in hits)]
    items = _items("first", *nodes)
    got = raise_named(items, question, hits)
    assert items == _items("first", *nodes)
    before = {i["node_id"]: i["rerank_score"] for i in items}
    more = {i["node_id"]: round(i["rerank_score"] - before[i["node_id"]], 4) for i in got}
    raised = {node: value for node, value in more.items() if value}
    assert [i["node_id"] for i in got] == sorted(before, key=lambda n: -(before[n] + more[n]))
    assert raised or got is items
    return raised


# ───────────────────── 규칙 ─────────────────────


def test_only_the_most_alike_name_goes_up():
    """번호만 다른 이웃 조문의 이름도 닮았지만 점수가 바뀌지 않는다."""
    hits = [_hit("n4", "임대차 신고 기준 제4조"), _hit("n3", "임대차 신고 기준 제3조"), _hit("far", "포장 이사 안내")]
    assert _raised(hits) == {"n3": pytest.approx(0.8)}  # 두 글자 조각이 질문에 11개, 이름에 9개이고 9개가 같다. 닮음은 0.9다.
    assert _raised(hits[:1])["n4"] > 0, "더 닮은 이름이 없으면 그 이름이 가장 닮은 이름이다"


@pytest.mark.parametrize("hit", [
    _hit("n", ASKED), _hit("n", f"{ASKED}(목적)"), _hit("n", f"{ASKED} (목적 등) "), _hit("n", title=ASKED), _hit("n", "딴 이름", title=ASKED),
    _hit("n", "임대차-신고_기준 『제3조』 전문"), _hit("n", ["목록"], title=ASKED)], ids=str)
def test_the_same_name_in_another_form(hit):
    assert _raised([hit]) == {"n": 1.0}


def test_the_case_does_not_count_and_only_the_last_brackets_go():
    assert _raised([_hit("n", "RUN Query")], "run_query") == _raised([_hit("n", "run_query")], "RUN Query") == {"n": 1.0}
    assert _raised([_hit("n", "(run) query")], "run query") == {"n": 1.0}
    assert _raised([_hit("n", "run(abcdef) query")], "run query")["n"] < 0.7


@pytest.mark.parametrize(("question", "hit"), [
    ("abcd", _hit("n", "abcxyz")),  # 닮음이 0.5다
    ("aaaa", _hit("n", "aa")),      # 되풀이한 조각도 센다. 이것도 0.5다
    ("가", _hit("n", "가")), ("?", _hit("n", "!")), ("", _hit("n", "")),
    (ASKED, _hit("n")), (ASKED, _hit("n", 3)), (ASKED, _hit("n", summary=ASKED)), (ASKED, {"node_id": "n"}),
], ids=str)
def test_no_name_is_alike(question, hit):
    assert _raised([hit], question) == {}


def test_no_keyword_hit_changes_nothing():
    items = _items("x", "y")
    assert raise_named(items, ASKED, []) is items


@pytest.mark.parametrize(("packs", "raised"), [("aa", "01"), ("aaa", ""), ("aab", "012")])
def test_three_results_of_one_pack_with_one_name_do_not_count(packs, raised):
    names = [ASKED, "임대차 신고 기준, 제3조 전문", f"{ASKED}(목적)"]
    hits = [_hit(str(n), names[n], pack) for n, pack in enumerate(packs)]
    assert _raised(hits) == dict.fromkeys(raised, 1.0)


def test_the_next_name_goes_up_when_the_first_one_is_common():
    hits = [*(_hit(str(n), ASKED) for n in range(3)), _hit("n3", "임대차 신고 기준 제3조")]
    assert _raised(hits) == {"n3": pytest.approx(0.8)}


def test_a_common_name_does_not_hide_the_other_name_of_the_node():
    """셋이 함께 쓰는 이름이 질문과 더 닮아도, 그 노드에만 있는 이름은 센다."""
    third, fourth = "임대차 신고 기준 제3조", "임대차 신고 기준 제4조"
    hits = [_hit("n1", ASKED, title=third), _hit("n2", ASKED), _hit("n3", ASKED), _hit("n4", fourth)]
    assert _raised(hits) == {"n1": pytest.approx(0.8)}
    law = "임대차 신고 기준"
    articles = [_hit(str(n), f"제{n}조 신고 기준", title=law) for n in (2, 3, 4)]
    assert _raised(articles, f"{law} 제3조") == {"3": pytest.approx(1 / 3, abs=1e-4)}


def test_the_form_that_is_more_alike_is_the_one_that_counts():
    """괄호를 뺀 꼴이 질문과 더 닮으면 괄호 안이 달라도 같은 이름이다."""
    hits = [_hit(part, f"신고 기준({part})") for part in ("목적", "정의", "범위")]
    assert _raised(hits, "신고 기준") == {}
    assert _raised(hits, "신고 기준 정의") == {"정의": 1.0}


def test_a_node_counts_once_with_its_first_name():
    assert _raised([_hit("n", ASKED), _hit("n", ASKED), _hit("m", ASKED)]) == {"n": 1.0, "m": 1.0}
    assert _raised([_hit("n", "딴 이름"), _hit("n", ASKED)]) == {}
    assert _raised([_hit("n"), _hit("n", ASKED)]) == {"n": 1.0}


@pytest.mark.parametrize("times", [1, 3, 400, 100_000])
def test_a_long_question_or_name_is_not_alike(times):
    long = "가나다라 마바사아 " * times
    assert bool(_raised([_hit("n", long)], "가나다라 마바사아")) is (times == 1)
    assert bool(_raised([_hit("n", "가나다라 마바사아")], long)) is (times == 1)


def test_a_part_of_a_name_that_is_not_too_long_is_alike():
    short, long = "abcde", "abcdefghijk"  # 조각이 4개와 10개다. 닮음은 8/14다.
    assert _raised([_hit("n", long)], short) == _raised([_hit("n", short)], long) == {"n": pytest.approx(0.1429)}


def test_the_score_has_four_places_and_an_equal_score_keeps_its_place():
    items = [{"node_id": "x", "rerank_score": 1.3}, {"node_id": "n3", "rerank_score": 0.5}, {"node_id": "y", "rerank_score": 1.3}]
    got = raise_named(items, ASKED, [_hit("n3", "임대차 신고 기준 제3조")])
    assert [(i["node_id"], i["rerank_score"]) for i in got] == [("x", 1.3), ("n3", 1.3), ("y", 1.3)]
    [one] = raise_named([{"node_id": "n", "rerank_score": 0.5}], "abcdefg", [_hit("n", "abcdefghi")])
    assert one["rerank_score"] == 1.2143  # 0.5 + 2 * (12/14 - 0.5)


# ───────────────────── 질의 ─────────────────────


@pytest.fixture
def unraised(monkeypatch):
    """올리기가 없는 제품의 답을 준다. 대조군이다."""
    def ask(env: Any, **kw: Any) -> Any:  # noqa: F811
        with monkeypatch.context() as patch:
            patch.setattr(query_module, "raise_named", lambda items, _question, _hits: items)
            return env.ask(**kw)

    return ask


def _capped(profile: Any, cap: int) -> Any:
    return lambda *args: replace(profile(*args), rerank_limit=cap)


def _name(env: Any, node: str, name: str, pack: str = "a") -> None:  # noqa: F811
    env.docs.upsert_node_doc("resource", "Document", node, {"pack_id": pack, "name": name})


@pytest.mark.parametrize("broken", [False, True])
def test_a_node_that_only_the_names_find_goes_first(seeded, unraised, broken):  # noqa: F811
    """임베딩 서버가 답하지 않아 유사도를 섞지 못한 질의에서도 같다."""
    _name(seeded, "guide", f"{JOINED}(안내)")
    seeded.embed.broken = broken
    plain, got = unraised(seeded, limit=8), seeded.ask(limit=8)
    assert _ids(plain)[0] != "guide" and _ids(got) == ["guide", *(n for n in _ids(plain) if n != "guide")]
    before, after = ({r.node_id: r.score for r in answer.results} for answer in (plain, got))
    assert after == {**before, "guide": pytest.approx(before["guide"] + 1)}
    assert got.warnings == plain.warnings


@pytest.mark.parametrize("off", ["use_rerank", "use_bm25"])
def test_a_query_without_the_reranking_or_the_names_does_not_change(seeded, unraised, off):  # noqa: F811
    _name(seeded, "guide", QUESTION)
    assert _shape(seeded.ask(limit=8, **{off: False})) == _shape(unraised(seeded, limit=8, **{off: False}))


def test_a_query_that_is_no_name_does_not_change(seeded, unraised):  # noqa: F811
    _name(seeded, "guide", "이사할 때의 짐 싸기와 청소와 정리와 버리기")
    got = seeded.ask(limit=8)
    assert "guide" in _ids(got) and _shape(got) == _shape(unraised(seeded, limit=8))


def test_each_of_the_two_searches_counts_its_own_names(seeded, monkeypatch):  # noqa: F811
    """전체에서는 팩 b의 더 닮은 이름만 올라가고, 고른 팩 a의 검색에서는 a의 이름이 올라간다."""
    _name(seeded, "best", QUESTION, "b")
    _name(seeded, "guide", f"{QUESTION} 안내문")
    raised = []

    def watched(items: list[dict[str, Any]], *args: Any) -> list[dict[str, Any]]:
        got, before = raise_named(items, *args), {i["node_id"]: i["rerank_score"] for i in items}
        raised.append([i["node_id"] for i in got if i["rerank_score"] != before[i["node_id"]]])
        return got

    monkeypatch.setattr(query_module, "raise_named", watched)
    got = seeded.ask(packs=("a", "b"), prefer_pack=True, limit=8)
    assert got.selected_packs[0]["pack_id"] == "a" and raised == [["best"], ["guide"]] and _ids(got)[:2] == ["best", "guide"]
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True) and scores[1] > 1


def test_the_name_counts_before_the_fold_and_the_cut(seeded, unraised, monkeypatch):  # noqa: F811
    """본문이 같은 두 노드에서는 이름이 닮은 쪽이 대표이고, 상한 밖의 노드도 올라온다."""
    seeded.add(*NEAR, doc="both")
    seeded.add("twin", NEAR[1], None)
    _name(seeded, "twin", JOINED)
    plain, got = unraised(seeded, limit=8), seeded.ask(limit=8)
    assert [m.node_id for r in plain.results if r.node_id == "near" for m in r.folded_members] == ["twin"]
    assert _ids(got)[0] == "twin" and [m.node_id for m in got.results[0].folded_members] == ["near"]
    monkeypatch.setattr(query_module, "_profile_for_query", _capped(query_module._profile_for_query, 1))
    assert _ids(unraised(seeded, limit=8)) == ["near"] and _ids(seeded.ask(limit=8)) == ["twin"]


def test_the_rerank_server_reads_the_raised_ranking(seeded):  # noqa: F811
    _name(seeded, "guide", QUESTION)
    seeded.hybrid._rerank_server = model = MagicMock()
    model.scores.side_effect = lambda _question, texts: [0.0] * len(texts)
    seeded.hybrid._read_node = lambda node_id, _packs: {"name": QUESTION} if node_id == "guide" else None
    assert _ids(seeded.ask())[0] == "guide"
    asked = model.scores.call_args.args[1]
    assert QUESTION in asked[0] and NEAR[1] in asked


def test_a_version_store_uses_the_name_of_that_time(versions, monkeypatch):  # noqa: F811
    """판본의 이름이 바뀌면 물은 시점의 이름으로 셈한다. PostgreSQL의 노드 BM25는 개정본을 찾지 않으므로(#810) 개정본은
    올라가지 않고, 판본이 아닌 노드는 두 저장소에서 같다."""
    def named(version_key: str, title: str, start: str, end: str | None) -> dict[str, Any]:
        item = law_item("law:L:art3", version_key, body="zz-far omega", valid_from=start, valid_to=end)
        item["content"]["properties"]["title"] = title
        return item

    old, new = "보증금 반환 기준 제3조", "임대차 신고 규칙 제9조"
    ids = [versions.record(batch(named(*args)))["items"][0]["content_id"]
           for args in (("r1", old, "2025-01-01", "2025-06-01"), ("r2", new, "2025-06-01", None))]
    versions.seed_node("plain", props={"summary": "zz-near 보증금 반환 임대차 신고"})
    versions.seed_node("guide", props={"name": "이사 준비 안내"})

    def more(question: str, **at: Any) -> dict[str, float]:
        def scores() -> dict[str, float]:
            return {r["node_id"]: r["score"] for r in versions.query(question, **at)["results"]}

        got = scores()
        with monkeypatch.context() as patch:
            patch.setattr(query_module, "raise_named", lambda items, _question, _hits: items)
            plain = scores()
        assert got.keys() == plain.keys()
        return {node: round(got[node] - plain[node], 3) for node in got if got[node] != plain[node]}

    then = {"valid_at": "2025-03-01"}
    finds = isinstance(versions, SearchEnv)
    assert more(old, **then) == ({ids[0]: 1.0} if finds else {}) and more(new) == ({ids[1]: 1.0} if finds else {})
    assert more(old) == more(new, **then) == {}
    assert more("이사 준비 안내") == {"guide": 1.0}
