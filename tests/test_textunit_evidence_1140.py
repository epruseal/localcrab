"""파일의 ``evidence``/``TextUnit`` 노드는 적재한 뒤에도 근거다 (#1140)."""

from __future__ import annotations

import contextlib
import json
import sqlite3

from sqlalchemy import text

from opencrab.grammar.manifest import SPACES
from opencrab.pack import audit, normalize
from opencrab.pack.gates.grammar_fit import predict_grammar_fit
from opencrab.pack.schema import NODE_TYPE_OVERRIDE
from opencrab.versions import migration_build
from tests.test_load_edge_endpoints import _round
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_single_incremental_load import OTHER, PACK, _node

NODES = [
    _node("t1", space="evidence", node_type="TextUnit", properties={"text": "본문"}),
    _node("a1"), _node("c1", space="claim", node_type="Claim"), _node("p1", space="policy", node_type="Policy"),
    _node("k1", space="outcome", node_type="KPI"), _node("w1", space="concept", node_type="Topic"),
    _node("l1", space="lever", node_type="Lever"), _node("c2", space="claim", node_type="Claim"),
]
# 적재한 뒤의 엣지마다 파일의 (출발, 라벨, 도착)
LINKS = {
    ("t1", "supports", "c1"): ("c1", "EVIDENCED_BY", "t1"),
    ("k1", "evidenced_by", "t1"): ("k1", "EVIDENCED_BY", "t1"),
    ("l1", "evidenced_by", "t1"): ("l1", "EVIDENCED_BY", "t1"),
    ("t1", "supports", "c2"): ("t1", "SUPPORTS", "c2"),
    ("p1", "cites", "t1"): ("p1", "CITES", "t1"),
    ("t1", "contradicts", "c1"): ("t1", "CONTRADICTS", "c1"),
    ("t1", "mentions", "w1"): ("t1", "MENTIONS", "w1"),
    ("a1", "contains", "t1"): ("a1", "CONTAINS", "t1"),
}
EDGES = [{"id": f"e{n}", "source_id": source, "label": label, "target_id": target}
         for n, (source, label, target) in enumerate(LINKS.values())]


def _by_the_table_first(space, node_type):
    """고치기 전의 순서. 표를 언제나 먼저 쓴다."""
    space, node_type = NODE_TYPE_OVERRIDE.get(node_type, (space, node_type))
    if normalize.space_for_node_type(node_type) != space:
        return normalize.SPACE_DEFAULT_TYPE.get(space, (space, node_type))
    return space, node_type


def test_only_the_evidence_text_unit_changes():
    names = {*NODE_TYPE_OVERRIDE, "TextEvidence", "Document", "Topic", "NoSuchType"}
    changed = {(space, name): normalize.resolve_node_space_type(space, name) for space in (*SPACES, "nowhere", None)
               for name in names if normalize.resolve_node_space_type(space, name) != _by_the_table_first(space, name)}
    assert changed == {("evidence", "TextUnit"): ("evidence", "TextUnit")}
    assert normalize.resolve_node_space_type("concept", "TextUnit") == ("concept", "Topic")
    assert normalize.resolve_node_space_type("concept", "Entity") == ("concept", "Concept")


def test_the_gate_and_the_migration_read_the_same_nodes():
    fit = predict_grammar_fit(NODES, EDGES)
    assert (fit["pass"], fit["total_edges"]) == (True, len(EDGES))
    nodes = dict(migration_build._node(PACK, row) for row in NODES)
    assert nodes["t1"][:2] == ("evidence", "TextUnit") and "original_type" not in nodes["t1"][2]
    assert {migration_build._edge(PACK, row, nodes)[0] for row in EDGES} == set(LINKS)


def _stored(load):  # noqa: F811
    """근거 노드의 유형, 공간, 벡터에 적힌 공간, 문서가 있는 공간, 원래 유형."""
    live = load.live()
    node_type = live["nodes"]["t1"][0]
    props = load.env.graph.get_node(node_type, "t1")
    vector = load.env.vec.get_by_id("t1")["metadata"]
    return node_type, props["space"], vector["space"], live["doc_node_spaces"]["t1"], props.get("original_type")


def test_a_new_pack_keeps_the_evidence_and_its_edges(load):  # noqa: F811
    assert load.nodes(NODES) == (len(NODES), 0, 0)
    assert tuple(load.edges(EDGES)) == (len(EDGES), 0, 0)
    assert load.applied == set(LINKS)
    assert _stored(load) == ("TextUnit", "evidence", "evidence", {"evidence"}, None)


def _registered(load):  # noqa: F811
    """등록부에 근거 노드의 행이 있는 (공간, 유형)."""
    with load.env.sql._pg_connection() as conn:
        rows = conn.execute(text("SELECT space, node_type FROM ontology_nodes WHERE node_id = 't1'")).fetchall()
    return {tuple(row) for row in rows}


def _old_registry_row(load):  # noqa: F811
    """등록부에 쓰던 판(#635)이 남긴 행. 지금 판은 행을 만들지 않는다."""
    with load.env.sql._engine.begin() as conn:
        conn.execute(text("INSERT INTO ontology_nodes(space, node_type, node_id) VALUES ('concept', 'Topic', 't1')"))


def _failures(load, pack=PACK):  # noqa: F811
    paths = load.env.paths
    with contextlib.ExitStack() as stack:
        graph, docs, sql = (stack.enter_context(contextlib.closing(sqlite3.connect(paths[role])))
                            for role in ("graph", "doc", "registry"))
        checks = audit.audit_store(audit._Store(graph, docs, sql, None), pack)["checks"]
    return {name: check["count"] for name, check in checks.items() if check["count"]}


def _old_round(load, monkeypatch, edges):  # noqa: F811
    """고치기 전의 판으로 한 번 적재한다."""
    with monkeypatch.context() as old:
        old.setattr(normalize, "resolve_node_space_type", _by_the_table_first)
        counts, stored = _round(load, NODES, edges)
    assert _stored(load) == ("Topic", "concept", "concept", {"concept"}, "TextUnit")
    return tuple(counts), set(stored)


def test_the_next_load_turns_the_topic_back_into_evidence(load, monkeypatch):  # noqa: F811
    assert _old_round(load, monkeypatch, EDGES) == ((0, len(EDGES), 0), set())
    assert _registered(load) == set()
    _old_registry_row(load)
    for _ in range(2):  # 두 번째는 바뀐 것이 없는 적재다.
        counts, edges = _round(load, NODES, EDGES)
        assert tuple(counts) == (len(EDGES), 0, 0) and set(edges) == set(LINKS)
        assert _stored(load) == ("TextUnit", "evidence", "evidence", {"evidence"}, None)
        assert _registered(load) == set()  # 떠난 공간의 옛 행은 지우고 새 행은 만들지 않는다.
    if hasattr(load.env, "paths"):  # 진단은 로컬 SQLite만 읽는다.
        assert _failures(load) == {}


def test_a_failed_registry_cleanup_is_counted_and_tried_again(load, monkeypatch):  # noqa: F811
    _old_round(load, monkeypatch, EDGES)
    _old_registry_row(load)

    def broken(*_args):
        raise RuntimeError("injected")

    with monkeypatch.context() as failing:
        failing.setattr(load.env.sql, "unregister_node", broken)
        stored, skipped, failed = load.nodes(NODES, mode="incremental")
    # 새 행은 저장됐고 옛 공간의 두 행은 함께 남는다. 첫 정리와 뒤이은 이종 공간 정리가 한 번씩 실패한다.
    assert (stored, skipped, failed) == (len(NODES), 0, 2)
    assert _registered(load) == {("concept", "Topic")}
    assert load.live()["doc_node_spaces"]["t1"] == {"evidence", "concept"}
    assert load.nodes(NODES, mode="incremental") == (len(NODES), 0, 0)
    assert _registered(load) == set()
    assert load.live()["doc_node_spaces"]["t1"] == {"evidence"}


def test_an_edge_that_only_the_concept_allowed(load, monkeypatch):  # noqa: F811
    """개념일 때만 문법에 맞던 두 행. 관계 이름이 바뀌는 행의 옛 엣지는 마감이 지우고, 그대로인 행의 엣지는 남는다."""
    renamed, kept = ("a1", "mentions", "t1"), ("t1", "related_to", "w1")
    rows = [*EDGES, {"id": "x1", "source_id": "a1", "label": "ABOUT", "target_id": "t1"},
            {"id": "x2", "source_id": "t1", "label": "RELATED_TO", "target_id": "w1"}]
    assert _old_round(load, monkeypatch, rows) == ((2, len(EDGES), 0), {renamed, kept})

    counts, edges = _round(load, NODES, rows)
    assert tuple(counts) == (len(EDGES), 2, 0) and set(edges) == {*LINKS, kept}
    if hasattr(load.env, "paths"):
        assert _failures(load) == {"edge_not_in_grammar": 1}

    # 옛 판으로 돌아가면 이름이 바뀌는 주장의 근거만 빠지고, 나머지는 문법에 맞지 않은 채 남는다.
    counts, edges = _old_round(load, monkeypatch, rows)
    assert counts == (2, len(EDGES), 0) and edges == {*LINKS, renamed, kept} - {("t1", "supports", "c1")}


def test_an_edge_of_another_pack_at_the_node(load, monkeypatch):  # noqa: F811
    """옛 저장소에 있는 다른 팩의 엣지가 닿으면 노드와 엣지를 모두 보존한다."""
    _old_round(load, monkeypatch, EDGES)
    graph = load.env.graph
    insert = ("INSERT INTO graph_edges(from_type, from_id, relation, to_type, to_id, properties) "
              "VALUES ('Document', 'o1', 'mentions', 'Topic', 't1', ")
    props = json.dumps({"pack_id": OTHER})
    if hasattr(load.env, "paths"):
        with contextlib.closing(sqlite3.connect(load.env.paths["graph"])) as conn, conn:
            conn.execute(insert + "?)", (props,))
    else:
        load.env.q(insert + "CAST(:props AS JSONB))", props=props)
    before = _stored(load), graph.get_node_digest("t1"), graph.get_edge_digest("o1", "mentions", "t1")
    assert before[1] and before[2]
    assert load.nodes(NODES, mode="incremental") == (len(NODES) - 1, 0, 1)
    assert (_stored(load), graph.get_node_digest("t1"), graph.get_edge_digest("o1", "mentions", "t1")) == before
    if hasattr(load.env, "paths"):
        assert "edge_not_in_grammar" not in _failures(load, OTHER)
