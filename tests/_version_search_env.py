"""혼합 검색 판본 시험 환경(#842, #810 계약 HS1).

판본 쓰기 시험 환경(``_version_env``) 위에 ``HybridQuery``를 붙이고 실제 ``dispatch_tool``로
``ontology_query``를 부른다. 벡터는 시험이 정한 본문별 벡터를 쓴다. 그래서 질의와 가까운 행을 시험이
고를 수 있다. 질의 시작 시각은 고정한다. 합성 자료만 쓴다.

수용 오라클(``accepted_rows``)은 판정 모듈을 부르지 않는다. 시험이 자료를 만들 때 정한 "그 좌표에서 수용될
개정본 id" 집합과 ``content_sources`` 표의 원문과 개정본 짝만 쓴다.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from opencrab.auth import Principal, principal_scope
from opencrab.ontology.query import HybridQuery
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore, shared_write_unit
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests._version_env import PACK, VersionEnv
from tests._version_read_env import fix_clock

# 시험이 본문에 넣는 표지어와 그 벡터. 표지어가 없는 본문은 기본 벡터다.
MARKS: dict[str, list[float]] = {
    "zz-near": [1.0, 0.0, 0.0, 0.0],
    "zz-close": [0.98, 0.2, 0.0, 0.0],
    "zz-mid": [0.8, 0.6, 0.0, 0.0],
    "zz-far": [0.2, 0.98, 0.0, 0.0],
}
DEFAULT_VEC = [0.0, 0.0, 1.0, 0.0]
ANN_DIM = 8


def _pad(vec: list[float], dim: int) -> list[float]:
    return list(vec) + [0.0] * (dim - len(vec))


def mark_embedder(dim: int = 4):
    def embed(texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vec = DEFAULT_VEC
            for mark, v in MARKS.items():
                if mark in text:
                    vec = v
                    break
            out.append(_pad(vec, dim))
        return out

    return embed


mark_embed = mark_embedder()


def _ann_fixture(directory: Path, *, dim: int) -> Path:
    """비트 열이 있는 벡터 표의 단일 파일(ANN 경로 시험용). 실제 이관기로 만든다."""
    from scripts.merge_sqlite_stores import FILES, finalize, merge, plan

    source = directory / "fixture-source"
    source.mkdir()
    stores = [
        LocalGraphStore(str(source / "graph.db")),
        LocalSQLDocStore(str(source / "doc_store.db")),
        SqliteVecStore(str(source / "vectors.db"), embedding_function=mark_embedder(dim), dim=dim,
                       collection_name="vectors_kure", ann="binary"),
        SQLStore(f"sqlite:///{source / 'opencrab.db'}"),
        SQLStore(f"sqlite:///{source / 'billing.db'}"),
    ]
    for store in reversed(stores):
        store.close()
    output = directory / "single.db"
    layout = plan(source, FILES, immutable=True)
    assert not layout["collisions"]
    result = merge(source, output, FILES, layout, immutable=True, cache_kib=1024,
                   min_free_gib=0, log=lambda _: None)
    finalize(Path(result["partial"]), output)
    return output


class FakeBilling:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def on_query(self, *args: Any) -> dict[str, Any]:
        self.calls.append(args)
        return {"ok": True}

    on_node_write = on_edge_write = on_ingest = on_harness_apply = on_query


class SearchEnv(VersionEnv):
    """판본 저장소와 혼합 검색. ``install=False``면 판본 표가 없는 단일 파일이다.

    ``ann=True``면 벡터 표에 비트 열이 있고 저장소가 ``ann="binary"``로 열린다(차원 8).
    """

    def __init__(self, d, monkeypatch, *, install: bool = True, ann: bool = False) -> None:
        self.monkeypatch = monkeypatch
        self.billing = FakeBilling()
        self.ann = ann
        self.dim = ANN_DIM if ann else 4
        if ann:
            import scripts.probe_single_db_crash as probe

            monkeypatch.setattr(probe, "_supported_single_fixture",
                                lambda directory, dim: _ann_fixture(directory, dim=ANN_DIM))
        super().__init__(d, monkeypatch, install=install)
        fix_clock(monkeypatch)

    def open(self) -> None:
        self.shared = SharedSqliteFile(str(self.path))
        kw: dict[str, Any] = {"shared": self.shared}
        self.graph = LocalGraphStore(str(self.path), **kw)
        self.docs = LocalSQLDocStore(str(self.path), **kw)
        extra = {"ann": "binary"} if getattr(self, "ann", False) else {}
        self.vec = SqliteVecStore(str(self.path), embedding_function=mark_embedder(getattr(self, "dim", 4)),
                                  dim=getattr(self, "dim", 4), **kw, **extra)
        self.sql = SQLStore(f"sqlite:///{self.path}", **kw)
        self.hybrid = HybridQuery(self.vec, self.graph, doc_store=self.docs)

    def close(self) -> None:
        assert self.hybrid.stop_bm25_worker(timeout=10)
        super().close()

    def context(self) -> dict[str, Any]:
        return {"graph": self.graph, "docs": self.docs, "vector": self.vec, "sql": self.sql,
                "hybrid": self.hybrid, "billing": self.billing}

    def query(self, question: str, principal: Principal | None = None, **args: Any) -> dict[str, Any]:
        from opencrab.mcp import tools

        self.monkeypatch.setattr(tools, "_get_context", self.context)
        args.setdefault("pack_ids", [PACK])
        with principal_scope(principal or self.principal):
            return tools.dispatch_tool("ontology_query", {"question": question, **args})

    def scope(self, principal: Principal | None = None, **args: Any):
        """MCP 입구와 같은 좌표 해석. 레그 시험이 ``HybridQuery``를 직접 부를 때 쓴다."""
        from opencrab.pack.read_scope import read_scope
        from opencrab.versions import search

        return search.resolve(graph=self.graph, docs=self.docs, vec=self.vec, sql=self.sql,
                              full_scope=read_scope(self.sql, principal or self.principal),
                              args=search.normalize_args(args))

    def rest(self, question: str, principal: Principal | None = None, **kw: Any) -> dict[str, Any]:
        """REST ``/api/query`` 처리기를 실제 문맥으로 부른다. 오류는 ``HTTPException``이다."""
        import apps.api.main as api

        for name, store in (("make_graph_store", self.graph), ("make_vector_store", self.vec),
                            ("make_doc_store", self.docs), ("make_sql_store", self.sql)):
            self.monkeypatch.setattr(api, name, lambda s, store=store: store)
        ctx = api._build_context()
        who = principal or self.principal
        auth = api.AuthContext(user_id=who.user_id, tier="free", principal=who)
        kw.setdefault("pack_ids", [PACK])
        try:
            return api.query_ontology(api.QueryRequest(question=question, **kw), auth, ctx)
        finally:
            ctx.records.close()  # the test closes the stores itself (#949)

    def cli(self, question: str, *args: str, envelope: bool = True, pack: str | None = PACK):
        """CLI ``query``를 이 환경의 저장소로 부른다. ``CliRunner`` 결과를 돌려준다."""
        from types import SimpleNamespace

        from click.testing import CliRunner

        import opencrab.auth as auth_mod
        import opencrab.cli as cli_mod

        stores = SimpleNamespace(vector=self.vec, graph=self.graph, doc=self.docs, sql=self.sql)
        self.monkeypatch.setattr(cli_mod, "_make_stores", lambda cfg, **k: stores)
        self.monkeypatch.setattr(auth_mod, "require_local_principal", lambda: self.principal)
        argv = ["query", question, *(["--pack-id", pack] if pack else []), *(["--json-envelope"] if envelope else []), *args]
        return CliRunner().invoke(cli_mod.main, argv)

    # -- 일반 행 ----------------------------------------------------------
    def seed_source(self, source_id: str, text: str, *, pack: str = PACK, space: str = "resource",
                    node_id: str | None = None, vector: bool = True) -> None:
        """일반 원문과 그 벡터 하나를 기존 쓰기 경로로 쓴다."""
        meta: dict[str, Any] = {"pack_id": pack, "space": space}
        if node_id is not None:
            meta["node_id"] = node_id
        with shared_write_unit(self.sql):
            self.shared.validate_pack_writes({pack: self.shared.pack_incarnation(pack)})
            self.shared._uow.requested_pack = pack
            self.docs.upsert_source(source_id, text, dict(meta))
            if vector:
                self.vec.upsert_texts([text], [dict(meta)], [source_id])

    # -- 오라클 ------------------------------------------------------------
    def content_of(self) -> dict[str, str]:
        """개정본 원문 id와 개정본 id의 짝(표를 그대로 읽는다)."""
        try:
            rows = self.conn.execute("SELECT source_id, content_id FROM content_sources").fetchall()
        except sqlite3.OperationalError:
            return {}
        return {str(s): str(c) for s, c in rows}

    def keep(self, accepted: set[str]):
        """행 id 하나가 오라클에서 남는가. 개정본이 아닌 행은 늘 남는다."""
        content = self.content_of()

        def ok(row_id: str) -> bool:
            if not str(row_id).startswith("vrev:"):
                return True
            return content.get(row_id, row_id) in accepted

        return ok


def oracle(ids: list[str], keep, k: int) -> list[str]:
    """같은 통계로 순위 낸 전체 목록에서 수용 행만 남기고 상위 ``k``를 자른다(6절)."""
    return [i for i in ids if keep(i)][:k]
