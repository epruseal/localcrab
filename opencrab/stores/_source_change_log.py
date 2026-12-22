"""SQLite 원문 변경 기록 ``doc_source_changes``의 정의(#955).

원문 FTS의 행 지도는 FTS 행마다 길이와 원문의 팩을 담는다. 지도를 전부 다시 만들지 않으려면 앞 지도 뒤로
바뀐 행을 빠짐없이 알아야 한다. 트리거가 바뀐 행을 이 표에 적는다. 그래서 다른 프로세스, 옛 코드와 직접
SQL의 쓰기도 남고, 기록은 원문과 같은 트랜잭션에서 커밋되거나 되돌려진다.

- ``doc_sources``: 행이 생기거나 지워지거나 ``source_id``나 ``metadata``가 달라지면 원문 id를 적는다.
- ``doc_sources_fts_docsize``: FTS 행이 생기거나 지워지면 FTS rowid를 적는다. FTS5는 행을 쓸 때마다 이 표를
  함께 쓴다.

표는 최근 ``KEPT``행만 남긴다. 트리거가 한 행을 넣을 때마다 그보다 오래된 행을 지운다. ``tag``는 행마다
다른 난수다. 같은 ``seq``가 다른 이력에서 다시 쓰였는지 가른다.

단일 SQLite의 쓰기 검사(``_single_file``)는 정의가 같은 트리거를 받아들인다. 정의를 바꾸면 앞서 배포한
코드가 새 트리거를 거부하므로, 받아들이는 코드를 먼저 배포한다.

기록되지 않는 쓰기는 트리거를 끈 연결의 쓰기, FTS5 내용 표를 직접 고치는 쓰기, REPLACE가 다른 원문의 rowid를
차지해 그 행을 밀어내는 쓰기다. 제품은 이런 쓰기를 하지 않는다.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from opencrab.stores import _fts_rowid_guard as _rowid_guard
from opencrab.stores._source_fts_sqlite import FTS

TABLE = "doc_source_changes"
KEPT = 16384

TABLE_DDL = (
    f"CREATE TABLE {TABLE} "
    "(seq INTEGER PRIMARY KEY, tag INTEGER NOT NULL, fts_rowid INTEGER, source_id TEXT)"
)


def _trigger(name: str, event: str, column: str, *values: str) -> str:
    """``values``마다 한 행을 적고 오래된 행을 지우는 트리거.

    지울 자리는 표의 가장 큰 ``seq``로 정한다. ``last_insert_rowid()``는 쓰지 않는다. 조건 때문에 한 행도
    넣지 않은 INSERT 뒤에는 트리거 바깥의 다른 표에 넣은 rowid이기 때문이다.
    """
    rows = "".join(f"INSERT INTO {TABLE}(tag, {column}) SELECT random(), {value}; " for value in values)
    return (f"CREATE TRIGGER {name} AFTER {event} BEGIN {rows}"
            f"DELETE FROM {TABLE} WHERE seq <= (SELECT max(seq) FROM {TABLE}) - {KEPT}; END")


_SOURCES = "doc_sources"
_DOCSIZE = f"{FTS}_docsize"
TRIGGERS: dict[str, str] = {
    name: _trigger(name, event, column, *values)
    for name, event, column, *values in (
        (f"{TABLE}_ai", f"INSERT ON {_SOURCES}", "source_id", "NEW.source_id"),
        (f"{TABLE}_au",
         f"UPDATE OF source_id, metadata ON {_SOURCES} "
         "WHEN NEW.source_id IS NOT OLD.source_id OR NEW.metadata IS NOT OLD.metadata",
         "source_id", "OLD.source_id WHERE OLD.source_id IS NOT NEW.source_id", "NEW.source_id"),
        (f"{TABLE}_ad", f"DELETE ON {_SOURCES}", "source_id", "OLD.source_id"),
        (f"{TABLE}_fts_ai", f"INSERT ON {_DOCSIZE}", "fts_rowid", "NEW.id"),
        (f"{TABLE}_fts_au", f"UPDATE ON {_DOCSIZE}", "fts_rowid",
         "OLD.id WHERE OLD.id IS NOT NEW.id", "NEW.id"),
        (f"{TABLE}_fts_ad", f"DELETE ON {_DOCSIZE}", "fts_rowid", "OLD.id"),
    )
}

_DEFINITIONS = {("table", TABLE, TABLE_DDL), *(("trigger", name, sql) for name, sql in TRIGGERS.items())}
_NAMES = ", ".join(f"'{name}'" for name in (TABLE, *TRIGGERS))


class Position(NamedTuple):
    """한 스냅숏에서 읽은 기록의 끝. 같은 값이면 원문과 FTS 행이 같다.

    트리거를 지웠다 되살리는 동안의 쓰기는 기록되지 않는다. 그 일은 ``schema_version``을 올리므로 이 값을
    함께 둔다.
    """

    schema_version: int
    seq: int
    tag: int


def installed(conn: sqlite3.Connection) -> bool:
    """표와 트리거의 정의가 정확히 같고 표에 다른 트리거가 없는지."""
    return {tuple(row) for row in conn.execute(
        f"SELECT type, name, sql FROM main.sqlite_master WHERE name IN ({_NAMES}) "
        f"OR (type = 'trigger' AND tbl_name = '{TABLE}' COLLATE NOCASE)"
    )} == _DEFINITIONS


def position(conn: sqlite3.Connection) -> Position | None:
    """열린 읽기 스냅숏의 위치. 기록을 믿을 수 없으면 ``None``이다."""
    if not installed(conn):
        return None
    row = conn.execute(f"SELECT seq, tag FROM main.{TABLE} ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return Position(conn.execute("PRAGMA main.schema_version").fetchone()[0], row[0], row[1])


def covers(conn: sqlite3.Connection, old: Position, now: Position) -> bool:
    """``now``의 스냅숏에 ``old`` 뒤의 기록이 빠짐없이 있는지. 아니면 바뀐 행을 가려낼 수 없다."""
    if old.schema_version != now.schema_version or old.seq > now.seq:
        return False
    count, tag = conn.execute(
        f"SELECT count(*), max(CASE WHEN seq = :seq THEN tag END) FROM main.{TABLE} WHERE seq >= :seq",
        {"seq": old.seq},
    ).fetchone()
    return count == now.seq - old.seq + 1 and tag == old.tag


def install(conn: sqlite3.Connection, certified: tuple[str, ...] = ()) -> None:
    """열린 쓰기 트랜잭션에서 표와 트리거를 새로 만든다. 옛 행을 채우지 않으므로 저장소 크기와 무관하다.

    첫 행은 위치의 바탕이다. 실패하면 저장점까지 되돌리고 예외를 올린다.

    ``certified``는 rowid 보호의 인증(#918)을 둘 수 있는 FTS 색인이다. 이 DDL은 ``schema_version``만
    바꾸고 색인을 건드리지 않는다. 그래서 바로 앞에서 유효했던 인증을 새 값으로 이어 적는다. 유효하지
    않은 인증은 그대로 두며 다음 보호 쓰기가 색인을 읽어 다시 만든다.
    """
    conn.execute("SAVEPOINT source_change_log")
    try:
        held = [_rowid_guard.load(conn, fts) for fts in certified if conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = ?", (f"{fts}_data",)).fetchone()]
        for name in TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS main.{name}")
        conn.execute(f"DROP TABLE IF EXISTS main.{TABLE}")
        conn.execute(TABLE_DDL)
        for sql in TRIGGERS.values():
            conn.execute(sql)
        conn.execute(f"INSERT INTO main.{TABLE}(tag) VALUES (random())")
        for certificate in held:
            if certificate is not None:
                _rowid_guard.save(conn, certificate)
    except BaseException:
        # SQLite가 트랜잭션 전체를 이미 되돌렸으면 저장점도 없다.
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT source_change_log")
            conn.execute("RELEASE SAVEPOINT source_change_log")
        raise
    conn.execute("RELEASE SAVEPOINT source_change_log")
