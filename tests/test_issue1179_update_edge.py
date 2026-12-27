"""두 입구에서 엣지의 속성만 고친다(#1179). 합성 자료와 가짜 임베딩을 쓴다."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.common.graph_identity import GraphSchemaMigrationRequired
from opencrab.grammar import causal
from opencrab.mcp.tools import ToolArgumentError
from opencrab.ontology import builder
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.load import load_edges
from opencrab.pack.ownership import create_pack, set_visibility
from opencrab.pack.write_gate import BOUNDARY_REJECTED
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.sql_store import shared_write_unit
from tests import test_issue1091_causal_basis as basis
from tests._pack_dates_env import raw_write, store_edge
from tests._version_env import OTHER, PACK
from tests.issue80_migration import FixtureHandle
from tests.test_issue1090_claim_status import _rest
from tests.test_issue1091_causal_basis import BOTH, _item, every_store
from tests.test_pack_labels_1114 import _edge
from tests.test_relation_requirements_1093 import _audited
from tests.test_single_incremental_load import _write_jsonl

dep = basis.dep
KEY = {"from_id": "a", "relation": "raises", "to_id": "b"}
EDGE = {**KEY, "from_space": "lever", "to_space": "outcome", "pack_id": PACK}
entries = pytest.mark.parametrize("entry", ["mcp", "rest"])
one_store = pytest.mark.parametrize("dep", ["single"], indirect=True)


def _add(dep, entry="mcp", **properties):
    nodes = [_item("a", "lever"), _item("b", "outcome"), _item("ev", "evidence")]
    assert dep.mcp("pack_ingest", nodes=nodes, pack_id=PACK)["added_nodes"] == len(nodes)
    if entry == "mcp":
        return dep.mcp("ontology_add_edge", **EDGE, properties=properties)
    return _rest(dep, lambda api, auth, ctx: api.add_edge(api.EdgeRequest(**EDGE, properties=properties), auth, ctx))


def _change(dep, entry, **fields):
    body = KEY | fields
    if entry == "mcp":
        return dep.mcp("ontology_update_edge", **body)
    return _rest(dep, lambda api, auth, ctx: api.update_edge_properties(api.EdgeUpdateRequest(**body), auth, ctx))


def _stored(dep):
    return dep.graph.get_edge("Lever", "a", "raises", "Outcome", "b")


def _missing(dep):
    names = {"graph": "graph.db", "doc": "doc_store.db", "registry": "opencrab.db"}
    paths = {role: dep.folder / ("single.db" if dep.mode == "single" else name) for role, name in names.items()}
    return _audited(SimpleNamespace(_base=SimpleNamespace(paths=paths)))["checks"]["causal_basis_missing"]["count"]


@entries
@every_store
def test_fill_and_replace_basis(dep, entry):
    assert _add(dep, entry, note="keep")["warnings"]
    old = _stored(dep)
    if dep.mode != "pg":
        assert _missing(dep) == 1
    dep.embedder.calls.clear()
    out = _change(dep, entry, set=BOTH)
    assert out["stores"]["graph"] == "ok" and not out.get("warnings"), out
    assert out["changed"] == {"method": None, "evidence_ids": None}
    assert _stored(dep) == old | BOTH
    if dep.mode != "pg":
        assert _missing(dep) == 0
    assert "basis_missing" not in dep.mcp("ontology_list_edges", pack_id=PACK)["edges"][0]
    out = _change(dep, entry, set={"method": "data_analysis"}, unset=["evidence_ids"])
    assert out["changed"] == BOTH
    assert out["warnings"] == [causal.warning("lever", "raises", "outcome", ["evidence_ids"])]
    assert _stored(dep) == old | {"method": "data_analysis"}
    assert not dep.embedder.calls
    assert "edge identity conflict" in dep.mcp("ontology_add_edge", **EDGE, properties=BOTH)["error"]


@every_store
def test_next_incremental_load_restores_file_properties(dep, tmp_path):
    _add(dep)
    path = _write_jsonl(tmp_path / "edges.jsonl", [_edge("a", "b", "RAISES", note="file")])
    with principal_scope(dep.principal):
        assert load_edges(PACK, path, dep.builder, {}, replace_changed=True) == (1, 0, 0)
    before = _stored(dep)
    assert before["note"] == "file"
    assert _change(dep, "mcp", set=BOTH, unset=["note"])["changed"]["note"] == "file"
    with principal_scope(dep.principal):
        assert load_edges(PACK, path, dep.builder, {}, replace_changed=True) == (1, 0, 0)
    assert _stored(dep) == before


@every_store
def test_only_a_json_type_changes_on_a_noncausal_edge(dep):
    nodes = [_item("c", "concept"), _item("o", "outcome")]
    key = {"from_id": "c", "relation": "predicts", "to_id": "o"}
    edge = {**key, "from_space": "concept", "to_space": "outcome", "properties": {"flag": 1}}
    assert dep.mcp("pack_ingest", pack_id=PACK, nodes=nodes, edges=[edge])["added_edges"] == 1
    out = _change(dep, "mcp", **key, set={"flag": True})
    assert type(out["changed"]["flag"]) is int and "warnings" not in out
    assert dep.graph.get_edge("Concept", "c", "predicts", "Outcome", "o")["flag"] is True


@every_store
def test_typed_changes_audit_only_names_and_skip_repeats(dep):
    _add(dep, n=1, note="before-value")
    fields = {"set": {"n": True, "evidence_refs": ["after-value"], "confidence": 0.8}, "unset": ["note", "absent"]}
    billing = dep.context["billing"].on_edge_write
    billing.reset_mock()
    with patch.object(dep.hybrid, "invalidate_bm25_cache", wraps=dep.hybrid.invalidate_bm25_cache) as invalidate:
        out = _change(dep, "mcp", **fields)
        invalidate.assert_called_once()
    assert type(out["changed"]["n"]) is int and out["changed"]["note"] == "before-value"
    assert _stored(dep)["n"] is True and "note" not in _stored(dep)
    events = dep.docs.get_audit_log(limit=100)
    [event] = [e for e in events if "changed" in e["details"]]
    assert event["details"]["changed"] == ["confidence", "evidence_refs", "n", "note"]
    assert "before-value" not in json.dumps(event) and "after-value" not in json.dumps(event)
    with (
        patch.object(dep.graph, "_run_mutation_tx", wraps=dep.graph._run_mutation_tx) as write,
        patch.object(dep.hybrid, "invalidate_bm25_cache") as invalidate,
    ):
        again = _change(dep, "mcp", **fields)
        write.assert_not_called()
        invalidate.assert_not_called()
    assert again["unchanged"] and again["changed"] == {} and again["warnings"] == out["warnings"]
    assert dep.docs.get_audit_log(limit=100) == events
    billing.assert_called_once()


@entries
@every_store
def test_private_edges_and_either_hidden_endpoint_look_absent(dep, entry):
    _add(dep)
    owner = create_user(dep.sql, "other")
    for pack, visibility in (("hidden", "private"), ("shown", "public-read")):
        create_pack(dep.sql, owner, pack)
        for kind, key, space in (("Lever", pack + "-a", "lever"), ("Outcome", pack + "-b", "outcome")):
            raw_write(dep.sql, lambda: dep.graph.upsert_node(kind, key, {"pack_id": pack}, space), pack)
        store_edge(dep, ("Lever", pack + "-a"), "raises", ("Outcome", pack + "-b"), {"pack_id": pack})
        set_visibility(dep.sql, Principal(user_id=owner, is_local=False, disabled=False), pack, visibility)
    for a, b in (("hidden-a", "b"), ("a", "hidden-b")):
        store_edge(dep, ("Lever", a), "raises", ("Outcome", b), {"pack_id": PACK})
    store_edge(dep, ("Lever", "a"), "lowers", ("Outcome", "b"), {"pack_id": "hidden"})

    def ask(a, b):
        return _change(dep, entry, from_id=a, to_id=b, set={"note": "new"})

    absent = ask("missing", "b")
    assert absent["error"] and absent.get("code", 404) == 404
    with patch.object(builder, "authorize", wraps=builder.authorize) as authorize:
        assert ask("hidden-a", "hidden-b") == ask("hidden-a", "b") == ask("a", "hidden-b") == absent
        assert _change(dep, entry, relation="lowers", set=BOTH) == absent
        authorize.assert_not_called()
    shown = ask("shown-a", "shown-b")
    assert shown["error"] == "PACK_NOT_WRITABLE: not the pack owner" and shown.get("code", 403) == 403
    assert _change(dep, entry, from_id="shown-a", to_id="shown-b", unset=["absent"]) == shown
    assert "note" not in dep.graph.get_edge("Lever", "shown-a", "raises", "Outcome", "shown-b")
    assert ask("a", "b")["stores"]["graph"] == "ok"


@entries
@every_store
@pytest.mark.parametrize("winner", ["change", "delete", "transfer"])
def test_a_concurrent_change_or_deletion_wins(dep, entry, winner, monkeypatch):
    _add(dep)
    read = dep.graph.get_edges_with_endpoints

    def race(keys, **options):
        before = read(keys, **options)
        monkeypatch.setattr(dep.graph, "get_edges_with_endpoints", read)
        if winner == "change":
            dep.builder.update_edge_properties(**KEY, set={"note": "winner"})
        else:
            raw_write(dep.sql, lambda: dep.graph.delete_edge(**KEY, owner_pack_id=PACK), PACK)
            if winner == "transfer":
                store_edge(dep, ("Lever", "a"), "raises", ("Outcome", "b"), {"pack_id": OTHER})
        return before

    monkeypatch.setattr(dep.graph, "get_edges_with_endpoints", race)
    out = _change(dep, entry, set=BOTH)
    assert "read it again" in out["error"] and out.get("code", 409) == 409, out
    if winner == "delete":
        assert _stored(dep) is None
    elif winner == "transfer":
        assert _stored(dep)["pack_id"] == OTHER and "method" not in _stored(dep)
    else:
        assert _stored(dep)["note"] == "winner" and "method" not in _stored(dep)


@one_store
def test_inconsistent_edge_type_requires_audit(dep):
    _add(dep)
    with shared_write_unit(dep.sql) as conn:
        assert conn.execute("UPDATE graph_edges SET from_type = 'Concept' WHERE from_id = 'a'").rowcount == 1
    before = dep.rows("SELECT * FROM graph_edges")
    message = (
        "The stored edge and its endpoints have inconsistent types or spaces. "
        "Run packs audit because retrying cannot fix this."
    )
    assert _change(dep, "mcp", set=BOTH) == {"error": message}
    assert _change(dep, "rest", set=BOTH) == {"code": 422, "error": message}
    assert dep.rows("SELECT * FROM graph_edges") == before


@one_store
def test_both_entries_refuse_the_same_invalid_changes(dep):
    _add(dep)
    old = _stored(dep)
    invalid = [{}, {"set": {"a": 1}, "unset": ["a"]}, {"unset": [""]}, {"set": {"bad": float("inf")}}]
    for name in (*BOUNDARY_REJECTED, "pack", "pack_id", *KEY, "from_type", "to_type",
                 "edge_key", "edge_digest", "property_decode_error"):
        invalid.extend([{"set": {name: "x"}}, {"unset": [name]}])
    for fields in invalid:
        rest = _change(dep, "rest", **fields)
        assert rest["code"] == 422 and rest["error"] == _change(dep, "mcp", **fields)["error"], fields
    assert "property 'bad'" in _change(dep, "mcp", set={"bad": float("inf")})["error"]
    assert _stored(dep) == old


@one_store
@entries
def test_store_failure_hides_values_and_does_not_bill(dep, entry, monkeypatch):
    _add(dep, note="old-value")
    before = _stored(dep)
    dep.context["billing"].on_edge_write.reset_mock()

    def fail(*args, **kwargs):
        raise RuntimeError("driver-value")

    monkeypatch.setattr(dep.graph, "update_edge", fail)
    out = _change(dep, entry, set={"note": "new-value"})
    assert out["error"] and out.get("code", 500) == 500
    assert all(word not in json.dumps(out) for word in ("old-value", "new-value", "driver-value"))
    assert _stored(dep) == before
    dep.context["billing"].on_edge_write.assert_not_called()


@one_store
def test_internal_arguments_are_not_public(dep):
    import apps.api.main as api

    assert "patch" in api.app.openapi()["paths"]["/api/edges"]
    for name, body, model in (("ontology_add_edge", EDGE, api.EdgeRequest),
                              ("ontology_update_edge", KEY | {"set": BOTH}, api.EdgeUpdateRequest)):
        for key in ("_expected_current_digest", "_audit_details", "replace_own", "origin"):
            with pytest.raises(ToolArgumentError):
                dep.mcp(name, **body, **{key: "x"})
            with pytest.raises(ValidationError):
                model(**body, **{key: "x"})


@one_store
def test_legacy_duplicate_requires_migration(dep):
    with FixtureHandle.create() as fixture:
        fixture.create_legacy()
        fixture.seed(edges=[(kind, "a", "raises", "Outcome", "b", {"pack_id": PACK}) for kind in ("Lever", "Other")])
        graph = LocalGraphStore(str(fixture.db_path))
        try:
            with principal_scope(dep.principal), pytest.raises(GraphSchemaMigrationRequired):
                OntologyBuilder(graph, dep.docs, dep.sql).update_edge_properties(**KEY, set=BOTH)
        finally:
            graph.close()
