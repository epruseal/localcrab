"""쓰기 도구는 틀린 모양의 항목을 바꾸거나 일부만 저장하지 않는다(#1166, #1158).

틀린 항목은 쓰지 않고 자리와 까닭을 답한다. 나머지 항목은 저장한다. 다시 보내도 같은 답이 나오는 거부는
``retryable: false``다. 실제 저장소와 공개 입구(``dispatch_tool``)를 쓴다.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from unittest import mock

import pytest

from opencrab.common.graph_identity import GraphReadCapabilityUnavailable, NodeIdentityConflict
from opencrab.grammar.validator import GrammarValidationError
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import write_gate
from opencrab.pack.ownership import create_pack
from tests._version_env import PACK
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment

MODES = ["five", "single", pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))]
SECRET = "비밀값"
LONE = f"{SECRET}\ud800"
OTHER = "other-1166"
RESERVED = "the graph writes it, so put your value under another name"


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    deployment = Deployment(tmp_path / "store", monkeypatch, request.param)
    yield deployment
    deployment.close()


@pytest.fixture
def one(tmp_path, monkeypatch):
    deployment = Deployment(tmp_path / "store", monkeypatch, "single")
    yield deployment
    deployment.close()


def topic(node_id, **extra):
    return {"space": "concept", "node_type": "Topic", "node_id": node_id, "properties": {"name": node_id}, **extra}


def link(from_id, to_id, **extra):
    return {"from_space": "concept", "from_id": from_id, "relation": "related_to", "to_space": "concept", "to_id": to_id,
            **extra}


def without(item, *keys):
    return {key: value for key, value in item.items() if key not in keys}


def ingest(dep, **arguments):
    return dep.mcp("pack_ingest", pack_id=PACK, **arguments)


def stored(dep, node_id):
    rows = dep.graph.get_nodes_by_id(node_id)
    return rows[0] if rows else None


def edges(dep):
    rows = dep.graph.export_edges_scoped([PACK], 100)
    return {(row["source_props"]["id"], row["target_props"]["id"]): row["rel_props"] for row in rows}


def final(answer, *codes):
    assert (answer["status"], answer["retryable"], answer["reject_codes"]) == ("partial", False, sorted(codes)), answer


BAD_NODES = {
    "outside": (topic("bad", name=SECRET, description=SECRET), "unknown key(s) ['name', 'description']; put attributes"),
    "null-id": (topic(None), "'node_id' is required"),
    "empty-id": (topic(""), "'node_id' is required"),
    "no-id": (without(topic("bad"), "node_id"), "'node_id' is required"),
    "number-id": (topic(41), "'node_id' must be a string"),
    "lone-id": (topic(LONE), "'node_id' must not contain a lone surrogate"),
    "no-space": (without(topic("bad"), "space"), "'space' is required"),
    "list": (topic("bad", properties=[SECRET]), "'properties' must be an object"),
    "nan": (topic("bad", properties={"size": math.nan}), "property 'size': graph properties must contain finite JSON"),
    "deep-nan": (topic("bad", properties={"a": {"b": [math.inf]}}), "property 'a': graph properties must contain finite"),
    "lone-value": (topic("bad", properties={"note": LONE}), "property 'note': graph properties must not contain lone"),
    "lone-key": (topic("bad", properties={"k\ud800": 1}), "object keys must not contain lone surrogate"),
}
BAD_EDGES = {
    "outside": (link("a", "b", weight=SECRET), "unknown key(s) ['weight']; put attributes inside 'properties'"),
    "null-end": (link(None, "b"), "'from_id' is required"),
    "no-relation": (without(link("a", "b"), "relation"), "'relation' is required"),
    "number-end": (link("a", 7), "'to_id' must be a string"),
    "lone-end": (link("a", LONE), "'to_id' must not contain a lone surrogate"),
    "list": (link("a", "b", properties=[SECRET]), "'properties' must be an object"),
    "nan": (link("a", "b", properties={"w": math.nan}), "property 'w': graph properties must contain finite"),
}


@pytest.mark.parametrize("name", BAD_NODES)
def test_a_wrong_node_is_named_and_the_rest_is_stored(one, name):
    bad, text = BAD_NODES[name]
    answer = ingest(one, nodes=[topic("a"), bad, topic("b")], edges=[link("a", "b")], text="글", source_id="s-1166")
    final(answer, "invalid_item")
    [error] = answer["node_errors"]
    assert error.startswith("nodes[1]: ") and text in error and SECRET not in error
    assert (answer["added_nodes"], answer["added_edges"], answer["text_ingested"]) == (3, 1, True)
    assert all(stored(one, node_id) for node_id in ("a", "b", "s-1166")) and list(edges(one)) == [("a", "b")]
    assert not any(stored(one, node_id) for node_id in ("bad", "None", "41", f"{SECRET}?"))


@pytest.mark.parametrize("name", BAD_EDGES)
def test_a_wrong_edge_is_named_and_the_rest_is_stored(one, name):
    bad, text = BAD_EDGES[name]
    answer = ingest(one, nodes=[topic("a"), topic("b"), topic("c")], edges=[bad, link("b", "c")])
    final(answer, "invalid_item")
    [error] = answer["edge_errors"]
    assert error.startswith("edges[0]: ") and text in error and SECRET not in error
    assert answer["added_edges"] == 1 and list(edges(one)) == [("b", "c")]


def test_one_item_tells_all_its_problems(one):
    [error] = ingest(one, nodes=[{"node_type": "Topic", "node_id": 1, "x": 1}])["node_errors"]
    assert error == "nodes[0]: 'space' is required; 'node_id' must be a string; unknown key(s) ['x']; put attributes inside 'properties'"


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("name", ["text", "source_id", "title"])
def test_a_text_is_stored_as_sent_or_not_at_all(one, name, as_node):
    sent = {"text": "글", "source_id": "s-1166", "title": "제목", name: LONE}
    answer = ingest(one, nodes=[topic("a")], text_as_node=as_node, **sent)
    final(answer, "invalid_item")
    assert answer["node_errors"] == [f"{name}: must not contain a lone surrogate code point"]
    assert (answer["added_nodes"], answer["text_ingested"], answer["evidence_node"]) == (1, False, None)
    assert not any(stored(one, node_id) or one.docs.get_source(node_id) for node_id in ("s-1166", f"{SECRET}?"))


def test_a_property_name_of_the_graph_is_a_final_refusal(one):
    answer = ingest(one, nodes=[topic("a"), topic("b"), topic("bad", properties={"node_type": SECRET, "id": SECRET})],
                    edges=[link("a", "b", properties={"edge_key": SECRET}), link("b", "a", properties={"pack_id": 7})])
    final(answer, "invalid_item")
    assert answer["node_errors"] == [
        f"nodes[2]: reserved graph property 'node_type': {RESERVED}; reserved graph property 'id': {RESERVED}"]
    assert answer["edge_errors"] == [f"edges[0]: reserved graph property 'edge_key': {RESERVED}"]
    assert SECRET not in json.dumps(answer, ensure_ascii=False) and list(edges(one)) == [("b", "a")]


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("wrong", [{"name": "x"}, {"properties": {"size": math.nan}}, {"properties": {"node_type": "x"}}])
def test_a_text_waits_for_the_correction_of_the_node_with_its_id(one, as_node, wrong):
    """본문이 그 id를 먼저 차지하면 고친 노드가 식별 충돌로 거부된다."""
    log = {"space": "evidence", "node_type": "LogEntry", "node_id": "s-1166", "properties": {"title": "기록"}}
    sent = {"text": "세션의 글", "source_id": "s-1166", "text_as_node": as_node}
    answer = ingest(one, nodes=[{**log, **wrong}, topic("a")], **sent)
    final(answer, "invalid_item")
    assert (answer["added_nodes"], answer["text_ingested"], stored(one, "s-1166")) == (1, False, None)
    assert not any("세션의 글" in text for texts, _ in one.embedder.calls for text in texts)
    ingest(one, nodes=[log], **sent)
    assert stored(one, "s-1166")["node_type"] == "LogEntry"
    if as_node:
        assert stored(one, "s-1166#text")["text"] == "세션의 글"


def test_an_edge_to_a_node_that_this_request_refuses_is_final(one):
    wrong_type = {**topic("bad"), "node_type": "NoSuchType"}
    for bad, code in ((topic("bad", name="x"), "invalid_item"), (wrong_type, "grammar_rejected")):
        final(ingest(one, nodes=[topic("a"), bad], edges=[link("a", "bad"), link("bad", "bad")]), code)
    answer = ingest(one, nodes=[topic("a"), topic("bad", name="x")], edges=[link("bad", "bad"), link("a", "absent")])
    assert answer["retryable"] is True


def test_a_right_request_is_stored_as_before(dep):
    """세션 기록 클라이언트의 모양이다. 노드에 키 넷이 있고 글에 출처와 제목이 있다. 엣지의 id와 null 속성도 받는다."""
    nodes = [
        {"space": "evidence", "node_type": "LogEntry", "node_id": "log-1", "properties": {"started_at": "2026-01-01", "n": {"a": [1]}}},
        topic("a"), topic("b", properties=None),
    ]
    answer = ingest(dep, nodes=nodes, edges=[link("a", "b", id="e-1", properties={"w": 0.5})],
                    text="대화 글", source_id="log-1", title="세션")
    assert answer["status"] == "ok" and (answer["added_nodes"], answer["added_edges"]) == (4, 1), answer
    assert stored(dep, "log-1")["n"] == {"a": [1]} and edges(dep)[("a", "b")]["w"] == 0.5
    kept = stored(dep, answer["evidence_node"])
    assert (kept["text"], kept["title"], kept["source_id"]) == ("대화 글", "세션", "log-1")


# --- 재시도 표 ------------------------------------------------------------------------------


def test_an_edge_without_its_node_tells_the_node_and_can_be_sent_again(dep):
    sent = {"edges": [link("a", "b"), link("x", "y")]}
    answer = ingest(dep, nodes=[topic("a")], **sent)
    assert answer["retryable"] is True and "reject_codes" not in answer
    assert "missing node: concept/b)" in answer["edge_errors"][0]
    assert "missing node: concept/x, concept/y)" in answer["edge_errors"][1]
    ingest(dep, nodes=[topic("b"), topic("x"), topic("y")])
    assert ingest(dep, **sent)["status"] == "ok"


def test_an_edge_with_other_properties_is_a_final_refusal(dep):
    ingest(dep, nodes=[topic("a"), topic("b")], edges=[link("a", "b", properties={"w": 1})])
    answer = ingest(dep, edges=[link("a", "b", properties={"w": 2})])
    final(answer, "edge_identity_conflict")
    assert edges(dep)[("a", "b")]["w"] == 1


def _foreign(dep, *nodes):
    create_pack(dep.sql, dep.user_id, OTHER)
    assert dep.mcp("pack_ingest", pack_id=OTHER, nodes=list(nodes))["status"] == "ok"


def test_an_edge_to_a_node_of_another_pack_is_a_final_refusal(dep, monkeypatch):
    _foreign(dep, topic("theirs"))
    ingest(dep, nodes=[topic("a"), topic("b")])
    answer = ingest(dep, edges=[link("a", "theirs")])
    final(answer, "foreign_pack_identity")
    assert OTHER not in json.dumps(answer) and edges(dep) == {}
    real = dep.graph.lookup_node_type

    def lookup(node_id):
        if node_id == "b":
            raise GraphReadCapabilityUnavailable("cannot tell")
        return real(node_id)

    monkeypatch.setattr(dep.graph, "lookup_node_type", lookup)
    mixed = ingest(dep, edges=[link("a", "theirs"), link("a", "b")])
    assert mixed["retryable"] is True and len(mixed["edge_errors"]) == 2 and "reject_codes" not in mixed


def test_an_owner_that_cannot_be_read_stays_a_retry(one, monkeypatch):
    ingest(one, nodes=[topic("a"), topic("b")])
    refusal = write_gate.identity_rejection("endpoint", "b", write_gate.CONFLICT_UNVERIFIABLE)
    monkeypatch.setattr(one.builder, "add_edge", mock.Mock(side_effect=refusal))
    assert ingest(one, edges=[link("a", "b")])["retryable"] is True


def test_a_source_on_a_node_of_another_type_is_a_final_refusal(dep):
    ingest(dep, nodes=[topic("a")])
    final(ingest(dep, text="글", source_id="a", text_as_node=False), "node_identity_conflict")
    assert stored(dep, "a")["node_type"] == "Topic" and dep.docs.get_source("a") is None


def test_a_source_on_a_node_of_another_pack_is_a_final_refusal(dep):
    _foreign(dep, topic("theirs"))
    final(ingest(dep, text="글", source_id="theirs", text_as_node=False), "foreign_pack_identity")


def test_a_race_on_the_node_of_a_source_stays_a_retry(one, monkeypatch):
    assert ingest(one, text="글", source_id="s-1166", text_as_node=False)["status"] == "ok"
    monkeypatch.setattr(OntologyBuilder, "add_node", mock.Mock(side_effect=NodeIdentityConflict("stale node update")))
    answer = ingest(one, text="고친 글", source_id="s-1166", text_as_node=False)
    assert answer["retryable"] is True and "reject_codes" not in answer
    monkeypatch.setattr(one.graph, "get_nodes_by_id", mock.Mock(side_effect=RuntimeError("down")))
    assert ingest(one, text="고친 글", source_id="s-1166", text_as_node=False)["retryable"] is True


@pytest.mark.parametrize("route", ["direct", "derived", "source"])
def test_a_grammar_refusal_of_a_text_is_final(one, monkeypatch, route):
    if route == "derived":
        ingest(one, nodes=[{"space": "evidence", "node_type": "LogEntry", "node_id": "s-1166", "properties": {}}])
    real = OntologyBuilder.add_node

    def refuse(self, *args, **kwargs):
        if kwargs.get("node_id") == "s-1166" and route == "derived":
            return real(self, *args, **kwargs)
        raise GrammarValidationError("no such type", reason=("node_type",))

    monkeypatch.setattr(OntologyBuilder, "add_node", refuse)
    final(ingest(one, text="글", source_id="s-1166", text_as_node=route != "source"), "grammar_rejected")


def test_the_table_has_each_code():
    text = (Path(__file__).parents[1] / "docs/mcp-protocol-compat.md").read_text(encoding="utf-8")
    codes = {value for name, value in vars(write_gate).items() if name.startswith("REJECT_")}
    rows = [line for line in text.splitlines() if "| 최종 |" in line]
    assert {line.rstrip("| ").rsplit("`", 2)[1] for line in rows} == codes


# --- 새 팩 ----------------------------------------------------------------------------------

BAD_CONTENT = {
    "node": ({"nodes": [topic("a"), topic("b", name="x")]}, "node_errors", "nodes[1]: unknown key(s) ['name']"),
    "edge": ({"nodes": [topic("a")], "edges": [link("a", None)]}, "edge_errors", "edges[0]: 'to_id' is required"),
    "reserved": ({"nodes": [topic("a"), topic("b", properties={"space_id": "x"})]}, "node_errors", "reserved graph property 'space_id'"),
    "text": ({"nodes": [topic("a")], "text": LONE}, "node_errors", "text: must not contain a lone surrogate"),
}


@pytest.mark.parametrize("name", BAD_CONTENT)
@pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
def test_a_new_pack_with_a_wrong_item_is_not_created(one, tool, name):
    content, key, text = BAD_CONTENT[name]
    names = {"title": "새 팩"} if tool == "pack_create" else {"create_if_missing": True}
    before = one.rows("SELECT pack_id FROM packs")
    answer = one.mcp(tool, pack_id="new-1166", **names, **content)
    assert text in answer[key][0] and len(answer[key]) == 1
    assert answer["error"].startswith("no pack was created" if tool == "pack_create" else "pack not found")
    assert one.rows("SELECT pack_id FROM packs") == before and stored(one, "a") is None
    assert one.embedder.calls == []


def test_a_new_pack_title_is_stored_as_sent_or_not_at_all(one):
    for name in ("title", "description"):
        answer = one.mcp("pack_create", pack_id="new-1166", **{"title": "새 팩", name: LONE}, nodes=[topic("a")])
        assert answer["node_errors"] == [f"{name}: must not contain a lone surrogate code point"]
    answer = one.mcp("pack_ingest", pack_id="new-1166", create_if_missing=True, create_title=LONE, nodes=[topic("a")])
    assert answer["node_errors"] == ["create_title: must not contain a lone surrogate code point"]


def test_the_reason_is_the_same_for_a_pack_that_is_not_ours(one):
    from opencrab.auth import create_user

    create_pack(one.sql, create_user(one.sql, "other"), "theirs-1166")
    asked = {"create_if_missing": True, "nodes": [topic("a", name="x")]}
    theirs, absent = (one.mcp("pack_ingest", pack_id=pack_id, **asked) for pack_id in ("theirs-1166", "absent-1166"))
    assert {**theirs, "pack_id": ""} == {**absent, "pack_id": ""} and theirs["node_errors"]


# --- 항목 하나를 쓰는 도구와 승격 묶음 ------------------------------------------------------


def test_the_single_item_tools_do_not_change_what_was_sent(one):
    ingest(one, nodes=[topic("a"), topic("b")])
    node = {"space": "concept", "node_type": "Topic", "pack_id": PACK}
    edge = {**link("a", "b"), "pack_id": PACK}
    for name, arguments, text in (
        ("ontology_add_node", {**node, "node_id": LONE}, "'node_id' must not contain a lone surrogate code point"),
        ("ontology_add_node", {**node, "node_id": "c", "properties": {"note": LONE}}, "property 'note': "),
        ("ontology_add_node", {**node, "node_id": ""}, "'node_id' is required"),
        ("ontology_add_edge", {**edge, "to_id": LONE}, "'to_id' must not contain a lone surrogate code point"),
        ("ontology_add_edge", {**edge, "properties": {"note": LONE}}, "property 'note': "),
    ):
        answer = one.mcp(name, **arguments)
        assert answer["error"].startswith(text) and answer["valid"] is False
    assert not stored(one, "c") and not stored(one, f"{SECRET}?") and edges(one) == {}


def package(**parts):
    return {"package_id": "p", "mission_id": "m", "run_id": "r", **parts}


@pytest.fixture
def crabharness(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "crabharness"))
    for name in [name for name in sys.modules if name.split(".")[0] == "crabharness"]:
        monkeypatch.delitem(sys.modules, name)


@pytest.fixture(params=["tool", "command"])
def apply(request, one, tmp_path, monkeypatch, crabharness):
    """승격 묶음을 쓰는 두 입구다."""
    def by_command(sent, dry_run):
        from crabharness.apply import apply_promotion_package

        from opencrab.auth import principal_scope

        path = tmp_path / "package.json"
        path.write_text(json.dumps(sent), encoding="utf-8")
        with principal_scope(one.principal):
            return apply_promotion_package(str(path), pack_id=PACK, dry_run=dry_run)

    def send(sent, dry_run=False):
        if request.param == "tool":
            return one.mcp("harness_promotion_apply", package=sent, pack_id=PACK, dry_run=dry_run)
        return by_command(sent, dry_run)

    if request.param == "command":
        from opencrab.stores import factory

        for kind, store in (("graph", one.graph), ("doc", one.docs), ("sql", one.sql)):
            monkeypatch.setattr(factory, f"make_{kind}_store", lambda settings, store=store: store)
        monkeypatch.setattr(factory, "make_billing_sql_store", lambda settings, sql: sql)
        monkeypatch.setattr(factory, "refuse_unready_folder", lambda settings, **_: None)
        monkeypatch.setattr("opencrab.stores._single_file.reject_single_root", lambda folder: None)
    return send


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("parts", [
    {"node": [topic("a")]}, {"Nodes": [topic("a")]}, {"nodes": [topic("a")], "edge": []},
    {"nodes": [topic("a")], "relations": [link("a", "a")]}, {"items": [topic("a")]}, {"items": topic("a")},
    {"graph": {"nodes": [topic("a")]}}, {"nodes": [topic("a")], "relations": {"r": link("a", "a")}},
])
def test_a_package_with_its_items_under_a_wrong_name_is_refused(one, apply, parts, dry_run):
    answer = apply(package(**parts), dry_run)
    [wrong] = set(parts) - {"nodes"}
    assert f"unknown package key(s) ['{wrong}']" in json.dumps(answer) and stored(one, "a") is None
    assert one.embedder.calls == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_package_item_with_a_wrong_shape_is_not_written(one, apply, dry_run):
    sent = package(
        nodes=[topic("a"), topic(LONE, name=SECRET, properties={}), topic("b")], edges=[link("a", LONE, weight=SECRET), link("b", "a")],
        evidence=[{"node_id": "a", "quote": "글"}], note="옛 묶음의 여분 키",
    )
    answer = apply(sent, dry_run)
    lone, inside = "must not contain a lone surrogate code point", "put attributes inside 'properties'"
    assert answer["errors"] == [
        {"index": 1, "error": f"nodes[1]: 'node_id' {lone}; unknown key(s) ['name']; {inside}"},
        {"index": 0, "error": f"edges[0]: 'to_id' {lone}; unknown key(s) ['weight']; {inside}"},
    ]
    assert len(answer["node_receipts"]) == 2 and len(answer["edge_receipts"]) == 1
    if not dry_run:
        assert answer["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 2}
        assert stored(one, "a") and not stored(one, f"{SECRET}?") and list(edges(one)) == [("b", "a")]


MIXED = package(  # null은 생략과 같다. 틀린 항목은 모델이 묶음을 거부하기 전에 자리로 가린다(#1464).
    nodes=[topic("a"), topic("bad", properties=SECRET), topic("b", properties=None), without(topic("c"), "space")],
    edges=[link("a", "b", properties=None), link("b", "a", properties=[])],
)
MIXED_ERRORS = [
    {"index": 1, "error": "nodes[1]: 'properties' must be an object"}, {"index": 3, "error": "nodes[3]: 'space' is required"},
    {"index": 1, "error": "edges[1]: 'properties' must be an object"},
]


def test_a_wrong_or_null_item_does_not_stop_the_others(one, apply):
    for dry_run in (True, False):
        answer = apply(MIXED, dry_run)
        assert answer["errors"] == MIXED_ERRORS and [row["node_id"] for row in answer["node_receipts"]] == ["a", "b"]
        assert len(answer["edge_receipts"]) == 1 and bool(stored(one, "a")) is not dry_run
    assert answer["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 3} and list(edges(one)) == [("a", "b")]


def test_a_refused_item_of_a_package_reaches_no_store_and_no_embedding(dep, crabharness):
    answer = dep.mcp("harness_promotion_apply", package=MIXED, pack_id=PACK)
    assert answer["errors"] == MIXED_ERRORS
    ids = {row["props"]["id"] for row in dep.graph.export_nodes_scoped([PACK], 100) if row["labels"] == ["Topic"]}
    assert ids == {"a", "b"} and list(edges(dep)) == [("a", "b")] and not stored(dep, "")
    assert not any(held for _texts, held in dep.embedder.calls)
    texts = [text for texts, _held in dep.embedder.calls for text in texts]
    assert len(texts) == 2 and all(texts), texts


def test_a_list_or_a_field_of_a_package_with_a_wrong_type_is_refused(one, apply):
    """항목이 아닌 틀림은 전처럼 모델이 묶음째 거부한다."""
    for sent in (package(nodes=None), package(nodes={"a": 1}), {"nodes": [topic("a")]}):
        try:
            refused = "ValidationError" in apply(sent)["error"]
        except ValueError:
            refused = True
        assert refused and stored(one, "a") is None


def test_the_check_reads_the_keys_of_the_public_schema():
    """도구의 스키마가 알리는 키와 검사가 받는 키가 같다."""
    from opencrab.mcp.tools import TOOLS
    from opencrab.pack import request_items

    for tool in (item for item in TOOLS if item["name"] in ("pack_ingest", "pack_create")):
        for kind in ("node", "edge"):
            shape = tool["inputSchema"]["properties"][f"{kind}s"]["items"]
            assert tuple(shape["required"]) == request_items._REQUIRED[kind]
            assert set(shape["properties"]) == {*request_items._REQUIRED[kind], *request_items._OPTIONAL[kind]} - {"id"}
