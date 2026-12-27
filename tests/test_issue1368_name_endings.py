"""#1368: 값이나 품번 뒤에 '이다'의 꼴이 붙은 글을 그 값이나 품번으로 찾는다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from opencrab.ontology import text_cues
from opencrab.ontology.text_cues import (
    _NAME_ENDINGS,
    PARTICLES,
    RARE_NAME,
    SURE_NAMES,
    query_terms,
    word_forms,
)
from tests import test_issue1322_sure_names as sure_tests
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1322_sure_names import _ask
from tests.test_issue1322_sure_names import make as make  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

LOADS = {f"n{i:03d}": f"산들 받침대 {i}호의 최대 하중은 {10 * i}kg로 한다" for i in range(1, 81) if i != 25}
PARTS = {f"n{i:03d}": f"산들 온실 {i}동에 쓰는 여과기의 모델은 KT{4400 + i}로 한다" for i in range(1, 81) if i != 25}


@pytest.mark.parametrize("stem", ["KT4425", "250kg", "JSON", "my_code", "엘지TV", "b"])
def test_a_stem_with_a_latin_letter_gets_the_endings(stem):
    assert word_forms(stem)[-len(_NAME_ENDINGS):] == [stem + end for end in _NAME_ENDINGS]
    assert not set(_NAME_ENDINGS) & set(PARTICLES)


@pytest.mark.parametrize("stem", ["피고", "1234", "2024년", "KT모델", "제3", "_1", "name_", "café"])
def test_another_stem_gets_none(stem):
    """'피고인'은 다른 낱말이고, '4인'은 네 사람이다."""
    assert not {stem + end for end in _NAME_ENDINGS} & set(word_forms(stem))


@pytest.mark.parametrize("question", ["피고의 항변은 언제 받나", "2024년 3인 이상", "ABC-1234에서 측정", "제38조를 지킨다"])
def test_a_question_without_such_a_name_has_the_same_terms(monkeypatch, question):
    want = query_terms(question)
    monkeypatch.setattr(text_cues, "_NAME_ENDINGS", ("없는꼴",))
    assert query_terms(question) == want


@pytest.fixture(params=["single", "five"])
def ask(request, make, tmp_path, monkeypatch):  # noqa: F811
    """의미 검색이 어느 글도 가려 주지 않는 저장소에 싣고 묻는다. (답의 id들, 'question:' 경고들)"""
    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[1.0, 0.1]] * len(texts))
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


@pytest.mark.parametrize("where", ["node", "source"])
@pytest.mark.parametrize(("others", "text", "questions"), [
    (LOADS, "산들 받침대 25호의 최대 하중은 250kg{}", ("최대 하중 250kg", "250kg 받침대", "최대 하중이 250kg인 받침대는?")),
    (PARTS, "산들 온실 25동에 쓰는 여과기의 모델은 KT4425{}", ("KT4425", "KT4425 여과기", "KT4425를 쓰는 온실은?")),
], ids=["load", "part"])
def test_a_text_that_ends_with_the_name_is_found(ask, where, others, text, questions):
    for end in ("이다.", "입니다.", "인 것을 고른다.", "이면 된다."):
        rows = {**others, "right": text.format(end)}
        told = ask(rows if where == "node" else {}, rows if where == "source" else {})
        for question in questions:
            ids, warned = told(question)
            assert "right" in ids and not warned, (end, question)
            assert "KT" not in question or ids[0] == "right"
        assert "KT" not in text or [line for line in told("KT4499 여과기")[1] if "KT4499" in line]


@pytest.mark.parametrize("end", ["이다", "이고", "였다"])
def test_the_three_counts_of_a_name_count_the_ending(make, end):  # noqa: F811
    """드문 이름(#1218), 없는 이름(#1302), 확실한 이름(#1322)의 셈이 모두 그 글을 이름의 글로 본다."""
    right = {"right": f"쓰는 부품은 KT4425{end}"}
    for nodes, sources in (({**PARTS, **right}, {}), ({}, {**PARTS, **right})):
        hq = make(nodes, sources)
        for question in ("KT4425 여과기", "KT4425를 쓰는 온실", "KT4425"):
            hits = (hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=None, limit=5)[0] if nodes
                    else hq._fts_search(question, None, 5, pack_ids=["a"]))
            [hit] = [h for h in hits if h["node_id"] == "right"]
            assert hit[RARE_NAME] and hit[SURE_NAMES] == ("kt4425",) and hits.absent_names == frozenset()
    many = make({}, {f"many{i}": f"{i}번 부품은 KT4425{end}" for i in range(11)})._fts_search("KT4425", None, 5, pack_ids=["a"])
    assert many.common_names == {"kt4425"} and RARE_NAME not in many[0]


def test_the_texts_about_its_parts_do_not_hide_the_text_about_the_product(ask):
    """'KT4425용 필터'는 필터의 글이다. 그 이름의 글로 세면 이름이 흔해지고 짧은 글이 앞에 온다."""
    parts = {f"part{i:02d}": f"KT4425용 필터 {i}번" for i in range(15)}
    told = ask({}, {**LOADS, "right": "KT4425는 온실의 배관 여과기이다. 물때를 거르고 압력을 고르게 하며 석 달마다 씻는다.", **parts})
    for question in ("KT4425", "KT4425는 무엇인가"):
        ids, warned = told(question)
        assert ids[0] == "right" and not warned, question
