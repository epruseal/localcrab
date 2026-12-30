"""PostgreSQL 실서버에서 증분 마감을 끝까지 돈다 (#745, #161의 첫 단계).

``tests/test_pack_load_r22_finalize_protect.py``와 ``tests/test_finalize_result.py``가 SQLite 두 모드로 보는
계약을 실제 드라이버와 JSONB로 본다. ``OPENCRAB_PG_TEST_URL``이 없으면 건너뛴다. 네 저장소는 운영 구성처럼
작업 단위 하나를 함께 쓴다.
"""

from __future__ import annotations

import logging
import re

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import create_pack
from tests._version_pg_env import DIM, PG_URL, VEC, PgVersionEnv, embed
from tests.test_single_incremental_load import _write_jsonl

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")

PACK, OTHER = "p1", "p2"
_KEYS = ("node_del", "chunk_del", "edge_del", "vec_orphan_del", "doc_orphan_del", "delete_failed", "delete_deferred")
_ALL = (True, True, True)


class _PgPack(PgVersionEnv):
    """노드 n1~n8, 청크 c1~c8, 엣지 세 개를 가진 팩 하나. 다른 팩은 행 하나씩만 둔다."""

    def __init__(self):
        super().__init__(prefix="t745")
        from opencrab.stores._pg_uow import PgUnitOfWork
        from opencrab.stores.pg_doc_store import PgDocStore
        from opencrab.stores.pg_graph_store import PGGraphStore
        from opencrab.stores.pg_vector_store import PgVectorStore
        from opencrab.stores.sql_store import SQLStore

        self.uow = PgUnitOfWork(self.engine)
        self.sql = SQLStore(self.url, engine=self.engine, pg_uow=self.uow)
        self.graph = PGGraphStore(self.engine, schema=self.schema, pg_uow=self.uow)
        self.docs = PgDocStore(self.engine, schema=self.schema, pg_uow=self.uow)
        self.vec = PgVectorStore(self.engine, embed, dim=DIM, collection_name=VEC, pg_uow=self.uow)
        self.user_id = create_user(self.sql, "owner", is_local=True)
        self.principal = Principal(user_id=self.user_id, is_local=True, disabled=False)
        for pack in (PACK, OTHER):
            create_pack(self.sql, self.user_id, pack)
        for i in range(1, 9):
            self.seed_node(f"n{i}")
            self.seed_chunk(f"c{i}")
        for source, target in (("n1", "n2"), ("n2", "n3"), ("n4", "n5")):
            self.graph.upsert_edge("Document", source, "cites", "Document", target, {"pack_id": PACK})
        self.seed_node("o1", OTHER)
        self.seed_chunk("oc1", OTHER)

    def seed_node(self, node_id, pack=PACK):
        props = {"pack_id": pack, "title": node_id}
        self.graph.upsert_node("Document", node_id, props, "resource")
        self.docs.upsert_node_doc("resource", "Document", node_id, props)
        self.vec.upsert_texts([node_id], [{"pack_id": pack}], [node_id])

    def seed_chunk(self, source_id, pack=PACK):
        meta = {"pack_id": pack, "source": pack, "space": "evidence"}
        self.docs.upsert_source(source_id, f"본문 {source_id}", meta)
        self.vec.upsert_texts([f"본문 {source_id}"], [meta], [source_id])

    def ids(self, table, column):
        return {row[0] for row in self.q(f"SELECT {column} FROM {table}")}  # noqa: S608

    def owned(self, ident):
        """`ident`의 (그래프 행, 노드 문서, 벡터 슬롯)이 있는가."""
        return tuple(ident in self.ids(table, "node_id") for table in ("graph_nodes", "doc_nodes", VEC))

    def sources(self):
        return self.ids("doc_sources", "source_id")

    def live(self):
        with principal_scope(self.principal):
            return pack_load.live_pack_state(PACK, self.graph, self.docs, self.vec)

    def finalize(self, live, *, without_nodes=(), without_chunks=(), edges=None):
        nodes, chunks = set(live["nodes"]) - set(without_nodes), set(live["chunks"]) - set(without_chunks)
        with principal_scope(self.principal):
            return pack_load.incremental_finalize(
                PACK, self.graph, self.docs, self.vec, live, nodes, chunks,
                set(live["edges"]) if edges is None else edges, True, len(nodes), len(chunks), sql=self.sql)


@pytest.fixture
def pg(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    env = _PgPack()
    try:
        yield env
    finally:
        env.close()


def _counts(res):
    return tuple(res[key] for key in _KEYS)


def _reasons(caplog, ident):
    pattern = re.compile(rf"^마감 (?:보호|보류)\(.*/{re.escape(ident)} reason=(\w+)$")
    found = (pattern.match(record.getMessage()) for record in caplog.records)
    return [match.group(1) for match in found if match]


# ───────────────────── 정상 삭제와 수 ─────────────────────


def test_clean_finalize_deletes_every_axis_and_counts_rows(pg, capsys):
    live = dict(pg.live())
    live["vec_ids"] = set(live["vec_ids"]) | {"gone"}
    edges = {edge for edge in live["edges"] if edge[0] != "n4"}
    capsys.readouterr()
    res = pg.finalize(live, without_nodes={"n6", "n7"}, without_chunks={"c6", "c7"}, edges=edges)
    assert _counts(res) == (2, 2, 1, 4, 2, 0, 0) and set(res) == set(_KEYS), res
    assert pg.owned("n6") == pg.owned("n7") == (False, False, False)
    assert pg.sources() == {"c1", "c2", "c3", "c4", "c5", "c8", "oc1"}
    assert not {"c6", "c7"} & pg.ids(VEC, "node_id")
    assert pg.owned("o1") == _ALL and "oc1" in pg.ids(VEC, "node_id")
    out = capsys.readouterr().out
    assert "graph 6 (by-pack 6 +0) / doc 6 (by-pack 6 +0) / vec 12 (기대 12 +0)" in out, out
    assert "벡터고아 4 / doc고아 2 / 실패 0 / 보류 0" in out, out


def test_store_delete_returns_the_number_of_removed_rows(pg):
    assert [pg.vec.delete(ids) for ids in ([], ["c1", "c2", "없는 id"], ["c1"])] == [0, 2, 0]


def test_failed_vector_batch_is_counted_and_keeps_the_owners(pg, monkeypatch):
    real = pg.vec.delete

    def flaky(ids, **kwargs):
        if "n6" in ids:
            raise RuntimeError("주입된 삭제 실패")
        return real(ids, **kwargs)

    monkeypatch.setattr(pg.vec, "delete", flaky)
    res = pg.finalize(pg.live(), without_nodes={"n6"}, without_chunks={"c6"})
    assert (res["delete_failed"], res["delete_deferred"], res["vec_orphan_del"]) == (2, 2, 0), res
    assert pg.owned("n6")[0] is True and "c6" in pg.sources()


@pytest.mark.parametrize("when", ["before", "after"])
def test_finalize_keeps_a_foreign_slot_and_still_removes_our_source(pg, when):
    """우리 청크 원본과 id가 같은 슬롯을 다른 팩이 가졌다(#307). 주인 없는 슬롯은 원본과 함께 지운다."""
    live = pg.live()
    for ident, owner in (("c7", ""), ("c8", OTHER)):
        pg.vec.delete([ident])
        pg.vec.upsert_texts([f"{ident}의 새 주인"], [{"pack_id": owner}], [ident])
    if when == "before":
        live = pg.live()
    assert ("c8" in live["vec_ids"]) is (when == "after") and "c8" in live["chunks"], "전제"
    res = pg.finalize(live, without_chunks={"c7", "c8"})
    assert pg.q(f"SELECT pack_id FROM {VEC} WHERE node_id = 'c8'") == [(OTHER,)]
    assert "c7" not in pg.ids(VEC, "node_id") and not {"c7", "c8"} & pg.sources()
    assert (res["chunk_del"], res["delete_failed"], res["delete_deferred"]) == (2, 0, 0), res


def test_a_shared_slot_that_changes_its_owner_after_the_lookup_stays(pg, monkeypatch):
    """마감이 소유를 읽은 뒤 다른 팩이 그 슬롯을 가져갔다. 삭제문의 조건이 남긴다."""
    pg.vec.delete(["o1"])
    pg.seed_chunk("o1")
    live, real = pg.live(), pg.vec.delete

    def change(ids, **kwargs):
        if "o1" in ids:
            pg.q(f"UPDATE {VEC} SET pack_id = :p WHERE node_id = 'o1'", p=OTHER)
        return real(ids, **kwargs)

    monkeypatch.setattr(pg.vec, "delete", change)
    res = pg.finalize(live, without_chunks={"o1"})
    assert pg.q(f"SELECT pack_id FROM {VEC} WHERE node_id = 'o1'") == [(OTHER,)]
    assert (res["vec_orphan_del"], res["chunk_del"], res["delete_failed"], res["delete_deferred"]) == (0, 1, 0, 0), res


# ───────────────────── 재판정 (#745) ─────────────────────


def _anchor(pg):
    pg.q("UPDATE graph_nodes SET properties = jsonb_set(properties, '{created_by}', to_jsonb(CAST(:v AS text))) "
         "WHERE node_id = 'n6'", v="title-backfill")


def _owner_changed(pg):
    pg.q("UPDATE graph_nodes SET properties = jsonb_set(properties, '{pack_id}', to_jsonb(CAST(:p AS text))) "
         "WHERE node_id = 'n6'", p=OTHER)


def _unreadable_edge(pg):
    pg.graph.upsert_edge("Document", "n5", "cites", "Document", "n6", {"pack_id": PACK})
    pg.q("UPDATE graph_edges SET properties = '[1]'::jsonb WHERE to_id = 'n6'")


def _null_properties(pg):
    pg.q("UPDATE graph_nodes SET properties = 'null'::jsonb WHERE node_id = 'n6'")


_PROTECTED = {
    "anchor": (_anchor, "anchor"),
    "owner": (_owner_changed, "owner_conflict"),
    "edge": (_unreadable_edge, "owner_unreadable"),
    "null": (_null_properties, "props_unreadable"),
}


@pytest.mark.parametrize("change", sorted(_PROTECTED))
def test_changed_candidate_keeps_its_three_rows(pg, caplog, change):
    """스냅숏 뒤 바뀐 후보는 그래프 행, 노드 문서, 슬롯이 모두 남고 정상 후보 n7은 지워진다."""
    mutate, reason = _PROTECTED[change]
    live = pg.live()
    mutate(pg)
    with caplog.at_level(logging.WARNING):
        res = pg.finalize(live, without_nodes={"n6", "n7"})
    assert _reasons(caplog, "n6") == [reason]
    assert pg.owned("n6") == _ALL and pg.owned("n7") == (False, False, False)
    assert _counts(res) == (1, 0, 0, 1, 1, 0, 0), res


def test_input_node_without_a_graph_row_holds_its_source_and_slot(pg, caplog):
    pg.seed_chunk("n4")
    live = pg.live()
    pg.q("DELETE FROM graph_edges WHERE from_id = 'n4'")
    pg.q("DELETE FROM graph_nodes WHERE node_id = 'n4'")
    with caplog.at_level(logging.WARNING):
        res = pg.finalize(live, without_chunks={"n4", "c8"})
    assert _reasons(caplog, "n4") == ["input_node_missing"]
    assert pg.owned("n4") == (False, True, True) and "n4" in pg.sources()
    assert "c8" not in pg.sources() | pg.ids(VEC, "node_id")
    assert _counts(res) == (0, 1, 0, 1, 0, 0, 0), res


def test_node_candidate_whose_input_chunk_source_vanished_is_kept(pg, caplog):
    pg.seed_chunk("n6")
    live = pg.live()
    pg.docs.delete_sources_with_state(["n6"])
    with caplog.at_level(logging.WARNING):
        res = pg.finalize(live, without_nodes={"n6", "n7"})
    assert _reasons(caplog, "n6") == ["input_chunk_missing"]
    assert pg.owned("n6") == _ALL and pg.owned("n7") == (False, False, False)
    assert _counts(res) == (1, 0, 0, 1, 1, 0, 0), res


# ───────────────────── 삭제 뒤의 대사 (#749) ─────────────────────


def _broken_count(monkeypatch, pg):
    """없는 표를 세게 한다. 서버가 실제 오류를 내고 그 트랜잭션을 버린다."""
    monkeypatch.setattr(pack_load, "_vec_backend", lambda _vec: ("sqlalchemy", pg.engine, "no_such_table"))


def test_failed_count_keeps_the_result_outside_a_unit(pg, monkeypatch, capsys):
    live = pg.live()
    _broken_count(monkeypatch, pg)
    res = pg.finalize(live, without_nodes={"n6"})
    assert _counts(res) == (1, 0, 0, 1, 1, 0, 0), res
    assert "graph 7 (by-pack 7 +0)" in (out := capsys.readouterr().out) and "vec ? (기대 15, 미확인)" in out, out
    assert pg.owned("n6") == (False, False, False)


def test_failed_count_inside_a_unit_undoes_the_deletes_and_raises(pg, monkeypatch):
    """바깥 단위에서는 삭제가 되돌아간다. 호출자가 예외를 잡고 커밋하려 해도 성공으로 끝나지 않는다."""
    from sqlalchemy.exc import ProgrammingError

    from opencrab.stores._pg_uow import RollbackOnlyError

    live = pg.live()
    _broken_count(monkeypatch, pg)
    with pytest.raises(RollbackOnlyError):
        with pg.uow.unit_of_work():
            with pytest.raises(ProgrammingError):
                pg.finalize(live, without_nodes={"n6"})
    assert pg.owned("n6") == _ALL


def test_finalize_inside_a_healthy_unit_commits(pg):
    """대조군. 바깥 단위 안이라도 읽기가 성공하면 결과를 내고 커밋된다."""
    live = pg.live()
    with pg.uow.unit_of_work():
        res = pg.finalize(live, without_nodes={"n6"})
    assert _counts(res) == (1, 0, 0, 1, 1, 0, 0), res
    assert pg.owned("n6") == (False, False, False)


# ───────────────────── 저장할 수 없는 메타데이터 (#334의 3번) ─────────────────────


def _metadata(pg, ident):
    return (pg.q(f"SELECT metadata::text FROM {VEC} WHERE node_id = :i", i=ident),  # noqa: S608
            pg.q("SELECT metadata::text FROM doc_sources WHERE source_id = :i", i=ident))


def test_metadata_update_refuses_nan_before_the_statement(pg):
    """서버의 JSONB 오류가 아니라 `ValueError`다. 서버까지 갔다면 `DataError`를 잡아 False를 냈을 것이다."""
    before = _metadata(pg, "c1")
    with pytest.raises(ValueError):
        pack_load._vec_meta_update(pg.vec, "c1", {"pack_id": PACK, "score": float("nan")}, PACK)
    assert _metadata(pg, "c1") == before
    assert pack_load._vec_meta_update(pg.vec, "c1", {"pack_id": PACK, "글": "값"}, PACK) is True
    assert pg.q(f"SELECT metadata->>'글' FROM {VEC} WHERE node_id = 'c1'") == [("값",)]  # noqa: S608


@pytest.mark.parametrize("change", [{"metadata": {"score": float("inf")}}, {"document_id": [float("nan")]}],
                         ids=["scalar", "nested"])
def test_incremental_chunks_count_non_finite_metadata_as_an_error(pg, tmp_path, change):
    before = _metadata(pg, "c1")
    path = _write_jsonl(tmp_path / "chunks.jsonl", [
        {"id": "c1", "text": "본문 c1", **change},
        {"id": "c2", "text": "본문 c2", "metadata": {"score": 0.5}}])
    live = pg.live()
    with principal_scope(pg.principal):
        res = pack_load.load_chunks_incremental(PACK, path, pg.vec, pg.docs, live["chunks"], sql=pg.sql)
    assert (res[2], res[4]) == (1, 1), res
    assert _metadata(pg, "c1") == before
    assert all('"score": 0.5' in rows[0][0] for rows in _metadata(pg, "c2"))


def test_unverified_backend_shows_up_as_deferred(pg):
    live = pg.live()
    pg.vec._available = False
    try:
        res = pg.finalize(live, without_nodes={"n6"}, without_chunks={"c6"})
    finally:
        pg.vec._available = True
    assert _counts(res) == (0, 0, 0, 0, 1, 0, 2), res
    assert "c6" in pg.sources() and pg.owned("n6")[0] is True


def test_jsonb_null_marks_stored_objects(pg):
    """PG가 None으로 읽은 행을 손상으로 처리한다."""
    from opencrab.common.graph_identity import GraphPropertyCorruptionError

    pg.docs.log_event("sample", "c1", {})
    pg.q("UPDATE graph_nodes SET properties = 'null'::jsonb WHERE node_id = 'n1'")
    pg.q("UPDATE doc_sources SET metadata = 'null'::jsonb WHERE source_id = 'c1'")
    pg.q("UPDATE audit_log SET details = 'null'::jsonb WHERE event_type = 'sample'")
    with pytest.raises(GraphPropertyCorruptionError):
        pg.graph.get_node("Document", "n1")
    assert pg.graph.find_by_relations("n1", ["cites"]) == []
    assert pg.docs.get_source("c1")["property_decode_error"] is True
    assert pg.docs.get_audit_log(event_type="sample")[0]["property_decode_error"] is True


def test_retry_after_only_finalize_rolls_back(pg, tmp_path):
    """마감만 감싼 쓰기 단위가 멈춤 기록을 되돌려도 원문 단계의 분모가 남는다."""
    path = _write_jsonl(tmp_path / "chunks.jsonl", [
        {"id": f"c{i}", "text": f"본문 {i}", "metadata": {}} for i in range(4, 17)])
    with principal_scope(pg.principal):
        for _ in range(2):
            live = pg.live()
            chunks = pack_load.load_chunks_incremental(PACK, path, pg.vec, pg.docs, live["chunks"], sql=pg.sql)
            assert chunks[4] == 0
            with pytest.raises(SystemExit, match="청크 3/8"), pg.uow.unit_of_work():
                pack_load.incremental_finalize(PACK, pg.graph, pg.docs, pg.vec, live, set(live["nodes"]),
                                               chunks[5], live["edges"], False, 8, 13, sql=pg.sql)
            assert pg.docs.get_audit_log(event_type="pack_load_blocked") == []
            assert len(pg.live()["chunks"]) == 16
