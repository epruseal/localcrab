"""원문과 노드가 같은 id를 쓸 때 벡터 칸 하나의 글(#1165). 합성 자료와 가짜 임베딩만 쓴다.

- 청크를 지우면 그 글은 어느 검색에도 나오지 않는다. 남은 노드는 자기 글로 검색된다.
- 노드를 쓰는 어느 입구도 같은 팩의 원문의 벡터를 바꾸지 않는다.
- 이미 바뀐 칸은 진단이 세고 증분 적재가 고친다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import VECTOR_OF_SOURCE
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
def test_the_text_of_a_removed_chunk_is_not_found_and_the_node_is(loads, prepared):
    node = _node("c1", label="펌프 안내")
    full(loads, [node, _node("n2")], [SHARED, KEEP])
    assert "내려야할글" in answer(loads, "밸브 점검")
    by_node, by_chunk, done = sync(loads, [node, _node("n2")], [KEEP], prepared=prepared)
    assert (by_node, by_chunk) == ((0, 0, 2, 0, 0), (0, 0, 0, 1, 0))
    assert (done["chunk_del"], done["node_del"], done["delete_failed"], done["delete_deferred"]) == (1, 0, 0, 0)
    assert [held for _text, held in loads.texts] == [not prepared]
    for options in ({}, {"use_bm25": False, "use_fts": False}, {"use_bm25": True, "use_fts": True}):
        assert "내려야할글" not in answer(loads, "밸브 점검", **options)
    assert "펌프 안내" in answer(loads, "펌프", use_bm25=False, use_fts=False)
    kept = slots(loads)["c1"]
    assert (words(kept), kept[2]) == node_slot(loads, node)
    # 다음 증분은 할 일이 없다.
    again = sync(loads, [node, _node("n2"), _node("z9", label="펌프 안내")], [KEEP])
    assert again[:2] == ((0, 0, 3, 0, 0), (0, 0, 0, 1, 0)) and slots(loads)["c1"] == kept


def test_a_changed_node_gives_its_new_text_to_the_slot_of_the_removed_chunk(loads):
    full(loads, [_node("c1", label="옛 이름")], [SHARED, KEEP])
    by_node, _by_chunk, done = sync(loads, [_node("c1", label="새 이름")], [KEEP])
    assert by_node == (0, 1, 0, 0, 0) and done["delete_failed"] == 0
    text = slots(loads)["c1"][0]
    assert "새 이름" in text and "옛 이름" not in text and "내려야할글" not in text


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
    before = slots(loads)
    dep.embedder.calls.clear()
    for _again in range(2):
        stores = write(dep)
        if stores is not None:
            assert stores.pop("vector") == VECTOR_OF_SOURCE
            assert all(status.startswith("ok") for status in stores.values()), stores
    assert dep.embedder.calls == [] and slots(loads) == before
    assert dep.graph.get_node("Document", "c1")["title"] == "노드 제목"
    assert dep.docs.get_node_doc("resource", "c1")["properties"]["title"] == "노드 제목"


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


def test_a_node_without_a_source_gets_its_vector_after_one_read(loads, monkeypatch):
    dep, asked, real = loads.dep, [], loads.dep.docs.get_source
    full(loads, [], [SHARED])
    monkeypatch.setattr(dep.docs, "get_source", lambda source_id: asked.append(source_id) or real(source_id))
    with principal_scope(dep.principal):
        for node_id, status in (("alone", "ok"), ("c1", VECTOR_OF_SOURCE)):
            stores = dep.builder.add_node("resource", "Document", node_id, {"title": "제목"}, pack_id=PACK)["stores"]
            assert stores["vector"] == status
    assert asked == ["alone", "c1"]
    asked.clear()
    # 증분 적재기는 스스로 확인하므로 노드의 쓰기가 다시 읽지 않는다.
    assert loads([_node("n5"), _node("c1", label="제목", properties={"degree": 3})], [], prepared=False)[0][4] == 0
    assert asked == ["n5", "c1"]


def test_a_source_that_cannot_be_read_stops_only_the_vector(loads, monkeypatch):
    dep = loads.dep
    full(loads, [], [SHARED])
    before = slots(loads)

    def broken(_source_id):
        raise RuntimeError("private text")

    dep.embedder.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(dep.docs, "get_source", broken)
        stores = dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]
    assert stores.pop("vector") == "error: RuntimeError"
    assert all(status.startswith("ok") for status in stores.values()), stores
    assert dep.embedder.calls == [] and slots(loads) == before
    assert dep.graph.get_node("Document", "c1")["title"] == "노드 제목"
    # 다시 보내면 끝난다.
    assert dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]["vector"] == VECTOR_OF_SOURCE


# ───────────────────── 이미 바뀐 칸 ─────────────────────


def spoil(loads, node_id, text):
    """옛 판이 남긴 상태. 칸의 글과 값만 바꾼다."""
    meta = {"pack_id": PACK, "source": PACK, "node_id": node_id, "space": "resource"}
    vectors = loads.dep.embedder([text])
    with loads.raw() as dep:
        dep.vec.upsert_precomputed([text], [meta], [node_id], vectors)


@pytest.mark.parametrize("meta", [{}, {"metadata": {"theme": "새 값"}}], ids=["same", "metadata-changed"])
@pytest.mark.parametrize("prepared", [False, True])
def test_the_incremental_load_writes_a_wrong_slot_again(loads, prepared, meta):
    nodes = [_node("c1"), _node("n2")]
    full(loads, nodes, [SHARED | meta, KEEP])
    right = slots(loads)
    full(loads, nodes, [SHARED, KEEP])
    spoil(loads, "c1", "c1 Document 노드 c1")
    by_node, by_chunk, done = sync(loads, nodes, [SHARED | meta, KEEP], prepared=prepared)
    assert (by_node, by_chunk, done["delete_failed"]) == ((0, 0, 2, 0, 0), (0, 1, 0, 1, 0), 0)
    assert loads.texts == [(REMOVED, not prepared)] and slots(loads) == right
    assert sync(loads, nodes, [SHARED | meta, KEEP])[1] == (0, 0, 0, 2, 0) and loads.texts == []


def test_a_text_that_cannot_be_read_does_not_stop_the_load(loads, monkeypatch, caplog):
    full(loads, [_node("c1")], [SHARED, KEEP])

    def broken(_pack_id):
        raise RuntimeError("private text")

    monkeypatch.setattr(loads.dep.vec, "pack_documents", broken)
    assert sync(loads, [_node("c1")], [SHARED, KEEP])[1] == (0, 0, 0, 2, 0)
    assert "reason=vector_text_read_failed" in caplog.text and "private text" not in caplog.text


@one_store
def test_a_full_load_gives_a_node_without_a_source_its_text_again(loads):
    """원문 없이 뺀 글만 남은 칸은 증분 적재가 보지 않는다. 진단이 세고 전량 적재가 고친다."""
    full(loads, [_node("n2")], [KEEP])
    right = slots(loads)
    spoil(loads, "n2", REMOVED)
    assert sync(loads, [_node("n2")], [KEEP])[0] == (0, 0, 1, 0, 0) and slots(loads) != right
    full(loads, [_node("n2")], [])
    assert slots(loads) == right


def test_the_documents_of_a_pack_are_those_of_that_pack(loads):
    full(loads, [_node("n2")], [SHARED, KEEP])
    assert dict(loads.dep.vec.pack_documents(PACK)) == {key: slot[0] for key, slot in slots(loads).items()}
    assert list(loads.dep.vec.pack_documents("other")) == []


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
