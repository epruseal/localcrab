"""#1068: a read response shows text for a reader and no id of an owner.

The stores and the tools are real. ``dispatch_tool`` answers another user who
reads a public pack.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology import query as query_mod
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.impact import ImpactEngine
from opencrab.ontology.result_text import ResultParts, is_node_document, show
from opencrab.pack.fork import fork_pack
from opencrab.pack.fork_remap import REMAP_SEP
from opencrab.pack.normalize import transform_chunk_meta, with_chunk_space
from opencrab.pack.ownership import set_visibility
from opencrab.pack.source_writer import write_source
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT as LIMIT
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

LEVER = {
    "name": "신고 기한 연장", "label": "신고 기한 연장",
    "description": "zz-near 신고 기한 연장 요청서를 내면 기한을 늘린다.",
    "days": 14, "stage": {"first": "접수"}, "degree": 0,
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    set_visibility(e.sql, e.principal, PACK, "public-read")
    e.reader = Principal(user_id=create_user(e.sql, "reader"), is_local=False, disabled=False)
    e.builder = OntologyBuilder(e.graph, e.docs, e.sql, e.vec)
    yield e
    e.close()


def _node(e: SearchEnv, node_id: str, props: dict[str, Any], space: str = "lever", node_type: str = "Lever",
          pack: str = PACK) -> None:
    with principal_scope(e.principal):
        got = e.builder.add_node(space, node_type, node_id, dict(props), pack_id=pack)
    assert got["stores"]["vector"] == "ok", got


def _edge(e: SearchEnv, *edge: str) -> None:
    with principal_scope(e.principal):
        e.builder.add_edge(*edge, {"note": "edge note", "owner_id": e.user_id}, pack_id=PACK)


def _source(e: SearchEnv, source_id: str, text: str, node_id: str) -> None:
    """A source with the owner id that ``write_source`` stamps on its metadata."""
    meta = {"pack_id": PACK, "space": "evidence", "node_id": node_id, "user_id": e.user_id}
    with shared_write_unit(e.sql):
        e.shared.validate_pack_writes({PACK: e.shared.pack_incarnation(PACK)})
        e.shared._uow.requested_pack = PACK
        e.docs.upsert_source(source_id, text, dict(meta))
        e.vec.upsert_texts([text], [dict(meta)], [source_id])


def _call(e: SearchEnv, tool: str, who: Principal | None = None, **args: Any) -> dict[str, Any]:
    from opencrab.mcp import tools

    context = {**e.context(), "builder": e.builder, "impact": ImpactEngine(e.graph)}
    e.monkeypatch.setattr(tools, "_get_context", lambda: context)
    with principal_scope(who or e.reader):
        return tools.dispatch_tool(tool, args)


def _ask(e: SearchEnv, question: str = "zz-near 신고 기한", **args: Any) -> dict[str, Any]:
    out = e.query(question, principal=e.reader, **args)
    assert "error" not in out, out
    return out


def _result(response: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(r for r in response["results"] if r["node_id"] == node_id)


LEGS = {
    "vector": {"use_bm25": False, "use_fts": False},
    "bm25": {"use_bm25": True, "use_fts": False},
    "all": {},
    "flat": {"use_rerank": False},
}


@pytest.mark.parametrize("legs", LEGS)
def test_a_node_result_shows_its_content_once_and_no_index_words(env, legs, monkeypatch):
    if legs == "bm25":
        monkeypatch.setattr(env.vec, "query", lambda **_kw: [])
    _node(env, "lever:deadline_ext-01", LEVER)
    text = _result(_ask(env, **LEGS[legs]), "lever:deadline_ext-01")["text"]
    assert text.split("\n") == [
        "신고 기한 연장", LEVER["description"], "days: 14", 'stage: {"first": "접수"}',
    ]


def test_a_graph_result_shows_body_text_and_keeps_the_rest_in_metadata(env):
    _node(env, "ev:1", {"text": "zz-near anchor words"}, "evidence", "TextUnit")
    _node(env, "concept:far", {"name": "이웃 개념", "summary": "멀리 있는 요약", "weight": 3}, "concept", "Concept")
    _edge(env, "evidence", "ev:1", "mentions", "concept", "concept:far")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "ev:1"))
    got = _result(_ask(env, "zz-near anchor"), "concept:far")
    assert got["source"] == "graph"
    assert got["text"] == "이웃 개념\n멀리 있는 요약"
    assert got["metadata"]["weight"] == 3 and "owner_id" not in got["metadata"]
    assert got["graph_context"]["relation_type"] == "mentions"


def _only(vec: Any, *ids: str):
    real = vec.query

    def query(**kwargs: Any) -> list[dict[str, Any]]:
        return [hit for hit in real(**kwargs) if hit["id"] in ids]

    return query


@pytest.mark.parametrize("rerank", [True, False])
def test_the_shown_text_changes_no_order_score_or_fold(env, monkeypatch, rerank):
    _node(env, "lever:a", LEVER)
    _node(env, "lever:b", {**LEVER, "name": "다른 이름", "description": "zz-close 신고 기한"})
    _node(env, "concept:c", {"name": "신고"}, "concept", "Concept")
    _edge(env, "lever", "lever:a", "affects", "concept", "concept:c")
    for i in range(3):
        env.seed_source(f"src:{i}", "zz-mid 신고 기한 원문", node_id=f"ev:{i}")
    env.seed_source("src:with-node", "zz-close 신고 기한 원문과 노드", node_id="lever:a")

    def ranking() -> list[Any]:
        return [
            (r["node_id"], r["score"], r["raw_score"], r["source"],
             [m["node_id"] for m in r["metadata"].get("folded_duplicates", {}).get("members", [])])
            for r in _ask(env, use_rerank=rerank)["results"]
        ]

    shown = ranking()
    assert any(folded for *_, folded in shown)
    # Without the parts, the response carries the text that the ranking used.
    monkeypatch.setattr(query_mod, "_collect_parts", lambda *_a, **_kw: {})
    assert ranking() == shown


@pytest.mark.parametrize("length", [200, LIMIT * 3])
def test_a_source_only_result_is_as_before(env, monkeypatch, length):
    env.seed_source("src:only", ("zz-near 신고 기한 " + "원문 " * length)[:length], node_id="ev:none")
    shown = _ask(env)
    monkeypatch.setattr(query_mod, "_collect_parts", lambda *_a, **_kw: {})
    before = _ask(env)
    if length > LIMIT:
        assert _result(shown, "ev:none")["truncation"]["full_text_tool"] == "ontology_get_source_range"
    assert shown["results"] == before["results"]


def test_a_source_and_its_node_keep_the_source_first_and_add_only_new_text(env):
    body = "zz-near 신고 기한의 원문이다. " + "같은 본문 " * 20
    body = body.strip()
    _node(env, "ev:both", {"text": body, "name": "제목", "page": 7}, "evidence", "TextUnit")
    env.seed_source("src:both", body, node_id="ev:both", space="evidence")
    got = _result(_ask(env), "ev:both")
    assert got["text"] == f"{body}\n제목\npage: 7"
    # Nothing is cut, so nothing tells the reader to look elsewhere.
    assert "truncation" not in got


def test_without_reranking_the_first_leg_alone_makes_the_text(env):
    _node(env, "ev:flat", {"text": "zz-far 신고 기한 노드의 글", "page": 7}, "evidence", "TextUnit")
    env.seed_source("src:flat", "zz-near 신고 기한 원문의 글", node_id="ev:flat", space="evidence")
    assert _result(_ask(env, use_rerank=False), "ev:flat")["text"] == "zz-near 신고 기한 원문의 글"


def test_a_source_and_a_long_node_name_the_node_tool(env):
    note = "zz-near 신고 기한 " + "길다 " * LIMIT
    _node(env, "ev:part", {"name": "제목", "description": note.strip()}, "evidence", "TextUnit")
    env.seed_source("src:part", "zz-near 신고 기한의 짧은 원문", node_id="ev:part", space="evidence")
    got = _result(_ask(env), "ev:part")
    assert got["text"].startswith("zz-near 신고 기한의 짧은 원문\n제목\n")
    assert got["truncation"]["full_text_tool"] == "ontology_get_node"
    assert "source_locator" not in got["truncation"]


@pytest.mark.parametrize("length", [LIMIT - 1, LIMIT, LIMIT + 1])
def test_a_source_at_the_limit_is_shown_whole(env, length):
    body = ("zz-near 신고 기한 " + "긴" * LIMIT)[:length]
    _node(env, "ev:edge", {"name": "제목"}, "evidence", "TextUnit")
    env.seed_source("src:edge", body, node_id="ev:edge", space="evidence")
    got = _result(_ask(env), "ev:edge")
    assert got["text"] == (body + "\n제목")[:LIMIT] if length < LIMIT else got["text"] == body[:LIMIT]
    tool = {LIMIT - 1: "ontology_get_node", LIMIT: None, LIMIT + 1: "ontology_get_source_range"}[length]
    assert got.get("truncation", {}).get("full_text_tool") == tool


def test_a_source_with_nothing_to_add_keeps_its_locator(env):
    body = "zz-near 신고 기한의 원문이다. " + "긴 본문 " * LIMIT
    body = body.strip()
    _node(env, "ev:long", {"text": body, "name": "제목"}, "evidence", "TextUnit")
    env.seed_source("src:long", body, node_id="ev:long", space="evidence")
    got = _result(_ask(env), "ev:long")
    assert got["text"] == body[:LIMIT]
    cut = got["truncation"]
    assert cut["full_text_tool"] == "ontology_get_source_range"
    assert cut["fields"] == [{"path": ["text"], "original_chars": len(body)}]
    part = _call(env, "ontology_get_source_range", source_locator=cut["source_locator"], offset_bytes=0,
                 length_bytes=len(body.encode()))
    assert part["text"] == body


@pytest.mark.parametrize("args", [{}, {"spaces": ["resource"]}], ids=str)
def test_a_chunk_with_the_keys_of_a_node_vector_keeps_its_locator(env, args):
    """The row looks like the vector of a node. Its source row proves the text when the question asks for its space (#1249)."""
    body = ("zz-near 신고 기한의 원문이다. " + "긴 본문 " * LIMIT).strip()
    meta = {"pack_id": PACK, "source": PACK, "space": "resource", "node_id": "chunk"}
    assert is_node_document("chunk", meta)
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.docs.upsert_source("chunk", body, dict(meta))
        env.vec.upsert_texts([body], [dict(meta)], ["chunk"])
    got = _result(_ask(env, use_bm25=False, use_fts=False, **args), "chunk")
    assert got["text"] == body[:LIMIT] and got["truncation"]["full_text_tool"] == "ontology_get_source_range"


@pytest.mark.parametrize("canonical", [True, False])
def test_a_cut_node_result_names_the_tool_that_returns_the_rest(env, canonical):
    description = "zz-near 신고 기한 " + "길다 " * LIMIT
    _node(env, "lever:long", {"name": "긴 노드", "description": description})
    got = _result(_ask(env, include_canonical_ids=canonical), "lever:long")
    assert len(got["text"]) == LIMIT
    assert got["truncation"]["full_text_tool"] == "ontology_get_node"
    assert "full_text_unavailable" not in got["truncation"]
    node = _call(env, got["truncation"]["full_text_tool"], node_id="lever:long")
    assert node["properties"]["description"] == description


def _fail(*_args: Any, **_kw: Any) -> Any:
    raise RuntimeError("the store does not answer")


@pytest.mark.parametrize("read", [lambda *_a: None, _fail, lambda *_a: {"property_decode_error": True}])
def test_a_vector_without_a_readable_node_shows_no_index_text(env, read):
    _node(env, "lever:gone", {"name": "남은 벡터", "description": "zz-near 신고"})
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", read)
    got = _result(_ask(env, include_canonical_ids=False, **LEGS["vector"]), "lever:gone")
    assert got["text"] == ""
    assert got["truncation"] == {"limit_chars": LIMIT, "fields": [], "full_text_unavailable": True}
    assert env.user_id not in json.dumps(got, ensure_ascii=False)


def test_a_cut_node_that_only_the_keyword_index_has_names_no_tool(env):
    _node(env, "lever:gone", {"name": "남은 색인", "description": "zz-near 신고 기한 " + "길다 " * LIMIT})
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", lambda *_a: None)
    env.monkeypatch.setattr(env.vec, "query", lambda **_kw: [])
    got = _result(_ask(env), "lever:gone")
    assert len(got["text"]) == LIMIT
    assert got["truncation"]["full_text_unavailable"] is True and "full_text_tool" not in got["truncation"]


def test_a_forked_node_shows_its_own_content(env):
    _node(env, "lever:a", LEVER)
    first = _fork(env, PACK)
    second = _fork(env, first)
    for pack in (first, second):
        got = env.query("zz-near 신고 기한", pack_ids=[pack], **LEGS["vector"])["results"]
        shown = next(r for r in got if r["node_id"].startswith("lever:a"))
        # The vector holds the text of the first pack with the first id in it.
        assert env.vec.get_by_id(shown["node_id"])["document"].startswith("lever:a Lever")
        assert shown["node_id"] != "lever:a"
        assert shown["text"].split("\n")[:2] == [LEVER["name"], LEVER["description"]]
        assert env.user_id not in json.dumps(got, ensure_ascii=False)


def test_a_pack_chunk_with_the_keys_of_a_node_stays_as_stored(env):
    body = "zz-near 신고 기한 청크"
    row = {"id": "chunk-1", "document_id": "", "metadata": {"node_id": "chunk-1"}}
    meta = with_chunk_space(transform_chunk_meta(PACK, row), "evidence")
    assert set(meta) == {"pack_id", "source", "node_id", "space"}
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.docs.upsert_source("chunk-1", body, dict(meta))
        env.vec.upsert_texts([body], [dict(meta)], ["chunk-1"])
    got = _result(_ask(env, **LEGS["vector"]), "chunk-1")
    assert got["text"] == body and "truncation" not in got


def _fork(e: SearchEnv, pack: str) -> str:
    with principal_scope(e.principal):
        got = fork_pack(e.sql, e.graph, e.docs, e.vec, None, e.builder, principal=e.principal, src_pack_id=pack)
    assert got["status"] == "ok", got
    return got["pack_id"]


@pytest.mark.parametrize("proof", ["read", "unread"])
def test_a_source_that_starts_with_its_own_id_stays_as_stored(env, proof):
    body = "src own zz-near 신고 기한 원문"
    with principal_scope(env.principal):
        write_source(env.sql, env.hybrid, env.docs, env.vec, graph=env.graph, text=body, source_id="src-own",
                     metadata={"node_id": "src-own", "title": "제목"}, pack_id=PACK)
    if proof == "unread":
        env.monkeypatch.setattr(env.docs, "get_source_scoped_exact", _fail)
    got = _result(_ask(env, **LEGS["vector"]), "src-own")
    assert got["text"] == body and "truncation" not in got


@pytest.mark.parametrize("use_rerank", [True, False])
@pytest.mark.parametrize("vector", [True, False])
def test_every_text_of_a_result_comes_from_the_stored_parts(env, vector, use_rerank):
    """The merge joins the texts of the hits for the ranking, and no mark tells about it (#1381).

    So a leg whose hits give no stored part must not have a text. Its result would show the joined text.
    Without the vector leg, each of the other legs is the only one that finds its result.
    """
    made: set[str] = set()

    def record(*args: Any, **kw: Any):
        got = show(*args, **kw)
        if not kw.get("ranking"):
            made.add(got.text)
        return got

    env.monkeypatch.setattr(query_mod._result_text, "show", record)
    _node(env, "lever:a", LEVER)
    _node(env, "concept:c", {"name": "이웃", "summary": "다른 말"}, "concept", "Concept")
    _edge(env, "lever", "lever:a", "affects", "concept", "concept:c")
    _source(env, "src:0", "zz-near 신고 기한 원문", "ev:0")
    if not vector:
        env.monkeypatch.setattr(env.vec, "query", lambda **_kw: [])
    legs = LEGS["vector"] if vector else {}
    shown = {r["node_id"]: r["text"] for r in _ask(env, use_rerank=use_rerank, **legs)["results"]}
    assert shown.keys() >= {"lever:a", "concept:c", "ev:0"} and all(shown.values())
    assert set(shown.values()) <= made


def test_no_read_response_carries_the_id_of_another_user(env):
    _node(env, "lever:a", LEVER)
    _node(env, "concept:c", {"name": "신고", "summary": "기한"}, "concept", "Concept")
    _edge(env, "lever", "lever:a", "affects", "concept", "concept:c")
    for i in range(2):
        _source(env, f"src:{i}", "zz-near 신고 기한 원문", f"ev:{i}")
    # The stores hold the id in every place that a response reads.
    assert env.graph.get_node_by_id_scoped("lever:a", [PACK])["owner_id"] == env.user_id
    assert env.graph.export_edges_scoped([PACK], limit=5)[0]["rel_props"]["owner_id"] == env.user_id
    assert env.docs.get_source("src:0")["metadata"]["user_id"] == env.user_id

    answers = {name: _ask(env, **legs) for name, legs in LEGS.items()}
    assert any(r["metadata"].get("folded_duplicates") for r in answers["all"]["results"])
    answers |= {
        "get_node": _call(env, "ontology_get_node", node_id="lever:a"),
        "list_nodes": _call(env, "ontology_list_nodes", pack_id=PACK),
        "sorted_nodes": _call(env, "ontology_list_nodes", pack_id=PACK, order_by="name"),
        "list_edges": _call(env, "ontology_list_edges", pack_id=PACK),
        "impact": _call(env, "ontology_impact", node_id="lever:a"),
        "simulate": _call(env, "ontology_lever_simulate", lever_id="lever:a", direction="raises", magnitude=0.5),
        "packs": _call(env, "content_pack_list"),
        "rest": env.rest("zz-near 신고 기한", principal=env.reader),
        "rest_fallback": env.rest("신고", principal=env.reader, pack_ids=[OTHER]),
        **_rest_reads(env),
    }
    assert answers["get_node"]["found"] and answers["list_nodes"]["nodes"] and answers["list_edges"]["edges"]
    assert answers["impact"]["affected_nodes"] and answers["rest_fallback"]["keyword_fallback"]
    assert answers["rest_nodes"]["nodes"] and answers["rest_impact"]["affected_nodes"]
    for name, answer in answers.items():
        assert "error" not in answer, (name, answer)
        assert env.user_id not in json.dumps(answer, ensure_ascii=False, default=str), name


def _rest_reads(e: SearchEnv) -> dict[str, Any]:
    """The other REST reads. ``SearchEnv.rest`` has put the stores of ``e`` in the app."""
    import apps.api.main as api

    ctx = api._build_context()
    auth = api.AuthContext(user_id=e.reader.user_id, tier="free", principal=e.reader)
    try:
        return {"rest_nodes": api.list_nodes(auth, ctx), "rest_edges": api.list_edges(auth, ctx),
                "rest_impact": api.analyse_impact(api.ImpactRequest(node_id="lever:a"), auth, ctx)}
    finally:
        ctx.records.close()


def test_get_node_carries_the_properties_once(env):
    _node(env, "lever:a", LEVER)
    got = _call(env, "ontology_get_node", node_id="lever:a")
    assert set(got) == {"found", "node_id", "node_type", "space", "properties"}
    assert got["properties"]["description"] == LEVER["description"]


def test_a_query_that_names_no_pack_gets_the_size_of_the_scope(env):
    _node(env, "lever:a", LEVER)
    # The reader has a default pack too.
    whole = {"pack_ids": None, "pack_count": 2, "scope": "all_readable",
             "auto_pack": False, "include_unpackaged": False}
    assert _ask(env, pack_ids=None, auto_pack=False)["pack_filter"] == whole
    assert _ask(env, pack_ids=[], auto_pack=False)["pack_filter"] == whole
    missed = _ask(env, pack_ids=None, auto_pack=True, spaces=["policy"])["pack_filter"]
    assert missed["pack_ids"] is None and missed["pack_count"] == 2 and "preferred_pack" not in missed

    named = {"pack_ids": [PACK], "auto_pack": False, "include_unpackaged": False}
    assert _ask(env, pack_ids=[PACK])["pack_filter"] == named
    family = _ask(env, pack_ids=None, pack_family=PACK)["pack_filter"]
    assert family == {**named, "pack_family": PACK}
    chosen = _ask(env, "신고 기한 연장", pack_ids=None)
    assert chosen["pack_filter"] == {**whole, "auto_pack": True, "preferred_pack": PACK}
    # A named pack out of the scope searches nothing. That is not the whole scope.
    assert _ask(env, pack_ids=[OTHER])["pack_filter"]["pack_ids"] == []
    listed = env.rest("신고", principal=env.reader, pack_ids=None, auto_pack=False)["pack_filter"]["pack_ids"]
    assert PACK in listed and len(listed) == 2


# -- the text itself ---------------------------------------------------------

def _show(props: dict[str, Any] | None, *bodies: tuple[str, dict | None], metadata: dict | None = None,
          node: dict | None = None, limit: int = 100, node_id: str = "n:1"):
    return show(node_id, ResultParts(list(bodies), True, props), metadata or {}, lambda: node, limit)


def test_short_values_stay_and_long_repeats_go():
    long = "가나다라마바사아자차" * 6
    got = _show({"name": "3", "text": long, "content": long, "summary": long[5:50], "risk": "가"})
    assert got.text == f"3\n{long}\n가"
    assert _show({"text": "3", "page": 3, "kind": "3", "note": long, "again": long}).text == (
        f"3\npage: 3\nkind: 3\nnote: {long}")
    # The pack loader names a node without a name after its id. A fork keeps that name.
    assert _show({"name": "n:1", "title": "n:1", "text": "글"}).text == "글"
    assert _show({"name": "n", "text": "글"}, node_id=f"n{REMAP_SEP}0a1b2c3d").text == "글"
    # A longer body takes the place of its own beginning.
    assert _show({"description": long, "text": long + " 뒤"}).text == long + " 뒤"


def test_a_value_that_is_false_or_zero_is_shown_with_its_name():
    got = _show({"name": "위험 평가", "risk": False, "applicability": 0, "limitations": ["가"], "law": None, "source": ""})
    assert got.text == '위험 평가\nrisk: false\napplicability: 0\nlimitations: ["가"]'


def test_a_source_is_not_repeated_for_a_space_at_its_end():
    one = {"source_id": "1"}
    got = _show({"text": "신고 기한"}, ("신고 기한\n", one))
    assert (got.text, got.proof) == ("신고 기한\n", one)


def test_a_property_is_left_out_only_when_metadata_has_the_same_value():
    got = _show({"text": "글", "stage": "new", "kind": "k"}, metadata={"stage": "old", "kind": "k"})
    assert got.text == "글\nstage: new"


def test_structure_alone_falls_back_to_every_property():
    assert _show({"id": "x", "pack_id": "p", "kind": "k"}, metadata={"kind": "k"}).text == "kind: k"
    assert _show({"id": "x", "name": "n", "kind": "k"}, metadata={"kind": "k"}).text == "n"


def test_an_unreadable_node_gives_no_index_text():
    gone = _show(None)
    assert (gone.text, gone.incomplete, gone.node_has_rest) == ("", True, False)
    one = {"source_id": "1"}
    beside = _show(None, ("본문", one))
    assert (beside.text, beside.proof, beside.incomplete) == ("본문", one, False)
    found = _show(None, node={"text": "글"})
    assert (found.text, found.incomplete) == ("글", False)


def test_only_a_node_that_the_graph_has_is_named_for_the_rest():
    long = {"text": "가" * 60, "summary": "나" * 60}
    assert _show(long, node=long).node_has_rest is True
    assert _show(None, node=long).node_has_rest is True
    # The keyword index still has a node that the graph lost.
    assert _show(long).node_has_rest is False
    assert _show({"text": "짧다"}, node=long).node_has_rest is False
    # The index is older than the node. The tool gives what is stored now.
    assert _show(long, node={**long, "summary": "다" * 60}).node_has_rest is True


def test_two_bodies_or_two_proofs_give_no_proof():
    one, two = {"source_id": "1"}, {"source_id": "2"}
    assert _show({}, ("본문", one), ("본문", one)).proof == one
    assert _show({}, ("본문", None), ("본문", one)).proof == one
    assert _show({}, ("본문", one), ("본문", two)).proof is None
    both = _show({}, ("본문", one), ("다른 글", two))
    assert both.proof is None and both.text == "본문\n다른 글"
    # A version stores a body and its chunks. The text is the body, so its proof stays.
    for bodies in ((("본문", one), ("본문 전체", two)), (("본문 전체", two), ("본문", one))):
        got = _show({}, *bodies)
        assert (got.text, got.proof) == ("본문 전체", two)
    # Source text over the limit cannot be read from the node.
    node = {"name": "n"}
    full = _show(node, ("가" * 60, one), ("나" * 60, two), node=node)
    assert full.node_has_rest is False and full.text == "가" * 60 + "\n" + "나" * 60


NODE_META = {"pack_id": "p", "source": "p", "node_id": "a", "space": "lever"}


@pytest.mark.parametrize(("row", "meta", "want"), [
    ("a", NODE_META, True),
    ("a", {k: v for k, v in NODE_META.items() if k != "space"}, True),
    ("src:1", NODE_META, False),
    (None, {"source": "p", "node_id": None}, False),
    ("a", {k: v for k, v in NODE_META.items() if k != "node_id"}, False),
    ("a", {k: v for k, v in NODE_META.items() if k != "source"}, False),
    ("a", {**NODE_META, "source_id": "a"}, False),
    ("a", {**NODE_META, "document_id": "d"}, False),
])
def test_only_the_row_of_a_node_is_a_node_document(row, meta, want):
    assert is_node_document(row, meta) is want
