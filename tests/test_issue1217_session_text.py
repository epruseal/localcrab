"""#1217: 본문 없는 세션 기록이 찾아지면 그 자리에 같은 세션의 본문을 보인다.

클라이언트는 세션의 기록을 ``<id>``의 LogEntry로, 본문을 ``<id>#text``의 TextUnit으로 저장한다. 저장은 ``pack_ingest``로,
읽기는 ``ontology_query``로 한다. 저장소는 실제 단일 파일이다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from opencrab.ontology import query as query_module
from opencrab.ontology.query import HybridQuery, _fold_session_texts, _Found, _SourceRows
from opencrab.ontology.result_text import ResultParts
from opencrab.services import result_caps
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import OTHER, PACK
from tests.test_query_text_1068 import _call, _edge, _fork, _node, _only
from tests.test_query_text_1068 import env as env  # noqa: F401 -- fixture

VECTOR = {"use_bm25": False, "use_fts": False}
FLAT = {**VECTOR, "use_rerank": False}
SESSIONS = ("s1", "s2", "s3")


def _body(key: str) -> str:
    return f"대화 {key}: 펌프를 고치기로 정했다. " + "자세한 대화가 이어진다. " * 300 + f"끝 {key}"


def _record(key, **properties):
    return {"space": "evidence", "node_type": "LogEntry", "node_id": key,
            "properties": {"title": f"zz-near project {key}", "ended_at": "2026-12-24", **properties}}


def _save(env, key, *texts, pack=PACK, record=None):  # noqa: F811
    """기록을 쓰고, 같은 id로 본문을 차례로 보낸다. 본문 노드의 id를 준다."""
    out = _call(env, "pack_ingest", who=env.principal, pack_id=pack, nodes=[record or _record(key)])
    assert out["status"] == "ok", out
    made = [_call(env, "pack_ingest", who=env.principal, pack_id=pack, text=text, source_id=key) for text in texts]
    assert all(each["status"] == "ok" for each in made), made
    return [each["evidence_node"] for each in made]


def _query(env, **args):  # noqa: F811
    out = env.query("zz-near project", **args)
    assert "error" not in out, out
    return [r for r in out["results"] if not r["node_id"].startswith("dataset:")]  # 팩의 앵커는 보지 않는다.


def _as_before(env, **args):  # noqa: F811
    """이 동작이 없는 결과."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HybridQuery, "_with_session_texts", lambda _self, found, limit, *_rest: found.items[:limit])
        return _query(env, **args)


def _place(result):
    return result["score"], result["raw_score"], result["source"]


def _versions(result):
    return result["metadata"].get("folded_duplicates", {}).get("versions", [])


@pytest.mark.parametrize("args, found", [
    (VECTOR, True), (FLAT, True), ({}, True), ({"spaces": ["evidence"]}, True),
    (VECTOR, False), (FLAT, False), ({**VECTOR, "spaces": ["evidence"]}, False),
])
def test_the_text_of_the_session_takes_the_place_of_its_record(env, args, found):  # noqa: F811
    for key in SESSIONS:
        assert _save(env, key, _body(key)) == [f"{key}#text"]
    if not found:  # 본문은 어느 검색의 후보에도 없다.
        env.monkeypatch.setattr(env.vec, "query", _only(env.vec, *SESSIONS))
    before, after = _as_before(env, **args), _query(env, **args)
    assert set(SESSIONS) & {r["node_id"] for r in before}
    assert [_place(r) for r in after] == [_place(r) for r in before]
    for old, new in zip(before, after, strict=True):
        key = old["node_id"].removesuffix("#text")
        assert new["node_id"] == new["canonical"]["node_id"] == f"{key}#text"
        assert new["text"].startswith(f"대화 {key}:") and new["canonical"]["node_type"] == "TextUnit"
        assert new["metadata"]["pack_id"] == PACK and "ended_at" not in json.dumps(new["metadata"])
        if old["node_id"] == key:
            assert _versions(new) == [{"node_id": key, "score": old["score"]}]
            assert new["metadata"]["folded_duplicates"]["count"] == 1
        # 잘린 나머지는 결과의 id로 읽는다.
        node = _call(env, "ontology_get_node", who=env.principal, node_id=new["node_id"])
        assert node["properties"]["text"] == _body(key).strip()


def test_the_version_with_the_highest_score_is_shown(env):  # noqa: F811
    first, second, third = _save(env, "s1", "zz-far 첫 본문", "zz-close 둘째 본문", "zz-mid 셋째 본문")
    [old] = _as_before(env, **FLAT)
    [new] = _query(env, **FLAT)
    assert old["node_id"] == "s1" and [v["node_id"] for v in _versions(old)] == [second, third, first]
    assert new["node_id"] == second and new["text"].startswith("zz-close 둘째") and _place(new) == _place(old)
    assert [v["node_id"] for v in _versions(new)] == ["s1", third, first]
    assert new["metadata"]["folded_duplicates"]["count"] == 3


def test_a_version_without_a_text_is_passed_over(env):  # noqa: F811
    """점수가 더 높아도 글이 없는 판은 보이지 않는다. 글이 있는 판이 없으면 기록이 남는다."""
    _save(env, "s1")
    _node(env, "s1#text", {"title": "zz-close 빈 판", "source_id": "s1"}, "evidence", "TextUnit")
    [only] = _query(env, **FLAT)
    assert (only["node_id"], [v["node_id"] for v in _versions(only)]) == ("s1", ["s1#text"])
    _node(env, "s1#text-0123456789abcdef", {"text": "zz-far 글", "source_id": "s1"}, "evidence", "TextUnit")
    [new] = _query(env, **FLAT)
    assert new["node_id"] == "s1#text-0123456789abcdef" and new["text"].startswith("zz-far 글")
    assert [v["node_id"] for v in _versions(new)] == ["s1", "s1#text"]


def test_a_version_that_a_source_found_has_a_text(env):  # noqa: F811
    """본문 노드에 글이 없어도 그 노드를 가리키는 원문이 찾아졌으면 결과에 글이 있다."""
    _save(env, "s1")
    _node(env, "s1#text", {"title": "제목", "source_id": "s1"}, "evidence", "TextUnit")
    env.seed_source("row", "zz-close 조각", space="evidence", node_id="s1#text")
    [old], [new] = _as_before(env, **FLAT), _query(env, **FLAT)
    assert (old["node_id"], new["node_id"]) == ("s1", "s1#text") and new["text"].startswith("zz-close 조각")


@pytest.mark.parametrize("space, shown", [("evidence", "s1#text"), ("claim", "s1")])
def test_a_source_that_the_question_leaves_out_is_not_the_text(env, space, shown):  # noqa: F811
    """본문이 원문에만 있고 그 원문의 공간이 질의의 공간이 아니다."""
    _save(env, "s1")
    _node(env, "s1#text", {"title": "제목", "source_id": "s1"}, "evidence", "TextUnit")
    env.seed_source("s1#text", "원문의 글", space=space, vector=False)
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1"))
    [new] = _query(env, spaces=["evidence"], **VECTOR)
    assert new["node_id"] == shown and ("원문의 글" in new["text"]) == (shown == "s1#text")
    assert [r["node_id"] for r in _query(env, **VECTOR)] == ["s1#text"]


@pytest.mark.parametrize("same", [False, True], ids=["another text", "the index text of the record"])
@pytest.mark.parametrize("asked, shown", [(["evidence"], "s1#text"), (["evidence", "claim"], "s1"), (None, "s1")])
def test_a_source_of_the_record_that_the_question_leaves_out_is_not_its_text(env, asked, shown, same):  # noqa: F811
    """#1249: 기록과 id가 같은 원문이 질의의 공간 밖에 있으면 결과는 그 원문을 보이지 않는다. 그때는 본문이 나온다."""
    _save(env, "s1", "본문")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1"))
    own = env.vec.query(query_text="zz-near", n_results=20)[0]["document"] if same else "기록의 원문"
    env.seed_source("s1", own, space="claim", vector=False)
    [old], [new] = _as_before(env, spaces=asked, **VECTOR), _query(env, spaces=asked, **VECTOR)
    assert old["node_id"] == "s1" and new["node_id"] == shown and _place(new) == _place(old)
    assert new["text"].startswith("본문") if shown != "s1" else own in new["text"]


def test_a_record_with_an_empty_text_shows_the_text_of_the_session(env):  # noqa: F811
    _save(env, "s1", "본문", record=_record("s1", text=" "))
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1"))
    assert [r["node_id"] for r in _query(env, **VECTOR)] == ["s1#text"]


def test_records_with_the_same_index_text_show_their_own_texts(env):  # noqa: F811
    """색인 글은 id의 구분자를 지우므로 두 기록의 글이 같을 수 있다. 본문은 다르므로 접지 않는다(#1301)."""
    for key in ("a-1", "a_1"):
        _save(env, key, f"본문 {key}", record={**_record("x"), "node_id": key})
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "a-1", "a_1"))
    new = {r["node_id"]: r for r in _query(env, **VECTOR)}
    assert set(new) == {"a-1#text", "a_1#text"}
    for key in ("a-1", "a_1"):
        shown = new[f"{key}#text"]
        assert shown["text"].startswith(f"본문 {key}") and [v["node_id"] for v in _versions(shown)] == [key]


@pytest.mark.parametrize("rerank, shown", [(True, "s1"), (False, "s1#text")])
def test_the_text_keeps_what_was_folded_into_the_record(env, rerank, shown):  # noqa: F811
    """평면 병합은 처음 찾은 기록의 글만 보이지만, 뒤에 찾은 원문의 글로 접힌 구성원이 있다(#1301)."""
    _save(env, "s1", "본문")
    env.seed_source("s1-chunk", "zz-close 조각", space="evidence", node_id="s1")
    env.seed_source("copy", "zz-close 조각", space="evidence", pack=OTHER)
    found = _query(env, **VECTOR, use_rerank=rerank, pack_ids=[PACK, OTHER])
    folded = {r["node_id"]: r["metadata"].get("folded_duplicates", {}).get("members", []) for r in found}
    assert [m["node_id"] for m in folded[shown]] == ["copy"] and "copy" not in folded


def _own_source(env):  # noqa: F811
    """기록과 id가 같은 원문이 있다."""
    _save(env, "s1", "본문")
    env.seed_source("s1", "기록의 원문", space="evidence", vector=False)


def _found_by_a_source(env):  # noqa: F811
    """다른 id의 원문이 기록을 가리킨다. 결과는 그 원문을 보인다."""
    _save(env, "s1", "본문")
    env.seed_source("s1-chunk", "zz-near 조각", space="evidence", node_id="s1")


def _another_space(env):  # noqa: F811
    """문법에는 없지만 옛 저장소에 있을 수 있는 노드다."""
    _node(env, "s1#text", {"text": "본문", "source_id": "s1"}, "evidence", "TextUnit")
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.graph.upsert_node("LogEntry", "s1", {"title": "zz-near project", "pack_id": PACK}, space_id="resource")
        env.vec.upsert_texts(["s1 zz-near project"],
                             [{"pack_id": PACK, "source": PACK, "node_id": "s1", "space": "resource"}], ["s1"])


CONTROLS = {
    "no text": lambda env: _save(env, "s1"),
    "a record with a text": lambda env: _save(env, "s1", "본문", record=_record("s1", text="기록에 바로 넣은 글")),
    "a record with a source": _own_source,
    "a record found by a source": _found_by_a_source,
    "a text of another pack": lambda env: (
        _save(env, "s1"), _node(env, "s1#text", {"text": "본문", "source_id": "s1"}, "evidence", "TextUnit", pack=OTHER)),
    "a text of another source": lambda env: (
        _save(env, "s1"), _node(env, "s1#text", {"text": "본문", "source_id": "s2"}, "evidence", "TextUnit")),
    "another type": lambda env: (
        _save(env, "s1"), _node(env, "s1#text", {"text": "본문", "source_id": "s1"}, "evidence", "Evidence")),
    "an empty text": lambda env: (
        _save(env, "s1"), _node(env, "s1#text", {"title": "제목", "source_id": "s1"}, "evidence", "TextUnit")),
    "another space": _another_space,
    "another type of record": lambda env: (
        _node(env, "s1", {"title": "zz-near project"}, "evidence", "Evidence"),
        _node(env, "s1#text", {"text": "본문", "source_id": "s1"}, "evidence", "TextUnit")),
}


@pytest.mark.parametrize("make", CONTROLS)
def test_what_stays_as_it_was(env, make):  # noqa: F811
    CONTROLS[make](env)
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1", "s1-chunk"))
    args = {**VECTOR, "pack_ids": [PACK, OTHER]}
    after = _query(env, **args)
    assert [r["node_id"] for r in after] == ["s1"] and after == _as_before(env, **args)


def test_a_text_that_cannot_be_read_changes_nothing(env):  # noqa: F811
    _save(env, "s1", "본문")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "s1"))
    real = env.graph.get_node_by_id_scoped

    def read(node_id, *args, **kw):
        if node_id == "s1#text":
            raise RuntimeError("busy")
        return real(node_id, *args, **kw)

    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", read)
    after = _query(env, **VECTOR)
    assert [r["node_id"] for r in after] == ["s1"] and after == _as_before(env, **VECTOR)


def test_the_edge_that_found_the_record_stays(env):  # noqa: F811
    """그래프로 찾은 기록은 찾은 까닭을 지킨다. 벡터로 찾은 기록은 본문 노드의 엣지로 정한다(#1151)."""
    _node(env, "topic", {"name": "zz-near topic"}, "concept", "Concept")
    _save(env, "s1", "본문")
    _edge(env, "evidence", "s1", "mentions", "concept", "topic")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "topic"))
    [old] = [r for r in _as_before(env, **VECTOR) if r["node_id"] == "s1"]
    [new] = [r for r in _query(env, **VECTOR) if r["node_id"] == "s1#text"]
    assert new["source"] == "graph" and new["graph_context"] == old["graph_context"]
    assert new["graph_context"]["edge_endpoints"] == {"from_id": "s1", "to_id": "topic"}

    def fail(*_args, **_kw):  # 결과 사이의 엣지를 읽지 못해도 찾은 까닭은 남는다.
        raise RuntimeError("busy")

    env.monkeypatch.setattr(env.graph, "edges_among_scoped", fail)
    [new] = [r for r in _query(env, **VECTOR) if r["node_id"] == "s1#text"]
    assert new["graph_context"]["edge_endpoints"] == {"from_id": "s1", "to_id": "topic"}


@pytest.mark.parametrize("end", ["s1", "s1#text"])
def test_the_links_of_the_record_and_of_the_text_are_links_of_the_place(env, end):  # noqa: F811
    """결과 사이의 엣지(#1151)는 기록에 있어도 본문 노드에 있어도 두 결과에 남는다."""
    _node(env, "topic", {"name": "zz-near topic"}, "concept", "Concept")
    _save(env, "s1", "본문")
    _edge(env, "evidence", end, "mentions", "concept", "topic")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "topic", "s1"))
    env.monkeypatch.setattr(env.hybrid, "_graph_expand", lambda *_a, **_kw: [])  # 그래프로는 본문 노드에 이르지 못했다.
    results = {r["node_id"]: r["graph_context"] for r in _query(env, **FLAT)}
    assert set(results) == {"topic", "s1#text"}
    for context in results.values():
        assert context["edge_endpoints"] == {"from_id": end, "to_id": "topic"} and "more_edges" not in context


def test_the_search_in_the_preferred_pack_shows_each_session_once(env):  # noqa: F811
    for key in SESSIONS:
        _save(env, key, _body(key))
    _save(env, "o1", _body("o1"), pack=OTHER)
    args = {"pack_ids": None, "auto_pack": True, "limit": 8}
    for legs in ({}, VECTOR):
        before, after = _as_before(env, **args, **legs), _query(env, **args, **legs)
        ids = [r["node_id"] for r in after]
        assert sorted(ids) == sorted(f"{key}#text" for key in (*SESSIONS, "o1"))
        assert [_place(r) for r in after] == [_place(r) for r in before]


def test_a_text_that_another_result_shows_is_not_repeated(env):  # noqa: F811
    """두 검색의 결과를 합치면 기록과 본문이 접히지 않고 따로 있을 수 있다."""
    _save(env, "s1", "본문")
    _save(env, "s2", "다른 본문")

    def item(key, **more):
        return {"node_id": key, "metadata": {"pack_id": PACK}, "score": 0.5, "source": "vector", **more}

    def shown(*items, limit=10, arrivals=None):
        parts = {key: ResultParts(from_node=True) for key in ("s1", "s2", "s1#text")}
        found = _Found(list(items), [], parts=parts, arrivals=arrivals or {})
        kept = env.hybrid._with_session_texts(
            found, limit, lambda key: env.graph.get_node_by_id_scoped(key, [PACK]), _SourceRows(env.docs), {PACK}, None)
        return [each["node_id"] for each in kept], found

    assert shown(item("s1"), item("s1#text"), item("s2"))[0] == ["s1#text", "s2#text"]
    assert shown(item("s1"), item("x", _folded_members=[item("s1#text")]))[0] == ["x"]
    # 돌려주지 않을 결과는 자리를 막지 않는다.
    assert shown(item("s1"), item("s1#text"), limit=1)[0] == ["s1#text"]
    # 기록에 이른 까닭도 본문으로 옮긴다(#810).
    about, cites = {"relation": "about"}, {"relation": "cites"}
    ids, found = shown(item("s2"), arrivals={"s2": [about], "s2#text": [cites, about]})
    assert ids == ["s2#text"] and found.arrivals["s2#text"] == [about, cites]


def test_a_value_of_the_caller_under_the_name_of_the_fold_stays(env):  # noqa: F811
    record = {"node_id": "s1", "metadata": {"pack_id": PACK}, "score": 1.0}
    record["_folded_versions"] = [{"node_id": "s1#text", "metadata": {"pack_id": PACK, "folded_duplicates": "mine"}}]
    _save(env, "s1", "본문")
    found = _Found([record], [], parts={"s1": ResultParts(from_node=True)})
    read = lambda key: env.graph.get_node_by_id_scoped(key, [PACK])  # noqa: E731
    assert env.hybrid._with_session_texts(found, 5, read, _SourceRows(env.docs), {PACK}, None) == [record]


def test_the_next_page_repeats_and_skips_nothing(env, monkeypatch):  # noqa: F811
    for key in SESSIONS:
        _save(env, key, _body(key))
    whole = env.query("zz-near project", limit=3, **VECTOR)
    monkeypatch.setattr(result_caps, "QUERY_RESPONSE_CHAR_BUDGET", result_caps._wire_length(whole) * 2 // 3)
    ids, offset, pages = [], 0, 0
    while offset is not None:
        page = env.query("zz-near project", limit=3, offset=offset, **VECTOR)
        ids += [r["node_id"] for r in page["results"]]
        offset, pages = page.get("next_offset"), pages + 1
    assert pages > 1 and ids == [r["node_id"] for r in whole["results"]] and len(set(ids)) == 3


def test_mcp_rest_and_the_command_give_the_same_answer(env):  # noqa: F811
    for key in SESSIONS:
        _save(env, key, _body(key))
    answers = [
        env.query("zz-near project")["results"], env.rest("zz-near project")["results"],
        json.loads(env.cli("zz-near project").output)["results"],
    ]
    shown = [[(r["node_id"], r["score"], r["text"][:40], _versions(r)) for r in results] for results in answers]
    assert shown[0] == shown[1] == shown[2]
    assert {row[0] for row in shown[0] if not row[0].startswith("dataset:")} == {f"{key}#text" for key in SESSIONS}


def test_a_forked_session_shows_the_text_of_the_fork(env):  # noqa: F811
    _save(env, "s1", "본문")
    fork = _fork(env, PACK)
    [new] = _query(env, pack_ids=[fork], limit=1, **VECTOR)
    [old] = _as_before(env, pack_ids=[fork], limit=1, **VECTOR)
    assert old["node_id"].startswith("s1~") and new["node_id"] == f"s1#text{old['node_id'][2:]}"
    assert new["text"].startswith("본문") and new["metadata"]["pack_id"] == fork


@pytest.mark.parametrize("args", [FLAT, VECTOR, {}])
def test_identical_sessions_share_one_place(env, args):  # noqa: F811
    """이미 접힌 판과 기록 대신 보인 판 모두 같은 본문이면 한 자리에 든다."""
    for key in ("s1", "s2"):
        _save(env, key, "같은 본문 zz-near", record=_record(key, title="zz-mid") if args == FLAT else None)
    first = _as_before(env, **args)[0]
    [shown] = _query(env, **args)
    assert _place(shown) == _place(first)
    assert shown["text"].startswith("같은 본문")
    fold = shown["metadata"]["folded_duplicates"]
    assert fold["count"] == 3
    assert {v["node_id"] for v in fold["versions"]} == {"s1", "s2"}
    member, = fold["members"]
    assert {member["node_id"], shown["node_id"]} == {"s1#text", "s2#text"}
    assert member["text"].startswith("같은 본문")  # source_id가 다르므로 구성원의 글을 남긴다.


@pytest.mark.parametrize("source", [False, True])
def test_only_records_fold_by_complete_text(env, monkeypatch, source):  # noqa: F811
    """기록만 찾으면 잘린 앞부분이 같은 다른 글은 따로 보인다."""
    for key in SESSIONS:
        body = _body("same") + ("다른 끝" if key == "s3" else "")
        _save(env, key, f"노드의 글 {key}" if source else body)
        if source:
            env.seed_source(f"{key}#text", body, space="evidence", vector=False)
    monkeypatch.setattr(env.vec, "query", _only(env.vec, *SESSIONS))
    results = _query(env, **VECTOR)
    assert len(results) == 2
    assert "s3#text" in {r["node_id"] for r in results}
    same = next(r for r in results if r["node_id"] != "s3#text")
    assert {v["node_id"] for v in _versions(same)} == {"s1", "s2"}
    member, = same["metadata"]["folded_duplicates"]["members"]
    if source:
        assert "text" not in member and "truncation" not in member


def test_forked_session_shares_only_a_readable_place(env):  # noqa: F811
    """읽을 수 있는 사본만 구성원과 판에 남는다."""
    _save(env, "s1", "같은 본문")
    fork = _fork(env, PACK)
    [result] = _query(env, pack_ids=[PACK, fork], **VECTOR)
    member, = result["metadata"]["folded_duplicates"]["members"]
    assert {r["metadata"]["pack_id"] for r in (result, member)} == {PACK, fork}
    assert len(_versions(result)) == 2
    [public] = _query(env, principal=env.reader, pack_ids=None, **VECTOR)
    assert [v["node_id"] for v in _versions(public)] == ["s1"]
    assert fork not in json.dumps(public, ensure_ascii=False)


def _windows(env, items, limit=10, **more):  # noqa: F811
    """두 검색을 합친 창을 손으로 만들어 마지막 접기만 본다."""
    parts = {each["node_id"]: ResultParts(from_node=True) for each in items}
    found = _Found(items, [], parts=parts, **more)
    return env.hybrid._with_session_texts(
        found, limit, lambda key: env.graph.get_node_by_id_scoped(key, [PACK]), _SourceRows(env.docs), {PACK}, None)


def _item(key, body=None, score=0.5, **more):
    bodies = {"_fold_bodies": frozenset({body})} if body else {}
    return {"node_id": key, "metadata": {"pack_id": PACK}, "score": score, "source": "vector", **bodies, **more}


@pytest.mark.parametrize("args", [FLAT, VECTOR, {}])
def test_a_record_that_only_the_preferred_pack_finds_joins_its_text(env, monkeypatch, args):  # noqa: F811
    """팩을 주지 않은 질의(MCP의 기본)는 고른 팩을 한 번 더 찾는다. 그때만 찾아진 기록도 제 본문의 자리에 든다."""
    for key in ("s1", "s2"):
        _save(env, key, "같은 본문 zz-near", record=_record(key, title="zz-mid"))
    texts, everything = _only(env.vec, "s1#text", "s2#text"), env.vec.query
    monkeypatch.setattr(env.vec, "query", lambda **kw: (texts if "$in" in str(kw["where"]) else everything)(**kw))
    whole = _query(env, pack_ids=None, auto_pack=True, **args)
    [shown] = [r for r in whole if r["metadata"]["pack_id"] == PACK]
    assert shown["text"].startswith("같은 본문")
    assert {v["node_id"] for v in _versions(shown)} == {"s1", "s2"}
    assert [m["node_id"] for m in shown["metadata"]["folded_duplicates"]["members"]] in (["s1#text"], ["s2#text"])


@pytest.mark.parametrize("held", ["itself", "member", "version"])
@pytest.mark.parametrize("record_first", [True, False])
def test_a_record_and_its_text_take_the_earlier_place(env, held, record_first):  # noqa: F811
    """기록과 본문이 따로 순위에 들면 앞자리 하나만 쓴다. 자리의 점수와 찾은 까닭은 앞자리의 것이다."""
    _save(env, "s1", "본문")
    edge = {"anchor_id": "a"}
    text = _item("s1#text", "본문", 0.1)
    place = {"itself": text, "member": _item("copy", "본문", 0.1, _folded_members=[text]),
             "version": _item("s1#text-2", "새 본문", 0.1, _folded_versions=[text])}[held]
    record, other = _item("s1", score=0.9 if record_first else 0.05, graph_context=edge), _item("other", "다른 글", 0.07)
    shown = _windows(env, [record, other, place] if record_first else [place, other, record])
    head = place["node_id"]
    assert [each["node_id"] for each in shown] == ([head, "other"])
    assert shown[0]["score"] == (0.9 if record_first else 0.1) and "s1" in [v["node_id"] for v in shown[0]["_folded_versions"]]
    texts = [shown[0], *shown[0]["_folded_members"]]
    assert [t["node_id"] for t in texts if (t.get("_session_record") or {}).get("node_id") == "s1"] == [
        "s1#text" if held != "version" else head]
    # 기록의 엣지는 그 본문의 것이다. 자리를 대표하는 다른 결과는 그 엣지를 얻지 않는다.
    assert [t["node_id"] for t in texts if t.get("graph_context") == edge] == ["s1#text" if held != "version" else head]


def test_a_node_with_the_id_of_the_text_but_another_source_does_not_take_the_record(env):  # noqa: F811
    """호출자는 ``s1#text``를 다른 노드의 id로 쓸 수 있다."""
    _save(env, "s1")
    _node(env, "s1#text", {"text": "남의 본문", "source_id": "s2"}, "evidence", "TextUnit")
    items = [_item("s1#text", "남의 본문"), _item("s1")]
    assert _windows(env, items) == items


def test_only_the_place_of_a_record_folds_again(env):  # noqa: F811
    """첫 접기가 따로 둔 두 결과는 그대로다. 나중에 접히는 자리의 구성원과 판은 모두 옮긴다."""
    _save(env, "s1", "본문")
    plain = [_item("a", "글"), _item("b", "글")]
    home = _item("copy", "본문", _folded_members=[_item("m1", "본문")])
    shown = _windows(env, [*plain, home, _item("s1")])
    assert [each["node_id"] for each in shown] == ["a", "b", "copy"]
    assert [m["node_id"] for m in shown[2]["_folded_members"]] == ["m1", "s1#text"]
    # 기록이 먼저이면 뒤의 자리가 구성원째 들어온다.
    [shown] = _windows(env, [_item("s1"), home])
    assert shown["node_id"] == "s1#text" and [m["node_id"] for m in shown["_folded_members"]] == ["copy", "m1"]
    # 앞으로 옮긴 자리에 다른 기록도 들어온다.
    _save(env, "s2", "본문")
    home = _item("copy", "본문", _folded_members=[_item("s1#text", "본문"), _item("s2#text", "본문")])
    [shown] = _windows(env, [_item("s1"), _item("s2"), home])
    assert [v["node_id"] for v in shown["_folded_versions"]] == ["s1", "s2"]


def test_what_a_joined_record_held_moves_with_it():
    """없어진 뒷자리에 접혀 있던 본문을 다른 기록이 찾으면 합친 자리로 간다. 없어진 자리로 가면 둘 다 사라진다."""
    second = _item("s1", _folded_versions=[_item("s2#text", "다른 글")])
    [shown] = _fold_session_texts([_item("s1#text", "본문"), second, _item("s2")], {"s1": "s1#text", "s2": "s2#text"})
    assert shown["node_id"] == "s1#text"
    assert [v["node_id"] for v in shown["_folded_versions"]] == ["s1", "s2#text", "s2"]


def test_the_link_of_a_record_whose_text_is_a_member_stays(env, monkeypatch):  # noqa: F811
    """구성원이 된 본문의 기록에 있는 엣지도 결과 사이의 엣지다(#1151)."""
    _node(env, "topic", {"name": "zz-near topic"}, "concept", "Concept")
    for key in ("s1", "s2"):
        _save(env, key, "같은 본문")
    monkeypatch.setattr(env.hybrid, "_graph_expand", lambda *_a, **_kw: [])
    for key in ("s1", "s2"):
        _edge(env, "evidence", key, "mentions", "concept", "topic")
    monkeypatch.setattr(env.vec, "query", _only(env.vec, "topic", "s1", "s2"))
    shown = next(r for r in _query(env, **FLAT) if r["node_id"] != "topic")
    member, = shown["metadata"]["folded_duplicates"]["members"]
    ends = {r["node_id"]: r["graph_context"]["edge_endpoints"]["from_id"] for r in (shown, member)}
    assert ends == {"s1#text": "s1", "s2#text": "s2"}


def test_record_of_a_folded_text_keeps_its_arrivals(env):  # noqa: F811
    """이미 구성원인 본문도 기록의 도착 경로와 엣지를 받는다."""
    _save(env, "s1", "본문")
    edge = {"anchor_id": "anchor"}
    record = {"node_id": "s1", "metadata": {"pack_id": PACK}, "graph_context": edge}
    member = {"node_id": "s1#text", "metadata": {"pack_id": PACK}, "_fold_session": (PACK, "s1"), "_fold_bodies": frozenset({"본문"})}
    home = {"node_id": "other", "metadata": {"pack_id": PACK}, "_fold_bodies": member["_fold_bodies"], "_folded_members": [member]}
    found = _Found([home, record], [], parts={"s1": ResultParts(from_node=True)}, arrivals={"s1": [edge]})
    [shown] = env.hybrid._with_session_texts(
        found, 2, lambda key: env.graph.get_node_by_id_scoped(key, [PACK]), _SourceRows(env.docs), {PACK}, None)
    assert shown["_folded_members"][0]["graph_context"] == edge
    assert found.arrivals["s1#text"] == [edge]


def _edge_of(key):
    return {"anchor_id": "z", "relation_type": "found", "edge_endpoints": {"from_id": key, "to_id": "z"}}


def _answer(items, limit=10, scores=None):
    """손으로 만든 창의 답. ``s1``과 ``vrev:s1``은 PACK에 있는 기록이고 본문과 뒤의 판이 있다."""
    nodes = {"plain": {"node_type": "TextUnit", "text": "다른 글"}}
    for key in ("s1", "vrev:s1"):
        nodes[key] = {"node_type": "LogEntry", "title": f"제목 {key}"}
        for text in (f"{key}#text", f"{key}#text-0123456789abcdef"):
            nodes[text] = {"node_type": "TextUnit", "source_id": key, "text": f"글 {text}"}
    for key, node in nodes.items():
        node |= {"node_id": key, "space": "evidence", "pack_id": PACK}
    graph = SimpleNamespace(available=True, edges_among_scoped=lambda *_a: [])
    held = [each for item in items for each in query_module._held(item)]
    # 다른 팩의 원문은 같은 node_id를 가리킬 수 있다.
    foreign = {each["node_id"] for each in held if each["metadata"]["pack_id"] == OTHER}
    parts = {key: ResultParts(bodies=[("다른 팩의 글", None)]) if key in foreign else ResultParts(from_node=True)
             for key in {*nodes, *(each["node_id"] for each in held)}}
    arrivals = {each["node_id"]: [{"relation": each["node_id"]}] for each in held}
    return HybridQuery(None, graph, reference_warning=False)._shown(
        _Found(items, [], parts=parts, arrivals=arrivals), question="물음", pack_ids=[PACK, OTHER], spaces=None, limit=limit,
        version=None, canonical_ids=True, source_rows=_SourceRows(None), proof_packs={PACK, OTHER}, read_shown=nodes.get,
        model=SimpleNamespace(scores=lambda _q, texts: scores[:len(texts)]) if scores else None).results


def _shown_of(results):
    """답에 나온 id, 결과마다의 엣지, 도착 경로."""
    each = [one for result in results for one in (result, *result.folded_members)]
    versions = [v["node_id"] for one in each for v in one.metadata.get("folded_duplicates", {}).get("versions", [])]
    return (
        sorted([one.node_id for one in each] + versions),
        sorted(one.graph_context["edge_endpoints"]["from_id"] for one in each if one.graph_context),
        {a["relation"] for one in each for a in one.arrivals or ()},
    )


WINDOWS = {
    "its text": (1, lambda: [_item("s1", graph_context=_edge_of("s1")), _item("s1#text")]),
    "a source of another pack": (2, lambda: [_item("s1"), {**_item("s1#text"), "metadata": {"pack_id": OTHER}}]),
    "a version": (1, lambda: [
        _item("s1#text-0123456789abcdef", _folded_versions=[_item("s1#text")]), _item("s1", graph_context=_edge_of("s1"))]),
    "a member": (1, lambda: [
        _item("s1", graph_context=_edge_of("s1")),
        _item("copy", _folded_members=[_item("s1#text")], graph_context=_edge_of("copy"))]),
    "the prefix of a revision": (1, lambda: [_item("vrev:s1"), _item("vrev:s1#text")]),
}


@pytest.mark.parametrize("name", WINDOWS)
def test_joining_lowers_only_the_number_of_places(monkeypatch, name):
    """합치기 앞뒤에서 답에 나오는 결과, 엣지, 도착 경로가 같다. 다른 팩의 원문은 기록과 한 자리에 들지 않는다."""
    places, items = WINDOWS[name]
    joined = _answer(items())
    monkeypatch.setattr(query_module, "_fold_session_texts", lambda items, _texts: items)
    apart = _answer(items())
    assert (len(joined), len(apart)) == (places, 2)
    assert _shown_of(joined) == _shown_of(apart)
    if name == "a member":  # 엣지는 제 결과에 남는다.
        [member] = joined[0].folded_members
        assert [r.graph_context["edge_endpoints"]["from_id"] for r in (joined[0], member)] == ["copy", "s1"]


def test_a_record_alone_with_the_prefix_of_a_revision_shows_its_text():
    """판본이 아닌 행도 그런 id를 쓸 수 있다. 결과 사이의 엣지를 찾다가 멈추지 않는다."""
    assert [r.node_id for r in _answer([_item("vrev:s1")])] == ["vrev:s1#text"]


def test_the_model_leaves_no_title_when_the_text_falls_out_of_the_answer():
    """호출자가 쓴 값이 있는 본문의 자리는 기록을 받지 않는다. 모델이 그 본문을 답 밖으로 보내면 기록이 본문을 보인다."""
    text = _item("s1#text")
    text["metadata"]["folded_duplicates"] = "mine"
    items = [_item("plain", score=0.9), text, _item("s1", score=0.1)]
    shown = _answer(items, 2, [1.0, 0.0, 2.0])
    assert sorted(r.node_id for r in shown) == ["plain", "s1#text"]
    assert "글 s1#text" in next(r for r in shown if r.node_id == "s1#text").text
