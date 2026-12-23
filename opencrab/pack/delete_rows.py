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

_TAGS = (("graph_nodes", "properties", ("pack_id",)), ("graph_edges", "properties", ("pack_id",)),
         ("doc_nodes", "properties", ("pack_id",)), ("doc_sources", "metadata", ("pack_id", "source")))


@dataclass(frozen=True)
class DeleteRows:
    """표마다 고른 행의 ``rowid``. ``params``가 비어 있으면 고르지 않은 것이고 모든 행을 본다."""

    params: dict[str, str] = field(default_factory=dict)

    def table(self, name: str) -> str:
        """``FROM``에 쓸 표. ``params``를 함께 바인딩한다. 고른 행부터 읽는 순서를 ``CROSS JOIN``으로 고정한다.

        순서를 맡기면 ``ANALYZE``의 통계가 묵은 저장소에서 SQLite가 표 전체를 읽을 수 있다.
        """
        if not self.params:
            return f"main.{name}"
        return f"json_each(:rows_{name}) AS chosen CROSS JOIN main.{name} ON {name}.rowid = chosen.value"


ALL_ROWS = DeleteRows()


def find(conn: sqlite3.Connection, pack_id: str) -> DeleteRows:
    """``pack_id``의 것일 수 있는 행을 고른다. 호출자의 트랜잭션 안에서 부른다.

    - 표준 JSON이 아닌 행은 모두 고른다. 검사마다 읽는 방법이 달라 여기서 판단하지 않는다.
    - 태그가 이 id인 행을 고른다. 같은 키가 여러 번 있으면 모두 본다.
    - 태그가 글자나 null이 아닌 행은 모두 고른다. 숫자와 참은 여러 글자로 읽힌다.
    - ``json_extract``가 읽는 태그도 본다. 키에 NUL이 있으면 ``json_each``의 키와 다르게 읽는다.
    """
    found = {}
    for table, column, keys in _TAGS:
        names = ",".join(f"'{key}'" for key in keys)
        read = " OR ".join(f"json_type({column}, '$.{key}') NOT IN ('text', 'null') "
                           f"OR json_extract({column}, '$.{key}') = :pack" for key in keys)
        found[f"rows_{table}"] = json.dumps([row[0] for row in conn.execute(
            f"SELECT rowid FROM main.{table} WHERE CASE WHEN json_valid({column}) THEN EXISTS ("  # noqa: S608
            f"SELECT 1 FROM json_each({column}) WHERE key IN ({names}) AND type <> 'null' "
            f"AND (type <> 'text' OR value = :pack)) OR {read} ELSE 1 END", {"pack": pack_id})])
    return DeleteRows(found)


def distinct(conn: sqlite3.Connection, table: str, column: str) -> list[str]:
    """색인의 첫 열에 있는 값. 같은 값을 건너뛰며 읽으므로 표 전체를 읽지 않는다."""
    return [row[0] for row in conn.execute(
        f"WITH RECURSIVE s(x) AS (SELECT min({column}) FROM {table} UNION ALL "  # noqa: S608
        f"SELECT (SELECT min({column}) FROM {table} WHERE {column} > s.x) FROM s WHERE s.x IS NOT NULL) "
        "SELECT x FROM s WHERE x IS NOT NULL")]


def edges_at(conn: sqlite3.Connection, columns: str) -> tuple[str, str]:
    """한 노드에서 나가는 엣지와 들어오는 엣지를 읽는 두 문장. 매개변수는 노드 id 하나다.

    끝점의 색인을 이름으로 지정한다. 엣지가 한 노드에 몰렸다는 통계가 있으면 SQLite는 표 전체를 읽는다. 색인이
    없으면 지정하지 않는다.
    """
    def read(end: str) -> str:
        index = conn.execute(
            "SELECT i.name FROM pragma_index_list('graph_edges', 'main') i, pragma_index_xinfo(i.name, 'main') c "
            "WHERE i.partial = 0 AND c.seqno = 0 AND c.name = ? AND c.coll = 'BINARY' ORDER BY i.name", (end,)).fetchone()
        hint = ' INDEXED BY "{}"'.format(index[0].replace('"', '""')) if index else ""
        return f"SELECT {columns} FROM main.graph_edges{hint} WHERE {end} = ?"  # noqa: S608

    return read("from_id"), read("to_id")
