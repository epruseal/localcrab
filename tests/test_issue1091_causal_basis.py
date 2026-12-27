"""인과를 뜻하는 관계의 엣지가 방법과 근거를 적었는지 알린다(#1091). 합성 자료와 가짜 임베딩만 쓴다."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from opencrab.auth import principal_scope
from opencrab.grammar import causal
from opencrab.grammar.manifest import META_EDGES
from opencrab.grammar.meanings import CAUSAL_METHODS, describe_meanings
from opencrab.ontology import extractor
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack import audit
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET, remap_evidence_ids
from opencrab.pack.gates.relations import count_rows
from opencrab.pack.load_versions import load_versions
from tests._pack_dates_env import DatesEnv
from tests._version_env import PACK, batch, law_item
from tests._version_read_env import ReadEnv
from tests._write_entry_env import Deployment
from tests.test_cli_bundle_1057 import _cli, world  # noqa: F401 -- world is a fixture
from tests.test_issue1090_claim_status import _rest
from tests.test_issue1092_provenance import MODES
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_pack_audit import A, World
from tests.test_pack_labels_1114 import TYPES, _edge, _node, _stored
from tests.test_relation_requirements_1093 import _audited, _grade
from tests.test_versions_fork import fork

CAUSAL = {
    ("lever", "raises", "outcome"), ("lever", "lowers", "outcome"), ("lever", "stabilizes", "outcome"),
    ("lever", "optimizes", "outcome"), ("lever", "affects", "outcome"), ("lever", "affects", "concept"),
    ("concept", "influences", "concept"), ("concept", "contributes_to", "outcome"), ("concept", "degrades", "outcome"),
}
OTHERS = {(e["from_space"], name, e["to_space"]) for e in META_EDGES for name in e["relations"]} - CAUSAL
BOTH = {"method": "experiment", "evidence_ids": ["ev"]}
# 이름 -> (속성, 빠졌다고 알리는 것)
GIVEN = {
    "both": (BOTH, []),
    "method": ({"method": "source_claim"}, ["evidence_ids"]),
    "evidence": ({"evidence_ids": ["ev", "ev-2"]}, ["method"]),
    "none": ({}, ["method", "evidence_ids"]),
    "confidence": ({"confidence": 0.9}, ["method", "evidence_ids"]),
    "wrong": ({"method": "guess", "evidence_ids": "ev"}, ["method", "evidence_ids"]),
    "empty": ({"method": "", "evidence_ids": []}, ["method", "evidence_ids"]),
    "blank": ({"method": "data_analysis", "evidence_ids": ["ev", " "]}, ["evidence_ids"]),
}


@pytest.fixture
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    made.patch = monkeypatch
    try:
        yield made
    finally:
        made.close()


every_store = pytest.mark.parametrize("dep", MODES, indirect=True)


def test_the_grammar_marks_the_relations_and_explains_the_properties():
    marked = {(e["from_space"], e["relation"], e["to_space"]) for e in describe_meanings()["relations"] if e.get("causal")}
    assert marked == CAUSAL
    assert all(causal.is_causal(*triple) for triple in CAUSAL) and not any(causal.is_causal(*triple) for triple in OTHERS)
    assert not causal.is_causal("concept", "raises", "outcome")  # 이름만 같고 문법에 없는 쌍
    told = describe_meanings(relation="raises")["causal_edge_properties"]
    assert set(told) == {"method", "evidence_ids"} and set(told["method"]["values"]) == set(CAUSAL_METHODS)
    assert "causal_edge_properties" not in describe_meanings(relation="predicts")


# ───────────────────── 쓰기 ─────────────────────


def test_a_write_warns_only_for_what_a_causal_edge_lacks(load):  # noqa: F811
    nodes = [_node(f"x-{space}", space) for space in TYPES]
    nodes += [_node(f"y-{space}-{name}", space) for space in TYPES for name in GIVEN]
    assert load.nodes(nodes) == (len(nodes), 0, 0)
    builder, answers = load.env.builder, []

    def write(triple, name, props):
        source, relation, target = triple
        with principal_scope(load.env.principal):
            return builder.add_edge(source, f"x-{source}", relation, target, f"y-{target}-{name}", props, pack_id=PACK)

    for triple in sorted(CAUSAL):
        for name, (props, lacking) in GIVEN.items():
            out = write(triple, name, props)
            answers.append(out["stores"])
            want = [causal.warning(*triple, lacking)] if lacking else []
            assert out.get("warnings", []) == want, (triple, name)
            stored = builder._graph.related_nodes(f"x-{triple[0]}", [triple[1]], out=True)
            kept = stored[f"x-{triple[0]}", triple[1], f"y-{triple[2]}-{name}"][0]
            assert {key: kept[key] for key in props} == props
    assert all(stores == answers[0] for stores in answers)
    for triple in sorted(OTHERS):
        for name in ("none", "wrong"):
            assert "warnings" not in write(triple, name, GIVEN[name][0]), triple
    # 적재기와 포크의 쓰기는 알리지 않는다. 적재는 적재 전 검사가 센다.
    with principal_scope(load.env.principal):
        out = builder.add_edge("lever", "x-lever", "raises", "outcome", "y-outcome-none", {}, pack_id=PACK, origin="server")
    assert out["stores"]["graph"].startswith("ok") and "warnings" not in out


def _body(source, relation, target, target_id, **props):
    return {"from_space": source, "from_id": f"x-{source}", "relation": relation, "to_space": target, "to_id": target_id,
            "properties": props}


def _item(key, space):
    props = {"name": key, "title": key, "statement": key}
    return {"space": space, "node_type": TYPES[space], "node_id": key, "properties": props}


NODES = [_item("x-lever", "lever"), _item("x-concept", "concept"), _item("ev", "evidence"),
         *(_item(f"o-{i}", "outcome") for i in range(6))]


@every_store
def test_every_entry_warns_and_a_batch_tells_each_warning_once(dep):
    raises, degrades = ("lever", "raises", "outcome"), ("concept", "degrades", "outcome")
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=NODES, edges=[
        _body(*raises, "o-0"), _body(*raises, "o-1"), _body(*raises, "o-2", **BOTH),
        _body(*degrades, "o-0", method="experiment"), _body("concept", "predicts", "outcome", "o-1")])
    assert (out["status"], out["added_edges"]) == ("ok", 5), out
    nothing = causal.warning(*raises, ["method", "evidence_ids"])
    assert out["warnings"] == [f"{nothing} (2 edges)", causal.warning(*degrades, ["evidence_ids"])]

    assert dep.mcp("ontology_add_edge", **_body(*raises, "o-3"), pack_id=PACK)["warnings"] == [nothing]
    assert "warnings" not in dep.mcp("ontology_add_edge", **_body(*raises, "o-4", **BOTH), pack_id=PACK)
    rest = _rest(dep, lambda api, auth, ctx: api.add_edge(
        api.EdgeRequest(**_body(*raises, "o-5"), pack_id=PACK), auth, ctx))
    assert rest["warnings"] == [nothing]

    listed = {(e["relation"], e["target_props"]["id"]): e for e in dep.mcp("ontology_list_edges", pack_id=PACK)["edges"]}
    lacking = {key: e["basis_missing"] for key, e in listed.items() if "basis_missing" in e}
    assert lacking == {("raises", f"o-{i}"): ["method", "evidence_ids"] for i in (0, 1, 3, 5)} | {
        ("degrades", "o-0"): ["evidence_ids"]}
    assert listed["raises", "o-2"]["rel_props"]["evidence_ids"] == ["ev"]


# ───────────────────── 적재 전 검사와 packs audit ─────────────────────


def _files():
    nodes = [_node("l", "lever"), _node("c", "concept"), _node("d", "concept"), _node("ev", "evidence"),
             *(_node(key, "outcome") for key in "opqr")]
    edges = [
        _edge("l", "o", "RAISES", **BOTH), _edge("l", "p", "RAISES", method="experiment"), _edge("l", "q", "RAISES"),
        _edge("l", "q", "RAISES"),  # 같은 행 둘은 엣지 하나다
        _edge("l", "o", "AFFECTS", evidence_ids=["ev"]), _edge("l", "c", "AFFECTS"),
        _edge("c", "o", "ENABLES", method=None, evidence_ids=["gone"]), _edge("c", "p", "contributes_to", **BOTH),
        _edge("c", "q", "degrades", method="experiment", evidence_ids=["ev", "d"]),
        _edge("c", "r", "predicts"), _edge("c", "d", "RELATED_TO", evidence_ids=["gone"]),
    ]
    return nodes, edges


REPORT = [
    {"relation": "concept contributes_to outcome", "edges": 2, "without_method": 1, "without_evidence_ids": 0,
     "sample": "c -[contributes_to]-> o"},
    {"relation": "concept degrades outcome", "edges": 1, "without_method": 0, "without_evidence_ids": 0, "sample": None},
    {"relation": "lever affects concept", "edges": 1, "without_method": 1, "without_evidence_ids": 1,
     "sample": "l -[affects]-> c"},
    {"relation": "lever affects outcome", "edges": 1, "without_method": 1, "without_evidence_ids": 0,
     "sample": "l -[affects]-> o"},
    {"relation": "lever raises outcome", "edges": 3, "without_method": 1, "without_evidence_ids": 2, "sample": None},
]


def _plain(report):
    """예는 읽는 차례가 정하므로 후보가 둘인 줄에서는 있는지만 본다."""
    rows = [dict(row) for row in report]
    for row in rows:
        if row["relation"] == "lever raises outcome":
            assert row.pop("sample") in ("l -[raises]-> p", "l -[raises]-> q")
            row["sample"] = None
    return rows


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_file_and_the_store_count_the_same_edges(layout, tmp_path, monkeypatch):
    nodes, edges = _files()
    count, _stored_nodes = count_rows(nodes, edges)
    assert _plain(count.basis.report()) == REPORT
    graded = _grade(tmp_path, nodes, edges)
    assert _plain(graded["causal_edges"]) == REPORT
    [line] = [line for line in graded["report"] if "인과 관계" in line]
    assert "lever raises outcome 방법 1/3, 근거 2/3" in line
    plain = _grade(tmp_path, nodes, [{**edge, "properties": BOTH} for edge in edges])
    assert plain["total"] == graded["total"]

    env = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        assert tuple(env.load_nodes(nodes, incremental=False)) == (len(nodes), 0, 0)
        for _again in range(2):
            assert tuple(env.load_edges(edges, {})) == (len(edges), 0, 0)
        for pack in (PACK, None):
            checks = _audited(env, pack)["checks"]
            check = checks["causal_basis_missing"]
            assert (check["gate"], check["count"], _plain(check["relations"])) == ("warn", 5, REPORT)
            check = checks["causal_evidence_missing"]
            assert (check["gate"], check["count"], sorted(check["samples"])) == ("warn", 2, ["d", "gone"])
    finally:
        env.close()


@pytest.mark.parametrize("layout", ["single", "five"])
def test_an_edge_outside_the_grammar_is_not_a_causal_edge(layout, tmp_path, monkeypatch):
    stored = World(layout, tmp_path, monkeypatch).open()
    stored.call("pack_create", title=A, pack_id=A, nodes=NODES, edges=[
        _body("lever", "raises", "outcome", "o-0", evidence_ids=["gone"])])
    stored.close()

    def found():
        checks = stored.audit()["checks"]
        return tuple(checks[name]["count"] for name in ("causal_basis_missing", "causal_evidence_missing", "edge_not_in_grammar"))

    assert found() == (1, 1, 0)
    stored.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.space', 'concept') "
                        "WHERE node_id = 'x-lever'")
    assert found() == (0, 0, 1)


def test_the_audit_does_not_trust_a_corrupted_row_and_hides_every_sample_with_limit_0(tmp_path, monkeypatch):
    stored = World("single", tmp_path, monkeypatch).open()
    stored.call("pack_create", title=A, pack_id=A, nodes=NODES, edges=[_body("lever", "raises", "outcome", "o-0", **BOTH)])
    stored.close()
    assert stored.audit()["checks"]["causal_basis_missing"]["count"] == 0
    # 같은 이름이 둘인 행은 저장소의 읽기가 손상으로 본다. 뒤의 값을 믿지 않는다.
    stored.run("graph", """UPDATE graph_edges SET properties = '{"method": "wrong", ' || substr(properties, 2)
                           WHERE relation = 'raises'""")
    for limit, sample in ((20, "x-lever -[raises]-> o-0"), (0, None)):
        check = stored.audit(limit=limit)["checks"]["causal_basis_missing"]
        assert (check["count"], check["samples"]) == (1, [sample] if sample else [])
        assert [row["sample"] for row in check["relations"]] == [sample]


# ───────────────────── 시뮬레이션 ─────────────────────


def test_a_simulation_tells_which_predictions_have_a_basis(load):  # noqa: F811
    nodes = [_node("l", "lever"), _node("c", "concept"), *(_node(key, "outcome") for key in "opq")]
    edges = [_edge("l", "o", "RAISES", **BOTH), _edge("l", "p", "RAISES"), _edge("l", "q", "AFFECTS", method="source_claim"),
             _edge("l", "c", "AFFECTS", method="guess")]
    assert load.nodes(nodes) == (5, 0, 0) and load.edges(edges) == (4, 0, 0)

    def simulate():
        return ImpactEngine(load.env.graph).lever_simulate("l", "raises", 0.5, pack_ids=[PACK])

    got = simulate()
    proven, bare = got["predicted_outcome_changes"]
    assert (proven["node_id"], proven["predicted_delta"], proven["method"], proven["evidence_ids"]) == (
        "o", 0.5, "experiment", ["ev"])
    assert "basis_missing" not in proven
    assert (bare["node_id"], bare["predicted_delta"], bare["basis_missing"]) == ("p", 0.5, ["method", "evidence_ids"])
    assert "method" not in bare and "evidence_ids" not in bare
    assert [(o["method"], o["basis_missing"]) for o in got["affected_outcomes"]] == [("source_claim", ["evidence_ids"])]
    [concept] = got["affected_concepts"]
    assert "method" not in concept and concept["basis_missing"] == ["method", "evidence_ids"]
    assert "1 of the 2 predicted changes" in got["note"]


def test_a_simulation_with_a_basis_has_the_old_note(load):  # noqa: F811
    assert load.nodes([_node("l", "lever"), _node("o", "outcome")]) == (2, 0, 0)
    assert load.edges([_edge("l", "o", "RAISES", **BOTH)]) == (1, 0, 0)
    got = ImpactEngine(load.env.graph).lever_simulate("l", "raises", 0.5, pack_ids=[PACK])
    assert got["note"] == "Lever 'l' moved in direction 'raises' with magnitude 0.50."


@pytest.mark.parametrize("lever_type", ["Lever", "Odd"])
def test_a_simulation_marks_only_the_edges_of_a_causal_pair(lever_type):
    """도착 노드의 실제 공간이 정한다. 공간을 모르면 표시하지 않는다. 예측은 그대로다."""
    def row(node_id, node_type, relation, **props):
        return {"properties": {"id": node_id}, "node_type": node_type, "relation_type": relation, "edge_properties": props}

    predicted = [row("o", "Outcome", "raises"), row("c", "Concept", "raises"), row("u", "Odd", "raises")]
    affected = [row("o-2", "KPI", "affects", **BOTH), row("c-2", "Concept", "affects"),
                row("d", "Document", "affects", **BOTH), row("u-2", "Odd", "affects")]
    graph = SimpleNamespace(
        available=True, get_node_by_id_scoped=lambda *_: {"id": "l", "node_type": lever_type},
        find_by_relations_scoped=lambda _id, relations, *_: affected if relations == ["affects"] else predicted)
    got = ImpactEngine(graph).lever_simulate("l", "raises", 0.5, pack_ids=[PACK])
    items = {name: {item["node_id"]: item for item in got[name]}
             for name in ("predicted_outcome_changes", "affected_outcomes", "affected_concepts")}
    assert {key: item["predicted_delta"] for key, item in items["predicted_outcome_changes"].items()} == {
        "o": 0.5, "c": 0.5, "u": 0.5}
    marks = {key: {name: item[name] for name in ("method", "evidence_ids", "basis_missing") if name in item}
             for group in items.values() for key, item in group.items()}
    nothing = {"basis_missing": ["method", "evidence_ids"]}
    known = {"o": nothing, "o-2": BOTH, "c-2": nothing} if lever_type == "Lever" else {}
    assert marks == {key: known.get(key, {}) for key in ("o", "c", "u", "o-2", "c-2", "d", "u-2")}


# ───────────────────── 추출기 ─────────────────────


def _extracted(monkeypatch, edges):
    monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    made = extractor.LLMExtractor(api_key="k")
    monkeypatch.setattr(made, "_call_llm", lambda _prompt: json.dumps({"nodes": [], "edges": edges}))
    return made.extract_from_text("text", source_id="s").edges


def test_the_extractor_says_that_a_model_took_the_relation_out(monkeypatch):
    raises, predicts = ("lever", "raises", "outcome"), ("concept", "predicts", "outcome")
    without = {key: value for key, value in _body(*raises, "o-1").items() if key != "properties"}
    edges = _extracted(monkeypatch, [
        _body(*raises, "o-0", method="experiment", note="n"), without, {**without, "properties": None},
        _body(*predicts, "o-0"), _body(*predicts, "o-1", method="experiment")])
    assert [edge.properties for edge in edges] == [
        {"method": "model_extraction", "note": "n"}, {"method": "model_extraction"}, {"method": "model_extraction"},
        {}, {"method": "experiment"}]


def test_a_wrong_edge_of_the_model_does_not_drop_the_others(world):  # noqa: F811
    """모양이 틀린 엣지는 쓰기가 그것만 거부한다. 같은 조각의 노드와 다른 엣지는 저장된다."""
    good = _body("lever", "raises", "outcome", "o-0")
    wrong = [{**good, "to_id": "o-1", "properties": "strong"}, {**good, "to_id": "o-1", "properties": ["strong"]},
             {**good, "to_id": "o-1", "relation": ["raises"]}]
    nodes = [_item(key, space) for key, space in (("x-lever", "lever"), ("o-0", "outcome"), ("o-1", "outcome"))]
    source = world.root.parent / "note.md"
    source.write_text("text", encoding="utf-8")
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    world.monkeypatch.setattr(extractor.LLMExtractor, "_call_llm",
                              lambda *_: json.dumps({"nodes": nodes, "edges": [good, *wrong]}))
    result = _cli(world, "extract", str(source), "--api-key", "k", "--pack-id", A)
    text = " ".join(result.output.split())
    assert result.exit_code == 3, result.output
    assert "nodes=3 attempted (0 not stored) edges=4 attempted (3 not stored) errors=0" in text


def test_the_extraction_prints_each_warning_once(world):  # noqa: F811
    nodes = [SimpleNamespace(**_item(key, space)) for key, space in (("x-lever", "lever"), ("o-0", "outcome"), ("o-1", "outcome"))]
    edges = [SimpleNamespace(**_body("lever", "raises", "outcome", key, method="model_extraction")) for key in ("o-0", "o-1")]
    source = world.root.parent / "note.md"
    source.write_text("text", encoding="utf-8")
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    world.monkeypatch.setattr(extractor.LLMExtractor, "extract_from_file",
                              lambda *_: SimpleNamespace(nodes=nodes, edges=edges, errors=[]))
    result = _cli(world, "extract", str(source), "--api-key", "k", "--pack-id", A)
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert text.count("no valid evidence_ids") == 1
    assert "edge x-lever→o-0: `lever raises outcome`" in text and "(2 edges)" in text


# ───────────────────── 포크 ─────────────────────


def _edges_of(forked, relation):
    return [json.loads(row[0]) for row in forked.run(
        "graph", "SELECT properties FROM graph_edges WHERE relation = ? ORDER BY rowid", (relation,))]


@pytest.mark.parametrize("layout", ["single", "five"])
def test_a_fork_points_to_its_own_evidence(layout, tmp_path, monkeypatch):
    """사본의 노드로 있는 id만 바꾼다. 원문만 있는 id와 팩 밖의 id는 그대로 두고, 이 팩의 옛 id만 센다(#1171)."""
    only_text = "t" * (SOURCE_NODE_ID_BUDGET + 1)  # 이보다 긴 id의 원문은 노드가 되지 않는다(#74)
    forked = World(layout, tmp_path, monkeypatch).open()
    named = _item("named", "concept")
    named["properties"]["evidence_ids"] = ["ev"]
    forked.call("pack_create", title=A, pack_id=A, nodes=[*NODES, named], edges=[
        _body("concept", "predicts", "outcome", "o-1", evidence_ids=["ev"])])
    forked.call("pack_ingest", pack_id=A, text="only a source", source_id=only_text, text_as_node=False)
    before = forked.call("pack_fork", pack_id=A, title="before")
    forked.call("ontology_add_edge", pack_id=A, **_body(
        "lever", "raises", "outcome", "o-0", method="experiment", evidence_ids=["ev", only_text, "elsewhere"]))
    forked.call("ontology_add_edge", pack_id=A, **_body("lever", "raises", "outcome", "o-1", evidence_ids="ev"))
    after = forked.call("pack_fork", pack_id=A, title="after")
    forked.close()
    assert (before["status"], after["status"]) == ("ok", "ok"), (before, after)
    # 노드와 predicts 엣지의 "ev" 둘은 늘 남는다. 더한 엣지에서는 원문만 있는 id와 목록이 아닌 "ev"가 남는다.
    assert before["unverified_refs_by_property"] == {"evidence_ids": 2}, before
    assert after["unverified_refs_by_property"] == {"evidence_ids": 4}, after
    assert forked.run("graph", "SELECT 1 FROM graph_nodes WHERE node_id = ?", (only_text,)) == []
    first, second, *copied = _edges_of(forked, "raises")
    assert (first["evidence_ids"], second["evidence_ids"]) == (["ev", only_text, "elsewhere"], "ev")
    [new, kept] = sorted((props["evidence_ids"] for props in copied), key=lambda value: isinstance(value, str))
    assert kept == "ev" and new[1:] == [only_text, "elsewhere"] and new[0] != "ev"
    evidence = {row[0] for row in forked.run("graph", "SELECT node_id FROM graph_nodes WHERE node_type = 'Evidence'")}
    assert {"ev", new[0]} <= evidence
    # 인과가 아닌 엣지와 노드의 같은 이름은 그대로다.
    assert [props["evidence_ids"] for props in _edges_of(forked, "predicts")] == [["ev"]] * 3
    nodes = forked.run("graph", "SELECT json_extract(properties, '$.evidence_ids') FROM graph_nodes "
                                "WHERE json_extract(properties, '$.name') = 'named'")
    assert nodes == [('["ev"]',)] * 3
    check = forked.audit()["checks"]["causal_evidence_missing"]
    assert (check["count"], check["samples"]) == (2, [only_text])


def test_a_fork_that_keeps_an_old_evidence_id_is_not_ready(tmp_path, monkeypatch):
    """베낀 뒤의 확인이 바뀌지 않은 근거 id를 찾는다."""
    from opencrab.mcp.tools import pack_fork
    from opencrab.pack import fork as fork_mod

    forked = World("single", tmp_path, monkeypatch).open()
    forked.call("pack_create", title=A, pack_id=A, nodes=NODES, edges=[_body("lever", "raises", "outcome", "o-0", **BOTH)])
    monkeypatch.setattr(fork_mod, "remap_evidence_ids", lambda props, _mapping, _nodes: dict(props))
    with principal_scope(forked.principal):
        answer = pack_fork(pack_id=A, title="fork")
    forked.close()
    assert "error" in answer or answer.get("status") == "partial", answer
    assert "evidence_ids has" in json.dumps(answer)


@pytest.mark.parametrize("value,want", [
    (["a", "b"], ["a~1", "b~1"]), (["a", "x", "s"], ["a~1", "x", "s"]), ([], []),
    (["a", 3], ["a", 3]), (["a", ""], ["a", ""]), ("a", "a"), ("", ""), (None, None),
])
def test_a_fork_rewrites_each_id_of_a_copied_node(value, want):
    got = remap_evidence_ids({"evidence_ids": value}, {"a": "a~1", "b": "b~1", "s": "s~1"}, {"a", "b"})
    assert got == {"evidence_ids": want}


# ───────────────────── 판본 ─────────────────────


@pytest.fixture
def versioned(tmp_path, monkeypatch):
    e = ReadEnv(tmp_path / "store", monkeypatch)
    yield e
    e.shutdown()


def _concept(logical_id, *edges, version_key="rev1", body="text", space="concept", node_type="Concept", **extra):
    item = law_item(logical_id, version_key, body=body, edges=list(edges), **extra)
    item["target"] |= {"space": space, "node_type": node_type}
    item["content"]["node_type"] = node_type
    return item


def _influences(to_id, **props):
    return {"relation": "influences", "to_id": to_id, "properties": props}


def test_the_versions_of_a_pack_are_counted_and_read_too(versioned, tmp_path):
    env, build = versioned, {"id": "build-1", "built_at": "2026-12-01T00:00:00Z"}
    lines = [
        {"build": build, "items": [
            _concept("a", _influences("b"), {"relation": "related_to", "to_id": "b", "properties": {}}, valid_to="2026-07-01"),
            _concept("b"), _concept("ev", space="evidence", node_type="Evidence")]},
        {"build": build, "items": [_concept("a", _influences("b", method="experiment", evidence_ids=["ev"]),
                                            version_key="rev2", valid_from="2026-07-01")]},
    ]
    folder = tmp_path / "graded"
    folder.mkdir()
    (folder / "versions.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    nodes = [_node("l", "lever"), _node("o", "outcome")]
    graded = _grade(tmp_path, nodes, [_edge("l", "o", "RAISES", **BOTH)])
    with principal_scope(env.principal):
        report = load_versions(PACK, folder / "versions.jsonl", graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql)
    assert report["stopped"] is None, report

    [influences, raises] = graded["causal_edges"]
    assert raises["relation"] == "lever raises outcome"
    sample = influences.pop("sample")
    assert sample.startswith("vrev:") and sample.endswith(" -[influences]-> b")
    assert influences == {"relation": "concept influences concept", "edges": 2, "without_method": 1, "without_evidence_ids": 1}
    checks = audit.audit_store(audit._Store(env.conn, env.conn, env.conn, None), PACK)["checks"]
    assert checks["causal_basis_missing"]["relations"] == [{**influences, "sample": sample}]
    assert (checks["causal_basis_missing"]["count"], checks["causal_evidence_missing"]["count"]) == (1, 0)

    def edges(valid_at):
        out = env.call(mode="as_of", logical_ids=["a"], valid_at=valid_at, expand="content_edges")
        return {row["relation"]: row.get("basis_missing") for row in out["items"] if row["row"] == "edge"}

    assert edges("2026-02-01") == {"influences": ["method", "evidence_ids"], "related_to": None}
    assert edges("2026-08-01") == {"influences": None}


@pytest.mark.parametrize("lines", [
    [], ["not json"], [{"build": {"id": "b"}, "items": []}], [b"\xff\xfe"],
    [{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": [_concept("\ud800")]}],
    ['{"build": ' + "[" * 100_000 + "]" * 100_000 + "}"],
    [{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": [{"op": "record"}]}],
])
def test_a_versions_file_that_the_load_refuses_adds_nothing(tmp_path, lines):
    folder = tmp_path / "graded"
    folder.mkdir()
    (folder / "versions.jsonl").write_bytes(b"".join(
        line if isinstance(line, bytes) else ((line if isinstance(line, str) else json.dumps(line)) + "\n").encode()
        for line in lines))
    assert _grade(tmp_path, [_node("l", "lever")], [])["causal_edges"] == []


def test_a_fork_counts_the_old_ids_of_a_revision(versioned):
    env = versioned
    env.record(batch(_concept("a", _influences("b", evidence_ids=["b", "gone"])), _concept("b")))
    first = fork(env, PACK)
    assert first["unverified_refs_by_property"] == {"evidence_ids": 1}, first
    env.record(batch(_concept("c", _influences("b")), _concept("d", {
        "relation": "related_to", "to_id": "b", "properties": {"evidence_ids": ["b"], "of": {"at": "a"}}})))
    assert fork(env, PACK)["unverified_refs_by_property"] == {"evidence_ids": 2, "of": 1}


# ───────────────────── 그대로인 것 ─────────────────────


def test_two_labels_of_one_relation_are_one_edge(load):  # noqa: F811
    """둘째 행은 원라벨이 달라 거부된다. 적재 전 검사도 엣지 하나로 센다."""
    nodes = [_node("l", "lever"), _node("o", "outcome")]
    edges = [_edge("l", "o", "AFFECTS", **BOTH), _edge("l", "o", "INFLUENCES")]
    count, _nodes = count_rows(nodes, edges)
    assert [(row["edges"], row["without_method"]) for row in count.basis.report()] == [(1, 0)]
    assert load.nodes(nodes) == (2, 0, 0) and load.edges(edges) == (1, 0, 1)
    assert _stored(load)["l", "affects", "o"]["evidence_ids"] == ["ev"]


def test_the_stored_edges_do_not_change(load):  # noqa: F811
    """방법과 근거를 적지 않은 팩을 다시 적재하면 모두 그대로다."""
    nodes = [_node("l", "lever"), _node("o", "outcome")]
    assert load.nodes(nodes) == (2, 0, 0) and load.edges([_edge("l", "o", "RAISES")]) == (1, 0, 0)
    before = _stored(load)
    assert load.edges([_edge("l", "o", "RAISES")]) == (1, 0, 0) and _stored(load) == before
    assert not {"method", "evidence_ids"} & set(before["l", "raises", "o"])


@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
@pytest.mark.parametrize("start, relation, end", [("concept", "influences", "concept"), ("lever", "raises", "outcome")])
def test_version_warnings_cover_the_batch_and_repeat(versioned, entry, start, relation, end):
    from tests._version_entry import ADAPTERS

    def node(key, space, *edges):
        item = _concept(key, *edges, space=space, node_type=TYPES[space])
        for part in ("target", "content"):
            item[part]["properties"]["name"] = key
        return item

    env = versioned
    env.record(batch(node("stored", end)))
    edges = [{"relation": relation, "to_id": key, "properties": {}} for key in ("later", "stored")]
    data = batch(node("a", start, *edges), node("later", end))
    before = env.counts()
    preview = ADAPTERS[entry](env, {**data, "dry_run": True})
    assert env.counts() == before
    first = ADAPTERS[entry](env, data)
    after = env.counts()
    assert after["graph_edges"] == before["graph_edges"] + 2
    repeated = ADAPTERS[entry](env, data)
    assert repeated["seq"] is None and env.counts() == after
    source = first["items"][0]["content_id"]
    edge = causal.edge_text(source, relation, "later")
    message = causal.warning(start, relation, end, ["method", "evidence_ids"])
    assert preview["warnings"] == first["warnings"] == repeated["warnings"] == [f"{edge}: {message} (2 edges)"]
    assert "warnings" not in env.direct(data, channel="loader")
    assert "warnings" not in env.direct(batch({**data["items"][0], "content": {"content_id": source}}), channel=entry)


def test_version_edge_to_an_inline_revision_and_edges_without_warnings(versioned):
    env = versioned
    target = _concept("b")
    revision = env.direct(batch(target, dry_run=True))["items"][0]["content_id"]
    data = batch(_concept("a", _influences(revision, method="experiment")), target)
    answer = env.direct(data, channel="mcp")
    [warning] = answer["warnings"]
    assert revision in warning and "no valid evidence_ids" in warning and "no valid method" not in warning
    other = {"relation": "related_to", "to_id": "b", "properties": {}}
    clean = batch(_concept("c", _influences("b", **BOTH), other))
    assert "warnings" not in env.direct(clean, channel="rest")
