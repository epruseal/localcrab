"""SQLite에서 SQL 저장소의 스키마는 한 트랜잭션으로 만든다(#1259)."""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import threading

import pytest
import sqlalchemy

from opencrab.stores import sql_store
from opencrab.stores.sql_store import SQLStore

# packs의 세 열이 생기기 전의 표. 정적 DDL은 이 표를 그대로 두고 이관이 열을 더한다.
_LEGACY_PACKS = (
    "CREATE TABLE packs (pack_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
    "visibility TEXT NOT NULL DEFAULT 'private', title TEXT, description TEXT, "
    "forked_from TEXT, created_at TEXT, updated_at TEXT)"
)
_ROW = "INSERT INTO packs (pack_id, owner_id) VALUES ('kept', 'owner')"
# 다 있는 파일에서 빼는 것. 없으면 옛 packs 하나만 있는 파일이나 새 파일이다.
_MISSING = {
    "new": None,
    "legacy": None,
    "columns": ["DROP TABLE packs", _LEGACY_PACKS, _ROW],
    "one_column": [_ROW, "ALTER TABLE packs DROP COLUMN ingested_at"],
    "indexes": [_ROW, *(f"DROP INDEX idx_packs_{name}" for name in ("owner", "visibility", "one_default", "status"))],
}


def _open(path, **kwargs) -> bool:
    store = SQLStore(f"sqlite:///{path}", **kwargs)
    try:
        return store.available
    finally:
        store.close()


def _run(path, *statements: str) -> None:
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        for statement in statements:
            conn.execute(statement)


def _content(path) -> tuple[list, list]:
    """스키마의 원문과, 처음부터 있던 행. 새 파일에는 표가 없다."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        rows = conn.execute("SELECT pack_id, owner_id FROM packs").fetchall() if ("packs" in {r[1] for r in schema}) else []
    return schema, rows


def _writes(path) -> int:
    """파일 머리의 변경 횟수. 롤백 저널에서 쓰기 트랜잭션이 커밋될 때마다 하나씩 는다."""
    return int.from_bytes(path.read_bytes()[24:28], "big")


@pytest.fixture(params=_MISSING)
def db(tmp_path, request):
    path = tmp_path / "opencrab.db"
    path.touch()
    if request.param == "legacy":
        _run(path, _LEGACY_PACKS, _ROW)
    elif request.param != "new":
        assert _open(path)
        _run(path, *_MISSING[request.param])
    return path


@pytest.fixture
def expected(db, tmp_path, monkeypatch):
    """같은 파일을 트랜잭션 없이 문장마다 커밋해 연 결과. 예전의 길이다."""
    path = tmp_path / "expected.db"
    shutil.copy(db, path)
    with monkeypatch.context() as patch:
        patch.setattr(SQLStore, "_lacks_schema_parts", staticmethod(lambda conn: False))
        assert _open(path)
    return _content(path)


def test_the_first_open_commits_once(db, expected):
    before = _writes(db)
    assert _open(db)
    assert _content(db) == expected
    assert _writes(db) == before + 1
    assert _open(db)
    assert _writes(db) == before + 1


def test_a_failed_step_leaves_the_file_as_it_was(db, expected, monkeypatch):
    before = _content(db)
    with monkeypatch.context() as patch:
        def fail(self, conn):
            raise RuntimeError("stopped before the last step")

        patch.setattr(SQLStore, "_migrate_packs_ingested_at", fail)
        assert not _open(db)
    assert _content(db) == before
    assert _open(db)
    assert _content(db) == expected


def test_a_failed_commit_leaves_the_file_and_the_connection_clean(db, expected, monkeypatch):
    """읽는 연결이 남아 있으면 롤백 저널의 COMMIT이 실패한다. 풀에 돌아간 연결이 잠금을 쥐면 안 된다."""
    before = _content(db)
    create_engine = sqlalchemy.create_engine
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda url, connect_args, **kw: create_engine(
        url, connect_args={**connect_args, "timeout": 0}, **kw))
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_master").fetchall()
        store = SQLStore(f"sqlite:///{db}")
        try:
            assert not store.available
            with store._engine.connect() as conn:
                assert not conn.connection.driver_connection.in_transaction
            with contextlib.closing(sqlite3.connect(db, isolation_level=None, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("ROLLBACK")
        finally:
            store.close()
    assert _content(db) == before
    assert _open(db)
    assert _content(db) == expected


@pytest.mark.parametrize("changes", [
    [],
    ["DROP INDEX idx_packs_status", "CREATE INDEX IDX_packs_status ON packs(status)"],
    ["ALTER TABLE packs RENAME COLUMN ingested_at TO INGESTED_AT"],
], ids=["same", "index_text", "column_case"])
def test_a_complete_schema_opens_while_another_connection_writes(tmp_path, changes):
    """색인의 원문이나 이름의 대소문자만 다른 파일도 빠진 것이 없으므로 쓰기 잠금을 기다리지 않는다."""
    path = tmp_path / "opencrab.db"
    assert _open(path)
    _run(path, *changes)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert _open(path)
        writer.execute("ROLLBACK")


def test_a_name_of_another_kind_does_not_count(tmp_path):
    """SQLite는 표나 색인과 이름이 같은 트리거를 허용한다. 그 이름만 보고 다 있다고 하면 반쪽이 남는다."""
    path = tmp_path / "opencrab.db"
    assert _open(path)
    _run(path, "DROP TABLE ontology_edges", "DROP INDEX idx_packs_status",
         "CREATE TRIGGER ontology_edges AFTER INSERT ON packs BEGIN SELECT 1; END",
         "CREATE TRIGGER idx_packs_status AFTER INSERT ON packs BEGIN SELECT 1; END")
    before = _writes(path)
    assert _open(path)
    assert _writes(path) == before + 1


def test_a_missing_part_waits_for_the_writer(tmp_path):
    """읽고 나서 쓰기로 올리면 다른 쓰기가 있을 때 기다리지 않고 실패한다. 쓰기 잠금을 먼저 잡아야 한다."""
    path = tmp_path / "opencrab.db"
    assert _open(path)
    _run(path, "DROP INDEX idx_packs_status")
    with contextlib.closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        release = threading.Timer(0.3, writer.execute, ["ROLLBACK"])
        release.start()
        assert _open(path)
        release.join()


def test_an_engine_of_the_caller_keeps_its_own_transactions(tmp_path):
    """주입한 엔진이 스스로 BEGIN을 보내면 하나 더 보낼 수 없다."""
    url = f"sqlite:///{tmp_path / 'opencrab.db'}"
    engine = sqlalchemy.create_engine(url)
    sqlalchemy.event.listen(engine, "begin", lambda conn: conn.exec_driver_sql("BEGIN"))
    try:
        assert _open(tmp_path / "opencrab.db", engine=engine)
    finally:
        engine.dispose()


def test_first_opens_that_do_not_share_the_write_lock_all_succeed(db, expected, monkeypatch):
    """``write.lock``을 모르는 연결과 겨뤄도 열을 두 번 더하거나 반쪽을 보지 않는다."""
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
    assert _content(db) == expected
