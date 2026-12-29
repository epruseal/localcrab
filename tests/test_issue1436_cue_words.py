"""관계를 묻는 단서를 낱말로만 맞힌다(#1436). "openclaw" 안의 "law"는 단서가 아니다."""

from __future__ import annotations

import random
import re
import tracemalloc

import pytest

from opencrab.ontology.query import _profile_for_query
from opencrab.ontology.reranker import Reranker, mix_similarity
from opencrab.ontology.text_cues import (
    _LETTERS,
    _NOT_CUE_RE,
    _SURE_NAME_RE,
    QUERY_MULTIHOP_CUES,
    RELATION_CUES,
    found_cues,
)

# 단서를 품었지만 관계를 묻지 않는 낱말과 이름.
OTHER_WORDS = [
    "openclaw", "claw", "flaw", "lawn", "exchange", "interchange", "asterisk", "Delaware", "Lawrence", "lawson", "changeling",
    "échange", "e\u0301change", "\u1e1flaw", "OpenClaw", "change_log", "riskScore", "law38", "ChangeLog", "__risk_table__", "claim_law", "claim__law",
]
CUE_WORDS = {
    "law": "law", "laws": "law", "LAW": "law", "Lawful": "law", "lawyers": "law", "lawsuit": "law", "lawmakers": "law",
    "lawless": "law", "lawgiver": "law", "lawbreaker": "law", "by-law": "law", "high-risk": "risk",
    "law는": "law", "관련law": "law", "why": "why", "WHY?": "why", "_why_": "why", "_laws_": "law", "**why**": "why",
    "change": "change", "changes": "change", "changed": "change", "change-log": "change", "regulations": "regulation",
    "risks": "risk", "risky": "risk", "risk-free": "risk", "reason's": "reason", "reasoning": "reason", "because": "because",
    "law×flaw": "law", "변경이력": "변경", "이유는": "이유", "openclaw의 변경이력": "변경", "openclaw law": "law",
}


def _rows(source: str, texts: dict[str, str]) -> list[dict]:
    return [{"node_id": name, "text": text, "source": source, "score": 1.0 - i / 100} for i, (name, text) in enumerate(texts.items())]


def _scores(question: str, vector: dict[str, str], words: dict[str, str]) -> list[tuple[str, float]]:
    return [(row["node_id"], row["rerank_score"])
            for row in Reranker().rerank(question, [_rows("vector", vector), _rows("keyword", words)])]


def _boosted(question: str) -> bool:
    """질문과 겹치지 않는 글 하나를 낱말 검색만 찾았다. 가산이 없으면 점수는 등수의 몫 그대로다."""
    [(_, score)] = _scores(question, {}, {"only": "점검 일지"})
    return score > 0.5


def _widened(question: str) -> bool:
    profile = _profile_for_query(question, 10, 1)
    limits = (profile.vector_limit, profile.bm25_limit, profile.graph_limit, profile.anchor_limit)
    assert limits in ((40, 60, 60, 6), (80, 100, 100, 12)) and (limits[0] == 80) == (profile.graph_depth > 1)
    return limits[0] == 80


@pytest.mark.parametrize("word", OTHER_WORDS)
def test_a_cue_inside_another_word_is_not_a_relation_question(word):
    assert found_cues(f"{word} 설정", RELATION_CUES) == []
    assert not _widened(f"{word} 설정") and not _boosted(f"{word} 설정")


@pytest.mark.parametrize(("word", "cue"), CUE_WORDS.items())
def test_a_cue_word_is_still_a_relation_question(word, cue):
    """후보의 상한(query.py)과 순위의 배수(reranker.py)가 함께 켜진다."""
    assert found_cues(f"{word} 설정", RELATION_CUES) == [cue]
    assert _widened(f"{word} 설정") and _boosted(f"{word} 설정")


@pytest.mark.parametrize("cue", RELATION_CUES)
def test_every_relation_cue_matches_itself(cue):
    assert cue in found_cues(cue, RELATION_CUES) and _widened(cue) and _boosted(cue)


@pytest.mark.parametrize(("word", "depth"), [
    *((cue, 3) for cue in QUERY_MULTIHOP_CUES), ("connected", 3), ("causes", 3), ("multi-hop", 3), ("supply-chain", 3), ("multiple", 3), ("effective", 3),
    ("interconnect", 1), ("langchain", 1), ("Connecticut", 1), ("causeway", 1), ("chainsaw", 1), ("chain_id", 1),
    # "because"는 관계 단서지만 안의 "cause"는 단서가 아니다.
    ("because", 2),
])
def test_the_multi_hop_cues_follow_the_same_rule(word, depth):
    assert _profile_for_query(f"{word} 설정", 10, 1).graph_depth == depth


@pytest.mark.parametrize("cue", [cue for cue in QUERY_MULTIHOP_CUES if cue not in RELATION_CUES])
def test_a_cue_only_for_the_depth_changes_no_score(cue):
    """여러 단계만 묻는 단서는 후보를 넓히고 순위의 배수는 켜지 않는다."""
    assert _widened(cue) and not _boosted(cue)


def test_a_product_name_ranks_as_a_name_without_a_cue():
    """질문과 글의 이름을 함께 바꾸면 순위와 점수가 같다. 더 가까운 답이 이름만 스친 글에 밀리지 않는다."""
    def ask(name: str) -> list[tuple[str, float]]:
        ranked = Reranker().rerank(f"{name} 설정 파일", [
            _rows("vector", {"answer": "설정은 홈 폴더의 json 파일에 있다", "noise1": "점검 일지 1", "noise2": "점검 일지 2"}),
            _rows("keyword", {"mention": f"{name} 파일 목록을 지웠다", "noise1": "점검 일지 1"})])
        near = {"answer": 0.7, "mention": 0.6, "noise1": 0.1, "noise2": 0.1}
        return [(row["node_id"], row["rerank_score"]) for row in mix_similarity(ranked, near, ranked.cover)]

    assert ask("openclaw") == ask("lanternbox")
    assert ask("openclaw")[0][0] == "answer"


@pytest.mark.parametrize(("text", "holds"), [("laws of motion", True), ("LAW 점검", True), ("openclaw 점검", False), ("law_id 점검", False),
                                             ("riskScore 점검", False), ("Risk Score 점검", True)])
def test_the_cues_of_a_result_follow_the_same_rule(text, holds):
    """질문의 단서가 결과의 글에 낱말로 있을 때만 0.08을 더한다. 같은 등수의 두 글이라 점수의 차이는 그 가산뿐이다."""
    def ask(body: str) -> float:
        [row] = Reranker().rerank("law risk", [_rows("vector", {"only": body})], use_bm25_cross=False)
        return row["rerank_score"]

    assert ask("점검") == 1.0
    assert ask(text) == (1.08 if holds else 1.0)


@pytest.mark.parametrize("space", [" ", "\n", "\t", "\r\n", "\u00a0", "\u3000", "\u200b"])
@pytest.mark.parametrize("place", ["metadata", "graph_context"])
def test_a_cue_in_a_property_counts_after_any_space(place, space):
    """속성의 줄바꿈이 다음 낱말에 붙은 글자로 읽히지 않는다. 목록과 안쪽 dict의 값, 키도 본다."""
    def ask(value: object) -> float:
        [row] = Reranker().rerank("law", [[{"node_id": "only", "text": "점검", "source": "vector", "score": 1.0, place: value}]],
                                  use_bm25_cross=False)
        return row["rerank_score"]

    assert ask({"summary": f"점검{space}law"}) == ask({"notes": [{"summary": f"점검{space}law"}]}) == ask({"law": "점검"}) == 1.08
    assert ask({"summary": f"점검{space}openclaw"}) == 1.0


def _cues_word_by_word(text: str, cues: list[str]) -> list[str]:
    """온 글을 낱말로 나누어 보는 느린 기준."""
    words = [word.strip("_").lower() for word in re.findall(rf"[{_LETTERS}_]+", text) if not _SURE_NAME_RE.match(word)]
    return [cue for cue in cues if (any(word.startswith(cue) and not _NOT_CUE_RE.match(word) for word in words)
                                    if cue.isascii() else cue in text)]


def test_reading_only_the_places_of_a_cue_gives_the_same_answer():
    cues = [*dict.fromkeys((*RELATION_CUES, *QUERY_MULTIHOP_CUES))]
    parts = [*cues, "openclaw", "lawn", "Law", "RISK", "Why", "Id", "A", "s", "ed", "4", "é", "e\u0301", "\u1e1f", "İ", "×", "는", "의",
             "_", "__", "___", "-", ".", "\n", " ", " ", " "]
    chance = random.Random(1436)
    for _ in range(20_000):
        text = "".join(chance.choice(parts) for _ in range(chance.randint(1, 9)))
        assert found_cues(text, cues) == _cues_word_by_word(text, cues), repr(text)


def test_a_long_text_is_not_cut_into_words():
    """글의 길이에 상한이 없다(#1257). 소문자로 바꾼 사본 말고는 글만큼 큰 것을 만들지 않는다."""
    text = "openclaw exchange risk_score " * 20_000
    tracemalloc.start()
    try:
        assert found_cues(text, RELATION_CUES) == []
        assert tracemalloc.get_traced_memory()[1] < 3 * len(text)
    finally:
        tracemalloc.stop()


def test_a_letter_with_a_longer_small_form_moves_no_place():
    assert found_cues("İİİ law riskScore", RELATION_CUES) == ["law"]


def test_a_cue_counts_once_and_keeps_the_order_of_the_list():
    assert found_cues("변경 law laws change why", RELATION_CUES) == ["why", "change", "law", "변경"]
    assert found_cues("", RELATION_CUES) == []
