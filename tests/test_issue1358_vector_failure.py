"""저장소별로 커밋할 때 실패한 벡터 칸은 다음 증분 적재가 채운다(#1358)."""

from unittest.mock import Mock

import pytest

from opencrab.auth import principal_scope
from opencrab.config import Settings
from opencrab.ontology.builder import VECTOR_OF_SOURCE
from opencrab.pack.audit import audit_packs
from opencrab.pack.ownership import create_pack
from opencrab.pack.source_writer import write_source
from tests._version_env import DIM, PACK
from tests._version_pg_env import PG_URL
from tests.test_issue1165_vector_slot import fail_on, full, slots, spoil
from tests.test_prepared_load import world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _node


def _counts(loads, label):
    return loads([_node("c1", label=label)], [], prepared=False)[0][:5]


def _failures(dep, step):
    rows = dep.docs.get_audit_log(limit=50, event_type="pack_load_end")
    return sorted(row["details"]["failed"] for row in rows if row["details"]["step"] == step)


def test_next_increment_replaces_the_old_node_text(world):  # noqa: F811
    loads = world()
    assert _counts(loads, "옛") == (1, 0, 0, 0, 0)
    before = slots(loads)
    fail_on(loads, "새")
    assert _counts(loads, "새") == (0, 0, 0, 0, 1)
    assert _failures(loads.dep, "nodes") == [0, 1]
    assert slots(loads) == (before if loads.dep.mode == "single" else {})
    loads.dep.embedder.before = lambda texts: None
    assert _counts(loads, "새") == (0, 1, 0, 0, 0)
    text = slots(loads)["c1"][0]
    assert "새" in text and "옛" not in text
    assert _counts(loads, "새") == (0, 0, 1, 0, 0)


@pytest.mark.parametrize("world", ["five"], indirect=True)
def test_outage_keeps_matching_node_and_source_vectors(world):  # noqa: F811
    """서버가 멈춰도 같은 글을 다시 실으면 벡터가 남는다. 글을 저장한 노드의 칸만 빈다."""
    loads = world()
    nodes = [_node("n1"), _node("n2")]
    chunks = [_chunk(5), _chunk(6)]
    assert full(loads, nodes, chunks) == ((2, 0, 0), (2, 0))
    before = slots(loads)
    fail_on(loads, "")
    assert full(loads, nodes, chunks) == ((0, 0, 2), (0, 2))
    assert slots(loads) == before
    by_node, by_chunk = loads([nodes[0], _node("n2", label="새 이름")],
                              [chunks[0], _chunk(6, "새 본문")], prepared=False)
    assert by_node[:5] == (0, 0, 1, 0, 1)
    assert by_chunk[:5] == (0, 0, 0, 1, 1)
    assert slots(loads) == {key: before[key] for key in ("n1", "c5", "c6")}


def _checks(dep):
    settings = Settings(LOCAL_DATA_DIR=str(dep.folder), EMBEDDING_BACKEND="openai", EMBED_DIM=DIM)
    return audit_packs(settings, PACK)["checks"]


@pytest.mark.parametrize("incremental", [True, False])
@pytest.mark.parametrize("retry", [True, False])
def test_failed_first_source_leaves_only_its_node_to_recover(world, monkeypatch, incremental, retry):  # noqa: F811
    """첫 원문을 쓰기 전에 이미 노드 벡터가 있다. 묶음 성공과 건별 재시도를 모두 본다."""
    loads = world()
    dep = loads.dep
    nodes = [_node("c1"), _node("c2")]
    full(loads, nodes, [])
    before = slots(loads)
    write = dep.docs.upsert_source
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)

    def reject(key, text, meta):
        if key == "c1":
            raise ValueError("원문 거부")
        return write(key, text, meta)

    with monkeypatch.context() as patch:
        patch.setattr(dep.docs, "upsert_source", reject)
        if retry:
            upsert = dep.vec.upsert_texts

            def split(texts, metadatas, ids):
                if len(ids) > 1:
                    raise ValueError("묶음 거부")
                return upsert(texts=texts, metadatas=metadatas, ids=ids)

            patch.setattr(dep.vec, "upsert_texts", split)
        result = loads(nodes, [_chunk(1), _chunk(2)], incremental=incremental, prepared=False)[1]
    assert result[:5] == ((1, 0, 0, 0, 1) if incremental else (1, 1))
    assert _failures(dep, "chunks") == [0, 1]
    assert dep.docs.get_source("c1") is None and slots(loads)["c2"][0] == "본문 2"
    if dep.mode == "single":
        delete.assert_not_called()
        assert slots(loads)["c1"] == before["c1"]
    else:
        delete.assert_called_once_with(["c1"], pack_id=PACK)
        assert "c1" not in slots(loads)
    counts = loads(nodes, [_chunk(2)], prepared=False)[0][:5]
    assert counts == ((0, 0, 2, 0, 0) if dep.mode == "single" else (0, 1, 1, 0, 0))
    assert slots(loads)["c1"] == before["c1"]


@pytest.mark.parametrize("incremental", [True, False])
def test_failed_chunk_vector_keeps_what_the_slot_already_holds(world, monkeypatch, incremental):  # noqa: F811
    """벡터를 쓰지 못하면 원문도 쓰지 않는다. 옛 원문과 노드의 벡터는 아직 맞으므로 남는다."""
    loads = world()
    dep = loads.dep
    nodes = [_node("c3")]
    full(loads, nodes, [_chunk(1), _chunk(2)])
    before = slots(loads)
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)
    fail_on(loads, "거부")
    chunks = [_chunk(1, "거부"), _chunk(2, "통과"), _chunk(3, "거부")]
    result = loads(nodes, chunks, incremental=incremental, prepared=False)[1]
    passed = 0 if dep.mode == "single" else 1
    assert result[:5] == ((0, passed, 0, 0, 3 - passed) if incremental else (passed, 3 - passed))
    delete.assert_not_called()
    after = slots(loads)
    assert after["c1"] == before["c1"] and after["c3"] == before["c3"]
    assert after["c2"][0] == ("통과" if passed else "본문 2")
    assert dep.docs.get_source("c1")["text"] == "본문 1" and dep.docs.get_source("c3") is None
    dep.embedder.before = lambda texts: None
    assert loads(nodes, chunks, prepared=False)[1][:5] == (1, 2 - passed, 0, passed, 0)
    assert {key: row[0] for key, row in slots(loads).items()} == {"c1": "거부", "c2": "통과", "c3": "거부"}


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("incremental", [True, False])
@pytest.mark.parametrize("retry", ["기록 실패", "임베딩 실패"])
def test_chunk_vector_without_its_source_is_cleared(world, monkeypatch, incremental, retry):  # noqa: F811
    """벡터를 쓴 뒤 적재 기록이 실패하면 원문을 쓰지 않는다. 건별 재시도가 어디서 실패해도 그 벡터를 지운다."""
    from opencrab.pack import load

    loads = world()
    dep = loads.dep
    nodes = [_node("c1")]
    full(loads, nodes, [_chunk(2)])
    before = slots(loads)
    record = load.record_pack_write

    def reject(*args, **kwargs):
        if kwargs.get("ingested") and slots(loads).get("c1", [""])[0] == "본문 1":
            if retry == "임베딩 실패":
                fail_on(loads, "")
            raise RuntimeError("적재 기록 거부")
        return record(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(load, "record_pack_write", reject)
        result = loads(nodes, [_chunk(1), _chunk(2, "새 글")], incremental=incremental, prepared=False)[1]
    assert dep.docs.get_source("c1") is None and "c1" not in slots(loads)
    if retry == "임베딩 실패":
        assert result[:5] == ((0, 0, 0, 0, 2) if incremental else (0, 2))
        # 옛 원문의 벡터로 되돌리지 못했다. 같은 입력의 다음 증분 적재가 원문과 함께 다시 쓴다.
        assert dep.docs.get_source("c2")["text"] == "본문 2" and slots(loads)["c2"][0] == "새 글"
        assert _checks(dep)["vector_text_differs"]["samples"] == ["c2"]
    dep.embedder.before = lambda texts: None
    loads(nodes, [_chunk(2, "새 글")], prepared=False)
    assert dep.docs.get_source("c2")["text"] == "새 글" and slots(loads)["c2"][0] == "새 글"
    assert slots(loads)["c1"] == before["c1"]


@pytest.mark.parametrize("answered", [False, True])
def test_only_the_failed_deferred_node_retry_clears_a_slot(world, monkeypatch, answered):  # noqa: F811
    """첫 원문이 없어 노드로 채울 때도 묶음에서 실패한 칸만 지운다. 서버가 쓸 수 없는 벡터로 답한 때도 같다(#1465)."""
    from opencrab.pack.load import load_chunks, load_nodes

    loads = world()
    dep = loads.dep
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)
    nodes = [_node("c1"), _node("c2")]
    with principal_scope(dep.principal), loads.lock():
        load_nodes(PACK, loads.file(nodes), dep.builder, {}, upcoming_source_ids={"c1", "c2"})
        if dep.mode != "single":
            # 미룬 칸에 원문 벡터만 남은 상태다.
            spoil(loads, "c1", "첫 원문")
            spoil(loads, "c2", "둘째 원문")
        if answered:
            dep.vec._ef = lambda texts: [
                [0.0] * len(vector) if "노드 c2" in text else vector for text, vector in zip(texts, dep.embedder(texts), strict=True)]
        else:
            fail_on(loads, "노드 c2")
        assert load_chunks(PACK, loads.file([]), dep.vec, dep.docs, sql=dep.sql) == (0, 1)
    assert set(slots(loads)) == {"c1"}
    if loads.dep.mode == "single":
        delete.assert_not_called()
    else:
        delete.assert_called_once_with(["c2"], pack_id=PACK)


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("incremental", [True, False])
def test_failed_document_write_restores_the_saved_source_text(world, monkeypatch, incremental, split):  # noqa: F811
    """저장된 원문이 의미 검색에서 빠지지 않게 그 글로 되돌린다."""
    loads = world()
    dep = loads.dep
    full(loads, [], [_chunk(1), _chunk(2)])
    before = slots(loads)
    chunks = [_chunk(1), _chunk(2, "새 글"), _chunk(3, "새 글 둘")]
    with monkeypatch.context() as patch:
        patch.setattr(dep.docs, "upsert_source", Mock(side_effect=RuntimeError))
        if split:
            upsert = dep.vec.upsert_texts

            def one_by_one(texts, metadatas, ids):
                if len(ids) > 1:
                    raise ValueError("묶음 거부")
                return upsert(texts=texts, metadatas=metadatas, ids=ids)

            patch.setattr(dep.vec, "upsert_texts", one_by_one)
        result = loads([], chunks, incremental=incremental, prepared=False)[1]
    assert result[:5] == ((0, 0, 0, 1, 2) if incremental else (0, 3))
    assert slots(loads) == before
    assert loads([], [_chunk(1), _chunk(2)], prepared=False)[1][:5] == (0, 0, 0, 2, 0)


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("document", [True, False])
def test_unreadable_text_keeps_the_original_failure(world, monkeypatch, document):  # noqa: F811
    loads = world()
    dep = loads.dep
    read = Mock(side_effect=OSError)
    if document:
        full(loads, [], [_chunk(1)])
        monkeypatch.setattr(dep.docs, "upsert_source", Mock(side_effect=RuntimeError))
        monkeypatch.setattr(dep.docs, "get_source", read)
        assert full(loads, [], [_chunk(1, "새 글")])[1] == (0, 1)
    else:
        _counts(loads, "옛")
        fail_on(loads, "새")
        # 첫 조회는 쓰기 전의 소유 확인이다. 실패를 처리하는 둘째 조회만 막는다.
        read.side_effect = [dep.vec.get_by_id("c1"), OSError]
        monkeypatch.setattr(dep.vec, "get_by_id", read)
        assert _counts(loads, "새") == (0, 0, 0, 0, 1)
    assert [call.args for call in read.call_args_list] == [("c1",)] * (1 if document else 2)
    assert _failures(dep, "chunks" if document else "nodes") == [0, 1]
    monkeypatch.undo()
    assert ("새 글" if document else "옛") in slots(loads)["c1"][0]


@pytest.mark.parametrize("world", ["five"], indirect=True)
def test_owner_read_failure_does_not_clear_a_slot(world, monkeypatch):  # noqa: F811
    loads = world()
    full(loads, [], [_chunk(1)])
    before = slots(loads)
    monkeypatch.setattr(loads.dep.docs, "foreign_node_ids", Mock(side_effect=RuntimeError))
    assert full(loads, [], [_chunk(1, "새")])[1] == (0, 1)
    assert slots(loads) == before


@pytest.mark.parametrize("failure", ["receipt", "exception", "document", "unavailable", "no_documents"])
def test_source_clears_only_a_failed_vector_write(world, monkeypatch, failure):  # noqa: F811
    dep = world().dep

    def write(text="본문"):
        with principal_scope(dep.principal):
            return write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph,
                                text=text, source_id="s1", pack_id=PACK)["stores"]

    assert write()["vector"].startswith("ok")
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)
    if failure == "receipt":
        monkeypatch.setattr(dep.vec, "upsert_texts", Mock(side_effect=RuntimeError))
        monkeypatch.setattr(dep.vec, "upsert_precomputed", Mock(side_effect=RuntimeError))
    elif failure == "exception":
        monkeypatch.setattr(dep.hybrid, "ingest", Mock(side_effect=RuntimeError))
    elif failure == "unavailable":
        monkeypatch.setattr(dep.hybrid, "ingest", Mock(return_value={"stores": {"vector": "unavailable"}}))
    elif failure == "document":
        monkeypatch.setattr(dep.docs, "upsert_source", Mock(side_effect=RuntimeError))
    else:
        monkeypatch.setattr(dep.hybrid, "ingest", Mock(side_effect=RuntimeError))
        if failure == "no_documents":
            monkeypatch.setattr("opencrab.pack.source_writer._docs_available", lambda docs: False)
    write()
    delete.assert_not_called()
    assert dep.vec.get_by_id("s1")["document"] == "본문"
    stores = write("새 본문")
    if dep.mode == "single" or failure not in ("receipt", "exception"):
        delete.assert_not_called()
        assert dep.vec.get_by_id("s1")["document"] == "본문"
    else:
        assert stores["vector"] == "error: RuntimeError"
        delete.assert_called_once_with(["s1"], pack_id=PACK)
        assert dep.vec.get_by_id("s1") is None


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("old, reported", [("옛", True), ("새벽", False)])
def test_delete_failure_keeps_the_error_even_when_audit_misses_it(world, monkeypatch, old, reported):  # noqa: F811
    """새 값이 옛 글 안에 이미 있으면 본문 속성 검사로는 찾지 못한다."""
    loads = world()
    dep = loads.dep
    _counts(loads, old)
    delete = Mock(side_effect=OSError)
    monkeypatch.setattr(dep.vec, "delete", delete)
    fail_on(loads, "새")
    assert _counts(loads, "새") == (0, 0, 0, 0, 1)
    delete.assert_called_once_with(["c1"], pack_id=PACK)
    assert _failures(dep, "nodes") == [0, 1]
    assert old in slots(loads)["c1"][0]
    checks = _checks(dep)
    assert checks["vector_text_incomplete"]["samples"] == (["c1"] if reported else [])
    assert checks["vector_text_differs"]["count"] == 0


def test_same_content_keeps_the_vector_even_when_the_text_order_differs(world, monkeypatch):  # noqa: F811
    """내용이 같으면 저장된 노드가 바뀌지 않는다. 차례가 다른 글의 벡터도 맞으므로 남긴다."""
    loads = world()
    dep = loads.dep

    def add(key, **values):
        with principal_scope(dep.principal):
            return dep.builder.add_node("resource", "Document", key, values, pack_id=PACK)["stores"]

    full(loads, [], [_chunk(1)])
    assert add("c1", title="제목")["vector"] == VECTOR_OF_SOURCE
    assert add("n2", title="제목", alpha="하나", beta="둘")["vector"] == "ok"
    before = slots(loads)
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)
    fail_on(loads, "")
    assert add("c1", title="제목")["vector"] == VECTOR_OF_SOURCE
    assert add("n2", beta="둘", alpha="하나", title="제목")["vector"].startswith("error:")
    assert full(loads, [_node("n2", label="다른 노드")], [])[0] == (0, 0, 1)
    # 적재기는 문서만 잃은 노드도 다이제스트를 주고 다시 쓴다.
    with principal_scope(dep.principal):
        again = dep.builder.add_node("resource", "Document", "n2", {"title": "제목", "beta": "둘", "alpha": "하나"}, pack_id=PACK,
                                     _expected_current_digest=dep.graph.get_node_digest("n2", node_type="Document"))
    assert again["stores"]["graph"] == ("ok" if dep.mode != "single" else "error: rolled back")
    assert again["stores"]["vector"].startswith("error:")
    delete.assert_not_called()
    assert slots(loads) == before


@pytest.mark.parametrize("world", ["five"], indirect=True)
@pytest.mark.parametrize("incremental", [True, False])
def test_a_source_with_broken_metadata_can_still_be_loaded_again(world, incremental):  # noqa: F811
    """소유 확인이 깨진 메타데이터를 읽다 멈추지 않는다. 다시 실으면 행이 고쳐진다."""
    loads = world()
    conn = loads.dep.docs._conn
    full(loads, [], [_chunk(1), _chunk(2)])
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='doc_sources' AND sql LIKE '%json%'").fetchall():
        conn.execute(f"DROP INDEX {name}")  # 옛 저장소에는 JSON 색인이 없다. 있으면 이런 행을 넣을 수 없다.
    conn.execute("UPDATE doc_sources SET metadata='{깨짐' WHERE source_id='c1'")
    conn.commit()
    result = loads([], [_chunk(1, "새 글"), _chunk(2)], incremental=incremental, prepared=False)[1]
    assert result[4 if incremental else 1] == 0
    assert loads.dep.docs.get_source("c1")["metadata"]["pack_id"] == PACK and slots(loads)["c1"][0] == "새 글"


@pytest.mark.parametrize("world", ["five"], indirect=True)
def test_a_source_without_pack_id_is_restored_too(world, monkeypatch):  # noqa: F811
    """옛 원문은 `source`로 소유 팩을 적었다. 벡터 저장소는 `pack_id`가 없는 쓰기를 거부하므로 채워서 되돌린다."""
    loads = world()
    dep = loads.dep
    full(loads, [], [_chunk(1)])
    metadata = {key: value for key, value in dep.docs.get_source("c1")["metadata"].items() if key != "pack_id"}
    dep.docs.upsert_source("c1", "본문 1", metadata)
    monkeypatch.setattr(dep.docs, "upsert_source", Mock(side_effect=RuntimeError))
    assert full(loads, [], [_chunk(1, "새 글")])[1] == (0, 1)
    vector = dep.vec.get_by_id("c1")
    assert vector["document"] == "본문 1" and vector["metadata"]["pack_id"] == PACK


@pytest.mark.parametrize("incremental", [True, False])
def test_unwritten_chunk_keeps_a_node_vector_with_the_same_text(world, monkeypatch, incremental):  # noqa: F811
    """칸의 글이 청크의 글과 같아도 이번에 쓴 벡터가 아니면 지우지 않는다."""
    loads = world()
    dep = loads.dep
    nodes = [_node("c1")]
    full(loads, nodes, [])
    before = slots(loads)
    delete = Mock(wraps=dep.vec.delete)
    monkeypatch.setattr(dep.vec, "delete", delete)
    fail_on(loads, "")
    result = loads(nodes, [_chunk(1, before["c1"][0])], incremental=incremental, prepared=False)[1]
    assert result[:5] == ((0, 0, 0, 0, 1) if incremental else (0, 1))
    delete.assert_not_called()
    assert slots(loads) == before


@pytest.mark.parametrize("world", ["five", pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="PostgreSQL 시험 주소가 없다."))],
                         indirect=True)
@pytest.mark.parametrize("incremental", [True, False])
@pytest.mark.parametrize("owner", [{"pack_id": PACK, "source": "다른 이름"}, {"source": PACK}, {"pack_id": "", "source": PACK}])
def test_another_pack_cannot_take_a_source_that_has_no_node_and_no_vector(world, incremental, owner):  # noqa: F811
    loads = world()
    dep = loads.dep
    create_pack(dep.sql, dep.user_id, "p-second")
    dep.docs.upsert_source("c1", "본문 1", owner)
    dep.docs.upsert_source("c3", "주인 없음", {})
    assert "c1" not in slots(loads) and not dep.graph.get_nodes_by_id("c1")
    result = loads([], [_chunk(1, "남의 글"), _chunk(2), _chunk(3)], incremental=incremental, prepared=False, pack="p-second")[1]
    assert result[:5] == ((2, 0, 0, 0, 1) if incremental else (2, 1))
    source = dep.docs.get_source("c1")
    assert source["text"] == "본문 1" and source["metadata"] == owner
    assert dep.vec.get_by_id("c1") is None and dep.vec.get_by_id("c2")["metadata"]["pack_id"] == "p-second"
    assert loads([], [_chunk(1)], prepared=False)[1][4] == 0
    assert slots(loads)["c1"][0] == "본문 1"


@pytest.mark.skipif(not PG_URL, reason="PostgreSQL 시험 주소가 없다.")
def test_shared_pg_rolls_back_without_deleting_vectors(tmp_path, monkeypatch):
    from tests._pack_dates_env import DatesEnv

    env = DatesEnv("pg-unit", tmp_path / "store", monkeypatch)
    try:
        delete = Mock(wraps=env.vec.delete)
        monkeypatch.setattr(env.vec, "delete", delete)
        monkeypatch.setattr(env.vec, "upsert_precomputed", Mock(side_effect=RuntimeError))
        assert env.node("a")["stores"]["vector"] == "error: RuntimeError"
        assert env.source("s1")["stores"]["vector"] == "error: RuntimeError"
        delete.assert_not_called()
        assert env.vec.get_by_id("a") and env.vec.get_by_id("s1")
    finally:
        env.close()
