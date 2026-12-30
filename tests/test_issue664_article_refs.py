"""#664: 질문에 적힌 조문과 별표의 번호가 어느 결과에도 없으면 경고 한 줄을 더한다.

자료는 지어낸 것이다. 결과의 수, 차례, 내용은 바뀌지 않는다.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from typing import Any

import pytest

from opencrab.ontology import article_refs as refs
from opencrab.ontology.query import HybridQuery, QueryResult
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1205_preferred_pack import _Hq, _ids
from tests.test_issue1218_rare_names import _legs


@pytest.mark.parametrize(("question", "written"), [
    ("제99조의5는 무엇인가", ["제99조의5"]),
    ("제99조와 제3조를 견주면", ["제99조", "제3조"]),
    ("제 99 조  의  5", ["제 99 조 의 5"]),
    ("99조의5 내용", ["99조의5"]),
    ("제５조", ["제5조"]),
    ("제3조제2항", ["제3조"]),
    ("별표 3과 별표3의2", ["별표 3", "별표3의2"]),
    ("[별표 3] 개정 내용", ["별표 3"]),
    ("제3조의2가지 요건", ["제3조의2"]),
    ("제99조, 제99조", ["제99조"]),
    # 번호가 아닌 것
    ("3조 규모의 예산", []), ("4조 3교대", []), ("3조의 2가지", []), ("3조의2가지", []), ("별표 2개를 달라", []),
    ("별표 제3호", []), ("제조 3건", []), ("", []),
    # 앞말의 끝 글자가 "제"인 것, 수를 세는 말, 다른 낱말
    ("이제 3조 규모의 예산", []), ("어제 99조 원", []), ("민법제3조", ["제3조"]), ("민법 제 3조", ["제 3조"]),
    ("별표 3개만 보여줘", []), ("별표 3 개를 찾아줘", []), ("별표 3개씩", []), ("별표 3개이상", []), ("별표 3 개요", ["별표 3"]),
    ("별표 3개월", []), ("별표 2024년", []),
    ("별표 3 개정 내용", ["별표 3"]), ("별표 3개정안", ["별표 3"]), ("별표 3 개인정보", ["별표 3"]), ("제3조합의 규약", []),
    # 항과 호의 번호는 가지번호가 아니다.
    ("제3조의1항", ["제3조"]), ("제3조의 12호", ["제3조"]), ("3조의1항", []), ("제3조의2 제1항", ["제3조의2"]),
    ("별표 3의1호", ["별표 3"]), ("제3조의2목적", ["제3조의2"]),
    # 원문자는 번호에 붙지 않는다.
    ("제99조의5①", ["제99조의5"]), ("별표 3②", ["별표 3"]), ("제99조의5²", ["제99조의5"]),
    # 조문의 번호일 수 없게 긴 것
    (f"제{'9' * 5000}조와 제3조의{'9' * 5000}", ["제3조"]), (f"별표 {'9' * 5000}", []),
])
def test_what_the_question_asks_for(question, written):
    assert list(refs.asked(question)) == written


@pytest.mark.parametrize(("question", "text", "absent"), [
    ("제99조의5", "제99조의5(정의)", []), ("제99조의5", "99조의5에 따라", []), ("제99조의5", "제99조의 5", []),
    ("제99조의5", "제99조", ["제99조의5"]), ("제99조의5", "제99조의4", ["제99조의5"]),
    ("제99조의5", "제99조의50", ["제99조의5"]), ("제99조의5", "제199조의5", ["제99조의5"]),
    ("제99조", "제99조의5", ["제99조"]), ("제99조", "제99조제5항", []), ("제99조", "제 99 조", []), ("제99조", "99조", []),
    ("제099조", "제99조", []), ("제99조", "제９９조", []),
    ("제99조의 5", "제99조의5", []), ("제99조의 5", "제99조", []), ("제99조의 5", "제3조", ["제99조의 5"]),
    ("제3조의2가지", "제3조", []),
    ("별표 3", "[별표 3]", []), ("별표 3", "별표3의2", ["별표 3"]), ("별표 3", "제3조", ["별표 3"]), ("별표 3의2", "별표 3", ["별표 3의2"]),
    ("제3조와 제99조의5", "제3조", ["제99조의5"]),
    ("제99조의5", "제99조의5①에 따라", []), ("제99조의5①", "제99조의5(특례) ①", []), ("별표 3", "별표 3②에 따른", []),
    ("제3조의1항", "제3조(정의) ①", []), ("제3조의1항", "제99조", ["제3조"]), ("제3조", "제3조의1항", []),
    ("별표 3", "별표 제3호", []), ("별표 3의2", "별표 제3호의2", []), ("별표 3", "별표 3개", []),
    ("제99조의5", unicodedata.normalize("NFD", "제99조의5"), []),
])
def test_what_a_text_has(question, text, absent):
    assert refs.missing(question, ["다른 글", text]) == absent


def test_the_texts_are_read_only_while_a_number_is_missing():
    def texts():
        yield "제3조"
        raise AssertionError("더 읽지 않는다")

    assert refs.missing("제3조", texts()) == [] and refs.missing("질문", texts()) == []


# ───────────────────── 질의 ─────────────────────


ROWS = [("a", f"n{n}", f"제{n}조 어떤 규정") for n in range(1, 13)]


def _line(written: str) -> str:
    return f"question: no returned result contains {written}; the searched packs may not have it"


def _query(rows, question: str, *, limit: int = 10, on: bool = True, **kw: Any) -> Any:
    hq = _Hq(rows)
    hq._reference_warning = on
    return hq.query(question, pack_ids=["a", "b"], limit=limit, use_fts=False, **kw)


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("prefer", [True, False])
def test_a_missing_number_gives_one_line_and_the_same_results(rerank, prefer):
    kw = {"use_rerank": rerank, "prefer_pack": prefer}
    got, off = (_query(ROWS, "제3조와 제99조의5, 제99조", on=on, **kw) for on in (True, False))
    assert got.warnings == [*off.warnings, _line("제99조의5, 제99조")]
    assert got.results == off.results and _ids(got)
    assert _query(ROWS, "제3조", **kw).warnings == off.warnings == _query(ROWS, "예산은 3조", **kw).warnings


def _lines(outcome: Any) -> list[str]:
    return [w for w in outcome.warnings if w.startswith("question: ")]


def test_a_small_window_and_an_empty_answer_give_no_line():
    assert _lines(_query(ROWS, "제99조", limit=2)) == [] and _lines(_query([], "제99조")) == []
    assert _lines(_query(ROWS, "제99조", limit=3)) == [_line("제99조")]


def test_the_line_names_only_some_of_many_numbers():
    """경고도 응답 예산에 든다. 번호가 많은 질문이 답을 밀어내면 안 된다."""
    many = [f"제99조의{n}" for n in range(5, 12)]
    assert _lines(_query(ROWS, " ".join(many[:5]))) == [_line(", ".join(many[:5]))]
    assert _lines(_query(ROWS, " ".join(many))) == [_line(", ".join(many[:5]) + " and 2 more")]


def test_the_version_and_the_document_id_of_the_row_count():
    def told(**fields: Any) -> str:
        result = QueryResult(source="vector", node_id="n", score=1.0, text="글", metadata={}, **fields)
        return " ".join(HybridQuery._stored_texts([], [result], {}, lambda _id: None, lambda _id: None))

    assert "제99조의5" in told(version={"version_key": "제99조의5-개정", "valid_to": None})
    assert "제99조의5" in told(row_document_id="규정 제99조의5") and "제99조의5" not in told()


def test_a_result_without_text_or_a_readable_node_gives_no_line():
    assert _lines(_query([*ROWS[:3], ("a", "bare", "")], "제99조")) == []


def test_a_number_in_an_id_or_the_metadata_or_a_folded_result_counts():
    assert _lines(_query([*ROWS, ("a", "law:제99조의5", "글")], "제99조의5", limit=20)) == []
    same = [("a", "x", "같은 글"), ("a", "제99조의5", "같은 글"), ("a", "y", "다른 글")]
    got = _query(same, "제99조의5")
    assert got.results[0].folded_count == 1 and _lines(got) == []


def test_the_end_of_a_joined_and_cut_text_is_not_read_as_a_number():
    """두 레그의 글을 이어 상한에서 자르면 "제99조의5"가 "제99조"로 끝나도, 저장된 조각으로 본다."""
    body = "가" * 3990 + "제99조의5 뒤의 글"
    hq = _legs()
    hq._vector_search = lambda *_, **__: [
        QueryResult(source="vector", node_id="long", score=0.9, text=body, metadata={"pack_id": "a"})]
    hq._bm25_search = lambda *_, **__: []
    hq._fts_search = lambda *_, **__: [
        {"source": "keyword", "node_id": "long", "score": 1.0, "text": "다른 조각", "metadata": {"pack_id": "a"}}]

    def ask(question: str) -> Any:
        return hq.query(question, pack_ids=["a"], limit=10)

    [result] = ask("질의").results
    assert result.text == "다른 조각\n" + body and result.text[:4000].endswith("제99조")
    assert _lines(ask("제99조의5")) == [] and _lines(ask("제99조")) == [_line("제99조")]


# ───────────────────── 저장소와 입구 ─────────────────────


@pytest.fixture
def env(tmp_path, monkeypatch):
    if sqlite3.sqlite_version_info < (3, 43, 0):
        pytest.skip("FTS5 contentless_delete needs SQLite 3.43 or newer")
    monkeypatch.delenv("QUERY_REFERENCE_WARNING", raising=False)
    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    for n in range(1, 6):
        e.seed_source(f"src:{n}", f"zz-near 제{n}조 신고 기한", node_id=f"n{n}")
    yield e
    e.close()


def _warnings(e: SearchEnv, question: str, **kw: Any) -> list[list[str]]:
    """세 입구의 번호 경고."""
    args = [x for k, v in kw.items() for x in (f"--{k}", str(v))]
    cli = e.cli(question, *args)
    assert cli.exit_code == 0, cli.output
    lines = [line.removeprefix("warning: ") for line in cli.stderr.splitlines()]
    return [[w for w in found if w.startswith("question: ")]
            for found in (e.query(question, **kw).get("warnings", []), e.rest(question, **kw).get("warnings", []), lines)]


def test_the_three_entries_give_the_same_line(env):
    assert _warnings(env, "zz-near 제99조의5 신고 기한") == [[_line("제99조의5")]] * 3
    assert _warnings(env, "zz-near 제3조 신고 기한") == [[]] * 3


@pytest.mark.parametrize("available", [True, False])
def test_a_node_with_only_a_hidden_source_does_not_hide_a_missing_number(env, monkeypatch, available):
    """글이 빈 노드도 속성을 읽을 수 있으면 조문 번호를 확인할 수 있다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(env.principal):
        OntologyBuilder(env.graph, env.docs, env.sql, env.vec).add_node(
            "concept", "Concept", "bare", {"name": "bare", "source": PACK}, pack_id=PACK)
    if not available:
        monkeypatch.setattr(env.graph, "_available", False)
    got = env.query("보기법 제99조 점검", use_bm25=False, use_fts=False)
    assert [r["text"] for r in got["results"] if r["node_id"] == "bare"] == [""]
    lines = [w for w in got.get("warnings", []) if w.startswith("question: ")]
    assert lines == ([_line("제99조")] if available else [])


def test_a_number_before_the_offset_counts(env):
    first = env.query("zz-near 제3조 신고 기한", limit=5)["results"][0]["text"]
    number = first.split()[1]
    assert _warnings(env, f"zz-near {number} 신고 기한", limit=5, offset=4) == [[]] * 3


def test_a_number_in_the_text_of_a_folded_version_counts(env):
    from opencrab.ontology.builder import OntologyBuilder
    from tests.test_issue1217_session_text import _save

    env.builder = OntologyBuilder(env.graph, env.docs, env.sql, env.vec)
    first, second = _save(env, "s1", "zz-mid 제99조의5 첫 본문", "zz-near 둘째 본문")
    got = env.query("zz-near 제99조의5", use_bm25=False, use_fts=False, use_rerank=False)
    [shown] = [r for r in got["results"] if r["node_id"] == second]
    assert first in [v["node_id"] for v in shown["metadata"]["folded_duplicates"]["versions"]]
    assert "제99조의5" not in str(got["results"])
    assert not any(w.startswith("question: ") for w in got.get("warnings", []))


@pytest.mark.parametrize("space, spaces, absent", [
    ("evidence", None, "제3조"), ("evidence", ["evidence"], "제3조"), ("resource", ["evidence"], "제99조의5, 제3조")])
def test_the_text_of_a_folded_version_that_no_leg_found_counts(env, space, spaces, absent):
    """요청한 공간 밖의 원문은 세지 않는다(#1505)."""
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.query import _Found
    from opencrab.ontology.result_text import ResultParts
    from tests.test_issue1217_session_text import _save
    from tests.test_query_text_1068 import _node

    env.builder = OntologyBuilder(env.graph, env.docs, env.sql, env.vec)
    [second] = _save(env, "s1", "둘째 본문")
    first = "s1#text-0123456789abcdef"  # 노드에는 글이 없고 원문 행에만 있다.
    _node(env, first, {"title": "빈 판", "source_id": "s1"}, "evidence", "TextUnit")
    env.seed_source(first, "제99조의5 첫 본문", space=space, vector=False)

    def item(node_id: str, **more: Any) -> dict[str, Any]:
        return {"node_id": node_id, "metadata": {"pack_id": PACK}, "score": 0.5, "source": "bm25", **more}

    env.hybrid._search = lambda *_, **__: _Found(
        [item(second, _folded_versions=[item(first)])], [],
        parts={node_id: ResultParts(from_node=True, space="evidence") for node_id in (first, second)})
    got = env.query("제99조의5와 제3조", use_rerank=False, spaces=spaces)
    assert [r["node_id"] for r in got["results"]] == [second] and "제99조의5" not in str(got["results"])
    assert [w for w in got["warnings"] if w.startswith("question: ")] == [_line(absent)]


def test_the_source_of_a_folded_revision_counts_in_any_space(tmp_path, monkeypatch):
    """개정본의 원문 행에는 공간이 없다. 판본의 판정이 공간을 이미 보았다(#1505)."""
    from opencrab.ontology.query import _FOLDED_MEMBERS, _Found
    from opencrab.ontology.result_text import ResultParts
    from tests._version_env import batch, law_item

    if sqlite3.sqlite_version_info < (3, 43, 0):
        pytest.skip("FTS5 contentless_delete needs SQLite 3.43 or newer")
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        done = e.record(batch(*(law_item(f"law:W:{n}", "a", body=f"zz-near 제{n}조 보관", valid_from="2025-01-01") for n in (71, 72))))
        first, second = [item["content_id"] for item in done["items"]]

        def item(node_id: str, **more: Any) -> dict[str, Any]:
            return {"node_id": node_id, "metadata": {"pack_id": PACK}, "score": 0.5, "source": "bm25", **more}

        e.hybrid._search = lambda *_, **__: _Found(
            [item(first, **{_FOLDED_MEMBERS: [item(second)]})], [],
            parts={node_id: ResultParts(space="resource") for node_id in (first, second)})
        got = e.query("제72조와 제3조", spaces=["resource"], use_rerank=False)
        assert [r["node_id"] for r in got["results"]] == [first] and "제72조" not in str(got["results"])
        assert [w for w in got["warnings"] if w.startswith("question: ")] == [_line("제3조")]
    finally:
        e.close()


def test_the_document_id_of_the_node_counts_when_only_its_source_row_is_found(env):
    """MCP는 결과의 노드를 읽어 ``canonical.document_id``를 싣는다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(env.principal):
        OntologyBuilder(env.graph, env.docs, env.sql, env.vec).add_node(
            "concept", "Concept", "only", {"name": "다른 이름", "document_id": "규정 제99조의5"}, pack_id=PACK)
    env.seed_source("src:only", "zz-near 조각", node_id="only")
    got = env.query("zz-near 제99조의5", use_bm25=False, use_fts=False)
    assert "조각" in {r["node_id"]: r["text"] for r in got["results"]}["only"]
    assert not any(w.startswith("question: ") for w in got.get("warnings", []))


def test_the_document_id_counts_in_every_entry(env):
    """MCP는 ``document_id``를 글에서 빼고 따로 싣는다. 세 입구의 경고는 같다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(env.principal):
        OntologyBuilder(env.graph, env.docs, env.sql, env.vec).add_node(
            "concept", "Concept", "doc", {"name": "zz-near 규정", "document_id": "규정 제99조의5"}, pack_id=PACK)
    assert _warnings(env, "zz-near 제99조의5") == [[]] * 3


def test_the_switch_turns_the_line_off(env, monkeypatch):
    from opencrab.config import get_settings
    from opencrab.ontology.query import query_options

    monkeypatch.setenv("QUERY_REFERENCE_WARNING", "0")
    get_settings.cache_clear()
    try:
        env.hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs, **query_options(get_settings()))
        assert _warnings(env, "zz-near 제99조의5 신고 기한") == [[]] * 3
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
