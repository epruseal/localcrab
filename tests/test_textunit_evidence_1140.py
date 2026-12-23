"""파일의 ``evidence``/``TextUnit`` 노드는 적재한 뒤에도 근거다 (#1140)."""

from __future__ import annotations

import contextlib
import sqlite3

from opencrab.grammar.manifest import SPACES
from opencrab.pack import audit, normalize
from opencrab.pack.gates.grammar_fit import predict_grammar_fit
from opencrab.pack.schema import NODE_TYPE_OVERRIDE
from opencrab.versions import migration_build
from tests.test_load_edge_endpoints import _round
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_single_incremental_load import PACK, _node

NODES = [
    _node("t1", space="evidence", node_type="TextUnit", properties={"text": "본문"}),
    _node("a1"), _node("c1", space="claim", node_type="Claim"), _node("p1", space="policy", node_type="Policy"),
    _node("k1", space="outcome", node_type="KPI"), _node("w1", space="concept", node_type="Topic"),
]
# 적재한 뒤의 엣지마다 파일의 (출발, 라벨, 도착)
LINKS = {
    ("t1", "supports", "c1"): ("c1", "EVIDENCED_BY", "t1"),
    ("k1", "evidenced_by", "t1"): ("k1", "EVIDENCED_BY", "t1"),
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


def _failures(load):  # noqa: F811
    paths = load.env.paths
    with contextlib.ExitStack() as stack:
        graph, docs, sql = (stack.enter_context(contextlib.closing(sqlite3.connect(paths[role])))
                            for role in ("graph", "doc", "registry"))
        checks = audit.audit_store(audit._Store(graph, docs, sql, None), PACK)["checks"]
    return {name: check["count"] for name, check in checks.items() if check["count"]}


def test_the_next_load_turns_the_topic_back_into_evidence(load, monkeypatch):  # noqa: F811
    with monkeypatch.context() as old:
        old.setattr(normalize, "resolve_node_space_type", _by_the_table_first)
        counts, edges = _round(load, NODES, EDGES)
    assert tuple(counts) == (0, len(EDGES), 0) and not edges
    assert _stored(load) == ("Topic", "concept", "concept", {"concept"}, "TextUnit")

    for _ in range(2):  # 두 번째는 바뀐 것이 없는 적재다.
        counts, edges = _round(load, NODES, EDGES)
        assert tuple(counts) == (len(EDGES), 0, 0) and set(edges) == set(LINKS)
        assert _stored(load) == ("TextUnit", "evidence", "evidence", {"evidence"}, None)
    if hasattr(load.env, "paths"):  # 진단은 로컬 SQLite만 읽는다.
        assert _failures(load) == {}
