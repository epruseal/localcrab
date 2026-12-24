"""#1154: 한글 낱말 하나는 조각이 몇 개 맞아도 문서에 한 몫만 준다.

색인을 만드는 ``tokenize``는 그대로 두고 질의를 나누는 쪽과 합산만 고친다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import random

import pytest

from opencrab.ontology.bm25 import BM25Index, bm25_idf, bm25_score, name_slots, query_idf
from opencrab.ontology.text_cues import FRAGMENTS_WEIGHT, JOINED_WEIGHT, Form, tokenize
from opencrab.ontology.text_cues import query_terms as _query_terms
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_issue1062_query_particles import _index, _ranked, needs_node_bm25


def query_terms(text: str) -> tuple[list[str], dict[str, Form]]:
    return _query_terms(text, one_share=True)


def _piece(word: str, count: int) -> Form:
    """``word``의 두 글자 조각. ``count``는 조각 수다. 되풀이가 없으면 글자 수보다 하나 적다."""
    return Form(word, 2 * FRAGMENTS_WEIGHT / (count + 1), False)


def _reading(word: str) -> Form:
    return Form(word, JOINED_WEIGHT, True, reading=True)


def test_the_pieces_are_other_forms_of_the_word():
    terms, forms = query_terms("건축물의 높이")
    assert terms == ["건축물의", "높이", *sorted(forms)]
    assert forms == {**{piece: _piece("건축물의", 3) for piece in ("건축", "축물", "물의")}, "건축물": _reading("건축물의")}
    assert query_terms("건축물") == (["건축물", "건축", "축물"], {p: _piece("건축물", 2) for p in ("건축", "축물")})
    # 조사를 뗀 꼴이 두 글자이면 조각이 아니라 조사를 뗀 꼴로 센다.
    assert query_terms("온돌에서")[1] == {"온돌": _reading("온돌에서"), "돌에": _piece("온돌에서", 3), "에서": _piece("온돌에서", 3)}
    # 질의에 따로 있는 낱말은 다른 낱말의 조각이어도 온전히 센다.
    terms, forms = query_terms("건축 건축물의")
    assert terms[:2] == ["건축", "건축물의"] and "건축" not in forms
    # 영문 부분은 조각이 아니라 이름처럼 센다. 숫자만 있는 부분과 다른 글자와 붙은 부분은 조각일 뿐이다.
    assert query_terms("2026년형LG전자")[1]["lg"] == Form("2026년형lg전자", JOINED_WEIGHT, True)
    assert not any(form.joined and not form.reading for form in query_terms("2026년 café에서 T맵")[1].values())


def test_a_question_finds_the_same_documents_as_before():
    """찾는 낱말이 줄어도 찾는 문서는 그대로다. 숫자는 색인에 조각이 없어 세 글자 조각도 찾는다."""
    rng = random.Random(1154)

    def text(length):
        return "".join(rng.choices("가의제123a  ", k=rng.randrange(1, length)))

    found = 0
    for _ in range(4000):
        question, document = text(16), set(tokenize(text(14)))
        now = bool(document & set(query_terms(question)[0]))
        assert now == bool(document & set(_query_terms(question)[0])), (question, document)
        found += now
    assert 800 < found < 3500
    assert "123" in query_terms("제123조")[0]


def test_a_piece_is_lighter_than_the_word():
    forms = query_terms("건축물의")[1]
    idf = query_idf(100, {"건축물의": 5, "건축": 20, "물의": 2, "건축물": 8}, forms)
    assert idf == {"건축물의": bm25_idf(100, 5), "건축": bm25_idf(100, 20) / 4, "물의": bm25_idf(100, 5) / 4,
                   "건축물": JOINED_WEIGHT * bm25_idf(100, 8)}
    # 조각이 모두 맞아도 온 낱말의 몫에 못 미친다. 낱말이 길다고 더 무겁지 않다.
    for word in ("뜻하는", "의미하는데", "제1234호", "하하하하", "띄어쓰기없이이어적은긴낱말"):
        assert sum(form.weight for form in query_terms(word)[1].values() if not form.reading) < 1


# (문서, 질의). 정답의 id는 right다.
OTHERS = {f"o{i}": f"{word} 신청 절차 안내" for i, word in enumerate(["휴가", "회의실", "명함", "교육", "보안", "출장", "도서", "차량"])}
CASES = {
    # 이슈의 반례. 이름이 없는 글이 흔한 동사 하나로 이름이 든 글을 이겼다.
    "a common verb against a name": (
        {"right": "ZX90R 사양 설명서 본문", "verb": "약어가 뜻하는 바를 적은 글", "verb2": "표지가 뜻하는 내용", **OTHERS}, "ZX90R 뜻하는 것"),
    "a long verb against a short name": (
        {"right": "온돌 시공 방법 본문", "verb": "표지가 의미하는데 쓰인 글", "verb2": "숫자가 의미하는데 쓰인 글", **OTHERS}, "온돌 의미하는데"),
}


@pytest.mark.parametrize("case", CASES)
def test_the_named_document_wins(case):
    texts, question = CASES[case]
    assert _index(texts).search(question, limit=3, pack_ids=["p"])[0]["node_id"] == "right"


@pytest.mark.parametrize("common", [50, 200])
@pytest.mark.parametrize("asked, written, word", [
    ("온돌에서 뜻하는 것", "온돌 시공 본문", "뜻하는"), ("온돌에서 방법", "온돌 시공 본문", "방법"),
    ("건축허가 방법", "건축 허가 본문", "방법"), ("건축허가기준 방법", "건축 허가 기준 본문", "방법"),
])
def test_the_ends_of_a_word_do_not_hide_the_document(asked, written, word, common):
    """조사와 낱말의 경계에 걸친 조각은 정답에 없다. 그 몫만큼 깎여, 흔한 낱말만 있는 글이 모두 정답을 앞섰다."""
    texts = {"right": written, **{f"c{i}": f"{word} 안내 {i}" for i in range(common)},
             **{f"m{i}": f"기타 안내 {i}" for i in range(999 - common)}}
    assert _index(texts).search(asked, limit=1, pack_ids=["p"])[0]["node_id"] == "right"


@pytest.mark.parametrize("words,shared", [
    ("AI칩 AI봄", {"ai": JOINED_WEIGHT}), ("건축허가 건축기준", {"건축": 1 / 4}),
    ("건축물의 건축물을 건축물에서", {"건축물": JOINED_WEIGHT, "건축": 1 / 4, "축물": 1 / 4}),
    ("ZLG90A에서 LG전자", {"lg": JOINED_WEIGHT}), ("온돌에서 온돌집", {"온돌": JOINED_WEIGHT}),
    ("AI의 AI의라는", {"ai의": JOINED_WEIGHT}),
])
def test_the_order_of_the_words_does_not_change_the_forms(words, shared):
    """두 낱말에 함께 있는 부분은 어느 낱말의 몫도 아니고 따로 센다."""
    asked = [query_terms(" ".join(turn))[1] for turn in (words.split(), words.split()[::-1])]
    assert asked[0] == asked[1]
    assert {t: f for t, f in asked[0].items() if f.name == t} == {t: Form(t, w, False) for t, w in shared.items()}


@pytest.mark.parametrize("words", ["AI의 뜻과 생성AI의 뜻", "AI는 생성AI는", "AI의 AI의라는 뜻", "온돌에서 온돌집 온돌은"])
def test_the_order_of_the_words_does_not_change_the_ranking(words):
    texts = {"a": "AI의 종류 설명", "b": "AI 도입 AI 활용", "c": "온돌은 온돌집", "d": "온돌 시공", "e": "생성AI의 뜻", **OTHERS}
    first, second = (_index(texts).search(" ".join(turn), limit=9, pack_ids=["p"]) for turn in (words.split(), words.split()[::-1]))
    assert first and first == second


@pytest.mark.parametrize("asked", ["법인세 소득세 부가세", "부가세 소득세 법인세", "소득세 법인세 부가세"])
def test_the_order_of_the_words_does_not_break_a_tie(asked):
    """세 몫을 더하는 순서가 다르면 마지막 자리의 반올림이 달라져, 점수가 같은 두 글의 차례가 바뀌었다."""
    counts = {"a": (2, 4, 4), "b": (4, 4, 2)}
    texts = {n: " ".join(word for word, k in zip(("법인세", "소득세", "부가세"), c, strict=True) for _ in range(k)) for n, c in counts.items()}
    index = _index(texts)
    assert [h["node_id"] for h in index.search(asked, limit=2, pack_ids=["p"])] == ["a", "b"]
    assert [h["node_id"] for h in index.search(asked, limit=1, pack_ids=["p"])] == ["a"]


def test_a_repeated_word_shares_nothing_with_itself():
    assert query_terms("LG전자 LG전자")[1] == query_terms("LG전자")[1]


@pytest.mark.parametrize("asked", ["AI칩 AI봄", "AI봄 AI칩"])
def test_a_part_of_two_words_gives_neither_of_them_a_share(asked):
    texts = {"right": "AI봄", **{f"chip{i}": "AI칩" for i in range(3)}, **{f"o{i}": "기타 안내" for i in range(26)}}
    hits = _index(texts).search(asked, limit=4, pack_ids=["p"])
    assert hits[0]["node_id"] == "right" and hits[0]["score"] > hits[1]["score"] == hits[3]["score"]


@pytest.mark.parametrize("written,asked", [
    ("건축 허가 기준", "건축허가기준"), ("건축허가기준", "건축 허가 기준"), ("건축허가기준", "건축허가 기준"),
    ("건축물을 짓는다", "건축물의"), ("건축물", "건축물의"), ("소프트웨어", "소프트웨어를"),
])
def test_a_compound_with_other_spaces_is_still_found(written, asked):
    hits = _index({"right": written, **OTHERS}).search(asked, limit=3, pack_ids=["p"])
    assert hits[0]["node_id"] == "right"


def test_a_word_gets_one_share():
    """낱말이 적힌 문서의 몫은 온 낱말의 몫과 조각의 몫 가운데 큰 쪽이다. 둘을 더하지 않는다."""
    texts = {"word": "뜻하는 채움 채움", "piece": "뜻하 채움 채움", "none": "바다 채움 채움", "none2": "사과 채움 채움"}
    scores = {h["node_id"]: h["score"] for h in _index(texts).search("뜻하는", limit=5, pack_ids=["p"])}
    assert set(scores) == {"word", "piece"}
    terms, forms = query_terms("뜻하는")
    slots = name_slots(forms)

    def share(*words: str) -> float:
        return bm25_score(terms, dict.fromkeys(words, 1), {t: forms[t].weight if t in forms else 1.0 for t in terms}, 3, 3.0, slots)

    assert share("뜻하는", "뜻하", "하는") == max(share("뜻하는"), share("뜻하", "하는")) > 0
    # 조사를 뗀 꼴은 다른 조각과 더하지 않는다. "뜻하"는 "뜻하는"에서 조사를 뗀 꼴로도 읽힌다.
    assert share("뜻하", "하는") == max(share("뜻하"), share("하는")) == share("뜻하")
    # 조사를 뗀 꼴이 둘이어도 더하지 않는다.
    terms, forms = query_terms("어린이나")
    slots = name_slots(forms)
    assert [t for t, f in sorted(forms.items()) if f.reading] == ["어린", "어린이"]
    assert share("어린", "어린이") == share("어린이") == share("어린")
    terms, forms = query_terms("뜻하는")
    slots = name_slots(forms)
    # 세 글자 낱말 하나와 두 글자 낱말 하나의 몫이 같다.
    assert share("뜻하는") == bm25_score(["온돌"], {"온돌": 1}, {"온돌": 1.0}, 3, 3.0)


def test_the_reranker_keeps_its_terms():
    """재정렬에는 문서 빈도가 없고 문서의 길이에 조각이 들어 있다. 조각을 가볍게 하면 #1062가 고친 순서가 도로 틀린다."""
    for text in ("건축물의 높이", "회전 360도 지원", "LG전자"):
        terms, forms = _query_terms(text)
        assert not forms and terms[:len(tokenize(text))] == tokenize(text)


WORDS = ("건축물 건축물의 건축물을 건축 허가 건축허가 허가기준 건축허가기준 뜻하는 뜻하 의미하는 의미하는데 의미 하는 물의 "
         "LG전자 전자 ZX90R ZX90R에서 제23조의2 띄어쓰기없이이어적은긴낱말 이어적은 바다 사과").split()
QUESTIONS = ("건축물의 허가기준 뜻하는", "건축허가기준", "건축허가 건축기준 건축", "ZX90R에서 의미하는데", "의미하는 의미하는 의미하는데",
             "LG전자를 제23조의2 물의", "띄어쓰기없이이어적은긴낱말 바다", "뜻하는", "LG전자 LG화학", "건축허가 건축물의 ZLG90A에서 LG전자")


def _fill(store: LocalSQLDocStore, seed: int, count: int) -> None:
    rng = random.Random(seed)
    for i in range(count):
        text = " ".join(rng.choices(WORDS, k=min(int(rng.expovariate(0.12)) + 1, 80)))
        store.upsert_node_doc("s", "Note", f"n{i}", {"text": text, "pack_id": f"p{i % 3}"})


@needs_node_bm25
@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("limit", [1, 3, 10])
def test_pruning_keeps_the_full_order(tmp_path, monkeypatch, limit, seed):
    """조각마다 하한을 더하면 실제 점수보다 커져서, 가지치기가 맞는 문서를 버린다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    real, done = prune.select, []

    def select(*args, **kwargs):
        stats: dict = {}
        out = real(*args, stats=stats, **kwargs)
        done.append(stats)
        return out

    monkeypatch.setattr(prune, "select", select)
    try:
        _fill(store, seed, 200)
        # 다시 토큰화하는 길은 정확한 점수를 바로 낸다. 비싸게 두면 부분 점수를 더하는 길로 간다.
        for retok in (prune.RETOK_BASE_US, 10.0**9):
            monkeypatch.setattr(prune, "RETOK_BASE_US", retok)
            for question in QUESTIONS:
                got = []
                for pruned in (True, False):
                    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1 if pruned else 10**9)
                    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "1" if pruned else "0")
                    hits, _warnings = store.node_bm25_search(question, pack_ids=["p0", "p1", "p2"], spaces=None, limit=limit)
                    got.append([(h["node_id"], h["score"]) for h in hits])
                assert got[0] == got[1], (question, retok)
        half = len(QUESTIONS)
        assert len(done) == 2 * half     # 전체 계산으로 물러난 질의가 없다
        assert all(s["postings"] and not s["retokenised"] for s in done[half:])
    finally:
        store.close()


@needs_node_bm25
def test_the_stored_index_and_the_memory_index_agree(tmp_path):
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    try:
        _fill(store, 7, 60)
        index = BM25Index.build(store.list_nodes(limit=1000))
        for question in QUESTIONS:
            hits, _warnings = store.node_bm25_search(question, pack_ids=["p0", "p2"], spaces=None, limit=100)
            assert hits and _ranked(hits) == _ranked(index.search(question, limit=100, pack_ids=["p0", "p2"]))
    finally:
        store.close()
