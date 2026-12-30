"""One data directory writes packs to a PostgreSQL database (#947).

``write.lock`` and the delete journals are files of a data directory. Two processes with different
directories do not exclude each other, and one does not see a stopped deletion of the other. The first
writer binds the database to its directory. Each later write from another directory stops before a change.

``conftest.py`` turns the check off for other tests, because they use one database with many temporary
directories. These tests turn it on. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.locking import file_lock, write_lock
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.query import HybridQuery
from opencrab.pack import load, ownership
from opencrab.stores import _pg_data_dir
from opencrab.stores._pg_data_dir import ID_FILE, TABLE, DataDirFileError, DataDirMismatchError
from tests._version_env import VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL, PgVersionEnv, scoped_url

# The import runs at collection, before conftest replaces the two functions.
PREPARE, COMPARE = _pg_data_dir._prepare, _pg_data_dir._compare
pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
PACK = "sample"
NODE = {"space": "concept", "node_type": "Entity", "node_id": "e-1",
        "properties": {"name": "one", "entity_type": "other"}}
ROW = {"space": "concept", "node_type": "Entity", "node_id": "e-2", "id": "e-2",
       "properties": {"name": "two", "entity_type": "other"}}
HINT = "opencrab claim-data-dir"


@pytest.fixture(autouse=True)
def check_on(monkeypatch):
    monkeypatch.setattr(_pg_data_dir, "_prepare", PREPARE)
    monkeypatch.setattr(_pg_data_dir, "_compare", COMPARE)


@pytest.fixture(params=["versions", "no versions"])
def env(request, tmp_path, monkeypatch):
    e = PgVersionEnv(prefix="t947")
    try:
        if request.param == "versions":
            e.install()
        e.principal = Principal(user_id=create_user(e.sql, "owner"), is_local=False, disabled=False)
        e.monkeypatch, e.installed = monkeypatch, request.param == "versions"
        e.a, e.b = tmp_path / "a", tmp_path / "b"
        e.a.mkdir()
        e.b.mkdir()
        use(e, e.a)
        yield e
    finally:
        # ``claim-data-dir`` also binds ``public``, where a deployment has its graph store.
        e.q(f"DROP TABLE IF EXISTS public.{TABLE}")
        e.close()


def use(env, data_dir: Path) -> None:
    """Continue as a process with this data directory."""
    env.monkeypatch.setenv("LOCAL_DATA_DIR", str(data_dir))


def call(env, tool: str, **args: Any) -> Any:
    from opencrab.mcp import tools

    billing = MagicMock()
    billing.on_ingest.return_value = {"ok": True}
    hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
    context = {"graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql, "hybrid": hybrid,
               "billing": billing, "impact": MagicMock(), "builder": builder(env)}
    env.monkeypatch.setattr(tools, "_get_context", lambda: context)
    try:
        with principal_scope(env.principal):
            return tools.dispatch_tool(tool, args)
    finally:
        assert hybrid.stop_bm25_worker(timeout=10)


def builder(env) -> OntologyBuilder:
    return OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)


def first_pack(env) -> None:
    made = call(env, "pack_create", title="t", pack_id=PACK, nodes=[NODE], text="body text", text_as_node=False)
    assert (made["status"], made["pack_id"]) == ("ok", PACK), made


CONTENT = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", "vecs", "packs", "ontology_nodes",
           "ontology_edges")


def rows(env) -> dict[str, list]:
    return {t: sorted(env.q(f"SELECT to_jsonb(x)::text FROM {t} x")) for t in CONTENT}


def table_exists(env) -> bool:
    return env.q("SELECT to_regclass(:t) IS NOT NULL", t=f"{env.schema}.{TABLE}") == [(True,)]


def jsonl(path: Path, *items: dict[str, Any]) -> Path:
    path.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")
    return path


def in_scope(function):
    def run(env):
        with principal_scope(env.principal):
            return function(env)

    return run


def owner(env) -> str:
    return env.principal.user_id


TOOLS = {
    "pack_create": lambda e: call(e, "pack_create", title="n", pack_id="new", nodes=[NODE | {"node_id": "e-2"}]),
    "pack_ingest": lambda e: call(e, "pack_ingest", pack_id=PACK, nodes=[NODE | {"node_id": "e-3"}], text="more",
                                  text_as_node=False),
    "pack_ingest creates": lambda e: call(e, "pack_ingest", pack_id="new", nodes=[NODE], create_if_missing=True),
    "ontology_add_node": lambda e: call(e, "ontology_add_node", pack_id=PACK, **(NODE | {"node_id": "e-3"})),
    "pack_fork": lambda e: call(e, "pack_fork", pack_id=PACK),
}
DIRECT = {
    "graph store": lambda e: e.graph.upsert_node("Entity", "e-3", {"pack_id": PACK}, "concept"),
    "doc store": lambda e: e.docs.upsert_node_doc("concept", "Entity", "e-3", {"pack_id": PACK}),
    "source": lambda e: e.docs.upsert_source("s-3", "x", {"pack_id": PACK}),
    "vector store": lambda e: e.vec.upsert_texts(["x"], [{"pack_id": PACK}], ["e-3"]),
    "node registry": lambda e: e.sql.register_node("concept", "Entity", "e-3"),
    "new pack row": lambda e: ownership.create_pack(e.sql, owner(e), "new"),
    "ready": lambda e: ownership.mark_pack_ready(e.sql, PACK, owner(e)),
    "partial": lambda e: ownership.mark_pack_partial(e.sql, PACK, owner(e)),
    "promote": lambda e: ownership.promote_partial_pack(e.sql, PACK, owner(e)),
    "delete row": lambda e: ownership.delete_pack_row(e.sql, PACK, owner(e)),
    "visibility": lambda e: ownership.set_visibility(e.sql, e.principal, PACK, "public-read"),
    "load_nodes": in_scope(lambda e: load.load_nodes(PACK, jsonl(e.b / "n.jsonl", ROW), builder(e), {})),
    "load_edges": in_scope(lambda e: load.load_edges(PACK, jsonl(e.b / "e.jsonl"), builder(e), {})),
    "load_chunks": in_scope(lambda e: load.load_chunks(
        PACK, jsonl(e.b / "c.jsonl", {"id": "c", "text": "x", "metadata": {}}), e.vec, e.docs, sql=e.sql)),
    "load_nodes_incremental": in_scope(lambda e: load.load_nodes_incremental(
        PACK, jsonl(e.b / "n.jsonl", ROW), builder(e), {}, {}, e.graph, e.docs, {}, vec=e.vec, sql=e.sql)),
    "load_chunks_incremental": in_scope(lambda e: load.load_chunks_incremental(
        PACK, jsonl(e.b / "c.jsonl", {"id": "c", "text": "x", "metadata": {}}), e.vec, e.docs, {}, sql=e.sql)),
    "incremental_finalize": in_scope(lambda e: load.incremental_finalize(
        PACK, e.graph, e.docs, e.vec, {}, set(), set(), set(), True, 0, 0, sql=e.sql)),
    "delete_pack": in_scope(lambda e: load.delete_pack(PACK, e.graph, e.docs, e.vec, sql=e.sql)),
}


@pg
@pytest.mark.parametrize("write", TOOLS)
def test_a_tool_in_another_directory_changes_nothing_and_names_the_command(env, write):
    first_pack(env)
    before = rows(env)
    use(env, env.b)
    answer = json.dumps(TOOLS[write](env))
    assert HINT in answer
    assert str(env.a) not in answer and str(env.b) not in answer
    assert rows(env) == before
    assert not (env.b / ID_FILE).exists()


@pg
@pytest.mark.parametrize("write", DIRECT)
def test_a_direct_write_in_another_directory_stops(env, write):
    """A script can write with the stores and the registry functions, without the tools."""
    first_pack(env)
    before = rows(env)
    use(env, env.b)
    with pytest.raises(DataDirMismatchError, match=HINT):
        DIRECT[write](env)
    assert rows(env) == before
    assert not (env.b / ID_FILE).exists()
    assert not list(env.b.glob("delete-pack-journals/*"))


@pg
def test_the_first_directory_continues_to_write(env):
    first_pack(env)
    assert (env.a / ID_FILE).is_file()
    assert call(env, "pack_ingest", pack_id=PACK, nodes=[NODE | {"node_id": "e-3"}])["status"] == "ok"
    with principal_scope(env.principal):
        assert load.load_nodes(PACK, jsonl(env.a / "n.jsonl", ROW), builder(env), {}) == (1, 0, 0)
        load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    assert not env.q("SELECT 1 FROM graph_nodes")


@pg
def test_reads_and_audit_rows_need_no_directory(env):
    """A read creates no binding, and another directory reads a bound database."""
    use(env, env.b)
    assert "packs" in call(env, "content_pack_list")
    env.graph.graph_fingerprint()
    env.docs.log_event("query", None, {"q": "x"})
    ownership.ensure_default_pack(env.sql, owner(env))
    _pg_data_dir.binding(env.engine, str(env.b))
    assert not table_exists(env) and not (env.b / ID_FILE).exists()
    use(env, env.a)
    first_pack(env)
    use(env, env.b)
    assert [p["pack_id"] for p in call(env, "content_pack_list")["packs"] if p["pack_id"] == PACK] == [PACK]
    assert env.graph.get_node("Entity", "e-1") is not None
    env.graph.graph_fingerprint()
    env.docs.log_event("query", None, {"q": "y"})
    assert env.q("SELECT count(*) FROM audit_log WHERE event_type = 'query'") == [(2,)]
    assert not (env.b / ID_FILE).exists()


@pg
def test_a_stopped_deletion_is_not_overwritten_from_another_directory(env):
    """The second case of the issue: only the first directory has the journal."""
    if env.installed:
        pytest.skip("a deletion with versions is one transaction and has no journal")
    first_pack(env)
    env.monkeypatch.setattr(load.delete_journal, "clear_journal", MagicMock(side_effect=RuntimeError("stopped")))
    with principal_scope(env.principal), pytest.raises(RuntimeError, match="stopped"):
        load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    assert list(env.a.glob("delete-pack-journals/*.json"))
    before = rows(env)
    use(env, env.b)
    assert HINT in json.dumps(call(env, "pack_ingest", pack_id=PACK, nodes=[NODE]))
    assert rows(env) == before


@pg
def test_a_deletion_keeps_its_journal_in_the_directory_of_the_held_lock(env):
    """The caller holds the lock of one directory, and the environment names another one."""
    if env.installed:
        pytest.skip("a deletion with versions is one transaction and has no journal")
    first_pack(env)
    use(env, env.b)
    env.monkeypatch.setattr(load.delete_journal, "clear_journal", MagicMock(side_effect=RuntimeError("stopped")))
    with write_lock(str(env.a)):
        with principal_scope(env.principal), pytest.raises(RuntimeError, match="stopped"):
            load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
        assert ownership._delete_journal_exists(PACK)
    assert not ownership._delete_journal_exists(PACK)
    assert list(env.a.glob("delete-pack-journals/*.json"))
    assert not list(env.b.glob("delete*"))


@pg
def test_connections_with_different_search_paths_share_the_binding_of_the_graph(env):
    """The graph and document stores name their schema. The first schema of the connection can be another one."""
    from sqlalchemy import create_engine

    from opencrab.stores._pg_uow import PgUnitOfWork
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    first_pack(env)
    before, other = rows(env), f"{env.schema}_other"
    env.q(f'CREATE SCHEMA "{other}"')
    engine = create_engine(scoped_url(f"{other}%2C{env.schema}"))
    try:
        graph, docs = PGGraphStore(engine, schema=env.schema), PgDocStore(engine, schema=env.schema)
        use(env, env.b)
        with pytest.raises(DataDirMismatchError):
            graph.upsert_node("Entity", "e-3", {"pack_id": PACK}, "concept")
        with pytest.raises(DataDirMismatchError):
            docs.upsert_source("s-3", "x", {"pack_id": PACK})
        with pytest.raises(DataDirMismatchError), PgUnitOfWork(engine, schema=env.schema).unit_of_work():
            pass
        with pytest.raises(DataDirMismatchError):
            _pg_data_dir.check_data_dir(graph)
        assert rows(env) == before
        assert env.q("SELECT to_regclass(:t) IS NULL", t=f"{other}.{TABLE}") == [(True,)]
        # The bound directory writes through both connections.
        use(env, env.a)
        graph.upsert_node("Entity", "e-3", {"pack_id": PACK}, "concept")
        assert env.graph.get_node("Entity", "e-3") is not None
    finally:
        engine.dispose()
        env.q(f'DROP SCHEMA "{other}" CASCADE')


@pg
def test_a_database_that_is_replaced_during_the_run(env):
    """The table is gone, for example after a restore. The write stops, and the next one binds the database again."""
    first_pack(env)
    env.q(f"DROP TABLE {TABLE}")
    with pytest.raises(DataDirMismatchError):
        DIRECT["graph store"](env)
    DIRECT["graph store"](env)
    assert len(env.q(f"SELECT 1 FROM {TABLE}")) == 1


@pg
def test_the_rest_api_names_the_command(env):
    from fastapi.testclient import TestClient

    from apps.api import main as api

    first_pack(env)
    ownership.ensure_default_pack(env.sql, owner(env))  # The REST ingest writes to it.
    before = rows(env)
    use(env, env.b)
    auth = api.AuthContext(user_id=owner(env), tier="pro", principal=env.principal)  # No limit of one source.
    ctx = api.ApiContext(settings=None, graph=env.graph, vector=env.vec, docs=env.docs, sql=env.sql,
                         hybrid=HybridQuery(env.vec, env.graph, doc_store=env.docs), impact=MagicMock())
    env.monkeypatch.setitem(api.app.dependency_overrides, api.require_auth, lambda: auth)
    env.monkeypatch.setitem(api.app.dependency_overrides, api.get_context, lambda: ctx)
    client = TestClient(api.app)
    answers = [client.post(f"/api/packs/{PACK}/visibility", json={"visibility": "public-read"}),
               client.post("/api/nodes", json={**NODE, "node_id": "e-3", "pack_id": PACK}),
               client.post("/api/ingest", json={"text": "more", "source_id": "s-3"})]
    assert ctx.hybrid.stop_bm25_worker(timeout=10)
    for answer in answers:
        assert answer.status_code == 503 and HINT in answer.text, answer.text
        assert str(env.a) not in answer.text and str(env.b) not in answer.text
    assert rows(env) == before


def store_command(env, stores: Any, *args: str) -> tuple[int, str]:
    """Run a command with the stores of the test. No embedding model and no model API."""
    from click.testing import CliRunner

    from opencrab import cli as module

    env.monkeypatch.setattr(module, "_make_stores", lambda *_a, **_k: stores)
    env.monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: env.principal)
    result = CliRunner().invoke(module.main, list(args))
    return result.exit_code, " ".join(result.output.split())


def sqlite_stores(env) -> SimpleNamespace:
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore

    return SimpleNamespace(graph=LocalGraphStore(db_path=str(env.b / "graph.db")),
                           doc=LocalSQLDocStore(str(env.b / "doc_store.db")),
                           sql=SQLStore(f"sqlite:///{env.b}/opencrab.db"), vector=env.vec)


@pg
@pytest.mark.parametrize("registry", ["postgresql", "sqlite"])
@pytest.mark.parametrize("moved", ["before the run", "during the run"])
def test_the_ingest_command_names_the_command(env, registry, moved):
    """With a SQLite registry only the vector store is PostgreSQL. The vector is optional, so that file is stored."""
    first_pack(env)
    stores = SimpleNamespace(graph=env.graph, doc=env.docs, sql=env.sql, vector=env.vec)
    if registry == "sqlite":
        stores = sqlite_stores(env)
        env.principal = Principal(user_id=create_user(stores.sql, "local"), is_local=False, disabled=False)
        ownership.create_pack(stores.sql, owner(env), PACK)
    before = rows(env)
    use(env, env.b)
    file = env.b / "note.txt"
    file.write_text("a short note", encoding="utf-8")
    if moved == "during the run":
        env.monkeypatch.setattr(_pg_data_dir, "check_data_dir", lambda *_: None)
    try:
        code, out = store_command(env, stores, "ingest", str(file), "--pack-id", PACK)
    finally:
        if registry == "sqlite":
            for store in (stores.graph, stores.doc, stores.sql):
                store.close()
    assert HINT in out and "Traceback" not in out, out
    if moved == "before the run":
        assert code == 1 and str(env.b) not in out and "Ingested" not in out
    else:
        assert (code == 0) == (registry == "sqlite"), out
    assert rows(env) == before


@pg
def test_the_extract_command_stops_before_the_paid_call(env):
    first_pack(env)
    use(env, env.b)
    (env.b / "note.md").write_text("a short note", encoding="utf-8")
    extractor = MagicMock()
    env.monkeypatch.setattr("opencrab.ontology.extractor.LLMExtractor", extractor)
    stores = SimpleNamespace(graph=env.graph, doc=env.docs, sql=env.sql)
    code, out = store_command(env, stores, "extract", str(env.b / "note.md"), "--api-key", "none", "--pack-id", PACK)
    assert code == 1 and HINT in out, out
    extractor.return_value.extract_from_file.assert_not_called()


@pg
def test_the_migration_script_fills_a_new_database_and_not_a_bound_one(env, capsys):
    import importlib

    from opencrab.config import get_settings
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    if env.installed:
        pytest.skip("the script refuses a database with version tables before this check")
    env.monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "scripts"))
    script = importlib.import_module("migrate_sqlite_to_pg")
    source = LocalSQLDocStore(str(env.b / "doc_store.db"))
    source.upsert_source("s-1", "from the source", {"pack_id": "moved"})
    source.close()

    def run() -> int:
        get_settings.cache_clear()
        env.monkeypatch.setattr("sys.argv", ["migrate", "--data-dir", str(env.b), "--pg-url", env.url,
                                             "--pg-schema", env.schema, "--only", "doc"])
        return script.main()

    try:
        assert run() == 0
        assert env.q("SELECT text FROM doc_sources") == [("from the source",)]
        assert not table_exists(env) and not (env.b / ID_FILE).exists()
        first_pack(env)
        before = rows(env)
        capsys.readouterr()
        assert run() == 2
        assert HINT in capsys.readouterr().out
        assert rows(env) == before
    finally:
        get_settings.cache_clear()


def cli(env, *args: str) -> tuple[int, str]:
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.config import get_settings
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    # A command opens these two stores in ``public``. Tables there break other tests of the same database (#1488).
    for store in (PGGraphStore, PgDocStore):
        env.monkeypatch.setattr(store.__init__, "__defaults__", (env.schema,))
    env.monkeypatch.setenv("STORAGE_MODE", "pg")
    env.monkeypatch.setenv("POSTGRES_URL", env.url)
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(main, list(args))
    finally:
        get_settings.cache_clear()
    return result.exit_code, result.output


@pg
def test_the_command_reads_by_default_and_moves_the_binding_with_apply(env):
    first_pack(env)
    recorded = env.q(f"SELECT data_dir_id FROM {TABLE}")
    absent = env.b / "absent"
    use(env, absent)
    code, out = cli(env, "claim-data-dir")
    assert code == 0 and '"bound_to": "other"' in out and "delete-pack-journals" in out
    assert not absent.exists() and env.q(f"SELECT data_dir_id FROM {TABLE}") == recorded
    use(env, env.b)
    (env.b / "delete-pack-journals").mkdir()
    (env.b / "delete-pack-journals" / "x.json").write_text("{}", encoding="utf-8")
    code, out = cli(env, "claim-data-dir", "--apply")
    assert code == 0 and '"applied": true' in out and '"stopped_deletions_here": 1' in out
    # The stores were open all the time. The new directory writes, and the old one stops.
    DIRECT["graph store"](env)
    use(env, env.a)
    with pytest.raises(DataDirMismatchError):
        DIRECT["graph store"](env)
    code, out = cli(env, "packs", "repair-registry", "--older-than", "0", "--apply")
    assert code == 0, out


@pg
def test_a_command_shows_the_error_without_a_traceback(env):
    ownership.begin_pack_creation(env.sql, owner(env), PACK)
    use(env, env.b)
    code, out = cli(env, "packs", "repair-registry", "--older-than", "0", "--apply")
    assert code == 1 and HINT in out and "Traceback" not in out
    assert env.q("SELECT status FROM packs WHERE pack_id = :p", p=PACK) == [("creating",)]


def claims(env, engines: list[Any], dirs: list[Path]) -> list[bool]:
    """First writes of processes that start together. Each thread holds its own lock."""
    barrier, results = threading.Barrier(len(dirs)), [False] * len(dirs)

    def work(index: int) -> None:
        # Two processes of one directory do not both hold write.lock, but a script can write without it.
        lock = write_lock(str(dirs[index])) if len(set(dirs)) == len(dirs) else file_lock(
            f"other-{index}.lock", str(dirs[index]))
        with lock:
            barrier.wait(30)
            try:
                with _pg_data_dir.pack_write(engines[index]):
                    results[index] = True
            except DataDirMismatchError:
                pass

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(dirs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


@pg
@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("isolation", ["READ COMMITTED", "REPEATABLE READ"])
def test_first_writes_at_the_same_time(env, same, isolation, tmp_path):
    """The table exists and is empty. With the higher level, a process that waited would not see the first row."""
    from sqlalchemy import create_engine

    first_pack(env)
    env.q(f"DELETE FROM {TABLE}")

    dirs = [tmp_path / ("a" if same else f"d{i}") for i in range(4)]
    for directory in dirs:
        directory.mkdir(exist_ok=True)
    engines = [create_engine(env.engine.url, isolation_level=isolation) for _ in dirs]
    try:
        assert sum(claims(env, engines, dirs)) == (4 if same else 1)
        assert len(env.q(f"SELECT data_dir_id FROM {TABLE}")) == 1
    finally:
        for engine in engines:
            engine.dispose()


@pg
def test_the_binding_stays_when_the_first_write_rolls_back(env):
    with pytest.raises(ZeroDivisionError), _pg_data_dir.pack_write(env.engine):
        raise ZeroDivisionError
    assert len(env.q(f"SELECT 1 FROM {TABLE}")) == 1


@pg
def test_a_file_without_a_row_is_used_and_a_row_without_a_good_file_is_not(env):
    _pg_data_dir._write_id(env.a, replace=False)
    own = _pg_data_dir.read_id(env.a)
    DIRECT["graph store"](env)
    assert env.q(f"SELECT data_dir_id FROM {TABLE}") == [(own,)]
    for damage in ("", "not an id"):
        (env.a / ID_FILE).write_text(damage, encoding="utf-8")
        with pytest.raises(DataDirMismatchError):
            DIRECT["graph store"](env)
        assert (env.a / ID_FILE).read_text(encoding="utf-8") == damage
    (env.a / ID_FILE).unlink()
    with pytest.raises(DataDirMismatchError):
        DIRECT["graph store"](env)
    assert not (env.a / ID_FILE).exists()
    assert cli(env, "claim-data-dir", "--apply")[0] == 0
    DIRECT["graph store"](env)


@pg
def test_the_directory_of_the_held_lock_decides(env):
    first_pack(env)
    use(env, env.b)
    with write_lock(str(env.a)):
        DIRECT["graph store"](env)
    use(env, env.a)
    with write_lock(str(env.b)), pytest.raises(DataDirMismatchError):
        DIRECT["graph store"](env)


@pg
def test_version_writes(env):
    """The preview reads only. The isolation level is set before the check, so a database default is no error."""
    from sqlalchemy import event

    from opencrab.versions import entry

    if not env.installed:
        pytest.skip("no version tables")
    ownership.create_pack(env.sql, owner(env), PACK)
    env.engine.dispose()

    @event.listens_for(env.engine, "connect")
    def repeatable(dbapi_connection, _record):
        dbapi_connection.set_session(isolation_level="REPEATABLE READ")

    def record(**kwargs: Any) -> dict[str, Any]:
        return entry.record(batch(law_item(), pack=PACK, **kwargs), graph=env.graph, docs=env.docs, vec=env.vec,
                            sql=env.sql, principal=env.principal, channel="mcp")

    use(env, env.b)
    assert record(dry_run=True)["items"][0]["result"] == "recorded"
    with pytest.raises(DataDirMismatchError) as caught:
        record()
    assert HINT in entry.failure("mcp", caught.value)["detail"]
    assert not env.q("SELECT 1 FROM versions")
    use(env, env.a)
    assert record()["seq"] == 1


@pg
def test_a_fork_of_a_pack_with_versions_reserves_nothing(env):
    """This fork has its own reservation. A row that it leaves cannot be finished from this directory."""
    from opencrab.versions import entry

    if not env.installed:
        pytest.skip("no version tables")
    first_pack(env)
    done = entry.record(batch(law_item(), pack=PACK), graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql,
                        principal=env.principal, channel="mcp")
    assert done["seq"] == 1
    before = rows(env)
    use(env, env.b)
    assert HINT in json.dumps(call(env, "pack_fork", pack_id=PACK))
    assert rows(env) == before
    use(env, env.a)
    answer = call(env, "pack_fork", pack_id=PACK)
    assert answer["status"] == "ok", answer
    assert env.q("SELECT count(*) FROM versions") == [(2,)]


@pg
def test_the_end_of_a_fork_reservation(env):
    """The binding can change while the fork copies. The row then stays, and the first directory cannot remove it."""
    from opencrab.versions import pg_fork, pg_write

    if not env.installed:
        pytest.skip("no version tables")
    first_pack(env)
    stores = pg_write.stores_for_call(env.graph, env.docs, env.vec, env.sql)
    made = pg_fork.Reservation(stores, env.principal, "copy", PACK, None, None)
    use(env, env.b)
    with pytest.raises(DataDirMismatchError):
        made.finish(None)
    use(env, env.a)
    assert made.finish(None)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_sqlite_has_no_binding(tmp_path, monkeypatch):
    env = VersionEnv(tmp_path / "store", monkeypatch)
    try:
        monkeypatch.setattr(_pg_data_dir, "read_id", MagicMock(side_effect=AssertionError("read")))
        ownership.create_pack(env.sql, env.principal.user_id, "p-947")
        env.docs.log_event("query", None, {})
        assert not env.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (TABLE,)).fetchall()
        assert not list(tmp_path.rglob(ID_FILE))
    finally:
        env.close()


def test_the_command_refuses_a_configuration_without_postgresql(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(main, ["claim-data-dir", "--apply"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1 and "writes no packs to PostgreSQL" in result.output
    assert not (tmp_path / "none").exists()


def test_the_identifier_file_is_complete_and_is_not_replaced(tmp_path):
    _pg_data_dir._write_id(tmp_path, replace=False)
    first = digest(tmp_path / ID_FILE)
    _pg_data_dir._write_id(tmp_path, replace=False)
    assert digest(tmp_path / ID_FILE) == first and _pg_data_dir.read_id(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == [ID_FILE]


def test_the_identifier_file_follows_the_umask(tmp_path):
    """Processes of other users can share the directory. They compare the same file."""
    old = os.umask(0o027)
    try:
        _pg_data_dir._write_id(tmp_path, replace=False)
    finally:
        os.umask(old)
    assert (tmp_path / ID_FILE).stat().st_mode & 0o777 == 0o640


def test_a_file_that_cannot_be_read_or_written_gives_an_error_without_its_path(tmp_path):
    (tmp_path / ID_FILE).mkdir()
    assert _pg_data_dir.read_id(tmp_path) is None
    with pytest.raises(DataDirFileError) as caught:
        _pg_data_dir._write_id(tmp_path, replace=True)
    assert "IsADirectoryError" in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert [p.name for p in tmp_path.iterdir()] == [ID_FILE]
    with pytest.raises(DataDirFileError, match="FileNotFoundError"):
        _pg_data_dir._write_id(tmp_path / "absent", replace=False)


def test_the_rest_status_of_a_refused_directory():
    from apps.api import main as api
    from opencrab.ontology.builder import _safe_store_status

    refused, broken = _safe_store_status(DataDirMismatchError()), "error: RuntimeError"
    skipped = "skipped (graph write failed)"
    assert api._write_not_confirmed({"stores": {"graph": refused}}).status_code == 503
    assert api._write_not_confirmed({"stores": {"graph": broken}}).status_code == 500
    for source in ("add_node", "ingest"):  # The write raised and gave no receipt.
        raised = api._write_raised(source, DataDirMismatchError())
        assert (raised.status_code, HINT in str(raised.detail)) == (503, True)
    for stores, code in (({"graph": refused, "documents": skipped}, 503), ({"documents": refused}, 503),
                         ({"graph": refused, "documents": broken}, 500)):
        answer = api._source_not_confirmed({"stores": stores})
        assert (answer.status_code, HINT in str(answer.detail)) == (code, True)


def test_the_error_text_reaches_responses_that_show_only_a_type_name():
    from opencrab.mcp.tools._registry import safe_tool_error
    from opencrab.ontology.builder import _safe_store_status

    for text in (safe_tool_error("t", DataDirMismatchError()), _safe_store_status(DataDirMismatchError())):
        assert HINT in text
    assert "secret" not in safe_tool_error("t", RuntimeError("secret"))
    assert _safe_store_status(RuntimeError("secret")) == "error: RuntimeError"
