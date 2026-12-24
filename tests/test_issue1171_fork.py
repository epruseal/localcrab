"""포크 사본의 세 문제: 원본의 이름, 남은 옛 id, 거부의 까닭 (#1171)."""

from __future__ import annotations

import json
from unittest import mock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.grammar.validator import validate_node
from opencrab.mcp import tools
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.impact import ImpactEngine
from opencrab.ontology.query import _property_text, _without_fork_sources
from opencrab.ontology.text_cues import RARE_NAME
from opencrab.pack import fork as fork_mod
from opencrab.pack import lifecycle
from opencrab.pack.fork_remap import leftover_ids
from opencrab.pack.write_gate import public_properties
from opencrab.schemas import loader, pack_registry
from tests._write_entry_env import Deployment
from tests.test_issue1092_provenance import MODES

SOURCE = "secret-src"
ANCHOR = "dataset:open"


def _node(key, space="concept", node_type="Concept", **props):
    return {"space": space, "node_type": node_type, "node_id": key, "properties": {"name": f"이름 {key}", **props}}


def _edge(from_id, to_id, **props):
    return {"from_space": "concept", "from_id": from_id, "relation": "related_to", "to_space": "concept",
            "to_id": to_id, "properties": props}


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    made.patch = monkeypatch
    made.context["impact"] = ImpactEngine(made.graph)
    try:
        yield made
    finally:
        made.close()


def _make(dep, pack_id, nodes, edges=(), **more):
    out = dep.mcp("pack_create", title="자료 묶음", pack_id=pack_id, nodes=list(nodes), edges=list(edges), **more)
    assert "error" not in out and not out.get("node_errors") and not out.get("edge_errors"), out


def _fork(dep, pack_id, new_pack_id=None):
    return dep.mcp("pack_fork", pack_id=pack_id, **({"new_pack_id": new_pack_id} if new_pack_id else {}))


def _old_anchor(pack_id, title, description, *, is_fork=False):
    """앞 판이 포크의 앵커에 적던 속성."""
    props = lifecycle.anchor_properties(pack_id, title, description, is_fork=is_fork)
    return {**props, "forked_from": SOURCE} if is_fork else props


@pytest.fixture(params=[False, True], ids=["new", "old"])
def opened(request, dep):
    """비공개 팩을 포크해 사본만 공개한다. ``old``이면 사본의 앵커에 앞 판처럼 원본의 이름이 저장돼 있다."""
    _make(dep, SOURCE, [_node("a"), _node("b", forked_from="다른 나무")], [_edge("a", "b")])
    if request.param:
        dep.patch.setattr(fork_mod, "anchor_properties", _old_anchor)
    out = _fork(dep, SOURCE, "open")
    assert out["status"] == "ok", out
    assert "error" not in dep.mcp("pack_publish", pack_id="open", visibility="public-read")
    [stored] = dep.graph.get_nodes_by_id(ANCHOR)
    assert (SOURCE in json.dumps(stored, default=str)) is request.param
    reader = Principal(user_id=create_user(dep.sql, "reader", is_local=False), is_local=False, disabled=False)

    def ask(name, **arguments):
        with mock.patch.object(tools, "_get_context", lambda: dep.context), principal_scope(reader):
            out = tools.dispatch_tool(name, arguments)
        assert "error" not in out, out
        return out

    dep.reader, dep.ask = reader, ask
    return dep


# ───────────────────── 원본의 이름 ─────────────────────


def test_another_user_never_reads_the_name_of_the_source(opened):
    ask = opened.ask
    copied = next(n["node_id"] for n in ask("ontology_list_nodes", pack_id="open")["nodes"]
                  if n["properties"].get("name") == "이름 a")
    answers = [
        ask("content_pack_list"), ask("content_pack_list", query="자료 묶음"),
        ask("ontology_list_nodes", pack_id="open"), ask("ontology_get_node", node_id=ANCHOR),
        ask("ontology_list_nodes", pack_id="open", order_by="forked_from"),
        ask("ontology_list_edges", pack_id="open"), ask("ontology_impact", node_id=ANCHOR),
        ask("ontology_impact", node_id=copied), ask("pack_diagnose_residue", pack_id="open"),
        ask("ontology_query", question="자료 묶음", limit=20),
        ask("ontology_query", question="자료 묶음", limit=20, use_rerank=False),
    ]
    for answer in answers:
        assert SOURCE not in json.dumps(answer, ensure_ascii=False), answer
    assert ANCHOR in json.dumps(answers[-1])


def test_the_rest_answers_do_not_have_the_name(opened):
    import apps.api.main as api

    for name, store in (("graph", opened.graph), ("vector", opened.vec), ("doc", opened.docs), ("sql", opened.sql)):
        opened.patch.setattr(api, f"make_{name}_store", lambda _settings, store=store: store)
    opened.patch.setattr(api, "HybridQuery", opened.make_hybrid)
    ctx = api._build_context()
    try:
        auth = api.AuthContext(user_id=opened.reader.user_id, tier="free", principal=opened.reader)
        answers = [
            api.list_packs(auth, ctx), api.list_nodes(auth, ctx), api.list_edges(auth, ctx),
            api.query_ontology(api.QueryRequest(question="자료 묶음"), auth, ctx),
            api.analyse_impact(api.ImpactRequest(node_id=ANCHOR), auth, ctx),
        ]
        for answer in answers:
            assert SOURCE not in json.dumps(answer, ensure_ascii=False, default=str), answer
        assert ANCHOR in json.dumps(answers[1])
        owner = api.AuthContext(user_id=opened.user_id, tier="free", principal=opened.principal)
        rows = {row["pack_id"]: row for row in api.list_packs(owner, ctx)["packs"]}
        assert rows["open"]["forked_from"] == SOURCE and "forked_from" not in rows[SOURCE]
    finally:
        ctx.records.close()


def test_the_name_of_the_source_finds_and_sorts_nothing(opened):
    def matches(**where):
        return [n["node_id"] for n in opened.ask("ontology_list_nodes", pack_id="open", where=where)["nodes"]]

    assert matches(forked_from=SOURCE) == []
    assert len(matches(forked_from="다른 나무")) == 1  # 다른 노드의 같은 이름은 사용자의 속성이다.
    order = [n["node_id"] for n in opened.ask("ontology_list_nodes", pack_id="open", order_by="forked_from")["nodes"]]
    assert order[0] == matches(forked_from="다른 나무")[0]
    opened.patch.setattr(opened.vec, "query", lambda **_kw: [])
    for options in ({}, {"use_rerank": False}):
        found = opened.ask("ontology_query", question="secret", limit=20, auto_pack=False, **options)
        assert ANCHOR not in json.dumps(found["results"]), found
    found = json.dumps(opened.ask("ontology_query", question="secret 묶음", limit=20, auto_pack=False)["results"])
    assert ANCHOR in found and SOURCE not in found
    if getattr(opened.docs, "supports_node_bm25", False) is True:
        assert opened.docs.node_bm25_verify()["ok"]  # 색인은 저장된 행 그대로다.


def test_only_the_owner_of_the_copy_gets_the_source(opened):
    def rows(call):
        return {row["pack_id"]: row for row in call("content_pack_list")["packs"]}

    assert "forked_from" not in rows(opened.ask)["open"]
    mine = rows(opened.mcp)
    assert mine["open"]["forked_from"] == SOURCE and "forked_from" not in mine[SOURCE]
    # 원본을 읽을 수 없게 된 뒤에도 이름만 남는다.
    from opencrab.pack.load import delete_pack
    from opencrab.pack.ownership import delete_pack_row

    with principal_scope(opened.principal):
        delete_pack(SOURCE, opened.graph, opened.docs, opened.vec, sql=opened.sql)
    delete_pack_row(opened.sql, SOURCE, opened.user_id)  # 다섯 파일에서는 등록부의 행이 남는다.
    mine = rows(opened.mcp)
    assert SOURCE not in mine and mine["open"]["forked_from"] == SOURCE


def test_only_the_anchor_of_a_fork_loses_the_name():
    anchor = _old_anchor("open", "", "", is_fork=True)
    assert "forked_from" not in public_properties(anchor)
    assert SOURCE not in _property_text(anchor)  # 제목도 설명도 없으면 속성 전체가 글이다.
    mine = {"name": "가지", "forked_from": "줄기"}
    assert public_properties(mine) == mine

    def hit(props):
        node = {"node_id": ANCHOR, "node_type": "Dataset", "properties": props}
        return {**node, "score": 1.0, "text": _node_text(node), RARE_NAME: True}

    titled = _old_anchor("open", "자료 묶음", "", is_fork=True)
    assert _without_fork_sources("secret-src", [hit(titled)]) == []
    [kept] = _without_fork_sources("secret-src 묶음을", [hit(titled)])
    assert SOURCE not in json.dumps(kept, ensure_ascii=False) and "묶음" in kept["text"] and RARE_NAME not in kept
    others = [hit(mine), hit(lifecycle.anchor_properties("open", "자료 묶음", "", is_fork=True))]
    assert _without_fork_sources("없는 낱말", others) == others


# ───────────────────── 남은 옛 id ─────────────────────


def test_a_fork_counts_the_old_ids_that_stay(dep):
    linked = {"parent_id": "a", "refs": ["a"], "link": {"node_id": "a"}}
    _make(dep, "linked", [_node("a"), _node("b", **linked, note="node:a", elsewhere="z")])
    out = _fork(dep, "linked")
    assert out["status"] == "ok", out
    assert out["unverified_refs"] == 3
    assert out["unverified_refs_by_property"] == {"parent_id": 1, "refs": 1, "link": 1}
    [copied] = [n["properties"] for n in dep.mcp("ontology_list_nodes", pack_id=out["pack_id"])["nodes"]
                if n["properties"].get("name") == "이름 b"]
    assert {name: copied[name] for name in linked} == linked  # 바꾸지는 않는다.


def test_a_fork_without_a_reference_counts_nothing(dep):
    # "concept"는 노드의 id이면서 저장소가 적는 공간의 이름이다.
    _make(dep, "plain", [_node("a", name="a"), _node("concept")], [_edge("a", "concept", weight=2)])
    dep.mcp("pack_create", title="원문만", pack_id="text-only")
    assert "error" not in dep.mcp("pack_ingest", pack_id="text-only", text="원문 하나", source_id="s1")
    for pack_id in ("plain", "text-only"):
        out = _fork(dep, pack_id)
        assert (out["status"], out["unverified_refs"], out["unverified_refs_by_property"]) == ("ok", 0, {}), out


def test_an_edge_and_a_source_id_count_too(dep):
    _make(dep, "edges", [_node("a"), _node("b", quotes=["s1", "s1"])], [_edge("a", "b", basis=[{"at": "a"}])])
    assert "error" not in dep.mcp("pack_ingest", pack_id="edges", text="원문 하나", source_id="s1")
    out = _fork(dep, "edges")
    assert out["unverified_refs_by_property"] == {"quotes": 2, "basis": 1} and out["unverified_refs"] == 3, out


def test_the_name_of_a_node_is_not_a_reference_to_itself():
    old_ids = {"a", "b"}
    assert not leftover_ids({"name": "a", "title": "a", "statement": "a"}, old_ids, "a")
    assert leftover_ids({"name": "b", "of": "a"}, old_ids, "a") == {"name": 1, "of": 1}
    assert not leftover_ids({"n": 1, "none": None, "part": "ab", "a": "z"}, old_ids)


# ───────────────────── 거부의 까닭 ─────────────────────


def test_a_refusal_tells_the_nodes_and_the_reason(dep, tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "installed_dir", lambda: tmp_path / "schema-home" / "types")
    pack_registry.install_pack("legal")
    contracts = [_node(f"c-{i}", "resource", "Contract") for i in range(5)]
    _make(dep, "laws", [_node("a"), *contracts])
    pack_registry.uninstall_pack("legal", force=True)
    refused = _fork(dep, "laws")["error"]
    assert "node loss ratio 5/7" in refused or "node loss ratio 5/6" in refused, refused
    assert refused.count("Node type 'Contract' is not valid in space 'resource'") == 3
    assert "node 'c-0'" in refused and "Allowed types" not in refused and "Tier 1" not in refused
    pack_registry.install_pack("legal")
    assert _fork(dep, "laws")["status"] == "ok"


def test_a_refusal_does_not_quote_a_stored_value():
    """속성 스키마의 오류 글은 저장된 값을 담는다. 거부의 까닭에는 이름과 기대한 형만 있다."""
    checked = validate_node("claim", "Claim", {"statement": "글", "confidence": "저장된 값"})
    assert "저장된 값" in checked.error
    assert "저장된 값" not in checked.short_error() and "'confidence'" in checked.short_error()


def test_a_source_name_that_is_also_an_old_id_does_not_count():
    assert leftover_ids({"pack_id": "laws", "note": "laws"}, {"laws"}) == {"note": 1}


def test_the_id_of_a_node_that_is_not_copied_counts(dep, tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "installed_dir", lambda: tmp_path / "schema-home" / "types")
    pack_registry.install_pack("legal")
    _make(dep, "laws", [*(_node(f"n-{i}") for i in range(15)), _node("of", contract="c-1"), _node("c-1", "resource", "Contract")])
    pack_registry.uninstall_pack("legal", force=True)
    out = _fork(dep, "laws")
    assert out["status"] == "ok" and out["unverified_refs_by_property"] == {"contract": 1}, out
    [reason] = out["errors"]["nodes"]
    assert "'c-1'" in reason and reason.endswith("Node type 'Contract' is not valid in space 'resource'")
