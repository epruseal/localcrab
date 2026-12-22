"""#955: 단일 SQLite의 쓰기 검사가 원문 변경 기록 ``doc_source_changes``를 받아들인다.

기록 표와 트리거가 있는 DB에 쓸 수 있고, 정의가 다르거나 모르는 트리거는 거부하는지 본다. 백업과 복원이
기록을 옮기는지도 본다.
"""

from __future__ import annotations

import contextlib
import sqlite3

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
INSTALL = (changes.TABLE_DDL, *changes.TRIGGERS.values(), SEED)


def _install(conn, statements=INSTALL) -> None:
    for name in changes.TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(f"DROP TABLE IF EXISTS {changes.TABLE}")
    for sql in statements:
        conn.execute(sql)
    conn.commit()


def _log(conn, after: int = 0) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        f"SELECT fts_rowid, source_id FROM {changes.TABLE} WHERE seq > ? ORDER BY seq", (after,))]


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
    (_altered(f"{changes.TABLE}_fts_ai", str(changes.KEPT), "8"), "unexpected trigger"),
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
        conn.execute(f"CREATE TEMP TABLE {changes.TABLE} (seq INTEGER PRIMARY KEY, tag, fts_rowid, source_id)")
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
        rowid = conn.execute("SELECT id FROM doc_sources_fts_content WHERE c0 = 's955'").fetchone()[0]
        assert sorted(_log(conn, 1), key=str) == sorted([(None, "s955"), (rowid, None)], key=str)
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


def test_each_write_is_recorded(plain):
    conn = plain._conn

    def rowid(source_id):
        return conn.execute("SELECT id FROM doc_sources_fts_content WHERE c0 = ?", (source_id,)).fetchone()[0]

    def recorded(write) -> set[tuple]:
        mark = _last(conn)
        write()
        conn.commit()
        return set(_log(conn, mark))

    assert recorded(lambda: plain.upsert_source("a", "one", {"pack_id": "p"})) == {(None, "a"), (1, None)}
    # 본문만 바꾸면 원문 행은 적지 않는다. FTS 행이 새로 생기므로 옛 rowid와 새 rowid가 남는다.
    old = rowid("a")
    got = recorded(lambda: plain.upsert_source("a", "two", {"pack_id": "p"}))
    assert got == {(old, None), (rowid("a"), None)}
    assert (None, "a") in recorded(lambda: plain.upsert_source("a", "two", {"pack_id": "q"}))
    retag = "UPDATE doc_sources SET metadata = '{\"pack_id\": \"r\"}' WHERE source_id = 'a'"
    assert recorded(lambda: conn.execute(retag)) == {(None, "a")}
    assert recorded(lambda: conn.execute(retag)) == set()
    assert recorded(lambda: conn.execute("UPDATE doc_sources SET text = 'x', ingested_at = '2'")) == set()
    assert recorded(lambda: conn.execute("UPDATE doc_sources SET source_id = 'b'")) == {(None, "a"), (None, "b")}
    old = rowid("a")
    assert recorded(lambda: conn.execute(f"DELETE FROM doc_sources_fts WHERE rowid = {old}")) == {(old, None)}
    assert recorded(lambda: conn.execute("DELETE FROM doc_sources")) == {(None, "b")}


def test_triggers_keep_the_caller_counts(plain):
    """FTS5와 호출자가 읽는 ``last_insert_rowid``와 바뀐 행 수는 트리거가 없을 때와 같다."""
    conn = plain._conn
    for i in range(3):
        plain.upsert_source(f"s{i}", "word " * (i + 1), {"pack_id": "p"})
    cur = conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('orphan', 'word')")
    top = conn.execute("SELECT max(id) FROM doc_sources_fts_content").fetchone()[0]
    assert cur.lastrowid == top and cur.rowcount == 1
    assert conn.execute("SELECT count(*) FROM doc_sources_fts WHERE doc_sources_fts MATCH 'word'").fetchone()[0] == 4
    assert conn.execute("DELETE FROM doc_sources_fts WHERE rowid IN (SELECT id FROM doc_sources_fts_content "
                        "WHERE c0 IN ('s0', 's1'))").rowcount == 2
    assert conn.execute("DELETE FROM doc_sources WHERE source_id IN ('s0', 's1')").rowcount == 2
    conn.execute("INSERT INTO doc_sources_fts(doc_sources_fts) VALUES ('integrity-check')")
    conn.commit()


def test_a_large_rowid_of_another_table_does_not_trim_the_log(plain):
    """변경 트리거의 첫 INSERT는 id가 그대로이면 한 행도 넣지 않는다. 그때 ``last_insert_rowid()``는
    바깥 표의 rowid다. 그 값으로 오래된 행을 지우면 남길 기록까지 사라진다."""
    conn = plain._conn
    conn.execute("CREATE TABLE other(id INTEGER PRIMARY KEY)")
    plain.upsert_source("a", "one", {"pack_id": "p"})
    writes = (
        lambda: conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}'"),
        lambda: conn.execute("UPDATE doc_sources_fts_docsize SET sz = sz"),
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
    conn.execute(f"INSERT INTO {changes.TABLE}(seq, tag) VALUES (?, 0)", (_last(conn) + changes.KEPT + 5,))
    conn.commit()
    assert conn.execute(f"SELECT count(*) FROM {changes.TABLE}").fetchone()[0] == 2
    plain.upsert_source("a", "one", {"pack_id": "p"})
    first, last, count = conn.execute(f"SELECT min(seq), max(seq), count(*) FROM {changes.TABLE}").fetchone()
    assert (count, last - first) == (3, 2)
    assert last - first < changes.KEPT
