"""청크 하나가 잘못돼도 같은 묶음의 다른 글과 벡터는 함께 저장한다."""

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.leg_failure import VECTOR_FAILED
from opencrab.pack import load
from opencrab.pack.ownership import anchor_node_id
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


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1e40, 0.0, 1e-60, 1e-23, 1e20])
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
    assert dep.vec.get_by_id("a") is None
    calls.clear()
    outcome = dep.hybrid.query("pine", pack_ids=[PACK], use_rerank=False)
    assert calls == ["pine"]
    assert VECTOR_FAILED in outcome.warnings


def test_one_zero_vector_in_a_batch(dep):  # noqa: F811
    """크기가 같은 두 방향의 합이 0이어도 옳은 벡터다. 정상 벡터 사이의 영벡터 하나는 묶음을 거부하게 한다."""
    from tests.test_prepared_load import _Loads

    good = [1.0, -1.0] + [0.0] * (dep.vec._dim - 2)
    metas, ids = [{"pack_id": PACK}] * 2, ["a", "b"]
    with pytest.raises(ValueError, match="float32"):
        dep.vec.upsert_precomputed(["pine", "reed"], metas, ids, [good, [0.0] * dep.vec._dim])
    assert dep.vec.get_by_id("a") is None and dep.vec.get_by_id("b") is None
    with _Loads(dep).raw():
        dep.vec.upsert_precomputed(["pine", "reed"], metas, ids, [good, good])
    assert dep.vec.get_by_id("a") and dep.vec.get_by_id("b")


def _zero(vec, pack):
    """단일 SQLite의 팩에 저장된 벡터를 모두 앞 판이 받던 영벡터로 바꾼다. 판본의 벡터는 저장소의 쓰기로 바꿀 수 없다."""
    rows = vec.export_pack_vectors(pack)
    for row in rows:
        vec._conn.execute(f"DELETE FROM {vec._table} WHERE node_id = ?", (row["id"],))  # noqa: S608
        vec._conn.execute(vec._insert_sql(), vec._insert_params(
            row["id"], row["document"], row["metadata"], [0.0] * vec._dim))
    vec._conn.commit()
    assert _only_zeros(vec, pack)


def _only_zeros(vec, pack):
    """앵커 밖의 벡터가 있고 모두 영벡터인가. 사본의 앵커는 새로 임베딩한다."""
    rows = [row["embedding"] for row in vec.export_pack_vectors(pack) if row["id"] != anchor_node_id(pack)]
    return bool(rows) and not any(any(row) for row in rows)


def test_a_fork_copies_a_stored_zero_vector(dep):  # noqa: F811
    from tests.test_prepared_load import _Loads

    assert dep.mcp("pack_ingest", pack_id=PACK, text="reed", source_id="a", text_as_node=False)["status"] == "ok"
    rows = dep.vec.export_pack_vectors(PACK)
    with _Loads(dep).raw():
        dep.vec.upsert_precomputed([row["document"] for row in rows], [row["metadata"] for row in rows],
                                   [row["id"] for row in rows], [[0.0] * dep.vec._dim for _ in rows], copied=True)
    assert _only_zeros(dep.vec, PACK)
    answer = dep.mcp("pack_fork", pack_id=PACK, new_pack_id="moss", title="moss", description="")
    assert answer["status"] == "ok", answer
    assert _only_zeros(dep.vec, "moss")


def test_a_version_fork_copies_a_stored_zero_vector(tmp_path, monkeypatch):
    from tests import test_versions_fork as versions
    from tests._version_read_env import ReadEnv

    env = ReadEnv(tmp_path / "store", monkeypatch)
    try:
        versions.history(env)
        _zero(env.vec, PACK)
        out = versions.fork(env, PACK, new_pack_id="moss", title="moss")
        assert out["copied"]["versions"] == 2 and _only_zeros(env.vec, "moss")
    finally:
        env.shutdown()


def test_a_migration_copies_a_stored_zero_vector(tmp_path, monkeypatch):
    from tests import test_versions_migration as migration
    from tests._version_read_env import ReadEnv

    env = ReadEnv(tmp_path / "store", monkeypatch)
    try:
        item = migration.legacy(env)
        _zero(env.vec, PACK)
        path = migration.build(env, item)
        approved = migration.plan(env, path)
        assert approved["ok"], approved
        assert migration.apply(env, path, approved)["ok"]
        assert env.docs.get_source("x") is None and _only_zeros(env.vec, PACK)
    finally:
        env.close()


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


@pytest.mark.parametrize("space", ["resource", "concept"])
def test_metadata_update_checks_the_node_owner(dep, tmp_path, space):  # noqa: F811
    """글은 같고 메타데이터만 바뀐 청크도 다른 팩의 노드가 가진 id면 거부한다."""
    from opencrab.pack.ownership import create_pack
    from tests.test_prepared_load import _Loads

    loads, other = _Loads(dep), create_pack(dep.sql, dep.user_id, "moss")

    def put(mark):
        rows = [{"id": key, "text": key, "metadata": {"mark": mark}} for key in ("leaf", "free")]
        return loads([], rows, pack=other, prepared=False)[1][:5]

    assert put(1) == (2, 0, 0, 0, 0)
    with loads.raw():
        if space == "resource":
            dep.graph.upsert_node("Document", "leaf", {"pack_id": PACK, "title": "fern"}, space)
        else:
            dep.docs.upsert_node_doc(space, "Topic", "leaf", {"pack_id": PACK, "name": "fern"})
    assert put(2) == (0, 0, 1, 0, 1)
    for key, mark in (("leaf", 1), ("free", 2)):
        assert dep.docs.get_source(key)["metadata"]["mark"] == mark
        assert dep.vec.get_by_id(key)["metadata"]["mark"] == mark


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
