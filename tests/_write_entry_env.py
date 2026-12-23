"""쓰기 입구의 임베딩과 잠금 순서를 보는 시험의 환경(#331).

실제 저장소 셋(다섯 파일, 단일 파일, PostgreSQL)과, 불릴 때마다 write.lock이 잡혀 있었는지 남기는 가짜 임베딩
함수를 준다.
"""

from __future__ import annotations

import fcntl
import io
import sqlite3
from pathlib import Path
from unittest import mock

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.mcp import tools
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.query import HybridQuery
from opencrab.pack.ownership import create_pack
from tests._version_env import DIM, PACK, VersionEnv, embed


class Embedder:
    """임베딩 호출마다 글과 그 순간 잠금이 잡혀 있었는지를 남긴다."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.dim = folder, DIM
        self.calls: list[tuple[list[str], bool]] = []
        self.before = lambda texts: None

    def __call__(self, texts):
        self.calls.append((list(texts), self.locked()))
        self.before(texts)
        return [vector[: self.dim] for vector in embed(texts)]

    def locked(self) -> bool:
        with open(self.folder / "write.lock", "ab") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False

    def assert_outside(self, count: int) -> None:
        assert [held for _, held in self.calls] == [False] * count, self.calls


class Deployment:
    def __init__(self, folder: Path, monkeypatch, mode: str, *, new: bool = True) -> None:
        self.mode, self.folder = mode, folder
        self.embedder = Embedder(folder)
        if mode == "single":
            self.env = VersionEnv(folder, monkeypatch)
            self.graph, self.docs, self.vec, self.sql = self.env.graph, self.env.docs, self.env.vec, self.env.sql
            self.vec._ef = self.embedder
            self.user_id = self.env.user_id
        elif mode == "pg":
            from tests.test_versions_write_pg import PgWrites

            folder.mkdir(exist_ok=True)
            monkeypatch.setenv("LOCAL_DATA_DIR", str(folder))
            self.env = PgWrites(prefix="t331")
            self.env.prepare(folder)
            self.graph, self.docs, self.vec, self.sql = self.env.graph, self.env.docs, self.env.vec, self.env.sql
            self.vec._ef, self.embedder.dim = self.embedder, self.vec._dim
            self.user_id = self.env.user_id
        else:
            from opencrab.config import Settings
            from opencrab.stores import factory

            folder.mkdir(exist_ok=True)
            monkeypatch.setenv("LOCAL_DATA_DIR", str(folder))
            monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: self.embedder)
            cfg = Settings(LOCAL_DATA_DIR=str(folder), EMBEDDING_BACKEND="openai", EMBED_DIM=DIM)
            self.graph, self.docs = factory.make_graph_store(cfg), factory.make_doc_store(cfg)
            self.vec, self.sql = factory.make_vector_store(cfg), factory.make_sql_store(cfg)
            if new:
                self.user_id = create_user(self.sql, "owner", is_local=True)
                create_pack(self.sql, self.user_id, PACK)
            else:
                from opencrab.auth import get_local_user

                self.user_id = get_local_user(self.sql).user_id
        self.builder = OntologyBuilder(self.graph, self.docs, self.sql, vec=self.vec)
        self.hybrids: list[HybridQuery] = []
        self.hybrid = self.make_hybrid(self.vec, self.graph, doc_store=self.docs)
        billing = mock.MagicMock()
        for name in ("on_node_write", "on_harness_apply"):
            getattr(billing, name).return_value = {"ok": True}
        self.context = {
            "graph": self.graph, "docs": self.docs, "vector": self.vec, "sql": self.sql,
            "builder": self.builder, "hybrid": self.hybrid, "billing": billing,
        }

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    def rows(self, sql: str) -> list[tuple]:
        """등록부가 있는 DB에서 다른 연결로 질의 하나를 실행한다."""
        if self.mode == "pg":
            return self.env.q(sql)
        path = self.folder / ("single.db" if self.mode == "single" else "opencrab.db")
        with sqlite3.connect(path) as other:
            return other.execute(sql).fetchall()

    def make_hybrid(self, *args, **kwargs) -> HybridQuery:
        """닫을 때 재빌드 스레드를 멈출 ``HybridQuery``. 명령이 스스로 만드는 것도 이 함수로 바꿔 만든다."""
        made = HybridQuery(*args, **kwargs)
        self.hybrids.append(made)
        return made

    def close(self) -> None:
        """재빌드 스레드가 닫은 PostgreSQL 엔진에 다시 접속하지 않게 먼저 멈춘다."""
        running = [hybrid for hybrid in self.hybrids if not hybrid.stop_bm25_worker(timeout=10)]
        assert not running, "BM25 rebuild worker still running"
        if self.mode == "pg":
            assert self.env.close() == 0
            return
        for store in (self.vec, self.docs, self.graph, self.sql):
            store.close()

    def mcp(self, name: str, **arguments):
        with mock.patch.object(tools, "_get_context", lambda: self.context), principal_scope(self.principal):
            return tools.dispatch_tool(name, arguments)

    def seed(self, monkeypatch) -> tuple[int, str]:
        """예시 자료 스크립트를 이 저장소로 실행하고 종료 코드와 화면 글을 준다.

        저장소는 닫지 않고, 스크립트가 닫으려 한 이름을 ``closed``에 순서대로 둔다.
        """
        from rich.console import Console

        from opencrab import auth
        from opencrab.config import get_settings
        from opencrab.stores import factory
        from scripts import seed_ontology

        out = io.StringIO()
        self.closed: list[str] = []
        get_settings.cache_clear()
        with monkeypatch.context() as patch:
            for name, store in (("graph", self.graph), ("vector", self.vec), ("doc", self.docs), ("sql", self.sql)):
                patch.setattr(factory, f"make_{name}_store", lambda cfg, store=store: store)
                patch.setattr(store, "close", lambda name=name: self.closed.append(name))
            patch.setattr(auth, "require_local_principal", lambda: self.principal)
            patch.setattr("opencrab.ontology.query.HybridQuery", self.make_hybrid)
            patch.setattr(seed_ontology, "console", Console(file=out, width=200, no_color=True))
            code = seed_ontology.seed(PACK)
        get_settings.cache_clear()
        return code, out.getvalue()

    def recreate_pack(self, pack_id: str = PACK, *, owner: str = "same") -> None:
        """다른 연결이 팩 행을 지우고 다시 만든 상태다. ``owner``가 ``other``이면 소유자도 달라진다."""
        self.rows(f"DELETE FROM packs WHERE pack_id = '{pack_id}'")
        create_pack(self.sql, self.user_id if owner == "same" else create_user(self.sql, "other"), pack_id)

    def node_ids(self) -> set[str]:
        return {node_id for node_id in ("n-1", "n_1", "s1") if self.graph.get_nodes_by_id(node_id)}


def make_node(node_id: str = "n-1", **extra) -> dict:
    return {"space": "resource", "node_type": "Document", "node_id": node_id,
            "properties": {"title": "one title"}, "pack_id": PACK, **extra}
