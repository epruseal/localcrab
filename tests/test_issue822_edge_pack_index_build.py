"""#822: 팩 단위 엣지 조회가 선택 색인 ``idx_edges_pack``을 쓴다.

색인은 접근 경로만 바꾼다. 색인이 있을 때와 지웠을 때의 결과를 같은 자료에서 비교하고, 색인이 없는
기존 DB와 색인을 만들지 못하는 DB에서도 쓰기가 막히지 않는지 본다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator

import pytest

from opencrab.pack import load as pack_load
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sql_graph_base import EDGE_PACK_INDEX
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_factory_single_file import (
    _authorized_root,
    _close_all,
    _make_four,
    _single_env,
    _single_settings,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _isolate_single_registry,  # noqa: F401  (autouse 고정물이다)
)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

NAME = EDGE_PACK_INDEX.name
CREATE = SQLITE.render_index(EDGE_PACK_INDEX)
DROP = f"DROP INDEX IF EXISTS {NAME}"
PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


class _NoVec:
    available = False


def _has_index(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (NAME,)).fetchone() is not None


def _raw_edge(conn, src: str, dst: str, raw: str, relation: str = "rel") -> None:
    conn.execute("INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) "
                 "VALUES ('Document',?,?,'Document',?,?)", (src, relation, dst, raw))


def _seed(conn, background: int = 60) -> None:
    """팩 p와 q의 엣지, 소유가 특이한 엣지, 다른 팩의 배경 엣지를 넣는다."""
    for pack in ("p", "q", "bg"):
        for i in range(8):
            conn.execute("INSERT INTO graph_nodes(node_type,node_id,space_id,properties) VALUES ('Document',?,'resource',?)",
                         (f"{pack}{i}", json.dumps({"pack_id": pack, "space": "resource"})))
    for i in range(7):
        _raw_edge(conn, f"p{i}", f"p{i + 1}", json.dumps({"pack_id": "p", "n": i}))
        _raw_edge(conn, f"q{i}", f"q{i + 1}", json.dumps({"pack_id": "q"}))
    odd = [
        "{}", '{"pack_id": null}', '{"pack_id": ""}', '{"pack_id": 7}', '{"pack_id": ["p"]}', '{"pack_id": {"x": "p"}}',
        '{"pack_id": "p", "pack_id": "q"}', '{"pack_id": "q", "pack_id": "p"}', '{"PACK_ID": "p"}', '[1, 2]', '"p"',
    ]
    if sqlite3.sqlite_version_info >= (3, 42):
        # JSON5를 모르는 SQLite는 이 행을 손상 JSON으로 보고 색인을 만들지 않는다.
        odd.append("{pack_id: 'p'}")
    for i, raw in enumerate(odd):
        _raw_edge(conn, "p0", "p5", raw, relation=f"odd{i}")
    _raw_edge(conn, "q0", "bg0", '{"pack_id": "p"}', relation="both-ends-elsewhere")
    _raw_edge(conn, "p0", "q0", '{"pack_id": "q"}', relation="cross")
    for i in range(background):
        _raw_edge(conn, f"bg{i % 8}", f"bg{(i * 3 + 1) % 8}", '{"pack_id": "bg"}', relation=f"bg{i}")
    conn.commit()


@pytest.fixture
def pair(tmp_path) -> Iterator[tuple[LocalGraphStore, LocalSQLDocStore]]:
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    docs = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    yield graph, docs
    graph.close()
    docs.close()


def _pack_edge_statements(graph, docs, pack: str) -> list[str]:
    """제품 함수가 실제로 실행한 팩 엣지 질의(값을 채운 문장)를 모은다."""
    seen: list[str] = []
    graph._conn.set_trace_callback(seen.append)
    try:
        pack_load.pack_live_counts(pack, graph, docs, _NoVec())
        pack_load.live_pack_state(pack, graph, docs, _NoVec())
    finally:
        graph._conn.set_trace_callback(None)
    return [sql for sql in seen if "FROM graph_edges" in sql]


def _plan(conn, sql: str, params=()) -> str:
    return " | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def _steps(conn, sql: str) -> int:
    count = [0]

    def tick() -> int:
        count[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        conn.execute(sql).fetchall()
    finally:
        conn.set_progress_handler(None, 0)
    return count[0]


# ---------------------------------------------------------------------------
# 접근 경로와 비용
# ---------------------------------------------------------------------------


def test_pack_edge_reads_search_the_index_and_control_scans(pair):
    graph, docs = pair
    _seed(graph._conn)
    statements = _pack_edge_statements(graph, docs, "p")
    assert len(statements) == 2, statements
    for sql in statements:
        assert "SCAN graph_edges" in _plan(graph._conn, sql)
    graph._conn.execute(CREATE)
    for sql in statements:
        assert f"SEARCH graph_edges USING INDEX {NAME}" in _plan(graph._conn, sql)


def test_cost_does_not_grow_with_other_packs(pair):
    graph, docs = pair
    conn = graph._conn
    _seed(conn, background=100)
    statements = _pack_edge_statements(graph, docs, "p")
    small_scan = [_steps(conn, sql) for sql in statements]
    conn.execute(CREATE)
    small = [_steps(conn, sql) for sql in statements]
    for i in range(3000):
        _raw_edge(conn, f"bg{i % 8}", f"bg{(i * 3 + 1) % 8}", '{"pack_id": "bg"}', relation=f"more{i}")
    conn.commit()
    # 문장 하나의 단계 수는 준비 상태에 따라 몇 단계 달라진다. 더한 엣지 3000개에 견주어 늘지 않는지 본다.
    assert all(after < before + 100 for before, after in
               zip(small, [_steps(conn, sql) for sql in statements], strict=True))
    conn.execute(DROP)
    # 대조군: 색인이 없으면 같은 계측이 증가를 본다.
    assert all(after > before + 3000 for before, after in
               zip(small_scan, [_steps(conn, sql) for sql in statements], strict=True))


# ---------------------------------------------------------------------------
# 결과 불변
# ---------------------------------------------------------------------------


def _edge_keys(rows) -> list:
    return [json.dumps(row, sort_keys=True, default=str) for row in rows]


def _results(graph, docs) -> dict:
    out: dict = {}
    for pack in ("p", "q", "bg", "7", "", "none"):
        out["counts", pack] = pack_load.pack_live_counts(pack, graph, docs, _NoVec())
        out["state", pack] = pack_load.live_pack_state(pack, graph, docs, _NoVec())
        # 판본 이관의 보존 행 질의(migration_build.check_preserved)는 정렬한 행을 지문에 넣는다.
        out["preserved", pack] = [tuple(row) for row in graph._conn.execute(
            "SELECT from_id,relation,to_id,properties FROM graph_edges "
            "WHERE json_extract(properties,'$.pack_id')=? ORDER BY from_id,relation,to_id", (pack,))]
    # 정렬 없는 LIMIT이 있는 경로는 순서까지 같아야 한다.
    for limit in (3, 1000):
        for scope in (["p"], ["bg"], ["p", "q"]):
            out["scoped", limit, tuple(scope)] = _edge_keys(graph.export_edges_scoped(scope, limit))
            out["relations", limit, tuple(scope)] = _edge_keys(
                graph.find_by_relations_scoped("p0", ["rel", "cross", "odd0"], scope, limit=limit))
        for pack in (None, "p", "bg"):
            out["export", limit, pack] = _edge_keys(graph.export_edges(pack, limit))
    out["scoped_count"] = graph.count_exported_edges_scoped(["p", "bg"])
    return out


def test_results_are_equal_with_and_without_the_index(pair):
    graph, docs = pair
    _seed(graph._conn)
    without = _results(graph, docs)
    assert without["counts", "p"]["edges"] > 7 and without["counts", "bg"]["edges"] == 60
    assert len(without["scoped", 1000, ("bg",)]) > 3
    graph._conn.execute(CREATE)
    assert _results(graph, docs) == without


def _seed_hub(conn) -> list[str]:
    """``p0``에 이웃이 상한보다 많고, 저장 순서가 팩 순서와 다른 엣지를 만든다. 관계 이름을 돌려준다."""
    raws = ['{"pack_id": "q"}', '{"pack_id": "p"}', "{}", '{"pack_id": "bg"}', '{"pack_id": ""}']
    relations = [f"hub{i}" for i in range(40)]
    for i, relation in enumerate(relations):
        other = f"{'qp'[i % 2]}{(i * 5 + 1) % 8}"
        ends = ("p0", other) if i % 3 else (other, "p0")
        _raw_edge(conn, *ends, raws[i % len(raws)], relation=relation)
    _raw_edge(conn, "p1", "q1", '{"pack_id": "edge-only"}', relation="edge-only")
    conn.commit()
    return relations


def _ordered_reads(graph, docs, relations) -> dict:
    """정렬이 없는 엣지 조회의 결과를 받은 순서 그대로 모은다."""
    out: dict = {}
    filters = [{}, {"pack_ids": ["p"]}, {"pack_ids": ["q", "p"]}, {"pack_ids": ["p"], "include_unpackaged": True},
               {"spaces": ["resource"]}, {"pack_ids": ["bg", "q", "p"], "spaces": ["resource"]}]
    for direction in ("out", "in", "both"):
        for limit in (3, 9, 1000):
            for number, kwargs in enumerate(filters):
                for depth in (1, 2):
                    out["neighbors", direction, limit, number, depth] = _edge_keys(
                        graph.find_neighbors("p0", direction=direction, depth=depth, limit=limit, **kwargs))
            out["relations", direction, limit] = _edge_keys(
                graph.find_by_relations("p0", relations, direction=direction, limit=limit))
            out["relations_scoped", direction, limit] = _edge_keys(
                graph.find_by_relations_scoped("p0", relations, ["q", "p"], direction=direction, limit=limit))
    for limit in (3, 1000):
        for pack in (None, "p", "q"):
            out["export", limit, pack] = _edge_keys(graph.export_edges(pack, limit))
        for scope in (["p"], ["q", "p"]):
            for revisions in (False, True):
                out["export_scoped", limit, tuple(scope), revisions] = _edge_keys(
                    graph.export_edges_scoped(scope, limit, include_revisions=revisions))
    out["path"] = _edge_keys(graph.find_path("p0", "p5"))
    out["counts"] = (graph.count_exported_edges_scoped(["q", "p"]), graph.count_dangling_edges(),
                     sorted(graph.list_pack_ids()), graph.has_pack_rows("edge-only"), graph.has_pack_rows("absent"))
    for sql in _pack_edge_statements(graph, docs, "p"):
        out["pack", sql] = [tuple(row) for row in graph._conn.execute(sql)]
    return out


@pytest.mark.parametrize("analyzed", ["never", "before_build", "after_build"])
def test_order_and_plans_of_unordered_reads_do_not_change(pair, analyzed):
    """상한만 있고 정렬이 없는 조회는 접근 경로가 바뀌면 다른 행을 낸다. 순서와 실행 계획을 함께 본다.

    병합 도구는 게시 전에 ``ANALYZE``를 실행한다. 그래서 통계가 있는 DB와 없는 DB를 모두 본다.
    """
    graph, docs = pair
    conn = graph._conn
    _seed(conn, background=600)
    relations = _seed_hub(conn)
    if analyzed == "before_build":
        conn.execute("ANALYZE main")
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        without = _ordered_reads(graph, docs, relations)
    finally:
        conn.set_trace_callback(None)
    # 상한이 실제로 결과를 자르고, 자르기 전의 순서가 정렬된 순서와 다르다.
    assert len(without["neighbors", "both", 3, 0, 1]) == 3 < len(without["neighbors", "both", 1000, 0, 1])
    assert without["relations", "out", 1000] != sorted(without["relations", "out", 1000])
    # 팩 엣지 문장은 자기 추적기로 모으므로 따로 더한다.
    pack_reads = set(_pack_edge_statements(graph, docs, "p"))
    statements = sorted(pack_reads | {
        sql for sql in seen if "graph_edges" in sql and sql.lstrip().upper().startswith("SELECT")})
    assert any(sql.startswith("SELECT to_type, to_id, relation, properties FROM graph_edges") for sql in statements)
    if analyzed == "after_build":
        # 통계가 바뀐 효과와 색인의 효과를 나눈다. 색인이 없는 쪽도 통계가 있어야 한다.
        conn.execute("ANALYZE main")
        without = _ordered_reads(graph, docs, relations)
    plans = {sql: _plan(conn, sql) for sql in statements}
    conn.execute(CREATE)
    if analyzed == "after_build":
        conn.execute("ANALYZE main")
    changed = [sql for sql in statements if _plan(conn, sql) != plans[sql]]
    # 계획이 바뀌는 것은 팩 하나를 읽는 문장과 행의 유무만 보는 문장뿐이다.
    assert pack_reads <= set(changed)
    others = [sql for sql in changed if sql not in pack_reads]
    assert all(sql.startswith("SELECT 1 FROM graph_edges WHERE") for sql in others), others
    assert all(NAME in _plan(conn, sql) for sql in changed)
    assert _ordered_reads(graph, docs, relations) == without


# ---------------------------------------------------------------------------
# 생성
# ---------------------------------------------------------------------------


def _reopen(graph) -> LocalGraphStore:
    path = graph._db_path
    graph.close()
    return LocalGraphStore(path)


def test_first_mutation_builds_and_open_or_read_does_not(pair):
    graph, docs = pair
    _seed(graph._conn)
    other = _reopen(graph)
    try:
        assert not _has_index(other._conn)
        assert other.count_exported_edges_scoped(["p"]) > 0
        assert not _has_index(other._conn)
        other.upsert_node("Document", "new", {"pack_id": "p"}, "resource")
        assert _has_index(other._conn)
        assert other._classify_schema(other._conn) == "target"
        # 밖에서 지워도 다음 변경이 다시 만든다.
        other._conn.execute(DROP)
        other.upsert_node("Document", "new2", {"pack_id": "p"}, "resource")
        assert _has_index(other._conn)
    finally:
        other.close()


def test_rolled_back_mutation_leaves_no_index_and_next_one_builds(pair):
    graph, _docs = pair

    def fail(tx):
        assert _has_index(graph._conn)
        raise ValueError("caller failure")

    with pytest.raises(ValueError, match="caller failure"):
        graph._run_mutation_tx(fail)
    assert not _has_index(graph._conn)
    graph.upsert_node("Document", "n", {"pack_id": "p"})
    assert _has_index(graph._conn)


def test_corrupt_edge_row_keeps_the_store_writable(pair, caplog):
    graph, docs = pair
    _seed(graph._conn)
    _raw_edge(graph._conn, "p1", "p6", '{"pack_id": "secret-pack"', relation="corrupt")
    graph._conn.commit()
    before = pack_load.pack_live_counts("p", graph, docs, _NoVec())
    with caplog.at_level(logging.WARNING, logger="opencrab.stores.local_graph_store"):
        graph.upsert_node("Document", "w1", {"pack_id": "z"})
        graph.upsert_edge("Document", "p1", "added", "Document", "p2", {"pack_id": "z"})
    assert [r.getMessage() for r in caplog.records] == [
        "edge pack index not built (exception=OperationalError); pack edge reads scan the table"]
    assert not _has_index(graph._conn)
    assert not graph._conn.in_transaction
    assert graph.schema_state == "target"
    assert graph.get_node("Document", "w1") is not None
    assert pack_load.pack_live_counts("p", graph, docs, _NoVec()) == before
    assert pack_load.pack_live_counts("z", graph, docs, _NoVec())["edges"] == 1


def _interrupt_build(conn) -> None:
    """색인 생성 문장을 한 번 중단한다. SQLite는 이때 저장점이 아니라 트랜잭션 전체를 되돌린다."""
    armed = [False]

    def trace(sql: str) -> None:
        if sql.startswith("CREATE INDEX"):
            armed[0] = True

    def tick() -> int:
        if armed[0]:
            armed[0] = False
            return 1
        return 0

    conn.set_trace_callback(trace)
    conn.set_progress_handler(tick, 1)


def test_build_that_loses_the_transaction_fails_one_write_only(pair, caplog):
    graph, docs = pair
    _seed(graph._conn)
    _interrupt_build(graph._conn)
    with caplog.at_level(logging.WARNING, logger="opencrab.stores.local_graph_store"):
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            graph.upsert_node("Document", "lost", {"pack_id": "p"})
        assert not graph._conn.in_transaction
        graph.upsert_node("Document", "kept", {"pack_id": "p"})
    assert [r.getMessage() for r in caplog.records] == [
        "edge pack index not built (exception=OperationalError); pack edge reads scan the table"]
    assert not _has_index(graph._conn)
    assert graph.get_node("Document", "lost") is None and graph.get_node("Document", "kept") is not None


def test_no_sort_directory_skips_the_build(pair, monkeypatch, caplog):
    from opencrab.stores import local_graph_store

    graph, _docs = pair
    assert local_graph_store.sort_file_dir_writable()
    monkeypatch.setattr(local_graph_store.os, "access", lambda *_args, **_kwargs: False)
    assert not local_graph_store.sort_file_dir_writable()
    with caplog.at_level(logging.WARNING, logger="opencrab.stores.local_graph_store"):
        for i in range(2):
            graph.upsert_node("Document", f"n{i}", {"pack_id": "p"})
    assert [r.getMessage() for r in caplog.records] == [
        "edge pack index not built (no writable temporary directory); pack edge reads scan the table"]
    assert not _has_index(graph._conn) and graph.get_node("Document", "n1") is not None


def test_full_database_never_reports_a_lost_write(pair):
    """디스크가 차면 SQLite가 트랜잭션 전체를 되돌릴 수 있다. 성공을 보고한 쓰기는 남아 있어야 한다."""
    graph, _docs = pair
    conn = graph._conn
    _seed(conn, background=3000)
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute(f"PRAGMA max_page_count={pages}")
    try:
        graph.upsert_node("Document", "full", {"pack_id": "p"})
        reported = True
    except (sqlite3.Error, RuntimeError):
        reported = False
    assert not conn.in_transaction
    assert not _has_index(conn)
    assert (conn.execute("SELECT 1 FROM graph_nodes WHERE node_id='full'").fetchone() is not None) == reported


@pytest.mark.parametrize("shared_object", [False, True])
def test_concurrent_first_mutations_build_one_index(tmp_path, shared_object):
    path = str(tmp_path / "graph.db")
    stores = [LocalGraphStore(path)] * 4 if shared_object else [LocalGraphStore(path) for _ in range(4)]
    _seed(stores[0]._conn, background=500)
    barrier, errors = threading.Barrier(len(stores)), []

    def work(number: int, store: LocalGraphStore) -> None:
        try:
            barrier.wait(timeout=30)
            store.upsert_node("Document", f"t{number}", {"pack_id": "p"})
        except Exception as exc:  # noqa: BLE001 -- 시험 스레드의 실패를 본문에서 판정한다
            errors.append(exc)

    threads = [threading.Thread(target=work, args=item) for item in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    try:
        assert errors == []
        conn = stores[0]._conn
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name=?", (NAME,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM graph_nodes WHERE node_id LIKE 't_'").fetchone()[0] == len(stores)
    finally:
        for store in stores:
            store.close()


# ---------------------------------------------------------------------------
# 게시된 단일 SQLite
# ---------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    return built


def _drop_in_single(built) -> None:
    conn = sqlite3.connect(built.root / "single.db")
    try:
        # 병합 도구는 원본의 색인을 옮긴다.
        assert _has_index(conn)
        conn.execute(DROP)
        conn.commit()
    finally:
        conn.close()


def test_single_file_open_without_index_takes_no_lock_and_first_write_builds(root):
    _drop_in_single(root)
    settings = _single_settings(root.root)
    with _Holder(str(root.root)) as holder:
        stores = _make_four(settings)
        assert holder.alive()
    try:
        graph, docs, vec, sql = stores
        shared = graph.shared_file
        assert graph.schema_state == "target"
        assert not _has_index(graph._conn)
        incarnation = shared.pack_incarnation(root.pack_id)
        with shared.unit_of_work():
            shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
            shared.validate_pack_writes({root.pack_id: incarnation})
            graph.upsert_node("Entity", "e822-a", {"pack_id": root.pack_id, "name": "a"})
            assert graph.upsert_edge("Entity", "e822-a", "rel", "Entity", "n1", {"pack_id": root.pack_id})
        assert _has_index(graph._conn)
        with shared.unit_of_work():
            shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
    finally:
        _close_all(stores)


@pytest.mark.parametrize("atomic", [False, True])
def test_single_file_delete_scope_is_equal_and_searches_the_index(root, atomic):
    conn = sqlite3.connect(root.root / "single.db")
    try:
        _raw_edge(conn, "n1", "n1", json.dumps({"pack_id": root.pack_id}), relation="self")
        _raw_edge(conn, "x", "y", json.dumps({"pack_id": root.pack_id}), relation="outside")
        for i in range(200):
            _raw_edge(conn, "x", "y", '{"pack_id": "bg"}', relation=f"bg{i}")
        conn.commit()
    finally:
        conn.close()
    stores = _make_four(_single_settings(root.root))
    try:
        graph, docs, vec, _sql = stores
        conn = graph._conn

        def scope() -> tuple[dict, list[str]]:
            seen: list[str] = []
            conn.set_trace_callback(seen.append)
            try:
                result = pack_load._single_file_delete_scope(conn, root.pack_id, graph, docs, vec, atomic=atomic)
            finally:
                conn.set_trace_callback(None)
            return ({key: sorted(rows) for key, rows in result.items()},
                    [sql for sql in seen if re.search(r"FROM (main\.)?graph_edges WHERE", sql) and "json_extract" in sql])

        with_index, statements = scope()
        assert len(statements) == (1 if atomic else 0), statements
        for sql in statements:
            assert f"USING INDEX {NAME}" in _plan(conn, sql)
        conn.execute(DROP)
        without, _ = scope()
        assert with_index == without
        assert (("x", "outside", "y") in without["edges"]) == atomic
    finally:
        _close_all(stores)


def test_build_invalidates_each_fts_certificate_once(tmp_path, monkeypatch):
    """색인 생성은 schema_version을 바꾼다. 인증(#918)은 다음 FTS 쓰기에서 한 번만 다시 만들어지고 정확하다."""
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores import _node_bm25_sqlite as nbm
    from opencrab.stores import _source_fts_sqlite as sfts
    from opencrab.stores._single_file import SharedSqliteFile
    from tests.test_fts_rowid_guard import _assert_certificates_hold, _unit, _warm, _write_all

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    graph = LocalGraphStore(shared.db_path, shared=shared)
    conn = shared.connection()
    conn.execute("CREATE TABLE packs (pack_id TEXT PRIMARY KEY, incarnation TEXT NOT NULL)")
    conn.execute("CREATE TABLE pack_delete_operations (operation_id TEXT, pack_id TEXT, incarnation TEXT, state TEXT)")
    conn.execute("INSERT INTO packs VALUES ('p', 'first')")
    conn.commit()
    scans: list[str] = []
    original = guard.scan_rowids

    def scan(conn, vocab, docsize, content=None):
        scans.append(docsize)
        return original(conn, vocab, docsize, content)

    try:
        _warm(docs, shared)
        assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]
        assert not _has_index(conn)
        monkeypatch.setattr(guard, "scan_rowids", scan)
        with pytest.raises(ValueError, match="caller failure"):
            with _unit(shared):
                # 둘째 변경은 같은 단위가 만든 미커밋 색인을 본다. 그래도 되돌린 뒤에는 다시 만들어야 한다.
                graph.upsert_node("Document", "lost", {"pack_id": "p"})
                graph.upsert_node("Document", "lost2", {"pack_id": "p"})
                assert _has_index(conn)
                raise ValueError("caller failure")
        _write_all(docs, shared, "rolled-back-build")
        assert not _has_index(conn) and scans == []
        with _unit(shared):
            graph.upsert_node("Document", "built", {"pack_id": "p"})
            docs.upsert_source("same-unit", "same unit", {"pack_id": "p"})
        assert _has_index(conn)
        assert scans == [f"main.{sfts.FTS}_docsize"]
        _write_all(docs, shared, "after-build")
        _write_all(docs, shared, "later")
        assert sorted(scans) == sorted([f"main.{sfts.FTS}_docsize", f"main.{nbm.FTS}_docsize"])
        monkeypatch.setattr(guard, "scan_rowids", original)
        assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]
    finally:
        graph.close()
        docs.close()


@pytest.mark.parametrize("write_after", [False, True])
def test_unit_that_swallows_a_lost_transaction_does_not_report_a_commit(tmp_path, monkeypatch, write_after):
    """SQLite가 단위 전체를 되돌렸는데 호출자가 예외를 삼키면, 앞선 쓰기가 사라진 채 커밋을 보고하면 안 된다."""
    from opencrab.stores._single_file import RollbackOnlyError, SharedSqliteFile

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    graph = LocalGraphStore(shared.db_path, shared=shared)
    conn = shared.connection()
    try:
        with pytest.raises(RollbackOnlyError):
            with shared.unit_of_work():
                docs.upsert_node_doc("resource", "Document", "before", {"pack_id": "p"})
                _interrupt_build(conn)
                with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                    graph.upsert_node("Document", "n", {"pack_id": "p"})
                if write_after:
                    docs.upsert_node_doc("resource", "Document", "after", {"pack_id": "p"})
        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM doc_nodes").fetchone()[0] == 0
        with shared.unit_of_work():
            graph.upsert_node("Document", "n", {"pack_id": "p"})
        assert graph.get_node("Document", "n") is not None
    finally:
        graph.close()
        docs.close()


def test_swallowed_refusal_after_a_raw_loss_still_fails_the_unit(tmp_path, monkeypatch):
    """저장점 밖의 문장이 트랜잭션을 잃어도, 뒤따른 쓰기의 거부를 삼킨 단위는 커밋을 보고하지 않는다."""
    from opencrab.stores._single_file import RollbackOnlyError, SharedSqliteFile

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    try:
        with pytest.raises(RollbackOnlyError, match="is rollback-only"):
            with shared.unit_of_work() as conn:
                docs.upsert_node_doc("resource", "Document", "before", {"pack_id": "p"})
                conn.execute("ROLLBACK")
                with pytest.raises(RollbackOnlyError, match="lost its transaction"):
                    docs.upsert_node_doc("resource", "Document", "after", {"pack_id": "p"})
        assert shared.connection().execute("SELECT count(*) FROM doc_nodes").fetchone()[0] == 0
    finally:
        docs.close()


def _doc_ids(shared) -> set[str]:
    """다른 연결이 보는 문서 노드. 커밋된 행만 나온다."""
    with contextlib.closing(sqlite3.connect(shared.db_path)) as other:
        return {row[0] for row in other.execute("SELECT node_id FROM doc_nodes")}


def _lose_transaction(conn) -> None:
    """저장점 밖의 문장 하나가 중단되어 트랜잭션 전체가 되돌아가고, 호출자가 그 예외를 삼킨다."""
    _interrupt_build(conn)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        conn.execute("CREATE INDEX t822_raw ON doc_nodes(node_type)")
    assert not conn.in_transaction


@pytest.mark.parametrize("nested", [False, True])
def test_unit_that_ends_right_after_a_raw_loss_does_not_report_a_commit(tmp_path, monkeypatch, nested):
    """트랜잭션을 잃은 뒤 쓰기가 더 없어도 단위는 실패하고 커밋 후 콜백을 실행하지 않는다."""
    from opencrab.stores._single_file import RollbackOnlyError, SharedSqliteFile

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    calls: list[str] = []
    outcome: dict = {}
    try:
        with pytest.raises(RollbackOnlyError, match="lost its transaction"):
            with shared.unit_of_work(outcome=outcome) as conn:
                docs.upsert_node_doc("resource", "Document", "before", {"pack_id": "p"})
                shared.after_commit(lambda: calls.append("outer"))
                if nested:
                    with shared.unit_of_work():
                        docs.upsert_node_doc("resource", "Document", "inner", {"pack_id": "p"})
                        shared.after_commit(lambda: calls.append("inner"))
                        _lose_transaction(conn)
                else:
                    _lose_transaction(conn)
        assert calls == [] and _doc_ids(shared) == set()
        assert outcome == {"rollback_only": True, "state": "rolled_back"}
        # 앞 단위의 표시와 콜백이 다음 단위로 넘어가지 않는다.
        with shared.unit_of_work():
            docs.upsert_node_doc("resource", "Document", "next", {"pack_id": "p"})
            shared.after_commit(lambda: calls.append("next"))
        assert calls == ["next"] and _doc_ids(shared) == {"next"}
    finally:
        docs.close()


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize("ending", ["release", "recovery"])
def test_unit_that_swallows_a_lost_savepoint_does_not_report_a_commit(tmp_path, monkeypatch, ending, reopened):
    """저장점을 닫거나 되돌리지 못한 예외를 삼켜도 단위는 실패한다. 뒤 문장이 새 트랜잭션을 열었을 때도 같다."""
    from opencrab.stores._single_file import RollbackOnlyError, SharedSqliteFile

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    calls: list[str] = []
    try:
        with pytest.raises(RollbackOnlyError):
            with shared.unit_of_work() as conn:
                docs.upsert_node_doc("resource", "Document", "before", {"pack_id": "p"})
                shared.after_commit(lambda: calls.append("outer"))
                with pytest.raises((sqlite3.OperationalError, ValueError), match="no such savepoint|caller failure"):
                    with shared.joined_tx() as joined:
                        _lose_transaction(joined)
                        if reopened:
                            joined.execute("INSERT INTO doc_nodes (space, node_type, node_id, properties, updated_at) "
                                           "VALUES ('resource', 'Document', 'after', '{}', '')")
                        if ending == "recovery":
                            raise ValueError("caller failure")
                assert conn.in_transaction == reopened
        assert calls == [] and not conn.in_transaction and _doc_ids(shared) == set()
    finally:
        docs.close()


def test_normal_and_nested_units_commit_when_only_a_savepoint_fails(tmp_path, monkeypatch):
    """저장점만 되돌린 실패(색인 생성, 제약 위반)와 중첩 단위는 전처럼 커밋한다."""
    from opencrab.stores._single_file import SharedSqliteFile

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    graph = LocalGraphStore(shared.db_path, shared=shared)
    conn = shared.connection()
    calls: list[str] = []
    outcome: dict = {}
    try:
        _raw_edge(conn, "x", "y", "{broken", relation="corrupt")
        conn.commit()
        with shared.unit_of_work(outcome=outcome):
            docs.upsert_node_doc("resource", "Document", "outer", {"pack_id": "p"})
            shared.after_commit(lambda: calls.append("outer"))
            with shared.unit_of_work():
                shared.after_commit(lambda: calls.append("inner"))
                graph.upsert_node("Document", "inner", {"pack_id": "p"})
                with pytest.raises(sqlite3.IntegrityError):
                    with shared.joined_tx() as joined:
                        joined.execute("INSERT INTO graph_nodes (node_type, node_id, properties) "
                                       "SELECT node_type, node_id, properties FROM graph_nodes")
                docs.upsert_node_doc("resource", "Document", "inner", {"pack_id": "p"})
            graph.upsert_node("Document", "last", {"pack_id": "p"})
        assert not _has_index(conn)
        assert {row[0] for row in conn.execute("SELECT node_id FROM graph_nodes")} == {"inner", "last"}
        assert _doc_ids(shared) == {"outer", "inner"}
        assert calls == ["outer", "inner"] and outcome == {"state": "committed"}
    finally:
        graph.close()
        docs.close()


@pytest.mark.parametrize("kind", ["node", "same_node", "edge", "source", "loader"])
def test_product_writer_reports_a_lost_build_and_a_resend_is_stored(tmp_path, monkeypatch, kind):
    """색인 생성이 트랜잭션을 되돌린 쓰기는 성공으로 보이지 않고 아무 행도 남기지 않는다. 다시 보내면 저장된다."""
    from opencrab.auth import Principal, principal_scope
    from opencrab.ontology.builder import OntologyBuilder, store_write_succeeded
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source
    from tests.test_load_chunks_single_file import PACK, _Env, _node_loader

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    env = _Env("single", tmp_path)
    graph = LocalGraphStore(str(env.doc_path), shared=env.sql.shared_file)
    builder = OntologyBuilder(graph, env.docs, env.sql, env.vec)
    hybrid = HybridQuery(env.vec, graph, doc_store=env.docs)
    conn = env.sql.shared_file.connection()

    def node(ident):
        return builder.add_node("resource", "Document", ident, {"title": ident}, pack_id=PACK)

    def write():
        if kind == "node":
            return node("n1")["stores"]
        if kind == "same_node":
            return node("a")["stores"]
        if kind == "edge":
            return builder.add_edge("resource", "a", "cites", "resource", "b", pack_id=PACK)["stores"]
        if kind == "source":
            return write_source(env.sql, hybrid, env.docs, env.vec, graph=graph, text="text", source_id="s1",
                                metadata={}, pack_id=PACK)["stores"]
        return _node_loader(env, graph, builder)

    def rows():
        tables = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", "vectors_kure", "ontology_nodes",
                  "ontology_edges", "audit_log")
        return {table: conn.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0] for table in tables}

    try:
        with principal_scope(Principal(user_id=env.user_id, is_local=True, disabled=False)):
            for ident in ("a", "b"):
                assert node(ident)["stores"]["graph"] == "ok"
            conn.execute(DROP)
            conn.commit()
            before = rows()
            _interrupt_build(conn)
            lost = write()
            assert graph._edge_pack_index_failed and not _has_index(conn)
            if kind == "loader":
                assert lost.ingest_err == 1
            else:
                assert not any(store_write_succeeded(lost, key) for key in lost), lost
            # 적재기는 행을 저장하지 못해도 시작과 끝을 한 줄씩 남긴다(#1197).
            kept = {**before, "audit_log": before["audit_log"] + (2 if kind == "loader" else 0)}
            assert rows() == kept and not conn.in_transaction
            sent = write()
            if kind == "loader":
                assert sent.ingest_err == 0
            else:
                assert store_write_succeeded(sent, "graph"), sent
            after = rows()
        # audit_log는 성공한 쓰기마다 늘고, 같은 노드의 재전송은 새 행을 만들지 않는다.
        assert after["audit_log"] > kept["audit_log"]
        grown = {"node": "graph_nodes", "edge": "graph_edges", "source": "doc_sources", "loader": "graph_nodes"}
        if kind in grown:
            assert after[grown[kind]] == before[grown[kind]] + 1
    finally:
        hybrid.shutdown_bm25()
        graph.close()
        env.close()


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


@needs_pg
def test_pg_mutation_does_not_build_the_index():
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_graph_store import PGGraphStore

    engine = create_engine(PG_URL)
    schema = f"t822_{uuid.uuid4().hex[:12]}"
    try:
        store = PGGraphStore(engine, schema=schema)
        store.upsert_node("Document", "n", {"pack_id": "p"}, "resource")
        with engine.begin() as conn:
            names = [row[0] for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname=:s"), {"s": schema})]
        assert "idx_edges_from" in names and NAME not in names
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
