"""#691: 단일 SQLite 모드에서 스키마가 최신이면 저장소 생성자가 write.lock 없이 끝난다.

받아들임 기준 AC1~AC7(설계 v5)을 시험한다. 단일 root는 `_authorized_root`로 만들고, 홀더 스레드가
root의 write.lock을 쥔다. "대조군"은 `SharedSqliteFile.read_snapshot`을 None으로 고정하고 홀더 없이
만든 저장소다(지금 잠금 경로 그대로다).

AC1과 AC2는 수리 전 코드에서 실패해야 한다. 그래서 이 모듈은 새 이름을 최상위에서 import하지 않는다.
새 함수를 직접 시험하는 AC6과 AC7만 함수 안에서 import한다.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from opencrab.config import get_settings
from tests.test_factory_single_file import (
    _authorized_root,
    _close_all,
    _edit_single_db,
    _make_four,
    _point_at,
    _single_env,
    _single_settings,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _isolate_single_registry,  # noqa: F401  (autouse 고정물이다)
)
from tests.test_single_mode_auth_lock_order import (
    fresh_tool_context as _tool_context,  # noqa: F401  (MCP 도구 컨텍스트를 비우는 고정물이다)
)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder
from tests.test_store_bootstrap_lock_timeout_578 import short_lock as _short_lock  # noqa: F401

_TIMEOUT_NAME = "StoreBootstrapLockTimeoutError"
_FACTORIES = ("make_graph_store", "make_doc_store", "make_vector_store", "make_sql_store")

pytestmark = pytest.mark.usefixtures("_short_lock")


# ---------------------------------------------------------------------------
# 보조 함수
# ---------------------------------------------------------------------------


def _flags(store) -> tuple:
    """저장소 종류별 가용과 기능 플래그."""
    name = type(store).__name__
    if name == "LocalGraphStore":
        return (name, store.available, store._schema_state)
    if name == "LocalSQLDocStore":
        return (name, store.available, store._fts_ok, store._node_bm25_ok)
    if name == "SqliteVecStore":
        return (name, store.available, store._has_bit_column)
    return (name, store.available)


def _build(factory_name: str, settings) -> tuple:
    """factory 하나로 저장소를 만들어 플래그를 읽고 닫는다. 예외는 종류와 사유로 돌려준다."""
    from opencrab.stores import factory

    try:
        store = getattr(factory, factory_name)(settings)
    except Exception as exc:  # noqa: BLE001 -- 대조군과 같은 결과인지 비교한다
        return ("error", type(exc).__name__, getattr(exc, "reason", None))
    try:
        return _flags(store)
    finally:
        store.close()


@contextmanager
def _forced_lock_path(monkeypatch):
    """대조군: read_snapshot을 None으로 고정해 지금 잠금 경로를 탄다.

    수리 전 코드에는 read_snapshot이 없다. 그때도 대조군은 잠금 경로 그대로이므로 속성이 없어도 건다.
    """
    from opencrab.stores._single_file import SharedSqliteFile

    with monkeypatch.context() as patch:
        patch.setattr(SharedSqliteFile, "read_snapshot", lambda self, probe: None, raising=False)
        yield


def _record_snapshots(monkeypatch) -> list:
    """read_snapshot의 (판정 소유 클래스, 결과)를 기록한다."""
    from opencrab.stores._single_file import SharedSqliteFile

    real = SharedSqliteFile.read_snapshot
    calls: list = []

    def spy(self, probe):
        result = real(self, probe)
        calls.append((probe.__qualname__.split(".")[0], result))
        return result

    monkeypatch.setattr(SharedSqliteFile, "read_snapshot", spy)
    return calls


def _spy_write_lock(monkeypatch, root: Path) -> dict:
    """root write.lock의 경로 해석(진입 시도)과 파일 열기를 센다. 성공 여부와 무관하다."""
    from opencrab import locking

    target = os.path.join(os.path.realpath(root), "write.lock")
    seen = {"attempts": 0, "opens": 0}
    real_path = locking._lock_path
    real_open = locking._open_lock

    def spy_path(filename, data_dir):
        path = real_path(filename, data_dir)
        if path == target:
            seen["attempts"] += 1
        return path

    def spy_open(path):
        if path == target:
            seen["opens"] += 1
        return real_open(path)

    monkeypatch.setattr(locking, "_lock_path", spy_path)
    monkeypatch.setattr(locking, "_open_lock", spy_open)
    return seen


def _owner(built):
    from opencrab.auth import Principal

    return Principal(user_id=built.owner, is_local=True, disabled=False)


def _invoke(*args):
    from click.testing import CliRunner

    from opencrab.cli import main

    return CliRunner().invoke(main, list(args))


def _content_pack_list(built):
    from opencrab.auth import principal_scope
    from opencrab.mcp.tools import dispatch_tool

    with principal_scope(_owner(built)):
        return dispatch_tool("content_pack_list", {})


def _run_three_reads(built, tools_pkg) -> dict:
    """세 읽기 명령을 차례로 돌려 결과를 모은다. MCP는 빈 컨텍스트 캐시에서 시작한다."""
    verify = _invoke("packs", "bm25-index", "verify")
    listed = _invoke("packs", "list")
    assert tools_pkg._context == {}
    try:
        listing = _content_pack_list(built)
    except Exception as exc:  # noqa: BLE001 -- 실패 형태를 결과로 남긴다
        listing = {"raised": type(exc).__name__}
    return {"verify": verify, "list": listed, "content_pack_list": listing}


def _assert_three_reads_ok(built, results) -> None:
    verify, listed, listing = results["verify"], results["list"], results["content_pack_list"]
    assert verify.exit_code == 0, (verify.output, repr(verify.exception))
    assert listed.exit_code == 0, (listed.output, repr(listed.exception))
    assert [pack["pack_id"] for pack in listing.get("packs", [])] == [built.pack_id], listing


def _authorized(tmp_path, monkeypatch):
    """authorized root를 만들고 환경을 단일 모드로 맞춘다."""
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    return built


# ---------------------------------------------------------------------------
# AC1: 홀더가 쥔 동안 단일 모드 factory 네 개가 대조군과 같은 저장소를 낸다
# ---------------------------------------------------------------------------


def test_ac1_four_factories_open_under_held_write_lock(tmp_path, monkeypatch):
    built = _authorized(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    with _forced_lock_path(monkeypatch):
        stores = _make_four(settings)
        try:
            control = [_flags(store) for store in stores]
        finally:
            _close_all(stores)
    # 대조군이 기능을 켠 상태여야 비교에 뜻이 있다.
    assert control == [
        ("LocalGraphStore", True, "target"),
        ("LocalSQLDocStore", True, True, True),
        ("SqliteVecStore", True, False),
        ("SQLStore", True),
    ], control

    with _Holder(str(built.root)) as holder:
        stores = _make_four(settings)
        try:
            observed = [_flags(store) for store in stores]
        finally:
            _close_all(stores)
        assert holder.alive()
    assert observed == control


# ---------------------------------------------------------------------------
# AC2: 세 읽기 명령이 write.lock에 들어가지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_tool_context")
def test_ac2_three_reads_do_not_enter_write_lock(tmp_path, monkeypatch):
    from opencrab.locking import write_lock
    from opencrab.mcp import tools as tools_pkg

    built = _authorized(tmp_path, monkeypatch)
    with _Holder(str(built.root)) as holder:
        seen = _spy_write_lock(monkeypatch, built.root)
        results = _run_three_reads(built, tools_pkg)
        assert holder.alive()
        counted = dict(seen)
    _assert_three_reads_ok(built, results)
    assert counted == {"attempts": 0, "opens": 0}, counted
    # 계측 대조군: 같은 계측이 실제 진입을 센다.
    with write_lock(str(built.root)):
        pass
    assert seen["attempts"] > 0 and seen["opens"] > 0, seen


@pytest.mark.usefixtures("_tool_context")
def test_ac2_three_reads_do_not_create_write_lock_file(tmp_path, monkeypatch):
    from opencrab.mcp import tools as tools_pkg

    built = _authorized(tmp_path, monkeypatch)
    lock_file = built.root / "write.lock"
    lock_file.unlink(missing_ok=True)
    results = _run_three_reads(built, tools_pkg)
    _assert_three_reads_ok(built, results)
    assert not lock_file.exists()


# ---------------------------------------------------------------------------
# AC3: 최신이 아닌 상태는 잠금 경로다
# ---------------------------------------------------------------------------


def _assert_lock_path(built, monkeypatch, factory_name: str, settings=None) -> None:
    """홀더가 쥔 동안 시간 초과, 푼 뒤에는 판정이 None이고 결과가 대조군과 같다."""
    from opencrab.stores import factory

    settings = settings or _single_settings(built.root)
    with _Holder(str(built.root)) as holder:
        with pytest.raises(TimeoutError) as caught:
            getattr(factory, factory_name)(settings)
        assert holder.alive()
    assert type(caught.value).__name__ == _TIMEOUT_NAME

    with monkeypatch.context() as patch:
        calls = _record_snapshots(patch)
        observed = _build(factory_name, settings)
    owner = {
        "make_graph_store": "LocalGraphStore", "make_doc_store": "LocalSQLDocStore",
        "make_vector_store": "SqliteVecStore", "make_sql_store": "SQLStore",
    }[factory_name]
    results = [result for name, result in calls if name == owner]
    assert results == [None], calls
    with _forced_lock_path(monkeypatch):
        control = _build(factory_name, settings)
    assert observed == control


_AC3_EDITS = {
    "sql-status-index-missing": ("make_sql_store", ("DROP INDEX idx_packs_status",)),
    "sql-ingested-at-missing": ("make_sql_store", ("ALTER TABLE packs DROP COLUMN ingested_at",)),
    "sql-one-default-non-unique": ("make_sql_store", (
        "DROP INDEX idx_packs_one_default",
        "CREATE INDEX idx_packs_one_default ON packs (owner_id) WHERE is_default = 1",
    )),
    "sql-one-default-literal": ("make_sql_store", (
        "DROP INDEX idx_packs_one_default",
        'CREATE UNIQUE INDEX idx_packs_one_default ON packs (owner_id) WHERE is_default = "1"',
    )),
    "doc-bm25-insert-trigger-body": ("make_doc_store", (
        "DROP TRIGGER doc_nodes_bm25_ai",
        "CREATE TRIGGER doc_nodes_bm25_ai AFTER INSERT ON doc_nodes BEGIN SELECT 1; END",
    )),
    "doc-core-index-missing": ("make_doc_store", ("DROP INDEX idx_audit_ts",)),
    "graph-partial": ("make_graph_store", ("CREATE TABLE graph_nodes__stale (x)",)),
}


@pytest.mark.parametrize("case", list(_AC3_EDITS))
def test_ac3_schema_not_current_takes_lock_path(tmp_path, monkeypatch, case):
    factory_name, statements = _AC3_EDITS[case]
    built = _authorized(tmp_path, monkeypatch)
    _edit_single_db(built.root, *statements)
    _assert_lock_path(built, monkeypatch, factory_name)


# 이주 전 packs 표. 정적 DDL은 이미 모든 열을 갖고, 잠금 경로의 ALTER는 이런 예전 표에만 걸린다.
_LEGACY_PACKS = (
    "CREATE TABLE packs (pack_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
    "visibility TEXT NOT NULL DEFAULT 'private', title TEXT, description TEXT, "
    "forked_from TEXT, created_at TEXT, updated_at TEXT)"
)


def _schema_with_legacy_packs(conn: sqlite3.Connection, extra_columns) -> None:
    """예전 packs 표를 먼저 두고 정적 DDL을 돌린다(packs 생성은 no-op). 그 뒤 주어진 열을 더한다."""
    from opencrab.stores.sql_store import _TABLES_SQL_SQLITE

    conn.execute(_LEGACY_PACKS)
    for ddl in _TABLES_SQL_SQLITE:
        conn.execute(ddl)
    for column in sorted(extra_columns):
        conn.execute(f"ALTER TABLE packs ADD COLUMN {column} TEXT")


def _alter_added_packs_columns(tmp_path) -> set[str]:
    """잠금 경로(`_create_tables`)가 예전 packs 표에 ALTER로 더하는 열을 실측한다."""
    from opencrab.stores.sql_store import SQLStore

    legacy = sqlite3.connect(tmp_path / "alter-probe.db")
    try:
        _schema_with_legacy_packs(legacy, ())
        legacy.commit()
        static_columns = {row[1] for row in legacy.execute("PRAGMA main.table_info(packs)")}
    finally:
        legacy.close()
    store = SQLStore(f"sqlite:///{tmp_path / 'alter-probe.db'}")
    try:
        assert store.available
    finally:
        store.close()
    probe = sqlite3.connect(tmp_path / "alter-probe.db")
    try:
        bootstrapped = {row[1] for row in probe.execute("PRAGMA main.table_info(packs)")}
    finally:
        probe.close()
    return bootstrapped - static_columns


def test_ac3_every_alter_added_packs_column_is_required(tmp_path, monkeypatch):
    """잠금 경로가 ALTER로 더하는 packs 열이 하나라도 없으면 SQLStore 판정은 None이다.

    색인이 그 열을 참조하므로 실제 root에서는 D2가 먼저 거부한다. 열 조건만 고정하려고 D2를 참으로 둔다.
    """
    import opencrab.stores._sqlite_base as sqlite_base
    from opencrab.stores.sql_store import SQLStore

    added = _alter_added_packs_columns(tmp_path)
    assert added, "the lock path adds no packs column; this test no longer pins anything"
    monkeypatch.setattr(sqlite_base, "ddl_is_noop", lambda conn, statements: True)
    for missing in sorted(added):
        conn = sqlite3.connect(":memory:")
        try:
            _schema_with_legacy_packs(conn, added - {missing})
            assert SQLStore._current_schema_state(conn) is None, missing
        finally:
            conn.close()
    conn = sqlite3.connect(":memory:")
    try:
        _schema_with_legacy_packs(conn, added)
        assert SQLStore._current_schema_state(conn) == {}
    finally:
        conn.close()


def test_ac3_vector_dimension_mismatch_takes_lock_path(tmp_path, monkeypatch):
    built = _authorized(tmp_path, monkeypatch)
    settings = _single_settings(built.root, EMBED_DIM=8)
    _assert_lock_path(built, monkeypatch, "make_vector_store", settings)
    assert _build("make_vector_store", settings) == ("error", "VectorTableMismatchError", "dim")


def test_ac3_rollback_journal_takes_lock_path(tmp_path, monkeypatch):
    built = _authorized(tmp_path, monkeypatch)
    conn = sqlite3.connect(built.root / "single.db")
    try:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    finally:
        conn.close()
    _assert_lock_path(built, monkeypatch, "make_graph_store")


def test_ac3_temp_object_on_thread_connection_takes_lock_path(tmp_path, monkeypatch):
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    graph = factory.make_graph_store(_single_settings(built.root))
    try:
        conn = graph.shared_file.connection()
        conn.execute("CREATE TEMP TABLE scratch_691 (a)")
        _assert_lock_path(built, monkeypatch, "make_doc_store")
        conn.execute("DROP TABLE temp.scratch_691")
    finally:
        graph.close()


def test_ac3_bytes_text_factory_on_thread_connection_takes_lock_path(tmp_path, monkeypatch):
    """현재 스레드 공유 연결의 문자열 변환이 판정 연결과 다르면 잠금 경로다."""
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    graph = factory.make_graph_store(_single_settings(built.root))
    try:
        conn = graph.shared_file.connection()
        conn.text_factory = bytes
        _assert_lock_path(built, monkeypatch, "make_doc_store")
        conn.text_factory = str
    finally:
        graph.close()


def test_ac3_temp_object_on_sql_engine_connection_takes_lock_path(tmp_path, monkeypatch):
    """SQLStore가 판정에 쓰는 엔진 연결에 temp 객체가 있으면 잠금 경로다."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import StaticPool

    from opencrab.stores import factory
    from opencrab.stores.sql_store import SQLStore

    built = _authorized(tmp_path, monkeypatch)
    graph = factory.make_graph_store(_single_settings(built.root))
    url = f"sqlite:///{built.root / 'single.db'}"
    engine = create_engine(url, poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        with engine.connect() as conn:
            conn.execute(text("CREATE TEMP TABLE packs (note TEXT)"))
        with _Holder(str(built.root)) as holder:
            with pytest.raises(TimeoutError) as caught:
                SQLStore(url, shared=graph.shared_file, engine=engine)
            assert holder.alive()
        assert type(caught.value).__name__ == _TIMEOUT_NAME
    finally:
        engine.dispose()
        graph.close()


# ---------------------------------------------------------------------------
# AC4: 트리거 이름 대소문자만 바뀐 root
# ---------------------------------------------------------------------------


def test_ac4_uppercase_bm25_trigger_name_matches_control(tmp_path, monkeypatch):
    from opencrab.stores import _node_bm25_sqlite as nbm
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    original = nbm.ddl_statements()[7]
    assert original.startswith(f"CREATE TRIGGER IF NOT EXISTS {nbm.TRIGGERS[0]} ")
    renamed = original.replace(f"IF NOT EXISTS {nbm.TRIGGERS[0]}", nbm.TRIGGERS[0].upper(), 1)
    _edit_single_db(built.root, f"DROP TRIGGER {nbm.TRIGGERS[0]}", renamed)
    settings = _single_settings(built.root)
    with _forced_lock_path(monkeypatch):
        control = _build("make_doc_store", settings)
    assert control == ("LocalSQLDocStore", True, True, False), control

    docs = factory.make_doc_store(settings)
    try:
        assert _flags(docs) == control
        # 잠금 없는 판정은 이 root를 최신으로 보지 않는다(정의 원문이 다르다).
        assert docs.shared_file.read_snapshot(docs._current_schema_state) is None
    finally:
        docs.close()


# ---------------------------------------------------------------------------
# AC5: 다섯 파일 모드는 그대로 잠금 경로다
# ---------------------------------------------------------------------------


def test_ac5_five_file_mode_keeps_lock_path(tmp_path, monkeypatch):
    from opencrab.config import Settings
    from opencrab.stores import factory

    built = _authorized_root(tmp_path, monkeypatch)
    live = tmp_path / "live"
    _point_at(monkeypatch, live)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(live), EMBEDDING_BACKEND="openai", EMBED_DIM=4)
    assert built.root != live
    calls = _record_snapshots(monkeypatch)
    with _Holder(str(live)) as holder:
        for name in _FACTORIES:
            with pytest.raises(TimeoutError) as caught:
                getattr(factory, name)(settings)
            assert type(caught.value).__name__ == _TIMEOUT_NAME, name
        assert holder.alive()
    assert calls == []


# ---------------------------------------------------------------------------
# AC6: read_snapshot의 자격, 예외, 연결 정리
# ---------------------------------------------------------------------------


def _probe_counter():
    seen: list = []

    def probe(conn):
        seen.append(conn)
        return {}

    return seen, probe


def test_ac6_checked_file_without_binding_flag_is_refused(tmp_path, monkeypatch):
    from opencrab.stores._single_file import SharedSqliteFile

    built = _authorized(tmp_path, monkeypatch)
    shared = SharedSqliteFile(str(built.root / "single.db"), checked=True)
    try:
        seen, probe = _probe_counter()
        assert shared.read_snapshot(probe) is None
        assert seen == []
    finally:
        shared.close()


def test_ac6_unit_of_work_and_closed_file_are_refused(tmp_path, monkeypatch):
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    sql = factory.make_sql_store(_single_settings(built.root))
    shared = sql.shared_file
    assert shared._binding_verified is True
    seen, probe = _probe_counter()
    try:
        with shared.unit_of_work():
            assert shared.read_snapshot(probe) is None
        assert seen == []
        assert shared.read_snapshot(probe) == {}
        assert len(seen) == 1
    finally:
        sql.close()
    assert shared._closed is True
    assert shared.read_snapshot(probe) is None
    assert len(seen) == 1


def test_ac6_probe_exception_is_none_and_logs_type_only(tmp_path, monkeypatch, caplog):
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    sql = factory.make_sql_store(_single_settings(built.root))
    secret = "probe-secret-text-691"

    def failing(conn):
        raise RuntimeError(secret)

    try:
        with caplog.at_level(logging.DEBUG):
            assert sql.shared_file.read_snapshot(failing) is None
    finally:
        sql.close()
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_ac6_snapshot_connection_is_private_and_closed(tmp_path, monkeypatch):
    from opencrab.stores import factory

    built = _authorized(tmp_path, monkeypatch)
    sql = factory.make_sql_store(_single_settings(built.root))
    shared = sql.shared_file
    try:
        current = shared.connection()
        captured: list = []

        def probe(conn):
            captured.append((conn, conn.in_transaction, conn in shared.all_conns))
            return {"ok": True}

        assert shared.read_snapshot(probe) == {"ok": True}
        (conn, in_tx, listed) = captured[0]
        assert in_tx is True
        assert listed is False
        assert conn is not current
        assert conn not in shared.all_conns
        assert getattr(shared.local, "conn", None) is current
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        assert current.in_transaction is False
    finally:
        sql.close()


# ---------------------------------------------------------------------------
# AC7: ddl_is_noop의 정의 비교
# ---------------------------------------------------------------------------

_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS idx_one ON packs (owner_id) WHERE is_default = 1"
_TRIGGER = "CREATE TRIGGER IF NOT EXISTS trg_one AFTER INSERT ON packs BEGIN SELECT 1; END"
_TABLE = "CREATE TABLE IF NOT EXISTS packs (owner_id TEXT, is_default INTEGER)"
_VIRTUAL = "CREATE VIRTUAL TABLE IF NOT EXISTS fts_one USING fts5(a)"


def _ddl_conn(*statements: str) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE packs (owner_id TEXT, is_default INTEGER, status TEXT)")
    conn.execute("CREATE TABLE other (owner_id TEXT, is_default INTEGER)")
    for statement in statements:
        conn.execute(statement)
    return conn


def test_ac7_control_statements_are_noop():
    from opencrab.stores._sqlite_base import ddl_is_noop

    conn = _ddl_conn(_INDEX, _TRIGGER, _VIRTUAL)
    try:
        assert ddl_is_noop(conn, [_TABLE, _INDEX, _TRIGGER, _VIRTUAL]) is True
        # 일반 표는 이름(ASCII 대소문자 무시)과 종류만 본다.
        assert ddl_is_noop(conn, ["CREATE TABLE IF NOT EXISTS PACKS (x)"]) is True
        # 원문 앞뒤 공백도 SQLite가 저장한 그대로 비교한다(앞머리만 다시 만든다).
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ws\n    ON packs (status)\n    ")
        assert ddl_is_noop(conn, ["\n    CREATE INDEX IF NOT EXISTS idx_ws\n    ON packs (status)\n    "]) is True
    finally:
        conn.close()


_AC7_FALSE = {
    "no-if-not-exists": ((_INDEX,), "CREATE UNIQUE INDEX idx_one ON packs (owner_id) WHERE is_default = 1"),
    "temp-table": ((), "CREATE TEMP TABLE IF NOT EXISTS packs (a)"),
    "qualified-name": ((_INDEX,), _INDEX.replace("idx_one", "main.idx_one")),
    "quoted-name": ((_INDEX,), _INDEX.replace("idx_one", '"idx_one"')),
    "not-create": ((), "DROP TABLE packs"),
    "missing-name": ((), _INDEX),
    "other-kind": ((_INDEX,), "CREATE TABLE IF NOT EXISTS idx_one (a)"),
    "other-target-table": (
        ("CREATE UNIQUE INDEX idx_one ON other (owner_id) WHERE is_default = 1",), _INDEX,
    ),
    "non-unique-index": (("CREATE INDEX idx_one ON packs (owner_id) WHERE is_default = 1",), _INDEX),
    "literal-only-differs": (
        ('CREATE UNIQUE INDEX idx_one ON packs (owner_id) WHERE is_default = "1"',), _INDEX,
    ),
    "trigger-body-differs": (
        ("CREATE TRIGGER trg_one AFTER INSERT ON packs BEGIN SELECT 2; END",), _TRIGGER,
    ),
    "virtual-definition-differs": (("CREATE VIRTUAL TABLE fts_one USING fts5(b)",), _VIRTUAL),
}


@pytest.mark.parametrize("case", list(_AC7_FALSE))
def test_ac7_mismatch_is_not_noop(case):
    from opencrab.stores._sqlite_base import ddl_is_noop

    setup, statement = _AC7_FALSE[case]
    conn = _ddl_conn(*setup)
    try:
        assert ddl_is_noop(conn, [statement]) is False
        assert ddl_is_noop(conn, [_TABLE, statement]) is False
    finally:
        conn.close()
