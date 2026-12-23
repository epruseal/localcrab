"""문서 저장소의 선택 색인을 운영자가 만들고 지우는 명령의 본체(#975, #1056).

색인이 없어도 답은 같다. 팩 하나의 문서 조회와 사용자 하나의 사용량 집계가 표 전체를 읽을 뿐이다. 저장소를
열거나 쓰는 일로 만들지 않는 까닭은 ``incoming_edge_index``와 같다. 절차는 ``docs/migrations.md``의
"문서 저장소의 선택 색인" 절에 있다.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from typing import Any

from opencrab.pack.incoming_edge_index import read_store
from opencrab.stores._sql_doc_base import DOCUMENT_INDEXES
from opencrab.stores._sqlite_base import optional_index_names
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError

NAMES = tuple(index.name for index in DOCUMENT_INDEXES)


def status(settings: Any, names: Sequence[str] = NAMES) -> dict[str, Any]:
    """고른 색인마다 유무를 낸다. 이름이 달라도 정의가 같은 색인이 있으면 있는 것이다. ``names``는 그 색인들이다."""
    def state(conn: sqlite3.Connection) -> dict[str, Any]:
        tables = {row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'")}
        if not {index.table for index in DOCUMENT_INDEXES} <= tables:
            raise AdminError("unsupported_layout", "the store has no current document tables", RC_UNSUPPORTED)
        chosen = [index for index in DOCUMENT_INDEXES if index.name in names]
        found = optional_index_names(conn, chosen)
        return {"indexes": {index.name: index.name in found for index in chosen},
                "names": [name for same in found.values() for name in same]}

    return read_store(settings, "doc_store.db", state)


def change(settings: Any, names: Sequence[str] = NAMES, *, present: bool) -> dict[str, Any]:
    """고른 색인을 만들거나 지운다. 이미 그 상태인 것은 그대로 둔다.

    ``changed``는 만들거나 지운 색인의 이름이다. ``seconds``는 잠금을 기다린 시간을 포함한다.
    """
    from opencrab.stores.factory import make_doc_store

    before = status(settings, names)["indexes"]
    started = time.monotonic()
    changed: list[str] = []
    if any(held != present for held in before.values()):
        docs = make_doc_store(settings)
        try:
            changed = docs.set_document_indexes(before, present)
        finally:
            docs.close()
    return {"indexes": dict.fromkeys(before, present), "changed": changed,
            "seconds": round(time.monotonic() - started, 2)}
