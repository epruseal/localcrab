"""#1379: 질문의 값이나 품번 뒤에 '이면', '일 때', '용', '짜리'가 붙어도 두 낱말 검색이 그 값을 찾는다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from opencrab.ontology import bm25, text_cues
from opencrab.ontology.bm25 import query_idf
from opencrab.ontology.text_cues import (
    _COMMON_PARTICLES,
    _NAME_ENDINGS,
    JOINED_WEIGHT,
    OTHER_WEIGHT,
    RARE_NAME,
    SURE_NAMES,
    Form,
    Word,
    names_before_endings,
    query_terms,
    question_words,
)
from opencrab.stores import _source_fts_rank
from opencrab.stores._source_fts_rank import phrases
from tests import test_issue1322_sure_names as sure_tests
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1322_sure_names import make as make  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

LOADS = {
    **{f"n{i:02d}": f"짐 {i}번은 두 사람이 들어야 하고 몇 명이 드나 적는다. 무게는 {i}kg이다." for i in range(1, 41)},
    "heavy": "무게가 250kg을 넘는 짐은 지게차로 옮긴다.", "motor": "10kW 전동기에는 40A 차단기를 단다.",
}
FEED = {f"o{i:02d}": f"고양이 사료 {i}번 봉투를 햇볕에 말린다" for i in range(30)}


@pytest.fixture(params=["single", "five"])
def store(request, make, tmp_path, monkeypatch):  # noqa: F811
    """의미 검색이 어느 글도 가려 주지 않는 저장소. ``(원문 검색, 노드 검색, 답)``의 함수 셋을 준다."""
    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[1.0, 0.1]] * len(texts))
    opened: list[SearchEnv] = []

    def load(nodes: dict[str, str], sources: dict[str, str]) -> Any:
        if request.param == "five":
            hq, pack = make(nodes, sources), "a"
        else:
            env = SearchEnv(tmp_path / f"s{len(opened)}", monkeypatch, install=False)
            opened.append(env)
            for key, text in nodes.items():
                env.seed_node(key, props={"summary": text})
            for key, text in sources.items():
                env.seed_source(key, text, node_id=key)
            hq, pack = env.hybrid, PACK
        return (lambda question, limit=5: hq._fts_search(question, None, limit, pack_ids=[pack]),
                lambda question, limit=5: hq._bm25_search_with_warnings(question, pack_ids=[pack], spaces=None, limit=limit)[0],
                lambda question: hq.query(question, pack_ids=[pack], limit=10, prefer_pack=False))

    yield load
    for env in opened:
        env.close()


def _ids(hits: Any) -> list[str]:
    return [h["node_id"] for h in hits]


# ───────────────────── 뗀 이름을 읽는 자리 ─────────────────────


@pytest.mark.parametrize("name", ["250kg", "10kW", "KT4425", "USB", "my_code"])
def test_each_ending_shows_the_name(name):
    for end in (*_NAME_ENDINGS, "일", "용", "짜리", "용은", "용으로", "용이면", "짜리를", "짜리인데", "이면은"):
        want = {} if end == "인" else {name + end: name}  # "인"은 전부터 조사와 함께 뗀다.
        assert names_before_endings(f"벨트 {name}{end} 때") == want, end


@pytest.mark.parametrize("question", [
    "30분이면 되나", "2026년이면", "30이면", "KT-4417인데", "a이면", "MP3플레이어", "LG전자", "25mm인 볼트", "250kg은", "250kg 이면",
    "250kg", "신형KT4417이면", "KT4417고장", "café용", "피고인이면", "제3조이면", "A4면에 찍는다", "",
])
def test_another_word_shows_none_and_the_question_stays_the_same(monkeypatch, question):
    """한글로 끝나는 낱말과 숫자만 있는 낱말은 떼면 뜻이 달라지는 말이 많다."""
    assert names_before_endings(question) == {}
    want = query_terms(question), phrases(question)
    for module in (text_cues, _source_fts_rank, bm25):
        monkeypatch.setattr(module, "names_before_endings", lambda text: {})
    assert (query_terms(question), phrases(question)) == want


@pytest.mark.parametrize(("question", "added"), [
    ("250kg이면", ["250kg"]), ("10kW용은 KT4425이면", ["10kw", "kt4425"]), ("KT4425이면 KT4425용", ["kt4425"]), ("250kg이면 250kg은", []),
])
def test_the_source_search_adds_the_name_once(question, added):
    assert phrases(question) == [*question_words(question), *(Word(name, (name,)) for name in added)]


def test_the_node_search_keeps_one_word_and_adds_the_forms_of_the_name():
    terms, forms = query_terms("250kg이면 몇 명")
    assert [t for t in terms if t not in forms] == ["몇", "명"]
    assert forms["250kg이면"] == Form("250kg이면", 1 + OTHER_WEIGHT, False)
    assert forms["250kg"] == Form("250kg이면", JOINED_WEIGHT, True) == forms["250kg이면은"]
    for end in (*_COMMON_PARTICLES, *_NAME_ENDINGS):
        assert end == "이면" or forms["250kg" + end] == Form("250kg이면", JOINED_WEIGHT, True, other=True), end
    assert {"25", "0k", "kg", "이면"} <= {t for t, form in forms.items() if form.name == "250kg이면" and not form.joined}


def test_the_documents_choose_between_the_word_and_the_name():
    """적힌 꼴이 조사까지 붙어서라도 어느 글에 있으면 그것은 낱말이다. 그때 조사가 붙은 이름은 더 세지 않는다."""
    terms, forms = query_terms("250kg이면")
    assert "250kg은" in query_idf(9, {"250kg은": 1, "kg": 3}, forms)
    for written in ("250kg이면", "250kg이면은"):
        assert set(query_idf(9, {"250kg은": 1, written: 1}, forms)) == {written}
        assert set(query_idf(9, {"250kg은": 1}, forms, {written})) == set()
    assert "250kg은" in query_idf(9, {"250kg은": 1, "250kg": 1, "이면": 2}, forms, {"250kg", "이면"})


@pytest.mark.parametrize("question", ["KT4425용 필터를 KT4425에", "KT4425에 KT4425용 필터를", "KT4425이면 KT4425용", "KT4425용 KT4425"])
def test_the_name_counts_once(question):
    terms, forms = query_terms(question)
    assert terms.count("kt4425") == 1 and len(terms) == len(set(terms))
    assert sum("kt4425" in (stem.lower() for stem in word.stems) for word in phrases(question)) == 1


# ───────────────────── 두 검색의 답 ─────────────────────


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("ends", "particle", "rest", "right"), [
    (("250kg이면", "250kg일 때", "250kg짜리를", "250kg이면은", "250kg인데"), "250kg은", "몇 명이 드나", "heavy"),
    (("10kW용은", "10kW용으로", "10kW이면"), "10kW에는", "무엇을 다나", "motor"),
])
def test_an_ending_finds_what_a_particle_finds(store, where, ends, particle, rest, right):
    of_sources, of_nodes, _ = store({}, LOADS) if where == "source" else store(LOADS, {})
    search = of_sources if where == "source" else of_nodes
    want = search(f"{particle} {rest}")
    assert _ids(want)[0] == right and want[0][RARE_NAME] and want.absent_names == frozenset()
    for word in ends:
        got = search(f"{word.replace(' 때', '')} {rest}")
        assert _ids(got)[0] == right and got[0][RARE_NAME] and got.absent_names == frozenset() == got.common_names, word
        assert _ids(search(f"{word} {rest}"))[0] == right, word


@pytest.mark.parametrize("where", ["source", "node"])
def test_a_name_that_no_text_has_is_told(store, where):
    rows = {**FEED, "right": "KT4425는 배관 여과기다", "part": "ZX90R용 필터를 간다", "use": "QX70R용으로 쓴다"}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    search = of_sources if where == "source" else of_nodes
    for question, absent in (("KT4418용", {"kt4418"}), ("KT4418인데 왜", {"kt4418"}), ("KT4425인데", set()),
                             ("ZX90R용", set()), ("ZX90R용은", set()), ("ZX90R용은 ZX90R이면", set()), ("QX70R용", set())):
        assert search(question).absent_names == absent, question
        lines = [line for line in ask(question).warnings if line.startswith("question: ")]
        assert len(lines) == len(absent) and all("KT4418" in line for line in lines), question


# ───────────────────── 적힌 꼴이 있는 글 ─────────────────────


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("question", "right"), [("A4면은 어디에 쓰나", "side"), ("A4면", "side"), ("KT4425용 필터", "part"), ("KT4425용은", "part")])
def test_the_text_with_the_written_word_comes_first(store, where, question, right):
    """붙은 말이 뜻이 있는 낱말일 수 있다('A4면'은 쪽의 면). 이름만 든 글들이 그 글을 밀어내면 안 된다."""
    rows = {**FEED, "side": "A4면에 도장을 찍는다", "a1": "A4 용지를 채운다", "a2": "A4 용지 A4 상자를 옮긴다",
            "part": "KT4425용 필터를 간다", "k1": "KT4425는 온실의 배관 여과기다", "k2": "물때는 KT4425이다"}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    hits = (of_sources if where == "source" else of_nodes)(question)
    others = {"side": {"a1", "a2"}, "part": {"k1", "k2"}}[right]
    assert _ids(hits)[0] == right and others <= set(_ids(hits))
    assert {h["node_id"] for h in hits if h.get(SURE_NAMES)} == {right, *others}
    assert ask(question).results[0].node_id == right


GUIDE = {
    **FEED, "noodles": "PB라면은 한 봉지에 천 원이다. 국내에서 재배한 밀로 만든다.", "brand": "PB 상표",
    "filter": "KT4425용 필터는 전원을 끄고 빼서 물로 씻는다. 햇볕에 두지 말고 그늘에서 말린다. 물이 다 빠질 때까지 기다렸다가 본체에 끼운다.",
    "body": "KT4425는 본체다.", "guide": "250kg이면 근로자가 직접 들면 안 된다. 창고 우측의 지게차를 써서 발판에 올려야 한다. "
    "운전자는 안전모를 착용하고 관리자의 신호에 따라야 한다.", "scale": "250kg은 영점이다.",
    "motor": "10kW용 차단기에는 과전류 방지 장치를 반드시 설치해야 한다.", "power": "10kW 발전기",
}


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("question", "right"), [
    ("PB라면", "noodles"), ("250kg이면", "guide"), ("250kg이면 어떻게 하나", "guide"), ("10kW용", "motor"), ("KT4425용 필터", "filter"), ("KT4425용", "filter"),
])
def test_a_long_text_with_the_written_word_stays_before_a_short_one_with_the_name(store, where, question, right):
    """이름만 든 짧은 글은 길이 보정을 더 받는다. 떼는 말이 낱말의 한 부분일 수도 있으므로(PB라면) 이름의 몫을 낮춘다."""
    of_sources, of_nodes, ask = store({}, GUIDE) if where == "source" else store(GUIDE, {})
    hits = (of_sources if where == "source" else of_nodes)(question)
    if (where, question) == ("source", "KT4425용"):  # 확실한 식별자는 #1335부터 이름만 든 글도 온전한 몫을 받는다.
        assert set(_ids(hits)[:2]) == {"filter", "body"}
        return
    assert _ids(hits)[0] == right and ask(question).results[0].node_id == right


def test_the_name_has_its_whole_share_when_no_text_has_the_written_word(store):
    of_sources, _, _ = store({}, {**FEED, "scale": "PB 상표"})
    [hit], [same] = of_sources("PB라면"), of_sources("PB는")
    assert hit["score"] == same["score"]
    of_sources, _, _ = store({}, {**FEED, "scale": "PB 상표", "noodles": "PB라면은 천 원이다"})
    scores = {h["node_id"]: h["score"] for h in of_sources("PB라면")}
    [same] = of_sources("PB는")
    assert scores["noodles"] > 2 * scores["scale"] and 0 < scores["scale"] < OTHER_WEIGHT * same["score"]


@pytest.mark.parametrize("where", ["source", "node"])
def test_a_second_mention_of_the_name_does_not_lift_the_texts_with_the_name_alone(store, where):
    rows = {**FEED, "bare": "KT4425 배관", "part": "KT4425용 필터를 간다", "asked": "KT8899용 필터",
            **{f"f{i}": f"공기 필터를 청소한다 {i}" for i in range(8)}}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    for question in ("KT4425용 필터를 써도 되나", "KT4425용 필터를 KT4425에 써도 되나"):
        assert _ids((of_sources if where == "source" else of_nodes)(question))[:2] == ["part", "bare"], question
        assert ask(question).results[0].node_id == "part", question


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("written", "rare"), [(9, True), (10, False)])
@pytest.mark.parametrize("end", ["용", "이면"])
def test_the_texts_with_the_written_word_count_as_texts_with_the_name(store, where, written, rare, end):
    """이름이 드문지는 두 꼴의 글을 함께 세어 정한다. 그래서 상한 밖에서 더 싣는 글도 이름마다 10개를 넘지 않는다."""
    rows = {**FEED, "right": "KT4425 점검", **{f"part{i:02d}": f"KT4425{end} 부품 {i}" for i in range(written)}}
    of_sources, of_nodes, _ = store({}, rows) if where == "source" else store(rows, {})
    search = of_sources if where == "source" else of_nodes
    hits = search(f"KT4425{end}", 20)
    marked = {h["node_id"] for h in hits if RARE_NAME in h and h[SURE_NAMES] == ("kt4425",)}
    assert marked == ({k for k in rows if k not in FEED} if rare else set())
    assert hits.common_names == (frozenset() if rare else {"kt4425"}) and hits.absent_names == frozenset()
    assert len(search(f"KT4425{end}", 1).more) == (written if rare else 0)


def test_a_text_counts_the_written_word_once_for_the_name(store):
    """'KT4425이면'은 이름의 꼴이면서 적힌 낱말이다. 두 셈의 행을 합칠 때 더하면 한 번 적힌 이름이 두 번이 된다."""
    of_sources, _, _ = store({}, {**FEED, "right": "KT4425이면 붉은 등이다"})
    [asked], [same] = of_sources("KT4425이면"), of_sources("KT4425는")
    assert asked["score"] == pytest.approx(2 * same["score"])  # 적힌 낱말의 몫 하나와 이름의 몫 하나.


def test_a_name_that_the_question_also_has_keeps_its_own_forms(store):
    """'KT4425는'이 두 낱말의 꼴이 되면 어느 쪽의 꼴도 아니게 되어, 그렇게만 적힌 글이 이름의 글로 세이지 않는다."""
    _, of_nodes, ask = store({**FEED, "bare": "KT4425는 배관 여과기다"}, {})
    for question in ("KT4425용 필터를 KT4425에 써도 되나", "KT4425에 KT4425용 필터를 써도 되나"):
        hits = of_nodes(question)
        assert hits[0]["node_id"] == "bare" and hits[0][SURE_NAMES] == ("kt4425",) and hits.absent_names == frozenset(), question
        assert not [line for line in ask(question).warnings if line.startswith("question: ")]
