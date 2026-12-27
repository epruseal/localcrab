"""#1325, #1323: 본문이 ``text``가 아닌 노드도 글자까지 같으면 접고, 접힌 구성원은 대표와 같은 글을 되풀이하지 않는다.

쓰기와 읽기는 MCP 도구로 한다. 저장소는 실제이고 임베딩만 가짜다. 계약은 docs/ARCHITECTURE.md 10절에 있다.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from opencrab.ontology.query import (
    HybridQuery,
    QueryResult,
    _collect_parts,
    _repeats,
    _SourceRows,
)
from opencrab.ontology.result_text import fold_key
from opencrab.services.result_caps import (
    QUERY_FIELD_CHAR_LIMIT,
    ROW_DOCUMENT_ID,
    cap_query_item,
)
from opencrab.stores._source_integrity import PackScope
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1301_same_text import (
    SECOND,
    VECTOR,
    _ask,
    _group,
    _members,
    _node,
    _row,
)
from tests.test_issue1301_same_text import dep as dep  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

BODY = "zz-near 펌프의 압력이 기준보다 낮으면 먼저 흡입 거름망을 씻고, 그래도 낮으면 회전 날개의 닳은 정도를 잰다."
NAME = "zz-near 펌프"
WAYS = {"all": {}, "vector": VECTOR, "bm25": {"use_fts": False}, "flat": {"use_rerank": False}, "flat-vector": {**VECTOR, "use_rerank": False}}


def _add(dep: Any, node_id: str, properties: dict[str, Any], pack: str = PACK, *, space: str = "concept", kind: str = "Concept") -> None:  # noqa: F811
    out = dep.mcp("ontology_add_node", space=space, node_type=kind, node_id=node_id, pack_id=pack, properties=properties)
    assert "error" not in out and out["stores"]["vector"] == "ok", out


def _both(dep: Any, way: str, monkeypatch: Any) -> list[dict[str, Any]]:  # noqa: F811
    if way == "bm25":  # BM25만 찾은 사본이다.
        monkeypatch.setattr(dep.vec, "query", lambda **_kw: [])
    return _ask(dep, pack_ids=[PACK, SECOND], auto_pack=False, limit=20, **WAYS[way])


# ───────────────────── 본문이 text가 아닌 노드 (#1325) ─────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize(("space", "kind", "properties"), [
    ("claim", "Claim", {"statement": BODY}), ("claim", "Claim", {"statement": BODY, "text": BODY}),
    ("concept", "Concept", {"description": BODY}), ("concept", "Concept", {"text": BODY}),
], ids=["statement", "statement-text", "description", "text"])
def test_equal_nodes_of_two_packs_take_one_place(dep, monkeypatch, way, space, kind, properties):  # noqa: F811
    for node_id, pack in (("c1", PACK), ("c2", SECOND)):
        _add(dep, node_id, {"name": NAME, **properties}, pack, space=space, kind=kind)
    found = _group(_both(dep, way, monkeypatch), "c1", "c2")
    [member] = found["metadata"]["folded_duplicates"]["members"]
    assert {each["node_id"]: each["metadata"]["pack_id"] for each in (found, member)} == {"c1": PACK, "c2": SECOND}
    assert found["canonical"]["resolved"] is member["canonical"]["resolved"] is True
    assert BODY in found["text"] and "text" not in member


@pytest.mark.parametrize("way", ["all", "bm25", "flat"])
def test_nodes_with_a_difference_keep_their_places(dep, monkeypatch, way):  # noqa: F811
    nodes = {
        "a": {"name": NAME, "description": BODY}, "b": {"name": NAME, "description": BODY, "measured": 3},
        "c": {"name": NAME, "description": BODY, "measured": 4}, "d": {"name": NAME, "description": BODY, "작성일": "2026-01-01"},
        "e": {"name": NAME, "description": BODY, "작성일": "2026-02-01"}, "f": {"name": f"{NAME} 둘", "description": BODY},
        "g": {"name": NAME}, "h": {"name": NAME}, "i": {"name": NAME, "kind": "기계"}, "j": {"name": NAME, "kind": "기계"},
    }
    for node_id, properties in nodes.items():
        _add(dep, node_id, properties, SECOND if node_id in "hj" else PACK)
    results = _both(dep, way, monkeypatch)
    assert {r["node_id"] for r in results} == set(nodes) and not any(_members(r) for r in results)


@pytest.mark.parametrize("way", WAYS)
def test_session_records_with_one_title_keep_their_texts(dep, monkeypatch, way):  # noqa: F811
    """본문 없는 기록의 자리에는 세션의 본문이 보인다(#1217). 기록을 접으면 다른 세션의 본문이 사라진다."""
    title = f"{NAME} 압력이 낮을 때 무엇을 먼저 볼지 정하려고 담당자 둘이 나눈 이야기"
    texts = {"s1": "거름망을 씻기로 정했다", "s2": "회전 날개를 바꾸기로 정했다"}
    for key, text in texts.items():
        _add(dep, key, {"title": title, "ended": "2026-01-01"}, space="evidence", kind="LogEntry")
        _node(dep, f"{key}#text", {"text": text, "source_id": key})
    found = {r["node_id"]: r["text"] for r in _both(dep, way, monkeypatch) if r["node_id"][:2] in texts}
    assert {key.split("#")[0]: text.split("\n")[0] for key, text in found.items()} == texts


def test_a_failed_read_folds_nothing(dep, monkeypatch):  # noqa: F811
    for node_id in ("c1", "c2"):
        _add(dep, node_id, {"name": NAME, "description": BODY})
    with monkeypatch.context() as patch:
        patch.setattr(dep.graph, "read_nodes_scoped", lambda *_args: {})
        assert {r["node_id"] for r in _ask(dep, **VECTOR)} == {"c1", "c2"}
    _group(_ask(dep, **VECTOR), "c1", "c2")


def test_the_leg_that_found_a_node_does_not_change_its_key(dep):  # noqa: F811
    """그래프의 결과는 속성을 ``metadata``에 담아 답의 글에서 뺀다. 열쇠에는 있다."""
    props = {"name": NAME, "description": BODY, "작성일": "2026-01-01", "level": 3}
    hits = [
        {"node_id": "g", "source": "graph", "metadata": {**props, "pack_id": PACK, "id": "g", "space": "concept", "degree": 2}},
        {"node_id": "k", "source": "bm25", "properties": {**dict(reversed(props.items())), "pack_id": SECOND, "owner_id": "me"}},
    ]
    HybridQuery(dep.vec, dep.graph, doc_store=dep.docs)._tag_shown_bodies(
        hits, _collect_parts([hits], first_only=False), [PACK, SECOND], _SourceRows(dep.docs), PackScope([PACK, SECOND]), None, None)
    [key] = hits[0]["_fold_bodies"]
    assert hits[1]["_fold_bodies"] == {key} and all(str(value) in key for value in props.values())


def test_the_key_has_every_property_that_a_reader_sees():
    digest = "a" * 64
    one = fold_key("c1", {"name": "c1", "statement": BODY, "status": "validated", "pack_id": "a", "document_id": "d1", "hash": digest, "note": "", "url": None})
    two = fold_key("c2", {"status": "validated", "statement": BODY, "name": "c2", "pack_id": "b", "user_id": "me", "provenance": PROOF})
    assert one == two and json.loads(one or "") == {"statement": BODY, "status": "validated"}
    assert one != fold_key("c1", {"statement": BODY, "status": "candidate"})
    assert fold_key("c1", {"statement": "짧다"})
    # 이름이 아닌 속성은 값이 id여도 글에 보인다.
    assert fold_key("c1", {"statement": BODY, "code": "c1"}) != fold_key("c2", {"statement": BODY, "code": "c2"})
    # 서로 다른 속성의 글이 이어져 같아 보이지 않는다.
    assert fold_key("c1", {"statement": f"{BODY}\nx: 1"}) != fold_key("c1", {"statement": BODY, "x": 1})
    for name in ("name", "title", "label", "finding"):
        assert fold_key("c1", {name: BODY}), "긴 글이 있는 노드"


@pytest.mark.parametrize("rerank", [True, False])
def test_a_body_inside_another_property_still_tells_nodes_apart(dep, rerank):  # noqa: F811
    """답의 글은 앞에 나온 글의 일부를 되풀이하지 않는다. 열쇠에서 빼면 다른 주장이 한 자리로 접힌다."""
    says = {"c1": f"{BODY} 거름망이 먼저다.", "c2": f"{BODY} 회전 날개가 먼저다."}
    for node_id, statement in says.items():
        _add(dep, node_id, {"statement": statement, "name": NAME, "context": " ".join(says.values())}, space="claim", kind="Claim")
    results = _ask(dep, use_rerank=rerank)
    assert {r["node_id"] for r in results} == set(says) and not any(_members(r) for r in results)


@pytest.mark.parametrize("rerank", [True, False])
def test_the_text_of_a_member_stays_when_the_place_shows_another_value(dep, rerank):  # noqa: F811
    """두 노드의 ``text``는 같다. 하나는 그 글을 품은 설명 때문에 다른 값만 보인다."""
    text = f"{BODY} pressure_kpa: 10"
    _node(dep, "t1", {"text": text, "description": f"{text}0"})
    _node(dep, "t2", {"text": text})
    found = _group(_ask(dep, use_rerank=rerank), "t1", "t2")
    [member] = found["metadata"]["folded_duplicates"]["members"]
    texts = {found["node_id"]: found["text"], member["node_id"]: member.get("text")}
    assert texts == {"t1": f"{text}0", "t2": text}


@pytest.mark.parametrize("properties", [
    {}, {"name": "표 1"}, {"name": "표 1", "title": "표 1", "label": "표"}, {"name": "표 1", "kind": "표", "page": 3},
    {"name": "표 1", "source": f"{BODY} 1쪽"}, {"name": "표 1", "heading_path": f"{BODY} > 1절"}, {"name": "표 1", "url": "https://example.org/" + "a" * 60},
    {"name": "표 1", "description": "  "}, {"name": "표 1", "description": "c1"}, {"name": "표 1", "rows": [BODY, BODY]},
    {"name": "표 1", "description": None}, {"name": "표 1", "pack_id": BODY},
])
def test_a_name_and_short_values_do_not_identify_a_node(properties):
    assert fold_key("c1", properties) is None


# ───────────────────── 구성원의 글 (#1323) ─────────────────────


@pytest.mark.parametrize("node", [False, True], ids=["row", "node"])
@pytest.mark.parametrize("body", [BODY, BODY + " 가나다라" * 2000], ids=["short", "long"])
def test_a_member_does_not_repeat_the_text(dep, body, node):  # noqa: F811
    if node:
        _node(dep, "r1", {"text": body})
        _node(dep, "r2", {"text": body}, SECOND)
    else:
        _row(dep, "r1", body)
        _row(dep, "r2", body, SECOND)
    [found] = _ask(dep, pack_ids=[PACK, SECOND], auto_pack=False)
    [member] = found["metadata"]["folded_duplicates"]["members"]
    assert found["text"].startswith(body[:QUERY_FIELD_CHAR_LIMIT]) and "text" not in member and "truncation" not in member
    assert {member["metadata"]["pack_id"], found["metadata"]["pack_id"]} == {PACK, SECOND}
    assert member["score"] <= found["score"] and "canonical" in member and body[:50] not in json.dumps(member["canonical"], ensure_ascii=False)
    if len(body) > QUERY_FIELD_CHAR_LIMIT:
        assert found["truncation"]["full_text_tool"] == ("ontology_get_node" if node else "ontology_get_source_range")


def test_a_line_that_only_the_member_has_is_shown(dep):  # noqa: F811
    for node_id, page in (("t1", 1), ("t2", 2)):
        _node(dep, node_id, {"text": BODY, "page": page})
    found = _group(_ask(dep), "t1", "t2")
    [member] = found["metadata"]["folded_duplicates"]["members"]
    assert {found["text"], member["text"]} == {f"{BODY}\npage: 1", f"{BODY}\npage: 2"}


def test_the_three_entries_give_one_shape(tmp_path, monkeypatch):
    env = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    try:
        for key in ("r1", "r2"):
            env.seed_source(key, BODY, node_id=key)
        cli = env.cli("zz-near 펌프")
        assert cli.exit_code == 0, cli.output
        listed = env.cli("zz-near 펌프", "--json-output", envelope=False)
        answers = [env.query("zz-near 펌프")["results"], env.rest("zz-near 펌프")["results"],
                   json.loads(cli.stdout)["results"], json.loads(listed.stdout)]
        for [found] in answers:
            [member] = found["metadata"]["folded_duplicates"]["members"]
            assert found["text"] == BODY and "text" not in member
            assert {found["node_id"], member["node_id"]} == {"r1", "r2"} and member["metadata"]["pack_id"] == PACK
        # 서버 안의 결과는 글을 지닌다. 조문 경고(#664)가 읽는다.
        [result] = env.hybrid.query("zz-near 펌프", pack_ids=[PACK]).results
        assert result.folded_members[0].text == BODY and result.folded_members[0].text_repeated
    finally:
        env.close()


LONG = BODY + " 가나다라" * 2000
CUT = LONG[:QUERY_FIELD_CHAR_LIMIT]
PROOF = {"source_id": "s", "pack_id": "p", "source_digest": "d"}


def _result(text: str | None, **kw: Any) -> QueryResult:
    return QueryResult(source="vector", node_id="n", score=1.0, text=text, **kw)


@pytest.mark.parametrize(("member", "home", "repeated"), [
    (_result(BODY), _result(BODY), True),
    (_result(BODY), _result(f"{BODY}\npage: 1"), True),
    (_result(f"{BODY}\npage: 1"), _result(BODY), False),
    (_result(BODY), _result("다른 글"), False),
    # 앞부분이 같은 다른 값이다.
    (_result(f"{BODY}\npressure: 10"), _result(f"{BODY}\npressure: 100"), False),
    (_result("10"), _result("110"), False),
    (_result(f"{BODY}\npressure: 10"), _result(f"{BODY}\npressure: 10\nstate: on"), True),
    (_result(""), _result(BODY), False),
    (_result(""), _result(f"{BODY}\n\n끝줄"), False),
    (_result(None), _result(BODY), False),
    (_result(BODY), _result(None), False),
    # 잘리는 글은 대표가 나머지를 읽는 길을 줄 때만 뺀다.
    (_result(LONG, provenance=PROOF), _result(LONG), False),
    (_result(LONG), _result(LONG, provenance=PROOF), True),
    (_result(LONG), _result(LONG, node_has_rest=True), True),
    (_result(LONG), _result(LONG, provenance=PROOF, provenance_invalidated=True), False),
    (_result(LONG), _result(LONG, provenance=PROOF, text_transformed=True), False),
    (_result(CUT), _result(f"{CUT}\n끝줄", node_has_rest=True), True),
    (_result(CUT), _result(LONG), False),  # 줄 가운데에서 끊긴 글이다.
    (_result(CUT, source_chars=len(LONG), provenance=PROOF), _result(CUT), False),
    # 병합이 글을 앞 4,000자로 줄였으면 나머지가 같은지 알 수 없다.
    (_result(CUT, source_chars=len(LONG)), _result(CUT, source_chars=len(LONG), provenance=PROOF), False),
    (_result(LONG), _result(CUT, source_chars=len(LONG), provenance=PROOF), False),
    (_result(LONG + "10"), _result(LONG + "100", provenance=PROOF), False),
    # 대표에서는 그 글의 끝이 4,000자 뒤에 있어 보이지 않는다.
    (_result(CUT), _result(f"앞줄\n{CUT}\n끝줄", node_has_rest=True), False),
])
def test_the_text_goes_away_only_when_the_place_shows_it(member, home, repeated):
    assert _repeats(member, home) is repeated


def test_a_cut_member_keeps_its_text_and_its_locator(tmp_path, monkeypatch):
    """두 노드가 끝만 다른 같은 원문 둘을 반대 순서로 가진다. 대표의 위치자로는 구성원의 끝을 읽지 못한다."""
    env = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    try:
        for key, end, node_id in (("s0", "100", "n1"), ("s1", "10", "n1"), ("s2", "10", "n2"), ("s3", "100", "n2")):
            env.seed_source(key, LONG + end, node_id=node_id)
        [found] = env.query("zz-near 펌프", use_rerank=False)["results"]
        [member] = found["metadata"]["folded_duplicates"]["members"]
        assert member["text"].startswith(BODY)
        read = {each["truncation"]["source_locator"]["source_id"] for each in (found, member)}
        assert len(read & {"s0", "s3"}) == len(read & {"s1", "s2"}) == 1
    finally:
        env.close()


def test_an_item_without_its_text_tells_nothing_about_it():
    kept = {"provenance": PROOF, "provenance_invalidated": True, "text_transformed": True, "source_chars": 9000, "node_has_rest": True}
    result = _result(BODY, metadata={"pack_id": "p", "note": LONG}, row_document_id="d1", text_repeated=True, **kept)
    item = result.to_cap_item()
    assert item == {**result.to_dict(), ROW_DOCUMENT_ID: "d1"} and "text" not in item
    capped = cap_query_item(item)
    assert capped["truncation"] == {"limit_chars": QUERY_FIELD_CHAR_LIMIT, "fields": [{"path": ["metadata", "note"], "original_chars": len(LONG)}]}
    assert "text" in _result(BODY).to_dict() and "text" in _result(None).to_dict()
