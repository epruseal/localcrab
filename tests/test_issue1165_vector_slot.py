"""원문과 노드가 같은 id를 쓸 때 벡터 칸 하나의 글(#1165). 합성 자료와 가짜 임베딩만 쓴다.

- 청크를 지우면 그 글은 어느 검색에도 나오지 않는다. 남은 노드는 자기 글로 검색된다.
- 노드를 쓰는 어느 입구도 같은 팩의 원문의 벡터를 바꾸지 않는다.
- 이미 바뀐 칸은 전량 적재가 고친다. 진단과 수리의 시험은 test_pack_audit.py와 test_pack_repair_rows.py에 있다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import REGISTRY_NOT_WRITTEN, VECTOR_OF_SOURCE
from opencrab.pack import load as pack_load
from opencrab.pack.load import LoadInput, prepared_load
from tests._version_env import PACK
from tests._write_entry_env import Deployment
from tests.test_issue1090_claim_status import _rest
from tests.test_prepared_load import _MODES, _Loads
from tests.test_single_incremental_load import _chunk, _node

REMOVED = "내려야할글 밸브 점검"
KEEP = _chunk(9, "남는 본문")
SHARED = _chunk(1, REMOVED)


@pytest.fixture(params=_MODES)
def loads(request, tmp_path, monkeypatch):
    dep = Deployment(tmp_path / "store", monkeypatch, request.param)
    dep.patch = monkeypatch
    try:
        yield _Loads(dep)
    finally:
        dep.close()


one_store = pytest.mark.parametrize("loads", ["single"], indirect=True)


def full(loads, nodes, chunks):
    return loads(nodes, chunks, prepared=False, incremental=False)


def sync(loads, nodes, chunks, *, prepared=False):
    """증분 적재와 마감. 두 적재기의 반환값과 마감의 결과를 준다."""
    dep, before = loads.dep, len(loads.dep.embedder.calls)
    files = [loads.file(nodes), loads.file(chunks)]
    with principal_scope(dep.principal):
        scope = (prepared_load([LoadInput(PACK, *files)], builder=dep.builder, lock=loads.lock) if prepared
                 else loads.lock())
        with scope:
            live = pack_load.live_pack_state(PACK, dep.graph, dep.docs, dep.vec)
            by_node = pack_load.load_nodes_incremental(
                PACK, files[0], dep.builder, {}, live["nodes"], dep.graph, dep.docs, live["doc_node_spaces"],
                vec=dep.vec, sql=dep.sql)
            by_chunk = pack_load.load_chunks_incremental(PACK, files[1], dep.vec, dep.docs, live["chunks"], sql=dep.sql)
            done = pack_load.incremental_finalize(
                PACK, dep.graph, dep.docs, dep.vec, live, set(by_node[5]), set(by_chunk[5]), set(), True,
                len(nodes), len(chunks), sql=dep.sql)
    loads.texts = [(text, held) for group, held in dep.embedder.calls[before:] for text in group]
    return tuple(by_node[:5]), tuple(by_chunk[:5]), done


def slots(loads):
    """id마다 벡터의 글, 값, 메타데이터."""
    return {row["id"]: (row["document"], [round(float(x), 4) for x in row["embedding"]], row["metadata"])
            for row in loads.dep.vec.export_pack_vectors(PACK)}


def words(slot):
    """글의 낱말. PostgreSQL은 속성의 순서를 바꾼다."""
    return sorted(slot[0].split())


def answer(loads, question, **options):
    """검색 결과의 글 전부."""
    out = loads.dep.mcp("ontology_query", question=question, pack_ids=[PACK], limit=20, **options)
    assert not out.get("error"), out
    return json.dumps(out["results"], ensure_ascii=False)


def node_slot(loads, row):
    """같은 노드를 원문 없는 id로 썼을 때의 칸. 글에서 id의 낱말만 다르다."""
    probe = "z9"
    full(loads, [row | {"id": probe}], [])
    text, _vector, meta = slots(loads)[probe]
    return sorted(row["id"] if word == probe else word for word in text.split()), meta | {"node_id": row["id"]}


def fail_on(loads, part):
    def before(texts):
        if any(part in text for text in texts):
            raise RuntimeError("embedding stopped")
    loads.dep.embedder.before = before


# ───────────────────── 지운 청크 ─────────────────────


@pytest.mark.parametrize("prepared", [False, True])
def test_the_text_of_a_removed_chunk_is_not_found_and_the_node_is(loads, prepared, capsys):
    node = _node("c1", label="펌프 안내")
    full(loads, [node, _node("n2")], [SHARED, KEEP])
    assert "내려야할글" in answer(loads, "밸브 점검")
    by_node, by_chunk, done = sync(loads, [node, _node("n2")], [KEEP], prepared=prepared)
    assert (by_node, by_chunk) == ((0, 0, 2, 0, 0), (0, 0, 0, 1, 0))
    assert (done["chunk_del"], done["node_del"], done["delete_failed"], done["delete_deferred"]) == (1, 0, 0, 0)
    assert "실패 0 / 보류 0 / 노드 글로 다시 쓴 칸 1\n" in capsys.readouterr().out
    assert [held for _text, held in loads.texts] == [not prepared]
    for options in ({}, {"use_bm25": False, "use_fts": False}, {"use_bm25": True, "use_fts": True}):
        assert "내려야할글" not in answer(loads, "밸브 점검", **options)
    assert "펌프 안내" in answer(loads, "펌프", use_bm25=False, use_fts=False)
    kept = slots(loads)["c1"]
    assert (words(kept), kept[2]) == node_slot(loads, node)
    # 다음 증분은 할 일이 없다.
    again = sync(loads, [node, _node("n2"), _node("z9", label="펌프 안내")], [KEEP])
    assert again[:2] == ((0, 0, 3, 0, 0), (0, 0, 0, 1, 0)) and slots(loads)["c1"] == kept


@pytest.mark.parametrize("old", [[_node("c1", label="옛 이름")], []], ids=["changed", "new"])
def test_the_new_text_of_a_node_goes_to_the_slot_of_the_removed_chunk(loads, old):
    """바뀐 노드와 새 노드. 새 글을 잠금 앞에서 임베딩하고 옛 글은 임베딩하지 않는다."""
    full(loads, old, [SHARED, KEEP])
    by_node, _by_chunk, done = sync(loads, [_node("c1", label="새 이름")], [KEEP], prepared=True)
    assert by_node == ((0, 1, 0, 0, 0) if old else (1, 0, 0, 0, 0)) and done["delete_failed"] == 0
    text = slots(loads)["c1"][0]
    assert "새 이름" in text and "옛 이름" not in text and "내려야할글" not in text
    if loads.dep.mode != "pg":  # PostgreSQL은 속성의 순서를 바꾸므로 글이 달라져 잠금 안에서 다시 만들 수 있다.
        assert loads.texts == [(text, False)]


def test_one_failed_text_leaves_only_its_own_slot_empty(loads):
    nodes = [_node("c1", label="펌프"), _node("c2", label="밸브 노드"), _node("n3")]
    full(loads, nodes, [SHARED, _chunk(2, "둘째 뺀 글"), KEEP])
    fail_on(loads, "펌프")
    done = sync(loads, nodes, [KEEP])[2]
    assert (done["chunk_del"], done["delete_failed"]) == (2, 1)
    after = slots(loads)
    assert "c1" not in after and "밸브 노드" in after["c2"][0]


@pytest.mark.parametrize("broken", ["props", "read"])
def test_a_node_that_cannot_be_read_again_is_counted(loads, monkeypatch, broken):
    """청크는 이미 지웠다. 칸이 비었다는 것을 결과가 알린다."""
    full(loads, [_node("c1")], [SHARED, KEEP])
    rewrite = pack_load._rewrite_node_slots

    def fails(*_args):
        raise RuntimeError("private text")

    def rewriting(graph, *args):
        with monkeypatch.context() as patch:
            if broken == "props":
                patch.setattr(pack_load, "_readable_props", lambda raw: None)
            else:
                patch.setattr(graph, "_fetch_all", fails)
            return rewrite(graph, *args)

    monkeypatch.setattr(pack_load, "_rewrite_node_slots", rewriting)
    done = sync(loads, [_node("c1")], [KEEP])[2]
    assert (done["chunk_del"], done["delete_failed"]) == (1, 1) and "c1" not in slots(loads)


def test_a_stopped_embedding_leaves_no_removed_text_and_the_next_load_fills_the_slot(loads):
    node = _node("c1", label="펌프 안내")
    full(loads, [node], [SHARED, KEEP])
    fail_on(loads, "펌프")
    _by_node, _by_chunk, done = sync(loads, [node], [KEEP])
    assert (done["chunk_del"], done["delete_failed"]) == (1, 1)
    assert "c1" not in slots(loads) and "내려야할글" not in answer(loads, "밸브 점검")
    loads.dep.embedder.before = lambda texts: None
    by_node, _by_chunk, done = sync(loads, [node], [KEEP])
    assert (by_node, done["delete_failed"]) == ((0, 1, 0, 0, 0), 0)
    assert "펌프 안내" in slots(loads)["c1"][0]


def test_another_pack_cannot_take_a_slot_during_recovery(loads):
    """마감에서 노드의 벡터를 잃어도 원래 팩이 그 칸을 되찾는다."""
    from opencrab.pack.ownership import create_pack

    dep = loads.dep
    other = create_pack(dep.sql, dep.user_id, "moss")
    node = _node("c1", label="펌프 안내")
    full(loads, [node], [SHARED, KEEP])
    fail_on(loads, "펌프")
    sync(loads, [node], [KEEP])
    dep.embedder.before = lambda texts: None
    assert dep.docs.get_source("c1") is None and dep.vec.get_by_id("c1") is None
    with principal_scope(dep.principal):
        assert pack_load.load_chunks(other, loads.file([SHARED]), dep.vec, dep.docs, sql=dep.sql) == (0, 1)
    assert dep.docs.get_source("c1") is None and dep.vec.get_by_id("c1") is None
    by_node, _, done = sync(loads, [node], [KEEP])
    assert (by_node, done["delete_failed"]) == ((0, 1, 0, 0, 0), 0)
    assert "펌프 안내" in slots(loads)["c1"][0]


def test_a_source_that_is_not_deleted_does_not_get_the_node_text(loads, monkeypatch):
    """벡터를 먼저 지우므로 여기서 멈춰도 뺀 글은 의미 검색에 없다. 다음 증분이 끝낸다."""
    node = _node("c1", label="펌프 안내")
    full(loads, [node], [SHARED, KEEP])

    def broken(_ids):
        raise RuntimeError("delete failed")

    with monkeypatch.context() as patch:
        patch.setattr(loads.dep.docs, "delete_sources_with_state", broken)
        done = sync(loads, [node], [KEEP])[2]
    assert (done["chunk_del"], done["delete_failed"]) == (0, 1) and "c1" not in slots(loads)
    done = sync(loads, [node], [KEEP])[2]
    assert (done["chunk_del"], done["delete_failed"]) == (1, 0) and "펌프 안내" in slots(loads)["c1"][0]


def test_an_anchor_that_stays_gets_its_own_text(loads):
    anchor = _node("dataset:x", node_type="Dataset", label="묶음 이름")
    full(loads, [anchor, _node("n2")], [{**SHARED, "id": "dataset:x"}, KEEP])
    done = sync(loads, [_node("n2")], [KEEP])[2]
    assert (done["chunk_del"], done["node_del"], done["delete_failed"]) == (1, 0, 0)
    assert "묶음 이름" in slots(loads)["dataset:x"][0]


def test_a_removed_node_leaves_the_slot_to_the_source_and_both_removed_leave_none(loads):
    full(loads, [_node("c1"), _node("c2"), _node("n3")], [SHARED, _chunk(2, "둘 다 뺀 글"), KEEP])
    before = slots(loads)
    done = sync(loads, [_node("n3")], [SHARED, KEEP])[2]
    after = slots(loads)
    assert (done["node_del"], done["chunk_del"], done["delete_failed"]) == (2, 1, 0)
    assert after["c1"] == before["c1"] and "c2" not in after


# ───────────────────── 노드의 쓰기 ─────────────────────

NODE = {"space": "resource", "node_type": "Document", "node_id": "c1", "properties": {"title": "노드 제목"}}


def _by_mcp(dep):
    return dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]


def _by_rest(dep):
    return _rest(dep, lambda api, auth, ctx: api.add_node(api.NodeRequest(pack_id=PACK, **NODE), auth, ctx))["stores"]


def _by_ingest(dep):
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=[NODE])
    assert (out["added_nodes"], out.get("node_errors")) == (1, []), out


def _by_promotion(dep):
    pytest.importorskip("crabharness")
    package = {"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [NODE], "edges": []}
    out = dep.mcp("harness_promotion_apply", package=package, pack_id=PACK)
    assert out["summary"] == {"nodes_written": 1, "edges_written": 0, "errors": 0}, out


@pytest.mark.parametrize("write", [_by_mcp, _by_rest, _by_ingest, _by_promotion])
def test_a_node_does_not_take_the_vector_of_a_source(loads, write):
    dep = loads.dep
    full(loads, [], [SHARED, KEEP])
    before = slots(loads)["c1"]
    dep.embedder.calls.clear()
    for _again in range(2):
        stores = write(dep)
        if stores is not None:
            assert stores.pop("vector") == VECTOR_OF_SOURCE
            assert stores.pop("sql") == REGISTRY_NOT_WRITTEN
            assert all(status.startswith("ok") for status in stores.values()), stores
    # `pack_ingest`는 팩의 앵커를 쓴다.
    embedded = [text for group, _held in dep.embedder.calls for text in group]
    assert not [text for text in embedded if not text.startswith("dataset:")] and slots(loads)["c1"] == before
    assert dep.graph.get_node("Document", "c1")["title"] == "노드 제목"
    assert dep.docs.get_node_doc("resource", "c1")["properties"]["title"] == "노드 제목"


def test_a_lost_anchor_does_not_take_or_embed_for_the_vector_of_a_source(loads):
    dep, anchor = loads.dep, f"dataset:{PACK}"
    full(loads, [], [{**SHARED, "id": anchor}])
    before = slots(loads)
    dep.embedder.calls.clear()
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=[NODE | {"node_id": "n5"}])
    assert (out["added_nodes"], out.get("node_errors")) == (1, []), out
    assert [text[:2] for group, _held in dep.embedder.calls for text in group] == ["n5"]
    assert dep.graph.get_node("Dataset", anchor) and slots(loads)[anchor] == before[anchor]


def test_a_text_at_the_id_of_a_source_tells_that_semantic_search_finds_the_source(loads):
    dep = loads.dep
    full(loads, [], [SHARED, KEEP])
    before = slots(loads)["c1"]
    out = dep.mcp("pack_ingest", pack_id=PACK, text="다른 글", source_id="c1")
    assert out["stores"]["evidence_node"] == "ok" and slots(loads)["c1"] == before
    assert [line for line in out["warnings"] if "another source_id" in line], out
    out = dep.mcp("pack_ingest", pack_id=PACK, text="다른 글", source_id="free")
    assert not [line for line in out.get("warnings", []) if "another source_id" in line], out


def test_the_stored_properties_sent_again_do_not_take_the_vector(loads):
    dep = loads.dep
    full(loads, [_node("c1")], [SHARED])
    before = slots(loads)
    stored = {k: v for k, v in dep.graph.get_node("Document", "c1").items()
              if k not in ("id", "space", "owner_id", "pack_id")}
    out = dep.mcp("ontology_add_node", pack_id=PACK, **(NODE | {"properties": stored}))
    assert out["stores"]["graph"] == "ok" and out["stores"]["vector"] == VECTOR_OF_SOURCE, out
    assert slots(loads) == before


def test_a_full_load_that_fails_on_the_chunk_keeps_the_vector_of_the_source(loads):
    full(loads, [_node("c1")], [SHARED])
    before = slots(loads)
    fail_on(loads, "내려야할글")
    assert full(loads, [_node("c1")], [SHARED]) == ((1, 0, 0), (0, 1))
    assert slots(loads) == before
    assert full(loads, [_node("c1")], [])[0] == (1, 0, 0)
    assert slots(loads) == before


def test_a_node_without_a_source_gets_its_vector(loads, monkeypatch):
    dep, asked, real = loads.dep, [], loads.dep.docs.get_source
    full(loads, [], [SHARED])
    monkeypatch.setattr(dep.docs, "get_source", lambda source_id: asked.append(source_id) or real(source_id))
    with principal_scope(dep.principal):
        for node_id, status in (("alone", "ok"), ("c1", VECTOR_OF_SOURCE)):
            stores = dep.builder.add_node("resource", "Document", node_id, {"title": "제목"}, pack_id=PACK)["stores"]
            assert stores["vector"] == status
    # 새 노드는 원문의 소유 팩을 먼저 확인한다(#1401). 단일 파일은 임베딩한 뒤 거래 안에서 다시 확인한다.
    again = 1 if dep.mode == "single" else 0
    assert asked == ["alone"] * (2 + again) + ["c1"] * (2 + again), asked
    asked.clear()
    # 증분 적재기는 벡터를 쓸지 스스로 확인하므로 노드의 쓰기는 새 노드의 소유 팩만 확인한다.
    assert loads([_node("n5"), _node("c1", label="제목", properties={"degree": 3})], [], prepared=False)[0][4] == 0
    assert asked == ["n5"] * (2 + again) + ["c1"], asked


@pytest.mark.parametrize("stored", [True, False])
def test_a_source_that_cannot_be_read_stops_the_vector_or_a_new_node(loads, monkeypatch, stored):
    """이미 있는 노드는 벡터만 쓰지 않는다. 새 노드는 id의 소유 팩을 모르므로 쓰지 않는다(#1401)."""
    dep = loads.dep
    full(loads, [], [SHARED])
    if stored:
        assert dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]["graph"] == "ok"
    before = slots(loads)

    def broken(_source_id):
        raise RuntimeError("private text")

    dep.embedder.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(dep.docs, "get_source", broken)
        out = dep.mcp("ontology_add_node", pack_id=PACK, **NODE)
    # 소유를 읽지 못한 계획은 글을 준비하고, 쓰기가 원문을 보호한다(#1412).
    dep.embedder.assert_outside(1)
    assert slots(loads) == before
    if stored:
        stores = out["stores"]
        assert stores.pop("vector") == "error: RuntimeError"
        assert stores.pop("sql") == REGISTRY_NOT_WRITTEN
        assert all(status.startswith("ok") for status in stores.values()), stores
        assert dep.graph.get_node("Document", "c1")["title"] == "노드 제목"
    else:
        assert "cannot verify existing ownership" in out["error"] and "private" not in out["error"]
        assert not dep.graph.get_nodes_by_id("c1") and dep.docs.get_node_doc("resource", "c1") is None
    # 다시 보내면 끝난다.
    assert dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]["vector"] == VECTOR_OF_SOURCE


# ───────────────────── 이미 바뀐 칸 ─────────────────────


def spoil(loads, node_id, text):
    """옛 판이 남긴 상태. 칸의 글과 값만 바꾼다."""
    meta = {"pack_id": PACK, "source": PACK, "node_id": node_id, "space": "resource"}
    vectors = loads.dep.embedder([text])
    with loads.raw() as dep:
        dep.vec.upsert_precomputed([text], [meta], [node_id], vectors)


def test_a_full_load_gives_each_slot_its_own_text_again(loads):
    """`packs repair-rows`는 단일 SQLite만 받는다. 다른 배치에서는 파일의 전량 적재가 고친다."""
    nodes = [_node("c1"), _node("n2")]
    full(loads, nodes, [SHARED, KEEP])
    right = slots(loads)
    spoil(loads, "c1", "c1 Document 노드 c1")
    spoil(loads, "n2", REMOVED)
    full(loads, nodes, [SHARED, KEEP])
    assert slots(loads) == right


@one_store
def test_the_plan_of_a_claim_status_does_not_embed_for_a_source(loads):
    dep = loads.dep
    claim = _node("c1", node_type="Claim", space="claim", label="", properties={"statement": "잠겨 있다"})
    full(loads, [claim], [SHARED])
    before = slots(loads)
    dep.embedder.calls.clear()
    out = dep.mcp("ontology_set_claim_status", node_id="c1", status="validated")
    assert out["stores"]["vector"] == VECTOR_OF_SOURCE and "partial" not in out
    assert dep.embedder.calls == [] and slots(loads) == before


def test_a_store_without_documents_has_no_source_to_protect():
    from opencrab.ontology.builder import vector_hold

    assert vector_hold(None, "a", PACK) is None
    assert vector_hold(SimpleNamespace(), "a", PACK) == "error: RuntimeError"
