"""판본 소유 행의 조회와 예약 id 판정(#808 계약 9.3절, 10절).

적재기, 증분 마감, 벡터 쓰기 함수, 운영 도구가 이 함수들을 함께 쓴다. 판본 표가 없는 파일에서는 모든
조회가 빈 결과다. 그래서 판본 데이터가 없는 저장소의 기존 동작은 바뀌지 않는다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any

from opencrab.versions.errors import ReservedIdError, VersionOwnedRowError
from opencrab.versions.schema import MARKER_OPEN, RESERVED_PREFIXES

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


def pack_has_versions(conn: sqlite3.Connection, pack_id: str) -> bool:
    if not tables_present(conn):
        return False
    return conn.execute(
        "SELECT 1 FROM main.logical_targets WHERE pack_id = ? LIMIT 1", (pack_id,)
    ).fetchone() is not None


def check_vector_write(conn: sqlite3.Connection, ids: Iterable[Any]) -> None:
    """``vec0`` 쓰기 함수의 보호(#807 모델 8.1절). ``vec0``는 트리거를 받지 않는다.

    판본 소유 원문 id의 벡터는 바꾸거나 지우지 못한다. 예약 id의 새 벡터는 기록 표식이 열린 판본 쓰기
    트랜잭션만 쓴다.
    """
    values = [v for v in ids if isinstance(v, str)]
    if not values or not tables_present(conn):
        if any(is_reserved(v) for v in values):
            raise ReservedIdError(next(v for v in values if is_reserved(v)))
        return
    owned = owned_source_ids(conn, values)
    if owned:
        raise VersionOwnedRowError("version_content_immutable", sorted(owned)[0])
    reserved = [v for v in values if is_reserved(v)]
    if reserved and not marker_open(conn):
        raise ReservedIdError(reserved[0])
