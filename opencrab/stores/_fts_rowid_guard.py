"""단일 모드 FTS 보호 판정의 저장 정결 인증(#777, #918).

보호 쓰기는 rowid X가 비어 있는지 묻는다. 덮개 행(docsize, 원본은 content도)은 호출자가
점 조회로 확인한다. 게시물은 fts5vocab instance의 ``WHERE doc=?``로만 정확히 볼 수 있고,
이 조회는 doc으로 찾아갈 길이 없어 색인 전체를 읽는다. 그래서 색인마다 인증 한 건을 만들어
색인 안에 두고 다음 쓰기가 이어 쓴다. 인증은 세 값이다.

- mark: 그 색인의 FTS5 평균 레코드와 구조 레코드, main ``schema_version``의 해시. FTS5는
  게시물을 넣는 flush마다 구조 레코드의 쓰기 계수를 올린다.
- high: 게시물이나 덮개 행이 있었던 가장 큰 rowid.
- dirty: 어긋난 rowid 집합 D. count(X)는 어휘 instance에서 doc = X인 행 수, size(X)는 docsize
  ``sz``의 varint 합이다. 두 값이 다른 X가 D에 든다. content가 있는 색인은 content 행과 docsize 행
  가운데 하나만 있는 X도 D에 든다.

mark가 지금 값과 같으면 다음 두 답은 색인을 읽지 않고도 옳다.

- high보다 큰 rowid에는 게시물이 없다.
- 지우기 전에 덮개 행이 있었고 D에 없는 rowid는 FTS 삭제 직후의 정확 조회가 비었다고 답한다.

둘째 답은 삭제 직후의 답일 뿐이다. 한 rowid에 게시물이 겹쳐 있으면 어휘 표는 새 세그먼트의 것만
보이고, 지운 뒤 FTS5가 세그먼트를 병합할 때 옛 게시물이 다시 드러날 수 있다. 정확 조회도 병합 전에는
이것을 보지 못한다. 그래서 유효한 인증이 있으면 새 문서는 비운 자리가 아니라 high보다 큰 자리에
넣는다. 인증이 없는 판정 없는 재색인은 자리를 옮기지 않으므로 고아가 있던 자리에 문서를 넣을 수 있다.

그 밖의 rowid는 정확 조회를 한다. 덮개 행만 지우는 직접 SQL은 mark를 바꾸지 않지만 두 답은
그래도 옳다. 첫째는 덮개 행에 기대지 않고, 둘째는 지우는 순간에 덮개 행을 확인한다. 이렇게 생긴
고아의 자리를 새 문서가 받으면 쓰기를 거부하지 않고 문서를 high 다음 자리로 옮긴다. high가 최대
정수이면 옮길 자리가 없으므로 정확 조회를 한다.

인증은 그 색인의 ``%_data`` 표에 FTS5가 쓰지 않는 id의 행으로 둔다. FTS5가 구조 레코드를
처음 값으로 되돌리는 명령(``delete-all``, ``rebuild``)은 이 표를 통째로 비우므로 인증도 함께
사라진다. 그래서 초기화 뒤 우연히 같은 mark가 나와도 옛 인증을 쓰지 않는다. 표를 지우고 다시
만드는 일도 같다. FTS5는 이 표를 자기 id로만 읽고 지운다(SQLite 3.53.1 ``fts5_index.c``의
rowid 정의와 ``fts5_storage.c``의 ``sqlite3Fts5StorageDeleteAll``).

인증과 색인은 같은 트랜잭션에서 바뀐다. 그래서 커밋, 롤백, 저장점 롤백, 비정상 종료 뒤에도
함께 움직인다. 이 모듈을 거치지 않은 FTS 쓰기(옛 코드, 직접 SQL)는 mark를 바꾸므로 인증이
저절로 무효가 된다. 판정은 FTS5가 쓴 그림자 행 값에 기댄다. 그림자 표의 값을 직접 고치는 일은
지원 범위 밖이다. 설계는 #918 이슈에 있다.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

MAX_ROWID = 9223372036854775807

# FTS5가 쓰는 %_data id는 1(평균), 10(구조)과 1 << 37 이상(세그먼트)이다. 원문 색인은
# _source_change_log의 표지가 _DIRTY_ID 다음 id를 쓴다.
_MARK_ID = 1 << 20
_DIRTY_ID = _MARK_ID + 1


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


def scan_rowids(conn: sqlite3.Connection, vocab: str, docsize: str,
                content: str | None = None) -> tuple[frozenset[int], int]:
    """색인 전체를 한 번 읽어 ``(D, 가장 큰 rowid)``를 낸다. 세 정렬 흐름을 합쳐 읽는다."""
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
    return frozenset(dirty), max(0, current or 0)


@dataclass
class Certificate:
    """한 FTS 색인의 인증. 값은 이 트랜잭션 안에서만 옳다."""

    fts: str
    high: int
    dirty: frozenset[int]
    dirty_changed: bool = False

    def clean_after_delete(self, rowid: int, covered: bool) -> bool:
        """``covered``는 삭제 직전에 덮개 행이 모두 있었는지다."""
        return covered and rowid not in self.dirty

    def never_used(self, rowid: int) -> bool:
        return rowid > self.high

    def wrote(self, rowid: int, *, was_empty: bool) -> None:
        """``rowid``에 문서를 넣었다. 비었음을 모르는 자리였으면 D에 넣는다."""
        self.high = max(self.high, rowid)
        if was_empty == (rowid in self.dirty):
            self.dirty = self.dirty - {rowid} if was_empty else self.dirty | {rowid}
            self.dirty_changed = True


def _mark(conn: sqlite3.Connection, fts: str) -> str:
    # 저장점을 열면 FTS5가 이 트랜잭션의 미반영 쓰기를 %_data로 보낸다. 먼저 보내지 않으면
    # 아래 레코드가 그 쓰기 앞의 값이다.
    conn.execute("SAVEPOINT fts_rowid_guard")
    conn.execute("RELEASE SAVEPOINT fts_rowid_guard")
    digest = hashlib.sha256(str(conn.execute("PRAGMA main.schema_version").fetchone()[0]).encode())
    for rowid, block in conn.execute(
        f"SELECT id, block FROM main.{fts}_data WHERE id IN (1, 10) ORDER BY id"
    ):
        digest.update(b"|%d:%d|" % (rowid, len(block)))
        digest.update(block)
    return digest.hexdigest()


def load(conn: sqlite3.Connection, fts: str) -> Certificate | None:
    """저장된 인증이 지금 색인에 맞으면 돌려준다. 없거나, 맞지 않거나, 읽을 수 없으면 ``None``이다."""
    rows = {row[0]: row[1] for row in conn.execute(
        f"SELECT id, block FROM main.{fts}_data WHERE id IN (?, ?)", (_MARK_ID, _DIRTY_ID)
    )}
    if len(rows) != 2:
        return None
    try:
        mark, high = json.loads(rows[_MARK_ID])
        dirty = frozenset(json.loads(rows[_DIRTY_ID]))
    except (TypeError, ValueError):
        return None
    return Certificate(fts, high, dirty) if mark == _mark(conn, fts) else None


def acquire(conn: sqlite3.Connection, fts: str, vocab: str, content: str | None = None) -> Certificate:
    """유효한 인증을 돌려준다. 없으면 색인을 한 번 읽어 만든다."""
    certificate = load(conn, fts)
    if certificate is None:
        dirty, high = scan_rowids(conn, vocab, f"main.{fts}_docsize", content)
        certificate = Certificate(fts, high, dirty, dirty_changed=True)
        save(conn, certificate)
    return certificate


def save(conn: sqlite3.Connection, certificate: Certificate) -> None:
    """이 모듈의 규칙을 지킨 FTS 쓰기 뒤에 인증을 지금 색인에 맞춘다."""
    sql = f"REPLACE INTO main.{certificate.fts}_data(id, block) VALUES (?, ?)"
    if certificate.dirty_changed:
        conn.execute(sql, (_DIRTY_ID, json.dumps(sorted(certificate.dirty)).encode()))
        certificate.dirty_changed = False
    mark = _mark(conn, certificate.fts)
    conn.execute(sql, (_MARK_ID, json.dumps([mark, certificate.high]).encode()))


@contextlib.contextmanager
def kept_over_ddl(conn: sqlite3.Connection, indexes: Iterable[str]) -> Iterator[None]:
    """FTS 색인을 건드리지 않는 DDL의 앞뒤를 감싸, 유효했던 인증을 새 ``schema_version``에 맞춘다.

    호출자의 쓰기 트랜잭션 안에서 쓴다. FTS 가상 표가 없는 색인은 건너뛴다. ``%_data``와 이름만 같은 일반
    표의 행은 지우지 않는다. 유효하지 않은 인증은 지운다. 백업을 복원한
    파일은 ``schema_version``이 원본보다 작으므로, 남겨 두면 DDL을 되풀이하는 동안 값이 다시 같아져 인증이
    되살아날 수 있다. 다음 보호 쓰기가 색인을 읽어 다시 만든다. 블록의 예외는 그대로 올리고 아무것도 적지
    않는다.
    """
    held = {fts: load(conn, fts) for fts in indexes if conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = ? AND sql LIKE 'CREATE VIRTUAL TABLE%'",
        (fts,)).fetchone()}
    yield
    for fts, certificate in held.items():
        if certificate is None:
            conn.execute(f"DELETE FROM main.{fts}_data WHERE id IN (?, ?)", (_MARK_ID, _DIRTY_ID))
        else:
            save(conn, certificate)
