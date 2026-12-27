"""판본 미리보기와 노드 임베딩 준비가 다른 팩의 칸을 확인한다(#1412)."""

from contextlib import nullcontext

import pytest

from opencrab.pack import load
from opencrab.pack.ownership import create_pack
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import write
from opencrab.versions.errors import VersionWriteError
from tests._version_env import OTHER, PACK, VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_single_incremental_load import _node
from tests.test_versions_write_pg import db  # noqa: F401


@pytest.fixture(params=["sqlite", pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="PG 미설정"))])
def store(request, tmp_path, monkeypatch):
    if request.param == "pg":
        env = request.getfixturevalue("db")
        create_pack(env.sql, env.user_id, OTHER)
        yield env
        return
    env = VersionEnv(tmp_path / "store", monkeypatch)
    try:
        yield env
    finally:
        env.close()


def _seed(env, key, slot, pack):
    meta = {"pack_id": pack, "title": "비공개 글"}
    if slot == "source":
        env.docs.upsert_source(key, "비공개 글", meta)
    elif slot == "doc":
        env.docs.upsert_node_doc("resource", "Document", key, meta)
    elif slot == "vector":
        env.vec.upsert_precomputed(["비공개 글"], [meta], [key], [[0.3] * env.vec._dim])
    elif slot == "graph":
        env.graph.upsert_node("Document", key, meta, "resource")


def _target(store, slot, pack=OTHER):
    single = isinstance(store, VersionEnv)
    with shared_write_unit(store.sql) if single else nullcontext():
        if single:
            store.shared.validate_pack_writes({pack: store.shared.pack_incarnation(pack)})
            store.shared._uow.requested_pack = pack
        _seed(store, "law:X", slot, pack)


def _compare(store, items, conflict):
    snapshot = store.counts if isinstance(store, VersionEnv) else store.snapshot
    before = snapshot()
    preview = store.record(batch(*items, dry_run=True))
    assert snapshot() == before
    row = preview["items"][-1]
    if not conflict:
        saved = store.record(batch(*items))
        assert [i["result"] for i in preview["items"]] == [i["result"] for i in saved["items"]] == ["recorded"] * len(items)
        return
    with pytest.raises(VersionWriteError) as caught:
        store.record(batch(*items))
    actual = caught.value.payload()
    assert actual["error"] == row["result"] == "version_owner_mismatch", (row, actual)
    assert {key: row.get(key) for key in ("error", "item", "version_id", "detail")} == actual, (row, actual)
    assert "state" not in row and OTHER not in str(preview) and "비공개 글" not in str(preview)
    assert snapshot() == before


@pytest.mark.parametrize("slot", ["empty", "source", "doc", "vector", "graph"])
def test_target_slots(store, slot):
    _target(store, slot)
    _compare(store, [law_item("law:first"), law_item("law:X")], slot != "empty")


@pytest.mark.parametrize("slot", ["revision", "body", "chunk", "edge"])
def test_content_slots(store, slot, monkeypatch):
    """예약 id에 남은 다른 팩의 행을 저장소의 읽기에서 재현한다."""
    item = law_item("law:X", chunks=["조각"], edges=[{"relation": "cites", "to_id": "law:Y"}])
    items = [law_item("law:Y"), item]
    cid = write.parse_batch(batch(*items)).items[1].content_id
    foreign = {"pack_id": OTHER, "title": "비공개 글"}
    if slot == "edge":
        def edge(self, kind, key, relation, to_type, to_id):
            if (kind, key, relation, to_type, to_id) == ("Document", cid, "cites", "Document", "law:Y"):
                return foreign
            return None
        monkeypatch.setattr(type(store.graph), "get_edge", edge)
    elif slot == "revision":
        monkeypatch.setattr(type(store.docs), "get_node_doc",
                            lambda self, space, uid: {"properties": foreign} if uid == cid else None)
    elif slot == "body":
        monkeypatch.setattr(type(store.docs), "foreign_node_ids",
                            lambda self, ids, pack, **kw: {cid} & set(ids))
    else:
        monkeypatch.setattr(type(store.docs), "get_source",
                            lambda self, uid: {"metadata": foreign} if uid == cid + "#1" else None)
    _compare(store, items, True)


@pytest.mark.parametrize("reverse", [False, True])
def test_batch_endpoints(store, reverse):
    first = law_item("law:X", valid_to="2026-02-01")
    cid = write.parse_batch(batch(first)).items[0].content_id
    later = law_item("law:X", "next", valid_from="2026-02-01",
                     edges=[{"relation": "cites", "to_id": key} for key in ("law:X", cid)])
    _compare(store, [later, first] if reverse else [first, later], False)


@pytest.mark.parametrize("slot", ["graph", "source", "doc", "vector"])
def test_preview_snapshot(store, monkeypatch, slot):
    """첫 읽기 뒤에 다른 연결이 확정한다. 다음 요청부터만 그 행을 본다."""
    plan = write._Planner.plan

    def insert(planner, item):
        _target(store, slot)
        return plan(planner, item)

    data = batch(law_item("law:X"), dry_run=True)
    with monkeypatch.context() as patch:
        patch.setattr(write._Planner, "plan", insert)
        assert store.record(data)["items"][0]["result"] == "recorded"
    assert store.record(data)["items"][0]["result"] == "version_owner_mismatch"


def test_existing_target_is_not_rewritten(store):
    """기존 노드를 논리 대상으로 등록할 때 노드 문서를 새로 쓰지 않는다."""
    _target(store, "graph", PACK)
    _target(store, "doc")
    _compare(store, [law_item("law:X")], False)
    assert store.docs.get_node_doc("resource", "law:X")["properties"]["pack_id"] == OTHER


def test_foreign_evidence_keeps_the_calculated_version_id(store):
    other = law_item("law:other", body="비공개 글")
    store.record(batch(other, pack=OTHER))
    source = write.parse_batch(batch(other)).items[0].content_id
    item = law_item("law:own", evidence=[{"purpose": "basis", "source_id": source}])
    _compare(store, [item], True)
    row = store.record(batch(item, dry_run=True))["items"][0]
    assert row["version_id"] == write.parse_batch(batch(item)).items[0].version_id


def test_edge_grammar_precedes_ownership(store, monkeypatch):
    items = [law_item("a"), law_item("b", edges=[{"relation": "not_a_relation", "to_id": "a"}])]
    seen = []

    def foreign(self, *args):
        seen.append(args)
        return {"pack_id": OTHER}

    monkeypatch.setattr(type(store.graph), "get_edge", foreign)
    preview = store.record(batch(*items, dry_run=True))["items"][1]
    with pytest.raises(VersionWriteError) as caught:
        store.record(batch(*items))
    assert preview["result"] == caught.value.error == "invalid_request"
    assert preview["detail"] == caught.value.detail and not seen


@pytest.mark.skipif(not PG_URL, reason="PG 미설정")
def test_pg_read_error_does_not_abort_the_next_preview(db, monkeypatch):  # noqa: F811
    """첫 항목의 조회에서 서버가 SQL 오류를 낸다. 다음 항목은 같은 시점의 행을 읽는다."""
    original = type(db.vec).get_by_id

    def fail_first(self, key):
        if key == "broken":
            with self._pg_connection() as conn:
                conn.exec_driver_sql("SELECT 1 / 0")
        return original(self, key)

    monkeypatch.setattr(type(db.vec), "get_by_id", fail_first)
    items = [law_item("broken"), law_item("ok")]
    before = db.snapshot()
    first, second = db.record(batch(*items, dry_run=True))["items"]
    assert first["result"] == "version_owner_mismatch" and "state" not in first
    assert second["result"] == "recorded"
    with pytest.raises(VersionWriteError) as caught:
        db.record(batch(*items))
    assert caught.value.error == first["result"] and caught.value.detail == first["detail"]
    assert db.snapshot() == before


@pytest.mark.parametrize("world", ["single"], indirect=True)
def test_closing_a_read_view_keeps_the_stores_resources(world):  # noqa: F811
    env = world().dep.env
    reader, token = env.docs._fts_read_conn(), env.docs._bm25_token
    with env.shared.read_transaction() as snapshot:
        for store in (env.docs, env.graph, env.vec):
            store.read_view(snapshot).close()
        assert snapshot.execute("SELECT 1").fetchone()[0] == 1
    assert token() is not None and env.docs._fts_read_conn() is reader
    assert reader.execute("SELECT 1").fetchone()[0] == 1


def _occupied(open_store):
    loads = open_store()
    create_pack(loads.dep.sql, loads.dep.user_id, SECOND)
    with loads.raw() as dep:
        for slot in ("source", "doc", "vector"):
            _seed(dep, slot, slot, PACK)
    return loads


def test_node_requests_skip_foreign_text(world):  # noqa: F811
    loads = _occupied(world)
    dep = loads.dep
    nodes = [{"node_id": key, "node_type": "Document", "space": "resource", "properties": {"title": key}}
             for key in ("source", "doc", "vector")]
    for node in nodes:
        answer = dep.mcp("ontology_add_node", pack_id=SECOND, **node)
        assert "different pack" in str(answer), answer
        assert not dep.embedder.calls, dep.embedder.calls
    free = {**nodes[0], "node_id": "free"}
    answer = dep.mcp("pack_ingest", pack_id=SECOND, nodes=[*nodes, free])
    assert answer["reject_codes"] == ["foreign_pack_identity"], answer
    assert answer["added_nodes"] == 1
    texts = [text for group, _ in dep.embedder.calls for text in group if not text.startswith("dataset:")]
    assert len(texts) == 1 and texts[0].startswith("free "), texts


@pytest.mark.parametrize("as_text", [False, True])
def test_unreadable_node_owner_leaves_the_decision_to_the_writer(world, monkeypatch, as_text):  # noqa: F811
    dep = world().dep
    original = dep.vec.get_by_id

    def unavailable(key):
        if key == "free" and not dep.embedder.locked():
            raise OSError("읽기 실패")
        return original(key)

    monkeypatch.setattr(dep.vec, "get_by_id", unavailable)
    node = {"node_id": "free", "node_type": "Document", "space": "resource", "properties": {"title": "제목"}}
    args = {"text": "본문", "source_id": "free", "text_as_node": True} if as_text else {"nodes": [node]}
    answer = dep.mcp("pack_ingest", pack_id=PACK, **args)
    assert answer["status"] == "ok", answer
    assert original("free")["metadata"]["pack_id"] == PACK
    assert [held for group, held in dep.embedder.calls for text in group if text.startswith("free ")] == [False]


@pytest.mark.parametrize("incremental", [True, False])
def test_load_skips_foreign_text(world, incremental):  # noqa: F811
    results = []
    for prepared in (False, True):
        loads = _occupied(world)
        with loads.raw() as dep:
            _seed(dep, "graph", "graph", PACK)
            dep.docs.upsert_source("legacy", "옛 글", {"source": PACK})
        nodes = [_node(key) for key in ("source", "doc", "vector", "graph", "legacy", "free")]
        before = loads.rows()
        counts = loads(nodes, [], pack=SECOND, prepared=prepared, incremental=incremental)
        assert loads.rows() == before
        results.append((counts, loads.rows(SECOND)))
    assert results[0] == results[1]
    assert set(results[1][1]["nodes"]) == {"free"}
    assert len(loads.texts) == 1 and loads.texts[0][0].startswith("free ") and not loads.held, loads.texts


def test_loader_prepares_an_existing_node_over_a_foreign_source(world):  # noqa: F811
    """이미 있는 자기 노드는 다른 팩의 원문이 같은 id에 있어도 바꿀 수 있다(#1401)."""
    loads = world()
    create_pack(loads.dep.sql, loads.dep.user_id, SECOND)
    loads([_node("kept")], [], pack=SECOND, prepared=False)
    with loads.raw() as dep:
        _seed(dep, "kept", "source", PACK)
    counts = loads([_node("kept", label="새 제목")], [], pack=SECOND, prepared=True)
    assert counts[0][:5] == (0, 1, 0, 0, 0)
    assert len(loads.texts) == 1 and not loads.held
    assert dep.docs.get_source("kept")["metadata"]["pack_id"] == PACK


@pytest.mark.parametrize("incremental", [True, False])
def test_node_only_needs_the_document_of_its_space(world, incremental):  # noqa: F811
    loads = _occupied(world)
    if incremental:
        loads([_node("old")], [], pack=SECOND, prepared=False)
    with loads.raw() as dep:
        for key in ("old", "new"):
            dep.docs.upsert_node_doc("concept", "Concept", key, {"pack_id": PACK})
    before = loads.rows()
    loads([_node("old", label="다른 제목"), _node("new"), _node("doc")], [], pack=SECOND,
          prepared=True, incremental=incremental)
    assert not loads.held and {text.split()[0] for text, _ in loads.texts} == {"old", "new"}
    assert set(loads.rows(SECOND)["vectors"]) == {"old", "new"} and loads.rows() == before


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("incremental", [True, False])
def test_legacy_slots_match_the_writer(world, incremental):  # noqa: F811
    loads = _occupied(world)
    with loads.raw() as dep:
        dep.docs.upsert_source("number", "옛 글", {"source": 42})
        dep.graph.upsert_node("Document", "bare", {"title": "옛 제목"}, "resource")
    loads([_node("bare"), _node("number")], [], pack=SECOND, prepared=True, incremental=incremental)
    assert [(text.split()[0], held) for text, held in loads.texts] == [("number", False)]
    assert set(loads.rows(SECOND)["vectors"]) == {"number"}


@pytest.mark.parametrize("incremental", [True, False])
def test_bad_id_does_not_disable_the_other_checks(world, incremental):  # noqa: F811
    loads = _occupied(world)
    with loads.raw() as dep:
        _seed(dep, "graph", "graph", PACK)
    rows = [_node(key) for key in ("bad\ud800", "graph", "source", "doc", "vector", "free")]
    blocked, _ = load._node_plan_batch(dep.builder, SECOND, rows, {"nodes": {}}, incremental)
    assert blocked & {"graph", "source", "doc", "vector", "free"} == {"graph", "source", "doc", "vector"}


def test_load_retries_after_failed_preparation(world, monkeypatch):  # noqa: F811
    """소유 조회와 미리 임베딩을 실패시킨다. 잠금 안에서 쓰기가 성공과 거부를 정한다."""
    loads = _occupied(world)
    dep = loads.dep

    def unavailable(*args, **kwargs):
        raise RuntimeError("읽기 실패")

    def fail_before_lock(texts):
        if not dep.embedder.locked():
            raise OSError("임베딩 실패")

    monkeypatch.setattr(dep.docs, "foreign_node_ids", unavailable)
    dep.embedder.before = fail_before_lock
    counts = loads([_node("source"), _node("free")], [], pack=SECOND, prepared=True)
    assert counts[0][:5] == (1, 0, 0, 1, 0)
    assert [(text.split()[0], held) for text, held in loads.texts] == [
        ("source", False), ("free", False), ("free", True)]
    assert dep.docs.get_source("source")["metadata"]["pack_id"] == PACK
    assert set(loads.rows(SECOND)["vectors"]) == {"free"}


@pytest.mark.parametrize("world", ["single"], indirect=True)
@pytest.mark.parametrize("incremental", [True, False])
def test_load_batches_reads(world, incremental):  # noqa: F811
    """같은 묶음에서 노드 수만 늘려 준비 단계의 SQL 문 수를 견준다."""
    loads = world()
    dep = loads.dep

    def reads(size):
        item = load.LoadInput(PACK, loads.file([_node(f"free{i}") for i in range(size)]), incremental=incremental)
        queries = []
        dep.env.conn.set_trace_callback(queries.append)
        try:
            assert len(list(load._pack_texts(item, dep.builder, dep.principal, set(), {}))) == size
        finally:
            dep.env.conn.set_trace_callback(None)
        return len([sql for sql in queries if not sql.startswith("--")])

    small, large = reads(2), reads(100)
    assert 0 < small == large, (small, large)


@pytest.mark.parametrize("world", ["single"], indirect=True)
def test_removed_chunk_keeps_a_foreign_vector_out_of_the_plan(world):  # noqa: F811
    """마감에서 청크가 빠져도 다른 팩이 쥔 칸에 노드 글을 준비하지 않는다."""
    loads = world()
    dep = loads.dep
    _target(dep.env, "graph", PACK)
    _target(dep.env, "source", PACK)
    item = load.LoadInput(PACK, loads.file([_node("law:X")]), loads.file([]))

    def texts():
        return list(load._pack_texts(item, dep.builder, dep.principal, set(), {}))

    assert len(texts()) == 1
    _target(dep.env, "doc")
    assert len(texts()) == 1, "마감은 노드 문서를 덮지 않고 벡터 칸만 채운다"
    _target(dep.env, "vector")
    assert texts() == []
