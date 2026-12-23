"""Tests for factory.py storage mode branching.

Verifies that make_graph_store() returns the correct store type for each
STORAGE_MODE value, and that Settings.is_local behaves correctly.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time

import pytest


@pytest.mark.parametrize("factory_name", ["make_graph_store", "make_doc_store", "make_vector_store", "make_sql_store"])
def test_single_file_setting_refuses_unwired_factory(tmp_path, monkeypatch, factory_name) -> None:
    """단일 모드 factory는 없는 single.db를 거부하고 파일을 만들지 않는다(#671, F-06)."""
    from opencrab.config import Settings, get_settings
    from opencrab.stores import factory

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(tmp_path), EMBEDDING_BACKEND="openai",
                        SINGLE_SQLITE_FILE=str(tmp_path / "single.db"))
    with pytest.raises(FileNotFoundError):
        getattr(factory, factory_name)(settings)
    assert not (tmp_path / "single.db").exists()


def test_settings_sqlite_is_local_true() -> None:
    from opencrab.config import Settings

    s = Settings(STORAGE_MODE="sqlite")
    assert s.is_local is True


@pytest.mark.parametrize("source", ["argument", "env", "env_file"])
def test_old_mode_name_local_still_starts_as_sqlite(tmp_path, monkeypatch, caplog, source) -> None:
    """#773: 옛 이름을 적은 배포는 설정을 고치지 않고 같은 저장소로 뜨고, 경고는 프로세스마다 한 번이다."""
    from opencrab import config

    monkeypatch.setattr(config, "_old_mode_name_noted", threading.Lock())
    kwargs: dict[str, str] = {"LOCAL_DATA_DIR": str(tmp_path)}
    if source == "argument":
        kwargs["STORAGE_MODE"] = "local"
    elif source == "env":
        monkeypatch.setenv("STORAGE_MODE", "local")
    else:
        monkeypatch.delenv("STORAGE_MODE", raising=False)
        env_file = tmp_path / "localcrab.env"
        env_file.write_text("STORAGE_MODE=local\n", encoding="utf-8")
        kwargs["_env_file"] = str(env_file)
    first, second = config.Settings(**kwargs), config.Settings(**kwargs)
    for s in (first, second):
        assert (s.storage_mode, s.is_local, s.vector_backend_resolved) == ("sqlite", True, "sqlite-vec")
    warnings = [r.getMessage() for r in caplog.records if "STORAGE_MODE=local" in r.getMessage()]
    assert len(warnings) == 1 and "STORAGE_MODE=sqlite" in warnings[0]


def test_old_mode_name_warns_once_when_threads_start_together(monkeypatch) -> None:
    """느린 로그 처리기 때문에 첫 호출들이 겹쳐도 경고는 하나다."""
    from opencrab import config

    monkeypatch.setattr(config, "_old_mode_name_noted", threading.Lock())
    together, warned = threading.Barrier(4), []

    def slow_warning(message: str) -> None:
        warned.append(message)
        time.sleep(0.05)

    monkeypatch.setattr(config.logger, "warning", slow_warning)

    def first_call() -> None:
        together.wait(timeout=10)
        config.canonical_storage_mode("local")

    threads = [threading.Thread(target=first_call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(warned) == 1


def test_new_mode_name_does_not_warn(caplog, monkeypatch) -> None:
    from opencrab import config

    monkeypatch.setattr(config, "_old_mode_name_noted", threading.Lock())
    config.Settings(STORAGE_MODE="sqlite")
    assert not [r for r in caplog.records if "STORAGE_MODE" in r.getMessage()]


@pytest.mark.parametrize(("old", "expected"), [("local", "sqlite"), ("sqlite", "sqlite"), ("pg", "pg")])
def test_script_arguments_accept_the_old_mode_name(old, expected) -> None:
    from scripts import migrate_graph_identity, reconcile_doc_graph_nodes

    assert reconcile_doc_graph_nodes._parse_args(["--storage-mode", old]).storage_mode == expected
    assert migrate_graph_identity._parser().parse_args(["--backend", old]).backend == expected


@pytest.mark.parametrize("mode", ["docker", "kuzu"])
@pytest.mark.parametrize("source", ["argument", "env", "env_file"])
def test_removed_storage_mode_is_refused_with_the_alternative(tmp_path, monkeypatch, mode, source) -> None:
    """#773: 지운 모드는 어느 설정 경로로 들어와도 이유와 대안을 담은 오류로 거부된다."""
    from pydantic import ValidationError

    from opencrab.config import Settings

    kwargs = {}
    if source == "argument":
        kwargs["STORAGE_MODE"] = mode
    elif source == "env":
        monkeypatch.setenv("STORAGE_MODE", mode)
    else:
        monkeypatch.delenv("STORAGE_MODE", raising=False)
        env_file = tmp_path / "localcrab.env"
        env_file.write_text(f"STORAGE_MODE={mode}\n", encoding="utf-8")
        kwargs["_env_file"] = str(env_file)
    with pytest.raises(ValidationError) as caught:
        Settings(**kwargs)
    message = str(caught.value)
    assert f"STORAGE_MODE={mode} was removed" in message
    assert "STORAGE_MODE=sqlite" in message and "STORAGE_MODE=pg" in message
    assert "docs/migrations.md section 8" in message


@pytest.mark.parametrize(("name", "value", "advice"), [
    ("VECTOR_BACKEND", "chroma", "Leave VECTOR_BACKEND empty"),
    ("EMBEDDING_BACKEND", "local", "Use EMBEDDING_BACKEND=openai"),
])
def test_removed_vector_settings_are_refused_with_the_alternative(monkeypatch, name, value, advice) -> None:
    from pydantic import ValidationError

    from opencrab.config import Settings

    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    message = str(caught.value)
    assert f"{name}={value} was removed" in message and advice in message
    assert "docs/migrations.md section 6" in message


def test_unknown_storage_mode_is_refused_without_the_removal_text() -> None:
    from pydantic import ValidationError

    from opencrab.config import Settings

    with pytest.raises(ValidationError) as caught:
        Settings(STORAGE_MODE="mysql")
    assert "was removed" not in str(caught.value)


def test_storage_mode_default_is_sqlite(monkeypatch) -> None:
    from opencrab.config import Settings

    monkeypatch.delenv("STORAGE_MODE", raising=False)
    assert Settings(_env_file=None).storage_mode == "sqlite"


# ---------------------------------------------------------------------------
# 지운 백엔드의 데이터만 남은 폴더(#773)
# ---------------------------------------------------------------------------


def _local_settings(tmp_path):
    from opencrab.config import Settings

    return Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(tmp_path))


@pytest.mark.parametrize("shape", ["file", "directory"])
def test_kuzu_data_with_an_empty_graph_refuses_to_start(tmp_path, shape) -> None:
    from opencrab.stores._legacy_data import UnmigratedDataError
    from opencrab.stores.factory import make_graph_store

    old = tmp_path / "graph.kuzu"
    if shape == "file":
        old.write_bytes(b"kuzu")
    else:
        old.mkdir()
    with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 8"):
        make_graph_store(_local_settings(tmp_path))
    assert list(tmp_path.iterdir()) == [old]  # 거부가 빈 저장소를 남기지 않는다.
    # 안내대로 옛 이름을 바꾸면 빈 저장소로 시작한다. 거부가 연 연결을 닫았다는 확인도 겸한다.
    old.rename(tmp_path / "graph.kuzu.old")
    store = make_graph_store(_local_settings(tmp_path))
    try:
        assert store.count_nodes() == 0
    finally:
        store.close()


@pytest.mark.parametrize("shape", ["schema_only", "zero_bytes"])
def test_kuzu_data_next_to_an_empty_graph_file_refuses_to_start(tmp_path, shape) -> None:
    """빈 graph.db가 이미 있어도 파일을 만들거나 고치지 않고 거부한다. 앞서 빈 저장소로 한 번 시작한 폴더가 이 모양이다."""
    from opencrab.stores._legacy_data import UnmigratedDataError
    from opencrab.stores.factory import make_graph_store

    if shape == "schema_only":
        make_graph_store(_local_settings(tmp_path)).close()
        (tmp_path / "write.lock").unlink(missing_ok=True)
    else:
        (tmp_path / "graph.db").touch()
    (tmp_path / "graph.kuzu").write_bytes(b"kuzu")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 8"):
        make_graph_store(_local_settings(tmp_path))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_kuzu_data_next_to_a_graph_that_another_process_holds_open(tmp_path) -> None:
    """쓰는 쪽이 열려 있으면 행이 아직 -wal에만 있을 수 있다. 그 행을 보지 못하면 도는 서비스 옆의 시작을 막는다."""
    from opencrab.stores.factory import make_graph_store

    first = make_graph_store(_local_settings(tmp_path))
    first.upsert_node("Person", "n1", {"name": "one"})
    assert (tmp_path / "graph.db-wal").stat().st_size > 0
    (tmp_path / "graph.kuzu").write_bytes(b"kuzu")
    second = make_graph_store(_local_settings(tmp_path))
    try:
        assert second.count_nodes() == 1
    finally:
        second.close()
        first.close()


def test_kuzu_data_with_an_empty_postgres_graph_refuses_to_start(tmp_path, monkeypatch) -> None:
    from functools import partial

    from opencrab.config import Settings
    from opencrab.stores import pg_graph_store
    from opencrab.stores._legacy_data import UnmigratedDataError
    from opencrab.stores.factory import _get_pg_engine, make_graph_store
    from tests._version_pg_env import PG_URL, PgVersionEnv

    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    env = PgVersionEnv(prefix="t773")
    # 팩토리는 public 스키마를 쓴다. 다른 시험의 행이 섞이지 않게 이 시험의 스키마로 돌린다.
    monkeypatch.setattr(pg_graph_store, "PGGraphStore", partial(pg_graph_store.PGGraphStore, schema=env.schema))
    settings = Settings(STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=env.url)
    try:
        (tmp_path / "graph.kuzu").write_bytes(b"kuzu")
        with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 8"):
            make_graph_store(settings)
        env.graph.upsert_node("Person", "n1", {"name": "one"})
        assert make_graph_store(settings).count_nodes() == 1
    finally:
        _get_pg_engine(settings.postgres_url).dispose()
        env.close()


def test_kuzu_data_next_to_a_filled_graph_starts(tmp_path) -> None:
    from opencrab.stores.factory import make_graph_store

    store = make_graph_store(_local_settings(tmp_path))
    store.upsert_node("Person", "n1", {"name": "one"})
    store.close()
    (tmp_path / "graph.kuzu").write_bytes(b"kuzu")
    store = make_graph_store(_local_settings(tmp_path))
    try:
        assert store.count_nodes() == 1
    finally:
        store.close()


def test_kuzu_data_with_an_unreachable_postgres_is_not_judged_empty(tmp_path) -> None:
    """연결하지 못한 저장소는 빈 저장소가 아니다. 이관 안내가 아니라 연결 실패로 멈춘다."""
    from sqlalchemy.exc import OperationalError

    from opencrab.config import Settings
    from opencrab.stores.factory import make_graph_store

    (tmp_path / "graph.kuzu").write_bytes(b"kuzu")
    settings = Settings(STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL)
    with pytest.raises(OperationalError):
        make_graph_store(settings)


def _chroma_catalog(tmp_path, rows: int):
    """Chroma가 만드는 카탈로그에서 판정이 읽는 표만 만든다."""
    folder = tmp_path / "chroma"
    folder.mkdir()
    conn = sqlite3.connect(folder / "chroma.sqlite3")
    conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY, segment_id TEXT, embedding_id TEXT)")
    conn.executemany("INSERT INTO embeddings (embedding_id) VALUES (?)", [(f"v{i}",) for i in range(rows)])
    conn.commit()
    conn.close()
    return folder


@pytest.mark.parametrize("shape", ["rows", "garbage", "closed_folder", "dangling_link", "wal_mode"])
def test_chroma_vectors_with_an_empty_vector_store_refuse_to_start(tmp_path, shape) -> None:
    """읽을 수 없는 폴더는 벡터가 없는 폴더가 아니다. 거부는 옛 폴더에도 새 파일을 남기지 않는다."""
    from opencrab.stores._legacy_data import UnmigratedDataError
    from opencrab.stores.factory import make_graph_store

    old = _chroma_catalog(tmp_path, rows=1)
    if shape == "garbage":
        (old / "chroma.sqlite3").write_bytes(b"not a database, so its rows are unknown")
    elif shape == "closed_folder":
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        old.chmod(0)
    elif shape == "dangling_link":
        shutil.rmtree(old)
        old.symlink_to(tmp_path / "not-mounted")
    elif shape == "wal_mode":
        conn = sqlite3.connect(old / "chroma.sqlite3")
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.close()
    before = sorted(tmp_path.rglob("*"))
    try:
        with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 6"):
            make_graph_store(_local_settings(tmp_path))
        assert sorted(tmp_path.rglob("*")) == before
    finally:
        if shape == "closed_folder":
            old.chmod(0o700)
    old.rename(tmp_path / "chroma.old")
    store = make_graph_store(_local_settings(tmp_path))
    try:
        assert store.available
    finally:
        store.close()


def test_chroma_vectors_next_to_an_empty_vector_file_refuse_to_start(tmp_path, mock_embedding) -> None:
    from opencrab.stores._legacy_data import UnmigratedDataError
    from opencrab.stores.factory import make_graph_store, make_vector_store

    vectors = make_vector_store(_local_settings(tmp_path))
    vectors.upsert_texts(texts=["gone"], metadatas=[{"pack_id": "p"}], ids=["v0"])
    vectors.delete(["v0"])
    vectors.close()
    (tmp_path / "write.lock").unlink(missing_ok=True)
    _chroma_catalog(tmp_path, rows=1)
    before = {p.name for p in tmp_path.iterdir()}
    with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 6"):
        make_graph_store(_local_settings(tmp_path))
    assert {p.name for p in tmp_path.iterdir()} == before


def test_chroma_vectors_with_an_empty_pgvector_table_refuse_to_start(tmp_path, monkeypatch, mock_embedding) -> None:
    from opencrab.config import Settings
    from opencrab.stores import factory
    from opencrab.stores._legacy_data import UnmigratedDataError

    class _Vectors:
        available = True
        closed = 0
        rows = 0

        def count(self) -> int:
            return self.rows

        def close(self) -> None:
            self.closed += 1

    vectors = _Vectors()
    monkeypatch.setattr(factory, "make_vector_store", lambda settings: vectors)
    _chroma_catalog(tmp_path, rows=1)
    settings = Settings(LOCAL_DATA_DIR=str(tmp_path), VECTOR_BACKEND="pgvector", POSTGRES_URL=_UNREACHABLE_PG_URL)
    with pytest.raises(UnmigratedDataError, match="docs/migrations.md section 6"):
        factory.make_graph_store(settings)
    assert [p.name for p in tmp_path.iterdir()] == ["chroma"]
    vectors.rows = 1
    factory.make_graph_store(settings).close()
    assert vectors.closed == 2


@pytest.mark.parametrize("shape", ["empty_folder", "empty_catalog"])
def test_chroma_folder_without_vectors_starts(tmp_path, shape) -> None:
    """Chroma는 여는 것만으로 폴더와 빈 카탈로그를 남긴다. 그 흔적은 데이터가 아니다."""
    from opencrab.stores.factory import make_graph_store

    if shape == "empty_folder":
        (tmp_path / "chroma").mkdir()
    else:
        _chroma_catalog(tmp_path, rows=0)
    store = make_graph_store(_local_settings(tmp_path))
    try:
        assert store.available
    finally:
        store.close()


@pytest.mark.parametrize("renamed", [False, True], ids=["same_name", "other_case"])
def test_chroma_vectors_next_to_a_filled_vector_store_start(tmp_path, mock_embedding, renamed) -> None:
    """SQLite는 표 이름의 대소문자를 가리지 않으므로 철자만 바꾼 설정도 같은 벡터를 읽는다."""
    from opencrab.stores.factory import make_graph_store, make_vector_store

    vectors = make_vector_store(_local_settings(tmp_path))
    vectors.upsert_texts(texts=["moved"], metadatas=[{"pack_id": "p"}], ids=["v0"])
    vectors.close()
    _chroma_catalog(tmp_path, rows=1)
    settings = _local_settings(tmp_path)
    if renamed:
        settings.vector_collection = settings.vector_collection.upper()
    store = make_graph_store(settings)
    try:
        assert store.available
    finally:
        store.close()


@pytest.mark.parametrize(
    ("content", "filled", "warns"),
    [('{"a": {"node_id": "a"}}', False, True), ("{}", False, False), ('{"a": {"node_id": "a"}}', True, False)],
    ids=["unread_rows", "empty_json", "store_has_rows"],
)
def test_unread_json_documents_warn_but_do_not_stop(tmp_path, caplog, content, filled, warns) -> None:
    from opencrab.stores.factory import make_doc_store

    if filled:
        store = make_doc_store(_local_settings(tmp_path))
        store.upsert_source("s1", "text", {})
        store.close()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "nodes.json").write_text(content, encoding="utf-8")
    with caplog.at_level("WARNING"):
        store = make_doc_store(_local_settings(tmp_path))
    try:
        assert store.available
        assert ("JSON documents that the service does not read" in caplog.text) is warns
    finally:
        store.close()


def test_factory_local_returns_local_graph_store(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_graph_store
    from opencrab.stores.local_graph_store import LocalGraphStore

    settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(tmp_path))
    store = make_graph_store(settings)
    assert isinstance(store, LocalGraphStore)


def test_factory_local_uses_graph_db_file(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_graph_store

    settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(tmp_path))
    store = make_graph_store(settings)
    assert store._db_path == str(tmp_path / "graph.db")


# ---------------------------------------------------------------------------
# storage_mode == "pg" — 4-store type mapping (no live PG connection required).
#
# All three PG store constructors (PGGraphStore/PgDocStore/PgVectorStore)
# attempt a connection in __init__ but degrade gracefully (available=False)
# instead of raising when the DSN is unreachable — same pattern as
# SqliteVecStore. An unreachable port (127.0.0.1:1) keeps these
# tests fast and connection-free; real-connection CRUD parity is covered by
# tests/test_pg_graph_doc_parity.py and tests/test_store_concurrency.py,
# gated on OPENCRAB_PG_TEST_URL.
# ---------------------------------------------------------------------------

_UNREACHABLE_PG_URL = "postgresql://opencrab:opencrab@127.0.0.1:1/opencrab"


def test_settings_pg_is_local_false() -> None:
    """pg is a separate branch from the local SQLite mode."""
    from opencrab.config import Settings

    s = Settings(STORAGE_MODE="pg")
    assert s.is_local is False


def test_settings_pg_resolves_pgvector() -> None:
    from opencrab.config import Settings

    s = Settings(STORAGE_MODE="pg")
    assert s.vector_backend_resolved == "pgvector"


def test_factory_pg_returns_pg_graph_store(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_graph_store
    from opencrab.stores.pg_graph_store import PGGraphStore

    settings = Settings(
        STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL
    )
    store = make_graph_store(settings)
    try:
        assert isinstance(store, PGGraphStore)
    finally:
        store.close()


def test_factory_pg_returns_pg_doc_store(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_doc_store
    from opencrab.stores.pg_doc_store import PgDocStore

    settings = Settings(
        STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL
    )
    store = make_doc_store(settings)
    try:
        assert isinstance(store, PgDocStore)
    finally:
        store.close()


def test_factory_pg_returns_pg_vector_store(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_vector_store
    from opencrab.stores.pg_vector_store import PgVectorStore

    settings = Settings(
        STORAGE_MODE="pg",
        EMBEDDING_BACKEND="openai",
        LOCAL_DATA_DIR=str(tmp_path),
        POSTGRES_URL=_UNREACHABLE_PG_URL,
    )
    store = make_vector_store(settings)
    try:
        assert isinstance(store, PgVectorStore)
    finally:
        store.close()


def test_factory_pg_sql_store_uses_postgres_url(tmp_path) -> None:
    from opencrab.config import Settings
    from opencrab.stores.factory import make_sql_store

    settings = Settings(
        STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL
    )
    store = make_sql_store(settings)
    assert "postgresql" in store._url


def test_factory_pg_sql_uses_shared_engine_without_dispose(tmp_path, monkeypatch) -> None:
    from sqlalchemy import create_engine

    from opencrab.config import Settings
    from opencrab.stores import factory

    engine = create_engine(_UNREACHABLE_PG_URL.replace("postgresql://", "postgresql+psycopg2://"))
    disposed = []
    monkeypatch.setattr(factory, "_get_pg_engine", lambda _url: engine)
    monkeypatch.setattr(engine, "dispose", lambda: disposed.append(True))
    settings = Settings(STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL)
    store = factory.make_sql_store(settings)
    try:
        assert store._engine is engine
    finally:
        store.close()
    assert not disposed


def test_sqlstore_rejects_engine_for_a_different_database(tmp_path) -> None:
    from sqlalchemy import create_engine

    from opencrab.stores.sql_store import SQLStore

    engine = create_engine("sqlite:///:memory:")
    with pytest.raises(ValueError, match="engine"):
        SQLStore("postgresql://test:test@127.0.0.1:1/test", engine=engine)


def test_factory_pg_graph_and_doc_share_engine(tmp_path) -> None:
    """graph/doc/vector share one SQLAlchemy engine (one connection pool)
    per POSTGRES_URL via factory._get_pg_engine's lru_cache."""
    from opencrab.config import Settings
    from opencrab.stores.factory import make_doc_store, make_graph_store

    settings = Settings(
        STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=_UNREACHABLE_PG_URL
    )
    graph_store = make_graph_store(settings)
    doc_store = make_doc_store(settings)
    try:
        assert graph_store._engine is doc_store._engine
    finally:
        graph_store.close()
        doc_store.close()
