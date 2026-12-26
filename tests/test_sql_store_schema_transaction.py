"""SQLite에서 SQL 저장소의 스키마는 한 트랜잭션으로 만든다(#1259)."""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import threading

import pytest
from sqlalchemy import create_engine

from opencrab.stores import sql_store
from opencrab.stores.sql_store import SQLStore

# packs의 세 열이 생기기 전의 표. 정적 DDL은 이 표를 그대로 두고 이관이 열을 더한다.
_LEGACY_PACKS = (
    "CREATE TABLE packs (pack_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
    "visibility TEXT NOT NULL DEFAULT 'private', title TEXT, description TEXT, "
    "forked_from TEXT, created_at TEXT, updated_at TEXT)"
)


def _open(path, **kwargs) -> bool:
    store = SQLStore(f"sqlite:///{path}", **kwargs)
    try:
        return store.available
    finally:
        store.close()


def _schema(path) -> set[tuple]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return set(conn.execute("SELECT type, name, sql FROM sqlite_master"))


def _rows(path) -> list[tuple]:
    """옛 표에 있던 행. 새 파일이면 표가 없다."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'packs'").fetchone():
            return []
        return conn.execute("SELECT pack_id, owner_id FROM packs").fetchall()


def _writes(path) -> int:
    """파일 머리의 변경 횟수. 롤백 저널에서 쓰기 트랜잭션이 커밋될 때마다 하나씩 는다."""
    return int.from_bytes(path.read_bytes()[24:28], "big")


@pytest.fixture(params=["new", "legacy", "only_columns"])
def db(tmp_path, request):
    """새 파일, 옛 ``packs`` 하나만 있는 파일, 나머지 표는 다 있고 ``packs``의 열만 빠진 파일."""
    path = tmp_path / "opencrab.db"
    path.touch()
    if request.param == "only_columns":
        assert _open(path)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE packs")
    if request.param != "new":
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute(_LEGACY_PACKS)
            conn.execute("INSERT INTO packs (pack_id, owner_id) VALUES ('kept', 'owner')")
            conn.commit()
    return path


def test_the_first_open_commits_once(db):
    before = _writes(db) if db.stat().st_size else 0
    assert _open(db)
    assert _writes(db) == before + 1
    assert _open(db)
    assert _writes(db) == before + 1


def test_a_failed_step_leaves_the_file_as_it_was(db, monkeypatch):
    before = _schema(db), _rows(db)
    with monkeypatch.context() as patch:
        def fail(self, conn):
            raise RuntimeError("stopped before the last step")

        patch.setattr(SQLStore, "_migrate_packs_ingested_at", fail)
        assert not _open(db)
    assert (_schema(db), _rows(db)) == before
    assert _open(db)
    assert {"ontology_nodes", "packs", "idx_packs_status", "idx_packs_one_default"} <= {row[1] for row in _schema(db)}


def test_a_failed_commit_leaves_the_file_and_the_connection_clean(db):
    """읽는 연결이 남아 있으면 롤백 저널의 COMMIT이 실패한다. 풀에 돌아간 연결이 잠금을 쥐면 안 된다."""
    before = _schema(db), _rows(db)
    url = f"sqlite:///{db}"
    engine = create_engine(url, connect_args={"timeout": 0})
    try:
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_master").fetchall()
            assert not _open(db, engine=engine)
            with engine.connect() as conn:
                assert not conn.connection.driver_connection.in_transaction
            with contextlib.closing(sqlite3.connect(db, isolation_level=None, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("ROLLBACK")
        assert (_schema(db), _rows(db)) == before
        assert _open(db, engine=engine)
        assert _rows(db) == before[1]
    finally:
        engine.dispose()


@pytest.mark.parametrize("rebuilt", [None, "CREATE INDEX IDX_packs_status ON packs(status)"])
def test_a_complete_schema_opens_while_another_connection_writes(db, rebuilt):
    """색인의 원문이나 이름의 대소문자만 다른 파일도 빠진 것이 없으므로 쓰기 잠금을 기다리지 않는다."""
    assert _open(db)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as writer:
        if rebuilt:
            writer.execute("DROP INDEX idx_packs_status")
            writer.execute(rebuilt)
        writer.execute("BEGIN IMMEDIATE")
        assert _open(db)
        writer.execute("ROLLBACK")


def test_first_opens_that_do_not_share_the_write_lock_all_succeed(db, tmp_path, monkeypatch):
    """``write.lock``을 모르는 연결과 겨뤄도 열을 두 번 더하거나 반쪽을 보지 않는다."""
    expected_db = tmp_path / "expected.db"
    shutil.copy(db, expected_db)
    assert _open(expected_db)
    monkeypatch.setattr(sql_store, "write_lock_for_store", lambda *_args, **_kw: contextlib.nullcontext())
    judged, opened, lacks = threading.Barrier(4, timeout=60), [], SQLStore._lacks_schema_parts

    def judge_together(conn) -> bool:
        result = lacks(conn)
        judged.wait()
        return result

    monkeypatch.setattr(SQLStore, "_lacks_schema_parts", staticmethod(judge_together))
    threads = [threading.Thread(target=lambda: opened.append(_open(db))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert opened == [True] * 4
    assert (_schema(db), _rows(db)) == (_schema(expected_db), _rows(expected_db))
