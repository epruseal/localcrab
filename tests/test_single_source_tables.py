"""#954: 원본 표가 없어진 게시 단일 DB를 빈 표로 열지 않고 거부하는지 확인한다.

합성 게시 root는 tests/test_factory_single_file.py의 보조 함수를 재사용한다. 결속 파일이 절대경로를 담으므로
root를 복사하지 않고, 표마다 원래 바이트를 되돌려 같은 root를 다시 쓴다.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
import sqlite_vec
from click.testing import CliRunner

from opencrab.stores._source_tables import (
    PUBLISHED_SOURCE_TABLES,
    REQUIRED_SOURCE_TABLES,
    VECTOR_TABLE_LABEL,
    SourceTablesMissingError,
    missing_source_tables,
)
from tests.test_factory_single_file import (
    _assert_lock_free,
    _authorized_and_pointed,
    _authorized_root,
    _close_all,
    _make_four,
    _open_entries,
    _single_env,
    _single_settings,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물이며 시험이 레지스트리를 받는다)
)
from tests.test_single_backup import _backup, _set_dirs, _staging_dirs

_ISSUE_TABLES = ("doc_nodes", "doc_sources", "packs", "graph_nodes", "graph_edges")
_DELETE_TABLES = ("pack_delete_active", "pack_delete_operations")
_VEC_DDL = "CREATE VIRTUAL TABLE vectors_kure USING vec0(node_id TEXT PRIMARY KEY, embedding float[4])"


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _drop(root: Path, *tables: str) -> None:
    conn = _connect(root / "single.db")
    try:
        for table in tables:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _schema(root: Path) -> list[tuple]:
    conn = sqlite3.connect((root / "single.db").as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    finally:
        conn.close()


def _tables(root: Path) -> set[str]:
    return {row[1] for row in _schema(root) if row[0] == "table"}


def _vector_table(root: Path) -> str:
    from opencrab.stores.sqlite_vec_store import _is_vec0

    return next(row[1] for row in _schema(root) if row[0] == "table" and _is_vec0(row[3]))


class _Rewind:
    """게시 직후의 single.db 바이트를 기억해 되돌린다. 파일의 inode는 그대로다."""

    def __init__(self, root: Path) -> None:
        self.path = root / "single.db"
        self.raw = self.path.read_bytes()

    def __call__(self) -> None:
        for suffix in ("-wal", "-shm"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)
        self.path.write_bytes(self.raw)


def _forget_in_manifest(root: Path, *tables: str) -> None:
    """게시 때 그 표들이 없었던 root로 바꾼다. manifest를 고치고 대장과 표식의 결속을 다시 맞춘다."""
    path = root / "manifest.json"
    manifest = json.loads(path.read_bytes())
    for table in tables:
        del manifest["tables"][table]
    raw = json.dumps(manifest, sort_keys=True).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    for name in ("ledger.json", "marker.json"):
        item = json.loads((root / name).read_bytes())
        (root / name).write_text(json.dumps({**item, "manifest_digest": digest}))


def _openers(settings) -> dict:
    from opencrab.stores import factory

    def hold():
        with factory.hold_single_file(settings):
            pass

    return {
        "graph": lambda: factory.make_graph_store(settings),
        "vector": lambda: factory.make_vector_store(settings),
        "doc": lambda: factory.make_doc_store(settings),
        "sql": lambda: factory.make_sql_store(settings),
        "auth": lambda: factory.make_auth_sql_store(settings),
        "hold": hold,
    }


# ---------------------------------------------------------------------------
# 판정 함수
# ---------------------------------------------------------------------------


def _rows(*names: str) -> list[tuple[str, str]]:
    return [(name, f"CREATE TABLE {name} (x)") for name in names]


def test_missing_source_tables_rules():
    published = {"tables": dict.fromkeys((*REQUIRED_SOURCE_TABLES, *PUBLISHED_SOURCE_TABLES), 1)}
    full = _rows(*REQUIRED_SOURCE_TABLES, *PUBLISHED_SOURCE_TABLES)
    assert missing_source_tables(full, published) == ()
    for name in (*REQUIRED_SOURCE_TABLES, *PUBLISHED_SOURCE_TABLES):
        assert missing_source_tables([row for row in full if row[0] != name], published) == (name,)

    required = _rows(*REQUIRED_SOURCE_TABLES)
    # 게시 때 없던 조건부 표와 파생 표와 모르는 표는 유실이 아니다.
    assert missing_source_tables(required, {"tables": {"doc_sources_fts_data": 1, "doc_nodes_bm25_meta": 1,
                                                       "billing_events": 1, "someone_elses": 1}}) == ()
    # 고정 필수 표는 manifest가 몰라도 확인한다.
    for manifest in ({}, {"tables": None}, {"tables": []}, {"tables": {}}):
        assert missing_source_tables(required, manifest) == ()
        assert missing_source_tables(required[1:], manifest) == (REQUIRED_SOURCE_TABLES[0],)
    # SQLite 이름 비교처럼 ASCII 대소문자를 가리지 않는다.
    assert missing_source_tables([(name.upper(), sql) for name, sql in full], published) == ()


def test_missing_source_tables_vector_rule():
    required = _rows(*REQUIRED_SOURCE_TABLES)
    shadows = dict.fromkeys(("vectors_kure_chunks", "vectors_kure_rowids", "vectors_kure_vector_chunks00"), 1)
    published = {"tables": shadows}
    assert missing_source_tables(required, published) == (VECTOR_TABLE_LABEL,)
    # 이름이 다른 vec0 표가 있으면 벡터 저장소의 기존 보호가 맡는다.
    assert missing_source_tables([*required, ("other", _VEC_DDL.replace("vectors_kure", "other"))], published) == ()
    # 이름만 같은 일반 표는 벡터 표가 아니다.
    assert missing_source_tables([*required, *_rows("vectors_kure")], published) == (VECTOR_TABLE_LABEL,)
    assert missing_source_tables(required, {"tables": {}}) == ()
    # 그림자 표 이름과 끝만 같은 일반 표가 게시 때 있었어도 벡터 유실이 아니다.
    assert missing_source_tables(required, {"tables": {"notes_vector_chunks00": 1}}) == ()


def test_required_tables_are_what_opening_the_stores_creates(tmp_path):
    """고정 필수 표는 새 저장소를 여는 것만으로 모두 생긴다. 그러지 않는 표를 넣으면 정상 DB를 거부한다."""
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore

    stores = [LocalGraphStore(str(tmp_path / "graph.db")), LocalSQLDocStore(str(tmp_path / "doc.db")),
              SQLStore(f"sqlite:///{tmp_path / 'sql.db'}")]
    _close_all(stores)
    names: set[str] = set()
    for file in ("graph.db", "doc.db", "sql.db"):
        conn = sqlite3.connect(tmp_path / file)
        names |= {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
    assert set(REQUIRED_SOURCE_TABLES) <= names
    assert not set(REQUIRED_SOURCE_TABLES) & set(PUBLISHED_SOURCE_TABLES)


# ---------------------------------------------------------------------------
# 열기 거부
# ---------------------------------------------------------------------------


def test_every_opener_refuses_and_keeps_the_schema(tmp_path, monkeypatch, single_registry):  # noqa: F811
    """받아들임 기준: 원본 표를 하나씩 지운 DB를 모든 여는 길이 거부하고 스키마와 파일 이름이 그대로다."""
    from opencrab.stores._single_file import SingleFileUnavailableError

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    rewind = _Rewind(built.root)
    vector = _vector_table(built.root)
    published = json.loads((built.root / "manifest.json").read_bytes())["tables"]
    conditional = [name for name in PUBLISHED_SOURCE_TABLES if name in published]
    assert set(_ISSUE_TABLES) <= set(REQUIRED_SOURCE_TABLES) and set(_DELETE_TABLES) <= set(conditional)
    names = sorted(os.listdir(built.root))

    for table in (*REQUIRED_SOURCE_TABLES, *conditional, vector):
        rewind()
        _drop(built.root, table)
        before = _schema(built.root)
        label = VECTOR_TABLE_LABEL if table == vector else table
        for opener, open_store in _openers(settings).items():
            with pytest.raises((SourceTablesMissingError, SingleFileUnavailableError)) as info:
                open_store()
            message = str(info.value)
            assert f"lost source tables: {label}." in message, (table, opener, message)
            assert "single_restore" in message and str(built.root) not in message
            assert _open_entries(single_registry) == [], (table, opener)
        assert _schema(built.root) == before, table
        assert set(os.listdir(built.root)) <= {*names, "single.db-wal", "single.db-shm"}, table
    _assert_lock_free(built.root)

    rewind()
    _close_all(_make_four(settings))


def test_reused_shared_file_is_checked_again(tmp_path, monkeypatch, single_registry):  # noqa: F811
    """열린 공유 객체를 다시 쓸 때도 거부한다. 먼저 연 소유자는 그대로 쓰고, 닫으면 잠금이 풀린다."""
    from opencrab.stores import factory
    from opencrab.stores._single_file import SingleFileUnavailableError

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    rewind = _Rewind(built.root)
    vector = _vector_table(built.root)
    for table in (*REQUIRED_SOURCE_TABLES, "doc_source_integrity", *_DELETE_TABLES, vector):
        rewind()
        holder = factory.make_auth_sql_store(settings)
        try:
            shared = holder.shared_file
            for open_store in _openers(settings).values():  # 정상 DB에서는 같은 객체를 다시 쓴다
                store = open_store()
                assert _open_entries(single_registry) == [shared]
                if store is not None:
                    store.close()
            users = list(shared._users)
            _drop(built.root, table)
            before = _schema(built.root)
            label = VECTOR_TABLE_LABEL if table == vector else table
            for opener, open_store in _openers(settings).items():
                with pytest.raises((SourceTablesMissingError, SingleFileUnavailableError)) as info:
                    open_store()
                assert f"lost source tables: {label}." in str(info.value), (table, opener)
                assert shared._users == users and not shared._closed, (table, opener)
            assert _schema(built.root) == before, table
            assert shared.connection().execute("SELECT 1").fetchone()[0] == 1
        finally:
            holder.close()
        assert _open_entries(single_registry) == [], table
        with pytest.raises(SourceTablesMissingError):
            factory.make_doc_store(settings)
        assert _schema(built.root) == before, table
    _assert_lock_free(built.root)


def test_refused_reuse_releases_the_last_owner(tmp_path, monkeypatch, single_registry):  # noqa: F811
    """확인하는 동안 먼저 연 소유자가 닫히면 거부하는 쪽이 공유 객체를 닫는다."""
    from opencrab.stores import factory
    from opencrab.stores._single_file import SharedSqliteFile

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    holder = factory.make_auth_sql_store(settings)
    shared = holder.shared_file
    _drop(built.root, "packs")
    real = SharedSqliteFile.require_source_tables

    def close_holder_first(self, conn=None):
        holder.close()
        assert not self._closed
        return real(self, conn)

    monkeypatch.setattr(SharedSqliteFile, "require_source_tables", close_holder_first)
    with pytest.raises(SourceTablesMissingError, match="packs"):
        factory.make_doc_store(settings)
    assert shared._closed and shared._users == []
    _assert_lock_free(built.root)


def test_message_names_every_missing_table(tmp_path, monkeypatch):
    from opencrab.stores import factory

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _drop(built.root, "users", "doc_nodes", _vector_table(built.root))
    with pytest.raises(SourceTablesMissingError) as info:
        factory.make_sql_store(_single_settings(built.root))
    assert info.value.tables == ("doc_nodes", "users", VECTOR_TABLE_LABEL)


def test_required_table_unknown_to_the_manifest_is_refused(tmp_path, monkeypatch):
    """게시 때 없던 고정 필수 표도 거부한다. 첫 열기가 만든 뒤 잃은 표를 manifest만으로는 찾지 못한다."""
    from opencrab.stores import factory

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _forget_in_manifest(built.root, "doc_nodes")
    settings = _single_settings(built.root)
    _close_all([factory.make_doc_store(settings)])
    _drop(built.root, "doc_nodes")
    with pytest.raises(SourceTablesMissingError, match="doc_nodes"):
        factory.make_doc_store(settings)
    assert "doc_nodes" not in _tables(built.root)


def test_table_added_after_publication_is_created(tmp_path, monkeypatch):
    """이전 판본의 단일 DB: 게시 때 없던 조건부 표는 전과 같이 열면서 만든다."""
    from opencrab.stores import factory

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _forget_in_manifest(built.root, "doc_source_integrity")
    _drop(built.root, "doc_source_integrity")
    docs = factory.make_doc_store(_single_settings(built.root))
    try:
        assert docs.available
        assert docs.get_source("src1")["text"] == "source text one"
    finally:
        docs.close()
    assert "doc_source_integrity" in _tables(built.root)


def test_derived_tables_may_be_missing(tmp_path, monkeypatch):
    """파생 표만 없는 DB는 전과 같이 열리고 원본을 읽는다."""
    from opencrab.stores._node_bm25_sqlite import DOCS, META, PENDING, STATS

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    derived = [name for name in ("doc_sources_fts", META, STATS, DOCS, PENDING) if name in _tables(built.root)]
    assert "doc_sources_fts" in derived and META in derived
    conn = _connect(built.root / "single.db")
    try:
        # 파생 표를 고치는 트리거를 함께 지운다. 남기면 원본 쓰기가 없는 표를 가리킨다.
        for (name, sql) in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'").fetchall():
            if any(table in sql for table in derived):
                conn.execute(f"DROP TRIGGER {name}")
        for table in derived:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    finally:
        conn.close()
    stores = _make_four(_single_settings(built.root))
    try:
        assert all(store.available for store in stores)
        assert stores[1].get_source("src1")["text"] == "source text one"
    finally:
        _close_all(stores)


def test_first_vector_table_is_still_created(tmp_path, monkeypatch):
    """게시 때 벡터 표가 없던 DB는 전과 같이 첫 벡터 표를 만든다."""
    from opencrab.stores import factory

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    vector = _vector_table(built.root)
    published = json.loads((built.root / "manifest.json").read_bytes())["tables"]
    _forget_in_manifest(built.root, *(name for name in published if name.startswith(vector)))
    _drop(built.root, vector)
    vec = factory.make_vector_store(_single_settings(built.root))
    try:
        assert vec.available
    finally:
        vec.close()
    assert _vector_table(built.root) == vector


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("args", [["status"], ["serve"], ["versions", "verify"]], ids=" ".join)
def test_cli_reports_the_missing_table(tmp_path, monkeypatch, args):
    from opencrab.cli import main

    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    _drop(built.root, "doc_nodes")
    before = _schema(built.root)
    result = CliRunner().invoke(main, args)
    output = " ".join((result.output + result.stderr).split())
    assert result.exit_code == 1, (result.exit_code, output, result.exception)
    assert isinstance(result.exception, SystemExit), result.exception
    assert "doc_nodes" in output, output
    assert _schema(built.root) == before


@pytest.mark.parametrize("surface", ["mcp", "rest"])
def test_http_startup_stops(tmp_path, monkeypatch, surface):
    """두 HTTP 서버의 기동 단계가 표 이름을 담은 오류로 끝난다."""
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    _drop(built.root, "graph_edges")
    before = _schema(built.root)
    if surface == "mcp":
        from opencrab.mcp.http_app import create_app

        app = create_app()
    else:
        from apps.api.main import app

    async def start() -> None:
        async with app.router.lifespan_context(app):
            pytest.fail("the server started on a damaged database")

    with pytest.raises(RuntimeError, match="lost source tables: graph_edges"):
        asyncio.run(start())
    assert _schema(built.root) == before


def test_http_first_tool_call_refuses_after_authentication(tmp_path, monkeypatch, single_registry):  # noqa: F811
    """인증이 공유 객체를 연 뒤 표가 없어지면, 저장소를 처음 만드는 도구 호출이 빈 표를 만들지 않는다."""
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token
    from opencrab.mcp import tools as tools_pkg
    from opencrab.mcp.http_app import create_app
    from opencrab.stores import factory

    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    sql = factory.make_sql_store(_single_settings(built.root))
    _, secret = issue_token(sql, built.owner, "probe")
    sql.close()
    monkeypatch.setattr(tools_pkg, "_context", {})

    def rpc(client, method, params):
        return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           headers={"Authorization": f"Bearer {secret}"})

    with TestClient(create_app()) as client:
        assert rpc(client, "tools/list", {}).status_code == 200
        assert len(_open_entries(single_registry)) == 1  # 인증이 연 객체를 서버가 쥔다
        _drop(built.root, "doc_nodes")
        before = _schema(built.root)
        body = rpc(client, "tools/call", {"name": "content_pack_list", "arguments": {}}).json()
        assert "error" in body or body["result"].get("isError"), body
        assert _schema(built.root) == before


def test_first_write_refuses_a_table_lost_while_waiting(tmp_path, monkeypatch, single_registry):  # noqa: F811
    """첫 쓰기 도구가 공유 파일을 연 채 write.lock을 기다리는 동안 표가 없어지면 만들지 않고 실패한다."""
    from opencrab.auth import Principal, principal_scope
    from opencrab.locking import write_lock
    from opencrab.mcp import tools as tools_pkg

    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    monkeypatch.setattr(tools_pkg, "_context", {})
    outcome: list = []

    def write():
        try:
            with principal_scope(Principal(user_id=built.owner, is_local=True, disabled=False)):
                outcome.append(tools_pkg.dispatch_tool("ontology_add_node", {
                    "space": "resource", "node_type": "Dataset", "node_id": "after-loss", "properties": {}}))
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)

    writer = threading.Thread(target=write)
    with write_lock(str(built.root)):
        writer.start()
        deadline = time.monotonic() + 60
        while not _open_entries(single_registry) and writer.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _open_entries(single_registry), outcome
        time.sleep(0.2)  # 첫 확인을 지나 write.lock을 기다리게 한다
        assert writer.is_alive(), outcome
        _drop(built.root, "doc_nodes")
        before = _schema(built.root)
    writer.join(90)
    assert not writer.is_alive()
    assert "lost source tables: doc_nodes" in str(outcome[0]), outcome
    assert _schema(built.root) == before


# ---------------------------------------------------------------------------
# 백업과 복원
# ---------------------------------------------------------------------------


def test_backup_refuses_by_default(tmp_path, monkeypatch):
    from opencrab.stores.backup import BackupError

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _drop(built.root, "doc_nodes")
    dest = tmp_path / "bk"
    with pytest.raises(BackupError, match="lost source tables: doc_nodes"):
        _backup(built, dest)
    assert _set_dirs(dest) == [] and _staging_dirs(dest) == []


def test_backup_refuses_a_table_lost_while_waiting(tmp_path, monkeypatch):
    """백업이 첫 확인을 지나 write.lock을 기다리는 동안 표가 없어지면 세트를 게시하지 않는다."""
    from opencrab import locking
    from opencrab.stores.backup import BackupError

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    real = locking.write_lock
    dropped = []

    def lose_a_table_then_lock(*args, **kwargs):
        if not dropped:
            dropped.append(True)
            _drop(built.root, "doc_nodes")
        return real(*args, **kwargs)

    monkeypatch.setattr(locking, "write_lock", lose_a_table_then_lock)
    dest = tmp_path / "bk"
    with pytest.raises(BackupError, match="lost source tables: doc_nodes"):
        _backup(built, dest)
    assert dropped == [True]
    assert _set_dirs(dest) == [] and _staging_dirs(dest) == []


def test_restore_recovers_a_damaged_root(tmp_path, monkeypatch):
    """손상된 root를 표가 모두 있는 세트로 되돌리면 네 저장소가 다시 열린다."""
    from opencrab.stores import single_restore as sr

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    good = _backup(built, tmp_path / "bk").set_dir
    _drop(built.root, "doc_nodes", "users")
    lines: list[str] = []
    assert sr.restore_single(good, settings, apply=True, on_event=lines.append) == sr.RC_OK, lines
    [saved] = built.root.glob("single.db.restore-saved-*")
    conn = sqlite3.connect(saved.as_uri() + "?mode=ro&immutable=1", uri=True)
    kept = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "packs" in kept and not {"doc_nodes", "users"} & kept  # 손상본은 보존 이름으로 남는다
    stores = _make_four(settings)
    try:
        assert stores[1].get_node_doc("space1", "n1") is not None
    finally:
        _close_all(stores)


def test_restore_refuses_a_recovery_set_without_source_tables(tmp_path, monkeypatch):
    """복원용 블록이 있어도 원본 표가 없는 세트(이전 판본이 만든 백업)는 root를 바꾸기 전에 거부한다."""
    from opencrab.stores import single_restore as sr
    from tests.test_single_restore import _rewrite_manifest_hashes, _snapshot

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    set_dir = _backup(built, tmp_path / "bk").set_dir
    conn = _connect(set_dir / "single.db")
    try:
        conn.execute("DROP TABLE doc_nodes")
        conn.commit()
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    _rewrite_manifest_hashes(set_dir)
    before = _snapshot(built.root)
    lines: list[str] = []
    assert sr.restore_single(set_dir, _single_settings(built.root), apply=True, on_event=lines.append) == sr.RC_REFUSED
    assert "doc_nodes" in "\n".join(lines)
    assert _snapshot(built.root) == before


# ---------------------------------------------------------------------------
# 결속 검사를 거치지 않는 측정 도구
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["single", "versioned"])
def test_bench_tools_refuse_a_published_root(tmp_path, monkeypatch, tool):
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _drop(built.root, "doc_nodes")
    before = _schema(built.root)
    with pytest.raises(RuntimeError, match="test copies only"):
        if tool == "single":
            from scripts.bench_single_db import Stores

            Stores("single", built.root, "single.db")
        else:
            from scripts.qa.bench_versioned_search import World

            World(built.root / "single.db", ann=False)
    assert _schema(built.root) == before


def _maintenance(directory, op, monkeypatch, name="single.db"):
    from scripts import bench_single_db

    monkeypatch.setattr(bench_single_db, "check_dirs", lambda *paths: None)
    monkeypatch.setattr(bench_single_db, "machine_state", dict)  # /proc가 없는 플랫폼에서도 DB 동작을 본다.
    return bench_single_db.main(["maintenance", "--op", op, "--layout", "single", "--dir", str(directory),
                                 "--single-name", name, "--min-free-gib", "0"])


@pytest.mark.parametrize("linked", [None, "single.db", "billing.db"])
def test_bench_vacuum_refuses_a_published_root(tmp_path, monkeypatch, linked):
    """#979: 측정 도구의 VACUUM은 DB를 열기 전에 게시 root를 거부한다."""
    from tests.test_single_restore import _snapshot

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    directory = built.root
    if linked:  # 파일 하나만 게시 root로 이어져도 어느 파일도 열지 않는다.
        directory = tmp_path / "copy"
        directory.mkdir()
        sqlite3.connect(directory / "single.db").close()
        (directory / linked).unlink(missing_ok=True)
        (directory / linked).symlink_to(built.root / linked)
    before = _snapshot(built.root)
    with monkeypatch.context() as patch:
        patch.setattr("scripts.bench_single_db.sqlite3.connect",
                      lambda *args, **kwargs: pytest.fail("the published database was opened"))
        with pytest.raises(RuntimeError, match="test copies only"):
            _maintenance(directory, "vacuum", patch)
    assert _snapshot(built.root) == before


def test_bench_maintenance_runs_on_a_test_copy(tmp_path, monkeypatch, capsys):
    path = tmp_path / "merged.db"
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE t (x)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 1000,)] * 500)
        conn.execute("DELETE FROM t")
    size = path.stat().st_size
    assert _maintenance(tmp_path, "vacuum", monkeypatch, "merged.db") == 0
    assert '"op": "vacuum"' in capsys.readouterr().out
    assert path.stat().st_size < size


def test_bench_check_still_reads_a_published_root(tmp_path, monkeypatch):
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    assert _maintenance(built.root, "check", monkeypatch) == 0
