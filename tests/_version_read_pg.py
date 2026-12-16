"""판본 읽기 등가 시험의 PostgreSQL 대역(#840 D-13, #809 계약 Q-T12).

PostgreSQL에는 아직 판본 표가 없다(U5 전, S-13). 이 도우미는 시험 PostgreSQL에 새 스키마를 만들고
SQLite 판본 DDL을 방언 형으로 옮겨 판본 표를 만든다. 제품의 PostgreSQL 쓰기 경로는 열지 않는다.
SQLite 쓰기 하나가 끝날 때마다 ``sync``가 그 순번의 결과를 PostgreSQL 트랜잭션 하나로 옮긴다. 그래서
첫 페이지 뒤의 추가, 정정, 철회도 두 백엔드에서 같은 순번으로 생긴다.

스키마는 두 형태다. ``incarnation=False``는 지금 배치(``packs``에 세대 열 없음), ``True``는 U5 형태다.
U5 형태는 ``incarnation``과 함께 구성 세대 ``member_gen``(#809 계약 9.2절, #843)을 둔다.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from types import SimpleNamespace
from typing import Any

from opencrab.versions import read_sql
from opencrab.versions import schema as vschema

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")

_TABLES = ("record_tx", "record_clock", "logical_targets", "result_units", "versions", "content_revisions",
           "content_sources", "version_states", "state_evidence")
_GRAPH = ("graph_nodes", "graph_edges")
_DOCS = ("doc_sources", "doc_source_integrity")
_JSON_COLS = {"graph_nodes": {"properties"}, "graph_edges": {"properties"}, "doc_sources": {"metadata"},
              "doc_source_integrity": {"source_integrity"}}


def pg_ddl(ddl: str) -> str:
    """SQLite 판본 표 DDL을 PostgreSQL 형으로 옮긴다. 외래 키는 뺀다. 쓰기 검사는 SQLite가 이미 했다."""
    out = re.sub(r",\s*FOREIGN KEY \([^)]*\) REFERENCES \w+\([^)]*\)( ON UPDATE CASCADE)?", "", ddl)
    out = re.sub(r"\s+REFERENCES \w+\([^)]*\)( DEFERRABLE INITIALLY DEFERRED)?", "", out)
    return out.replace("INTEGER", "BIGINT")


class PgMirror:
    def __init__(self, sqlite_env: Any, *, incarnation: bool) -> None:
        from sqlalchemy import create_engine, text

        from opencrab.stores._pg_url import normalize_pg_url
        from opencrab.stores.pg_doc_store import PgDocStore
        from opencrab.stores.pg_graph_store import PGGraphStore

        assert PG_URL
        self.text = text
        self.src = sqlite_env
        self.incarnation = incarnation
        self.schema = f"t840_{uuid.uuid4().hex[:12]}"
        self.engine = create_engine(normalize_pg_url(PG_URL))
        self.graph = PGGraphStore(self.engine, schema=self.schema)
        self.docs = PgDocStore(self.engine, schema=self.schema)
        self.sql = SimpleNamespace(_engine=self.engine)
        with self.engine.begin() as conn:
            conn.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            for ddl in vschema.TABLE_DDL:
                conn.execute(text(pg_ddl(ddl)))
            gen = ", incarnation TEXT NOT NULL, member_gen BIGINT NOT NULL DEFAULT 0" if incarnation else ""
            conn.execute(text("CREATE TABLE packs (pack_id TEXT PRIMARY KEY, owner_id TEXT, visibility TEXT, "
                              f"status TEXT{gen})"))
            for ddl in read_sql.pg_index_ddl(self.schema):
                conn.execute(text(ddl))
        self.sync()

    def context(self) -> dict[str, Any]:
        return {"neo4j": self.graph, "mongo": self.docs, "chroma": None, "sql": self.sql}

    def _rows(self, table: str) -> tuple[list[str], list[tuple]]:
        cur = self.src.conn.execute(f"SELECT * FROM {table}")  # noqa: S608 -- 시험 표 이름
        cols = [d[0] for d in cur.description]
        return cols, cur.fetchall()

    def sync(self) -> None:
        """SQLite의 지금 상태를 PostgreSQL 트랜잭션 하나로 옮긴다."""
        text = self.text
        q = f'"{self.schema}".'
        with self.engine.begin() as conn:
            for table in _TABLES + _GRAPH + _DOCS:
                conn.execute(text(f"DELETE FROM {q}{table}"))
            conn.execute(text(f"DELETE FROM {q}packs"))
            extra = ["incarnation", "member_gen"] if self.incarnation else []
            names = ["pack_id", "owner_id", "visibility", "status", *extra]
            packs = self.src.conn.execute(f"SELECT {', '.join(names)} FROM packs").fetchall()  # noqa: S608
            for row in packs:
                conn.execute(text(f"INSERT INTO {q}packs ({', '.join(names)}) VALUES "
                                  f"({', '.join(':' + n for n in names)})"), dict(zip(names, row, strict=True)))
            for table in _TABLES + _GRAPH + _DOCS:
                cols, rows = self._rows(table)
                json_cols = _JSON_COLS.get(table, set())
                values = ", ".join(f"CAST(:{c} AS JSONB)" if c in json_cols else f":{c}" for c in cols)
                stmt = text(f"INSERT INTO {q}{table} ({', '.join(cols)}) VALUES ({values})")
                for row in rows:
                    params = dict(zip(cols, row, strict=True))
                    for c in json_cols:
                        if params[c] is not None and not isinstance(params[c], str):
                            params[c] = json.dumps(params[c])
                    conn.execute(stmt, params)

    def close(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(self.text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        self.engine.dispose()
