"""Tests for make_vector_store() backend dispatch (VECTOR_BACKEND).

Verifies the backend option is wired correctly, and that an unset option
follows the storage mode. See docs/vector-backends.md section 2 and config.py
(vector_backend / vector_backend_resolved).
"""

from __future__ import annotations

import pytest


def test_unset_local_openai_resolves_sqlite_vec(tmp_path) -> None:
    """VECTOR_BACKEND 미설정 + sqlite 모드 + EMBEDDING_BACKEND=openai → sqlite-vec."""
    pytest.importorskip("sqlite_vec")
    from opencrab.config import Settings
    from opencrab.stores.factory import make_vector_store
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    settings = Settings(
        STORAGE_MODE="sqlite",
        EMBEDDING_BACKEND="openai",
        LOCAL_DATA_DIR=str(tmp_path),
    )
    assert settings.vector_backend == ""
    assert settings.vector_backend_resolved == "sqlite-vec"
    store = make_vector_store(settings)
    try:
        assert isinstance(store, SqliteVecStore)
    finally:
        store.close()


def test_sqlite_vec_backend(tmp_path) -> None:
    pytest.importorskip("sqlite_vec")
    from opencrab.config import Settings
    from opencrab.stores.factory import make_vector_store
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    settings = Settings(
        VECTOR_BACKEND="sqlite-vec",
        EMBEDDING_BACKEND="openai",  # sqlite-vec requires the KURE (openai) EF
        LOCAL_DATA_DIR=str(tmp_path),
    )
    store = make_vector_store(settings)
    try:
        assert isinstance(store, SqliteVecStore)
        assert store.available is True
        assert store._dim == settings.embed_dim
        # vec0 db file lives under LOCAL_DATA_DIR (single-backup guarantee)
        assert store._db_path.endswith(settings.vector_db_file)
    finally:
        store.close()


def test_pgvector_backend_instantiates_without_live_connection(tmp_path) -> None:
    """VECTOR_BACKEND=pgvector 는 이제 구현되어 PgVectorStore 를 반환한다.

    PgVectorStore.__init__ 은 연결을 시도하지만 실패해도 raise 하지 않고
    available=False 로 떨어진다(pg_vector_store.py의 가용성/폴백 가드,
    SqliteVecStore와 동일 패턴) — 그래서 실제 PG 서버 없이도
    인스턴스화가 가능하다(no-live-connection 게이트, OPENCRAB_PG_TEST_URL 불필요).
    """
    from opencrab.config import Settings
    from opencrab.stores.factory import make_vector_store
    from opencrab.stores.pg_vector_store import PgVectorStore

    settings = Settings(
        VECTOR_BACKEND="pgvector",
        EMBEDDING_BACKEND="openai",
        LOCAL_DATA_DIR=str(tmp_path),
        POSTGRES_URL="postgresql://opencrab:opencrab@127.0.0.1:1/opencrab",  # unreachable on purpose
    )
    store = make_vector_store(settings)
    try:
        assert isinstance(store, PgVectorStore)
        assert store.available is False  # unreachable DSN -> graceful degrade, no raise
    finally:
        store.close()


def test_unknown_backend_raises(tmp_path) -> None:
    from opencrab.config import Settings

    with pytest.raises(ValueError, match="sqlite-vec"):
        Settings(VECTOR_BACKEND="bogus", LOCAL_DATA_DIR=str(tmp_path))
