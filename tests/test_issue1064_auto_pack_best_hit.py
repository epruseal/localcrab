"""#1064: 본문 탐침은 가장 잘 맞은 문서로 팩을 고르고, 확신이 없으면 고르지 않는다.

자료는 지어낸 것이다. 틀리게 고르면 정답이 결과에서 통째로 빠지고, 고르지 않으면 전체에서 찾는다. 그래서 고르지 않는
경우도 받아들임 기준이다.
"""

from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest

from opencrab.ontology import pack_registry
from opencrab.ontology.pack_registry import (
    PER_PACK_PROBE_LIMIT,
    PackInfo,
    _choose_by_content,
    _whole_tokens,
    choose_packs,
)
from opencrab.services.pack_selection import AUTO_PACK_BELOW_THRESHOLD, resolve_packs
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_doc_store_equivalence import pg_store as pg_store

needs_node_bm25 = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                     reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
QUESTION = "What score is required to earn the Zephyr badge?"


class Probe:
    """팩마다 질의의 낱말이 든 문서를 많이 맞은 순서로 낸다."""

    def __init__(self, texts: dict[str, list[str]], *, batch: bool = True):
        self.texts, self.calls = texts, 0
        if batch:
            self._bm25_search_per_pack = self._per_pack
            self._fts_search_per_pack = lambda *a, **k: {}

    def _hits(self, question, pack, limit):
        want = _whole_tokens(question)
        hits = [{"pack_id": pack, "text": t, "score": float(len(want & _whole_tokens(t)))} for t in self.texts[pack]]
        return sorted((h for h in hits if h["score"]), key=lambda h: -h["score"])[:limit]

    def _per_pack(self, question, spaces, limit, *, pack_ids):
        self.calls += 1
        return {p: self._hits(question, p, limit) for p in pack_ids}

    def _bm25_search(self, question, spaces, limit, *, pack_ids):
        self.calls += 1
        return self._hits(question, pack_ids[0], limit)

    def _fts_search(self, question, spaces, limit, *, pack_ids):
        return []


def choose(question: str, texts: dict[str, list[str]], **kwargs) -> tuple[str, list[str]] | None:
    packs = [PackInfo(pack_id=p) for p in texts]
    results = [_choose_by_content(question, order, Probe(texts, **kwargs), None)[0] for order in (packs, packs[::-1])]
    assert results[0] == results[1], "the order of the candidates must not matter"
    return (results[0][0][0].pack_id, results[0][0][2]) if results[0] else None


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("size", [0, 1, 40, 400])
@pytest.mark.parametrize("name", ["clinic", "zz_clinic"])
def test_the_size_of_a_pack_does_not_choose_it(name, size, batch):
    """이슈의 재현. 흔한 말이 여러 문서에 흩어진 큰 팩이 이름이 든 문서를 이기지 않는다."""
    texts = {
        "handbook": ["Zephyr badge: a score of at least 80 percent earns the Zephyr badge."],
        name: ["What is required before a trial starts.", "Patients earn a score for each task."]
              + [f"Note {i}: the score of the group." for i in range(size)],
    }
    assert choose(QUESTION, texts, batch=batch) == ("handbook", ["badge", "score", "zephyr"])


def test_words_from_several_documents_do_not_add_up():
    texts = {"scattered": ["alpha one", "beta two", "gamma three"], "together": ["alpha beta note"], "none": ["delta"]}
    assert choose("alpha beta gamma", {**texts, "third": ["gamma four"]}) == ("together", ["alpha", "beta"])


def test_a_rare_word_outweighs_common_ones():
    texts = {f"p{i}": ["common words of this text"] for i in range(40)}
    texts["p7"] = ["zephyr of"]
    texts["p8"] = ["common words of this other text"]
    assert choose("common words this zephyr", texts) == ("p7", ["zephyr"])


@pytest.mark.parametrize("packs", [3, 10, 100])
def test_common_words_choose_no_pack(packs):
    texts = {f"p{i}": [f"the score of task {i}", "what is required"] for i in range(packs)}
    texts["p0"].append("what score was required")
    assert choose("what score is required", texts) is None


@pytest.mark.parametrize("packs,holders,chosen", [(1, 1, True), (2, 1, True), (2, 2, False), (3, 2, True), (3, 3, False), (40, 2, True), (40, 3, False),
                                                 (100, 5, True), (100, 6, False)])
def test_how_rare_a_word_must_be(packs, holders, chosen):
    texts = {f"p{i:03}": ["zephyr note" if i < holders else "other note"] for i in range(packs)}
    assert (choose("zephyr", texts) is not None) == chosen


def test_split_evidence_chooses_no_pack():
    """가장 드문 낱말이 다른 팩에만 있다. 어느 쪽인지 알 수 없다."""
    texts = {f"o{i}": ["filler"] for i in range(40)}
    texts |= {"many": ["alpha beta gamma"], "many2": ["alpha beta gamma"], "one": ["zephyr"]}
    assert choose("alpha beta gamma", texts)[0] in ("many", "many2")
    assert choose("alpha beta gamma zephyr", texts) is None


def test_asking_words_do_not_count():
    """설계 판정의 반례. 작은 저장소에서는 what도 zephyr만큼 드물어서, 세면 clinic이 이긴다."""
    question = "What score is required for the Zephyr badge?"
    texts = {"handbook": ["Zephyr badge: 80 points.", "Minimum score: 80", "Required: 80 points"],
             "clinic": ["What score is required before surgery?"]}
    for more in ({}, {"other": ["other notes"]}, {f"o{i}": ["other notes"] for i in range(99)}):
        assert choose(question, {**texts, **more}) == ("handbook", ["badge", "zephyr"])
    assert choose("왜 어떻게", {"a": ["왜 어떻게"], "b": ["바다"], "c": ["사과"]}) is None


@pytest.mark.parametrize("title,question", [("무엇이든 상담소", "무엇이든 상담소 이용 시간"), ("What If", "what if chapter list"),
                                           ("어떻게", "어떻게 자료 목록")])
def test_a_pack_named_with_an_asking_word(title, question):
    """물음의 꼴을 만드는 말은 본문으로 고를 때만 뺀다. 팩의 이름으로 고르는 앞 단계는 그대로다."""
    named = PackInfo(pack_id="named", title=title)
    assert choose_packs(question, [PackInfo(pack_id="other", title="바다"), named])[0][0] == named


def test_only_the_whole_asking_word_is_left_out():
    """"무엇이든"은 목록에 없는 다른 낱말이라 본문에서도 센다."""
    texts = {"right": ["무엇이든 상담"], "other": ["상담 시간"], "third": ["바다"]}
    assert choose("무엇이든 상담", texts) == ("right", ["무엇이든", "상담"])


def test_two_candidates():
    """후보가 둘이면 낱말마다 있는 팩이 하나 아니면 둘이다. 한쪽에만 있는 낱말로만 고르고, 근거가 갈리면 고르지 않는다."""
    assert choose("zephyr score", {"a": ["zephyr score"], "b": ["the score"]}) == ("a", ["score", "zephyr"])
    assert choose("minimum score", {"a": ["minimum score"], "b": ["minimum score of the group"]}) is None
    # 흔한 낱말 셋이 맞은 문서와 한쪽에만 있는 낱말이 둘 맞은 문서.
    texts = {"a": ["alpha beta gamma delta"], "b": ["zephyr badge", "alpha", "beta", "gamma"]}
    assert choose("alpha beta gamma delta zephyr badge", texts) is None


def test_three_candidates():
    """후보가 셋이면 두 팩에 있는 낱말까지 드문 것으로 본다. 둘 중 하나를 고를 수 있다."""
    texts = {"a": ["minimum score"], "b": ["minimum score of the group"], "c": ["other notes"]}
    assert choose("minimum score", texts)[0] in ("a", "b")
    assert choose("minimum score", {**texts, "c": ["minimum score again"]}) is None


def test_the_same_document_in_two_packs_is_no_doubt():
    texts = {f"o{i}": ["the score"] for i in range(20)}
    texts |= {"copy_a": ["zephyr score"], "copy_b": ["zephyr score"]}
    assert choose("the zephyr score", texts) == ("copy_b", ["score", "zephyr"])


@pytest.mark.parametrize("asked", [QUESTION, "what score is  required to earn\nthe zephyr badge", f"나: {QUESTION} 답: 모르겠습니다",
                                   f"{QUESTION[:-1]}라고 물었다"])
def test_a_record_of_the_question_chooses_no_pack(asked):
    """질의를 그대로 적어 둔 기록은 낱말을 모두 덮으므로, 세면 늘 이긴다. 그 글이 답일 수도 있으므로 다른 팩도 고르지 않는다."""
    answer = "A score of 80 percent earns the Zephyr badge."
    texts = {"talks": [asked, "other talk"], "handbook": [answer], "third": ["the score"]}
    assert choose(QUESTION, texts) is None
    # 기록이 고른 팩에 있으면 고른다. 맞은 낱말은 기록이 아니라 답의 것이다.
    texts = {"talks": ["other talk"], "handbook": [asked, answer], "third": ["the score"]}
    assert choose(QUESTION, texts) == ("handbook", ["badge", "score", "zephyr"])
    assert choose(QUESTION, {"talks": texts["talks"], **{f"p{i}": ["the score"] for i in range(3)}}) is None


@pytest.mark.parametrize("before", ["", "고객이"])
@pytest.mark.parametrize("ending", ["", "?", "이라고 물었다"])
def test_a_record_with_text_at_its_ends_is_a_record(before, ending):
    """기록의 첫 낱말이나 마지막 낱말에 다른 말이 붙으면 그 낱말은 맞지 않는다. 그래도 질의를 적은 기록이다."""
    question = "zephyr 장비의 최근 점검 이력"
    texts = {"talks": [before + question + ending], "handbook": ["zephyr 이력 표"], "third": ["최근 점검"], "fourth": ["최근 점검"]}
    assert choose(question, texts) is None
    both = {**texts, "talks": ["다른 이야기"], "handbook": [before + question + ending, "zephyr 이력 표"]}
    assert choose(question, both) == ("handbook", ["zephyr", "이력"])
    # 대조군: 질의의 낱말이 모두 있어도 질의를 적은 글이 아니면 그 팩을 고른다.
    texts["talks"] = ["이력 점검: 최근 zephyr 장비의 교체"]
    assert choose(question, texts)[0] == "talks"


@pytest.mark.parametrize("title", ["Zephyr 배지 취득 점수 기준", "Restart the Zephyr gateway after the update"])
def test_the_title_of_the_answer_does_not_lose_to_common_words(title):
    """답의 제목을 그대로 물었을 때 흔한 낱말이 맞은 팩을 고르면 답이 결과에서 빠진다."""
    common = "취득 점수 안내. Restart of the talks after an update"
    texts = {f"o{i}": ["바다"] for i in range(38)} | {"handbook": [f"{title}: 본문"], "clinic": [common]}
    assert choose(title, texts) is None


def test_two_rare_names_in_two_packs_choose_no_pack():
    """#1101: 한 팩을 고르면 다른 이름의 자료가 빠진다."""
    question = "Zephyr Nimbus 비교"
    texts = {f"o{i}": ["바다"] for i in range(5)} | {"first": ["Zephyr 설명"], "second": ["Nimbus 설명"]}
    assert choose(question, texts) is None
    assert choose(question, {**texts, "both": ["Nimbus와 Zephyr"]}) == ("both", ["nimbus", "zephyr"])
    # 한 팩의 두 글이 이름을 하나씩 담으면 의심할 까닭이 없다.
    assert choose(question, {**texts, "first": ["Zephyr 설명", "Nimbus 설명"], "second": ["바다"]})[0] == "first"


def test_nearly_the_same_weight_is_a_tie():
    """무게의 상대 차이가 6e-10이다. 이만한 차이는 어느 팩이 맞는지 말해 주지 않으므로 고르지 않는다."""
    words = ["장비", "정기", "점검", "부품", "교체", "기준"]
    texts = {"manual": ["zephyr 장비 정기 점검"], "parts": ["zephyr 부품 교체 기준"]}
    texts |= {f"o{i}": [" ".join(w for w, n in zip(words, (62, 66, 72, 61, 69, 70), strict=True) if i < n)] for i in range(98)}
    assert choose("Zephyr 장비 정기 점검 부품 교체 기준", texts) is None
    # 대조군: "부품"이 한 팩에 덜 나오면 그 낱말이 뚜렷이 무거워진다.
    texts["o60"] = [texts["o60"][0].replace("부품 ", "")]
    assert choose("Zephyr 장비 정기 점검 부품 교체 기준", texts)[0] == "parts"


@pytest.mark.parametrize(("texts", "reason"), [
    ({}, "no_match"),
    ({"talks": [QUESTION]}, "question_quoted"),
    ({f"p{i}": ["the score"] for i in range(4)}, "no_rare_word"),
    ({"a": ["Zephyr"], "b": ["badge score required"], "c": ["required score"], "d": ["badge earn"], "e": ["earn"]}, "rarer_words_elsewhere"),
    ({"a": ["Zephyr badge"], "b": ["score"]}, "chosen"),
    ({"a": ["zephyr"], "b": ["badge"]}, "same_weight_elsewhere"),
    ({"a": ["zephyr"], "talks": [QUESTION]}, "question_quoted"),
    ({"a": ["zephyr"], "b": ["badge"], "talks": [QUESTION]}, "same_weight_elsewhere"),
])
def test_the_trace_gets_the_reason(monkeypatch, texts, reason):
    """고르지 않은 까닭을 나눠 셀 수 있어야 한다. 기록은 다른 까닭이 없을 때만 까닭이 된다."""
    seen = []
    monkeypatch.setattr(pack_registry, "decision", lambda operation, why, count=0: seen.append((operation, why)))
    choose(QUESTION, {**{f"o{i}": ["바다"] for i in range(5)}, **texts})
    assert {why for operation, why in seen if operation == "selection.best_pack"} == {reason}


def test_a_short_question_in_a_title_still_counts():
    """짧은 질의는 답의 제목에도 그대로 나온다."""
    texts = {"right": ["Zephyr badge score: 80"], "other": ["badge of honour"], "third": ["the score"]}
    for question in ("zephyr badge score", "zephyr badge score?", "zephyr badge score ?", "- zephyr badge score !"):
        assert choose(question, texts) == ("right", ["badge", "score", "zephyr"])
    # 가운데의 문장부호도 낱말로 세지 않는다.
    texts["right"] = ["Zephyr badge - score: 80"]
    assert choose("zephyr badge - score", texts) == ("right", ["badge", "score", "zephyr"])


def test_a_name_with_a_particle_in_the_text_counts():
    texts = {"right": ["ZX90R은 표기 해설"], "other": ["표기 해설 모음"], "third": ["바다"]}
    for question in ("ZX90R 표기", "ZX90R에서 표기"):
        assert choose(question, texts) == ("right", ["zx90r", "표기"])
    assert choose("1234 표기", {**texts, "right": ["ABC-1234에서 표기 해설"]}) == ("right", ["1234", "표기"])


def test_the_probe_runs_once():
    texts = {f"p{i}": ["zephyr"] for i in range(2)}
    probe = Probe(texts)
    _choose_by_content("zephyr", [PackInfo(pack_id=p) for p in texts], probe, None)
    assert probe.calls == 1


def test_no_choice_searches_every_readable_pack_with_a_warning(monkeypatch):
    texts = {f"p{i}": ["what score was required"] for i in range(4)}
    monkeypatch.setattr("opencrab.pack.ownership.list_packs_for",
                        lambda sql, principal: [{"pack_id": p, "title": "기타", "description": ""} for p in texts])
    selection = resolve_packs("what score is required", None, True, False, "/tmp", scope=frozenset(texts),
                              raise_on_error=False, sql=MagicMock(), principal=MagicMock(), hybrid=Probe(texts), spaces=None)
    assert selection.selected_packs == []
    assert sorted(selection.effective_pack_ids) == sorted(texts)
    assert [w.code for w in selection.warnings] == [AUTO_PACK_BELOW_THRESHOLD]


@pytest.fixture(params=["sqlite", "pg"])
def docs(request, tmp_path):
    if request.param == "pg":
        yield request.getfixturevalue("pg_store")
        return
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    yield store
    store.close()


@needs_node_bm25
@pytest.mark.parametrize("batch", [True, False])
def test_the_real_probes_choose_the_pack_of_the_name(docs, batch):
    """제품의 탐침으로 본다. 한 번에 묻는 경로와 팩마다 묻는 경로가 같은 팩을 고른다."""
    from opencrab.ontology.query import HybridQuery

    texts = {"handbook": ["Zephyr badge: a score of at least 80 percent earns the Zephyr badge."],
             "clinic": ["What is required before a trial starts.", "Patients earn a score for each task."]
                       + [f"Note {i}: the score of the group." for i in range(PER_PACK_PROBE_LIMIT + 10)]}
    for pack, bodies in texts.items():
        for i, body in enumerate(bodies):
            docs.upsert_node_doc("s", "Note", f"{pack}{i}", {"text": body, "pack_id": pack})
            docs.upsert_source(f"{pack}{i}", body, {"pack_id": pack})
    hybrid = HybridQuery(MagicMock(available=False), MagicMock(available=False), doc_store=docs)
    try:
        if not batch:
            hybrid._bm25_search_per_pack_with_warnings = lambda *a, **k: (None, [])
            hybrid._fts_search_per_pack = lambda *a, **k: None
        chosen, truncated = _choose_by_content(QUESTION, [PackInfo(pack_id=p) for p in texts], hybrid, None)
    finally:
        hybrid.shutdown_bm25()
    assert [(c[0].pack_id, c[2]) for c in chosen] == [("handbook", ["badge", "score", "zephyr"])]
    assert truncated == ["clinic"]


def test_another_text_of_the_chosen_pack_is_no_doubt():
    texts = {f"o{i}": ["바다"] for i in range(38)}
    texts |= {"only": ["alpha beta gamma delta", "zephyr badge"], "second": ["alpha beta", "gamma delta"]}
    assert choose("alpha beta gamma delta zephyr badge", texts) == ("only", ["alpha", "beta", "delta", "gamma"])
