"""주장의 상태를 정해진 순서로만 바꾸고 근거 없는 승격을 막는다(#1090). 합성 자료와 가짜 임베딩만 쓴다."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.common.graph_identity import NodeIdentityConflict
from opencrab.mcp.tools import ToolArgumentError
from opencrab.ontology import claim_status as rules
from opencrab.pack.gates.relations import count_rows
from opencrab.pack.ownership import create_pack, get_pack, set_visibility
from opencrab.schemas.loader import load_type_schema
from opencrab.versions import write as version_write
from opencrab.versions.errors import VersionWriteError
from tests._pack_dates_env import DatesEnv, raw_write, store_edge
from tests._version_env import OTHER, PACK, batch, law_item
from tests._write_entry_env import Deployment
from tests.test_issue1092_provenance import MODES, SQLITE_MODES, _World
from tests.test_relation_requirements_1093 import _audited, _grade, _link, _row
from tests.test_versions_write import _expected

STATUSES = ("candidate", "validated", "promoted", "rejected")
ALLOWED = {("candidate", "validated"), ("candidate", "rejected"), ("validated", "promoted"), ("validated", "rejected"),
           ("promoted", "rejected"), ("rejected", "candidate")}
ENTRIES = ("mcp", "rest", "cli")


@pytest.fixture
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    made.world, made.patch = _World(made, tmp_path), monkeypatch
    try:
        yield made
    finally:
        made.close()


every_store = pytest.mark.parametrize("dep", MODES, indirect=True)
sqlite_only = pytest.mark.parametrize("dep", SQLITE_MODES, indirect=True)
one_store = pytest.mark.parametrize("dep", ["single"], indirect=True)


def claim(key, status=None, **extra):
    props = {"statement": f"{key} 밸브는 잠겨 있다", "confidence": 0.5} | ({"status": status} if status else {})
    return _row(key, "claim", "Claim", label="", properties=props, **extra)


def load(dep, nodes, chunks=()):
    result = dep.world.load(SimpleNamespace(nodes=list(nodes), chunks=list(chunks)))
    assert result == ((len(nodes), 0, 0), (len(chunks), 0)), result


def edge(dep, source, relation, target):
    out = dep.mcp("ontology_add_edge", from_space="evidence", from_id=source, relation=relation,
                  to_space="claim", to_id=target, pack_id=PACK)
    assert out["stores"]["graph"] == "ok", out


def stores_of(dep, key):
    """세 저장소에 있는 한 노드와, 그 id의 엣지, 감사 기록, 등록부."""
    [doc] = dep.docs.get_node_docs_by_id(key) or [None]
    vector = dep.vec.get_by_id(key)
    return {
        "graph": dep.graph.get_node("Claim", key),
        "docs": None if doc is None else doc["properties"],
        # PostgreSQL은 속성의 순서를 바꾸므로 글의 낱말만 견준다.
        "vector": None if vector is None else (sorted(vector["document"].split()), vector["metadata"]),
        "edges": dep.graph.related_nodes(key, ["supports", "contradicts"], out=False),
        "audit": len(dep.docs.get_audit_log(limit=1000)),
        "pack": dict(get_pack(dep.sql, PACK) or {}),
    }


# ───────────────────── 입구 ─────────────────────


def _rest(dep, call, *args):
    import apps.api.main as api

    for name, store in (("graph", dep.graph), ("vector", dep.vec), ("doc", dep.docs), ("sql", dep.sql)):
        dep.patch.setattr(api, f"make_{name}_store", lambda _settings, store=store: store)
    dep.patch.setattr(api, "HybridQuery", dep.make_hybrid)
    ctx = api._build_context()
    try:
        auth = api.AuthContext(user_id=dep.principal.user_id, tier="free", principal=dep.principal)
        return call(api, *args, auth, ctx)
    except api.HTTPException as exc:
        return {"error": exc.detail, "code": exc.status_code}
    finally:
        ctx.records.close()


def _run(dep, *args):
    from click.testing import CliRunner

    import opencrab.auth as auth_mod
    import opencrab.cli as cli_mod

    stores = SimpleNamespace(vector=dep.vec, graph=dep.graph, doc=dep.docs, sql=dep.sql)
    dep.patch.setattr(cli_mod, "_make_stores", lambda _cfg, **_kwargs: stores)
    dep.patch.setattr(auth_mod, "require_local_principal", lambda: dep.principal)
    dep.patch.setattr("opencrab.ontology.query.HybridQuery", dep.make_hybrid)
    return CliRunner().invoke(cli_mod.main, list(args))


def change(dep, entry, key, status):
    if entry == "mcp":
        return dep.mcp("ontology_set_claim_status", node_id=key, status=status)
    if entry == "rest":
        return _rest(dep, lambda api, auth, ctx: api.set_claim_status(
            api.ClaimStatusRequest(node_id=key, status=status), auth, ctx))
    done = _run(dep, "claim-status", key, status)
    out = json.loads(done.stdout)
    assert done.exit_code == (1 if "error" in out else 3 if "partial" in out else 0), done.output
    return out


# ───────────────────── 규칙 ─────────────────────


def test_the_rules_have_the_names_of_the_schema():
    status = load_type_schema("Claim")["properties"]["status"]
    assert tuple(rules.NEXT) == tuple(status["enum"]) == STATUSES and status["default"] == rules.CANDIDATE
    assert [str(rule) for rule in rules.evidence_rules()] == ["at least 1 supports from evidence"]
    assert {(before, after) for before, afters in rules.NEXT.items() for after in afters} == ALLOWED


@every_store
def test_every_change_gives_the_same_answer_at_every_entry(dep):
    cases = [(entry, before, after) for entry in ENTRIES for before in (None, *STATUSES) for after in STATUSES]
    keys = {case: "c-" + "-".join(map(str, case)) for case in cases}
    load(dep, [_row("ev", "evidence", "Evidence"), *(claim(keys[case], case[1]) for case in cases)])
    refused = {}
    for (entry, given, after), key in keys.items():
        edge(dep, "ev", "supports", key)
        before, old = given or "candidate", stores_of(dep, key)
        out, new = change(dep, entry, key, after), stores_of(dep, key)
        if before != after and (before, after) not in ALLOWED:
            assert out["error"].startswith(f"a {before} claim cannot become {after}; it can become "), out
            assert out.get("code", 409) == 409 and new == old
            refused.setdefault((given, after), set()).add(out["error"])
            continue
        assert (out["previous_status"], out["status"], "partial" in out) == (before, after, False), out
        assert "loaded from files" in out["note"] and "error" not in out
        # 상태가 없던 주장을 candidate로 두면 속성은 그대로다.
        status = {} if given is None and after == "candidate" else {"status": after}
        for name in ("graph", "docs"):
            assert new[name] == {**{k: v for k, v in old[name].items() if k != "status"}, **status}, name
        assert new["edges"].keys() == old["edges"].keys() and new["vector"][1] == old["vector"][1]
        assert (new["vector"][0] == old["vector"][0]) is (given == after or not status)
        assert after in new["vector"][0] or not status
        assert new["audit"] == old["audit"] + 1
        [event] = [e for e in dep.docs.get_audit_log(limit=1000) if e["details"].get("node_id") == key
                   and "status_to" in e["details"]]
        assert (event["details"]["status_from"], event["details"]["status_to"]) == (before, after)
    assert len(refused) == 7 and all(len(texts) == 1 for texts in refused.values())


@every_store
def test_only_stored_evidence_of_the_same_pack_promotes(dep):
    if get_pack(dep.sql, OTHER) is None:
        create_pack(dep.sql, dep.user_id, OTHER)
    names = ("none", "against", "foreign", "ok")
    load(dep, [_row("ev", "evidence", "Evidence"), *(claim(f"{n}-{e}", "validated") for n in names for e in ENTRIES)])
    far = {"pack_id": OTHER, "title": "far"}
    raw_write(dep.sql, lambda: dep.graph.upsert_node("Evidence", "far", far, "evidence"), OTHER)
    for entry in ENTRIES:
        edge(dep, "ev", "contradicts", f"against-{entry}")
        edge(dep, "ev", "supports", f"ok-{entry}")
        store_edge(dep, ("Evidence", "far"), "supports", ("Claim", f"foreign-{entry}"), {"pack_id": PACK})
    said = set()
    for entry in ENTRIES:
        for name in names[:3]:
            key = f"{name}-{entry}"
            old = stores_of(dep, key)
            out = change(dep, entry, key, "promoted")
            said.add(out["error"])
            assert stores_of(dep, key) == old and out.get("code", 409) == 409
        assert change(dep, entry, f"ok-{entry}", "promoted")["status"] == "promoted"
    [reason] = said
    assert "at least 1 supports from evidence in the same pack" in reason


@every_store
def test_what_is_not_a_claim_of_the_caller_is_refused(dep):
    load(dep, [claim("mine"), _row("doc", "resource", "Document")])
    other = create_user(dep.sql, "someone")
    for pack, visibility in (("hidden", "private"), ("shown", "public-read")):
        create_pack(dep.sql, other, pack)
        raw_write(dep.sql, lambda pack=pack: dep.graph.upsert_node(
            "Claim", f"{pack}-c", {"pack_id": pack, "statement": "x"}, "claim"), pack)
        set_visibility(dep.sql, Principal(user_id=other, is_local=False, disabled=False), pack, visibility)
    dep.embedder.calls.clear()
    for entry in ENTRIES:
        def ask(key, status="validated", entry=entry):
            out = change(dep, entry, key, status)
            return out["error"].replace(key, "ID"), out.get("code")

        def code(value, entry=entry):
            return value if entry == "rest" else None

        # 읽을 수 없는 팩의 노드와 없는 노드의 답이 같다.
        assert ask("hidden-c") == ask("absent") == ("no claim with this node_id", code(404))
        assert ask("shown-c") == ("PACK_NOT_WRITABLE: not the pack owner", code(403))
        assert ask("doc") == ("only a node of the type Claim has this status", code(422))
        if entry == "rest":  # 도구와 명령은 이름을 인자에서 거른다.
            assert ask("mine", "done") == ("status must be one of candidate, validated, promoted, rejected", code(422))
    assert dep.graph.get_node("Claim", "mine").get("status") is None
    for status in ("done", ["validated"]):
        with pytest.raises(ToolArgumentError, match="'status' must be"):
            dep.mcp("ontology_set_claim_status", node_id="mine", status=status)
        with principal_scope(dep.principal), pytest.raises(rules.ClaimStatusError, match="status must be one of"):
            dep.builder.set_claim_status("mine", status)
    assert dep.embedder.calls == []  # 거부할 요청은 임베딩하지 않는다.


@one_store
def test_a_recorded_revision_does_not_change(dep):
    item = law_item(body="본문")
    item["target"] |= {"space": "claim", "node_type": "Claim", "properties": {"statement": "x"}}
    item["content"] |= {"node_type": "Claim", "properties": {"statement": "x"}}
    [done] = dep.mcp("ontology_record_versions", batch=batch(item))["items"]
    out = change(dep, "mcp", done["content_id"], "validated")
    assert out["error"] == "a recorded revision does not change"
    assert change(dep, "mcp", item["target"]["logical_id"], "validated")["status"] == "validated"


@every_store
def test_a_claim_that_changed_after_the_read_is_not_overwritten(dep, monkeypatch):
    load(dep, [claim("c")])
    read, seen = dep.graph.get_node, []

    def slow(node_type, key):
        found = read(node_type, key)
        if len(seen) == 0:
            seen.append(key)
            with principal_scope(dep.principal):
                assert dep.builder.set_claim_status("c", "rejected")["status"] == "rejected"
        return found

    monkeypatch.setattr(dep.graph, "get_node", slow)
    with principal_scope(dep.principal), pytest.raises(NodeIdentityConflict):
        dep.builder.set_claim_status("c", "validated")
    monkeypatch.undo()
    assert dep.graph.get_node("Claim", "c")["status"] == "rejected"


@one_store
@pytest.mark.parametrize("entry", ENTRIES)
def test_the_entries_say_to_read_again(dep, entry, monkeypatch):
    load(dep, [claim("c")])
    monkeypatch.setattr(dep.graph, "get_node_digest", lambda *_a, **_k: "0" * 64)
    out = change(dep, entry, "c", "validated")
    assert out["error"] == rules.STALE and out.get("code", 409) == 409
    assert "status" not in dep.graph.get_node("Claim", "c")


# ───────────────────── 저장소 ─────────────────────


@pytest.mark.parametrize("dep", ["five"], indirect=True)
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("store,name", [("docs", "upsert_node_doc"), ("vec", "upsert_texts")])
def test_the_same_request_repairs_a_store_that_failed(dep, entry, store, name, monkeypatch):
    load(dep, [claim("c", "validated"), _row("ev", "evidence", "Evidence")])
    edge(dep, "ev", "supports", "c")
    with monkeypatch.context() as patch:
        patch.setattr(getattr(dep, store), name, lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("secret")))
        out = change(dep, entry, "c", "promoted")
    assert out["partial"] and out["status"] == "promoted" and "again" in out["retry"] and "secret" not in json.dumps(out)
    # 근거가 그사이 없어져도 이미 바뀐 상태를 마저 쓴다.
    dep.graph.delete_node("Evidence", "ev")
    out = change(dep, entry, "c", "promoted")
    assert (out["previous_status"], "partial" in out) == ("promoted", False)
    now = stores_of(dep, "c")
    assert now["graph"]["status"] == now["docs"]["status"] == "promoted" and "promoted" in now["vector"][0]


@pytest.mark.parametrize("dep", ["five"], indirect=True)
def test_a_store_that_is_not_available_is_partial(dep, monkeypatch):
    load(dep, [claim("c")])
    monkeypatch.setattr(dep.vec, "_available", False)
    out = change(dep, "mcp", "c", "validated")
    assert out["partial"] and out["stores"]["vector"] == "unavailable" and out["status"] == "validated"
    monkeypatch.undo()
    assert "partial" not in change(dep, "mcp", "c", "validated")
    assert "validated" in stores_of(dep, "c")["vector"][0]


@one_store
@pytest.mark.parametrize("entry", ENTRIES)
def test_a_write_that_is_rolled_back_keeps_the_status(dep, entry, monkeypatch):
    load(dep, [claim("c")])
    old = stores_of(dep, "c")
    monkeypatch.setattr(dep.vec, "upsert_precomputed", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("secret")))
    out = change(dep, entry, "c", "validated")
    if entry == "rest":
        assert out["code"] == 500 and "secret" not in json.dumps(out)
    else:
        assert out["error"] and (out["previous_status"], out["status"], "partial" in out) == ("candidate", "candidate", False)
    assert stores_of(dep, "c") == old


@every_store
def test_the_document_keeps_the_id_and_the_space_that_the_writer_gave(dep):
    given = {"statement": "c 밸브", "id": "c", "space": "claim"}
    node = {"space": "claim", "node_type": "Claim", "node_id": "c", "properties": given}
    assert dep.mcp("ontology_add_node", pack_id=PACK, **node)["stores"]["graph"] == "ok"
    old = stores_of(dep, "c")
    assert old["docs"].keys() >= given.keys()
    change(dep, "mcp", "c", "validated")
    assert stores_of(dep, "c")["docs"] == {**old["docs"], "status": "validated"}


@every_store
def test_the_keyword_index_has_the_new_status(dep):
    load(dep, [claim("c"), claim("d", "validated")])

    def found():
        hits, _warnings = dep.make_hybrid(dep.vec, dep.graph, doc_store=dep.docs)._bm25_search_with_warnings(
            "validated", None, 10, pack_ids=[PACK])
        return {hit["node_id"] for hit in hits}

    assert found() == {"d"}
    for key, status in (("c", "validated"), ("d", "rejected")):
        change(dep, "mcp", key, status)
    assert found() == {"c"}


@every_store
def test_a_source_with_the_same_id_keeps_its_vector(dep):
    body = "밸브를 잠그는 원문"
    chunk = {"id": "c", "document_id": "c", "text": body, "metadata": {"space": "claim", "evidence_index": 1}}
    load(dep, [claim("c")], [chunk])
    old = stores_of(dep, "c")
    assert "원문" in old["vector"][0]
    out = change(dep, "mcp", "c", "rejected")
    new = stores_of(dep, "c")
    assert "partial" not in out and new["vector"] == old["vector"]
    assert new["graph"]["status"] == new["docs"]["status"] == "rejected"


@every_store
def test_the_embedding_comes_before_the_lock(dep):
    load(dep, [claim("c")])
    for entry, status in zip(ENTRIES, ("validated", "rejected", "candidate"), strict=True):
        dep.embedder.calls.clear()
        change(dep, entry, "c", status)
        dep.embedder.assert_outside(1)


# ───────────────────── 새 주장 ─────────────────────


def _node(key, status, **more):
    return {"space": "claim", "node_type": "Claim", "node_id": key, "properties": {"statement": key, "status": status}} | more


EVIDENCE = {"space": "evidence", "node_type": "Evidence", "node_id": "ev", "properties": {"title": "ev"}}
REFUSED = "a new claim cannot be promoted"


def _supports(key):
    return {"from_space": "evidence", "from_id": "ev", "relation": "supports", "to_space": "claim", "to_id": key}


@every_store
def test_no_single_entry_writes_a_new_promoted_claim(dep):
    dep.mcp("ontology_add_node", pack_id=PACK, **EVIDENCE)
    old = stores_of(dep, "new")
    assert REFUSED in dep.mcp("ontology_add_node", pack_id=PACK, **_node("new", "promoted"))["error"]
    out = _rest(dep, lambda api, auth, ctx: api.add_node(
        api.NodeRequest(pack_id=PACK, **_node("new", "promoted")), auth, ctx))
    assert out["code"] == 422 and REFUSED in out["error"]
    assert stores_of(dep, "new") == old and old["graph"] is None
    for status in ("candidate", "validated", "rejected"):
        assert dep.mcp("ontology_add_node", pack_id=PACK, **_node(status, status))["stores"]["graph"] == "ok"
    # 다른 유형의 같은 이름은 이 규칙이 아니다.
    other = {"space": "resource", "node_type": "Document", "node_id": "other", "properties": {"title": "x", "status": "promoted"}}
    assert "error" not in dep.mcp("ontology_add_node", pack_id=PACK, **other)


@every_store
def test_the_batch_entries_refuse_only_the_promoted_claim(dep):
    nodes = [_node("bad", "promoted"), EVIDENCE, _node("good", "validated")]
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=nodes, edges=[_supports("good")])
    assert (out["added_nodes"], out["added_edges"], out["retryable"]) == (2, 1, False)
    [error] = out["node_errors"]
    assert error.startswith(f"bad: {REFUSED}") and out["reject_codes"] == ["grammar_rejected"]
    # 근거를 함께 보내도 같다.
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=nodes[:2], edges=[_supports("bad")])
    assert (out["added_nodes"], out["added_edges"], out["node_errors"]) == (1, 0, [error])
    assert dep.graph.get_node("Claim", "bad") is None and dep.graph.get_node("Claim", "good")["status"] == "validated"

    out = dep.mcp("pack_create", title="새 팩", pack_id="fresh", nodes=[_node("bad2", "promoted"), _node("good2", None)])
    assert any(REFUSED in error for error in out["node_errors"]) and dep.graph.get_node("Claim", "bad2") is None


@one_store
def test_the_harness_refuses_only_the_promoted_claim(dep):
    pytest.importorskip("crabharness")
    package = {"package_id": "p", "mission_id": "m", "run_id": "r",
               "nodes": [EVIDENCE, _node("bad", "promoted"), _node("good", "validated")],
               "edges": [_supports("good")]}
    out = dep.mcp("harness_promotion_apply", package=package, pack_id=PACK)
    [error] = out["errors"]
    assert (error["node_id"], error["index"]) == ("bad", 1) and REFUSED in error["error"]
    assert out["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 1}


@every_store
def test_the_same_promoted_claim_again_changes_nothing(dep):
    load(dep, [claim("c", "promoted")])
    props = {k: v for k, v in dep.graph.get_node("Claim", "c").items() if k not in ("id", "space", "owner_id", "pack_id")}
    again = {"space": "claim", "node_type": "Claim", "node_id": "c", "properties": props}
    old = stores_of(dep, "c")
    assert dep.mcp("ontology_add_node", pack_id=PACK, **again)["stores"]["graph"] == "ok"
    assert dep.mcp("pack_ingest", pack_id=PACK, nodes=[again])["added_nodes"] == 1
    new = stores_of(dep, "c")
    assert (new["graph"], new["docs"], new["vector"]) == (old["graph"], old["docs"], old["vector"])
    # 이미 있는 id의 다른 내용은 앞처럼 신원 규칙이 거부한다.
    load(dep, [claim("d", "validated")])
    changed = {"d": {**props, "statement": "d 밸브는 잠겨 있다"}, "c": {**props, "confidence": 0.9}}
    for key, properties in changed.items():
        old = stores_of(dep, key)
        again |= {"node_id": key, "properties": properties}
        assert "this pack already has this node; these properties differ: " in dep.mcp("ontology_add_node", pack_id=PACK, **again)["error"]
        assert stores_of(dep, key) == old


@sqlite_only
def test_a_refused_write_makes_no_default_pack(dep):
    newcomer = create_user(dep.sql, "newcomer")
    dep.user_id = newcomer
    with dep.sql._engine.begin() as conn:
        conn.execute(text("DELETE FROM packs WHERE owner_id = :owner"), {"owner": newcomer})
    packs = dep.rows("SELECT count(*) FROM packs")
    assert REFUSED in dep.mcp("ontology_add_node", **_node("new", "promoted"))["error"]
    out = _rest(dep, lambda api, auth, ctx: api.add_node(api.NodeRequest(**_node("new", "promoted")), auth, ctx))
    assert out["code"] == 422 and REFUSED in out["error"]
    assert dep.rows("SELECT count(*) FROM packs") == packs
    assert "error" not in dep.mcp("ontology_add_node", **_node("new", "candidate"))
    assert dep.rows("SELECT count(*) FROM packs") == [(packs[0][0] + 1,)]


def _version(target, content):
    item = law_item(body="본문")
    item["target"] |= {"space": "claim", "node_type": "Claim", "properties": {"statement": "x", "status": target}}
    item["content"] |= {"node_type": "Claim", "properties": {"statement": "x", "status": content}}
    return batch(item)


@one_store
def test_a_client_does_not_record_a_promoted_version(dep):
    for given in (("promoted", "candidate"), ("validated", "promoted")):
        out = dep.mcp("ontology_record_versions", batch=_version(*given))
        assert (out["error"], out["item"]) == ("invalid_request", 0) and REFUSED in out["detail"], out
        with principal_scope(dep.principal):
            for channel in ("rest", "cli"):
                with pytest.raises(VersionWriteError, match="invalid_request"):
                    version_write.record_versions(
                        _version(*given), graph=dep.graph, docs=dep.docs, vec=dep.vec, sql=dep.sql,
                        principal=dep.principal, channel=channel)
    assert dep.rows("SELECT count(*) FROM versions") == [(0,)]
    # 파일이 정본인 적재는 받는다.
    with principal_scope(dep.principal):
        out = version_write.record_versions(
            _version("promoted", "promoted"), graph=dep.graph, docs=dep.docs, vec=dep.vec, sql=dep.sql,
            principal=dep.principal, channel="loader")
    assert out["items"][0]["result"] == "recorded"


@one_store
def test_a_stored_promoted_claim_keeps_its_version_writes(dep):
    """대상이나 개정본을 새로 만들지 않는 요청은 저장된 상태가 무엇이든 앞과 같다."""
    def record(given, channel, **change):
        given["items"][0] |= change
        with principal_scope(dep.principal):
            return version_write.record_versions(given, graph=dep.graph, docs=dep.docs, vec=dep.vec, sql=dep.sql,
                                                 principal=dep.principal, channel=channel)

    [first] = record(_version("promoted", "promoted"), "loader")["items"]
    assert record(_version("promoted", "promoted"), "mcp")["items"][0]["result"] == "unchanged"
    later = law_item(version_key="rev2", body="다음 본문", jurisdiction="US")
    later["target"] = _version("promoted", None)["items"][0]["target"]
    later["content"] |= {"node_type": "Claim", "properties": {"statement": "x"}}
    preview = record(batch(later, dry_run=True), "mcp")["items"][0]
    assert preview["result"] == "recorded", preview
    assert record(batch(later), "mcp")["items"][0]["result"] == "recorded"
    later["version"]["version_key"], later["content"]["properties"]["status"] = "rev3", "promoted"
    preview = record(batch(later, dry_run=True), "mcp")["items"][0]
    assert preview["result"] == "invalid_request" and REFUSED in preview["detail"]
    gone = law_item(op="retract", expected=_expected(dep.env, first["version_id"]))
    gone["target"] = later["target"]
    assert record(batch(gone), "mcp")["items"][0]["result"] == "retracted"


@every_store
def test_the_refusal_does_not_show_the_node_of_another_pack(dep):
    other = create_user(dep.sql, "someone")
    create_pack(dep.sql, other, "hidden")
    raw_write(dep.sql, lambda: dep.graph.upsert_node("Claim", "taken", {"pack_id": "hidden", "statement": "x"}, "claim"), "hidden")
    taken, absent = (dep.mcp("ontology_add_node", pack_id=PACK, **_node(key, "promoted")) for key in ("taken", "absent"))
    assert taken == absent and REFUSED in taken["error"]


@every_store
def test_a_load_writes_the_status_of_the_file(dep):
    pack = SimpleNamespace(nodes=[claim("c", "promoted")], chunks=[])
    dep.world.load(pack)
    assert dep.graph.get_node("Claim", "c")["status"] == "promoted"
    assert change(dep, "mcp", "c", "rejected")["status"] == "rejected"
    assert dep.world.load(pack, incremental=True)[0][:3] == (0, 1, 0)
    assert dep.graph.get_node("Claim", "c")["status"] == "promoted"


# ───────────────────── 읽기 ─────────────────────


@every_store
def test_a_search_result_shows_a_status_that_is_not_the_default(dep):
    chunk = {"id": "e", "document_id": "e", "text": "밸브는 잠겨 있다 e 원문", "metadata": {"evidence_index": 1}}
    load(dep, [claim("none"), *(claim(status, status) for status in STATUSES),
               _row("e", "evidence", "Evidence", properties={"title": "밸브는 잠겨 있다", "status": "rejected"})], [chunk])
    shown = {"none": None, **{status: status for status in STATUSES}}
    for options in ({}, {"use_bm25": False}, {"use_rerank": False}):
        found = dep.world.results("밸브는 잠겨 있다", **options)
        assert set(shown) | {"e"} <= set(found)
        for key, status in shown.items():
            assert found[key].get("status") in ({status} if key != "candidate" else {None, "candidate"}), (key, options)
    dep.mcp("ontology_set_claim_status", node_id="promoted", status="rejected")
    assert dep.world.results("밸브는 잠겨 있다", use_bm25=False)["promoted"]["status"] == "rejected"
    # 같은 id의 원문이 제 메타데이터에 적은 status는 주장의 상태가 아니다.
    chunk = {"id": "none", "document_id": "none", "text": "밸브는 잠겨 있다 none 원문",
             "metadata": {"space": "claim", "evidence_index": 2, "status": "promoted"}}
    dep.world.load(SimpleNamespace(nodes=[], chunks=[chunk]))
    assert "status" not in dep.world.results("밸브는 잠겨 있다")["none"]
    lines = _run(dep, "query", "밸브는 잠겨 있다", "--pack-id", PACK, "--limit", "20").output.splitlines()
    [line] = [each for each in lines if "node=validated " in each]
    assert line.rstrip().endswith("status=validated")
    [line] = [each for each in lines if "node=none " in each]
    assert "status=" not in line


# ───────────────────── 진단 ─────────────────────


def _rows():
    return ([_row("ev", "evidence", "Evidence"), claim("p-ok", "promoted"), claim("p-none", "promoted"),
             claim("p-against", "promoted"), claim("v-none", "validated"), claim("none"), claim("dataset:c", "promoted")],
            [_link("ev", "SUPPORTS", "p-ok"), _link("ev", "CONTRADICTS", "p-against")])


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_file_and_the_store_name_the_same_unsupported_claims(layout, tmp_path, monkeypatch):
    nodes, edges = _rows()
    bad = ["dataset:c", "p-against", "p-none"]
    graded = _grade(tmp_path, nodes, edges)
    assert graded["promoted_without_evidence"]["count"] == 3
    assert sorted(graded["promoted_without_evidence"]["samples"]) == bad
    assert any("근거 없는 promoted 주장(감점 없음): 3건" in line for line in graded["report"])
    count, _stored = count_rows(nodes, edges)
    assert sorted(count.promoted) == ["dataset:c", "p-against", "p-none", "p-ok"]

    env = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        assert tuple(env.load_nodes(nodes, incremental=False)) == (len(nodes), 0, 0)
        assert tuple(env.load_edges(edges, {})) == (len(edges), 0, 0)
        for pack in (PACK, None):
            check = _audited(env, pack)["checks"]["claim_promoted_without_evidence"]
            assert (check["gate"], check["count"], sorted(check["samples"])) == ("warn", 3, bad)
    finally:
        env.close()


def test_a_pack_without_a_promoted_claim_has_no_new_line(tmp_path):
    graded = _grade(tmp_path, [claim("none"), claim("v", "validated")], [])
    assert graded["promoted_without_evidence"] == {"count": 0, "samples": []}
    assert not any("promoted" in line for line in graded["report"])


# ───────────────────── 원문이 원본의 주소를 적은 결과 (#1463) ─────────────────────


def _addressed(key, **told):
    return {"id": key, "document_id": key, "text": "자작나무 기록",
            "metadata": {"space": "claim", "provenance": {"source_ref": "guide"}, **told}}


@every_store
@pytest.mark.parametrize("own", [{}, {"status": "promoted"}])
def test_a_rejected_claim_is_rejected_beside_an_address(dep, own):
    load(dep, [claim("c"), claim("plain")], [_addressed("c", **own), _addressed("plain", **own), _addressed("alone", **own)])
    dep.patch.setattr("opencrab.ontology.query._fold_identical_bodies", lambda merged: merged)
    assert dep.mcp("ontology_set_claim_status", node_id="c", status="rejected")["status"] == "rejected"
    for rerank in (True, False):
        found = dep.world.results("자작나무", use_rerank=rerank)
        assert {key: found[key].get("status") for key in ("c", "plain", "alone")} == {
            "c": "rejected", "plain": None, "alone": own.get("status")}, rerank
        assert found["c"]["provenance"]["source_ref"] == "guide"


@every_store
@pytest.mark.parametrize("legs", [{"use_fts": False}, {"use_fts": True}])
def test_each_status_is_the_same_without_the_rerank_and_in_folded_members(dep, legs):
    load(dep, [claim(key, key) for key in STATUSES], [_addressed(key, status="old") for key in STATUSES])
    if legs["use_fts"]:
        dep.patch.setattr(dep.hybrid, "_vector_search", lambda *_args, **_kwargs: [])
    for rerank in (True, False):
        [top] = dep.mcp("ontology_query", question="자작나무", pack_ids=[PACK], use_rerank=rerank, use_bm25=False, **legs)["results"]
        members = top["metadata"]["folded_duplicates"]["members"]
        assert {hit["node_id"]: hit["metadata"].get("status") for hit in (top, *members)} == {key: key for key in STATUSES}
