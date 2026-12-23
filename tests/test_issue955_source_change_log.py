"""#955: 단일 SQLite의 쓰기 검사가 원문 변경 기록 ``doc_source_changes``를 받아들인다.

기록 표와 트리거가 있는 DB에 쓸 수 있고, 정의가 다르거나 모르는 트리거는 거부하는지 본다. 백업과 복원이
기록을 옮기는지도 본다.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import subprocess

import pytest

from opencrab.stores import _source_change_log as changes
from opencrab.stores._single_file import PackWriteRejectedError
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

SEED = f"INSERT INTO {changes.TABLE}(tag) VALUES (random())"
MARK = f"REPLACE INTO doc_sources_fts_data(id, block) VALUES ({changes._MARK_ID}, x'')"
INSTALL = (changes.TABLE_DDL, *changes.TRIGGERS.values(), SEED, MARK)


def _install(conn, statements=INSTALL) -> None:
    for name in changes.TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(f"DROP TABLE IF EXISTS {changes.TABLE}")
    for sql in statements:
        conn.execute(sql)
    conn.commit()


def _log(conn, after: int = 0) -> list[str | None]:
    return [r[0] for r in conn.execute(
        f"SELECT source_id FROM {changes.TABLE} WHERE seq > ? ORDER BY seq", (after,))]


def _last(conn) -> int:
    return conn.execute(f"SELECT max(seq) FROM {changes.TABLE}").fetchone()[0]


def _guarded_source_write(stores, pack_id: str, source_id: str = "s955") -> None:
    """단일 SQLite의 쓰기 단위 검사를 거쳐 원문 하나를 쓰고, 커밋 뒤 검색한다."""
    graph, docs, vec, _sql = stores
    shared = docs.shared_file
    incarnation = shared.pack_incarnation(pack_id)
    with shared.unit_of_work():
        shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
        shared.validate_pack_writes({pack_id: incarnation})
        docs.upsert_source(source_id, "changelog needle", {"pack_id": pack_id})
    assert source_id in [h["source_id"] for h in docs.keyword_search("needle", pack_ids=[pack_id])]


@pytest.fixture
def single(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    return built, _single_settings(built.root)


def _altered(name: str, old: str, new: str) -> tuple[str, ...]:
    sql = changes.TRIGGERS[name]
    assert old in sql
    return tuple(sql.replace(old, new) if s == sql else s for s in INSTALL)


@pytest.mark.parametrize("statements, refusal", [
    (INSTALL, None),
    # 일부만 있어도 정의가 같으면 받는다.
    ((changes.TABLE_DDL, changes.TRIGGERS[f"{changes.TABLE}_ai"]), None),
    (_altered(f"{changes.TABLE}_ad", "OLD.source_id", "'x'"), "unexpected trigger"),
    (_altered(f"{changes.TABLE}_ai", str(changes.KEPT), "8"), "unexpected trigger"),
    ((*INSTALL, f"CREATE TRIGGER other AFTER INSERT ON {changes.TABLE} BEGIN "
                f"DELETE FROM {changes.TABLE} WHERE seq = NEW.seq; END"), "unexpected trigger"),
    ((*INSTALL, f"CREATE TABLE child(seq INTEGER REFERENCES {changes.TABLE}(seq) ON DELETE CASCADE)"),
     "unexpected foreign key action"),
], ids=["installed", "partial", "other-body", "other-limit", "trigger-on-the-log", "cascade"])
def test_guarded_write_accepts_only_the_exact_definitions(single, statements, refusal):
    built, settings = single
    stores = _make_four(settings)
    try:
        with contextlib.closing(sqlite3.connect(built.root / "single.db")) as conn:
            _install(conn, statements)
        if refusal is None:
            _guarded_source_write(stores, built.pack_id)
            return
        with pytest.raises(PackWriteRejectedError, match=refusal):
            _guarded_source_write(stores, built.pack_id)
    finally:
        _close_all(stores)


def test_guarded_write_refuses_a_temporary_log_table(single):
    built, settings = single
    stores = _make_four(settings)
    try:
        conn = stores[1].shared_file.connection()
        _install(conn)
        conn.execute(f"CREATE TEMP TABLE {changes.TABLE} (seq INTEGER PRIMARY KEY, tag, source_id)")
        with pytest.raises(PackWriteRejectedError, match="temporary object"):
            _guarded_source_write(stores, built.pack_id)
    finally:
        _close_all(stores)


def test_guarded_writes_are_recorded_and_a_rollback_removes_the_record(single):
    built, settings = single
    stores = _make_four(settings)
    docs = stores[1]
    try:
        conn = docs.shared_file.connection()
        _install(conn)
        _guarded_source_write(stores, built.pack_id)
        assert _log(conn, 1) == ["s955"]
        before = _log(conn)
        shared = docs.shared_file
        with pytest.raises(LookupError), shared.unit_of_work():
            shared.validate_pack_writes({built.pack_id: shared.pack_incarnation(built.pack_id)})
            docs.upsert_source("gone", "other", {"pack_id": built.pack_id})
            assert len(_log(conn)) > len(before)
            raise LookupError
        assert _log(conn) == before
    finally:
        _close_all(stores)


def test_backup_and_restore_keep_the_log_and_writes(single, tmp_path):
    from tests.test_single_backup import _backup
    from tests.test_single_restore import _restore

    built, settings = single
    path = built.root / "single.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        _install(conn)
        saved = [tuple(r) for r in conn.execute(f"SELECT * FROM {changes.TABLE}")]
    set_dir = _backup(built, tmp_path / "set").set_dir
    # 복원이 기록을 되살리는지 보려고 백업 뒤에 지운다.
    with contextlib.closing(sqlite3.connect(path)) as conn:
        _install(conn, ())
    rc, out = _restore(set_dir, settings, apply=True)
    assert rc == 0, out
    stores = _make_four(settings)
    try:
        conn = stores[1].shared_file.connection()
        assert [tuple(r) for r in conn.execute(f"SELECT * FROM {changes.TABLE}")] == saved
        _guarded_source_write(stores, built.pack_id)
        assert _last(conn) > saved[-1][0]
    finally:
        _close_all(stores)


def test_rebuilding_the_node_index_keeps_the_log(single):
    """#942의 색인 재구성은 이 표와 트리거가 있어도 돌고, 기록을 바꾸지 않는다."""
    from click.testing import CliRunner

    from opencrab.cli import main

    built, settings = single
    stores = _make_four(settings)
    _install(stores[1].shared_file.connection())
    _guarded_source_write(stores, built.pack_id)
    saved = _log(stores[1].shared_file.connection())
    _close_all(stores)
    result = CliRunner().invoke(main, ["packs", "bm25-index", "rebuild", "--yes"])
    assert result.exit_code == 0, result.output
    stores = _make_four(settings)
    try:
        conn = stores[1].shared_file.connection()
        kept = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE name LIKE ?", (changes.TABLE + "%",)))
        assert kept == {changes.TABLE: changes.TABLE_DDL, **changes.TRIGGERS}
        assert _log(conn) == saved
        _guarded_source_write(stores, built.pack_id, "s956")
        assert len(_log(conn)) > len(saved)
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# 트리거가 적는 것
# ---------------------------------------------------------------------------


@pytest.fixture
def plain(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    _install(store._conn)
    yield store
    store.close()


def test_stored_definitions_equal_the_ddl(plain):
    stored = dict(plain._conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE name LIKE ? AND sql IS NOT NULL", (changes.TABLE + "%",)).fetchall())
    assert stored == {changes.TABLE: changes.TABLE_DDL, **changes.TRIGGERS}


def test_no_trigger_is_on_an_fts5_shadow_table(plain):
    """그림자 표에 트리거가 있으면 방어 모드의 연결이 DB 전체를 열지 못한다."""
    owners = "SELECT DISTINCT tbl_name FROM sqlite_master WHERE type = 'trigger'"
    shadows = {r[0] for r in plain._conn.execute("SELECT name FROM pragma_table_list WHERE type = 'shadow'")}
    assert "doc_sources_fts_docsize" in shadows
    assert not shadows & {r[0] for r in plain._conn.execute(owners)}
    assert [r[0] for r in plain._conn.execute(owners + " AND name LIKE ?", (changes.TABLE + "%",))] == ["doc_sources"]


@pytest.mark.parametrize("options", [[], ["-cmd", ".dbconfig defensive on"]], ids=["default", "defensive"])
def test_the_sqlite_shell_reads_and_writes_the_database(plain, options):
    shell = shutil.which("sqlite3")
    if shell is None:
        pytest.skip("no sqlite3 shell")
    path = plain._conn.execute("PRAGMA database_list").fetchone()[2]
    plain.upsert_source("a", "one", {"pack_id": "p"})
    mark = _last(plain._conn)
    done = subprocess.run([shell, *options, path, "UPDATE doc_sources SET metadata = '{}'; SELECT 'read', count(*) "
                           "FROM doc_sources;"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr, done.stdout.splitlines()[-1]) == (0, "", "read|1")
    assert _log(plain._conn, mark) == ["a"]


def test_each_write_is_recorded(plain):
    conn = plain._conn

    def recorded(write) -> list[str | None]:
        mark = _last(conn)
        write()
        conn.commit()
        return _log(conn, mark)

    assert recorded(lambda: plain.upsert_source("a", "one", {"pack_id": "p"})) == ["a"]
    # 같은 값을 다시 저장해도 FTS 행은 새 rowid로 바뀐다.
    before = conn.execute("SELECT id FROM doc_sources_fts_content WHERE c0 = 'a'").fetchall()
    plain.upsert_source("b", "one", {"pack_id": "p"})
    assert recorded(lambda: plain.upsert_source("a", "one", {"pack_id": "p"})) == ["a"]
    assert conn.execute("SELECT id FROM doc_sources_fts_content WHERE c0 = 'a'").fetchall() != before
    retag = "UPDATE doc_sources SET metadata = '{\"pack_id\": \"r\"}' WHERE source_id = 'a'"
    assert recorded(lambda: conn.execute(retag)) == ["a"]
    assert recorded(lambda: conn.execute("UPDATE doc_sources SET text = text WHERE source_id = 'b'")) == ["b"]
    assert recorded(lambda: conn.execute("UPDATE doc_sources SET ingested_at = '2'")) == []
    rename = "UPDATE doc_sources SET source_id = 'c' WHERE source_id = 'b'"
    assert recorded(lambda: conn.execute(rename)) == ["b", "c"]
    replace = "INSERT OR REPLACE INTO doc_sources(source_id, text, metadata, ingested_at) VALUES ('a', 'x', '{}', '3')"
    assert recorded(lambda: conn.execute(replace)) == ["a"]
    assert sorted(recorded(lambda: conn.execute("DELETE FROM doc_sources"))) == ["a", "c"]
    assert recorded(lambda: plain.upsert_node_doc("resource", "Document", "n", {"title": "t"})) == []


def test_triggers_keep_the_caller_counts(plain):
    """호출자가 읽는 ``last_insert_rowid``와 바뀐 행 수는 트리거가 없을 때와 같다."""
    conn = plain._conn
    for i in range(3):
        plain.upsert_source(f"s{i}", "word", {"pack_id": "p"})
    cur = conn.execute("INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES ('x', 'word', '{}', '1')")
    assert cur.lastrowid == conn.execute("SELECT rowid FROM doc_sources WHERE source_id = 'x'").fetchone()[0]
    assert cur.rowcount == 1
    assert conn.execute("SELECT last_insert_rowid()").fetchone()[0] == cur.lastrowid
    assert conn.execute("UPDATE doc_sources SET metadata = '{}'").rowcount == 4
    assert conn.execute("DELETE FROM doc_sources WHERE source_id IN ('s0', 's1')").rowcount == 2
    conn.commit()


def test_a_large_rowid_of_another_table_does_not_trim_the_log(plain):
    """변경 트리거의 첫 INSERT는 id가 그대로이면 한 행도 넣지 않는다. 그때 ``last_insert_rowid()``는
    바깥 표의 rowid다. 그 값으로 오래된 행을 지우면 남길 기록까지 사라진다."""
    conn = plain._conn
    conn.execute("CREATE TABLE other(id INTEGER PRIMARY KEY)")
    plain.upsert_source("a", "one", {"pack_id": "p"})
    writes = (
        lambda: conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}'"),
        lambda: plain.upsert_source("a", "one", {"pack_id": "r"}),
    )
    for i, write in enumerate(writes):
        before = _last(conn)
        conn.execute("INSERT INTO other VALUES (?)", (changes.KEPT * 100 + i,))
        write()
        conn.commit()
        first, last, count = conn.execute(f"SELECT min(seq), max(seq), count(*) FROM {changes.TABLE}").fetchone()
        assert last > before and (first, count) == (1, last), i


def test_the_log_keeps_only_the_newest_rows(plain):
    conn = plain._conn
    last = _last(conn)
    conn.executemany(f"INSERT INTO {changes.TABLE}(seq, tag) VALUES (?, 0)", [(last + 1,), (last + changes.KEPT - 1,)])
    conn.commit()
    plain.upsert_source("a", "one", {"pack_id": "p"})
    # 새 행까지 KEPT개의 번호만 남는다.
    kept = [last + 1, last + changes.KEPT - 1, last + changes.KEPT]
    assert [r[0] for r in conn.execute(f"SELECT seq FROM {changes.TABLE} ORDER BY seq")] == kept
