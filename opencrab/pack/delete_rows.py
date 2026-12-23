"""팩 삭제가 볼 행을 표마다 한 번의 읽기로 고른다(#1133).

삭제는 같은 행을 여러 방법으로 검사한다. 검사마다 표 전체를 읽으면 저장소가 클수록 쓰기 잠금이 길어진다. 그래서
검사가 볼 행을 먼저 한 번에 고르고, 검사는 고른 행만 본다.

고르는 조건은 어느 검사가 찾는 행도 빠지지 않게 넓다. 소유는 여기서 정하지 않는다. 정하는 것은 ``load``와
``delete_plan``의 검사다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

_TAGS = (("graph_nodes", "properties", "'pack_id'"), ("graph_edges", "properties", "'pack_id'"),
         ("doc_nodes", "properties", "'pack_id'"), ("doc_sources", "metadata", "'pack_id', 'source'"))


@dataclass(frozen=True)
class DeleteRows:
    """표마다 고른 행의 ``rowid``. ``params``가 비어 있으면 고르지 않은 것이고 모든 행을 본다."""

    params: dict[str, str] = field(default_factory=dict)

    def narrow(self, table: str) -> str:
        """``WHERE`` 바로 뒤에 붙일 조건. ``params``를 함께 바인딩한다."""
        return f"rowid IN (SELECT value FROM json_each(:rows_{table})) AND " if self.params else ""


ALL_ROWS = DeleteRows()


def find(conn: sqlite3.Connection, pack_id: str) -> DeleteRows:
    """``pack_id``의 것일 수 있는 행을 고른다. 호출자의 트랜잭션 안에서 부른다.

    - 표준 JSON이 아닌 행은 모두 고른다. 검사마다 읽는 방법이 달라 여기서 판단하지 않는다.
    - 태그가 이 id인 행을 고른다. 같은 키가 여러 번 있으면 모두 본다.
    - 태그가 글자나 null이 아닌 행은 모두 고른다. 숫자와 참은 여러 글자로 읽힌다.
    """
    return DeleteRows({f"rows_{table}": json.dumps([row[0] for row in conn.execute(
        f"SELECT rowid FROM main.{table} WHERE CASE WHEN json_valid({column}) THEN EXISTS ("  # noqa: S608
        f"SELECT 1 FROM json_each({column}) WHERE key IN ({keys}) AND type <> 'null' "
        f"AND (type <> 'text' OR value = ?)) ELSE 1 END", (pack_id,))])
        for table, column, keys in _TAGS})


def distinct(conn: sqlite3.Connection, table: str, column: str) -> list[str]:
    """색인의 첫 열에 있는 값. 같은 값을 건너뛰며 읽으므로 표 전체를 읽지 않는다."""
    return [row[0] for row in conn.execute(
        f"WITH RECURSIVE s(x) AS (SELECT min({column}) FROM {table} UNION ALL "  # noqa: S608
        f"SELECT (SELECT min({column}) FROM {table} WHERE {column} > s.x) FROM s WHERE s.x IS NOT NULL) "
        "SELECT x FROM s WHERE x IS NOT NULL")]
