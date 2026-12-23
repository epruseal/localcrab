"""문서 저장소의 선택 색인(#975, #1056)을 시험에서 다루는 도우미."""

from __future__ import annotations

import contextlib
import sqlite3
from typing import Any

from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sql_doc_base import DOCUMENT_INDEXES

NAMES = [index.name for index in DOCUMENT_INDEXES]
CREATE = {index.name: SQLITE.render_index(index) for index in DOCUMENT_INDEXES}


def drop_document_indexes(where: Any) -> None:
    """옛 저장소의 모양으로 만든다. 색인이 있으면 SQLite가 JSON이 아닌 행을 거부한다."""
    if isinstance(where, sqlite3.Connection):
        for name in NAMES:
            where.execute(f"DROP INDEX IF EXISTS {name}")
        return
    with contextlib.closing(sqlite3.connect(where)) as conn:
        drop_document_indexes(conn)
        conn.commit()


def present(where: Any) -> list[str]:
    if isinstance(where, sqlite3.Connection):
        held = {row[0] for row in where.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        return [name for name in NAMES if name in held]
    with contextlib.closing(sqlite3.connect(where)) as conn:
        return present(conn)
