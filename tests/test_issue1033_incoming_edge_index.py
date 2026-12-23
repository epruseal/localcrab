"""#1033: 들어오는 엣지 키를 선택 색인 ``idx_edges_in``만으로 읽는다.

색인은 접근 경로만 바꾼다. 실행 계획은 제품이 실제로 실행한 문장을 잡아 확인하고, 색인이 있을 때와 없을 때의
답을 같은 자료에서 비교한다. 있는 저장소의 색인은 운영자의 명령만 만들고 지운다.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from opencrab.stores._sql_dialect import POSTGRES, SQLITE
from opencrab.stores._sql_graph_base import EDGE_IN_INDEX, EDGE_PACK_INDEX, GRAPH_STORE_SCHEMA
from opencrab.stores.local_graph_store import GraphSchemaMigrationRequired, LocalGraphStore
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
from tests.test_issue822_edge_pack_index import (
    PG_URL,
    _guarded_single_write,
    _write_two_nodes_and_an_edge,
)
from tests.test_issue822_edge_pack_index import pg as pg  # noqa: PLC0414  (고정물이다)
from tests.test_issue822_edge_pack_index_build import (
    _ordered_reads,
    _pack_edge_statements,
    _plan,
    _raw_edge,
    _seed,
    _seed_hub,
)
from tests.test_issue822_edge_pack_index_build import pair as pair  # noqa: PLC0414  (고정물이다)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

NAME = EDGE_IN_INDEX.name
CREATE = SQLITE.render_index(EDGE_IN_INDEX)
DROP = f"DROP INDEX IF EXISTS {NAME}"
PACK_CREATE = SQLITE.render_index(EDGE_PACK_INDEX)
PG_CREATE = POSTGRES.render_index(EDGE_IN_INDEX, schema_name="{s}").replace('"{s}"', "{s}")
PG_PACK_CREATE = POSTGRES.render_index(EDGE_PACK_INDEX, schema_name="{s}").replace('"{s}"', "{s}")
COVERED = f"SEARCH graph_edges USING COVERING INDEX {NAME} (to_id=?)"
needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


def _has_index(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (NAME,)).fetchone() is not None


def _file_has_index(path) -> bool:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return _has_index(conn)


def _in_file(path, *statements: str) -> None:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for sql in statements:
            conn.execute(sql)
        conn.commit()


@contextlib.contextmanager
def _traced(conn):
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        conn.set_trace_callback(None)


# ---------------------------------------------------------------------------
# 접근 경로와 읽는 양
# ---------------------------------------------------------------------------


def _key_reads(graph, direction: str) -> list[str]:
    with _traced(graph._conn) as seen:
        assert graph.find_neighbors("p0", direction=direction, limit=3)
    return [sql for sql in seen if sql.startswith("SELECT to_id, relation, from_id FROM graph_edges")]


@pytest.mark.parametrize("analyzed", [False, True])
def test_incoming_keys_are_read_from_the_index_alone(pair, analyzed):
    graph, _docs = pair
    conn = graph._conn
    _seed(conn, background=600)
    _seed_hub(conn)
    if analyzed:
        conn.execute("ANALYZE main")
    for direction in ("in", "both"):
        statement, = _key_reads(graph, direction)
        assert COVERED in _plan(conn, statement)
    conn.execute(DROP)
    # 대조군: 색인이 없으면 같은 문장이 엣지마다 표의 행을 읽는다. 통계가 있으면 이 자료의 허브가 커서 기본 키
    # 색인을 모두 읽는다. 파이썬은 준비한 EXPLAIN 문장을 다시 쓰고 SQLite는 DROP 뒤에도 그 문장의 옛 계획을
    # 내므로 새 연결에서 본다.
    with contextlib.closing(sqlite3.connect(graph._db_path)) as fresh:
        plan = _plan(fresh, statement)
    assert COVERED not in plan
    assert analyzed or "SEARCH graph_edges USING INDEX idx_edges_to (to_id=?)" in plan


def _bytes_read() -> int:
    return int(next(line for line in Path("/proc/self/io").read_text().splitlines() if line.startswith("rchar")).split()[1])


@pytest.mark.skipif(not os.path.exists("/proc/self/io"), reason="읽은 양을 /proc/self/io로 잰다")
def test_pages_read_do_not_follow_the_number_of_incoming_edges(tmp_path):
    path = str(tmp_path / "graph.db")
    graph = LocalGraphStore(path)
    # 행 하나가 페이지의 반을 넘으므로, 표의 행을 읽으면 엣지 하나에 한 페이지가 든다.
    wide = json.dumps({"pack_id": "p", "text": "x" * 2500})
    hubs = {"small": 100, "large": 1500}
    for hub, count in hubs.items():
        for i in range(count):
            _raw_edge(graph._conn, f"{hub}-{i:05}", hub, wide)
    graph._conn.commit()
    graph.close()

    def pages(hub: str) -> int:
        store = LocalGraphStore(path)
        try:
            store.count_nodes("nothing")
            before = _bytes_read()
            groups = store._edge_groups([hub], "in", set())
            took = (_bytes_read() - before) // 4096
            assert len(groups[0][0][0].unread) == hubs[hub]
            return took
        finally:
            store.close()

    more = hubs["large"] - hubs["small"]
    assert pages("large") - pages("small") < more / 10
    _in_file(path, DROP)
    # 대조군: 색인이 없으면 같은 계측이 엣지 수만큼의 증가를 본다.
    assert pages("large") - pages("small") > more / 2


# ---------------------------------------------------------------------------
# 답은 그대로다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pack_index", [False, True])
@pytest.mark.parametrize("analyzed", ["never", "other_table", "before_build", "after_build", "new_index_only"])
def test_answers_and_order_are_equal_and_no_read_starts_to_scan(pair, analyzed, pack_index):
    """정렬이 없고 상한만 있는 조회도 순서까지 같아야 한다. 새로 표를 훑게 된 문장이 없어야 한다.

    ``other_table``은 다른 표에만 통계가 있는 DB다. 명령은 엣지 표의 통계가 없으면 새 색인의 통계도 만들지
    않는다. ``new_index_only``는 명령이 만들지 않는 상태이고, 손으로 새 색인만 분석한 경우다.
    """
    graph, docs = pair
    conn = graph._conn
    conn.execute(DROP)
    if pack_index:
        conn.execute(PACK_CREATE)
    _seed(conn, background=600)
    relations = _seed_hub(conn)
    if analyzed == "other_table":
        conn.execute("CREATE TABLE unrelated (x PRIMARY KEY)")
        conn.execute("INSERT INTO unrelated VALUES (1)")
        conn.execute("ANALYZE main.unrelated")
        conn.commit()
    elif analyzed in ("before_build", "after_build"):
        conn.execute("ANALYZE main")
    with _traced(conn) as seen:
        without = _ordered_reads(graph, docs, relations)
    pack_reads = set(_pack_edge_statements(graph, docs, "p"))
    statements = sorted(pack_reads | {
        sql for sql in seen if "graph_edges" in sql and sql.lstrip().upper().startswith("SELECT")})
    plans = {sql: _plan(conn, sql) for sql in statements}
    assert graph.set_incoming_edge_index(True)
    if analyzed == "after_build":
        conn.execute("ANALYZE main")
    elif analyzed == "new_index_only":
        conn.execute(f"ANALYZE main.{NAME}")
    elif analyzed == "other_table":
        assert [row[0] for row in conn.execute("SELECT DISTINCT tbl FROM sqlite_stat1")] == ["unrelated"]
    changed = {sql: _plan(conn, sql) for sql in statements if _plan(conn, sql) != plans[sql]}
    assert all(NAME in plan for plan in changed.values())
    # 들어오는 엣지의 키는 새 색인으로 읽고, 나가는 엣지의 키와 팩 하나의 엣지는 읽던 대로 읽는다.
    incoming = [sql for sql in statements if sql.startswith("SELECT to_id, relation, from_id FROM graph_edges")]
    outgoing = [sql for sql in statements if sql.startswith("SELECT from_id, relation, to_id FROM graph_edges")]
    # 새 색인만 분석하면 SQLite는 통계가 없는 옛 색인을 더 좁다고 보고 계속 고른다. 답은 같다.
    assert incoming and (analyzed == "new_index_only" or all(COVERED in changed.get(sql, "") for sql in incoming))
    assert outgoing and not {*outgoing, *pack_reads} & set(changed)
    # 표나 색인을 처음부터 끝까지 읽는 문장은 전에도 그랬던 것뿐이다.
    assert not [sql for sql, plan in changed.items() if "SCAN" in plan.replace("SCAN json_each", "")
                and "SCAN" not in plans[sql].replace("SCAN json_each", "")]
    assert _ordered_reads(graph, docs, relations) == without
    conn.execute(DROP)
    assert _ordered_reads(graph, docs, relations) == without


def test_the_product_reads_the_new_index_after_old_statistics(pair):
    """통계를 낸 뒤 한 노드로 엣지가 몰린 저장소. 옛 통계가 남으면 SQLite가 ``idx_edges_to``를 고른다."""
    graph, docs = pair
    conn = graph._conn
    conn.execute(DROP)
    for i in range(500):
        _raw_edge(conn, f"s{i}", f"t{i}", "{}")
    conn.execute("ANALYZE main")
    _seed(conn, background=600)
    relations = _seed_hub(conn)
    for i in range(3000):
        _raw_edge(conn, f"late{i}", "p0", "{}")
    conn.commit()
    kept = ("neighbors", "relations", "relations_scoped")
    without = {key: rows for key, rows in _ordered_reads(graph, docs, relations).items() if key[0] in kept}
    assert graph.set_incoming_edge_index(True)
    for direction in ("in", "both"):
        statement, = _key_reads(graph, direction)
        assert COVERED in _plan(conn, statement)
    # 정렬이 없는 내보내기의 순서는 계약이 아니며 통계를 따른다. 순서를 약속한 조회만 견준다.
    assert {key: rows for key, rows in _ordered_reads(graph, docs, relations).items() if key[0] in kept} == without
    # 대조군: 새 색인만 분석하면 옛 통계와 어긋나 옛 색인을 고른다.
    conn.execute(DROP)
    conn.execute("DELETE FROM sqlite_stat1")
    conn.executemany("INSERT INTO sqlite_stat1 VALUES ('graph_edges', ?, ?)", [
        ("idx_edges_to", "500 1"), ("idx_edges_from", "500 1"), ("sqlite_autoindex_graph_edges_1", "500 1 1 1")])
    conn.execute(CREATE)
    conn.execute(f"ANALYZE main.{NAME}")
    conn.commit()
    with contextlib.closing(sqlite3.connect(graph._db_path)) as fresh:
        assert COVERED not in _plan(fresh, statement)


@pytest.mark.parametrize("statistics", ["none", "other_table", "edges"])
def test_the_new_index_stays_in_use_while_edges_grow(pair, statistics):
    """색인을 만든 뒤 다시 분석하지 않고 엣지가 늘어난 저장소다. 자료의 모양이 처음과 크게 달라진다."""
    graph, _docs = pair
    conn = graph._conn
    conn.execute(DROP)
    _seed(conn)
    _seed_hub(conn)
    if statistics != "none":
        conn.execute("ANALYZE main.graph_edges" if statistics == "edges" else "ANALYZE main.graph_nodes")
        conn.commit()
    assert graph.set_incoming_edge_index(True)
    tables = {"none": set(), "other_table": {"graph_nodes"}, "edges": {"graph_edges"}}[statistics]
    if tables:
        assert {row[0] for row in conn.execute("SELECT tbl FROM sqlite_stat1")} == tables
    else:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone() is None
    # 처음에는 목적지마다 하나씩, 이어서 한 노드로 몰린다.
    for number, target in enumerate((None, "p0")):
        for i in range(3000):
            _raw_edge(conn, f"g{number}-{i}", target or f"t{i}", "{}")
        conn.commit()
        with contextlib.closing(sqlite3.connect(graph._db_path)) as fresh:
            for direction in ("in", "both"):
                statement, = _key_reads(graph, direction)
                assert COVERED in _plan(fresh, statement)


def test_incoming_relation_lookup_stops_at_the_limit(pair):
    graph, _docs = pair
    _seed(graph._conn, background=300)
    for find in (lambda: graph.find_by_relations("bg1", ["bg0"], direction="in", limit=2),
                 lambda: graph.find_by_relations_scoped("bg1", ["bg0"], ["bg"], direction="in", limit=2)):
        with _traced(graph._conn) as seen:
            assert find()
        statement = next(sql for sql in seen if " AS branch" in sql)
        assert f"SEARCH e USING INDEX {NAME} (to_id=? AND relation=?)" in _plan(graph._conn, statement)


def test_deleting_a_node_reads_and_removes_the_same_edges(tmp_path):
    left = {}
    for indexed in (True, False):
        graph = LocalGraphStore(str(tmp_path / f"{indexed}.db"))
        try:
            _seed(graph._conn)
            _seed_hub(graph._conn)
            if not indexed:
                graph._conn.execute(DROP)
            with _traced(graph._conn) as seen:
                assert graph.delete_node("Document", "p1")
            touched = [sql for sql in seen if "graph_edges WHERE from_id=" in sql and " OR to_id=" in sql]
            assert [sql.split()[0] for sql in touched] == ["SELECT", "DELETE"]
            assert all("SCAN" not in _plan(graph._conn, sql) for sql in touched)
            left[indexed] = graph._conn.execute(
                "SELECT from_id, relation, to_id, properties FROM graph_edges ORDER BY 1, 2, 3").fetchall()
        finally:
            graph.close()
    assert left[True] == left[False] and left[True]


# ---------------------------------------------------------------------------
# 스키마 판정
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("statements,expected", [
    ((), "target"),
    ((DROP,), "target"),
    ((PACK_CREATE,), "target"),
    ((DROP, PACK_CREATE), "target"),
    ((DROP, f"CREATE INDEX {NAME} ON graph_edges(to_id, from_id, relation)"), "partial"),
    ((DROP, f"CREATE INDEX {NAME} ON graph_edges(to_id, relation)"), "partial"),
    ((DROP, f"CREATE INDEX {NAME} ON graph_edges(to_id)"), "partial"),
    ((DROP, f"CREATE UNIQUE INDEX {NAME} ON graph_edges(to_id, relation, from_id)"), "partial"),
    ((DROP, f"CREATE INDEX {NAME} ON graph_edges(to_id, relation, from_id) WHERE relation='r'"), "partial"),
    ((DROP, "CREATE INDEX another_name ON graph_edges(to_id, relation, from_id)"), "partial"),
    # 선택 색인은 필수 색인의 자리를 채우지 못한다.
    (("DROP INDEX idx_edges_to",), "partial"),
])
def test_sqlite_schema_classification(tmp_path, statements, expected):
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        for sql in statements:
            graph._conn.execute(sql)
        assert graph._classify_schema(graph._conn) == expected
    finally:
        graph.close()


def test_index_stays_out_of_the_issue80_fingerprint_schema():
    assert NAME not in [index.name for index in GRAPH_STORE_SCHEMA.indexes]


def test_a_new_store_has_the_index_and_an_old_one_does_not_get_it_by_itself(tmp_path):
    path = str(tmp_path / "graph.db")
    LocalGraphStore(path).close()
    assert _file_has_index(path)
    _in_file(path, DROP)
    store = LocalGraphStore(path)
    try:
        assert store.schema_state == "target"
        _write_two_nodes_and_an_edge(store)
        assert len(store.find_neighbors("b", direction="in")) == 1
        assert not _has_index(store._conn)
    finally:
        store.close()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    return built


@pytest.mark.parametrize("statements", [(), (DROP,), (f"DROP INDEX IF EXISTS {EDGE_PACK_INDEX.name}",),
                                        (DROP, f"DROP INDEX IF EXISTS {EDGE_PACK_INDEX.name}")])
def test_single_file_is_written_with_each_set_of_optional_indexes(root, statements):
    _in_file(root.root / "single.db", *statements)
    stores = _make_four(_single_settings(root.root))
    try:
        assert stores[0].schema_state == "target"
        _guarded_single_write(stores, root.pack_id)
        assert _has_index(stores[0]._conn) == (DROP not in statements)
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# 명령
# ---------------------------------------------------------------------------


@pytest.fixture(params=["five", "single"])
def store_file(request, tmp_path, monkeypatch):
    """색인이 없는 옛 저장소의 DB 파일. 명령은 환경 변수로 이 저장소를 찾는다."""
    from opencrab.config import get_settings

    if request.param == "single":
        path = request.getfixturevalue("root").root / "single.db"
    else:
        monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.delenv("STORAGE_MODE", raising=False)
        monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
        path = tmp_path / "data" / "graph.db"
        graph = LocalGraphStore(str(path))
        _seed(graph._conn)
        graph.close()
    get_settings.cache_clear()
    _in_file(path, DROP)
    yield path
    get_settings.cache_clear()


def _run(*args: str, code: int = 0) -> dict:
    from opencrab.cli import main

    result = CliRunner().invoke(main, ["packs", "incoming-edge-index", *args])
    assert result.exit_code == code, result.output
    return json.loads(result.output.strip().splitlines()[-1])


def test_plan_reports_and_changes_nothing(store_file):
    before = store_file.read_bytes()
    with _Holder(str(store_file.parent)) as holder:
        plan = _run()
        dropping = _run("--drop")
        assert holder.alive()
    assert plan == dropping and (plan["mode"], plan["index"], plan["present"]) == ("plan", NAME, False)
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert plan["edges"] == conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0]
    assert store_file.read_bytes() == before


def test_apply_builds_and_drops_and_a_repeat_does_nothing(store_file):
    steps = []
    for args in ((), (), ("--drop",), ("--drop",)):
        out = _run(*args, "--apply")
        assert _file_has_index(store_file) == out["present"] == _run()["present"]
        steps.append((out["present"], out["changed"]))
    assert steps == [(True, True), (True, False), (False, True), (False, False)]
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_the_index_is_used_right_after_the_build_in_a_store_with_statistics(store_file):
    """다른 색인에만 통계가 있으면 SQLite가 새 색인을 고르지 않을 수 있다. 명령이 새 색인의 통계를 만든다."""
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        for i in range(1000):
            _raw_edge(conn, f"s{i}", "hub" if i % 5 == 0 else f"t{i}", "{}")
        conn.commit()
    query = "SELECT to_id, relation, from_id FROM graph_edges WHERE to_id = 'hub'"
    stats = "SELECT tbl, idx, stat FROM sqlite_stat1 WHERE tbl = 'graph_edges' ORDER BY 1, 2"
    has_stats = "SELECT count(*) FROM sqlite_master WHERE name = 'sqlite_stat1'"
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        if conn.execute(has_stats).fetchone() == (0,):
            # 통계가 없는 저장소에는 통계를 만들지 않는다.
            _run("--apply")
            _run("--drop", "--apply")
            assert conn.execute(has_stats).fetchone() == (0,)
        conn.execute("ANALYZE main")
        conn.commit()
        # 분석한 뒤에 한 노드로 몰린 엣지. 옛 통계는 이것을 모른다.
        for i in range(3000):
            _raw_edge(conn, f"later{i}", "hub", "{}")
        conn.execute(CREATE)
        # 대조군: 통계 없이 만든 색인은 쓰이지 않는다.
        assert "idx_edges_to" in _plan(conn, query)
        conn.execute(DROP)
        conn.commit()
    _run("--apply")
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert COVERED in _plan(conn, query)
        built = conn.execute(stats).fetchall()
        # 표의 통계가 모두 한 시점의 것이다.
        rows = conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0]
        assert {int(stat.split()[0]) for _tbl, index, stat in built if index != EDGE_PACK_INDEX.name} == {rows}
    _run("--drop", "--apply")
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert conn.execute(stats).fetchall() == [row for row in built if row[1] != NAME]


@pytest.mark.parametrize("present", [True, False])
@pytest.mark.parametrize("failure", ["interrupted", "after_ddl"])
def test_a_failure_leaves_the_earlier_state(store_file, monkeypatch, present, failure):
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores import local_graph_store as module

    if not present:
        _run("--apply")
    original = guard.kept_over_ddl

    @contextlib.contextmanager
    def failing(conn, indexes):
        with original(conn, indexes):
            if failure == "interrupted":
                conn.set_progress_handler(lambda: 1, 1)
            try:
                yield
            finally:
                conn.set_progress_handler(None, 0)
            assert _has_index(conn) == present
            raise OSError("late failure")

    monkeypatch.setattr(guard, "kept_over_ddl", failing)
    error = _run(*(() if present else ("--drop",)), "--apply", code=1)["error"]
    assert error == ("interrupted" if failure == "interrupted" else "late failure")
    assert _file_has_index(store_file) != present
    monkeypatch.setattr(guard, "kept_over_ddl", original)
    if present:
        # 정렬 파일을 둘 곳이 없으면 시작하지 않는다.
        monkeypatch.setattr(module, "_sort_file_dir_writable", lambda: False)
        assert "temporary directory" in _run("--apply", code=1)["error"]
        assert not _file_has_index(store_file)
        monkeypatch.undo()


def test_a_busy_write_lock_ends_the_command_without_a_change(store_file, monkeypatch):
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.2")
    with _Holder(str(store_file.parent)) as holder:
        assert _run("--apply", code=1)["error"]
        assert holder.alive()
    assert not _file_has_index(store_file)


def test_a_store_with_another_schema_is_refused(store_file):
    _in_file(store_file, "CREATE INDEX unknown ON graph_edges(relation)")
    assert _run(code=2)["error"] == _run("--apply", code=2)["error"] == "unsupported_layout"
    assert not _file_has_index(store_file)


@pytest.mark.parametrize("present", [True, False])
def test_a_schema_changed_after_the_open_is_refused(tmp_path, present):
    """명령의 앞 확인과 잠금 사이에 다른 프로세스가 스키마를 바꾼 경우다. 잠금 안에서 다시 판정한다."""
    path = str(tmp_path / "graph.db")
    graph = LocalGraphStore(path)
    try:
        _in_file(path, *([DROP] if present else []), "CREATE INDEX unknown ON graph_edges(relation)")
        with pytest.raises(GraphSchemaMigrationRequired):
            graph.set_incoming_edge_index(present)
        assert _file_has_index(path) != present
    finally:
        graph.close()


def test_an_index_of_another_table_with_the_same_name_is_left_alone(store_file):
    _in_file(store_file, "CREATE TABLE other (id INTEGER)", f"CREATE UNIQUE INDEX {NAME} ON other(id)")
    assert not _run()["present"]
    assert not _run("--drop", "--apply")["changed"]
    assert "another table" in _run("--apply", code=1)["error"]
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert conn.execute("SELECT tbl_name FROM sqlite_master WHERE name=?", (NAME,)).fetchall() == [("other",)]


@pytest.mark.parametrize("present", [True, False])
def test_the_store_refuses_a_name_that_another_table_took(tmp_path, present):
    """명령의 앞 확인을 지나지 않고 저장소를 직접 부른 경우다."""
    path = str(tmp_path / "graph.db")
    graph = LocalGraphStore(path)
    try:
        _in_file(path, DROP, "CREATE TABLE other (id INTEGER)", f"CREATE UNIQUE INDEX {NAME} ON other(id)")
        with pytest.raises(RuntimeError, match="another table"):
            graph.set_incoming_edge_index(present)
        assert _file_has_index(path)
    finally:
        graph.close()


def test_a_plain_table_named_like_an_fts_shadow_keeps_its_rows(tmp_path):
    """다섯 파일 배치의 ``graph.db``에는 FTS 색인이 없다. 이름만 같은 표는 인증이 아니다."""
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores._source_fts_sqlite import FTS

    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        graph._conn.execute(f"CREATE TABLE {FTS}_data (id INTEGER PRIMARY KEY, block BLOB)")
        graph._conn.execute(f"INSERT INTO {FTS}_data VALUES (?, 'kept')", (guard._MARK_ID,))
        graph._conn.commit()
        assert graph.set_incoming_edge_index(False) and graph.set_incoming_edge_index(True)
        assert graph._conn.execute(f"SELECT count(*) FROM {FTS}_data").fetchone()[0] == 1
    finally:
        graph.close()


def test_a_missing_store_is_not_created(tmp_path, monkeypatch):
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "empty"))
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    try:
        assert _run("--apply", code=1)["error"] == "store_not_found"
        assert not (tmp_path / "empty" / "graph.db").exists()
        monkeypatch.setenv("STORAGE_MODE", "pg")
        get_settings.cache_clear()
        assert _run("--apply", code=2)["error"] == "unsupported_backend"
    finally:
        get_settings.cache_clear()


def test_an_open_single_store_reads_and_writes_after_the_command(root):
    path = root.root / "single.db"
    _in_file(path, DROP)
    stores = _make_four(_single_settings(root.root))
    try:
        _guarded_single_write(stores, root.pack_id)
        before = stores[0].find_neighbors("e822-b", direction="in")
        for args in ((), ("--drop",)):
            # 서비스가 연 채로 운영자가 다른 프로세스에서 실행하는 모양이다.
            done = subprocess.run([sys.executable, "-m", "opencrab.cli", "packs", "incoming-edge-index", *args, "--apply"],
                                  capture_output=True, text=True, timeout=120)
            assert done.returncode == 0 and json.loads(done.stdout.strip().splitlines()[-1])["changed"], done.stderr
            assert stores[0].find_neighbors("e822-b", direction="in") == before and before
            shared = stores[0].shared_file
            incarnation = shared.pack_incarnation(root.pack_id)
            with shared.unit_of_work():
                shared.require_write_layout(node_indexes=True, docs=stores[1], graph=stores[0], vec=stores[2])
                shared.validate_pack_writes({root.pack_id: incarnation})
                assert stores[0].upsert_node("Entity", f"after{len(args)}", {"pack_id": root.pack_id, "name": "new"})
    finally:
        _close_all(stores)


@pytest.mark.parametrize("valid", [True, False])
def test_a_valid_certificate_goes_on_and_an_invalid_one_does_not_come_back(root, valid):
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores import _node_bm25_sqlite as nbm
    from opencrab.stores import _source_fts_sqlite as sfts
    from tests.test_fts_rowid_guard import _assert_certificates_hold

    path = root.root / "single.db"
    _in_file(path, DROP)
    both = [nbm.FTS, sfts.FTS]
    stores = _make_four(_single_settings(root.root))
    try:
        graph, docs, vec, _sql = stores
        shared = graph.shared_file
        incarnation = shared.pack_incarnation(root.pack_id)
        # 첫 쓰기는 엣지 팩 색인과 원문 변경 기록을 만들 수 있다. 둘째 쓰기의 인증이 남는다.
        for text in ("first", "second"):
            with shared.unit_of_work():
                shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
                shared.validate_pack_writes({root.pack_id: incarnation})
                graph.upsert_node("Entity", text, {"pack_id": root.pack_id, "name": text})
                docs.upsert_node_doc("space1", "Entity", "n1", {"pack_id": root.pack_id, "name": text})
                docs.upsert_source("src1", text, {"pack_id": root.pack_id})
        assert _assert_certificates_hold(shared.connection()) == both
    finally:
        _close_all(stores)
    if not valid:
        # 백업을 복원한 파일처럼 schema_version이 인증을 적은 때보다 작다. 되풀이하는 DDL이 그 값을 다시 지난다.
        with contextlib.closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _in_file(path, f"PRAGMA schema_version = {version - 3}")
    for args in ((), ("--drop",)) * 3:
        assert _run(*args, "--apply")["changed"]
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert [fts for fts in both if guard.load(conn, fts) is not None] == (both if valid else [])


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


@needs_pg
@pytest.mark.parametrize("statements,expected", [
    ((), "target"),
    ((PG_CREATE,), "target"),
    ((PG_CREATE, PG_PACK_CREATE), "target"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges (to_id, from_id, relation)",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges (to_id, relation, from_id DESC)",), "partial"),
    ((f"CREATE UNIQUE INDEX {NAME} ON {{s}}.graph_edges (to_id, relation, from_id)",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges (to_id, relation, from_id) WHERE relation='r'",), "partial"),
    (("CREATE INDEX another_name ON {s}.graph_edges (to_id, relation, from_id)",), "partial"),
    ((PG_CREATE, "DROP INDEX {s}.idx_edges_to"), "partial"),
])
def test_pg_schema_classification_and_answers(pg, statements, expected):
    from opencrab.stores.pg_graph_store import PGGraphStore

    engine, schema, q = pg
    first = PGGraphStore(engine, schema=schema)
    _write_two_nodes_and_an_edge(first)
    without = first.find_neighbors("b", direction="in"), first.find_by_relations("b", ["rel"], direction="in")
    assert all(without)
    names = "SELECT indexname FROM pg_indexes WHERE schemaname=:s AND indexname=:n"
    assert q(names, s=schema, n=NAME) == []
    for sql in statements:
        q(sql)
    store = PGGraphStore(engine, schema=schema)
    assert store._classify_schema() == expected
    if expected == "target":
        _write_two_nodes_and_an_edge(store)
        assert (store.find_neighbors("b", direction="in"),
                store.find_by_relations("b", ["rel"], direction="in")) == without
