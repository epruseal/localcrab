"""단일 모드 FTS 보호 판정의 연결별 정결 인증(#777).

보호 쓰기는 rowid X가 비어 있는지 묻는다. 덮개 행(docsize, 원본은 content도)은 호출자가
점 조회로 먼저 확인한다. 이 모듈은 덮개 행이 없을 때 "X에 게시물이 있는가"를 답한다.
fts5vocab instance의 ``WHERE doc=?`` 조회는 doc으로 찾아갈 길이 없어 빈 rowid마다 색인
전체를 읽는다. 그래서 색인마다 더러운 rowid 집합 D를 한 번 계산해 둔다.

- count(X)는 어휘 instance에서 doc = X인 행 수다.
- size(X)는 docsize ``sz``의 SQLite varint 합이다. docsize가 없으면 0이다.
- count(X)와 size(X)가 다르면 X는 D에 든다. content를 주면 content 행과 docsize 행 가운데
  하나만 있는 X도 D에 든다.

X가 D에 없으면 게시물이 없다고 답한다. X가 D에 있으면 종전 정확 조회를 한다. 판정은
FTS5가 쓴 그림자 행 값에 기댄다. 그림자 표를 직접 고친 값은 비교 밖이다.

인증은 만들 때 읽은 증거 세 값이 지금 값과 같고 연결이 작업 단위 안의 트랜잭션에 있을
때만 쓴다. 세 값은 ``PRAGMA data_version``(다른 연결의 커밋), main의 ``PRAGMA
schema_version``(DDL)과 연결의 쓰기 세대다. 쓰기 세대는 아래 사건마다 오른다.

- 바깥 작업 단위가 시작할 때 ``total_changes``가 직전 단위가 끝날 때 값과 다르다.
- 바깥 작업 단위가 커밋하지 못하고 끝난다.
- 제품 코드의 저장점 롤백과 보호 판정을 거치지 않는 제품 FTS 쓰기가 ``touch``를 부른다.

상태는 연결마다 하나인 파이썬 객체에 둔다. ``SharedSqliteFile``이 연결을 만들 때 등록하고
닫을 때 뺀다. 등록되지 않은 연결은 늘 정확 조회를 한다. 설계는 #777 이슈에 있다.
"""

from __future__ import annotations

import heapq
import sqlite3
import threading
import time
from collections.abc import Callable

# 한 증거 기간에 정확 조회가 이만큼 쌓여야 인증을 만든다. 운영 값이다.
OPEN_AFTER = 8
# 참이면 그 기간의 정확 조회 시간이 직전 인증 계산 시간 이상일 때만 인증을 만든다.
MATCH_BUILD_TIME = True


def varint(blob: bytes, i: int) -> tuple[int, int]:
    """SQLite varint 하나를 읽는다. 7비트 묶음을 큰 쪽부터 쓰고 9번째 바이트는 8비트다."""
    value = 0
    for _ in range(8):
        byte = blob[i]
        i += 1
        value = (value << 7) | (byte & 0x7F)
        if byte < 0x80:
            return value, i
    return (value << 8) | blob[i], i + 1


def size_total(blob: bytes | None) -> int:
    """docsize ``sz``의 열별 토큰 수를 더한다."""
    total, i = 0, 0
    data = blob or b""
    while i < len(data):
        value, i = varint(data, i)
        total += value
    return total


def dirty_rowids(conn: sqlite3.Connection, vocab: str, docsize: str,
                 content: str | None = None) -> frozenset[int]:
    """더러운 rowid 집합 D를 계산한다. 세 정렬 흐름을 합쳐 한 번에 읽는다."""
    counts = ((row[0], 0, row[1]) for row in conn.execute(
        f"SELECT doc, count(*) FROM {vocab} GROUP BY doc ORDER BY doc"))
    sizes = ((row[0], 1, size_total(row[1])) for row in conn.execute(
        f"SELECT id, sz FROM {docsize} ORDER BY id"))
    streams = [counts, sizes]
    if content is not None:
        streams.append((row[0], 2, 0) for row in conn.execute(
            f"SELECT id FROM {content} ORDER BY id"))
    dirty: set[int] = set()
    current: int | None = None
    seen: dict[int, int] = {}

    def close() -> None:
        if seen.get(0, 0) != seen.get(1, 0):
            dirty.add(current)
        elif content is not None and (2 in seen) != (1 in seen):
            dirty.add(current)

    for rowid, tag, value in heapq.merge(*streams):
        if rowid != current:
            if current is not None:
                close()
            current, seen = rowid, {}
        seen[tag] = value
    if current is not None:
        close()
    return frozenset(dirty)


class _Period:
    """한 색인의 증거 기간 상태."""

    __slots__ = ("evidence", "dirty", "probes", "probe_seconds")

    def __init__(self, evidence: tuple[int, int, int]) -> None:
        self.evidence = evidence
        self.dirty: frozenset[int] | None = None
        self.probes = 0
        self.probe_seconds = 0.0


class Guard:
    """연결 하나의 쓰기 세대와 색인별 인증."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.generation = 0
        self.in_unit = False
        self.unit_end_changes = conn.total_changes
        self.last_build_seconds = 0.0
        self.periods: dict[str, _Period] = {}

    def touch(self) -> None:
        self.generation += 1

    def unit_begin(self, conn: sqlite3.Connection) -> None:
        if conn.total_changes != self.unit_end_changes:
            self.generation += 1
        self.in_unit = True

    def unit_end(self, conn: sqlite3.Connection, committed: bool) -> None:
        if not committed:
            self.generation += 1
        self.unit_end_changes = conn.total_changes
        self.in_unit = False

    def has_postings(self, conn: sqlite3.Connection, table: str, rowid: int,
                     certificate: Callable[[], frozenset[int]],
                     exact: Callable[[], bool]) -> bool:
        evidence = (
            int(conn.execute("PRAGMA data_version").fetchone()[0]),
            int(conn.execute("PRAGMA main.schema_version").fetchone()[0]),
            self.generation,
        )
        period = self.periods.get(table)
        if period is None or period.evidence != evidence:
            period = _Period(evidence)
            self.periods[table] = period
        if self.in_unit and conn.in_transaction:
            if period.dirty is None and period.probes >= OPEN_AFTER and (
                not MATCH_BUILD_TIME or period.probe_seconds >= self.last_build_seconds
            ):
                started = time.monotonic()
                period.dirty = certificate()
                self.last_build_seconds = time.monotonic() - started
            if period.dirty is not None:
                return rowid in period.dirty and exact()
        started = time.monotonic()
        found = exact()
        period.probes += 1
        period.probe_seconds += time.monotonic() - started
        return found


# sqlite3.Connection은 약한 참조를 받지 않으므로 id를 열쇠로 연결과 함께 둔다.
_registry: dict[int, tuple[sqlite3.Connection, Guard]] = {}
_registry_lock = threading.Lock()


def register(conn: sqlite3.Connection) -> None:
    with _registry_lock:
        _registry[id(conn)] = (conn, Guard(conn))


def unregister(conn: sqlite3.Connection) -> None:
    with _registry_lock:
        entry = _registry.get(id(conn))
        if entry is not None and entry[0] is conn:
            del _registry[id(conn)]


def lookup(conn: object) -> Guard | None:
    with _registry_lock:
        entry = _registry.get(id(conn))
    if entry is None or entry[0] is not conn:
        return None
    return entry[1]


def touch(conn: object) -> None:
    """보호 판정을 거치지 않는 FTS 쓰기나 저장점 롤백 뒤에 그 연결의 인증을 버린다."""
    guard = lookup(conn)
    if guard is not None:
        guard.touch()


def unit_begin(conn: object) -> None:
    guard = lookup(conn)
    if guard is not None:
        guard.unit_begin(conn)  # type: ignore[arg-type]


def unit_end(conn: object, committed: bool) -> None:
    guard = lookup(conn)
    if guard is not None:
        guard.unit_end(conn, committed)  # type: ignore[arg-type]


def has_postings(conn: object, table: str, rowid: int,
                 certificate: Callable[[], frozenset[int]],
                 exact: Callable[[], bool]) -> bool:
    """덮개 행이 없는 rowid에 게시물이 있는지 답한다. 등록되지 않은 연결은 정확 조회만 한다."""
    guard = lookup(conn)
    if guard is None:
        return exact()
    return guard.has_postings(conn, table, rowid, certificate, exact)  # type: ignore[arg-type]
