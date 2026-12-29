"""#1338, #1432: 질문의 낱말이 글에 덜 담겼을수록 유사도의 몫을 크게 한다.

저장소는 진짜이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from opencrab.ontology import query as query_module
from opencrab.ontology import reranker
from opencrab.ontology.reranker import Reranker, _cross_scores, mix_similarity
from tests.test_issue1258_similarity import _Env

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

SPOKEN = "차를 세워 둘 때 돈이 얼마나 들어?"
COPIED = "우산 대여 장소와 반납 기한"
# 글마다 (글, SPOKEN과의 유사도, COPIED와의 유사도).
TEXTS = {
    "parking": ("주차 요금은 삼십 분에 천 원이고 하루 상한은 만 원이다", 0.66, 0.2),
    "umbrella": ("비가 올 때 우산 대여 장소와 반납 기한을 안내한다", 0.3, 0.5),
    "locker": ("물품 보관함은 지하 일 층에 있고 이틀 뒤에 비운다", 0.35, 0.62),
}


@pytest.fixture
def ask(tmp_path, monkeypatch):
    env = _Env(tmp_path)
    mix = query_module.mix_similarity

    def _ask(question: str, *, even: bool = False, **kw: Any) -> list[tuple[str, float]]:
        """``even``이면 유사도의 몫이 늘 1인 제품의 답을 준다. 대조군이다."""
        place = 2 if question == COPIED else 1
        env.vec.reset_collection()
        env.embed.cosine = {question: 1.0}
        for node, row in TEXTS.items():
            env.add(node, row[0], row[place], doc="both")
        with monkeypatch.context() as patch:
            if even:
                patch.setattr(query_module, "mix_similarity", lambda items, similarity, _cover: mix(items, similarity))
            return [(r.node_id, r.score) for r in env.hybrid.query(question, pack_ids=["a"], limit=3, **kw).results]

    yield _ask
    env.close()
    env.vec.close()


def test_a_text_with_one_common_word_goes_behind_the_text_with_the_meaning(ask):
    assert ask(SPOKEN, even=True)[0][0] == "umbrella", "몫이 늘 1이면 '때' 하나가 맞은 글이 첫 자리다"
    got = ask(SPOKEN)
    assert got[0][0] == "parking"
    assert [score for _, score in got] == sorted((score for _, score in got), reverse=True)


def test_a_question_in_the_words_of_a_text_still_finds_that_text(ask):
    assert ask(COPIED, even=True)[0][0] == ask(COPIED)[0][0] == "umbrella"


def test_an_unmatched_identifier_does_not_restore_equal_weights(ask):
    question = f"{SPOKEN} ZX90R"
    assert ask(question, even=True)[0][0] == "umbrella"
    assert ask(question)[0][0] == "parking"


def test_an_identifier_that_left_the_space_cannot_change_the_weight(tmp_path, monkeypatch):
    """낱말 검색에서 찾았지만 원문 확인 때 빠진 식별자는 남은 글의 차례를 바꾸지 않는다(#1371)."""
    env = _Env(tmp_path)
    question = f"{SPOKEN} ZX90R"
    env.embed.cosine[question] = 1.0

    def results():
        answer = env.hybrid.query(question, pack_ids=["a"], spaces=["evidence"], limit=3)
        return [(r.node_id, r.score) for r in answer.results]

    try:
        for node, (text, cosine, _) in TEXTS.items():
            env.add(node, text, cosine, doc="both")
        expected = results()
        assert expected[0][0] == "parking"
        env.add("moving", "ZX90R", None)
        search = env.vec.query

        def move_then_search(**kwargs):
            env.add("moving", "ZX90R", None, space="concept")
            return search(**kwargs)

        monkeypatch.setattr(env.vec, "query", move_then_search)
        assert results() == expected
    finally:
        env.close()
        env.vec.close()


def test_a_found_identifier_and_a_failed_vector_search_do_not_use_the_cover(tmp_path, monkeypatch):
    """#1432: 몫의 상한을 바꿔도 이 두 질의의 답과 점수는 그대로다."""
    env = _Env(tmp_path)
    try:
        for node, (text, cosine, _) in TEXTS.items():
            env.add(node, text, cosine, doc="both")
        env.add("code", "ZX90R 안내", 0.1, doc="both")

        def ask(question: str) -> list[Any]:
            env.embed.cosine[question] = 1.0
            answers = []
            for share in (2, 6):
                monkeypatch.setattr(reranker, "_NO_WORDS", share)
                found = env.hybrid.query(question, pack_ids=["a"], limit=4)
                answers.append(([(r.node_id, r.score) for r in found.results], found.warnings))
            return answers

        old, new = ask(f"{SPOKEN} ZX90R")
        assert old == new and "code" in dict(new[0])
        old, new = ask(SPOKEN)
        assert old != new, "대조군이다"
        env.embed.broken = True
        old, new = ask(f"{SPOKEN} 요금")
        assert old == new and new[0] and new[1]
    finally:
        env.close()
        env.vec.close()


def test_the_example_of_the_issue_1432():
    question = "겨울에 물 나오는 데가 얼어 터지면 누가 돈 내?"
    rows = {"right": ("동파로 수도관이 파손된 경우의 수리비는 임대인이 부담한다.", 0.71), "words0": ("누가 돈 내고 겨울에 바다를 가나", 0.43),
            "words1": ("물 나오는 데가 막히면 거름망을 씻는다", 0.48), "words2": ("겨울에 물 마시는 습관을 들이는 법", 0.44)}
    legs = {"vector": ("right", "words1"), "bm25": ("words0", "words1", "words2"), "keyword": ("words1", "words0")}
    found = Reranker().rerank(question, [[{"node_id": n, "text": rows[n][0], "source": source} for n in nodes] for source, nodes in legs.items()],
                              top_k=None, counts=(1000, {}))
    mixed = mix_similarity(found, {node: cosine for node, (_, cosine) in rows.items()}, found.cover)
    assert [(i["node_id"], i["rerank_score"]) for i in mixed] == [("right", 0.6135), ("words1", 0.579), ("words0", 0.5091), ("words2", 0.4477)]


def test_a_question_without_a_word_follows_the_similarity(ask):
    assert [node for node, _ in ask("?!")] == ["parking", "locker", "umbrella"]


def _ranked(question: str, *texts: str, **kw: Any) -> Any:
    return Reranker().rerank(question, [[{"node_id": f"n{i}", "text": text, "source": "vector"} for i, text in enumerate(texts)]], **kw)


@pytest.mark.parametrize(("texts", "cover"), [
    (("사과 배포", "감자 고추"), 1),                                  # 모든 낱말, 평균 길이
    (("사과 배포", "감자 고추 " * 40), 1),                            # 짧은 글의 점수는 이상적인 글보다 높다
    (("사과 고추", "감자 고추"), 0.5),
    (("고추 양파", "감자 고추"), 0),
])
def test_the_cover_is_the_part_of_the_words_that_the_best_text_has(texts, cover):
    assert _ranked("사과 배포", *texts).cover == pytest.approx(cover)
    assert 0.5 < _ranked("사과 배포", "사과 배포 " + "감자 고추 " * 40, "사과").cover < 1, "긴 글의 낱말은 덜 센다"


@pytest.mark.parametrize("question", ["ZX90R에서 창고 열쇠", "창고에서 열쇠를"])
def test_a_text_that_is_the_question_covers_it(question):
    """이름과 조사가 붙은 낱말은 여러 꼴로 나뉘어도 한 낱말로 센다."""
    assert _ranked(question, question).cover == pytest.approx(1)


def test_the_reference_text_repeats_the_words_of_the_question():
    assert _ranked("apple apple", "apple").cover == pytest.approx(14 / 17)


def test_a_high_median_also_helps_a_text_without_a_vector():
    similarity = {"word": 0.8, "near": 1.0}
    scores = [next(i["rerank_score"] for i in mix_similarity(ITEMS, similarity, cover) if i["node_id"] == "bare")
              for cover in (1.0, 0.0)]
    assert scores == [0.75, 0.8625]


def test_a_rare_word_counts_more_for_the_cover():
    texts, counts = {"rare": "가온", "common": "먼저"}, (100, {"가온": 1, "먼저": 60})
    rare, common = (_cross_scores("가온 먼저", {key: texts[key]}, counts).cover for key in texts)
    assert 0 < common < 0.5 < rare < 1


def test_zero_reference_score_gives_no_cover(monkeypatch):
    """정상적인 문서 빈도에서는 기준 점수가 양수다. 가중치가 모두 빠진 경우도 0으로 나누지 않는다."""
    monkeypatch.setattr("opencrab.ontology.reranker.query_idf", lambda *args: {})
    ranked = _ranked("사과", "사과")
    assert ranked.cover == 0 and ranked[0]["rerank_score"] == 0.5


def test_the_cover_of_nothing_and_of_no_word_score():
    assert _ranked("!!!", "사과").cover == 0 and _ranked("사과", "").cover == 0
    assert _ranked("사과", "감자", use_bm25_cross=False).cover == 1 and Reranker().rerank("사과", []).cover == 1
    assert _ranked("사과", "사과", "감자", top_k=1).cover == 1


ITEMS = [{"node_id": n, "rerank_score": s} for n, s in (("word", 1.0), ("bare", 0.6), ("near", 0.4))]


@pytest.mark.parametrize(("cover", "want"), [
    (1.0, [("word", 0.65), ("bare", 0.55), ("near", 0.55)]),        # 몫 1
    (0.5, [("near", 0.64), ("bare", 0.52), ("word", 0.44)]),        # 몫 4
    (0.0, [("near", 0.6625), ("bare", 0.5125), ("word", 0.3875)]),  # 몫 7
])
def test_the_fewer_words_the_more_the_similarity_weighs(cover, want):
    similarity = {"word": 0.3, "near": 0.7}
    mixed = mix_similarity(ITEMS, similarity, cover)
    assert [(i["node_id"], i["rerank_score"]) for i in mixed] == want
    assert mix_similarity(ITEMS, {}, cover) is ITEMS
    if cover == 1:
        assert mixed == mix_similarity(ITEMS, similarity)
