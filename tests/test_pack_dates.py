"""팩 목록의 소유 여부와 세 시각(#504).

쓰기마다 두 팩의 시각을 옛 값으로 되돌린 뒤 한 번 쓰고, 바뀐 팩과 바뀐 시각을 견준다. ``in``은 주입일과 수정일이,
``out``은 수정일만 바뀐 것이다. 합성 자료와 가짜 임베딩만 쓴다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.common.timefmt import utc_seconds
from opencrab.pack import fork as forkmod
from opencrab.pack import load as pack_load
from opencrab.pack.lifecycle import ensure_anchor
from opencrab.pack.ownership import (
    PackNotFoundError,
    begin_pack_creation,
    create_pack,
    get_pack,
    list_packs_for,
    mark_pack_partial,
    origin_fields,
    record_pack_write,
    set_visibility,
)
from opencrab.stores.sql_store import SQLStore
from tests._pack_dates_env import (
    OLD,
    DatesEnv,
    age,
    chunk_row,
    cross_edge,
    edge_row,
    moved,
    node_row,
    raw_write,
    times,
)
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_pg_env import PG_URL

IN, OUT = "in", "out"
needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
LAYOUTS = ["single", "five", pytest.param("pg", marks=needs_pg), pytest.param("pg-unit", marks=needs_pg)]
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


@pytest.fixture(params=LAYOUTS)
def env(request, tmp_path, monkeypatch):
    e = DatesEnv(request.param, tmp_path / "store", monkeypatch)
    yield e
    e.close()


# --- 일반 쓰기 ------------------------------------------------------------------------------------


def _load_edges(env):
    ids = {key: ("resource", "Document") for key in ("a", "b", "n1", "n2")}
    assert env.load_edges([edge_row("e1", "b", "a")], ids)[0] == 1


CONTENT_WRITES = {
    "node": lambda e: e.node("n1"),
    "edge": lambda e: e.edge("b", "a"),
    "source": lambda e: e.source("s2"),
    "source-without-vector": lambda e: e.source("s2", write_vector=False),
    "load-nodes": lambda e: e.load_nodes([node_row("n1")], incremental=False),
    "load-nodes-incremental": lambda e: e.load_nodes([node_row("n1")]),
    "load-edges": _load_edges,
    "load-chunks": lambda e: e.load_chunks([chunk_row("c1", "one")], incremental=False),
    "load-chunks-incremental": lambda e: e.load_chunks([chunk_row("c1", "one")]),
}


@pytest.mark.parametrize("name", CONTENT_WRITES)
def test_content_write_moves_both_times(env, name):
    CONTENT_WRITES[name](env)
    assert env.moved() == {PACK: IN}


REMOVALS = {
    "finalize": (lambda e: e.finalize(drop_nodes=["b"], drop_edges=[("a", "cites", "b")]), {PACK: OUT}),
    "delete": (lambda e: e.delete(), {OTHER: OUT}),
}


@pytest.mark.parametrize("name", [*CONTENT_WRITES, *REMOVALS])
def test_single_sqlite_records_inside_the_write_unit(tmp_path, monkeypatch, name):
    """단일 SQLite의 쓰기는 잠금을 다시 잡지 않고 내용과 같은 단위에 시각을 남긴다."""
    import opencrab.execution._sql as execution_sql

    def outside(_sql):
        raise AssertionError("recorded outside the write unit")

    write, expected = REMOVALS.get(name) or (CONTENT_WRITES[name], {PACK: IN})
    e = DatesEnv("single", tmp_path / "store", monkeypatch)
    try:
        if name == "delete":
            e.cross_edge("o1", "a")
            age(e.sql)
        with monkeypatch.context() as scoped:
            scoped.setattr(execution_sql, "write_connection", outside)
            write(e)
        assert e.moved() == expected
    finally:
        e.close()


def test_the_same_input_twice_moves_nothing(env):
    """증분 적재의 세 단계와 마감을 같은 입력으로 다시 돌리면 어느 시각도 바뀌지 않는다."""
    ids = {key: ("resource", "Document") for key in ("a", "b", "n1", "n2")}

    def load():
        env.load_nodes([node_row("n1"), node_row("n2")])
        assert env.load_edges([edge_row("e1", "b", "a"), edge_row("e2", "n1", "n2")], ids)[0] == 2
        env.load_chunks([chunk_row("c1", "one")])
        env.finalize()

    load()
    assert env.moved() == {PACK: IN}
    age(env.sql)
    load()
    assert env.moved() == {}


def test_repeated_edge_moves_nothing_and_a_replaced_edge_does(env):
    assert env.edge("a", "b")["stores"]["graph"] == "ok"
    assert env.moved() == {}
    with principal_scope(env.principal):
        out = env.builder.add_edge("resource", "a", "cites", "resource", "b", {"note": "new"}, pack_id=PACK,
                                   origin="server", replace_own=True)
    assert out["replaced"] is True, out
    assert env.moved() == {PACK: IN}


def _plant_stale_document(e):
    """다음 증분 적재가 노드는 그대로 두고 다른 공간의 낡은 문서만 지우게 한다."""
    e.load_nodes([node_row("n1")])
    props = {"pack_id": PACK, "owner_id": e.user_id}
    e.raw(lambda: e.docs.upsert_node_doc("concept", "Document", "n1", props))


# 앞 적재가 남긴 것을 정리하는 쓰기. 첫 함수는 준비이고 둘째 함수가 견줄 쓰기다.
CLEANUPS = {
    "stale-document": (_plant_stale_document, CONTENT_WRITES["load-nodes-incremental"]),
    "retyped-node": (CONTENT_WRITES["load-nodes-incremental"],
                     lambda e: e.load_nodes([node_row("n1", space="concept", node_type="Concept")])),
}


@pytest.mark.parametrize("name", [*CONTENT_WRITES, "finalize", *CLEANUPS])
@pytest.mark.parametrize("layout", ["five", pytest.param("pg", marks=needs_pg)])
def test_every_write_leaves_a_recreated_pack_alone(tmp_path, monkeypatch, layout, name):
    """내용과 시각을 따로 쓰는 배치에서, 그사이 다시 만든 팩의 시각은 바뀌지 않는다.

    첫 기록 앞에서 한 번만 다시 만든다. 기록마다 시각을 되돌리면 앞 기록의 잘못이 뒤 기록에 가려진다."""
    e = DatesEnv(layout, tmp_path / "store", monkeypatch)
    prepare, write = CLEANUPS.get(name) or (None, CONTENT_WRITES.get(name) or REMOVALS[name][0])
    later = "2021-01-01 00:00:00" + ("" if e.sql._is_sqlite else "+00")
    owner, opener = _record_opener(e)
    real, records = getattr(owner, opener), []

    def recreated(target):
        if not records:
            age(e.sql, created_at=later)
        records.append(1)
        return real(target)

    try:
        if prepare:
            prepare(e)
            age(e.sql)
        with monkeypatch.context() as scoped:
            scoped.setattr(owner, opener, recreated)
            write(e)
        assert records
        row = times(e.sql)[PACK]
        assert (row["ingested_at"], row["updated_at"]) == (OLD, OLD)
        if name in CLEANUPS:  # 정리가 실제로 돌았다
            spaces = [space for space in ("resource", "concept") if e.docs.get_node_doc(space, "n1")]
            assert spaces == [{"stale-document": "resource", "retyped-node": "concept"}[name]]
    finally:
        e.close()


def _record_opener(e):
    """내용과 따로 쓰는 시각 기록이 여는 연결. PostgreSQL은 데이터 디렉터리를 대조하는 연결이다(#947)."""
    import opencrab.execution._sql as execution_sql
    import opencrab.pack.ownership as ownership

    return (execution_sql, "write_connection") if e.sql._is_sqlite else (ownership, "pack_write")


def test_anchor_write_is_not_content(env):
    """앵커는 팩 자체의 기록이다. 내용을 넣지 않은 팩의 주입일은 비어 있다."""
    with principal_scope(env.principal):
        out = ensure_anchor(env.sql, env.builder, env.graph, env.docs, env.vec, PACK)
    assert out["action"] == "created", out
    assert env.moved() == {PACK: OUT}


def _copy_source(e):
    """포크의 원문 복사. 그래프와 벡터는 다른 단계가 쓰므로 원문의 기록만 시각을 남긴다."""
    kw = {"incarnation": "c" * 32} if e.layout == "single" else {}
    begin_pack_creation(e.sql, e.user_id, "copy", forked_from=PACK, **kw)
    age(e.sql)
    out = e.source("s9", pack="copy", origin="server", fork_copy=True, write_graph=False, write_vector=False)
    assert out["stores"]["documents"].startswith("ok"), out


def test_copied_source_alone_moves_both_times(env):
    _copy_source(env)
    assert env.moved() == {"copy": IN}


@pytest.mark.parametrize("layout", ["five", pytest.param("pg", marks=needs_pg)])
def test_source_that_lands_only_as_a_vector_moves_both_times(tmp_path, monkeypatch, layout):
    """노드로 만들지 않는 긴 id이고 문서 저장소도 쓸 수 없으면 벡터 기록만 시각을 남긴다."""
    from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET

    e = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(type(e.docs), "available", False)
            stores = e.source("s" * (SOURCE_NODE_ID_BUDGET + 1))["stores"]
        assert stores["documents"] == "unavailable" and stores["vector"].startswith("ok"), stores
        assert e.moved() == {PACK: IN}
    finally:
        e.close()


def test_incremental_chunks_move_only_on_change(env):
    rows = [chunk_row("c1", "one"), chunk_row("c2", "two")]
    env.load_chunks(rows)
    age(env.sql)
    assert env.load_chunks(rows)[3] == 2
    assert env.moved() == {}
    assert env.load_chunks([rows[0], chunk_row("c2", "changed")])[1] == 1
    assert env.moved() == {PACK: IN}
    age(env.sql)
    result = env.load_chunks([{**rows[0], "document_id": "b"}, chunk_row("c2", "changed")])
    assert result[2] == 1, result
    assert env.moved() == {PACK: IN}


def test_chunk_metadata_change_with_a_failed_source_write(env, monkeypatch):
    """벡터만 바뀌고 원문 쓰기가 실패한 배치도 시각을 남긴다. 원자 단위는 둘 다 되돌린다."""
    env.load_chunks([chunk_row("c1", "one")])
    age(env.sql)

    def fail(*_a, **_k):
        raise RuntimeError("store failure")

    monkeypatch.setattr(env.docs, "rewrite_source_metadata", fail)
    env.load_chunks([{**chunk_row("c1", "one"), "document_id": "b"}])
    assert env.moved() == ({} if env.atomic else {PACK: IN})


@pytest.mark.parametrize("incremental", [False, True])
def test_chunk_retry_one_by_one_moves_both_times(env, monkeypatch, incremental):
    """묶음이 실패해 한 건씩 다시 쓴 청크도 시각을 남긴다."""
    for name in ("upsert_texts", "upsert_precomputed"):
        real = getattr(env.vec, name)

        def one_by_one(*args, _real=real, **kw):
            ids = kw.get("ids") or args[2]
            if len(ids) > 1:
                raise RuntimeError("batch refused")
            return _real(*args, **kw)

        monkeypatch.setattr(env.vec, name, one_by_one)
    env.load_chunks([chunk_row("c1", "one"), chunk_row("c2", "two")], incremental=incremental)
    assert env.docs.get_source("c1") and env.docs.get_source("c2")
    assert env.moved() == {PACK: IN}


@pytest.mark.parametrize("twin", ["graph", "doc"])
def test_incremental_node_cleanup_is_a_removal(env, monkeypatch, twin):
    """입력과 같은 행을 두고 낡은 쌍둥이 행만 지우면 수정일만 바뀐다."""
    row = node_row("n1")
    env.load_nodes([row])
    age(env.sql)
    assert env.load_nodes([row])[2] == 1
    assert env.moved() == {}
    props = {"pack_id": PACK, "owner_id": env.user_id}
    if twin == "doc":
        env.raw(lambda: env.docs.upsert_node_doc("concept", "Document", "n1", props))
    else:
        # 지금 스키마는 같은 id의 두 타입을 받지 않는다. 옛 저장소의 쌍둥이를 조회와 삭제에서 흉내 낸다.
        real = env.graph.delete_node
        monkeypatch.setattr(pack_load, "_dup_type_node_rows", lambda *_: {"n1": {"Document", "Dataset"}})
        monkeypatch.setattr(env.graph, "delete_node", lambda kind, key: kind == "Dataset" or real(kind, key))
    result = env.load_nodes([row])
    assert result[2] == 1, result
    assert env.docs.get_node_doc("concept", "n1") is None
    assert env.moved() == {PACK: OUT}


@pytest.mark.parametrize("drop", ["node", "chunk", "source", "edge"])
def test_finalize_moves_only_the_change_time(env, drop):
    env.load_nodes([node_row("n1")])
    env.load_chunks([chunk_row("c1", "one")])
    if drop == "source":  # 벡터가 이미 없는 청크는 원문만 지운다
        env.raw(lambda: env.vec.delete(["c1"]))
    env.edge("b", "a")
    age(env.sql)
    env.finalize()
    assert env.moved() == {}
    kwargs = {"node": {"drop_nodes": ["n1"]}, "chunk": {"drop_chunks": ["c1"]}, "source": {"drop_chunks": ["c1"]},
              "edge": {"drop_edges": [("b", "cites", "a")]}}[drop]
    env.finalize(**kwargs)
    assert env.moved() == {PACK: OUT}


def test_removed_node_takes_an_edge_of_another_pack(env):
    """지운 노드에 닿은 다른 팩의 엣지도 함께 지워진다. 그 팩의 내용도 줄었다. 단일 SQLite는 그 노드를 지키므로
    아무 시각도 바뀌지 않는다."""
    env.cross_edge("o1", "b")
    age(env.sql)
    env.finalize(drop_nodes=["b"])
    kept = env.graph.get_edge("Document", "o1", "cites", "Document", "b") is not None
    assert kept == (env.layout == "single")
    assert env.moved() == ({} if kept else {PACK: OUT, OTHER: OUT})


@pytest.mark.parametrize("orphan", ["vector", "doc"])
def test_finalize_orphan_cleanup_is_a_removal(env, orphan):
    """그래프 행이 없는 벡터나 문서만 지운 마감도 수정일을 바꾼다."""
    props = {"pack_id": PACK, "owner_id": env.user_id}
    if orphan == "vector":
        env.raw(lambda: env.vec.upsert_texts(["loose"], [props], ["loose"]))
    else:
        env.raw(lambda: env.docs.upsert_node_doc("concept", "Document", "loose", props))
    age(env.sql)
    env.finalize()
    assert env.vec.get_by_id("loose") is None and env.docs.get_node_doc("concept", "loose") is None
    assert env.moved() == {PACK: OUT}


@pytest.mark.parametrize("listed", [True, False])
def test_finalize_records_vectors_even_if_the_sources_stay(env, monkeypatch, listed):
    """청크 벡터를 지운 뒤 원문 삭제가 실패해도 수정일이 바뀐다. 벡터 id를 열거하지 못한 마감은 벡터 고아가
    아니라 청크 목록으로 지운다."""
    env.load_chunks([chunk_row("c1", "one")])
    age(env.sql)
    if not listed:
        live = env.live
        monkeypatch.setattr(env, "live", lambda: {**live(), "vec_ids": set(), "vec_ids_confirmed": False})

    def fail(*_a, **_k):
        raise RuntimeError("store failure")

    monkeypatch.setattr(env.docs, "delete_sources_with_state", fail)
    env.finalize(drop_chunks=["c1"])
    assert env.vec.get_by_id("c1") is None and env.docs.get_source("c1") is not None
    assert env.moved() == {PACK: OUT}


@pytest.mark.parametrize("axis", ["vector", "source"])
def test_finalize_retry_one_by_one_is_a_removal(tmp_path, monkeypatch, axis):
    """단일 SQLite의 마감은 실패한 묶음을 한 건씩 다시 지운다. 그 삭제도 수정일을 바꾼다."""
    e = DatesEnv("single", tmp_path / "store", monkeypatch)
    try:
        e.load_chunks([chunk_row("c1", "one"), chunk_row("c2", "two")])
        if axis == "source":  # 벡터를 먼저 없애 원문 삭제만 기록하게 한다
            e.raw(lambda: e.vec.delete(["c1", "c2"]))
        age(e.sql)
        delete_vectors, delete_sources, singles = e.vec.delete, e.docs.delete_sources_with_state, []

        def one_vector(ids, **kw):
            if axis == "vector" and len(ids) > 1:
                raise RuntimeError("batch refused")
            return delete_vectors(ids, **kw)

        def one_source(ids):
            if axis == "vector" or len(ids) > 1:
                raise RuntimeError("batch refused")
            singles.extend(ids)
            return delete_sources(ids)

        monkeypatch.setattr(e.vec, "delete", one_vector)
        monkeypatch.setattr(e.docs, "delete_sources_with_state", one_source)
        e.finalize(drop_chunks=["c1", "c2"])
        assert e.vec.get_by_id("c1") is None and e.vec.get_by_id("c2") is None
        assert sorted(singles) == ([] if axis == "vector" else ["c1", "c2"])
        assert e.moved() == {PACK: OUT}
    finally:
        e.close()


@pytest.mark.parametrize("cross", [False, True])
def test_delete_pack_touches_the_other_pack_only_when_it_loses_rows(env, cross):
    if cross:
        env.cross_edge("o1", "a")
        age(env.sql)
    env.delete()
    remaining = times(env.sql)
    # 다섯 파일과 단위 없는 PostgreSQL은 등록부 행을 남기고 내용만 지운다.
    expected = {PACK: OUT} if PACK in remaining else {}
    assert env.moved() == ({**expected, OTHER: OUT} if cross else expected)


@pytest.mark.parametrize("layout", ["five", pytest.param("pg", marks=needs_pg)])
def test_delete_marks_only_what_it_removed(tmp_path, monkeypatch, layout):
    """축마다 지우는 배치는 실제로 행을 잃은 팩에만 시각을 남긴다."""
    e = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        with principal_scope(e.principal):
            create_pack(e.sql, e.user_id, "empty")
        e.cross_edge("o1", "a")
        age(e.sql)
        e.delete("empty")
        assert e.moved() == {}

        def fail(*_a, **_k):
            raise RuntimeError("store failure")

        with monkeypatch.context() as scoped:
            scoped.setattr(e.docs, "delete_node_doc", fail)
            e.delete()
        assert e.graph.get_node("Document", "a") is not None
        assert e.moved() == {PACK: OUT}  # 벡터와 원문은 지웠다. 그래프는 보류했다.
        age(e.sql)
        real = e.graph.delete_node

        def recreated(*args):
            age(e.sql, created_at="2021-01-01 00:00:00" + ("" if e.sql._is_sqlite else "+00"))
            return real(*args)

        monkeypatch.setattr(e.graph, "delete_node", recreated)
        with principal_scope(e.principal):
            pack_load.delete_pack(PACK, e.graph, e.docs, e.vec, sql=e.sql, resume=True)
        assert e.graph.get_node("Document", "a") is None
        assert {(r["ingested_at"], r["updated_at"]) for r in times(e.sql).values()} == {(OLD, OLD)}
    finally:
        e.close()


@pytest.mark.parametrize("axis", ["twin", "vector", "source", "doc"])
@pytest.mark.parametrize("layout", ["five", pytest.param("pg", marks=needs_pg)])
def test_each_delete_step_records_its_own_removal(tmp_path, monkeypatch, layout, axis):
    """한 단계만 행을 지운 삭제도 수정일을 바꾼다. 뒤 단계의 기록에 기대지 않는다."""
    e = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        with principal_scope(e.principal):
            create_pack(e.sql, e.user_id, "small")
        props = {"pack_id": "small", "owner_id": e.user_id}
        if axis == "twin":
            e.node("t1", pack="small")
        elif axis == "vector":
            e.vec.upsert_texts(["loose"], [props], ["loose"])
        elif axis == "source":
            e.docs.upsert_source("loose", "body", props)
        else:
            e.docs.upsert_node_doc("resource", "Document", "loose", props)
        age(e.sql)
        with monkeypatch.context() as scoped:
            if axis == "twin":  # 벡터를 확인하지 못하면 노드 문서만 지우고 나머지를 보류한다
                scoped.setattr(type(e.vec), "available", False)
            e.delete("small")
        if axis == "twin":
            assert e.docs.get_node_doc("resource", "t1") is None
            assert e.graph.get_node("Document", "t1") is not None
        assert e.moved() == {"small": OUT}
    finally:
        e.close()


def test_owner_lookup_reads_no_whole_table(tmp_path, monkeypatch):
    e = DatesEnv("five", tmp_path / "store", monkeypatch)
    try:
        plans = []
        for store in (e.graph, e.docs):
            real = store._fetch_all

            def explain(sql, params=None, _real=real):
                plans.extend(str(tuple(row)) for row in _real(f"EXPLAIN QUERY PLAN {sql}", params))
                return _real(sql, params)

            monkeypatch.setattr(store, "_fetch_all", explain)
        e.cross_edge("o1", "a")
        assert pack_load._other_owners(e.graph, e.docs, {("resource", "a")}, PACK) == [OTHER]
        assert pack_load._other_owners(e.graph, e.docs, {("resource", "b")}, PACK) == []
        e.docs.upsert_node_doc("resource", "Document", "b", {"pack_id": OTHER, "owner_id": e.user_id})
        assert pack_load._other_owners(e.graph, e.docs, {("resource", "b")}, PACK) == [OTHER]
        assert any("doc_nodes" in plan for plan in plans) and not [p for p in plans if "SCAN" in p], plans
    finally:
        e.close()


def test_status_and_visibility_keep_the_ingest_time(env):
    begin_pack_creation(env.sql, env.user_id, "p3")
    age(env.sql)
    set_visibility(env.sql, env.principal, PACK, "public-read")
    assert mark_pack_partial(env.sql, "p3", env.user_id)
    assert env.moved() == {PACK: OUT, "p3": OUT}


# --- 바뀌지 않아야 하는 경우 ------------------------------------------------------------------------


def test_reads_do_not_move_times(env):
    with principal_scope(env.principal):
        list_packs_for(env.sql, env.principal)
        get_pack(env.sql, PACK)
        env.graph.list_packs(0)
        env.docs.get_source("s1")
        env.vec.query("source text")
        env.live()
    assert env.moved() == {}


def test_refused_writes_do_not_move_times(env):
    ensure = create_user(env.sql, "other", is_local=False)
    stranger = Principal(user_id=ensure, is_local=False, disabled=False)
    with principal_scope(stranger), pytest.raises(PackNotFoundError):
        env.builder.add_node("resource", "Document", "n1", {"title": "n1"}, pack_id=PACK)
    with principal_scope(env.principal):
        with pytest.raises(ValueError):
            env.builder.add_node("resource", "NoSuchType", "n1", {"title": "n1"}, pack_id=PACK)
        with pytest.raises(ValueError):
            env.builder.add_node("resource", "Document", "n1", {"pack_id": OTHER}, pack_id=PACK)
    assert env.moved() == {}


def test_failed_store_writes_do_not_move_times(env, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("store failure")

    monkeypatch.setattr(env.graph, "upsert_node", fail)
    assert str(env.node("n1")["stores"]["graph"]).startswith("error")
    if env.atomic:
        assert env.moved() == {}
        monkeypatch.setattr(env.docs, "upsert_source", fail)
        env.source("s2")
        assert env.moved() == {}


@needs_pg
@pytest.mark.parametrize("step", ["nodes", "finalize"])
def test_loader_in_an_open_postgresql_unit_locks_before_it_writes(tmp_path, monkeypatch, step):
    """호출자가 연 단위에서도 그래프 잠금, 팩 행, 나머지 행의 순서다. 문서 삭제가 첫 쓰기여도 같다.

    빌더는 열린 단위에서 벡터가 있는 노드를 쓰지 않는다. 그래서 노드 적재는 같은 노드의 낡은 문서만 지운다."""
    from sqlalchemy import event

    e = DatesEnv("pg-unit", tmp_path / "store", monkeypatch)
    try:
        _plant_stale_document(e)
        age(e.sql)
        path, live, seen = e.file([node_row("n1")]), e.live(), []

        def before(_conn, _cursor, statement, *_a):
            text = statement.strip()
            if "pg_advisory_xact_lock" in text and "947" not in text:
                seen.append("graph")
            elif "FROM packs" in text and text.endswith("FOR NO KEY UPDATE"):
                seen.append("pack")
            elif text.split()[0] in ("INSERT", "UPDATE", "DELETE"):
                seen.append("write")

        with principal_scope(e.principal), e.sql._pg_uow.unit_of_work():
            event.listen(e.sql._engine, "before_cursor_execute", before)
            try:
                if step == "nodes":
                    pack_load.load_nodes_incremental(PACK, path, e.builder, {}, live["nodes"], e.graph, e.docs,
                                                     live["doc_node_spaces"], vec=e.vec, sql=e.sql)
                else:
                    e.finalize(drop_nodes=["b"])
            finally:
                event.remove(e.sql._engine, "before_cursor_execute", before)
        assert seen[:2] == ["graph", "pack"] and "write" in seen, seen
        if step == "nodes":
            assert e.docs.get_node_doc("concept", "n1") is None
        assert e.moved() == {PACK: OUT}
    finally:
        e.close()


@contextlib.contextmanager
def _lock_orders(engine):
    """내용의 시각을 남긴 트랜잭션마다, 잠금과 쓰기가 나온 순서."""
    from sqlalchemy import event

    transactions, current, orders = [], {}, []

    def key(conn):
        return id(conn.connection.dbapi_connection)

    def begin(conn):
        current[key(conn)] = marks = []
        transactions.append(marks)

    def before(conn, _cursor, statement, *_a):
        marks, text = current[key(conn)], statement.strip()
        if "pg_advisory_xact_lock" in text and "947" not in text:
            marks.append("graph")
        elif "FROM packs" in text and text.endswith(("FOR NO KEY UPDATE", "FOR UPDATE")):
            marks.append("pack")
        elif text.startswith("UPDATE packs SET updated_at"):
            marks.append("time")
        elif text.split()[0] in ("INSERT", "UPDATE", "DELETE"):
            marks.append("write")

    event.listen(engine, "begin", begin)
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield orders
    finally:
        event.remove(engine, "begin", begin)
        event.remove(engine, "before_cursor_execute", before)
        orders.extend(marks for marks in transactions if "time" in marks)


LOCK_ORDERS = {
    "node": (CONTENT_WRITES["node"], ["graph", "pack"]),
    "edge": (CONTENT_WRITES["edge"], ["graph", "pack"]),
    "source": (CONTENT_WRITES["source"], ["graph", "pack"]),
    "copied-source": (_copy_source, ["graph", "pack"]),
    "load-chunks": (CONTENT_WRITES["load-chunks"], ["graph", "pack"]),
    "load-chunks-incremental": (CONTENT_WRITES["load-chunks-incremental"], ["graph", "pack"]),
}


@needs_pg
@pytest.mark.parametrize("name", LOCK_ORDERS)
def test_postgresql_units_lock_before_they_write(tmp_path, monkeypatch, name):
    """그래프 잠금, 팩 행, 나머지 행의 순서다. 순서가 다르면 같은 팩에 쓰는 두 단위가 서로를 기다린다."""
    write, expected = LOCK_ORDERS[name]
    e = DatesEnv("pg-unit", tmp_path / "store", monkeypatch)
    try:
        with _lock_orders(e.sql._engine) as orders:
            write(e)
        assert orders and all(marks[:len(expected)] == expected for marks in orders), orders
    finally:
        e.close()


def test_postgresql_fork_locks_before_it_writes(pgv):
    from opencrab.ontology.builder import OntologyBuilder

    pgv.record(batch(law_item("law:A")))
    builder = OntologyBuilder(pgv.graph, pgv.docs, pgv.sql, vec=pgv.vec)
    with principal_scope(pgv.principal), _lock_orders(pgv.engine) as orders:
        out = forkmod.fork_pack(pgv.sql, pgv.graph, pgv.docs, pgv.vec, None, builder, principal=pgv.principal,
                                src_pack_id=PACK, new_pack_id="copy")
    assert out.get("status") == "ok", out
    assert orders and all(marks[:2] == ["graph", "pack"] for marks in orders), orders


def test_postgresql_versioned_delete_locks_before_it_writes(pgv):
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(pgv.principal):
        builder = OntologyBuilder(pgv.graph, pgv.docs, pgv.sql, vec=pgv.vec)
        builder.add_node("resource", "Document", "a", {"title": "a"}, pack_id=PACK)
        builder.add_node("resource", "Document", "o1", {"title": "o1"}, pack_id=OTHER)
        cross_edge(pgv, "o1", "a")
        with _lock_orders(pgv.engine) as orders:
            pack_load.delete_pack(PACK, pgv.graph, pgv.docs, pgv.vec, sql=pgv.sql)
    assert [marks[:2] for marks in orders] == [["graph", "pack"]], orders


def test_atomic_write_and_time_roll_back_together(env, monkeypatch):
    """원자 단위에서는 시각을 쓰지 못하면 내용도 남지 않는다."""
    if not env.atomic:
        pytest.skip("공유 단위가 없는 배치")
    import opencrab.ontology.builder as builder_module

    def fail(*args, **kw):
        record_pack_write(*args, **kw)
        raise RuntimeError("time failure")

    monkeypatch.setattr(builder_module, "record_pack_write", fail)
    try:
        assert env.node("n1")["stores"]["graph"] != "ok"
    except RuntimeError:
        pass
    assert env.graph.get_node("Document", "n1") is None
    assert env.moved() == {}


# --- 기록 함수 ------------------------------------------------------------------------------------


def test_second_write_in_the_same_second_changes_no_row(env):
    from sqlalchemy import event

    record_pack_write(env.sql, PACK, ingested=True)
    if env.layout == "single":
        conn = env.sql.shared_file.connection()
        before = conn.total_changes
        for _ in range(3):  # 초가 바뀌는 자리에서 한 번은 쓸 수 있다
            record_pack_write(env.sql, PACK, ingested=True)
        assert conn.total_changes - before <= 1
        return
    counts = []

    def after(_conn, cursor, statement, *_a):
        if statement.startswith("UPDATE packs"):
            counts.append(cursor.rowcount)

    event.listen(env.sql._engine, "after_cursor_execute", after)
    try:
        for _ in range(3):
            record_pack_write(env.sql, PACK, ingested=True)
    finally:
        event.remove(env.sql._engine, "after_cursor_execute", after)
    assert len(counts) == 3 and sum(counts) <= 1


def test_late_record_does_not_touch_a_recreated_pack(env):
    row = get_pack(env.sql, PACK)
    assert row["created_at"]
    age(env.sql, created_at="2021-01-01 00:00:00" + ("" if env.sql._is_sqlite else "+00"))
    before = times(env.sql)[PACK]
    record_pack_write(env.sql, PACK, ingested=True, row=row)
    assert times(env.sql)[PACK] == before
    record_pack_write(env.sql, PACK, ingested=True, row=get_pack(env.sql, PACK))
    assert times(env.sql)[PACK] != before


def test_failed_record_outside_a_unit_is_only_a_warning(env, monkeypatch, caplog):
    """내용은 이미 저장됐다. 시각 기록의 실패가 쓰기를 실패로 만들지 않는다."""
    def fail(_target):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(*_record_opener(env), fail)
    with caplog.at_level(logging.WARNING):
        record_pack_write(env.sql, PACK, ingested=True)
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


@needs_pg
@pytest.mark.parametrize("columns", [("updated_at", "ingested_at"), ("updated_at",)])
def test_times_do_not_go_back_on_postgresql(tmp_path, monkeypatch, columns):
    """먼저 시작한 트랜잭션이 나중에 팩 행을 얻어도 더 새로운 시각을 되돌리지 않는다. 옛 시각만 바꾼다."""
    from sqlalchemy import text

    e = DatesEnv("pg-unit", tmp_path / "store", monkeypatch)
    try:
        with e.sql._pg_uow.unit_of_work():
            with e.sql._pg_uow.connection() as conn:
                conn.execute(text("SELECT now()"))
            with e.sql._engine.begin() as other:
                other.execute(text("UPDATE packs SET " + ", ".join(
                    f"{name} = now() + interval '1 hour'" for name in columns)))
            newer = times_outside(e)
            record_pack_write(e.sql, PACK, ingested=True)
        row = times(e.sql)[PACK]
        assert {name: row[name] for name in columns} == {name: newer[PACK][name] for name in columns}
        assert row["ingested_at"] != OLD
    finally:
        e.close()


def times_outside(e):
    from sqlalchemy import text

    with e.sql._engine.connect() as conn:
        rows = conn.execute(text("SELECT pack_id, created_at, ingested_at, updated_at FROM packs")).fetchall()
    return {r[0]: dict(zip(("created_at", "ingested_at", "updated_at"), (utc_seconds(str(v)) for v in r[1:])))
            for r in rows}


# --- 판본 -----------------------------------------------------------------------------------------


@pytest.fixture
def venv(tmp_path, monkeypatch):
    from tests._version_read_env import ReadEnv

    e = ReadEnv(tmp_path / "store", monkeypatch)
    e.tmp = tmp_path
    age(e.sql)
    yield e
    e.shutdown()


@pytest.fixture
def pgv(tmp_path, monkeypatch):
    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from tests.test_versions_write_pg import PgWrites

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    e = PgWrites(prefix="t504v")
    try:
        e.prepare(tmp_path)
        create_pack(e.sql, e.user_id, OTHER)
        age(e.sql)
        yield e
    finally:
        assert e.close() == 0


@pytest.fixture(params=["venv", "pgv"])
def versioned(request):
    return request.getfixturevalue(request.param)


def test_version_write_moves_both_times(versioned):
    e = versioned
    item = law_item("law:A")
    e.record(batch(item, dry_run=True))
    assert moved(e.sql) == {}
    assert e.record(batch(item))["seq"] is not None
    assert moved(e.sql) == {PACK: IN}
    age(e.sql)
    assert e.record(batch(item))["seq"] is None
    assert moved(e.sql) == {}


@pytest.mark.parametrize("versions", [False, True])
@pytest.mark.parametrize("backend", ["venv", "pgv"])
def test_fork_moves_only_the_copy(request, monkeypatch, backend, versions):
    """복사본의 각 단계가 시각을 남긴다. 출발 팩은 바뀌지 않는다."""
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.versions import fork as vfork

    e = request.getfixturevalue(backend)
    builder = OntologyBuilder(e.graph, e.docs, e.sql, vec=e.vec)
    with principal_scope(e.principal):
        builder.add_node("resource", "Document", "a", {"title": "a"}, pack_id=PACK)
    if versions:
        e.record(batch(law_item("law:A")))
    age(e.sql)
    steps = {}

    def watch(module, name):
        real = getattr(module, name)

        def run(*args, **kw):
            # PostgreSQL의 포크는 복제한 저장소의 단위에 쓴다. ``e.sql``로 보면 그 단위의 팩 행 잠금을 기다린다.
            used = SimpleNamespace(sql=args[0] if name == "_import_vectors" else args[3].sql)
            age(used.sql) if not _in_unit(used) else _age_inside(used)
            out = real(*args, **kw)
            steps[name] = _moved_inside(used) if _in_unit(used) else moved(used.sql)
            return out

        monkeypatch.setattr(module, name, run)

    watch(forkmod, "_import_vectors")
    if versions:
        watch(vfork, "_write_group")
    with principal_scope(e.principal):
        out = forkmod.fork_pack(e.sql, e.graph, e.docs, e.vec, None, builder, principal=e.principal,
                                src_pack_id=PACK, new_pack_id="copy")
    assert out.get("status") == "ok", out
    assert steps == {name: {"copy": IN} for name in steps}
    assert set(steps) == ({"_import_vectors", "_write_group"} if versions else {"_import_vectors"})
    row = times(e.sql)
    assert row[PACK] == {"created_at": OLD, "ingested_at": OLD, "updated_at": OLD}
    assert row["copy"]["ingested_at"] != OLD


def _in_unit(e) -> bool:
    shared = getattr(e.sql, "shared_file", None)
    if shared is not None:
        return bool(shared.in_unit_of_work)
    uow = getattr(e.sql, "_pg_uow", None)
    return uow is not None and uow.active


def _run_inside(e, statement):
    shared = getattr(e.sql, "shared_file", None)
    if shared is not None:
        return shared.connection().execute(statement)
    from sqlalchemy import text

    with e.sql._pg_uow.connection(write=True) as conn:
        return conn.execute(text(statement))


def _age_inside(e):
    _run_inside(e, "UPDATE packs SET created_at = '2020-01-02 03:04:05', ingested_at = '2020-01-02 03:04:05', "
                   "updated_at = '2020-01-02 03:04:05'")


def _moved_inside(e):
    rows = _run_inside(e, "SELECT pack_id, ingested_at, updated_at FROM packs").fetchall()
    out = {}
    for pack, ingested, updated in rows:
        fresh = [not str(value).startswith("2020-01-02") for value in (ingested, updated)]
        if any(fresh):
            out[pack] = IN if fresh[0] else OUT
    return out


@pytest.mark.parametrize("recreated", [False, True])
def test_plain_fork_without_a_unit(tmp_path, monkeypatch, recreated):
    """다섯 파일 배치의 포크도 마지막 벡터 복사까지 시각을 남긴다."""
    from sqlalchemy import text

    e = DatesEnv("five", tmp_path / "store", monkeypatch)
    try:
        real, copy, seen = forkmod._import_vectors, e.vec.import_vectors, []

        def imported(*args, **kw):
            out = copy(*args, **kw)
            if recreated:
                # 복사하는 사이 예약이 지워지고 같은 소유자가 같은 id로 새 팩을 만들었다.
                with e.sql._engine.begin() as conn:
                    conn.execute(text("UPDATE packs SET forked_from = NULL WHERE pack_id = 'copy'"))
            return out

        def run(*args, **kw):
            age(e.sql)
            out = real(*args, **kw)
            seen.append({p for p, row in times(e.sql).items() if row["ingested_at"] != OLD})
            return out

        monkeypatch.setattr(e.vec, "import_vectors", imported)

        monkeypatch.setattr(forkmod, "_import_vectors", run)
        with principal_scope(e.principal):
            out = forkmod.fork_pack(e.sql, e.graph, e.docs, e.vec, None, e.builder, principal=e.principal,
                                    src_pack_id=PACK, new_pack_id="copy")
        assert out.get("status") == "ok", out
        assert seen == [set() if recreated else {"copy"}]
    finally:
        e.close()


@pytest.mark.parametrize("change", [{"owner_id": "someone"}, {"forked_from": None}, {"status": "ready"}])
def test_fork_record_changes_only_its_own_reservation(env, change):
    """포크는 등록부를 다시 읽지 않는다. 예약할 때 아는 소유자, 출발 팩, 상태로 자기 행만 고른다."""
    from sqlalchemy import text

    from opencrab.execution._sql import write_connection

    begin_pack_creation(env.sql, env.user_id, "copy", forked_from=PACK)
    other = create_user(env.sql, "someone")
    age(env.sql)
    record_pack_write(env.sql, "copy", ingested=True, fork=(env.user_id, PACK))
    assert env.moved() == {"copy": IN}
    age(env.sql)
    (column, value), = change.items()
    with write_connection(env.sql) as conn:
        conn.execute(text(f"UPDATE packs SET {column} = :value WHERE pack_id = 'copy'"),
                     {"value": other if column == "owner_id" else value})
    record_pack_write(env.sql, "copy", ingested=True, fork=(env.user_id, PACK))
    assert env.moved() == {}


@pytest.mark.parametrize("read", ["graph", "registry"])
@pytest.mark.parametrize("layout", ["five", pytest.param("pg", marks=needs_pg)])
def test_failed_read_for_the_times_does_not_stop_a_delete(tmp_path, monkeypatch, caplog, layout, read):
    """다른 팩의 시각에만 쓰는 읽기가 실패해도 노드와 팩은 지워지고 이 팩의 시각은 남는다."""
    e = DatesEnv(layout, tmp_path / "store", monkeypatch)
    try:
        e.cross_edge("o1", "a")
        e.cross_edge("o1", "b")
        age(e.sql)

        def fail(*_a, **_k):
            raise RuntimeError("secret detail")

        monkeypatch.setattr(pack_load, "_other_owner_map" if read == "graph" else "get_pack", fail)
        with caplog.at_level(logging.WARNING):
            e.finalize(drop_nodes=["b"])
            assert e.graph.get_node("Document", "b") is None
            assert e.moved() == {PACK: OUT}
            age(e.sql)
            e.delete()
        assert e.graph.get_node("Document", "a") is None
        assert e.moved() == {PACK: OUT}
        assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text
    finally:
        e.close()


def test_failed_read_for_the_times_rolls_back_an_atomic_delete(tmp_path, monkeypatch):
    """원자 단위의 삭제는 시각과 함께 남거나 함께 사라진다."""
    e = DatesEnv("single", tmp_path / "store", monkeypatch)
    try:
        def fail(*_a, **_k):
            raise RuntimeError("store failure")

        monkeypatch.setattr(pack_load, "_other_owner_map", fail)
        e.finalize(drop_nodes=["b"])
        assert e.graph.get_node("Document", "b") is not None
    finally:
        e.close()


def test_migration_that_only_removes_old_sources(venv):
    """이관은 판본을 쓰면 넣기이고, 판본이 이미 같고 옛 원문만 지우면 수정일만 바뀐다."""
    from tests.test_versions_migration import apply, build, legacy, plan, source

    item = legacy(venv)
    path = build(venv, item)
    age(venv.sql)
    apply(venv, path, plan(venv, path))
    assert moved(venv.sql) == {PACK: IN}
    source(venv, "leftover", "original", "x")
    age(venv.sql)
    path = build(venv, item)
    approved = plan(venv, path)
    if not approved["ok"]:
        pytest.fail(json.dumps(approved, ensure_ascii=False, default=str))
    apply(venv, path, approved)
    assert venv.docs.get_source("leftover") is None
    assert moved(venv.sql) == {PACK: OUT}


@pytest.mark.parametrize("kind", ["plain", "version"])
def test_move_marks_both_packs(venv, monkeypatch, kind):
    """도착 팩에는 내용이 들어오고 출발 팩은 줄어든다. 되돌리면 방향이 바뀐다."""
    from tests.test_versions_move import apply, mover, replay

    monkeypatch.setattr("opencrab.pack.move.backup_single_root",
                        lambda *a, **k: SimpleNamespace(counts=lambda: {}, set_dir=venv.tmp / "backup"))
    if kind == "plain":
        venv.seed_node("n1")
    else:
        venv.record(batch(law_item("n1")))
    age(venv.sql)
    plan = mover(venv).plan(PACK, OTHER, node_ids=["n1"])
    assert moved(venv.sql) == {}
    result = apply(venv, plan)
    assert moved(venv.sql) == {OTHER: IN, PACK: OUT}
    age(venv.sql)
    replay(venv, result, reverse=True)
    assert moved(venv.sql) == {OTHER: OUT, PACK: IN}


def test_versioned_delete_marks_the_pack_that_loses_an_edge(versioned):
    from opencrab.ontology.builder import OntologyBuilder

    e = versioned
    with principal_scope(e.principal):
        builder = OntologyBuilder(e.graph, e.docs, e.sql, vec=e.vec)
        builder.add_node("resource", "Document", "a", {"title": "a"}, pack_id=PACK)
        builder.add_node("resource", "Document", "o1", {"title": "o1"}, pack_id=OTHER)
        cross_edge(e, "o1", "a")
        age(e.sql)
        pack_load.delete_pack(PACK, e.graph, e.docs, e.vec, sql=e.sql)
    assert PACK not in times(e.sql)
    assert moved(e.sql) == {OTHER: OUT}


@pytest.mark.parametrize("kinds", [("version", "version"), ("version", "plain"), ("plain", "plain")])
def test_concurrent_writes_to_one_pack_finish(pgv, kinds):
    """같은 팩에 동시에 쓰는 두 단위는 잠금 순서가 같으므로 교착 없이 끝난다."""
    from concurrent.futures import ThreadPoolExecutor

    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.stores._pg_uow import PgUnitOfWork
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_pg_env import DIM, VEC, embed

    uow = PgUnitOfWork(pgv.engine)
    sql = SQLStore(pgv.url, engine=pgv.engine, pg_uow=uow)
    builder = OntologyBuilder(PGGraphStore(pgv.engine, schema=pgv.schema, pg_uow=uow),
                              PgDocStore(pgv.engine, schema=pgv.schema, pg_uow=uow), sql,
                              vec=PgVectorStore(pgv.engine, embed, dim=DIM, collection_name=VEC, pg_uow=uow))

    def write(worker, kind):
        for i in range(8):
            key = f"{kind}:{worker}:{i}"
            if kind == "version":
                assert pgv.record(batch(law_item(key)))["seq"] is not None
            else:
                with principal_scope(pgv.principal):
                    out = builder.add_node("resource", "Document", key, {"title": key}, pack_id=PACK)
                assert out["stores"]["graph"] == "ok", out

    with ThreadPoolExecutor(max_workers=2) as pool:
        for job in [pool.submit(write, n, kind) for n, kind in enumerate(kinds)]:
            job.result(timeout=60)
    assert moved(pgv.sql) == {PACK: IN}


def test_delete_and_writes_to_the_other_pack_finish(pgv):
    """한 팩의 삭제가 다른 팩의 행에도 시각을 남긴다. 그 팩에 쓰는 단위와 서로 기다리지 않는다."""
    from concurrent.futures import ThreadPoolExecutor

    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source
    from opencrab.stores._pg_uow import PgUnitOfWork
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_pg_env import DIM, VEC, embed

    uow = PgUnitOfWork(pgv.engine)
    sql = SQLStore(pgv.url, engine=pgv.engine, pg_uow=uow)
    graph = PGGraphStore(pgv.engine, schema=pgv.schema, pg_uow=uow)
    docs = PgDocStore(pgv.engine, schema=pgv.schema, pg_uow=uow)
    vec = PgVectorStore(pgv.engine, embed, dim=DIM, collection_name=VEC, pg_uow=uow)
    builder = OntologyBuilder(graph, docs, sql, vec=vec)
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    with principal_scope(pgv.principal):
        for key in ("o1", "o2"):
            builder.add_node("resource", "Document", key, {"title": key}, pack_id=OTHER)

    def write():
        with principal_scope(pgv.principal):
            for i in range(12):
                key = f"w{i}"
                assert builder.add_node("resource", "Document", key, {"title": key}, pack_id=OTHER)[
                    "stores"]["graph"] == "ok"
                write_source(sql, hybrid, docs, vec, graph=graph, text="body", source_id=f"s{i}", pack_id=OTHER)

    def delete():
        with principal_scope(pgv.principal):
            for i in range(4):
                pack = f"gone{i}"
                create_pack(sql, pgv.user_id, pack)
                builder.add_node("resource", "Document", pack, {"title": pack}, pack_id=pack)
                cross_edge(pgv, "o1", pack)
                pack_load.delete_pack(pack, graph, docs, vec, sql=sql)
                assert get_pack(sql, pack) is None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for job in [pool.submit(write), pool.submit(delete)]:
                job.result(timeout=90)
    finally:
        assert hybrid.stop_bm25_worker(timeout=10)
    assert moved(pgv.sql) == {OTHER: IN}


# --- 원문 색인과 벡터 캐시 ---------------------------------------------------------------------------


def test_recording_does_not_touch_schema_version_or_the_vector_cache(tmp_path, monkeypatch):
    e = DatesEnv("single", tmp_path / "store", monkeypatch)
    try:
        conn = e.sql.shared_file.connection()

        def state():
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name <> 'packs' ORDER BY name")]
            rows = {}
            for table in tables:
                try:
                    rows[table] = [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')]  # noqa: S608
                except sqlite3.OperationalError:
                    continue  # 가상 표의 일부는 전체 조회를 받지 않는다. 그림자 표는 따로 센다.
            return conn.execute("PRAGMA schema_version").fetchone()[0], e.vec._ann_epoch, rows

        # 쓰기 단위를 열면 밀린 색인을 처리한다. 먼저 비워 두어 시각 기록만 본다.
        raw_write(e.sql, lambda: None, PACK)
        before = state()
        record_pack_write(e.sql, PACK, ingested=True)
        assert e.moved() == {PACK: IN}
        after = state()
        assert after[:2] == before[:2]
        assert {t for t in before[2] if after[2].get(t) != before[2][t]} == set()
    finally:
        e.close()


# --- 표 이관 --------------------------------------------------------------------------------------


def _without_column(path):
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE packs DROP COLUMN ingested_at")
    conn.commit()
    conn.close()


def test_old_table_gains_the_column_once_and_keeps_its_rows(tmp_path, monkeypatch):
    path = tmp_path / "opencrab.db"
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    sql = SQLStore(f"sqlite:///{path}")
    user = create_user(sql, "owner", is_local=True)
    create_pack(sql, user, PACK)
    before = get_pack(sql, PACK)
    sql.close()
    _without_column(path)
    for _ in range(2):
        sql = SQLStore(f"sqlite:///{path}")
        assert get_pack(sql, PACK) == {**before, "ingested_at": None}
        sql.close()
    record = SQLStore(f"sqlite:///{path}")
    record_pack_write(record, PACK, ingested=True)
    assert get_pack(record, PACK)["ingested_at"]
    record.close()


@needs_pg
def test_old_postgresql_table_gains_the_column():
    from tests._version_pg_env import PgVersionEnv

    e = PgVersionEnv(prefix="t504m")
    try:
        user = create_user(e.sql, "owner", is_local=True)
        create_pack(e.sql, user, PACK)
        before = get_pack(e.sql, PACK)
        e.q("ALTER TABLE packs DROP COLUMN ingested_at")
        for _ in range(2):
            sql = SQLStore(e.url, engine=e.engine)
            assert get_pack(sql, PACK) == {**before, "ingested_at": None}
    finally:
        assert e.close() == 0


def _reopen_an_old_single_file(e):
    """세대 열까지 있는 옛 파일로 되돌린 뒤 새 코드로 연다. 더한 열은 맨 뒤에 온다."""
    conn = e.sql.shared_file.connection()
    conn.execute("ALTER TABLE packs DROP COLUMN ingested_at")
    conn.commit()
    SQLStore(f"sqlite:///{conn.execute('PRAGMA database_list').fetchone()[2]}", shared=e.sql.shared_file)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(packs)")]
    assert columns[-1] == "ingested_at" and "incarnation" in columns
    return columns


def test_every_loader_step_writes_after_the_column_is_added_last(tmp_path, monkeypatch):
    """운영 중인 단일 파일은 열을 차례로 더해 온 표다. 이관 뒤에도 적재, 마감과 삭제가 거부되지 않는다."""
    e = DatesEnv("single", tmp_path / "store", monkeypatch)
    try:
        _reopen_an_old_single_file(e)
        assert get_pack(e.sql, PACK)["ingested_at"] is None
        e.load_nodes([node_row("n1")])
        e.load_chunks([chunk_row("c1", "one")])
        assert get_pack(e.sql, PACK)["ingested_at"]
        e.finalize(drop_nodes=["n1"])
        assert e.graph.get_node("Document", "n1") is None
        e.delete()
        assert get_pack(e.sql, PACK) is None
    finally:
        e.close()


def test_version_write_after_the_column_is_added_last(venv):
    columns = _reopen_an_old_single_file(venv)
    assert "member_gen" in columns
    assert venv.record(batch(law_item("law:A")))["seq"] is not None
    assert get_pack(venv.sql, PACK)["ingested_at"]


@pytest.mark.parametrize("member_gen", [False, True])
def test_write_layout_accepts_the_table_with_and_without_the_column(member_gen):
    from opencrab.stores._single_file import packs_layout
    from opencrab.stores.sql_store import _TABLES_SQL_SQLITE
    from opencrab.versions.schema import MEMBER_GEN_COLUMN

    ddl = next(d for d in _TABLES_SQL_SQLITE if "EXISTS packs" in d).replace("IF NOT EXISTS ", "")
    tail = ", incarnation TEXT" + (f", {MEMBER_GEN_COLUMN}" if member_gen else "")
    current = ddl.rstrip().removesuffix(")") + tail + ")"
    old = re.sub(r",\s*ingested_at\s+TEXT", "", current)
    assert old != current
    migrated = old.rstrip().removesuffix(")") + ", ingested_at TEXT)"
    assert packs_layout(current) is not None
    assert packs_layout(current) == packs_layout(old) == packs_layout(migrated)
    assert packs_layout(old.rstrip().removesuffix(")") + ", surprise TEXT)") is None


# --- 목록 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("stored, shown", [
    (None, None), ("2026-01-02 03:04:05", "2026-01-02T03:04:05Z"),
    ("2026-01-02 12:04:05.123456+09:00", "2026-01-02T03:04:05Z"), ("not a time", None),
])
def test_utc_seconds(stored, shown):
    assert utc_seconds(stored) == shown


def test_origin_fields_name_no_owner(env):
    stranger = create_user(env.sql, "reader", is_local=False)
    set_visibility(env.sql, env.principal, PACK, "public-read")
    age(env.sql, ingested_at=None)
    row = next(r for r in list_packs_for(env.sql, Principal(user_id=stranger, is_local=False, disabled=False))
               if r["pack_id"] == PACK)
    shown = origin_fields(row, stranger)
    assert shown == {"is_owner": False, "created_at": OLD, "ingested_at": None, "updated_at": OLD}
    assert env.user_id not in json.dumps(shown)
    env.node("n1")
    mine = origin_fields(get_pack(env.sql, PACK), env.user_id)
    assert mine["is_owner"] and all(ISO.fullmatch(mine[k]) for k in ("created_at", "ingested_at", "updated_at"))


def test_three_lists_give_the_same_values(tmp_path, monkeypatch):
    """MCP, REST와 CLI의 목록이 같은 팩에 같은 네 값을 낸다."""
    from click.testing import CliRunner

    import apps.api.main as api
    from opencrab import config
    from opencrab.cli import main
    from opencrab.mcp import tools

    e = DatesEnv("five", tmp_path / "store", monkeypatch)
    try:
        monkeypatch.setenv("STORAGE_MODE", "sqlite")
        config.get_settings.cache_clear()
        e.node("n1")
        want = origin_fields(get_pack(e.sql, PACK), e.user_id)
        monkeypatch.setattr(tools, "_get_context", lambda: {"graph": e.graph, "sql": e.sql})
        with principal_scope(e.principal):
            listed = tools.dispatch_tool("content_pack_list", {})
        mcp = next(p for p in listed["packs"] if p["pack_id"] == PACK)
        assert list(mcp)[:3] == ["pack_id", "node_count", "title"]
        assert {k: mcp[k] for k in want} == want and set(mcp) == {"pack_id", "node_count", "title", *want}

        auth = api.AuthContext(user_id=e.user_id, tier="free", principal=e.principal)
        monkeypatch.setattr(api, "_meter_call", lambda *_a: None)
        ctx = SimpleNamespace(sql=e.sql, graph=e.graph, settings=config.get_settings())
        rest = next(p for p in api.list_packs(auth=auth, ctx=ctx)["packs"]
                    if p["pack_id"] == PACK)
        assert {k: rest[k] for k in want} == want
        changed = api.set_pack_visibility(PACK, api.VisibilityRequest(visibility="private"), auth=auth, ctx=ctx)
        assert set(rest) - {"created_at", "ingested_at", "updated_at"} == set(changed.get("pack", changed))

        stage = e.d / "packs" / PACK / "stage"
        stage.mkdir(parents=True)
        (stage / "manifest.json").write_text(json.dumps({"pack_id": PACK, "title": PACK, "version": "1"}))
        want = origin_fields(get_pack(e.sql, PACK), e.user_id)
        out = CliRunner().invoke(main, ["packs", "list"])
        assert out.exit_code == 0, out.output
        line = (f"{PACK}: is_owner=true created_at={want['created_at']} ingested_at={want['ingested_at']} "
                f"updated_at={want['updated_at']}")
        assert line in out.output.splitlines(), out.output
    finally:
        config.get_settings.cache_clear()
        e.close()


def test_backfill_marks_the_packs_that_gained_rows(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from opencrab import config
    from opencrab.cli import main

    e = DatesEnv("five", tmp_path / "store", monkeypatch)
    try:
        monkeypatch.setenv("STORAGE_MODE", "sqlite")
        config.get_settings.cache_clear()
        e.graph.upsert_node("Agent", "loose", {"source_path": f"/data/packs/{PACK}/x.md"})
        assert CliRunner().invoke(main, ["packs", "backfill-pack-id"]).exit_code == 0
        assert e.moved() == {}
        out = CliRunner().invoke(main, ["packs", "backfill-pack-id", "--apply"])
        assert out.exit_code == 0, out.output
        assert e.moved() == {PACK: IN}
    finally:
        config.get_settings.cache_clear()
        e.close()


def test_backfill_succeeds_when_the_registry_cannot_be_opened(tmp_path, monkeypatch):
    """행은 이미 저장됐다. 시각을 남기지 못해도 명령은 성공이고 경고를 낸다."""
    from click.testing import CliRunner

    from opencrab import config
    from opencrab.cli import main

    e = DatesEnv("five", tmp_path / "store", monkeypatch)
    try:
        monkeypatch.setenv("STORAGE_MODE", "sqlite")
        config.get_settings.cache_clear()
        e.graph.upsert_node("Agent", "loose", {"source_path": f"/data/packs/{PACK}/x.md"})

        def fail(_cfg):
            raise RuntimeError("secret detail")

        monkeypatch.setattr("opencrab.stores.factory.make_sql_store", fail)
        out = CliRunner().invoke(main, ["packs", "backfill-pack-id", "--apply"])
        assert out.exit_code == 0, out.output
        assert "times were not recorded: RuntimeError" in out.output and "secret detail" not in out.output
        assert e.graph.get_node("Agent", "loose")["pack_id"] == PACK
        assert e.moved() == {}
    finally:
        config.get_settings.cache_clear()
        e.close()
