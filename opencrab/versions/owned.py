"""판본 소유 행의 조회와 예약 id 판정(#808 계약 9.3절, 10절).

적재기, 증분 마감, 벡터 쓰기 함수, 운영 도구가 이 함수들을 함께 쓴다. 판본 표가 없는 파일에서는 모든
조회가 빈 결과다. 그래서 판본 데이터가 없는 저장소의 기존 동작은 바뀌지 않는다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from typing import Any

from opencrab.versions.errors import ReservedIdError, VersionOwnedRowError
from opencrab.versions.schema import (
    LOADER_TABLE,
    MARKER_OPEN,
    RESERVED_PREFIXES,
    LoaderTableState,
    loader_table_state,
)

_CHUNK = 500


def is_reserved(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(RESERVED_PREFIXES)


def reject_reserved(*ids: Any) -> None:
    """기존 쓰기 경로의 입구 검사. 예약 접두사 id를 쓰기 전에 거부한다(W-07)."""
    for value in ids:
        if is_reserved(value):
            raise ReservedIdError(value)


def tables_present(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='content_sources'"
    ).fetchone() is not None


def marker_open(conn: sqlite3.Connection) -> bool:
    if not tables_present(conn):
        return False
    return bool(conn.execute(f"SELECT {MARKER_OPEN}").fetchone()[0])


def _chunks(values: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start:start + _CHUNK]


def _subset(conn: sqlite3.Connection, sql: str, ids: Iterable[Any]) -> set[str]:
    values = sorted({v for v in ids if isinstance(v, str)})
    out: set[str] = set()
    for part in _chunks(values):
        marks = ",".join("?" * len(part))
        out.update(row[0] for row in conn.execute(sql.format(marks=marks), part))
    return out


def owned_source_ids(conn: sqlite3.Connection, ids: Iterable[Any]) -> set[str]:
    """판본 개정본이 소유한 원문 id(같은 id의 벡터도 보호된다)."""
    if not tables_present(conn):
        return set()
    return _subset(conn, "SELECT source_id FROM main.content_sources WHERE source_id IN ({marks})", ids)


def version_owned_now(graph: Any, ids: set[str]) -> set[str]:
    """`ids` 가운데 지금 판본 소유인 id(논리 대상, 개정본, 원문). 판본 표가 없으면 빈 집합이다."""
    from opencrab.versions import pg_delete

    if pg_delete.applies(graph):
        return pg_delete.owned_now(graph, ids)
    shared = getattr(graph, "shared_file", None)
    if shared is None or not ids:
        return set()
    conn = shared.connection()
    return owned_node_ids(conn, ids) | owned_source_ids(conn, ids)


def owned_node_ids(conn: sqlite3.Connection, ids: Iterable[Any]) -> set[str]:
    """논리 대상 노드와 개정본 노드 id."""
    if not tables_present(conn):
        return set()
    return (_subset(conn, "SELECT content_id FROM main.content_revisions WHERE content_id IN ({marks})", ids)
            | _subset(conn, "SELECT logical_id FROM main.logical_targets WHERE logical_id IN ({marks})", ids))


def owned_content_ids(conn: sqlite3.Connection, ids: Iterable[Any]) -> set[str]:
    if not tables_present(conn):
        return set()
    return _subset(conn, "SELECT content_id FROM main.content_revisions WHERE content_id IN ({marks})", ids)


def pack_owned(conn: sqlite3.Connection, pack_id: str) -> dict[str, set]:
    """팩 하나의 판본 소유 id 집합(#808 계약 10.1절의 다섯 가지).

    ``targets``는 논리 대상, ``contents``는 개정본 노드, ``sources``는 원문과 같은 id의 벡터,
    ``nodes``는 둘의 합집합이다. 엣지는 개정본에서 나가는 엣지의 출발 id로 판정한다.
    """
    empty: dict[str, set] = {"targets": set(), "contents": set(), "sources": set(), "nodes": set()}
    if not tables_present(conn):
        return empty
    targets = {r[0] for r in conn.execute("SELECT logical_id FROM main.logical_targets WHERE pack_id = ?",
                                          (pack_id,))}
    contents = {r[0] for r in conn.execute(
        "SELECT r.content_id FROM main.content_revisions r JOIN main.versions v ON v.version_id = r.version_id "
        "WHERE v.pack_id = ?", (pack_id,))}
    sources = {r[0] for r in conn.execute(
        "SELECT cs.source_id FROM main.content_sources cs JOIN main.content_revisions r "
        "ON r.content_id = cs.content_id JOIN main.versions v ON v.version_id = r.version_id WHERE v.pack_id = ?",
        (pack_id,))}
    return {"targets": targets, "contents": contents, "sources": sources, "nodes": targets | contents}


def pack_versions_of_targets(conn: sqlite3.Connection, pack_id: str, logical_ids: Iterable[Any]) -> list[str]:
    """팩의 판본 가운데 논리 대상이 ``logical_ids``에 든 판본 id. 마감 보고에 쓴다(#808 계약 10.2절)."""
    if not tables_present(conn):
        return []
    values = sorted({v for v in logical_ids if isinstance(v, str)})
    found: set[str] = set()
    for part in _chunks(values):
        marks = ",".join("?" * len(part))
        found.update(row[0] for row in conn.execute(
            f"SELECT version_id FROM main.versions WHERE pack_id = ? AND logical_id IN ({marks})",  # noqa: S608
            [pack_id, *part]))
    return sorted(found)


def check_vector_write(conn: sqlite3.Connection, ids: Iterable[Any], *, inserting: bool = True) -> None:
    """``vec0`` 쓰기 함수의 보호(#807 모델 8.1절). ``vec0``는 트리거를 받지 않는다.

    판본 소유 원문 id의 벡터는 바꾸거나 지우지 못한다. 예약 id의 새 벡터는 기록 표식이 열린 판본 쓰기
    트랜잭션만 쓴다. 삭제(``inserting=False``)는 소유 검사만 받는다. 팩 삭제가 판본 표를 지운 뒤의
    예약 id 행은 더 이상 판본 소유가 아니기 때문이다.
    """
    values = [v for v in ids if isinstance(v, str)]
    present = bool(values) and tables_present(conn)
    if present:
        owned = owned_source_ids(conn, values)
        if owned:
            raise VersionOwnedRowError("version_content_immutable", sorted(owned)[0])
    if not inserting:
        return
    reserved = [v for v in values if is_reserved(v)]
    if reserved and not (present and marker_open(conn)):
        raise ReservedIdError(reserved[0])


_VERSIONS_OF_PACK = "(SELECT version_id FROM main.versions WHERE pack_id = :p)"
# 팩 하나의 판본 행. 지우는 순서다.
_PACK_ROWS = (
    ("state_evidence", f"version_id IN {_VERSIONS_OF_PACK}"),
    ("version_states", f"version_id IN {_VERSIONS_OF_PACK}"),
    ("content_sources", "content_id IN (SELECT content_id FROM main.content_revisions "
                        f"WHERE version_id IN {_VERSIONS_OF_PACK})"),
    ("content_revisions", f"version_id IN {_VERSIONS_OF_PACK}"),
    ("versions", "pack_id = :p"),
    ("result_units", "logical_id IN (SELECT logical_id FROM main.logical_targets WHERE pack_id = :p)"),
    ("logical_targets", "pack_id = :p"),
)


def delete_pack_versions(conn: sqlite3.Connection, pack_id: str) -> dict[str, int]:
    """팩 하나의 판본 이력을 지운다(#807 모델 10.3절, #808 계약 11.1절).

    호출자는 같은 트랜잭션에 그 팩의 ``pending`` 삭제 작업을 둔다. 트리거가 그 조건으로만 삭제를 받는다.
    ``record_tx``와 ``record_clock``은 지우지 않는다. 적재 기록 표의 그 팩 행도 지운다(#848). 같은 이름으로
    다시 만든 팩이 옛 팩의 빌드 기록을 물려받지 않게 하기 위해서다.
    """
    out: dict[str, int] = {}
    layout = loader_table_state(conn)
    if layout == LoaderTableState.MISMATCH:
        raise RuntimeError("version_loader_builds differs from the expected definition")
    if layout == LoaderTableState.OK:
        out[LOADER_TABLE] = conn.execute(f"DELETE FROM main.{LOADER_TABLE} WHERE pack_id = ?",  # noqa: S608
                                         (pack_id,)).rowcount
    if not tables_present(conn):
        return out
    out.update({table: conn.execute(f"DELETE FROM main.{table} WHERE {where}", {"p": pack_id}).rowcount  # noqa: S608
                for table, where in _PACK_ROWS})
    return out


def pack_version_rows(conn: sqlite3.Connection, pack_id: str) -> Iterator[tuple[str, sqlite3.Cursor]]:
    """``delete_pack_versions``가 지울 행을 표마다 읽는다."""
    if loader_table_state(conn) == LoaderTableState.OK:
        yield LOADER_TABLE, conn.execute(f"SELECT * FROM main.{LOADER_TABLE} WHERE pack_id = ?", (pack_id,))  # noqa: S608
    if tables_present(conn):
        for table, where in _PACK_ROWS:
            yield table, conn.execute(f"SELECT * FROM main.{table} WHERE {where}", {"p": pack_id})  # noqa: S608
