"""#822: 스키마 판정이 엣지 팩 색인 ``idx_edges_pack``을 받아들인다.

색인이 있는 DB와 없는 DB를 모두 쓸 수 있고, 모르는 다섯째 색인은 거부하는지 본다. 색인을 만드는
동작은 ``test_issue822_edge_pack_index_build.py``가 본다.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import uuid

import pytest

from opencrab.pack import load as pack_load
from opencrab.stores._sql_dialect import POSTGRES, SQLITE
from opencrab.stores._sql_graph_base import EDGE_PACK_INDEX, GRAPH_STORE_SCHEMA
from opencrab.stores.local_graph_store import LocalGraphStore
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
# ``{s}``는 ``pg`` 고정물이 따옴표를 붙인 스키마 이름으로 바꾼다.
PG_CREATE = POSTGRES.render_index(EDGE_PACK_INDEX, schema_name="{s}").replace('"{s}"', "{s}")
PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
_EXPR = "json_extract(properties, '$.pack_id')"


def _has_index(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (NAME,)).fetchone() is not None


def _write_two_nodes_and_an_edge(store) -> None:
    store.upsert_node("Document", "a", {"pack_id": "p"}, "resource")
    store.upsert_node("Document", "b", {"pack_id": "p"}, "resource")
    store.upsert_edge("Document", "a", "rel", "Document", "b", {"pack_id": "p"})


def _guarded_single_write(stores, pack_id: str) -> None:
    """단일 SQLite의 쓰기 단위 검사를 거쳐 새 노드 둘과 엣지 하나를 쓰고, 커밋 뒤 읽는다."""
    graph, docs, vec, _sql = stores
    shared = graph.shared_file
    count_sql = pack_load.build_count_sql(SQLITE)["edges"]
    before = graph._fetch_one(count_sql, {"pack": pack_id})[0]
    incarnation = shared.pack_incarnation(pack_id)
    with shared.unit_of_work():
        shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
        shared.validate_pack_writes({pack_id: incarnation})
        for node_id in ("e822-a", "e822-b"):
            graph.upsert_node("Entity", node_id, {"pack_id": pack_id, "name": node_id})
        assert graph.upsert_edge("Entity", "e822-a", "rel", "Entity", "e822-b", {"pack_id": pack_id})
    assert graph.get_node("Entity", "e822-a")["name"] == "e822-a"
    assert graph._fetch_one(count_sql, {"pack": pack_id})[0] == before + 1


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("statements,expected", [
    ((), "target"),
    ((CREATE,), "target"),
    ((f"CREATE INDEX {NAME} ON graph_edges(json_extract(properties, '$.PACK_ID'))",), "partial"),
    ((f"CREATE INDEX {NAME} ON graph_edges(json_extract(properties, '$.pack _id'))",), "partial"),
    ((f"CREATE INDEX {NAME} ON graph_edges(json_extract(properties, '$.pack_id '))",), "partial"),
    ((f"CREATE INDEX {NAME} ON graph_edges(relation)",), "partial"),
    ((f"CREATE INDEX {NAME} ON graph_nodes({_EXPR})",), "partial"),
    ((f"CREATE UNIQUE INDEX {NAME} ON graph_edges({_EXPR})",), "partial"),
    ((f"CREATE INDEX {NAME} ON graph_edges({_EXPR}) WHERE relation='rel'",), "partial"),
    ((f"CREATE INDEX another_name ON graph_edges({_EXPR})",), "partial"),
    ((CREATE, "CREATE INDEX extra ON graph_edges(relation)"), "partial"),
    ((CREATE, "DROP INDEX idx_nodes_pack"), "partial"),
    ((CREATE, "DROP INDEX idx_edges_from"), "partial"),
    # 이름만 같은 색인이 빠진 필수 색인의 자리를 채우지 못한다.
    ((f"CREATE INDEX {NAME} ON graph_edges(from_id)", "DROP INDEX idx_edges_from"), "partial"),
])
def test_sqlite_schema_classification(tmp_path, statements, expected):
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        for sql in statements:
            graph._conn.execute(sql)
        assert graph._classify_schema(graph._conn) == expected
    finally:
        graph.close()


@pytest.mark.parametrize("indexed", [False, True])
def test_sqlite_reopened_store_writes_with_and_without_the_index(tmp_path, indexed):
    path = str(tmp_path / "graph.db")
    LocalGraphStore(path).close()
    if indexed:
        conn = sqlite3.connect(path)
        conn.execute(CREATE)
        conn.close()
    store = LocalGraphStore(path)
    try:
        assert store.schema_state == "target"
        assert _has_index(store._conn) == indexed
        _write_two_nodes_and_an_edge(store)
        assert store.count_exported_edges_scoped(["p"]) == 1
    finally:
        store.close()


def test_index_stays_out_of_the_issue80_fingerprint_schema():
    assert [idx.name for idx in GRAPH_STORE_SCHEMA.indexes] == [
        "idx_nodes_pack", "idx_nodes_space", "idx_edges_from", "idx_edges_to"]


@pytest.mark.parametrize("statement,accepted", [
    (CREATE, True),
    (f"CREATE INDEX another_name ON graph_edges({_EXPR})", False),
])
def test_single_file_write_layout(tmp_path, monkeypatch, statement, accepted):
    """게시된 단일 SQLite의 쓰기 단위 검사와 무잠금 기동(#691)이 색인이 있는 DB를 받는다."""
    from opencrab.stores._single_file import PackWriteRejectedError

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    settings = _single_settings(built.root)
    # 여는 동안의 판정이 아니라 쓰기 단위의 재판정을 보려고, 연 뒤에 색인을 만든다.
    stores = _make_four(settings)
    try:
        with contextlib.closing(sqlite3.connect(built.root / "single.db")) as conn:
            conn.execute(statement)
        if not accepted:
            with pytest.raises(PackWriteRejectedError, match="graph schema is unavailable"):
                _guarded_single_write(stores, built.pack_id)
            return
        _guarded_single_write(stores, built.pack_id)
    finally:
        _close_all(stores)
    with _Holder(str(built.root)) as holder:
        stores = _make_four(settings)
        assert holder.alive()
    try:
        assert stores[0].schema_state == "target"
    finally:
        _close_all(stores)


def test_backup_and_restore_keep_an_indexed_store_writable(tmp_path, monkeypatch):
    """백업, 검증, 복원은 색인을 옮긴다. 복원한 root를 열면 노드와 엣지를 쓴다."""
    from tests.test_single_backup import _backup
    from tests.test_single_restore import _restore

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    settings = _single_settings(built.root)
    with contextlib.closing(sqlite3.connect(built.root / "single.db")) as conn:
        conn.execute(CREATE)
    set_dir = _backup(built, tmp_path / "set").set_dir
    # 복원이 색인을 되살리는지 보려고 백업 뒤에 지운다.
    with contextlib.closing(sqlite3.connect(built.root / "single.db")) as conn:
        conn.execute(f"DROP INDEX {NAME}")
    rc, out = _restore(set_dir, settings, apply=True)
    assert rc == 0, out
    stores = _make_four(settings)
    try:
        assert _has_index(stores[0]._conn) and stores[0].schema_state == "target"
        _guarded_single_write(stores, built.pack_id)
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


@pytest.fixture
def pg():
    from sqlalchemy import create_engine, text

    engine = create_engine(PG_URL)
    schema = f"t822_{uuid.uuid4().hex[:12]}"

    def q(sql: str, **params):
        with engine.begin() as conn:
            result = conn.execute(text(sql.replace("{s}", f'"{schema}"')), params)
            return [tuple(row) for row in result] if result.returns_rows else None

    yield engine, schema, q
    with engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    engine.dispose()


@needs_pg
@pytest.mark.parametrize("statements,expected", [
    ((), "target"),
    ((PG_CREATE,), "target"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'PACK_ID'))",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'pack _id'))",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'pack_id '))",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges (relation)",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_nodes ((properties->>'pack_id'))",), "partial"),
    ((f"CREATE UNIQUE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'pack_id'))",), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'pack_id')) WHERE relation='r'",), "partial"),
    (("CREATE INDEX another_name ON {s}.graph_edges ((properties->>'pack_id'))",), "partial"),
    ((PG_CREATE, "DROP INDEX {s}.idx_nodes_pack"), "partial"),
    ((f"CREATE INDEX {NAME} ON {{s}}.graph_edges ((properties->>'PACK_ID'))",
      "DROP INDEX {s}.idx_nodes_pack"), "partial"),
])
def test_pg_schema_classification_and_write(pg, statements, expected):
    from opencrab.stores.pg_graph_store import PGGraphStore

    engine, schema, q = pg
    assert PGGraphStore(engine, schema=schema).schema_state == "target"
    for sql in statements:
        q(sql)
    before = q("SELECT indexname FROM pg_indexes WHERE schemaname=:s ORDER BY 1", s=schema)
    store = PGGraphStore(engine, schema=schema)
    assert store._classify_schema() == expected
    if expected == "target":
        _write_two_nodes_and_an_edge(store)
        assert q("SELECT count(*) FROM {s}.graph_edges") == [(1,)]
    else:
        with pytest.raises(RuntimeError):
            _write_two_nodes_and_an_edge(store)
    assert q("SELECT indexname FROM pg_indexes WHERE schemaname=:s ORDER BY 1", s=schema) == before
