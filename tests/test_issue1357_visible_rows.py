"""결과의 글과 값은 같은 원문 행에서 온다. 순위와 재정렬 서버의 입력은 그대로다."""

import json
import sqlite3
from unittest.mock import Mock

import pytest

from opencrab.common.provenance import same
from opencrab.ontology.query import _collect_parts
from opencrab.ontology.result_text import show
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT as LIMIT
from opencrab.services.result_caps import _wire_length, apply_response_budget
from tests._version_env import PACK, batch, event_item
from tests.test_issue1217_session_text import _query, _save
from tests.test_issue1258_similarity import versions as versions  # noqa: F401
from tests.test_issue1295_record_dates import _evidence, _row
from tests.test_issue1301_same_text import _node
from tests.test_issue1301_same_text import dep as dep  # noqa: F401
from tests.test_issue1343_source_pack import _load
from tests.test_query_text_1068 import _call, _edge, _only, _result
from tests.test_query_text_1068 import env as env  # noqa: F401

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5에는 SQLite 3.43 이상이 필요하다.")


def _chunk(key, text, target, **meta):
    return {"id": key, "text": text, "metadata": {"space": "evidence", "node_id": target, **meta}}


def _ask(dep, question, **kw):
    return dep.mcp("ontology_query", question=question, pack_ids=[PACK], **kw)


@pytest.mark.parametrize("rerank", [True, False])
def test_title_keeps_the_row_values(dep, tmp_path, monkeypatch, rerank):
    _node(dep, "note", {"name": "봄맞이 점검", "issued": "2024-01-01"})
    _load(dep, tmp_path, PACK, [_chunk("note", "덮개를 바꿨다.", "note", speaker="가람", issued="2025-01-01")])
    monkeypatch.setattr(dep.vec, "query", lambda **kw: [])
    result = _result(_ask(dep, "봄맞이", use_rerank=rerank), "note")
    assert result["metadata"]["speaker"] == "가람"
    assert result["metadata"]["issued"] == "2025-01-01"
    assert result["text"].startswith("덮개를 바꿨다.") and "issued: 2024-01-01" in result["text"]


@pytest.mark.parametrize("place", [{"page": 47}, {"provenance": {"location": {"page": 47}}}])
def test_graph_cannot_replace_the_page(env, place):
    """쪽을 ``provenance``에만 적은 행에도 노드의 옛 이름 ``page``가 결과의 쪽이 되지 않는다."""
    env.seed_node("seed", props={"name": "기준점"})
    _evidence(env, "manual", {"name": "설명서", "revision": "초판", "page": 212, "issued": "2020-01-01", "speaker": "가람"})
    _edge(env, "resource", "seed", "contains", "evidence", "manual")
    _row(env, "leaf", "나사 교체", node_id="manual", revision="4판", issued="", speaker="", **place)
    env.monkeypatch.setattr(env.vec, "query", lambda **kw: [])
    # 원문도 찾은 노드가 확장의 시작점이면 그래프가 다시 찾지 않는다.
    expand = env.hybrid._graph_expand
    env.monkeypatch.setattr(env.hybrid, "_graph_expand", lambda anchors, *a, **kw: expand(["seed"], *a, **kw))
    r = _result(env.query("기준점 나사"), "manual")
    m = r["metadata"]
    assert m.get("page") == place.get("page") and m["provenance"]["location"]["page"] == 47
    assert m["revision"] == "4판" and m["issued"] == "2020-01-01" and m["speaker"] == "가람"
    assert {"page: 212", "revision: 초판"} <= set(r["text"].splitlines())


def test_visible_pages_and_first_document(env):
    _evidence(env, "index", {"name": "목차", "document_id": "second", "issued": "2020-01-01"})
    for n, key in enumerate(("first", "second"), 1):
        _evidence(env, key, {"name": key, "day": f"2025-01-0{n}"})
        _row(env, f"leaf{n}", ("zz-near" if n == 1 else "zz-far") + " 안내", node_id="index",
             document_id=key, page=n, issued=f"2024-01-0{n}", note="같음", details=[n], extra={"n": n})
    r = _result(env.query("zz-near", use_fts=False), "index")
    m = r["metadata"]
    assert not {"page", "issued", "document_id", "details", "extra"} & m.keys() and m["note"] == "같음"
    assert m["parts"] == [{"source_id": f"leaf{n}", "document_id": key, "page": n, "issued": f"2024-01-0{n}"}
                          for n, key in enumerate(("first", "second"), 1)]
    assert r["canonical"]["document_id"] == "first" and r["canonical"]["document_dates"] == {"day": "2025-01-01"}
    assert "truncation" not in r


@pytest.mark.parametrize("title", [False, True])
def test_word_boundaries(dep, tmp_path, monkeypatch, title):
    _node(dep, "spec", {"name": "보온통"})
    bodies = ["최대 100", "최대 10", "최대 H13", "최대 H1", "최대 AH1", "규격 최대 20 끝", "최대 20"]
    _load(dep, tmp_path, PACK, [_chunk(f"r{i}", body, "spec", page=i) for i, body in enumerate(bodies)])
    monkeypatch.setattr(dep.vec, "query", lambda **kw: [])
    r = _result(_ask(dep, "보온통 최대" if title else "최대"), "spec")
    assert set(r["text"].splitlines()) == set(bodies[:-1]) | ({"보온통"} if title else set())
    assert len(r["metadata"]["parts"]) == 5 and r["metadata"]["more_parts"] is True
    assert "truncation" not in r


def test_flat_adds_only_the_first_source(dep, tmp_path, monkeypatch):
    _node(dep, "manual", {"name": "제습기"})
    body = "교체 필터 " + "가" * LIMIT
    _load(dep, tmp_path, PACK, [_chunk("leaf", body, "manual", page=47)])
    monkeypatch.setattr(dep.vec, "query", lambda **kw: [])
    question = "제습기 필터"
    before = _result(_ask(dep, question, use_rerank=False, use_fts=False), "manual")
    r = _result(_ask(dep, question, use_rerank=False), "manual")
    assert (r["source"], r["score"], r["raw_score"]) == (before["source"], before["score"], before["raw_score"])
    assert r["text"] == body[:LIMIT] and r["truncation"]["source_locator"]["source_id"] == "leaf"
    assert r["metadata"]["page"] == r["metadata"]["provenance"]["location"]["page"] == 47
    assert "parts" not in r["metadata"]


@pytest.mark.parametrize("node_first", [True, False])
def test_flat_keeps_one_row_in_leg_order(node_first):
    node = {"source": "bm25", "node_id": "book"}
    rows = [{"source": "keyword", "node_id": "book", "source_id": key, "text": key} for key in ("one", "two")]
    legs = [[node], rows] if node_first else [rows, [node]]
    parts = _collect_parts(legs, first_only=True)["book"]
    assert parts.from_node is node_first and parts.bodies == [("one", None)]


def test_exact_limit_and_unproven_tail():
    """두 조각 사이의 줄바꿈도 센다. 증명이 없는 조각에는 위치자를 만들지 않는다."""
    first = {"source": "vector", "node_id": "book", "text": "가" * (LIMIT - 3)}
    last = {"source": "keyword", "node_id": "book", "text": "정답"}
    parts = _collect_parts([[first], [last]], first_only=False)["book"]
    assert show("book", parts, {}, dict, LIMIT).text == first["text"] + "\n정답"
    cut = show("book", parts, {}, dict, LIMIT - 1)
    assert cut.text == "정답\n" + first["text"] and cut.cut_proofs == [None]


def test_keyword_inside_a_hidden_tail():
    """긴 글에 들어 있어도 잘려서 사라질 답은 먼저 보인다."""
    first = {"source": "vector", "node_id": "book", "text": "가" * LIMIT + "\n정답"}
    last = {"source": "keyword", "node_id": "book", "text": "정답"}
    parts = _collect_parts([[first], [last]], first_only=False)["book"]
    assert show("book", parts, {}, dict, LIMIT).text[:LIMIT] == "정답\n" + "가" * (LIMIT - 3)


def test_a_repeat_after_the_cut_hides_nothing(env):
    """짧은 조각을 담은 긴 조각이 있어도, 담은 자리가 잘려 나가면 짧은 조각을 보인다."""
    for key, text in (("a", "독립규정"), ("b", "가" * (LIMIT + 30) + "\n독립규정"), ("c", "토크 12")):
        _row(env, key, text, node_id="book")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "a"))
    r = _result(env.query("토크 독립규정"), "book")
    assert {"토크 12", "독립규정"} <= set(r["text"].splitlines())
    assert {p["source_id"] for p in r["truncation"]["source_locators"]} == {"b"}


def test_the_found_row_leads_the_rows_with_its_body():
    """본문이 같은 두 행 가운데 원문 낱말 검색이 찾은 행의 문서가 앞이다. 다 보이면 검색의 차례 그대로다."""
    def hit(source, key, text):
        return {"source": source, "node_id": "book", "source_id": key, "text": text, "metadata": {"document_id": key}}
    for size, first in ((LIMIT, ["r0", "r1", "v"]), (9, ["v", "r1", "r0"])):
        legs = [[hit("vector", "v", "가" * size), hit("vector", "r1", "토크 12")], [hit("keyword", "r0", "토크 12")]]
        parts = _collect_parts(legs, first_only=False)["book"]
        assert [key for key, _meta in parts.visible_rows(LIMIT)] == first


def test_the_spaces_around_a_body_say_nothing():
    texts = ("유의 사항\n", "유의 사항\n필터 교체", "유의 사항\n필터 교체\n")
    for order in (texts, texts[::-1]):
        rows = [{"source": "vector", "node_id": "book", "text": text} for text in order]
        parts = _collect_parts([rows], first_only=False)["book"]
        assert show("book", parts, {}, dict, LIMIT).text.strip() == "유의 사항\n필터 교체"


@pytest.mark.parametrize("texts", [("앞 글", "토크 12", "표 토크 12"), ("앞 글", "토크 12", "표 토크 12", "안 표 토크 12")])
def test_the_body_with_the_hit_leads(texts):
    """앞세운 조각이 뒤의 조각에 들어 숨으면 앞자리도 잃는다. 그래서 그 조각을 온전히 담은 가장 긴 조각을 앞에 둔다."""
    legs = [[{"source": "vector", "node_id": "book", "text": text} for text in (*texts, "가" * LIMIT)],
            [{"source": "keyword", "node_id": "book", "text": "토크 12"}]]
    parts = _collect_parts(legs, first_only=False)["book"]
    assert parts.shown_bodies(LIMIT) == [texts[-1], "앞 글", "가" * LIMIT]


def test_a_repeat_that_nobody_sees_has_no_locator():
    """잘린 자리 뒤의 조각은 다른 조각에 들어 있으면 따로 알리지 않는다."""
    def proof(key):
        return {"source_id": key, "pack_id": PACK, "source_digest": key}
    texts = {"a": "가" * LIMIT, "b": "나사", "c": "나사 조립"}
    rows = [{"source": "vector", "node_id": "book", "source_id": key, "text": text, "_query_provenance": proof(key),
             "metadata": {"pack_id": PACK}} for key, text in texts.items()]
    shown = show("book", _collect_parts([rows], first_only=False)["book"], {"pack_id": PACK}, dict, LIMIT)
    assert shown.cut_proofs == [proof("c")]


def test_a_mark_at_the_end_ends_the_word():
    """문장 부호로 끝난 조각은 뒤에 무엇이 와도 거기서 끝난다."""
    rows = [{"source": "vector", "node_id": "book", "text": text} for text in ("(참고)", "앞(참고)뒤", " ")]
    parts = _collect_parts([rows], first_only=False)["book"]
    assert show("book", parts, {}, dict, LIMIT).text == "앞(참고)뒤"


@pytest.mark.parametrize("page", [47, 212])
def test_the_page_of_the_node_stays_when_the_row_says_the_same(page):
    row = {"source": "vector", "node_id": "book", "text": "글", "metadata": {"provenance": {"location": {"page": 47}}}}
    node = {"source": "graph", "node_id": "book", "metadata": {"page": page}}
    parts = _collect_parts([[row], [node]], first_only=False)["book"]
    assert parts.visible_metadata({}, LIMIT) == ({"page": 47} if page == 47 else {})


def test_true_is_not_one(env):
    _evidence(env, "manual", {"name": "zz-near", "weight": True, "count": 1})
    _row(env, "leaf", "본문", node_id="manual", weight=1, count=1)
    r = _result(env.query("zz-near 본문"), "manual")
    assert r["metadata"]["weight"] == 1 and "weight: true" in r["text"].splitlines() and "count" not in r["text"]


def test_short_source_join_keeps_spaces():
    """원문만 맞은 짧은 결과는 조각을 이을 때마다 바깥 공백을 뗀다."""
    rows = [{"source": "vector", "node_id": "book", "text": text} for text in ("  앞 ", " 뒤 ", " 끝 ")]
    parts = _collect_parts([rows], first_only=False)["book"]
    assert show("book", parts, {}, dict, LIMIT).text == "앞 \n 뒤\n 끝"


def test_a_row_that_two_legs_found_is_shown_once(env):
    """끝에 줄바꿈이 있는 조각을 두 검색이 찾아도 글과 위치자에 한 번만 든다."""
    for key, text in (("one", "도면 하나\n"), ("two", "도면 둘\n")):
        _row(env, key, text, node_id="book")
    r = _result(env.query("도면"), "book")
    assert sorted(r["text"].split()) == ["도면", "도면", "둘", "하나"]
    assert [part.keys() for part in r["metadata"]["parts"]] == [{"source_id"}] * 2


def test_the_origin_of_each_row_is_readable(env):
    """쪽을 새 자리(``provenance``)에만 적은 조각도 제 쪽을 알린다. 주소처럼 같은 것은 결과의 출처에 남는다."""
    for n in (1, 2):
        _row(env, f"leaf{n}", f"도면 {n}", node_id="book", provenance={"source_ref": "A.pdf", "location": {"page": n}})
    m = _result(env.query("도면"), "book")["metadata"]
    assert m["provenance"] == {"source_ref": "A.pdf"}
    assert {p["source_id"]: p["provenance"]["location"]["page"] for p in m["parts"]} == {"leaf1": 1, "leaf2": 2}


def test_a_value_of_the_caller_named_parts_stays_with_one_row(env):
    _row(env, "leaf", "도면", node_id="book", parts=3, more_parts="예비")
    m = _result(env.query("도면"), "book")["metadata"]
    assert (m["parts"], m["more_parts"]) == (3, "예비")


def test_a_title_cut_from_the_body_is_not_repeated(env):
    """낱말의 가운데서 잘라 만든 긴 제목은 본문에 든 글이다. 낱말의 경계는 원문 조각끼리만 본다."""
    body = "zz-near 여과기를 뺄 때는 덮개를 왼쪽으로 돌리고 나사를 모두 푼 다음 천천히 들어 올린다."
    title = body[:body.index("천천히") + 2]
    assert len(title) >= 40
    _evidence(env, "leaf", {"name": title})
    _row(env, "leaf", body)
    assert _result(env.query("zz-near"), "leaf")["text"] == body


def test_the_node_gives_no_value_for_a_name_that_differs():
    """행마다 쪽이 다르면 결과의 쪽은 없다. 노드의 쪽이 그 자리에 오지 않는다."""
    rows = [{"source": "vector", "node_id": "book", "source_id": key, "text": key, "metadata": {"page": n}}
            for n, key in enumerate(("앞", "뒤"), 1)]
    node = {"source": "graph", "node_id": "book", "metadata": {"page": 3, "speaker": "솔"}}
    m = _collect_parts([rows, [node]], first_only=False)["book"].visible_metadata({"page": 3}, LIMIT)
    assert "page" not in m and m["speaker"] == "솔" and [p["page"] for p in m["parts"]] == [1, 2]


def test_an_empty_value_of_the_graph_hides_no_value():
    legs = [[{"source": "bm25", "node_id": "book", "metadata": {"pack_id": PACK, "label": "안내"}}],
            [{"source": "graph", "node_id": "book", "metadata": {"pack_id": "", "label": ""}}]]
    parts = _collect_parts(legs, first_only=False)["book"]
    assert parts.node_metadata == {"pack_id": PACK, "label": "안내"}


def test_parts_count_toward_the_budget(env):
    for key in ("one", "two"):
        for n in range(3):
            _row(env, f"{key}{n}", f"도면 {key} {n}", node_id=key, note=str(n) * (LIMIT + 1))
    answer = env.query("도면")
    assert len(answer["results"]) == 2
    for item in answer["results"]:
        assert [len(p["note"]) for p in item["metadata"]["parts"]] == [LIMIT] * 3
        assert len(item["truncation"]["fields"]) == 3 and "full_text_unavailable" not in item["truncation"]
    budget = _wire_length(answer) - 1
    kept = apply_response_budget(answer, budget=budget)
    assert kept["next_offset"] == 1 and kept["results"] == answer["results"][:1] and _wire_length(kept) <= budget


def test_cut_moves_only_the_keyword_hit_and_keeps_the_model_input(env):
    body = "zz-near " + "가" * LIMIT
    _row(env, "long", body, node_id="book", page=4)
    _row(env, "answer", "토크 12", node_id="book", page=8)
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "long"))
    model = Mock()
    model.scores.side_effect = lambda question, texts: [1.0] * len(texts)
    env.hybrid._rerank_server = model
    r = _result(env.query("토크"), "book")
    [sent] = model.scores.call_args.args[1]
    assert sent and body.startswith(sent)
    assert r["text"] == ("토크 12\n" + body)[:LIMIT]
    assert r["metadata"]["parts"] == [{"source_id": "answer", "page": 8}, {"source_id": "long", "page": 4}]
    [locator] = r["truncation"]["source_locators"]
    assert locator["source_id"] == "long"
    read = _call(env, "ontology_get_source_range", source_locator=locator, offset_bytes=0, length_bytes=8)
    assert read["text"] == body[:8]


@pytest.mark.parametrize("proven", [True, False])
def test_a_folded_result_does_not_repeat_a_cut_text(env, proven):
    """대표가 잘린 조각의 위치자를 모두 주면 구성원은 같은 글을 싣지 않는다(#1323). 증명이 없는 조각이 있으면 싣는다."""
    for key in ("one", "two"):
        for n in range(3):
            _row(env, f"{key}{n}", f"도면 {n} " + "가" * 1500, node_id=key)
    if not proven:
        env.monkeypatch.setattr("opencrab.ontology.query._source_provenance", lambda *_args, **_kw: None)
    [r] = env.query("도면", use_bm25=False)["results"]
    [member] = r["metadata"]["folded_duplicates"]["members"]
    assert len(r["text"]) == LIMIT and ("text" in member) is not proven
    assert "_query" not in json.dumps(r)
    if proven:  # 벡터와 낱말 검색이 함께 찾은 조각도 위치자는 하나다.
        assert len(r["truncation"]["source_locators"]) == 1 and "more_source_locators" not in r["truncation"]


def test_hidden_rows_and_locator_limit(env):
    env.seed_node("book", props={"name": "안내서"})
    env.seed_node("d0", props={"day": "2025-01-01"})
    for n in range(7):
        body = ("zz-near " if not n else f"다음 {n} ") + "가" * LIMIT
        _row(env, f"r{n}", body, node_id="book", page=n, note="나" * (LIMIT + 1), document_id=f"d{n}")
    r = _result(env.query("zz-near", use_fts=False), "book")
    m, cut = r["metadata"], r["truncation"]
    assert m["page"] == 0 and m["document_id"] == "d0" and "parts" not in m
    assert r["canonical"]["document_id"] == "d0" and r["canonical"]["document_dates"] == {"day": "2025-01-01"}
    assert len(m["note"]) == LIMIT and {"path": ["metadata", "note"], "original_chars": LIMIT + 1} in cut["fields"]
    assert cut["source_locators"][0]["source_id"] == "r0"
    assert len(cut["source_locators"]) == 5 and cut["more_source_locators"] is True


def test_an_article_of_a_hidden_row_is_found(env):
    """글에 보이지 않는 행이 적은 조문도 찾은 것이다. 못 찾았다고 알리지 않는다(#664)."""
    _row(env, "long", "zz-near " + "가" * LIMIT, node_id="book")
    _row(env, "leaf", "다음 글", node_id="book", section="제9조")
    answer = env.query("zz-near 제9조", use_fts=False)
    assert "제9조" not in json.dumps(answer["results"], ensure_ascii=False)
    assert not [w for w in answer.get("warnings", []) if w.startswith("question:")]


def test_folded_rows_keep_their_own_pages(env):
    for key, start in (("one", 10), ("two", 20)):
        for i in range(2):
            _row(env, f"{key}{i}", f"도면 {i}", node_id=key, page=start + i)
    [r] = env.query("도면", use_bm25=False)["results"]
    [member] = r["metadata"]["folded_duplicates"]["members"]
    for item in (r, member):
        key = item["node_id"]
        start = 10 if key == "one" else 20
        assert {p["source_id"]: p["page"] for p in item["metadata"]["parts"]} == {f"{key}{i}": start + i for i in range(2)}


def test_session_uses_the_row_of_the_text_node(env):
    _save(env, "s1")
    _evidence(env, "s1#text", {"title": "기록", "source_id": "s1"})
    _row(env, "s1#text", "대화", speaker="솔")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1"))
    [r] = _query(env, use_bm25=False, use_fts=False)
    assert r["node_id"] == "s1#text" and r["text"].startswith("대화")
    assert r["metadata"]["speaker"] == "솔" and "ended_at" not in r["metadata"]


def test_revision_and_all_entries(versions):
    event = event_item("season", body="도면 H13")
    event["content"]["chunks"] = ["도면 H1"]
    key = versions.record(batch(event))["items"][0]["content_id"]
    cli = versions.cli("도면")
    assert cli.exit_code == 0, cli.output
    for reply in (versions.query("도면"), versions.rest("도면"), json.loads(cli.stdout)):
        r = _result(reply, key)
        assert "version" in r and {"도면 H1", "도면 H13"} <= set(r["text"].splitlines())
        assert len(r["metadata"]["parts"]) == 2 and "truncation" not in r


def test_the_model_reads_the_text_of_the_ranking(env):
    """재정렬 서버에는 전과 같은 글을 보낸다. 보일 글의 낱말 경계, 조각의 값, 시각은 그 글을 바꾸지 않는다."""
    _evidence(env, "spec", {"name": "보온통", "page": 2, "day": "2025-01-01"})
    for page, text in ((1, "최대 100"), (2, "최대 10")):
        _row(env, f"r{page}", text, node_id="spec", page=page)
    model = Mock()
    model.scores.side_effect = lambda question, texts: [1.0] * len(texts)
    env.hybrid._rerank_server = model
    r = _result(env.query("최대"), "spec")
    assert model.scores.call_args.args[1] == ["최대 100\n보온통\nday: 2025-01-01"]
    assert sorted(r["text"].splitlines()) == ["page: 2", "보온통", "최대 10", "최대 100"]
    assert r["metadata"]["day"] == "2025-01-01"


def test_the_result_keeps_its_own_node_id(env):
    """같은 id의 원문이 다른 노드를 가리켜도 결과의 ``node_id``는 찾은 노드의 것이다."""
    _evidence(env, "leaf", {"name": "zz-near 표지"})
    env.seed_source("leaf", "본문", space="evidence", node_id="book", vector=False)
    r = _result(env.query("zz-near", use_bm25=False, use_fts=False), "leaf")
    assert r["text"].startswith("본문") and r["metadata"]["node_id"] == "leaf"


def test_a_source_of_another_pack_is_not_the_body_of_the_node():
    node = {"source": "bm25", "node_id": "book", "metadata": {"pack_id": PACK, "speaker": "가람"}}
    row = {"source": "keyword", "node_id": "book", "source_id": "leaf", "text": "남의 글", "metadata": {"pack_id": "other"}}
    assert _collect_parts([[node], [row]], first_only=True)["book"].bodies == []
    parts = _collect_parts([[node], [row]], first_only=False)["book"]
    shown = show("book", parts, {"pack_id": PACK}, lambda: {"pack_id": PACK, "name": "제 이름"}, LIMIT)
    assert shown.text == "남의 글"
    assert parts.visible_metadata({"pack_id": "other"}, LIMIT) == {"pack_id": "other"}


def test_equal_values_have_the_same_type():
    assert same([{"a": 1, "b": 2}, {"a": True, "b": 2}]) == {"b": 2}
