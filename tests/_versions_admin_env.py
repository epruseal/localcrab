"""판본 운영 명령 시험의 인가 root 환경(#845, #811 V1).

인가된 단일 SQLite root(``tests/test_factory_single_file.py``)를 만들고 factory 저장소로 판본을 쓴다.
설치는 운영 명령(``opencrab.versions.admin``)으로 한다. 합성 자료만 쓴다.

저장소를 연 동안에는 공유 수명 잠금이 잡힌다. 그래서 설치, 백업, 복원 전에는 ``close()``를 부른다.
열린 환경은 판본 읽기 시험 자료(``tests/_version_read_cases``)가 쓰는 ``record``, ``scalar``, ``conn``,
``seed_node``, ``sql``을 갖춘다.
"""

from __future__ import annotations

import copy
import sqlite3
from pathlib import Path
from typing import Any

from opencrab.auth import Principal
from tests._version_env import VersionEnv
from tests.test_factory_single_file import _authorized_and_pointed, _single_settings


class AdminWorld:
    """인가 root 하나와 그 설정. ``open()``과 ``close()`` 사이에만 factory 저장소가 열려 있다."""

    seed_node = VersionEnv.seed_node

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.monkeypatch = monkeypatch
        self.built = _authorized_and_pointed(tmp_path, monkeypatch)
        self.root: Path = self.built.root
        self.settings = _single_settings(self.root)
        self.db = self.root / "single.db"
        self.graph: Any = None
        self.docs: Any = None
        self.vec: Any = None
        self.sql: Any = None
        self.shared: Any = None
        conn = sqlite3.connect(str(self.db))
        try:
            self.user_id = conn.execute("SELECT user_id FROM users WHERE is_local = 1").fetchone()[0]
        finally:
            conn.close()

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    # -- 저장소 ------------------------------------------------------------
    def open(self) -> AdminWorld:
        from opencrab.stores import factory

        assert self.sql is None, "already open"
        self.graph = factory.make_graph_store(self.settings)
        self.docs = factory.make_doc_store(self.settings)
        self.vec = factory.make_vector_store(self.settings)
        self.sql = factory.make_sql_store(self.settings)
        self.shared = self.sql.shared_file
        return self

    def close(self) -> None:
        for store in (self.vec, self.docs, self.graph, self.sql):
            if store is not None:
                store.close()
        self.graph = self.docs = self.vec = self.sql = self.shared = None

    @property
    def conn(self) -> sqlite3.Connection:
        assert self.shared is not None, "open() first"
        return self.shared.connection()

    def create_packs(self, *packs: str) -> None:
        from opencrab.pack.ownership import create_pack

        opened = self.sql is None
        if opened:
            self.open()
        try:
            for pack in packs:
                create_pack(self.sql, self.user_id, pack)
        finally:
            if opened:
                self.close()

    def record(self, batch: dict[str, Any]) -> dict[str, Any]:
        from opencrab.versions.write import record_versions

        opened = self.sql is None
        if opened:
            self.open()
        try:
            return record_versions(copy.deepcopy(batch), graph=self.graph, docs=self.docs, vec=self.vec,
                                   sql=self.sql, principal=self.principal, channel="loader")
        finally:
            if opened:
                self.close()

    def call(self, **args: Any) -> dict[str, Any]:
        """열린 저장소로 ``ontology_versions`` 도구를 부른다."""
        from opencrab.auth import principal_scope
        from opencrab.mcp import tools

        assert self.sql is not None, "open() first"
        ctx = {"neo4j": self.graph, "mongo": self.docs, "chroma": self.vec, "sql": self.sql}
        self.monkeypatch.setattr(tools, "_get_context", lambda: ctx)
        with principal_scope(self.principal):
            return tools.dispatch_tool("ontology_versions", args)

    # -- 파일 읽기 -----------------------------------------------------------
    def scalar(self, sql: str, params: tuple = ()) -> Any:
        conn = sqlite3.connect(f"{self.db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
        return None if row is None else row[0]

    def epoch(self) -> str | None:
        return self.scalar("SELECT epoch FROM record_clock WHERE id = 1")
