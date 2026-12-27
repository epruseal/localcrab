"""관계의 요구를 유형 스키마 한 곳에 선언한다 (#1093).

선언 하나를 적재 전 검사, ``packs audit``과 단건 쓰기가 함께 읽는다. 합성 자료와 가짜 임베딩만 쓴다.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from opencrab.auth import principal_scope
from opencrab.grammar.manifest import NODE_TYPE_SPACE
from opencrab.grammar.requirements import parse_requirement, requirements_of
from opencrab.pack import audit, load
from opencrab.pack.build import Pack
from opencrab.pack.gates.relations import RequirementCount, count_rows
from opencrab.pack.gates.score import grade_pack
from opencrab.pack.ownership import in_open_unit
from opencrab.pack.write_gate import RelationLimitError
from opencrab.schemas import loader, pack_registry
from tests._pack_dates_env import DatesEnv, store_edge
from tests._version_env import OTHER, PACK
from tests._version_pg_env import PG_URL
from tests.test_cli_bundle_1057 import _cli, world  # noqa: F401 -- world is a fixture
from tests.test_grammar_meanings_1089 import with_stores
from tests.test_issue644_rest_request_input import api, data_dir, rest  # noqa: F401 -- fixtures
from tests.test_pack_audit import A, World
from tests.test_query_text_1068 import _call, _node
from tests.test_query_text_1068 import env as search_env  # noqa: F401 -- fixture

needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
LAYOUTS = ["single", "five", pytest.param("pg", marks=needs_pg), pytest.param("pg-unit", marks=needs_pg)]


@pytest.fixture(autouse=True)
def declare(tmp_path, monkeypatch):
    """시험이 바꿀 수 있는 스키마 사본. 부르면 한 유형의 ``relations``를 바꾼다."""
    folder = tmp_path / "schema-types"
    shutil.copytree(loader.SCHEMAS_DIR, folder)
    monkeypatch.setattr(loader, "SCHEMAS_DIR", folder)
    monkeypatch.setattr(loader, "installed_dir", lambda: tmp_path / "installed" / "types")

    def change(node_type, *items):
        path = folder / f"{node_type}.yaml"
        schema = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {
            "type": node_type, "space": NODE_TYPE_SPACE[node_type], "properties": {}}
        path.write_text(yaml.safe_dump({**schema, "relations": list(items)}), encoding="utf-8")
        loader._parse.cache_clear()

    yield change
    loader._parse.cache_clear()


@pytest.fixture(params=LAYOUTS)
def env(request, tmp_path, monkeypatch):
    e = DatesEnv(request.param, tmp_path / "store", monkeypatch)
    yield e
    e.close()


def supports(**limits):
    return {"relation": "supports", "direction": "in", "space": "evidence", **limits}


# ───────────────────── 적재 전과 뒤 ─────────────────────


def _row(key, space, node_type, **extra):
    return {"id": key, "space": space, "node_type": node_type, "label": key, "properties": {}, **extra}


def _link(source, label, target):
    return {"id": f"{source} {label} {target}", "source_id": source, "target_id": target, "label": label}


NODES = [
    _row("ev-1", "evidence", "Evidence"), _row("ev-2", "evidence", "LogEntry"), _row("topic", "concept", "Topic"),
    *(_row(f"c-{name}", "claim", "Claim") for name in ("turned", "direct", "twice", "topic", "against", "none")),
    _row("c-odd", "claim", "Observation"),  # 문법에 없는 유형은 Claim으로 저장된다
    *(_row(f"p-{name}", "policy", "Policy") for name in ("cites", "supports", "none")),
    *(_row(f"k-{name}", "outcome", "KPI") for name in ("ok", "none")),
    *(_row(f"l-{name}", "lever", "Lever") for name in ("ok", "none")),
]
EDGES = [
    _link("c-turned", "EVIDENCED_BY", "ev-1"),  # 적재할 때 뒤집힌다
    _link("ev-1", "supports", "c-direct"),
    _link("c-twice", "SUPPORTS", "ev-1"), _link("ev-2", "SUPPORTS", "c-twice"), _link("c-twice", "SUPPORTS", "ev-1"),
    _link("c-topic", "ABOUT", "topic"), _link("ev-1", "CONTRADICTS", "c-against"),
    _link("p-cites", "CITES", "ev-1"), _link("p-supports", "SUPPORTED_BY", "ev-2"),
    _link("k-ok", "SUPPORTS", "ev-1"), _link("l-ok", "EVIDENCED_BY", "ev-2"),
]
UNMET = {"Claim": ["c-against", "c-none", "c-odd", "c-topic"], "KPI": ["k-none"], "Lever": ["l-none"],
         "Policy": ["p-none"]}


def _plain(report):
    return {(r["node_type"], r["requires"]): (r["nodes"], r["unmet"], sorted(r["samples"])) for r in report}


def _before(nodes, edges):
    count, stored = count_rows(nodes, edges)
    for node_id, node_type, _space in stored.values():
        count.judge(node_id, node_type)
    return _plain(count.report())


def _audited(env, pack=PACK, statements=None):
    """저장소 파일을 읽는 진단의 답."""
    paths = env._base.paths
    with contextlib.ExitStack() as stack:
        conns = {role: stack.enter_context(contextlib.closing(sqlite3.connect(paths[role])))
                 for role in ("graph", "doc", "registry")}
        if statements is not None:
            conns["graph"].set_trace_callback(statements.append)
        return audit.audit_store(audit._Store(conns["graph"], conns["doc"], conns["registry"], None), pack)


def _after(env, pack=PACK):
    return _plain(_audited(env, pack)["checks"]["relation_requirement"]["requirements"])


def _load(env, nodes=NODES, edges=EDGES):
    assert tuple(env.load_nodes(nodes, incremental=False)) == (len(nodes), 0, 0)
    assert tuple(env.load_edges(edges, {})) == (len(edges), 0, 0)


@pytest.mark.parametrize("env", ["single", "five"], indirect=True)
@pytest.mark.parametrize("target", ["e", "d"])
@pytest.mark.parametrize("edge_first", [True, False])
def test_policy_contradiction_survives_build_grade_and_load(tmp_path, env, declare, target, edge_first):
    """반박을 요구하는 시험용 규칙을 더한다. 반박은 정책의 지지 요건을 채우지 않는다."""
    declare("Policy", {"relation": ["cites", "supports"], "direction": "out", "space": "evidence", "min": 1},
            {"relation": "contradicts", "direction": "in", "space": "evidence", "min": 1})
    pack = Pack(PACK, "합성 정책", out_root=tmp_path)
    pack.node("p", "정책", "Policy", "policy")
    pack.node("d", "자료", "Document", "resource")
    if edge_first:
        pack.edge("p", target, "contradicts")
    pack.ev("e", "d", "근거", "본문")
    if not edge_first:
        pack.edge("p", target, "contradicts")
    pack.save()
    expected = {("d", "contains", "e"), ("e", "contradicts", "p")}
    assert {(e["source_id"], e["label"], e["target_id"]) for e in pack.edges} == expected
    grade = grade_pack(pack.out)
    assert grade["counts"] == {"nodes": 3, "edges": 2, "chunks": 1}
    assert _plain(grade["relations"]) == {
        ("Policy", "at least 1 contradicts from evidence"): (1, 0, []),
        ("Policy", "at least 1 cites or supports to evidence"): (1, 1, ["p"]),
    }
    before = env.live()["edges"]
    with principal_scope(env.principal):
        ids = {}
        assert load.load_nodes(PACK, pack.out / "nodes.jsonl", env.builder, ids) == (3, 0, 0)
        assert load.load_edges(PACK, pack.out / "edges.jsonl", env.builder, ids) == (2, 0, 0)
        assert load.load_chunks(PACK, pack.out / "chunks.jsonl", env.vec, env.docs, sql=env.sql) == (1, 0)
    assert env.live()["edges"] - before == expected
    assert _after(env) == _plain(grade["relations"])


@pytest.mark.parametrize("env", ["single", "five"], indirect=True)
def test_the_file_and_the_loaded_pack_give_the_same_nodes(env, declare):
    before = _before(NODES, EDGES)
    assert {node_type: samples for (node_type, _), (_, _, samples) in before.items()} == UNMET
    _load(env)
    assert _after(env) == before
    assert _after(env, None) == before

    # 선언 하나를 바꾸면 두 곳이 함께 바뀐다.
    declare("Claim", supports(max=1), {"relation": "describes", "direction": "out", "space": "concept", "min": 1})
    declare("Policy")
    changed = _before(NODES, EDGES)
    assert changed == _after(env) != before
    claims = {requires: samples for (node_type, requires), (_, _, samples) in changed.items() if node_type == "Claim"}
    assert claims["at most 1 supports from evidence"] == ["c-twice"]
    assert "c-topic" not in claims["at least 1 describes to concept"] and len(claims) == 2
    assert not any(node_type == "Policy" for node_type, _ in changed)


@pytest.mark.parametrize("env", ["single", "five"], indirect=True)
def test_evidence_of_another_pack_does_not_count(env):
    _load(env)
    before = _after(env)
    env.raw(lambda: env.graph.upsert_node("Evidence", "far", {"pack_id": OTHER, "title": "far"}, "evidence"), pack=OTHER)
    env.raw(lambda: env.graph.upsert_node("Claim", "far-c", {"pack_id": OTHER, "statement": "c"}, "claim"), pack=OTHER)
    for owner, evidence, claim in ((PACK, "far", "c-none"), (OTHER, "far", "c-odd"), (OTHER, "ev-1", "c-topic")):
        store_edge(env, ("Evidence", evidence), "supports", ("Claim", claim), {"pack_id": owner})
    assert _after(env) == before
    whole = _audited(env, None)["packs_with_findings"]
    assert whole[OTHER]["relation_requirement"] == 1
    assert whole[PACK]["relation_requirement"] == _audited(env)["checks"]["relation_requirement"]["count"] == 7


@pytest.mark.parametrize("env", ["single"], indirect=True)
def test_an_installed_type_is_judged_too(env):
    pack_registry.install_pack("legal")
    nodes = [_row("duty", "policy", "Obligation", properties={"name": "duty"})]
    _load(env, nodes, [])
    assert _after(env) == _before(nodes, []) == {
        ("Obligation", "at least 1 cites or supports to evidence"): (1, 1, ["duty"])}

    # 필수 속성이 없는 근거는 적재기가 버린다. 라벨이 있으면 적재기가 그것을 이름으로 채운다.
    cited = [_link("duty", "CITES", "clause")]
    for given, unmet in (({"properties": {"name": "clause"}}, 0), ({"label": "clause"}, 0), ({}, 1)):
        clause = _row("clause", "evidence", "Clause", **{"label": ""} | given)
        assert [found[1] for found in _before([*nodes, clause], cited).values()] == [unmet]


@pytest.mark.parametrize("env", ["single", "five"], indirect=True)
def test_the_loader_adds_the_owner_before_it_checks_the_type(env, declare):
    declare("LogEntry")
    path = loader.SCHEMAS_DIR / "LogEntry.yaml"
    schema = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema["properties"] = {"owner_id": {"type": "string", "required": True}}
    path.write_text(yaml.safe_dump(schema), encoding="utf-8")
    loader._parse.cache_clear()
    nodes, edges = [_row("log", "evidence", "LogEntry"), _row("c", "claim", "Claim")], [_link("log", "SUPPORTS", "c")]
    _load(env, nodes, edges)
    assert _after(env) == _before(nodes, edges) == {("Claim", "at least 1 supports from evidence"): (1, 0, [])}


@pytest.mark.parametrize("row,edge", [
    ({"id": []}, None),
    ({"id": 5}, None),
    ({"id": ""}, None),
    ({"id": "vrev:1"}, None),
    ({"properties": {"node_digest": "x"}}, None),
    ({"space": "nowhere"}, None),
    ({"properties": 7}, None),
    ({"properties": {"space": 5}}, None),
    (None, {"label": "RELATES_TO"}),
    (None, {"label": 5}),
    (None, {"properties": {"from_id": "c"}}),   # 저장소가 뒤집힌 끝점과 견주어 거부한다
    (None, {"properties": {"property_decode_error": True}}),
    (None, {"properties": {"edge_key": "x"}}),
    (None, {"target_id": "gone"}),
    (None, {"target_id": ["e"]}),
    (None, 3),
])
def test_a_row_that_the_loader_refuses_is_no_evidence(row, edge):
    nodes = [_row("c", "claim", "Claim"), _row("e", "evidence", "Evidence")]
    link = _link("c", "EVIDENCED_BY", "e")
    assert _before(nodes, [link]) == {("Claim", "at least 1 supports from evidence"): (1, 0, [])}
    if row is not None:
        nodes[1] |= row
        link["target_id"] = nodes[1]["id"]
    else:
        link = edge if not isinstance(edge, dict) else link | edge
    assert _before([*nodes, "not a row"], [link]) == {("Claim", "at least 1 supports from evidence"): (1, 1, ["c"])}


def test_the_same_edge_twice_is_one_edge(declare):
    declare("Claim", supports(max=1))
    nodes = [_row("c", "claim", "Claim"), _row("e", "evidence", "Evidence")]
    edges = [_link("c", "EVIDENCED_BY", "e"), _link("e", "SUPPORTS", "c")]
    assert _before(nodes, edges) == {("Claim", "at most 1 supports from evidence"): (1, 0, [])}


def test_only_the_named_direction_and_space_count(declare):
    declare("Document", {"relation": "cites", "direction": "out", "space": "resource", "min": 1})
    declare("Evidence", {"relation": "mentions", "direction": "out", "space": "concept", "min": 1})
    nodes = [_row("a", "resource", "Document"), _row("b", "resource", "Document"), _row("org", "subject", "Org"),
             _row("e", "evidence", "Evidence"), _row("f", "evidence", "Evidence"), _row("topic", "concept", "Topic")]
    edges = [_link("a", "CITES", "b"), _link("e", "MENTIONS", "org"), _link("f", "MENTIONS", "topic")]
    assert _before(nodes, edges) == {("Document", "at least 1 cites to resource"): (2, 1, ["b"]),
                                     ("Evidence", "at least 1 mentions to concept"): (2, 1, ["e"])}


def test_the_rows_of_the_store_itself_are_not_judged():
    count = RequirementCount()
    evidence = ("e", "Evidence", "evidence")
    count.add_edge("supports", ("dataset:p", "Dataset", "evidence"), ("c", "Claim", "claim"))
    assert count.judge("dataset:p", "Dataset") == []
    for own in ("vrev:1", "ver:1", "evt:1"):
        count.add_edge("supports", evidence, (own, "Claim", "claim"))
        count.add_edge("supports", (own, "Evidence", "evidence"), ("c", "Claim", "claim"))
        assert (count.unmet(own, "Claim"), count.judge(own, "Claim")) == ([], [])
    assert count.report() == []
    assert [str(rule) for rule in count.judge("c", "Claim")] == ["at least 1 supports from evidence"]
    count.add_edge("supports", evidence, ("c", "Claim", "claim"))
    assert count.unmet("c", "Claim") == []
    # 앵커와 같은 꼴의 id를 가진 다른 유형은 보통 노드다(#1090).
    assert [str(rule) for rule in count.unmet("dataset:c", "Claim")] == ["at least 1 supports from evidence"]


@pytest.mark.parametrize("env", ["single", "five"], indirect=True)
def test_a_node_that_fails_two_requirements_is_one_finding(env, declare):
    declare("Claim", supports(min=1), {"relation": "contradicts", "direction": "in", "space": "evidence", "min": 1})
    _load(env, [_row("c", "claim", "Claim")], [])
    check = _audited(env)["checks"]["relation_requirement"]
    assert (check["count"], check["samples"], [r["unmet"] for r in check["requirements"]]) == (1, ["c"], [1, 1])


def test_the_caller_chooses_the_nodes_that_it_judges():
    count, stored = count_rows(NODES, EDGES)
    assert count.judge(*stored["c-none"][:2]) and not count.judge(*stored["c-direct"][:2])
    assert _plain(count.report()) == {("Claim", "at least 1 supports from evidence"): (2, 1, ["c-none"])}


@pytest.mark.parametrize("env", ["single"], indirect=True)
def test_more_declarations_do_not_read_the_edges_again(env, declare):
    _load(env)

    def reads():
        statements = []
        out = _audited(env, statements=statements)
        return ([s for s in statements if "FROM graph_edges" in s], [s for s in statements if "node_type IN" in s],
                len(out["checks"]["relation_requirement"]["requirements"]))

    usual = reads()
    for node_type in ("Claim", "Policy", "Outcome", "Lever"):
        declare(node_type)
    none = reads()
    declare("Evidence", {"relation": ["supports", "contradicts"], "direction": "out", "space": "claim", "min": 1},
            {"relation": "mentions", "direction": "out", "space": "concept", "max": 3})
    declare("Claim", supports(min=1, max=2), {"relation": "describes", "direction": "out", "space": "concept", "min": 1})
    many = reads()
    assert len(usual[0]) == len(none[0]) == len(many[0]) > 0
    assert len(usual[1]) == len(none[1]) == len(many[1]) == 1
    # evidence의 세 유형(고정물의 원문이 만든 TextUnit까지)과 Claim이 둘씩이다
    assert (usual[2], none[2], many[2]) == (4, 0, 8)


# ───────────────────── 채점 ─────────────────────


def _grade(tmp_path, nodes, edges):
    folder = tmp_path / "graded"
    folder.mkdir(exist_ok=True)
    for name, rows in (("nodes", nodes), ("edges", edges)):
        (folder / f"{name}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return grade_pack(folder)


def test_the_score_reads_the_declaration(tmp_path, declare):
    result = _grade(tmp_path, NODES, EDGES)
    assert _plain(result["relations"]) == _before(NODES, EDGES)
    assert "(7/14 = 50%)" in result["report"][3]
    assert any("Claim at least 1 supports from evidence 4/7" in line for line in result["report"])

    declare("Policy", {"relation": "scopes", "direction": "out", "space": "concept", "min": 1})
    declare("Lever", {"relation": "evidenced_by", "direction": "out", "space": "evidence", "max": 1})
    assert "(4/9 = 44%)" in _grade(tmp_path, NODES, EDGES)["report"][3]


def test_a_row_without_a_space_is_the_concept_that_the_loader_stores(tmp_path, declare):
    declare("Concept", {"relation": "mentions", "direction": "in", "space": "evidence", "min": 1})
    row = _row("k", "concept", "Concept")
    del row["space"]
    result = _grade(tmp_path, [row], [])
    assert _plain(result["relations"]) == _before([row], []) == {
        ("Concept", "at least 1 mentions from evidence"): (1, 1, ["k"])}
    assert "(0/1 = 0%)" in result["report"][3]


def test_a_refused_first_row_cannot_supply_evidence(tmp_path):
    """거부된 id의 둘째 행에 닿는 엣지는 주장의 근거가 아니다."""
    nodes = [_row("e", "resource", "CrawlRun"), _row("e", "evidence", "Evidence"), _row("c", "claim", "Claim")]
    grade = _grade(tmp_path, nodes, [_link("e", "supports", "c")])
    assert grade["sections"]["trace"] == 0
    assert _plain(grade["relations"]) == {("Claim", "at least 1 supports from evidence"): (1, 1, ["c"])}


def test_the_score_counts_what_the_loader_stores(tmp_path):
    """방향을 바로 적은 근거는 세고, 적재기가 버리는 엣지는 세지 않는다."""
    nodes = [_row("ev-1", "evidence", "Evidence"), _row("c", "claim", "Claim"), _row("p", "policy", "Policy")]
    assert _grade(tmp_path, nodes, [_link("ev-1", "SUPPORTS", "c")])["sections"]["trace"] == 11
    assert _grade(tmp_path, nodes, [_link("p", "EVIDENCED_BY", "ev-1")])["sections"]["trace"] == 0
    refused = _row("c2", "claim", "Claim", properties={"node_digest": "x"})  # 저장되지 않는 노드는 채운 것이 아니다
    own = [_row("vrev:1", "claim", "Claim")]  # 판정하지 않는 노드는 분모에도 없다
    links = [_link("ev-1", "SUPPORTS", key) for key in ("c", "c2", "vrev:1")]
    assert "(1/2 = 50%)" in _grade(tmp_path, [*nodes[:2], refused, *own], links)["report"][3]
    nodes[0]["node_type"] = "TextUnit"  # 근거로 저장된다(#1140)
    assert _grade(tmp_path, nodes, [_link("ev-1", "SUPPORTS", "c")])["sections"]["trace"] == 11
    nodes[0]["space"] = "concept"  # 다른 공간에 적은 이 유형은 개념 공간의 Topic으로 저장된다
    assert _grade(tmp_path, nodes, [_link("ev-1", "SUPPORTS", "c")])["sections"]["trace"] == 0


# ───────────────────── 단건 쓰기의 최대 개수 ─────────────────────


def _add(env, key, space, node_type, **props):
    with principal_scope(env.principal):
        env.builder.add_node(space, node_type, key, props, pack_id=PACK)


def _support(env, evidence, claim="c", **kwargs):
    with principal_scope(env.principal):
        return env.builder.add_edge("evidence", evidence, "supports", "claim", claim, pack_id=PACK, **kwargs)


def _supported(env, claim="c"):
    return sorted(e["source_props"]["id"] for e in env.graph.export_edges()
                  if (e["relation"], e["target_props"]["id"]) == ("supports", claim))


@pytest.fixture
def two_sources(env):
    for key in ("ev-1", "ev-2", "ev-3"):
        _add(env, key, "evidence", "Evidence", title=key)
    _add(env, "c", "claim", "Claim", statement="c")
    return env


def test_a_new_edge_over_the_maximum_is_refused(two_sources, declare):
    env = two_sources
    declare("Claim", supports(max=1, severity="reject"))
    assert "warnings" not in _support(env, "ev-1")
    assert "warnings" not in _support(env, "ev-1")  # 같은 엣지는 개수를 늘리지 않는다
    with pytest.raises(RelationLimitError) as refused:
        _support(env, "ev-2")
    assert str(refused.value) == ("edge not written: a Claim has at most 1 supports from evidence, "
                                  "and node 'c' has 1 already")
    assert _supported(env) == ["ev-1"]
    with principal_scope(env.principal):  # 다른 관계와 다른 노드는 막지 않는다
        env.builder.add_edge("evidence", "ev-2", "contradicts", "claim", "c", pack_id=PACK)
    _add(env, "c2", "claim", "Claim", statement="c2")
    _support(env, "ev-1", "c2")


def test_a_warning_goes_with_the_stored_edge(two_sources, declare):
    env = two_sources
    declare("Claim", supports(max=1))
    _support(env, "ev-1")
    written = _support(env, "ev-2")
    assert written["warnings"] == ["a Claim has at most 1 supports from evidence, and node 'c' has 1 already"]
    assert (written["stores"]["graph"], _supported(env)) == ("ok", ["ev-1", "ev-2"])
    assert "warnings" not in _support(env, "ev-1")


def test_the_maximum_holds_at_the_other_end(two_sources, declare):
    env = two_sources
    _add(env, "c2", "claim", "Claim", statement="c2")
    declare("Evidence", {"relation": "supports", "direction": "out", "space": "claim", "max": 1, "severity": "reject"})
    _support(env, "ev-1")
    with pytest.raises(RelationLimitError, match="a Evidence has at most 1 supports to claim, and node 'ev-1'"):
        _support(env, "ev-1", "c2")


def test_the_rows_of_the_store_itself_do_not_count_toward_the_maximum(two_sources, declare):
    env = two_sources
    declare("Claim", supports(max=1, severity="reject"))
    env.raw(lambda: env.graph.upsert_node("Claim", "vrev:2", {"pack_id": PACK, "statement": "x"}, "claim"))
    for own, kind in (("vrev:1", "Evidence"), ("dataset:own", "Dataset")):
        env.raw(lambda key=own, kind=kind: env.graph.upsert_node(kind, key, {"pack_id": PACK, "title": key}, "evidence"))
        env.raw(lambda key=own, kind=kind: env.graph.upsert_edge(kind, key, "supports", "Claim", "c", {"pack_id": PACK}))
    _support(env, "ev-1")
    with pytest.raises(RelationLimitError, match="has 1 already"):
        _support(env, "ev-2")
    _support(env, "dataset:own", "vrev:2")
    for evidence in ("ev-1", "ev-2"):  # 개정본 자신도 판정하지 않는다
        _support(env, evidence, "vrev:2")
    declare("Evidence", {"relation": "supports", "direction": "out", "space": "claim", "max": 1, "severity": "reject"})
    declare("Claim")
    _support(env, "ev-3")
    _support(env, "ev-3", "vrev:2")
    _add(env, "c2", "claim", "Claim", statement="c2")
    with pytest.raises(RelationLimitError, match="node 'ev-3' has 1 already"):
        _support(env, "ev-3", "c2")


def test_a_write_that_is_rolled_back_has_no_warning(two_sources, declare, monkeypatch):
    env = two_sources
    declare("Claim", supports(max=1))
    _support(env, "ev-1")

    def fail(*_args, **_kwargs):
        if env.atomic:  # 감사 기록을 쓰다가 묶음을 잃는다(#822).
            (getattr(env.graph, "_pg_uow", None) or env.sql.shared_file).mark_rollback_only()
        raise RuntimeError("audit")

    monkeypatch.setattr(env.docs, "log_event", fail)
    written = _support(env, "ev-2")
    assert ("warnings" in written, written["stores"]["graph"]) == (
        (False, "error: rolled back") if env.atomic else (True, "ok"))


@pytest.mark.parametrize("owner", [[], {}])
def test_an_end_node_whose_owner_is_an_empty_value_is_still_linked(two_sources, owner):
    env = two_sources
    if env.layout == "single":
        pytest.skip("이 저장소는 이런 노드를 새로 받지 않는다")
    env.raw(lambda: env.graph.upsert_node("Evidence", "odd", {"pack_id": owner, "title": "odd"}, "evidence"))
    assert _support(env, "odd")["stores"]["graph"] == "ok"


def test_the_count_is_in_the_unit_of_the_write(two_sources, declare, monkeypatch):
    env, seen = two_sources, []
    declare("Claim", supports(max=1))
    real = env.graph.related_nodes
    monkeypatch.setattr(env.graph, "related_nodes",
                        lambda *a, **k: seen.append(in_open_unit(env.sql)) or real(*a, **k))
    _support(env, "ev-1")
    assert seen == [env.atomic]


def test_other_packs_do_not_count_toward_the_maximum(two_sources, declare):
    env = two_sources
    declare("Claim", supports(max=1, severity="reject"))
    env.raw(lambda: env.graph.upsert_node("Evidence", "far", {"pack_id": OTHER, "title": "far"}, "evidence"), pack=OTHER)
    for evidence in ("far", "ev-3"):
        store_edge(env, ("Evidence", evidence), "supports", ("Claim", "c"), {"pack_id": OTHER})
    _support(env, "ev-1")
    with pytest.raises(RelationLimitError, match="has 1 already"):
        _support(env, "ev-2")


def test_an_incremental_load_can_change_the_other_end(env, declare):
    """적재기는 새 엣지를 쓴 뒤 옛 엣지를 지운다. 거부하면 둘 다 없어진다."""
    declare("Claim", supports(max=1, severity="reject"))
    nodes = [_row("ev-1", "evidence", "Evidence"), _row("ev-2", "evidence", "Evidence"), _row("c", "claim", "Claim")]
    _load(env, nodes, [_link("c", "EVIDENCED_BY", "ev-1")])
    assert tuple(env.load_edges([_link("c", "EVIDENCED_BY", "ev-2")], {})) == (1, 0, 0)
    assert _supported(env) == ["ev-1", "ev-2"]
    env.finalize(drop_edges=[("ev-1", "supports", "c")])
    assert _supported(env) == ["ev-2"]


@pytest.mark.parametrize("layout", ["single", "five"])
def test_a_fork_copies_the_edges_over_the_maximum(layout, tmp_path, monkeypatch, declare):
    forked = World(layout, tmp_path, monkeypatch).open()
    ends = [{"space": "evidence", "node_type": "Evidence", "node_id": key, "properties": {"title": key}}
            for key in ("ev-1", "ev-2")]
    ends.append({"space": "claim", "node_type": "Claim", "node_id": "c", "properties": {"statement": "c"}})
    edges = [{"from_space": "evidence", "from_id": key, "relation": "supports", "to_space": "claim", "to_id": "c"}
             for key in ("ev-1", "ev-2")]
    forked.call("pack_create", title=A, pack_id=A, nodes=ends, edges=edges)
    declare("Claim", supports(max=1, severity="reject"))
    forked.call("pack_fork", pack_id=A, title="fork")
    forked.close()
    assert forked.run("graph", "SELECT count(*) FROM graph_edges WHERE relation = 'supports'") == [(4,)]
    assert forked.audit()["checks"]["relation_requirement"]["count"] == 2


def test_todays_declarations_change_no_write(two_sources, monkeypatch):
    env = two_sources
    assert all(rule.max is None and rule.severity == "warn" for t in NODE_TYPE_SPACE for rule in requirements_of(t))
    monkeypatch.setattr(env.graph, "related_nodes", lambda *a, **k: pytest.fail("the write counted edges"))
    assert set(_support(env, "ev-1")) == {"from", "relation", "to", "receipt_id", "receipt_ts", "stores"}


def _supports_body(evidence):
    return {"from_space": "evidence", "from_id": evidence, "relation": "supports", "to_space": "claim", "to_id": "c"}


@with_stores
def test_every_tool_passes_the_warning_and_the_refusal(search_env, declare):  # noqa: F811
    env = search_env
    for key in ("ev-1", "ev-2", "ev-3", "ev-4", "ev-5"):
        _node(env, key, {"title": key}, "evidence", "Evidence")
    _node(env, "c", {"statement": "c"}, "claim", "Claim")
    declare("Claim", supports(max=1))
    text = "a Claim has at most 1 supports from evidence, and node 'c' has {} already"

    def ingest(key):
        return _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[_supports_body(key)])

    def promote(key):
        package = {"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [], "edges": [_supports_body(key)]}
        return _call(env, "harness_promotion_apply", who=env.principal, package=package, pack_id=PACK)

    first = ingest("ev-1")
    assert (first["status"], "warnings" in first) == ("ok", False)
    second = ingest("ev-2")
    assert (second["status"], second["added_edges"], second["warnings"]) == ("ok", 1, [text.format(1)])
    added = _call(env, "ontology_add_edge", who=env.principal, **_supports_body("ev-3"), pack_id=PACK)
    assert added["warnings"] == [text.format(2)]
    assert promote("ev-4")["edge_receipts"][0]["warnings"] == [text.format(3)]
    assert "warnings" not in promote("ev-4")["edge_receipts"][0]

    declare("Claim", supports(max=1, severity="reject"))
    refused = ingest("ev-5")
    assert (refused["status"], refused["added_edges"]) == ("partial", 0)
    assert (refused["retryable"], refused["reject_codes"]) == (False, ["grammar_rejected"])
    assert text.format(4) in refused["edge_errors"][0]
    answer = _call(env, "ontology_add_edge", who=env.principal, **_supports_body("ev-5"), pack_id=PACK)
    assert text.format(4) in answer["error"]
    assert text.format(4) in json.dumps(promote("ev-5")["errors"])


@with_stores
def test_a_new_pack_that_does_not_become_ready_still_shows_the_warning(search_env, declare, monkeypatch):  # noqa: F811
    declare("Claim", supports(max=1))
    monkeypatch.setattr("opencrab.pack.ownership.mark_pack_ready", MagicMock(side_effect=RuntimeError("locked")))
    nodes = [{"space": "evidence", "node_type": "Evidence", "node_id": key, "properties": {"title": key}}
             for key in ("new-1", "new-2")]
    nodes.append({"space": "claim", "node_type": "Claim", "node_id": "new-c", "properties": {"statement": "c"}})
    edges = [{**_supports_body(key), "to_id": "new-c"} for key in ("new-1", "new-2")]
    answer = _call(search_env, "pack_create", who=search_env.principal, title="new", pack_id="new-pack",
                   nodes=nodes, edges=edges)
    assert "error" in answer
    assert answer["warnings"] == ["a Claim has at most 1 supports from evidence, and node 'new-c' has 1 already"]


def test_the_extraction_prints_the_warning(world, declare):  # noqa: F811
    from opencrab.ontology import extractor

    nodes = [SimpleNamespace(space="evidence", node_type="Evidence", node_id=key, properties={"title": key})
             for key in ("ev-1", "ev-2")]
    nodes.append(SimpleNamespace(space="claim", node_type="Claim", node_id="c", properties={"statement": "c"}))
    edges = [SimpleNamespace(**_supports_body(key), properties={}) for key in ("ev-1", "ev-2")]
    declare("Claim", supports(max=1))
    source = world.root.parent / "note.md"
    source.write_text("text", encoding="utf-8")
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    world.monkeypatch.setattr(extractor.LLMExtractor, "extract_from_file",
                              lambda *_: SimpleNamespace(nodes=nodes, edges=edges, errors=[]))
    result = _cli(world, "extract", str(source), "--api-key", "k", "--pack-id", A)
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert text.count("at most 1 supports from evidence, and node 'c' has 1 already") == 1
    assert "edge ev-2→c: a Claim has" in text


def test_the_rest_write_answers_the_same(api, declare):  # noqa: F811
    for key, space, node_type in (("ev-1", "evidence", "Evidence"), ("ev-2", "evidence", "Evidence"),
                                  ("ev-3", "evidence", "Evidence"), ("c", "claim", "Claim")):
        response = api.post("/api/nodes", {"space": space, "node_type": node_type, "node_id": key,
                                           "properties": {"title": key, "statement": key}})
        assert response.status_code == 200, response.text
    declare("Claim", supports(max=1))
    assert "warnings" not in api.post("/api/edges", _supports_body("ev-1")).json()
    assert len(api.post("/api/edges", _supports_body("ev-2")).json()["warnings"]) == 1
    declare("Claim", supports(max=1, severity="reject"))
    response = api.post("/api/edges", _supports_body("ev-3"))
    assert response.status_code == 422 and "has 2 already" in response.text


# ───────────────────── 선언 ─────────────────────


def test_a_type_without_a_section_has_that_of_the_basic_type(declare):
    assert requirements_of("KPI") == requirements_of("Outcome") != ()
    assert requirements_of("Document") == requirements_of("Nope") == ()
    declare("KPI")
    assert requirements_of("KPI") == ()
    pack_registry.install_pack("legal")
    assert requirements_of("Obligation") == requirements_of("Policy") != ()
    declare("Policy")
    assert requirements_of("Obligation") == ()


@pytest.mark.parametrize("change,reason", [
    ({"relation": None}, "relation must be"), ({"relation": []}, "relation must be"),
    ({"relation": ["supports", 3]}, "relation must be"), ({"direction": "both"}, "direction must be"),
    ({"space": "nowhere"}, "space must be"), ({"space": ["evidence"]}, "space must be"),
    ({"severity": "fatal"}, "severity must be"),
    ({"relation": ["supports", "cites"]}, "the grammar has no relation cites from evidence to claim"),
    ({"direction": "out"}, "the grammar has no relation supports from claim to evidence"),
    ({"min": -1}, "whole numbers"), ({"min": True}, "whole numbers"), ({"min": 1.5}, "whole numbers"),
    ({"max": 0}, "whole numbers"), ({"min": 3, "max": 2}, "whole numbers"), ({"min": 0}, "must be set"),
    ({"type": "string"}, "unknown key(s): type"),
])
def test_a_bad_item_is_refused_with_the_reason(change, reason):
    with pytest.raises(ValueError) as refused:
        parse_requirement("claim", {**supports(min=1), **change})
    assert reason in str(refused.value)


def test_an_item_that_is_not_a_mapping_is_refused():
    with pytest.raises(ValueError, match="mapping"):
        parse_requirement("claim", "supports")


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    folder = tmp_path / "manifests"
    folder.mkdir()
    monkeypatch.setattr(pack_registry, "_PACKS_DIR", folder)

    def install(**specs):
        (folder / "demo.yaml").write_text(yaml.safe_dump({
            "name": "demo", "version": "1.0.0", "types": ["Finding"], "type_specs": specs}), encoding="utf-8")
        return pack_registry.install_pack("demo")
    return install


def test_a_schema_pack_carries_the_section(manifest):
    assert manifest(Finding={"space": "claim"})["created"] == ["Finding"]
    assert requirements_of("Finding") == requirements_of("Claim")
    assert manifest(Finding={"space": "claim", "relations": []})["updated"] == ["Finding"]
    assert requirements_of("Finding") == ()
    item = supports(min=2, max=5, severity="reject")
    assert manifest(Finding={"space": "claim", "relations": [item]})["updated"] == ["Finding"]
    assert requirements_of("Finding") == (parse_requirement("claim", item),)


@pytest.mark.parametrize("specs,reason", [
    ({"Finding": {"space": "claim", "relations": [supports(min=1), supports(min=1, direction="out")]}},
     "relations item 2: the grammar has no relation supports from claim to evidence"),
    ({"Finding": {"space": "claim", "relations": supports(min=1)}}, "relations must be a list"),
    ({"Finding": {"space": "claim", "relations": None}}, "relations must be a list"),
    ({"Finding": {"space": "claim", "types": {"name": "strnig"}}}, "unknown key(s) in type_specs: types"),
    ({"Finding": {"space": "claim"}, "Other": {"space": "claim"}}, "types does not list: ['Other']"),
])
def test_a_pack_with_a_bad_declaration_is_not_installed(manifest, specs, reason):
    assert reason in manifest(**specs)["error"]
    assert not loader.installed_dir().exists()


def test_a_bad_item_in_an_installed_file_is_skipped_with_a_warning(manifest, caplog):
    manifest(Finding={"space": "claim", "relations": [supports(min=1)]})
    path = loader.installed_dir() / "Finding.yaml"
    schema = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema["relations"].append(supports(min="many"))
    path.write_text(yaml.safe_dump(schema), encoding="utf-8")
    assert requirements_of("Finding") == requirements_of("Claim")
    assert "a relations item is not checked: min and max" in caplog.text
    path.write_text(yaml.safe_dump({**schema, "relations": 5}), encoding="utf-8")
    assert requirements_of("Finding") == ()
    assert "relations is not a list" in caplog.text
