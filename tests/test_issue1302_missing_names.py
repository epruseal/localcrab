"""#1302: 다른 법령의 같은 조 번호와 저장되지 않은 품번을 물으면 경고한다.

자료는 지어낸 것이다. 결과의 수, 차례, 내용은 바뀌지 않는다.
"""

from __future__ import annotations

import json
import random
import sqlite3
from typing import Any

import pytest

from opencrab.ontology import article_refs as refs
from opencrab.ontology.leg_failure import LegFailedError
from opencrab.ontology.text_cues import PARTICLES
from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv
from tests.test_issue664_article_refs import _line, _lines, _warnings

LAW = [f"온실관리법 제{n}조 점검" for n in range(1, 5)]
RULE = "온실관리 업무처리규칙 제9조 점검"


# ───────────────────── 법령 이름 ─────────────────────


@pytest.mark.parametrize(("question", "written"), [
    ("온실관리법 제9조 점검", ["온실관리법 제9조"]), ("「온실관리법」 제9조", ["온실관리법 제9조"]),
    ("온실관리법의 제9조", ["온실관리법 제9조"]), ("온실관리법제9조", ["온실관리법 제9조"]),
    ("온실관리법 시행령 제9조", ["온실관리법 시행령 제9조"]), ("온실관리 업무처리규칙 별표 3", ["업무처리규칙 별표 3"]),
    ("온실관리법 제9조와 재배관리법 제9조", ["온실관리법 제9조", "재배관리법 제9조"]), ("민법 제9조", ["민법 제9조"]),
    ("시설 안전 조례 제9조", []), ("안전조례 제9조", ["안전조례 제9조"]), ("운영규정 제9조", ["운영규정 제9조"]),
    ("검사세칙 제9조", ["검사세칙 제9조"]),
    # 이름이 바로 앞에 없거나 법령의 이름이 아니다.
    ("온실관리법, 제9조", []), ("온실관리법 점검 제9조", []), ("제9조 온실관리법", []), ("법 제9조", []), ("동법 제9조", []),
    ("신고 방법 제9조", []), ("관계법령 제9조", []), ("이행명령 제9조", []), ("온실의 관리에 관한 법률 제9조", []),
])
def test_the_law_that_a_question_names(question, written):
    """이름이 있는 결과와 다른 법령의 번호를 함께 주면, 질문에서 이름으로 읽은 것이 모두 나온다."""
    names = "온실관리법 시행령 재배관리법 민법 안전조례 운영규정 검사세칙 업무처리규칙 동법 방법 관계법령 이행명령 법률"
    assert refs.of_other_laws(question, [[names], ["다른관리법 제9조와 별표 3"]]) == written


@pytest.mark.parametrize(("results", "absent"), [
    ([*LAW, RULE], True),
    ([*LAW, RULE, "온실관리법 제9조"], False), ([*LAW, RULE, "온실 관리법 제 9 조"], False),
    ([*LAW, RULE, ["제9조", "온실관리법"]], False),  # 이름은 노드의 다른 값에 있다.
    ([*LAW, ["제9조", "온실관리 업무처리규칙"]], True),
    ([*LAW, "제9조 점검"], False),  # 어느 법령인지 적지 않은 조문
    ([*LAW, "제9조 「산림보호법」에 따른 점검 방법"], False), ([*LAW, "제9조 이행명령, 방법"], False), ([*LAW, "업무처리규칙제9조"], True),
    ([RULE], False),  # 줄인 이름일 수 있다.
    (LAW, False),  # 번호가 아예 없다. ``missing``이 말한다.
    (["온실관리법 제9조의2", RULE], True),
])
def test_a_number_counts_only_with_its_law(results, absent):
    texts = [[text] if isinstance(text, str) else text for text in results]
    assert refs.of_other_laws("온실관리법 제9조 점검", texts) == (["온실관리법 제9조"] if absent else [])


def test_every_name_before_the_number_counts():
    results = [["온실관리법 시행령 제1조"], ["재배관리법 시행령 제9조"], ["온실관리법 제9조"]]
    assert refs.of_other_laws("온실관리법 시행령 제9조", results) == ["온실관리법 시행령 제9조"]
    assert refs.of_other_laws("온실관리법 시행령 제9조", [*results, ["온실관리법 시행령 제9조"]]) == []


def test_the_results_are_read_only_for_a_number_with_a_law():
    def unread():
        raise AssertionError("읽지 않는다")
        yield

    assert refs.of_other_laws("제9조 점검", unread()) == refs.of_other_laws("온실관리법 점검", unread()) == []


# ───────────────────── 품번 ─────────────────────


def test_only_a_name_with_a_letter_and_then_a_digit_is_told():
    names = "QX1400R K2 utf_8 50kg 24V 10x20mm 1N4148 2024 torque Q-9".split()
    question = " ".join([*names, "qx1400r의"])
    assert refs.model_names(question, {name.lower() for name in names}) == ["QX1400R", "K2", "utf_8"]
    assert refs.model_names(question, {"k2"}) == ["K2"] and refs.model_names(question, ()) == []


@pytest.fixture
def env(tmp_path, monkeypatch):
    if sqlite3.sqlite_version_info < (3, 43, 0):
        pytest.skip("FTS5 contentless_delete needs SQLite 3.43 or newer")
    monkeypatch.delenv("QUERY_REFERENCE_WARNING", raising=False)
    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    for n, text in enumerate(LAW, 1):
        e.seed_source(f"law:{n}", text, node_id=f"law{n}")
    e.seed_source("rule:9", RULE, node_id="rule9")
    for name, torque in (("QX1300R", 12), ("QX1200R", 11), ("QX900", 8)):
        e.seed_source(f"model:{name}", f"{name} 최대 토크 {torque} Nm", node_id=name)
    e.seed_node("only-node", props={"name": "QX5000R", "summary": "최대 토크"})
    e.seed_source("only-particle", "ZX7700은 최대 토크를 적지 않았다", node_id="only-particle")
    e.seed_source("joined", "ZX8800용 최대 토크", node_id="joined")  # 두 검색은 이 꼴을 세지 않는다.
    yield e
    e.close()


@pytest.mark.parametrize(("question", "written"), [
    ("온실관리법 제9조 점검", "온실관리법 제9조"), ("온실관리법 제8조 점검", "제8조"), ("QX1400R 최대 토크", "QX1400R"),
    ("QX1400R의 최대 토크는?", "QX1400R"), ("QX1400R", "QX1400R"), ("QX1400R max torque", "QX1400R"),
    ("온실관리법 제9조와 제8조, qx1400r", "제8조, qx1400r, 온실관리법 제9조"),
    ("온실관리법 제3조 점검", None), ("업무처리규칙 제9조", None), ("온실법 제9조", None), ("제9조 점검", None),
    ("QX1300R 최대 토크", None), ("qx1300r", None), ("QX5000R 최대 토크", None), ("ZX7700 최대 토크", None), ("zx8800 최대 토크", None),
    ("50kg 최대 토크", None),
])
def test_the_three_entries_tell_what_is_not_stored(env, question, written):
    assert _warnings(env, question) == [[_line(written)] if written else []] * 3


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("question", ["QX1400R 최대 토크", "온실관리법 제9조 점검"])
def test_the_line_changes_no_result_and_costs_no_search(env, monkeypatch, question, rerank):
    calls: list[str] = []
    for name in ("keyword_search", "node_bm25_search"):
        real = getattr(type(env.docs), name)
        monkeypatch.setattr(type(env.docs), name, lambda self, *a, _real=real, _name=name, **kw: calls.append(_name) or _real(self, *a, **kw))
    got = env.query(question, use_rerank=rerank)
    searched, calls[:] = list(calls), []
    env.hybrid._reference_warning = False
    off = env.query(question, use_rerank=rerank)
    assert got.pop("warnings") and got.pop("spaces_filter_warnings") and "warnings" not in off
    assert got == off and searched == calls and "absent_names" not in json.dumps(got)


def test_a_common_name_that_only_other_words_hide_is_stored(env):
    """흔한 이름은 수만 세고 행을 버린다. 맞은 행이 없어도 문서 수는 0이 아니다."""
    for n in range(300):
        env.seed_source(f"common:{n}", "AB1400X의 규격", vector=False)
    found = env.docs.keyword_search("AB1400X 없는낱말", pack_ids=[PACK], limit=5)
    assert found.absent_names == frozenset()
    assert _lines(_outcome(env, "AB1400X 최대 토크")) == []


def test_a_name_outside_the_asked_space_or_pack(env):
    """공간은 문서 수를 줄이지 않으므로 말하지 않는다. 다른 팩에만 있는 이름은 찾는 팩에 없다."""
    env.seed_source("other-space", "AB1400X 규격", node_id="c1", space="claim")
    env.seed_node("c2", space="claim", node_type="Claim", props={"name": "AB1500X"})
    for name in ("AB1400X", "AB1500X"):
        assert _lines(_outcome(env, f"{name} 최대 토크", spaces=["resource"])) == []
    env.seed_source("other-pack", "CD1400X 규격", pack=OTHER, vector=False)
    assert _lines(_outcome(env, "CD1400X 최대 토크")) == [_line("CD1400X")]


def _outcome(env: SearchEnv, question: str, **kw: Any) -> Any:
    return env.hybrid.query(question, pack_ids=[PACK], limit=10, **kw)


def test_no_line_without_two_whole_searches(env, monkeypatch):
    question = "QX1400R 최대 토크"
    assert _lines(_outcome(env, question)) == [_line("QX1400R")]
    assert _lines(_outcome(env, question, use_bm25=False)) == _lines(_outcome(env, question, use_fts=False)) == []

    def fails(*_: Any, **__: Any) -> Any:
        raise LegFailedError("fts: failed")

    with monkeypatch.context() as m:
        m.setattr(env.hybrid, "_fts_search", fails)
        assert _lines(_outcome(env, question)) == []
    with monkeypatch.context() as m:  # PostgreSQL의 검색은 이름을 세지 않는다.
        real = env.docs.keyword_search
        m.setattr(env.docs, "keyword_search", lambda *a, **kw: list(real(*a, **kw)), raising=False)
        assert _lines(_outcome(env, question)) == []
    with monkeypatch.context() as m:  # 메모리 색인은 늦을 수 있다.
        m.setenv("OPENCRAB_BM25_DB_INDEX", "0")
        assert _lines(_outcome(env, question)) == []


def test_the_search_over_all_packs_decides_with_a_preferred_pack(env):
    env.seed_source("far", "AB1400X 규격", pack=OTHER, vector=False)
    env.seed_source("near", "최대 토크 표", pack=OTHER, vector=False)

    def ask(question: str) -> Any:
        return env.hybrid.query(question, pack_ids=[PACK, OTHER], limit=5, prefer_pack=True)

    assert ask("QX1400R 최대 토크").selected_packs[0]["pack_id"] == PACK
    assert _lines(ask("QX1400R 최대 토크")) == [_line("QX1400R")] and _lines(ask("AB1400X 최대 토크")) == []


def test_a_node_that_waits_for_the_index_stops_the_line(env, monkeypatch):
    from opencrab.stores import _node_bm25_sqlite as nbm

    monkeypatch.setattr(nbm, "scope_pending_keys", lambda *_: [("resource", "new")])
    monkeypatch.setattr(nbm, "pending_count", lambda _conn: 1)
    monkeypatch.setattr(nbm, "serving_fault", lambda *_, **__: None)
    monkeypatch.setattr(type(env.docs), "_node_bm25_try_drain", lambda *_: None)
    hits, warnings = env.docs.node_bm25_search("QX1400R 최대 토크", pack_ids=[PACK], spaces=None, limit=5)
    assert hits and hits.absent_names is None and any("pending" in w for w in warnings)
    assert _lines(_outcome(env, "QX1400R 최대 토크")) == []


def test_the_searches_count_what_the_stored_texts_hold(tmp_path, monkeypatch):
    """두 검색의 0을 저장한 글을 낱말로 나눠 센 것과 견준다."""
    env, rng = SearchEnv(tmp_path / "s", monkeypatch, install=False), random.Random(1302)
    names = [f"{head}{number}{tail}" for head in ("QX", "k") for number in (2, 31, 1400) for tail in ("", "R")]
    ends = ["", "의", "은", "에서"]
    try:
        nodes: dict[str, set[str]] = {}
        sources: dict[str, set[str]] = {}
        for i in range(40):
            pack = rng.choice([PACK, OTHER])
            words = [rng.choice(names) + rng.choice(ends) for _ in range(rng.randrange(1, 3))]
            if rng.random() < 0.5:
                env.seed_node(f"n{i}", pack=pack, props={"name": " ".join(words)})
                nodes.setdefault(pack, set()).update(words)
            else:
                env.seed_source(f"s{i}", " ".join(words), pack=pack, vector=False)
                sources.setdefault(pack, set()).update(words)
            if i % 8:
                continue
            for asked in (rng.sample(names, 3) for _ in range(6)):
                question = " ".join([*asked, "토크"])
                hits, _warnings_ = env.docs.node_bm25_search(question, pack_ids=[PACK], spaces=None, limit=5)
                for found, stored in ((hits, nodes), (env.docs.keyword_search(question, pack_ids=[PACK], limit=5), sources)):
                    held = {word.lower() for word in stored.get(PACK, ())}
                    want = {name.lower() for name in asked if held.isdisjoint({name.lower() + end for end in ("", *PARTICLES)})}
                    assert found.absent_names == want
    finally:
        env.close()
