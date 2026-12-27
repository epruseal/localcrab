"""두 입구에서 노드 하나의 속성과 검색 결과를 함께 고친다(#1200)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack.ownership import anchor_node_id, create_pack, set_visibility
from opencrab.pack.write_gate import BOUNDARY_REJECTED
from opencrab.schemas import loader, pack_registry
from tests import test_issue1090_claim_status as claims
from tests._pack_dates_env import raw_write
from tests._version_env import PACK, batch, law_item
from tests.test_issue74_ingest_graph_parity import _settled_bm25
from tests.test_issue1090_claim_status import _rest, every_store, one_store, sqlite_only
from tests.test_issue1092_provenance import MODES

dep = claims.dep
entries = pytest.mark.parametrize("entry", ["mcp", "rest"])
versioned = pytest.mark.parametrize("dep", MODES[1:], indirect=True)
# 저장소마다 커밋하는 배치. PostgreSQL의 기본 구성도 그렇다.
separate = pytest.mark.parametrize("dep", [MODES[0], MODES[2]], indirect=True)
NODE = {"node_id": "topic", "space": "concept", "node_type": "Topic", "pack_id": PACK}


def _add(dep, entry="mcp", **props):
    body = NODE | {"properties": {"name": "oldlime", "description": "oldpear", **props}}
    if entry == "mcp":
        out = dep.mcp("ontology_add_node", **body)
    else:
        out = _rest(dep, lambda api, auth, ctx: api.add_node(api.NodeRequest(**body), auth, ctx))
    assert out["stores"]["graph"] == "ok", out


def _change(dep, entry, key="topic", **fields):
    if entry == "mcp":
        return dep.mcp("ontology_update_node", node_id=key, **fields)
    return _rest(dep, lambda api, auth, ctx: api.update_node_properties(
        api.NodeUpdateRequest(node_id=key, **fields), auth, ctx))


def _state(dep):
    return (dep.graph.get_node("Topic", "topic"), dep.docs.get_node_doc("concept", "topic"),
            dep.vec.get_by_id("topic"), dep.docs.get_audit_log(limit=100))


@entries
@every_store
def test_rename_refreshes_search_and_audits_names(dep, entry):
    # 이름이 같은 질의와 문서만 거리가 0이다. 문서만 바꾸고 벡터를 남기는 결함도 잡는다.
    def embed(texts):
        return [[1.0, 0.0, 0.0, 0.0] if "newlime" in text else [0.0, 1.0, 0.0, 0.0] for text in texts]

    dep.patch.setattr("tests._write_entry_env.embed", embed)
    # REST의 쓰기와 검색도 같은 메모리 색인을 쓴다.
    dep.patch.setattr(dep, "make_hybrid", lambda *args, **kwargs: dep.hybrid)
    dep.hybrid._bm25_debounce = 0.01
    _add(dep, entry, keep="steady", obj={"x": 1}, n=1, drop="secret", id="topic", space="concept")

    def hits(word):
        return {h["node_id"] for h in dep.hybrid._bm25_search(word, None, 10, pack_ids=[PACK])}

    assert "topic" in hits("oldlime")
    dep.embedder.calls.clear()
    fields = {"set": {"name": "newlime", "description": "newpear", "obj": {"y": 2}, "n": True, "extra": 0},
              "unset": ["drop", "absent"]}
    out = _change(dep, entry, **fields)
    assert out["changed"] == {"name": "oldlime", "description": "oldpear", "obj": {"x": 1},
                              "n": 1, "drop": "secret", "extra": None}, out
    assert type(out["changed"]["n"]) is int and not out.get("partial")
    dep.embedder.assert_outside(1)
    graph, doc, vec, audit = _state(dep)
    for props in (graph, doc["properties"]):
        assert props["name"] == "newlime" and props["description"] == "newpear" and props["keep"] == "steady"
        assert props["id"] == "topic" and props["space"] == "concept"
        assert props["n"] is True and props["obj"] == {"y": 2} and "drop" not in props
    assert "oldlime" not in vec["document"] and "oldpear" not in vec["document"]
    assert "newlime" in vec["document"] and "newpear" in vec["document"]
    _settled_bm25(dep.context)
    assert "topic" in hits("newlime") and "topic" not in hits("oldlime")
    [hit] = [h for h in dep.vec.query("newlime", where={"pack_id": PACK}) if h["id"] == "topic"]
    assert "newlime" in hit["document"] and hit["distance"] == pytest.approx(0)
    [event] = [e for e in audit if "changed" in e["details"]]
    assert event["details"]["changed"] == sorted(out["changed"])
    assert all(value not in json.dumps(event) for value in ("oldlime", "newlime", "secret"))
    again = _change(dep, entry, **fields)
    assert again["unchanged"] and again["changed"] == {} and "partial" not in again


@entries
@separate
@pytest.mark.parametrize("store,method", [("docs", "upsert_node_doc"), ("vec", "upsert_texts")])
def test_retry_repairs_missing_store(dep, entry, store, method):
    _add(dep)
    with patch.object(getattr(dep, store), method, side_effect=RuntimeError("private-value")):
        out = _change(dep, entry, set={"name": "newlime"})
    assert out["partial"] and "again" in out["retry"] and "private-value" not in json.dumps(out)
    graph, doc, vec, _ = _state(dep)
    assert graph["name"] == "newlime"
    if store == "docs":
        assert doc["properties"]["name"] == "oldlime"
    else:
        assert "oldlime" in vec["document"]
    again = _change(dep, entry, set={"name": "newlime"})
    assert again["unchanged"] and again["changed"] == {} and "partial" not in again
    graph, doc, vec, _ = _state(dep)
    assert graph["name"] == doc["properties"]["name"] == "newlime" and "newlime" in vec["document"]


@entries
@one_store
@pytest.mark.parametrize("failure", ["embedding", "write"])
def test_atomic_failure_changes_nothing(dep, entry, failure):
    _add(dep)
    old = _state(dep)
    obj, method = (dep.embedder, "before") if failure == "embedding" else (dep.vec, "upsert_precomputed")
    with patch.object(obj, method, side_effect=RuntimeError("private-value")):
        out = _change(dep, entry, set={"name": "newlime"})
    assert out["error"] and out.get("code", 500) == 500 and "partial" not in out
    assert all(word not in json.dumps(out) for word in ("oldlime", "newlime", "private-value"))
    assert _state(dep) == old


@entries
@every_store
def test_source_controls_its_fields_and_vector(dep, entry):
    dep.mcp("pack_ingest", pack_id=PACK, source_id="mirror", text="original", text_as_node=False)
    before = dep.vec.get_by_id("mirror")
    assert dep.docs.get_source("mirror")["text"] == "original"
    assert "original" in before["document"]
    dep.embedder.calls.clear()
    for field in ("text", "title", "source", "provenance"):
        for fields in ({"set": {field: "another"}}, {"unset": [field]}):
            out = _change(dep, entry, "mirror", **fields)
            assert "pack_ingest" in out.get("error", "") and out.get("code", 422) == 422, (fields, out)
    out = _change(dep, entry, "mirror", set={"note": "extra"})
    assert out["changed"] == {"note": None} and "partial" not in out
    assert dep.graph.get_node("TextUnit", "mirror")["note"] == "extra"
    with patch("opencrab.ontology.bm25._node_text", return_value=""):
        assert _change(dep, entry, "mirror", unset=["note"])["changed"] == {"note": "extra"}
    assert dep.vec.get_by_id("mirror") == before and not dep.embedder.calls


@sqlite_only
def test_unknown_source_or_damaged_properties_stops_write(dep):
    _add(dep)
    old = _state(dep)
    with patch.object(dep.docs, "get_source", side_effect=RuntimeError("private-value")):
        out = _change(dep, "rest", set={"name": "newlime"})
        assert out["code"] == 503 and "private-value" not in json.dumps(out)
    row = dep.graph.get_node_by_id_scoped("topic", [PACK])
    with patch.object(dep.graph, "get_node_by_id_scoped", return_value=row | {"property_decode_error": True}):
        assert _change(dep, "mcp", unset=["name"])["error"]
    assert _state(dep) == old


@every_store
def test_no_old_text_or_empty_vector(dep):
    _add(dep)
    assert _change(dep, "mcp", unset=["name", "description"])["changed"]["name"] == "oldlime"
    vec = dep.vec.get_by_id("topic")
    assert vec is None or ("oldlime" not in vec["document"] and "oldpear" not in vec["document"])
    with patch("opencrab.ontology.bm25._node_text", return_value=""):
        out = _change(dep, "rest", set={"flag": True})
    assert "partial" not in out and dep.vec.get_by_id("topic") is None


@entries
@every_store
def test_hidden_absent_and_read_only(dep, entry):
    other = create_user(dep.sql, "other")
    for pack, visibility in (("hidden", "private"), ("shown", "public-read")):
        create_pack(dep.sql, other, pack)
        raw_write(dep.sql, lambda: dep.graph.upsert_node("Topic", pack, {"pack_id": pack}, "concept"), pack)
        set_visibility(dep.sql, Principal(user_id=other, is_local=False, disabled=False), pack, visibility)
    absent = _change(dep, entry, "absent", set={"name": "x"})
    assert absent["error"] and absent.get("code", 404) == 404
    assert _change(dep, entry, "hidden", set={"name": "x"}) == absent
    shown = _change(dep, entry, "shown", unset=["name"])
    assert shown["error"].startswith("PACK_NOT_WRITABLE") and shown.get("code", 403) == 403


@entries
@every_store
@pytest.mark.parametrize("winner", ["change", "delete"])
def test_change_during_embedding_is_stale(dep, entry, winner):
    _add(dep)
    before = _state(dep)

    def race(texts):
        dep.embedder.before = lambda texts: None
        if winner == "delete":
            raw_write(dep.sql, lambda: dep.graph.delete_node("Topic", "topic"), PACK)
        else:
            props = before[0] | {"name": "winner"}
            digest = dep.graph.get_node_digest("topic")
            raw_write(dep.sql, lambda: dep.graph.update_node("topic", digest, "Topic", props, "concept"), PACK)

    dep.embedder.before = race
    out = _change(dep, entry, set={"name": "loser"})
    assert "read it again" in out["error"] and out.get("code", 409) == 409, out
    after = _state(dep)
    assert after[0] == (None if winner == "delete" else before[0] | {"name": "winner"})
    assert after[1:] == before[1:]


@every_store
def test_anchor_and_claim_status_are_protected(dep):
    key = anchor_node_id(PACK)
    with principal_scope(dep.principal):
        dep.builder.add_node("resource", "Dataset", key, {"name": "example"}, pack_id=PACK,
                             pack_anchor=True, _allow_ready_anchor=True)
    assert "registry" in _change(dep, "mcp", key, set={"name": "other"})["error"]
    claims.load(dep, [claims.claim("c", "promoted")])
    for fields in ({"unset": ["status"]}, {"set": {"status": "candidate"}}):
        assert "ontology_set_claim_status" in _change(dep, "rest", "c", **fields)["error"]
    assert _change(dep, "mcp", "c", set={"confidence": 0.9})["changed"] == {"confidence": 0.5}
    assert dep.graph.get_node("Claim", "c")["status"] == "promoted"


@versioned
def test_version_target_and_revision_are_protected(dep):
    item = law_item()
    [done] = dep.mcp("ontology_record_versions", batch=batch(item))["items"]
    for key in (item["target"]["logical_id"], done["content_id"]):
        out = _change(dep, "rest", key, set={"title": "replacement"})
        assert out["code"] == 422, out
        assert dep.graph.get_node("Document", key)["title"] != "replacement"


@every_store
def test_alias_survives_only_an_unchanged_request(dep):
    props = {"pack_id": PACK, "pack": "old", "owner_id": dep.user_id, "name": "a"}
    raw_write(dep.sql, lambda: dep.graph.upsert_node("Topic", "topic", props, "concept"), PACK)
    assert _change(dep, "mcp", set={"name": "a"})["unchanged"]
    assert dep.graph.get_node("Topic", "topic")["pack"] == "old"
    assert _change(dep, "rest", set={"name": "b"})["changed"] == {"name": "a", "pack": "old"}
    assert "pack" not in dep.graph.get_node("Topic", "topic")


@one_store
def test_reject_reserved_and_invalid_changes(dep):
    _add(dep, id="topic", space="concept")
    before = _state(dep)
    invalid = [{}, {"set": {"name": "x"}, "unset": ["name"]}, {"set": {"bad": float("inf")}}]
    for name in (*BOUNDARY_REJECTED, "pack", "pack_id", "id", "space", "node_type", "property_decode_error"):
        invalid.extend([{"set": {name: "x"}}, {"unset": [name]}])
    for fields in invalid:
        rest = _change(dep, "rest", **fields)
        assert rest["code"] == 422 and _change(dep, "mcp", **fields)["error"] == rest["error"], fields
    assert _state(dep) == before


@one_store
def test_installed_schema_requires_name(dep):
    dep.patch.setattr(loader, "installed_dir", lambda: dep.folder / "types")
    pack_registry.install_pack("legal")
    out = dep.mcp("ontology_add_node", pack_id=PACK, node_id="contract", space="resource",
                  node_type="Contract", properties={"name": "example"})
    assert out["stores"]["graph"] == "ok"
    refusal = _change(dep, "rest", "contract", unset=["name"])
    assert refusal["code"] == 422 and "'name' is missing" in refusal["error"]
    assert dep.graph.get_node("Contract", "contract")["name"] == "example"


@sqlite_only
def test_graph_unavailable(dep):
    _add(dep)
    with patch.object(dep.graph, "_available", False):
        assert _change(dep, "rest", unset=["name"])["code"] == 503
        assert _change(dep, "mcp", unset=["name"])["stores"]["graph"] == "unavailable"


@sqlite_only
def test_http_patch_returns_previous_text_and_rejects_internal_keys(dep):
    from fastapi.testclient import TestClient

    _add(dep, note="example" * 2000)

    def send(api, auth, ctx):
        overrides = {api.require_auth: lambda: auth, api.get_context: lambda: ctx}
        with patch.dict(api.app.dependency_overrides, overrides):
            client = TestClient(api.app, raise_server_exceptions=False)
            body = {"node_id": "topic", "unset": ["note"]}
            assert client.patch("/api/nodes", json=body | {"_patch": True}).status_code == 422
            return client.patch("/api/nodes", json=body)

    response = _rest(dep, send)
    assert response.status_code == 200
    assert response.json()["changed"] == {"note": "example" * 2000}


@one_store
def test_cas_checks_the_digest_at_write(dep):
    _add(dep)
    before = _state(dep)
    write = dep.graph.reclassify_node

    def stale(node_id, **kwargs):
        assert kwargs["expected_current_digest"] == dep.graph.get_node_digest(node_id)
        kwargs["expected_current_digest"] = "0" * 64
        return write(node_id, **kwargs)

    with patch.object(dep.graph, "reclassify_node", side_effect=stale) as cas:
        out = _change(dep, "rest", unset=["name"])
    assert cas.call_count == 1
    assert out["code"] == 409 and "read it again" in out["error"]
    assert _state(dep) == before


@entries
@separate
def test_embedding_failure_is_partial_and_retry_refreshes_vector(dep, entry):
    _add(dep)
    dep.embedder.calls.clear()
    with patch.object(dep.embedder, "before", side_effect=RuntimeError("private-value")):
        out = _change(dep, entry, set={"name": "newlime"})
    dep.embedder.assert_outside(1)
    assert out["partial"] and "again" in out["retry"] and "private-value" not in json.dumps(out)
    graph, doc, vec, _ = _state(dep)
    assert graph["name"] == doc["properties"]["name"] == "newlime" and "oldlime" in vec["document"]
    again = _change(dep, entry, set={"name": "newlime"})
    assert again["unchanged"] and "partial" not in again
    assert "newlime" in dep.vec.get_by_id("topic")["document"]


@every_store
def test_incremental_load_restores_file_values(dep):
    pack = SimpleNamespace(nodes=[claims.claim("c", "validated")], chunks=[])
    dep.world.load(pack)
    assert _change(dep, "mcp", "c", set={"confidence": 0.9})["changed"] == {"confidence": 0.5}
    assert dep.world.load(pack, incremental=True)[0][:3] == (0, 1, 0)
    assert dep.graph.get_node("Claim", "c")["confidence"] == 0.5
