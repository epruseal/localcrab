"""팩 파일과 노드에 적어 준 값이 적재와 갈래내기를 지나도 그대로다(#1462). 지어낸 자료만 쓴다."""

from types import SimpleNamespace

import pytest

from opencrab.pack.load import _node_state
from opencrab.pack.normalize import transform_node
from opencrab.pack.repair import _decide, _Rows
from tests._version_env import PACK
from tests.test_issue1092_provenance import world as world  # 저장 방식 셋


@pytest.mark.parametrize("kind", ["Claim", "CollectionCompleteness", "Covariate"])
def test_the_place_of_a_statement(kind):
    """중첩, 최상위의 차례다. 최상위의 다른 글은 문장이 되지 않는다."""
    old = {"id": "gate", "space": "claim", "node_type": kind, "label": "문을 연다.", "text": "본문", "description": "설명"}

    def statement(**extra):
        return transform_node(PACK, old | extra)[3]["statement"]

    assert statement() == statement(statement="") == "문을 연다."
    assert statement(properties={"text": "중첩한 글"}) == "중첩한 글"
    assert statement(statement="아침에 연다.", properties={"text": "중첩한 글"}) == "아침에 연다."
    assert statement(statement="아침에 연다.", properties={"statement": "밤에 연다."}) == "밤에 연다."


def test_a_statement_at_the_top_is_stored_and_changes_once(world):
    row = {"id": "gate", "space": "claim", "node_type": "Claim", "label": "문 여는 시각"}
    pack = SimpleNamespace(nodes=[row], chunks=[{"id": "leaf", "text": "과수원 기록"}])
    world.load(pack)
    calls = world.dep.embedder.calls
    for told in ("아침에 연다.", "밤에 연다."):
        row["statement"] = told
        assert world.load(pack, incremental=True)[0][:5] == (0, 1, 0, 0, 0)
        assert world.dep.mcp("ontology_get_node", node_id="gate")["properties"]["statement"] == told
        assert told in world.dep.vec.get_by_id("gate")["document"]
        calls.clear()
        nodes, chunks = world.load(pack, incremental=True)
        assert (nodes[:5], chunks[:5], calls) == ((0, 0, 1, 0, 0), (0, 0, 0, 1, 0), [])


def test_a_number_that_becomes_a_boolean_is_a_change(world):
    """벡터는 다시 만들지 않는다. 1과 1.0은 같은 값이고, PostgreSQL이 정수로 돌려주는 1e23도 그렇다."""
    dep = world.dep

    def load(value):
        rows = [{"id": "leaf", "text": "과수원 기록", "metadata": {"verified": value}},
                {"id": "bud", "text": "새싹 기록", "metadata": {"size": 1e23, "provenance": {"marks": [{"ok": value}]}}}]
        return world.load(SimpleNamespace(nodes=[], chunks=rows), incremental=True)[1][:5]

    assert load(1) == (2, 0, 0, 0, 0)
    dep.embedder.calls.clear()
    assert load(1.0) == (0, 0, 0, 2, 0)
    for value in (True, 1, False, 0):
        assert load(value) == (0, 0, 2, 0, 0)
        for read in (dep.docs.get_source, dep.vec.get_by_id):
            assert read("leaf")["metadata"]["verified"] is value
            assert read("bud")["metadata"]["provenance"]["marks"][0]["ok"] is value
        assert load(value) == (0, 0, 0, 2, 0)
    assert dep.embedder.calls == []


def test_booleans_of_an_unchanged_pack_are_never_written_again(world, monkeypatch):
    """어느 저장소가 참을 1로 돌려주면 매번 바뀐 행으로 센다. 맨 위, 목록 안, 객체 안을 함께 본다."""
    dep, marks = world.dep, {"yes": True, "no": False, "list": [True, False, 1, 0], "size": 1}
    deep = {"provenance": {"source_ref": "guide", "marks": [{"ok": True}, [False, 1]], "ok": False}}
    pack = SimpleNamespace(
        nodes=[{"id": "tree", "space": "concept", "node_type": "Concept", "label": "나무", "properties": {"name": "나무", **marks, **deep}}],
        chunks=[{"id": "leaf", "text": "과수원 기록", "metadata": {**marks, **deep}}])
    nodes, chunks = world.load(pack, incremental=True)
    assert (nodes[:5], chunks[:5]) == ((1, 0, 0, 0, 0), (1, 0, 0, 0, 0))
    dep.embedder.calls.clear()
    written: list[str] = []
    for store in (dep.graph, dep.docs, dep.vec):
        for name in dir(store):
            if name.startswith(("upsert", "rewrite", "update", "add_", "replace")) and callable(getattr(store, name)):
                def spy(*args, _name=name, _real=getattr(store, name), **kwargs):
                    written.append(_name)
                    return _real(*args, **kwargs)
                monkeypatch.setattr(store, name, spy)
    for _ in range(2):
        nodes, chunks = world.load(pack, incremental=True)
        assert (nodes[:5], chunks[:5]) == ((0, 0, 1, 0, 0), (0, 0, 0, 1, 0))
    assert (written, dep.embedder.calls) == ([], [])
    pack.nodes[0]["properties"]["list"] = pack.chunks[0]["metadata"]["list"] = [True, False, True, 0]
    nodes, chunks = world.load(pack, incremental=True)  # 대조군: 바뀐 행은 쓰고, 위의 기록에 남는다.
    assert (nodes[:5], chunks[:5]) == ((0, 1, 0, 0, 0), (0, 0, 1, 0, 0)) and written


def test_the_other_comparisons_tell_a_boolean_from_a_number(world):
    """문서의 지문이 없을 때의 노드와, 어긋난 행의 수리가 세는 바뀔 값이다."""
    live = ("Concept", "concept", {"name": "나무", "flags": [1]})
    for flag, same in ((True, False), (1.0, True)):
        props = {"name": "나무", "flags": [flag]}
        assert _node_state(world.dep.graph, "Concept", "tree", "concept", props, live, {"tree": {"concept"}}, None).same is same
    rows = _Rows("tree", ("Concept", "concept", '{"pack_id":"p1","ok":[true],"same":[true,false],"n":1}'),
                 [("concept", "Topic", '{"pack_id":"p1","ok":[1],"same":[true,false],"n":1.0}', "")], None, None, {}, False, True)
    assert _decide(rows, {"p1": ("owner", True)}, None, False).public()["document_values_replaced"] == 1
    rows.docs = [("resource", *rows.docs[0][1:])]
    assert _decide(rows, {"p1": ("owner", True)}, None, False).public()["other_space_values_lost"] == 1


def test_a_fork_keeps_a_node_id_property(world):
    dep = world.dep

    def add(pack, node_id, props):
        got = dep.mcp("ontology_add_node", pack_id=pack, space="concept", node_type="Concept", node_id=node_id, properties=props)
        assert "error" not in got and got["stores"]["graph"] == "ok", got

    add(PACK, "tree", {"name": "나무", "node_id": "tree"})
    add(PACK, "leaf", {"name": "잎"})
    assert "error" not in dep.mcp("pack_fork", pack_id=PACK, new_pack_id="copy")
    made = {row["properties"]["name"]: row for row in dep.mcp("ontology_list_nodes", pack_id="copy")["nodes"]
            if row["node_type"] == "Concept"}
    tree = made["나무"]["node_id"]
    assert tree != "tree"
    for name, told in (("나무", {"node_id": tree}), ("잎", {})):
        node_id = made[name]["node_id"]
        props = dep.mcp("ontology_get_node", node_id=node_id)["properties"]
        assert {key: props[key] for key in props if key == "node_id"} == told
        add("copy", node_id, {"name": name, **told})  # 같은 내용을 다시 보내면 받는다.
