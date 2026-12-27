"""원문 변경 기록 ``doc_source_changes``의 표와 트리거 정의(#955).

원문 FTS 검색은 모든 FTS 행의 길이와 팩을 담은 행 지도를 쓴다. 이 기록은 지도를 만든 뒤에 바뀐 원문을 알려
준다. 그래서 다음 검색이 지도를 전부 다시 만들지 않고 그 원문의 행만 고친다. 트리거가 적으므로 다른 프로세스와
직접 SQL의 쓰기도 남고, 기록은 원문과 같은 트랜잭션에서 커밋되고 롤백된다.

``doc_sources``의 행이 생기거나 지워지거나 ``source_id``, ``text``, ``metadata``를 쓰면 원문 id를 적는다. 값이
같아도 적는다. 제품은 본문이 같은 저장에서도 FTS 행을 새 rowid로 다시 쓰기 때문이다.

FTS5의 그림자 표에는 트리거를 두지 않는다. 방어 모드(``SQLITE_DBCONFIG_DEFENSIVE``)의 연결은 그런 트리거가
있는 DB를 손상으로 보고 아무 표도 읽지 못한다. ``sqlite3`` 명령줄 도구는 방어 모드가 기본이다.

표는 최근 ``KEPT``행만 남긴다. 트리거가 돌 때마다 그보다 오래된 행을 지운다. ``tag``는 행마다 다른 난수다.
같은 ``seq``가 다른 이력에서 다시 쓰였는지 가른다.

단일 SQLite의 쓰기 검사(``_single_file``)는 정의가 같은 트리거를 받아들인다. 정의를 바꾸면 앞서 배포한
코드가 새 트리거를 거부하므로, 받아들이는 코드를 먼저 배포한다.

FTS 표만 고치는 SQL은 트리거가 기록하지 않는다. 그래서 위치에 FTS5의 레코드를 함께 두고(``Position``), 고친 지도의
행 수와 토큰 합을 FTS5의 값과 맞춰 본다(``_source_fts_rank``). ``rebuild`` 명령은 그 레코드를 처음 값으로
되돌리므로 앞의 값과 같아질 수 있다. 이 명령은 ``%_data`` 표도 통째로 비운다. 그래서 FTS5가 쓰지 않는 id의
표지 행을 그 표에 둔다(``_fts_rowid_guard``의 인증과 같은 성질). 표지가 없으면 기록을 쓰지 않고, 다음 원문
저장이 표와 표지를 다시 만든다. 그때 ``schema_version``이 바뀌므로 ``rebuild`` 앞의 지도는 쓰이지 않는다.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from opencrab.stores import _fts_rowid_guard as _rowid_guard
from opencrab.stores._source_fts_sqlite import FTS

TABLE = "doc_source_changes"
KEPT = 16384

TABLE_DDL = f"CREATE TABLE {TABLE} (seq INTEGER PRIMARY KEY, tag INTEGER NOT NULL, source_id TEXT)"
_TRIM = f"DELETE FROM {TABLE} WHERE seq <= (SELECT max(seq) FROM {TABLE}) - {KEPT}"


def _trigger(name: str, event: str, *values: str) -> str:
    """``values``마다 한 행을 적고 오래된 행을 지우는 트리거.

    지울 자리는 표의 가장 큰 ``seq``로 정한다. ``last_insert_rowid()``는 INSERT가 한 행도 넣지 않으면
    트리거 바깥의 다른 표에 넣은 rowid이므로 쓰지 않는다.
    """
    rows = "".join(f"INSERT INTO {TABLE}(tag, source_id) SELECT random(), {value}; " for value in values)
    return (f"CREATE TRIGGER {name} AFTER {event} ON doc_sources BEGIN {rows}"
            f"{_TRIM}; END")


def record_refresh(conn: sqlite3.Connection, source_ids: list[str]) -> None:
    """원문 트리거를 거치지 않은 색인 변경을 같은 트랜잭션에 적는다."""
    if source_ids and installed(conn):
        conn.executemany(f"INSERT INTO main.{TABLE}(tag, source_id) VALUES (random(), ?)",
                         ((sid,) for sid in source_ids))
        conn.execute(_TRIM)


TRIGGERS: dict[str, str] = {
    name: _trigger(name, event, *values)
    for name, event, *values in (
        (f"{TABLE}_ai", "INSERT", "NEW.source_id"),
        (f"{TABLE}_au", "UPDATE OF source_id, text, metadata",
         "OLD.source_id WHERE OLD.source_id IS NOT NEW.source_id", "NEW.source_id"),
        (f"{TABLE}_ad", "DELETE", "OLD.source_id"),
    )
}

_DEFINITIONS = {("table", TABLE, TABLE_DDL), *(("trigger", name, sql) for name, sql in TRIGGERS.items())}
_NAMES = ", ".join(f"'{name}'" for name in (TABLE, *TRIGGERS))
# ``_fts_rowid_guard``의 두 id 다음 값이다. FTS5가 쓰는 id는 1, 10과 1 << 37 이상이다.
_MARK_ID = (1 << 20) + 2


class Position(NamedTuple):
    """한 스냅숏에서 읽은 기록의 끝. 같은 값이면 원문과 FTS 행이 같다.

    트리거를 지웠다 되살리는 동안의 쓰기는 기록되지 않는다. 그 일은 ``schema_version``을 올린다. ``fts``는
    FTS5의 평균 레코드(id 1)와 구조 레코드(id 10)다. 토큰이 있는 행의 쓰기는 구조 레코드를 바꾸므로 원문을
    거치지 않은 FTS 쓰기도 드러난다. 토큰이 없는 행의 수정과 그림자 표를 직접 고치는 SQL은 드러나지 않는다.
    """

    schema_version: int
    seq: int
    tag: int
    fts: tuple[bytes, ...]


def installed(conn: sqlite3.Connection) -> bool:
    """표와 트리거의 정의가 정확히 같고 표에 다른 트리거가 없으며 표지가 남아 있는지."""
    return {tuple(row) for row in conn.execute(
        f"SELECT type, name, sql FROM main.sqlite_master WHERE name IN ({_NAMES}) "
        f"OR (type = 'trigger' AND tbl_name = '{TABLE}' COLLATE NOCASE)"
    )} == _DEFINITIONS and conn.execute(
        f"SELECT 1 FROM main.{FTS}_data WHERE id = ?", (_MARK_ID,)).fetchone() is not None


def position(conn: sqlite3.Connection) -> Position | None:
    """열린 읽기 스냅숏의 위치. 기록을 믿을 수 없으면 ``None``이다."""
    if not installed(conn):
        return None
    row = conn.execute(f"SELECT seq, tag FROM main.{TABLE} ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        return None
    records = conn.execute(f"SELECT block FROM main.{FTS}_data WHERE id IN (1, 10) ORDER BY id")
    return Position(conn.execute("PRAGMA main.schema_version").fetchone()[0], row[0], row[1],
                    tuple(bytes(block) for block, in records))


def covers(conn: sqlite3.Connection, old: Position, now: Position) -> bool:
    """``now``의 스냅숏에 ``old`` 뒤의 기록이 빠짐없이 있는지. 아니면 바뀐 원문을 가려낼 수 없다.

    새 기록이 없으면 거짓이다. 그런데도 위치가 다르면 기록되지 않은 FTS 쓰기나 다른 이력이다.
    """
    if old.schema_version != now.schema_version or old.seq >= now.seq:
        return False
    count, tag = conn.execute(
        f"SELECT count(*), max(CASE WHEN seq = :seq THEN tag END) FROM main.{TABLE} WHERE seq >= :seq",
        {"seq": old.seq},
    ).fetchone()
    return count == now.seq - old.seq + 1 and tag == old.tag


def install(conn: sqlite3.Connection, certified: tuple[str, ...] = ()) -> None:
    """열린 쓰기 트랜잭션에서 표, 트리거와 표지를 새로 만든다. 옛 행을 채우지 않으므로 저장소 크기와 무관하다.

    첫 행은 위치의 바탕이다. 실패하면 저장점까지 되돌리고 예외를 올린다.

    ``certified``는 rowid 보호의 인증(#918)을 둘 수 있는 FTS 색인이다. 이 DDL은 ``schema_version``만
    바꾸고 색인을 건드리지 않는다. 그래서 바로 앞에서 유효했던 인증을 새 값으로 이어 적는다. 유효하지
    않은 인증은 지우며 다음 보호 쓰기가 색인을 읽어 다시 만든다(``kept_over_ddl``).
    """
    conn.execute("SAVEPOINT source_change_log")
    try:
        with _rowid_guard.kept_over_ddl(conn, certified):
            for name in TRIGGERS:
                conn.execute(f"DROP TRIGGER IF EXISTS main.{name}")
            conn.execute(f"DROP TABLE IF EXISTS main.{TABLE}")
            conn.execute(TABLE_DDL)
            for sql in TRIGGERS.values():
                conn.execute(sql)
            conn.execute(f"INSERT INTO main.{TABLE}(tag) VALUES (random())")
            conn.execute(f"REPLACE INTO main.{FTS}_data(id, block) VALUES (?, x'')", (_MARK_ID,))
    except BaseException:
        # SQLite가 트랜잭션 전체를 이미 되돌렸으면 저장점도 없다.
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT source_change_log")
            conn.execute("RELEASE SAVEPOINT source_change_log")
        raise
    conn.execute("RELEASE SAVEPOINT source_change_log")
