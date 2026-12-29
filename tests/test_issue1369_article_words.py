"""#1369: '제38조제1항'이나 '별표 13의'로 물어도 두 낱말 검색이 그 조문과 별표를 찾는다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from typing import Any
from unittest.mock import patch

import pytest

from opencrab.ontology import article_refs
from opencrab.ontology import query as query_module
from opencrab.ontology.article_refs import has_own_word, index_words
from opencrab.ontology.text_cues import Word, query_terms, question_words
from opencrab.stores import _source_fts_rank as rank
from tests import test_issue1322_sure_names as sure_tests
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1322_sure_names import _ask
from tests.test_issue1322_sure_names import make as make  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

TOPIC = ["안전조치", "보고", "점검", "교육", "허가", "취소", "위임", "협의회", "기록", "검사", "비용", "신고", "표시", "보관"]
LAW = {f"law{n}": f"제{n}조({TOPIC[n % 14]}) ① 온실의 관리자는 {TOPIC[n * 5 % 14]} 계획을 세운다." for n in range(1, 161)}
LAW |= {"law38-2": "제38조의2(비용의 특례) ① 온실의 관리자는 계획을 세운다."}
CITES = {f"cite{k}": f"제{161 + k}조({TOPIC[k]}) 제38조제1항에 따른 {TOPIC[k * 5 % 14]}은 관리자가 정한다." for k in range(12)}
ANNEX = {f"annex{n}": f"[별표 {n}] {TOPIC[n % 14]}의 기준. 온실의 {TOPIC[n * 5 % 14]} 항목을 적는다." for n in range(1, 61)}


@pytest.mark.parametrize(("question", "words"), [
    ("제38조제1항은 무엇을 정하나", ["제38조"]), ("제38조의2제1항", ["제38조의2"]), ("38조의2제1항", ["제38조의2"]),
    ("제 38 조", ["제38조"]), ('"제 38 조"', ["제38조"]), ("\x1f제 38 조의2", ["제38조의2", "제 38 조의2"]),  # 다시 찾을 때는 구절로도 찾는다(#1475).
    ("제038조, 제３８조", ["제38조"]), ("별표13", ["별표 13", "별표13"]), ("별표 13의 기준", ["별표 13", "별표13"]), ("별표 13의2", ["별표 13의2", "별표13의2"]),
    ("제3조의 2", ["제3조의2", "제3조"]), ("제3조의 2가지 요건", ["제3조"]), ("제3조의1항", ["제3조"]),
    ("제38조와 제39조제2항", ["제38조", "제39조"]),
    ("세액공제 5조 원", []), ("별표 2개만", []), ("별표 제3호", []), ("세액공제3조원 확대", []), ("세액공제3조5천억 확대", []), ("세액공제3조 5000억 확대", []), ("세액공제3조 5천억원", []), ("제3조 5항", ["제3조"]), ("제3조 원칙", ["제3조"]), ("제3조 원상회복", ["제3조"]), ("별지 3", []), ("제1조합", []), ("온실의 점검 13건", []), ("", []),
])
def test_the_words_of_the_numbers(question, words):
    assert index_words(question) == words


@pytest.mark.parametrize(("question", "added"), [
    ("제38조제1항", [("제38조", ("제38조",))]), ("별표 13의 기준", [("별표 13", ()), ("별표13", ("별표13",))]), ("별표13", [("별표 13", ())]),
    ("제38조는 무엇인가", []), ("제38조", []), ("제38조 제38조제1항", []), ("제38조의2", []), ("온실의 점검", []), ("KT4417은 13의", []),
])
def test_only_a_number_that_is_no_word_yet_is_added(question, added):
    """두 번 세면 그 번호의 무게가 두 배가 된다."""
    words = question_words(question)
    assert rank.phrases(question) == [*words, *(Word(*each) for each in added)]
    terms, forms = query_terms(question)
    added = [each for each in added if " " not in each[0]]  # 구절은 원문 검색만 찾는다.
    own = [word.stems[0].lower() if word.token == "KT4417은" else word.token for word in words]
    assert [term for term in terms if term not in forms] == own + [token for token, _stems in added]


@pytest.mark.parametrize(("question", "token", "number"), [
    ("별표13의 기준", "별표13의", "별표13"), ("제38조의2에서 정한 것", "제38조의2에서", "제38조의2"),
])
def test_a_number_with_a_particle_is_one_word(make, question, token, number):  # noqa: F811
    """따로 더하면 '별표13의'라고 적힌 글이 한 자리에서 두 몫을 받는다."""
    [word] = [word for word in rank.phrases(question) if number in (word.token, *word.stems)]
    assert word == Word(token, (number,))
    hits = make({}, {"cite": f"{token} 표를 본다", "own": f"{number} 표를 본다"})._fts_search(question, None, 5, pack_ids=["a"])
    assert {hit["node_id"] for hit in hits} == {"cite", "own"} and hits[0]["score"] == hits[1]["score"]
    if number.startswith("제"):
        terms, forms = query_terms(question)
        assert terms.count(number) == 1 and forms[number].reading and forms[number].name == token


@pytest.mark.parametrize("words", [("제38조까지는", "제38조는"), ("제38조까지는", "제38조에서만"), ("제38조는", "제38조의")])
def test_the_order_of_two_words_with_the_article_changes_nothing(words):
    """두 낱말이 함께 갖는 조문은 어느 쪽의 꼴도 아니다. 앞의 낱말의 꼴로 세면 물은 차례에 따라 점수가 달라진다."""
    (terms, forms), (turned, turned_forms) = query_terms(" ".join(words)), query_terms(" ".join(words[::-1]))
    assert sorted(terms) == sorted(turned) and forms == turned_forms
    assert forms["제38조"].name == "제38조" and terms.count("제38조") == 1


def test_an_annex_of_one_digit_is_not_added_to_the_node_question(make):  # noqa: F811
    """색인에는 '별표12'의 조각 '별표1'도 있어, 더하면 다른 별표를 인용한 노드가 앞에 온다."""
    assert "별표1" not in query_terms("별표 1의 기준")[0] and "별표12" in query_terms("별표 12의 기준")[0]
    assert "제8조" in query_terms("제8조제1항")[0]
    hq = make({**ANNEX, **{f"cite{k}": f"제{130 + k}조({TOPIC[k]}) 별표1{k % 9 + 1}에 따라 관리자가 정한다." for k in range(12)}})
    hits, _ = hq._bm25_search_with_warnings("별표 1", pack_ids=["a"], spaces=None, limit=5)
    assert hits[0]["node_id"] == "annex1"


@pytest.fixture(params=["single", "five"])
def ask(request, make, tmp_path, monkeypatch):  # noqa: F811
    """인용한 조문이 그 조문보다 질문에 조금 가까운 저장소. (답의 id들, 'question:' 경고들)"""
    def near(text: str) -> float:
        return 0.72 if "에 따른" in text or "위반한" in text else 0.7

    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[c := near(t), (1 - c * c) ** 0.5] if len(t) > 20 else [1.0, 0.0] for t in texts])
    opened: list[SearchEnv] = []

    def load(nodes: dict[str, str], sources: dict[str, str]) -> Any:
        if request.param == "five":
            hq = make(nodes, sources)

            def told(question: str) -> Any:
                outcome = _ask(hq, question)
                return [r.node_id for r in outcome.results], [w for w in outcome.warnings if w.startswith("question:")]
            return told
        env = SearchEnv(tmp_path / f"s{len(opened)}", monkeypatch, install=False)
        opened.append(env)
        for key, text in nodes.items():
            env.seed_node(key, props={"summary": text})
        for key, text in sources.items():
            env.seed_source(key, text, node_id=key)

        def answered(question: str) -> Any:
            got = env.query(question, pack_ids=[PACK], limit=10)
            return [r["node_id"] for r in got["results"]], [w for w in got.get("warnings", []) if w.startswith("question:")]
        return answered

    yield load
    for env in opened:
        env.close()


def test_a_source_with_the_article_or_the_annex_is_found(ask):
    penalty = {"penalty": "제161조(벌칙) 제38조제1항을 위반한 자에게는 과태료를 물린다."}
    law, annex = ask({}, {**LAW, **penalty}), ask({}, ANNEX)
    for question in ("제38조", "제38조제1항", "산들조례 제38조제1항은 무엇을 정하나"):
        ids, warned = law(question)
        assert "law38" in ids[:2] and not warned, question
    assert law("제38조의2제1항")[0][0] == law("제38조의2는")[0][0] == "law38-2"
    assert law("제38조의9제1항")[1] and "law38-2" not in law("제38조의9제1항")[0][:1]
    for question in ("별표 13", "별표13", "별표 13의 기준", "별표13의 기준은?"):
        ids, warned = annex(question)
        assert "annex13" in ids and not warned, question
    assert annex("별표13")[0][0] == "annex13"
    [line] = annex("별표 99의 기준")[1]
    assert "별표 99" in line


@pytest.mark.parametrize("where", ["node", "source"])
def test_the_article_comes_before_the_ones_that_cite_it(ask, where):
    """더한 조문을 적힌 낱말과 한 묶음으로 세면 그 조문과 인용한 조문의 점수가 같아진다."""
    rows = {**LAW, **CITES}
    told = ask(rows if where == "node" else {}, rows if where == "source" else {})
    for question in ("제38조는 무엇을 정하나", "제38조 제1항은 무엇을 정하나", "제38조제1항은 무엇을 정하나", "제38조제1항 내용", "제38조제1항을 알려 줘"):
        ids, warned = told(question)
        assert "law38" in ids and [i for i in ids if i.startswith("cite")] and not warned, question
        assert where == "source" or "제38조제1항" not in question or ids[0] == "law38", question


@pytest.mark.parametrize(("question", "text", "own"), [
    ("제38조제1항은 무엇을 정하나", "제38조(보고) ① 관리자는", True), ("제38조", "제40조 제38조제1항에 따른", False),
    ("제38조", "온실법제38조 위반", False), ("제38조", "제138조(점검)", False), ("제38조", "제38조의2(특례)", False), ("제38조의2제1항", "제38조의2(특례)", True),
    ("별표 13의 기준", "[별표 13] 점검", True), ("별표13", "「별표13」", True), ("별표 1", "[별표 13] 점검", False),
    ("제38조", "제 38 조 (보고)", True), ("제38조", "제38 조", True), ("제38조의2", "제 38 조의 2 (특례)", True),
    ("제38조", "제 138 조", False), ("제38조", "제 38 조제1항", False), ("제38조", "제 38 조 의2 (특례)", False), ("제38조", "제38조 의무", True),
    ("제38조", "제38조 의 2가지 요건", True), ("제38조", "제38조 의 12개 요건", True), ("제38조", "제38조 의 12", False), ("별표 13", "별표 13 의 3가지 기준", True),
    ("별표 13", "별표 13 의 3", False),
    ("별표 13", "[별표  13] 점검", True), ("별표 13", "별표\t13", True), ("별표 13", "별표  130", False),
    ("제3조와 제38조", "제38조(보고)", True), ("온실의 점검", "제38조(보고)", False), ("", "", False),
])
def test_a_text_with_the_number_as_its_own_word(question, text, own):
    assert has_own_word(question, ["다른 글", text]) is own
    assert has_own_word(question, []) is False


def test_a_found_article_keeps_the_weight_of_the_similarity_at_one(make, monkeypatch):  # noqa: F811
    """#1432: 유사도로는 제38조와 제138조를 가르지 못한다. 몫을 키우면 그 조문을 인용한 조문이 앞에 온다."""
    def near(text: str) -> float:
        return 1.0 if text.endswith("정하나") else 0.72 if "에 따른" in text else 0.7

    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[c := near(t), (1 - c * c) ** 0.5] for t in texts])
    hq = make({**LAW, **CITES})

    def first_and_cover(question: str) -> tuple[str | None, float]:
        with patch.object(query_module, "mix_similarity", wraps=query_module.mix_similarity) as mix:
            return _ask(hq, question).results[0].node_id, mix.call_args.args[2]

    asked = "제38조는 무엇을 정하나"
    assert first_and_cover(asked) == ("law38", 1.0)
    assert first_and_cover("제999조는 무엇을 정하나")[1] < 1, "그 번호의 글이 없으면 다른 질문과 같다"
    monkeypatch.setattr(article_refs, "has_own_word", lambda *_: False)
    first, cover = first_and_cover(asked)
    assert first != "law38" and cover < 1


def test_the_source_search_scores_the_article_above_the_ones_that_cite_it(make):  # noqa: F811
    hits = make({}, {**LAW, **CITES})._fts_search("제38조제1항을 알려 줘", None, 20, pack_ids=["a"])
    assert hits[0]["node_id"] == "law38" and {hit["node_id"] for hit in hits[1:]} == CITES.keys()
    assert hits[0]["score"] > 1.5 * hits[1]["score"]


def test_an_added_article_is_no_name(make):  # noqa: F811
    """없는 이름의 경고(#1302)와 드문 이름의 자리(#1218)는 그대로다."""
    hits = make({}, LAW)._fts_search("제99조의7제1항 별표 77의 기준", None, 5, pack_ids=["a"])
    assert hits.absent_names == frozenset() == hits.common_names
    hits = make({}, LAW)._fts_search("제38조제1항", None, 5, pack_ids=["a"])
    assert [set(hit) & {"_rare_name", "_sure_names"} for hit in hits] == [set()]
