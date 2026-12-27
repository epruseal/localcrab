"""#1379: 질문의 값이나 품번 뒤에 '이면', '일 때', '용', '짜리'가 붙어도 두 낱말 검색이 그 값을 찾는다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from opencrab.ontology import bm25, text_cues
from opencrab.ontology.text_cues import (
    _NAME_ENDINGS,
    RARE_NAME,
    SURE_NAMES,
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


def _told(hits: Any) -> Any:
    return [(h["node_id"], h["score"], h.get(RARE_NAME), h.get(SURE_NAMES)) for h in hits], hits.absent_names, hits.common_names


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


def test_the_node_search_adds_the_name_and_keeps_the_written_word():
    terms, forms = query_terms("250kg이면 몇 명")
    plain, plain_forms = query_terms("250kg은 몇 명")
    assert [t for t in terms if t not in forms] == ["250kg이면", *(t for t in plain if t not in plain_forms)]
    assert {k: v for k, v in plain_forms.items() if k != "250kg이면"} == forms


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
        assert _told(got) == _told(want), word
        assert _ids(search(f"{word} {rest}"))[0] == right, word


@pytest.mark.parametrize("where", ["source", "node"])
def test_a_name_that_no_text_has_is_told(store, where):
    rows = {**FEED, "right": "KT4425는 배관 여과기다", "part": "ZX90R용 필터를 간다"}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    search = of_sources if where == "source" else of_nodes
    for question, absent in (("KT4418용", {"kt4418"}), ("KT4418인데 왜", {"kt4418"}), ("KT4425인데", set()),
                             ("ZX90R용", set()), ("ZX90R용은", set()), ("ZX90R용은 ZX90R이면", set())):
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


@pytest.mark.parametrize("where", ["source", "node"])
def test_many_written_words_do_not_make_the_name_common(store, where):
    """'KT4425용'이 든 글은 많고 'KT4425'가 든 글은 하나다. 그 하나만 드문 이름의 글이다."""
    rows = {**FEED, "right": "KT4425 점검", **{f"part{i:02d}": f"KT4425용 부품 {i}" for i in range(12)}}
    of_sources, of_nodes, _ = store({}, rows) if where == "source" else store(rows, {})
    hits = (of_sources if where == "source" else of_nodes)("KT4425용은", 20)
    assert {h["node_id"] for h in hits if RARE_NAME in h} == {"right"} and len(hits) >= 13
    assert hits.common_names == frozenset() == hits.absent_names
