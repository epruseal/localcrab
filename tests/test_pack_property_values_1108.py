"""팩의 노드와 엣지는 속성 값을 같은 규칙으로 저장한다 (#1108).

원시값의 목록은 목록, 객체와 객체가 든 목록은 JSON 글, null은 빈 글이다. 옛 규칙으로 저장된 행은 증분 적재에서
한 번 바뀌고, 판본 이관도 같은 규칙으로 견준다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import load as pack_load
from opencrab.pack import normalize
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_single_incremental_load import PACK, _edge, _node
from tests.test_unchanged_edges import _edges
from tests.test_versions_migration import build, env, legacy, node, plan  # noqa: F401 -- env is a fixture

VALUES = {
    "list": ["한글", 1, 2.5, True],
    "empty": [],
    "object": {"b": "한글", "a": [1, None, True]},
    "objects": [{"k": "v"}, None],
    "none": None,
    "number": 3,
}
STORED = {
    "list": ["한글", 1, 2.5, True],
    "empty": [],
    "object": '{"b": "한글", "a": [1, null, true]}',
    "objects": '[{"k": "v"}, null]',
    "none": "",
    "number": 3,
}


def _stored_edges(load):  # noqa: F811
    return {row[1]: json.loads(row[-1]) for row in _edges(load.env)}


def _pack():
    nodes = [_node("a1", properties=VALUES), _node("a2")]
    return nodes, [dict(_edge("e1", "a1", "a2"), properties=VALUES)]


def test_a_node_and_an_edge_store_the_same_values(load):  # noqa: F811
    nodes, edges = _pack()
    assert load.nodes(nodes) == (2, 0, 0) and load.edges(edges) == (1, 0, 0)
    node_props = load.env.graph.get_node("Document", "a1")
    edge_props = _stored_edges(load)["a1"]
    assert {key: node_props[key] for key in STORED} == {key: edge_props[key] for key in STORED} == STORED
    assert json.loads(edge_props["object"]) == VALUES["object"]


@pytest.mark.parametrize("value", [
    [float("nan")], ["a", float("inf")], ["\udc80"], {"n": float("nan")}, [{"s": "\udc80"}],
])
def test_a_value_that_json_cannot_hold_stays_text(load, monkeypatch, value):  # noqa: F811
    def ascii_file(rows):
        path = load.folder / "ascii.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    monkeypatch.setattr(load, "_file", ascii_file)
    assert load.nodes([_node("a1", properties={"v": value}), _node("a2")]) == (2, 0, 0)
    assert load.edges([dict(_edge("e1", "a1", "a2"), properties={"v": value})]) == (1, 0, 0)
    assert load.env.graph.get_node("Document", "a1")["v"] == _stored_edges(load)["a1"]["v"] == str(value)


def _incremental(load, nodes, edges):  # noqa: F811
    """(새 노드, 바뀐 노드, 같은 노드), (교체한 엣지, 그대로인 엣지)"""
    held, live, counters = load.env, load.live(), Counter()
    with principal_scope(held.principal):
        res = pack_load.load_nodes_incremental(
            PACK, load._file(nodes), held.builder, load.id_map, live["nodes"], held.graph, held.docs,
            live["doc_node_spaces"], vec=held.vec, sql=held.sql)
    assert res[3:5] == (0, 0)
    assert load.edges(edges, replace_changed=True, counters=counters) == (len(edges), 0, 0)
    return res[:3], (counters["replaced"], counters["same"])


def test_rows_of_the_old_rule_change_once(load, monkeypatch):  # noqa: F811
    nodes, edges = _pack()
    with monkeypatch.context() as old:
        # 옛 규칙은 목록과 객체를 파이썬 표기의 글로 적었다.
        old.setattr(normalize, "_json_text", lambda value: None)
        assert _incremental(load, nodes, edges)[0] == (2, 0, 0)
    assert _stored_edges(load)["a1"]["list"] == str(VALUES["list"])
    assert _incremental(load, nodes, edges) == ((0, 1, 1), (1, 0))
    assert _stored_edges(load)["a1"]["list"] == VALUES["list"]
    assert _incremental(load, nodes, edges) == ((0, 0, 2), (0, 1))


def test_an_edge_keeps_its_label_and_its_first_pack():
    row = {"properties": {"source_label": None, "pack_id": "elsewhere", "pack": "older", "note": "n"}}
    assert normalize.edge_properties("mine", row, "CITES", "resource", "resource") == {
        "source_label": "CITES", "pack_id": "mine", "origin_pack_id": "elsewhere", "note": "n"}
    assert normalize.edge_properties("mine", {"properties": {"source_label": "RAW"}}, "cites", "resource", "resource") == {
        "source_label": "RAW", "pack_id": "mine"}
    assert normalize.edge_properties("mine", {}, "CITES", "resource", "resource") == {"source_label": "CITES", "pack_id": "mine"}


def test_a_version_migration_compares_by_the_same_rule(env, monkeypatch):  # noqa: F811
    item = legacy(env)
    others = [{**node(key), "properties": {**node(key)["properties"], **VALUES}} for key in ("y", "z")]
    edges = [{"source_id": "y", "target_id": "z", "label": "CITES", "properties": VALUES}]
    path = build(env, item, nodes=[node("x"), *others], edges=edges)
    only = env.d / "others.jsonl"
    only.write_text("".join(json.dumps(row) + "\n" for row in others), encoding="utf-8")
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)

    def load_plain():
        id_map = {}
        with principal_scope(env.principal):
            live = pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)
            res = pack_load.load_nodes_incremental(
                PACK, only, builder, id_map, live["nodes"], env.graph, env.docs, live["doc_node_spaces"],
                vec=env.vec, sql=env.sql)
            assert res[3:5] == (0, 0)
            assert pack_load.load_edges(PACK, path / "edges.jsonl", builder, id_map, replace_changed=True) == (1, 0, 0)

    with monkeypatch.context() as old:
        old.setattr(normalize, "_json_text", lambda value: None)
        load_plain()
    refused = plan(env, path)
    assert {"preserved_edge_changed", "preserved_row_changed"} <= set(refused["errors"])
    # 이관 전에 증분 적재를 하면 옛 규칙의 행이 고쳐진다.
    load_plain()
    approved = plan(env, path)
    assert approved["ok"], approved
