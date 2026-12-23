"""PostgreSQL 판본 운영 시험의 환경(#881).

시험 PostgreSQL(``OPENCRAB_PG_TEST_URL``)에 고유 이름 스키마를 만들고, 그 스키마를 검색 경로 첫 자리로 둔
DSN으로 네 저장소를 연다. 벡터 확장은 ``public``에 있으므로 검색 경로 둘째 자리에 ``public``을 둔다.
닫을 때 스키마를 통째로 지운다.

``python tests/_version_pg_env.py --write-catalog``는 빈 스키마에 판본 객체를 설치하고 기대 카탈로그
``opencrab/versions/pg_catalog_expected.py``를 다시 쓴다. 판본 DDL을 바꾸면 이 명령으로 다시 만들고 diff를
검토한다.
"""

from __future__ import annotations

import contextlib
import os
import pprint
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
VEC = "vecs"
DIM = 3
CATALOG_PATH = Path(__file__).resolve().parent.parent / "opencrab" / "versions" / "pg_catalog_expected.py"


def embed(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2, 0.3] for _ in texts]


def scoped_url(schema: str) -> str:
    assert PG_URL
    sep = "&" if "?" in PG_URL else "?"
    return f"{PG_URL}{sep}options=-csearch_path%3D{schema}%2Cpublic"


def admin_engine() -> Any:
    from sqlalchemy import create_engine

    from opencrab.stores._pg_url import normalize_pg_url

    assert PG_URL
    return create_engine(normalize_pg_url(PG_URL))


class PgVersionEnv:
    """고유 스키마 하나와 그 위의 네 저장소. ``target``은 판본 운영 명령의 대상이다."""

    def __init__(self, *, prefix: str = "t881", vector_table: str | None = VEC) -> None:
        from sqlalchemy import create_engine, event, text

        from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
        from opencrab.stores.pg_doc_store import PgDocStore
        from opencrab.stores.pg_graph_store import PGGraphStore
        from opencrab.stores.pg_vector_store import PgVectorStore
        from opencrab.stores.sql_store import SQLStore
        from opencrab.versions import admin_pg

        self.text = text
        self.schema = f"{prefix}_{uuid.uuid4().hex[:10]}"
        self._admin = admin_engine()
        self._opened: list[Any] = []
        event.listen(self._admin, "connect", self._remember)
        with self._admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.url = scoped_url(self.schema)
        self.engine = create_engine(normalize_pg_url(self.url), connect_args=pg_connect_args(self.url))
        event.listen(self.engine, "connect", self._remember)
        self.sql = SQLStore(self.url, engine=self.engine)
        self.graph = PGGraphStore(self.engine, schema=self.schema)
        self.docs = PgDocStore(self.engine, schema=self.schema)
        self.vec = PgVectorStore(self.engine, embed, dim=DIM, collection_name=vector_table or VEC)
        self.target = admin_pg.PgTarget(self.engine, self.schema, vector_table)

    # ------------------------------------------------------------------

    def q(self, sql: str, **params: Any) -> list[tuple]:
        """시험 질의 하나(읽기 또는 쓰기)를 자기 트랜잭션에서 실행한다."""
        with self.engine.begin() as conn:
            res = conn.execute(self.text(sql), params)
            return [tuple(r) for r in res.fetchall()] if res.returns_rows else []

    def install(self) -> dict[str, Any]:
        from opencrab.versions import admin_pg

        with only_sessions(set()):
            return admin_pg.install_apply(self.target)

    def state(self) -> str:
        from opencrab.versions import pg_schema

        with self.engine.begin() as conn:
            return pg_schema.schema_state(conn, self.schema)

    def _remember(self, connection: Any, _record: Any) -> None:
        self._opened.append(connection)

    def close(self) -> int:
        """저장소와 엔진을 닫고, 그때까지 돌려받지 못한 연결 수를 낸다. 그 연결도 닫는다.

        닫은 엔진은 다시 접속하지 못한다. 엔진은 닫은 뒤에도 새 풀로 접속한다. 멈추지 않은 BM25 재빌드
        스레드가 그렇게 접속하면, 그 연결은 프로세스가 끝날 때까지 남아 뒤 시험의 몫을 쓴다.
        """
        from sqlalchemy import event

        def refuse(*_args: Any) -> None:
            raise RuntimeError("this test environment is closed")

        for store in (self.vec, self.docs, self.graph, self.sql):
            with contextlib.suppress(Exception):
                store.close()
        event.listen(self.engine, "do_connect", refuse)
        self.engine.dispose()
        with self._admin.begin() as conn:
            conn.execute(self.text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        self._admin.dispose()
        left = [connection for connection in self._opened if not connection.closed]
        for connection in left:
            connection.close()
        return len(left)


@contextlib.contextmanager
def only_sessions(pids: set[int]) -> Iterator[None]:
    """세션 검사가 이 pid만 보게 한다. 같은 시험 DB를 쓰는 다른 시험 프로세스를 뺀다."""
    from opencrab.versions import admin_pg

    old = admin_pg.session_pids
    admin_pg.session_pids = set(pids)
    try:
        yield
    finally:
        admin_pg.session_pids = old


def generate_catalog() -> dict[str, Any]:
    """빈 스키마에 판본 객체를 설치한 뒤의 표 카탈로그. 기대 카탈로그 없이 설치하려고 판정을 absent로 둔다."""
    from opencrab.versions import pg_schema

    env = PgVersionEnv(prefix="t881cat")
    real = pg_schema.schema_state
    try:
        pg_schema.schema_state = lambda _c, _s: pg_schema.VersionSchemaState.ABSENT
        with env.engine.begin() as conn:
            pg_schema.install(conn, env.schema, VEC)
        pg_schema.schema_state = real
        with env.engine.begin() as conn:
            pg_schema.bind_path(conn, env.schema)
            return pg_schema.table_catalog(conn, env.schema)
    finally:
        pg_schema.schema_state = real
        env.close()


def render_catalog(cat: dict[str, Any]) -> str:
    return ('"""PostgreSQL 판본 표, 색인, packs 판본 열과 시퀀스의 기대 카탈로그(#881).\n\n'
            "``python tests/_version_pg_env.py --write-catalog``가 빈 시험 스키마 설치에서 만든다. "
            "직접 고치지 않는다.\n\"\"\"\n\n"
            "CATALOG = " + pprint.pformat(cat, width=110, sort_dicts=True) + "\n")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write-catalog"]:
        raise SystemExit("usage: python tests/_version_pg_env.py --write-catalog")
    CATALOG_PATH.write_text(render_catalog(generate_catalog()), encoding="utf-8")
    print(f"wrote {CATALOG_PATH.name}")
