"""청크 하나가 잘못돼도 같은 묶음의 다른 글과 벡터는 함께 저장한다."""

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.leg_failure import VECTOR_FAILED
from opencrab.pack import load
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import dep  # noqa: F401


def _load(env, path, rows, incremental, pack=PACK):
    path.write_text("".join(json.dumps({"id": key, "text": text}) + "\n" for key, text in rows))
    with principal_scope(env.principal):
        if incremental:
            result = load.load_chunks_incremental(pack, path, env.vec, env.docs, {}, sql=env.sql)
            return result[0], result[4]
        return load.load_chunks(pack, path, env.vec, env.docs, sql=env.sql)


@pytest.mark.parametrize("incremental", [False, True])
def test_bad_middle_vector(dep, tmp_path, incremental):  # noqa: F811
    rows = [("a", "pine"), ("b", "clover"), ("c", "reed")]

    def faulty(texts):
        vectors = dep.embedder(texts)
        for text, vector in zip(texts, vectors):
            if text == "clover":
                vector[0] = float("nan")
        return vectors

    dep.vec._ef = faulty
    path = tmp_path / "chunks.jsonl"
    assert _load(dep, path, rows, incremental) == (2, 1)
    assert dep.docs.get_source("b") is None and dep.vec.get_by_id("b") is None
    found = {r["id"]: r["embedding"] for r in dep.vec.export_pack_vectors(PACK)}
    assert set(found) == {"a", "c"}
    for key, text in rows[::2]:
        assert found[key] == pytest.approx(dep.embedder([text])[0])
    dep.vec._ef = dep.embedder
    with principal_scope(dep.principal):
        live = load.live_pack_state(PACK, dep.graph, dep.docs, dep.vec)
        counts = load.load_chunks_incremental(PACK, path, dep.vec, dep.docs, live["chunks"], sql=dep.sql)
        assert counts[:5] == (1, 0, 0, 2, 0)
    assert {r["id"] for r in dep.vec.query("clover", 3, {"pack_id": PACK})} == {"a", "b", "c"}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1e40, 0.0, 1e-60])
def test_bad_vector_before_write_and_query(dep, value):  # noqa: F811
    vector = [value] * dep.vec._dim
    calls = []

    def faulty(texts):
        calls.extend(texts)
        return [vector for _ in texts]

    dep.vec._ef = faulty
    with pytest.raises(ValueError, match="float32"):
        dep.vec.upsert_precomputed(["pine"], [{"pack_id": PACK}], ["a"], [vector])
    with pytest.raises(ValueError, match="float32"):
        dep.vec.add_texts(["pine"], [{"pack_id": PACK}], ["a"])
    with pytest.raises(ValueError, match="float32"):
        dep.vec.import_vectors([{"id": "a", "embedding": vector}], pack_id=PACK)
    assert dep.vec.get_by_id("a") is None
    calls.clear()
    outcome = dep.hybrid.query("pine", pack_ids=[PACK], use_rerank=False)
    assert calls == ["pine"]
    assert VECTOR_FAILED in outcome.warnings


@pytest.mark.parametrize("incremental", [False, True])
def test_foreign_node_without_vector(dep, tmp_path, incremental, monkeypatch):  # noqa: F811
    """그래프만 남은 id와 다른 공간의 노드 문서만 남은 id를 함께 확인한다."""
    from opencrab.pack.ownership import create_pack
    from tests.test_prepared_load import _Loads

    other = create_pack(dep.sql, dep.user_id, "moss")
    with principal_scope(dep.principal):
        dep.builder.add_node("resource", "Document", "tree", {"title": "elm"}, pack_id=PACK, write_vector=False)
    with _Loads(dep).raw():
        dep.docs.delete_node_doc("resource", "tree")
        dep.docs.upsert_node_doc("concept", "Topic", "leaf", {"pack_id": PACK, "name": "fern"})
    assert dep.vec.get_by_id("tree") is None and dep.graph.get_nodes_by_id("leaf") == []
    reads = []
    fetch = dep.docs._fetch_all

    def observe(sql, params):
        if "doc_nodes" in sql:
            reads.append(sql)
            if dep.mode == "single":
                assert dep.sql.shared_file.in_unit_of_work
        return fetch(sql, params)

    monkeypatch.setattr(dep.docs, "_fetch_all", observe)
    rows = [("tree", "pine"), ("free", "reed"), ("leaf", "fern")]
    assert _load(dep, tmp_path / "chunks", rows, incremental, other) == (1, 2)
    assert len(reads) == 1
    assert dep.docs.get_source("free")["text"] == "reed"
    for key in ("tree", "leaf"):
        assert dep.docs.get_source(key) is None and dep.vec.get_by_id(key) is None
    assert _load(dep, tmp_path / "own", rows[::2], incremental) == (2, 0)


def test_source_checks_other_spaces(dep, monkeypatch):  # noqa: F811
    from opencrab.pack.ownership import create_pack
    from tests.test_issue1090_claim_status import _rest
    from tests.test_prepared_load import _Loads

    dep.patch = monkeypatch
    other = create_pack(dep.sql, dep.user_id, "moss")
    with _Loads(dep).raw():
        dep.docs.upsert_node_doc("concept", "Topic", "leaf", {"pack_id": PACK, "name": "fern"})
    answer = dep.mcp("pack_ingest", pack_id=other, text="reed", source_id="leaf", text_as_node=False)
    assert answer["reject_codes"] == ["foreign_pack_identity"]
    rest = _rest(dep, lambda api, auth, ctx: api.ingest_text(
        api.IngestRequest(source_id="leaf", text="reed"), auth, ctx))
    assert rest["code"] == 422
    assert dep.docs.get_source("leaf") is None and dep.vec.get_by_id("leaf") is None
    assert dep.graph.get_nodes_by_id("leaf") == []


@pytest.mark.parametrize("incremental", [False, True])
def test_missing_owner_read_stops_writes(dep, tmp_path, monkeypatch, incremental):  # noqa: F811
    """소유를 확인할 수 없을 때 건별 재시도와 원문 쓰기도 멈춘다."""
    monkeypatch.setattr(dep.docs, "foreign_node_ids", None)
    assert _load(dep, tmp_path / "chunks", [("missing", "pine")], incremental) == (0, 1)
    answer = dep.mcp("pack_ingest", pack_id=PACK, text="reed", source_id="other", text_as_node=False)
    assert answer["status"] == "partial" and answer["retryable"]
    for key in ("missing", "other"):
        assert dep.docs.get_source(key) is None and dep.vec.get_by_id(key) is None
