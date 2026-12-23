"""A pack_id that only documents, sources, vectors or a loader record still use (#920).

#776 made graph rows hold an id. The other stores decide their read scope by the
same tag, so rows that stay there alone must hold the id too. Each case removes
the registry row and all content but one kind, then asks for the id through
``dispatch_tool``. A single SQLite store and PostgreSQL run the same cases.
Synthetic data only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.query import HybridQuery
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import get_pack, readable_pack_ids
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests._document_indexes import NAMES, drop_document_indexes, present
from tests._version_env import VersionEnv
from tests._version_pg_env import PG_URL, PgVersionEnv
from tests.test_issue776_unregistered_pack_id import TAGS, assert_suffixed, not_found, without_id

SECRET = "zebra quartz ledger"
NODE = {"space": "concept", "node_type": "Entity", "node_id": "e-920",
        "properties": {"name": SECRET, "entity_type": "other"}}
SOURCE_NODE = {**NODE, "node_id": "e-920-fork", "properties": {"name": "plain", "title": "plain",
                                                               "entity_type": "other"}}


@pytest.fixture(params=["sqlite", "postgres"])
def env(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        e: Any = VersionEnv(tmp_path / "store", monkeypatch)
    else:
        if not PG_URL:
            pytest.skip("OPENCRAB_PG_TEST_URL not set")
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        e = PgVersionEnv(prefix="t920")
        e.install()
        e.principal = Principal(user_id=create_user(e.sql, "owner"), is_local=False, disabled=False)
    try:
        e.monkeypatch = monkeypatch
        e.bob = Principal(user_id=create_user(e.sql, "bob"), is_local=False, disabled=False)
        yield e
    finally:
        e.close()


def run(env, sql: str, **params: Any) -> list[tuple]:
    if isinstance(env, PgVersionEnv):
        return env.q(sql, **params)
    rows = [tuple(row) for row in env.conn.execute(sql, params).fetchall()]
    env.conn.commit()
    return rows


def call(env, tool: str, principal: Principal | None = None, **args: Any) -> dict[str, Any]:
    from opencrab.mcp import tools

    billing = MagicMock()
    billing.on_ingest.return_value = {"ok": True}
    context = {
        "graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql,
        "hybrid": HybridQuery(env.vec, env.graph, doc_store=env.docs), "billing": billing,
        "impact": MagicMock(),
        "builder": OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec),
    }
    env.monkeypatch.setattr(tools, "_get_context", lambda: context)
    try:
        with principal_scope(principal or env.principal):
            return tools.dispatch_tool(tool, args)
    finally:
        assert context["hybrid"].stop_bm25_worker(timeout=10)


def ensure(env, pack_id: str, principal: Principal | None = None) -> dict[str, Any]:
    node = {**NODE, "node_id": "e-new"}
    return call(env, "pack_ingest", principal, pack_id=pack_id, nodes=[node], create_if_missing=True)


def tag(env, col: str) -> str:
    return env.docs._dialect.json_get(col, "pack_id")


KINDS = ["document", "source", "source by name", "vector", "vector in another table", "loader record"]


def leave_only(env, pack_id: str, kind: str) -> None:
    """Make a pack with every kind of content, then keep only ``kind`` of it."""
    made = call(env, "pack_create", title="t", pack_id=pack_id, nodes=[NODE], text=SECRET, text_as_node=False)
    assert (made["status"], made["pack_id"]) == ("ok", pack_id), made
    rows = "SELECT node_id, document, metadata FROM {} WHERE pack_id = :p"
    vectors = run(env, rows.format(env.vec._table), p=pack_id)
    assert vectors
    run(env, "DELETE FROM packs WHERE pack_id = :p", p=pack_id)
    run(env, f"DELETE FROM graph_edges WHERE {tag(env, 'properties')} = :p", p=pack_id)
    run(env, f"DELETE FROM graph_nodes WHERE {tag(env, 'properties')} = :p", p=pack_id)
    if kind != "document":
        run(env, f"DELETE FROM doc_nodes WHERE {tag(env, 'properties')} = :p", p=pack_id)
    if not kind.startswith("source"):
        sources = f"SELECT source_id FROM doc_sources WHERE {tag(env, 'metadata')} = :p"
        run(env, f"DELETE FROM doc_source_integrity WHERE source_id IN ({sources})", p=pack_id)
        run(env, f"DELETE FROM doc_sources WHERE {tag(env, 'metadata')} = :p", p=pack_id)
    if kind == "source by name":
        value = ":m" if isinstance(env, VersionEnv) else "CAST(:m AS jsonb)"
        run(env, f"UPDATE doc_sources SET metadata = {value} WHERE {tag(env, 'metadata')} = :p", p=pack_id,
            m=json.dumps({"source": pack_id}))
    if kind != "vector":
        run(env, f"DELETE FROM {env.vec._table} WHERE pack_id = :p", p=pack_id)
    if kind == "vector in another table":
        other = other_table(env)
        other.upsert_texts([SECRET], [{"pack_id": pack_id}], ["old"])
    if kind == "loader record":
        run(env, "INSERT INTO version_loader_builds (pack_id, build_id, built_at_us, built_at) "
                 "VALUES (:p, 'b', 1, '2026-01-01T00:00:00.000000Z')", p=pack_id)


def other_table(env) -> Any:
    """A second vector collection in the same database."""
    if isinstance(env, PgVersionEnv):
        from dataclasses import replace

        from opencrab.stores.pg_vector_store import PgVectorStore
        from opencrab.versions import admin_pg
        from tests._version_pg_env import DIM, embed, only_sessions

        store = PgVectorStore(env.engine, embed, dim=DIM, collection_name="old_vectors")
        with only_sessions(set()):
            admin_pg.install_apply(replace(env.target, vector_table="old_vectors"))
        return store
    from tests._version_env import DIM, embed

    env.conn.execute(
        f"CREATE VIRTUAL TABLE old_vectors USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT partition key, "
        f"embedding float[{DIM}] distance_metric=cosine, +document TEXT, +metadata TEXT)")
    env.conn.commit()

    class Other:
        @staticmethod
        def upsert_texts(texts, metas, ids):
            from sqlite_vec import serialize_float32

            for text, meta, node_id in zip(texts, metas, ids):
                env.conn.execute("INSERT INTO old_vectors VALUES (?, ?, ?, ?, ?)", (
                    node_id, meta["pack_id"], serialize_float32(embed([text])[0]), text, json.dumps(meta)))
            env.conn.commit()

    return Other()


def contents(env) -> list[Any]:
    tables = ["doc_nodes", "doc_sources", "version_loader_builds"]
    out: list[Any] = [run(env, f"SELECT * FROM {t} ORDER BY 1, 2") for t in tables]
    names = [env.vec._table]
    if isinstance(env, PgVersionEnv):
        names += [r[0] for r in run(env, "SELECT to_regclass('old_vectors')::text") if r[0]]
    else:
        names += [r[0] for r in run(env, "SELECT name FROM sqlite_master WHERE name = 'old_vectors'")]
    out += [run(env, f"SELECT node_id, pack_id, document, metadata FROM {t} ORDER BY 1") for t in names]
    return out


@pytest.mark.parametrize("kind", KINDS)
def test_leftover_content_looks_like_a_taken_id(env, kind, caplog):
    """The two creation calls and the fork, with the reads of the next owner."""
    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    assert call(env, "pack_create", title="src", pack_id="origin", nodes=[SOURCE_NODE])["status"] == "ok"
    leave_only(env, "left", kind)
    before = contents(env)

    assert ensure(env, "taken", env.bob) == not_found("taken")
    assert ensure(env, "left", env.bob) == not_found("left")
    out = call(env, "pack_fork", pack_id="origin", new_pack_id="left")
    assert out == {"error": "pack registry state inconsistent after reservation"}
    assert contents(env) == before

    taken = call(env, "pack_create", env.bob, title="mine", pack_id="taken")
    with caplog.at_level(logging.WARNING, logger="opencrab.pack.ownership"):
        left = call(env, "pack_create", env.bob, title="mine", pack_id="left")
    assert_suffixed(taken, "taken")
    assert_suffixed(left, "left")
    assert without_id(taken) == without_id(left)
    warned = [r.getMessage() for r in caplog.records if "'left'" in r.getMessage()]
    # A register command refuses an id without content. The warning then names what to do instead (#1044).
    assert warned and all(("use another id" in text) is (kind == "loader record") for text in warned)
    assert_suffixed(call(env, "pack_create", title="again", pack_id="left"), "left")
    assert get_pack(env.sql, "left") is None

    scope = sorted(readable_pack_ids(env.sql, env.bob))
    assert left["pack_id"] in scope and "left" not in scope
    assert env.docs.list_sources_scoped(scope, 10) == []
    found = call(env, "ontology_query", env.bob, question=SECRET, limit=5)
    assert "error" not in found and SECRET not in json.dumps(found.get("results"), default=str)


def test_an_occupied_id_reads_no_content(env, monkeypatch):
    """The content read can take seconds, so its use would show in the time (#776)."""
    from opencrab.pack import ownership

    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    asked = []
    real = ownership.leftover_content
    monkeypatch.setattr(ownership, "leftover_content",
                        lambda sql, stores, pack_id: asked.append(pack_id) or real(sql, stores, pack_id))
    occupied = ["taken"]
    if isinstance(env, VersionEnv):
        run(env, "INSERT INTO pack_delete_operations (operation_id, pack_id, incarnation, state) "
                 "VALUES ('op', 'marked', 'old', 'pending')")
        occupied.append("marked")
    for pack_id in occupied:
        assert ensure(env, pack_id, env.bob) == not_found(pack_id)
        assert asked == []
        assigned = call(env, "pack_create", env.bob, title="t", pack_id=pack_id)["pack_id"]
        # The plan reads it before the lock and the reservation reads it again (#331).
        assert asked == [assigned] * 2 and assigned != pack_id
        asked.clear()


@pytest.mark.parametrize("store", ["graph", "vec", "docs"])
def test_an_unreadable_store_stops_the_creation_before_the_row(env, monkeypatch, store):
    def broken(*_args, **_kwargs):
        raise RuntimeError("read failed: secret detail")

    assert call(env, "pack_create", title="src", pack_id="origin", nodes=[SOURCE_NODE])["status"] == "ok"
    monkeypatch.setattr(getattr(env, store), "has_pack_rows", broken)
    if isinstance(env, PgVersionEnv):  # a fork uses copies of the stores
        monkeypatch.setattr(type(getattr(env, store)), "has_pack_rows", broken)

    expected = {"error": "pack registration failed (RuntimeError)"}
    assert call(env, "pack_create", title="t", pack_id="fresh") == expected
    assert ensure(env, "fresh") == expected
    out = call(env, "pack_fork", pack_id="origin", new_pack_id="fresh")
    assert "error" in out and "secret" not in json.dumps(out)
    assert get_pack(env.sql, "fresh") is None


def test_a_delete_journal_file_holds_the_id(tmp_path, monkeypatch):
    """The other layouts keep the pending record in a file. A resumed deletion would
    delete the content of the next owner (#434)."""
    from opencrab.pack import ownership
    from opencrab.pack.delete_journal import journal_path
    from opencrab.stores.sql_store import SQLStore

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    sql = SQLStore(f"sqlite:///{tmp_path / 'opencrab.db'}")
    try:
        bob = create_user(sql, "bob")
        path = journal_path(tmp_path, "marked")
        path.parent.mkdir()
        path.write_text("{}", encoding="utf-8")
        reads: list[str] = []
        monkeypatch.setattr(ownership, "leftover_content", lambda sql, stores, pack_id: reads.append(pack_id))
        stores = ownership.ContentStores(None, None, None)
        assert ownership.reserve_exact_pack_id(sql, bob, "marked", stores=stores) is False
        assert get_pack(sql, "marked") is None and reads == []
        assigned = ownership.begin_pack_creation(sql, bob, "marked", "t", stores=stores)
        assert re.fullmatch(r"marked-[0-9a-f]{8}", assigned) and reads == [assigned]
        assert ownership.reserve_exact_pack_id(sql, bob, "free", stores=stores) is True
    finally:
        sql.close()


def test_a_cleanly_deleted_pack_leaves_its_id_free(env):
    made = call(env, "pack_create", title="t", pack_id="again", nodes=[NODE], text=SECRET, text_as_node=False)
    assert (made["status"], made["pack_id"]) == ("ok", "again"), made
    with principal_scope(env.principal):
        pack_load.delete_pack("again", env.graph, env.docs, env.vec, sql=env.sql)

    second = ensure(env, "again", env.bob)

    assert (second.get("status"), second.get("created")) == ("ok", True), second
    assert get_pack(env.sql, "again")["owner_id"] == env.bob.user_id


# --- 문서 저장소 -------------------------------------------------------------


@pytest.fixture(params=["sqlite", "postgres"])
def docs(request, tmp_path):
    if request.param == "sqlite":
        store: Any = LocalSQLDocStore(str(tmp_path / "docs.db"))
        yield store
        store.close()
        return
    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_doc_store import PgDocStore

    engine = create_engine(url)
    schema = f"t{uuid.uuid4().hex[:12]}_920"
    try:
        yield PgDocStore(engine, schema=schema)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def put(store, where: str, content: dict[str, Any]) -> None:
    if where == "node":
        store.upsert_node_doc("concept", "Entity", "a", {"name": "zebra", **content})
    else:
        store.upsert_source("a", "zebra", content)


@pytest.mark.parametrize("where", ["node", "source"])
@pytest.mark.parametrize(("value", "reads_as"), TAGS)
def test_documents_find_each_tag_that_a_read_shows(docs, where, value, reads_as):
    put(docs, where, {"pack_id": value})
    found = {pid for pid in ("p", "5", "1.5", "True", "0", "0.0", "False", "None", "") if docs.has_pack_rows(pid)}
    assert found == ({reads_as} if reads_as else set())


@pytest.mark.parametrize("where", ["node", "source"])
def test_a_long_number_tag_is_found_under_the_id_that_a_search_uses(docs, where):
    """SQLite writes the number with 15 digits, PostgreSQL as it was stored."""
    put(docs, where, {"pack_id": 1.2345678901234567})
    as_text = docs._dialect.json_truthy_text("properties" if where == "node" else "metadata", "pack_id")
    table = docs._table("doc_nodes" if where == "node" else "doc_sources")
    shown = docs._fetch_one(f"SELECT {as_text} FROM {table}", {})[0]
    assert shown == ("1.23456789012346" if docs._dialect.name == "sqlite" else "1.2345678901234567")
    if where == "source":
        assert docs.keyword_search("zebra", limit=5, pack_ids=[shown])
    assert docs.has_pack_rows(shown) is True
    assert docs.has_pack_rows("1.2345678901234567") is True
    assert docs.has_pack_rows("1.23") is False


@pytest.mark.parametrize("where", ["node", "source"])
def test_a_number_too_large_for_a_double_is_found_under_the_id_that_a_search_uses(tmp_path, where):
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    try:
        put(store, where, {"pack_id": -(10**309)})
        if where == "source":
            assert store.keyword_search("zebra", limit=5, pack_ids=["-Inf"])
        assert [pid for pid in ("Inf", "-Inf", "inf") if store.has_pack_rows(pid)] == ["-Inf"]
    finally:
        store.close()


def test_the_graph_finds_a_long_number_tag_too(tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore

    store = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        store.upsert_node("Item", "a", {"pack_id": 1.2345678901234567})
        assert [pid for pid in ("1.23456789012346", "1.2345678901234567", "1.23") if store.has_pack_rows(pid)] == [
            "1.23456789012346", "1.2345678901234567"]
    finally:
        store.close()


@pytest.mark.parametrize(("metadata", "owner"), [
    ({"source": "p"}, "p"), ({"source": "p", "pack_id": ""}, "p"), ({"source": "p", "pack_id": 0}, "p"),
    ({"source": "p", "pack_id": "q"}, "q"), ({"title": "p"}, None),
])
def test_an_untagged_source_belongs_to_the_pack_that_it_names(docs, metadata, owner):
    put(docs, "source", metadata)
    assert [pid for pid in ("p", "q") if docs.has_pack_rows(pid)] == ([owner] if owner else [])
    assert [pid for pid in ("p", "q") if docs.list_sources_scoped([pid], 1)] == ([owner] if owner else [])


def test_the_node_tag_does_not_use_the_source_rule(docs):
    put(docs, "node", {"source": "p"})
    assert docs.has_pack_rows("p") is False


@pytest.mark.parametrize("where", ["node", "source"])
def test_a_malformed_document_does_not_hide_the_good_rows(tmp_path, where):
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    try:
        drop_document_indexes(store._conn)
        put(store, where, {"pack_id": "gone"})
        store._conn.execute("UPDATE doc_nodes SET properties = '{bad'")
        store._conn.execute("UPDATE doc_sources SET metadata = '{bad'")
        store.upsert_node_doc("concept", "Entity", "z", {"pack_id": "n"})
        store.upsert_source("z", "text", {"source": "s"})
        store._conn.commit()
        assert [pid for pid in ("n", "s", "gone") if store.has_pack_rows(pid)] == ["n", "s"]
    finally:
        store.close()


def test_the_documented_indexes_serve_the_document_check(tmp_path):
    """docs/migrations.md gives the statements. The check then reads no table whole."""
    guide = (Path(__file__).parent.parent / "docs" / "migrations.md").read_text(encoding="utf-8")
    statements = re.findall(r"^CREATE INDEX IF NOT EXISTS \w+ ON (?:doc_nodes|doc_sources|audit_log)\(.*;$", guide, re.MULTILINE)
    assert [statement.split()[5] for statement in statements] == NAMES
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    try:
        drop_document_indexes(store._conn)
        put(store, "source", {"pack_id": "p"})
        for statement in statements:
            store._conn.execute(statement)
        store._conn.commit()
        assert present(store._conn) == NAMES
        asked: list[str] = []
        store._conn.set_trace_callback(asked.append)
        assert store.has_pack_rows("absent") is False
        store._conn.set_trace_callback(None)
        assert len(asked) == 2
        for sql in asked:
            plan = [row[3] for row in store._conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert not [step for step in plan if step.startswith("SCAN")], plan
    finally:
        store.close()


# --- 벡터 저장소 -------------------------------------------------------------


@pytest.fixture
def vec(tmp_path):
    from tests._version_env import DIM, embed

    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=embed, dim=DIM)
    yield store
    store.close()


def test_vectors_find_a_pack_with_a_live_row_only(vec):
    vec.upsert_texts(["a", "b"], [{"pack_id": "p"}, {"pack_id": "q"}], ["a", "b"])
    assert [pid for pid in ("p", "q", "absent", "") if vec.has_pack_rows(pid)] == ["p", "q"]
    vec.delete(["a"])
    assert [pid for pid in ("p", "q") if vec.has_pack_rows(pid)] == ["q"]


def test_a_chunk_without_a_live_row_does_not_hold_an_id(vec):
    vec.upsert_texts(["a"], [{"pack_id": "p"}], ["a"])
    vec._conn.execute(f"UPDATE {vec._table}_chunks SET validity = zeroblob(length(validity))")
    assert vec.has_pack_rows("p") is False


def test_a_vector_table_with_an_unknown_layout_is_read_directly(vec, monkeypatch):
    vec.upsert_texts(["a"], [{"pack_id": "p"}], ["a"])
    monkeypatch.setattr(vec, "_ann_layout", lambda conn, table=None: None)
    assert [pid for pid in ("p", "absent") if vec.has_pack_rows(pid)] == ["p"]


def test_a_vector_table_without_a_pack_column_holds_no_id(vec):
    vec._conn.execute("CREATE VIRTUAL TABLE plain USING vec0(id TEXT PRIMARY KEY, embedding float[4])")
    assert vec.has_pack_rows("p") is False


@pytest.mark.parametrize("module", ['"vec0"', ' [vec0]', "\n`vec0`", " 'vec0' ", " VEC0"])
def test_the_spelling_of_the_module_name_does_not_hide_a_table(vec, module):
    from tests._version_env import DIM, embed

    vec._conn.execute(
        f"CREATE VIRTUAL TABLE old_vectors USING{module}(node_id TEXT PRIMARY KEY, pack_id TEXT partition key, "
        f"embedding float[{DIM}] distance_metric=cosine, +document TEXT, +metadata TEXT)")
    from sqlite_vec import serialize_float32

    vec._conn.execute("INSERT INTO old_vectors VALUES ('a', 'p', ?, 'a', '{}')", (serialize_float32(embed(["a"])[0]),))
    vec._conn.commit()
    assert [pid for pid in ("p", "absent") if vec.has_pack_rows(pid)] == ["p"]


def without_extension(tmp_path, monkeypatch):
    """A store object as in an installation that cannot load sqlite-vec."""
    import sqlite_vec

    from tests._version_env import DIM, embed

    def refuse(conn):
        raise RuntimeError("no extension")

    monkeypatch.setattr(sqlite_vec, "load", refuse)
    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=embed, dim=DIM)
    assert store.available is False
    return store


def test_a_store_without_the_extension_still_answers(vec, tmp_path, monkeypatch):
    """The vector store is optional. A new pack needs an answer, not a working search."""
    vec.upsert_texts(["a", "b"], [{"pack_id": "p"}, {"pack_id": "q"}], ["a", "b"])
    vec.delete(["b"])
    store = without_extension(tmp_path, monkeypatch)
    try:
        assert [pid for pid in ("p", "q", "absent") if store.has_pack_rows(pid)] == ["p"]
    finally:
        store.close()


def test_a_store_without_the_extension_reads_a_relative_path(vec, tmp_path, monkeypatch):
    """LOCAL_DATA_DIR can be relative, and a file URI needs an absolute path."""
    vec.upsert_texts(["a"], [{"pack_id": "p"}], ["a"])
    monkeypatch.chdir(tmp_path)
    store = without_extension(Path(), monkeypatch)
    try:
        assert [pid for pid in ("p", "absent") if store.has_pack_rows(pid)] == ["p"]
    finally:
        store.close()


def test_a_store_without_the_extension_and_without_a_file_holds_no_id(tmp_path, monkeypatch):
    store = without_extension(tmp_path, monkeypatch)
    try:
        for path in tmp_path.glob("v.db*"):
            path.unlink()
        assert store.has_pack_rows("p") is False
    finally:
        store.close()


def test_an_unknown_layout_without_the_extension_does_not_answer(vec, tmp_path, monkeypatch):
    vec._conn.execute("CREATE VIRTUAL TABLE plain USING vec0(id TEXT PRIMARY KEY, embedding float[4])")
    vec._conn.commit()
    store = without_extension(tmp_path, monkeypatch)
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.has_pack_rows("p")
    finally:
        store.close()


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
@pytest.mark.parametrize("engine_up", [True, False])
def test_a_postgres_database_without_the_configured_vector_table(engine_up, monkeypatch):
    """An old collection in the schema still holds its ids. A lost connection is not an answer."""
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_vector_store import PgVectorStore
    from tests._version_env import DIM, embed

    schema = f"t{uuid.uuid4().hex[:12]}_920v"
    admin = create_engine(PG_URL)
    engine = create_engine(PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        monkeypatch.setattr(PgVectorStore, "_ensure_schema", lambda self: setattr(self, "_available", False))
        store = PgVectorStore(engine, embed, dim=DIM, collection_name="absent_vectors")
        assert store.available is False
        if engine_up:
            assert store.has_pack_rows("p") is False
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE old_vectors (node_id text, pack_id text, embedding text, "
                                  "document text, metadata jsonb)"))
                conn.execute(text("INSERT INTO old_vectors (node_id, pack_id) VALUES ('a', 'p')"))
            assert [pid for pid in ("p", "absent") if store.has_pack_rows(pid)] == ["p"]
        else:
            store._engine = create_engine("postgresql+psycopg2://u:p@127.0.0.1:1/none")
            with pytest.raises(Exception, match="refused|connect"):
                store.has_pack_rows("p")
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.parametrize("packs", [2, 40])
@pytest.mark.parametrize("extra", [{}, {"space": "concept"}])
def test_the_partition_decides_the_owner_in_every_exact_search(vec, packs, extra):
    """Above 32 packs the exact search is one global call. It must not return a row of a
    partition outside the scope, whatever the metadata of the row says."""
    vec.upsert_texts(["own", "stray"], [{"pack_id": "p", "space": "concept"}, {"pack_id": "gone", "space": "concept"}],
                     ["own", "stray"])
    vec._conn.execute(f"UPDATE {vec._table} SET metadata = ? WHERE node_id = 'stray'",
                      (json.dumps({"pack_id": "p", "space": "concept"}),))
    vec._conn.commit()
    scope = ["p", *(f"x{i}" for i in range(packs - 1))]
    where: dict[str, Any] = {"pack_id": {"$in": scope}}
    if extra:
        where = {"$and": [where, extra]}
    hits = vec.query("own", n_results=5, where=where)
    assert [hit["id"] for hit in hits] == ["own"]
    assert set(hits[0]) == {"id", "document", "metadata", "distance"}


def test_a_cut_global_search_still_finds_the_rows_of_the_scope(vec, monkeypatch):
    """The rows outside the scope fill the KNN call. The fallback finds the others (#739)."""
    monkeypatch.setattr("opencrab.stores.sqlite_vec_store._VEC0_K_MAX", 3)
    vec.upsert_texts(["near"] * 5 + ["far away"], [{"pack_id": "gone"}] * 5 + [{"pack_id": "p"}],
                     [f"n{i}" for i in range(5)] + ["mine"])
    for i in range(5):
        vec._conn.execute(f"UPDATE {vec._table} SET metadata = ? WHERE node_id = ?",
                          (json.dumps({"pack_id": "p"}), f"n{i}"))
    vec._conn.commit()
    scope = ["p", *(f"x{i}" for i in range(39))]
    assert [h["id"] for h in vec.query("near", n_results=2, where={"pack_id": {"$in": scope}})] == ["mine"]
