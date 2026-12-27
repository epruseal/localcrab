"""PostgreSQL 혼합 검색 판본 시험 환경(#882, #810 계약 HS2).

``tests/_version_search_env.SearchEnv``와 같은 메서드를 PostgreSQL 네 저장소 위에 둔다. 그래서 SQLite 시험
본문을 그대로 PostgreSQL에서 돌릴 수 있다(H-T15). 판본은 공개 쓰기 입구(``record_versions``)로 쓴다.
시험 PostgreSQL에 고유 이름 스키마를 만들고 닫을 때 지운다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import copy
from typing import Any

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.query import HybridQuery
from opencrab.pack.ownership import create_pack
from opencrab.versions.write import record_versions
from tests._version_env import OTHER, PACK, VersionEnv
from tests._version_pg_env import DIM, PgVersionEnv
from tests._version_read_env import fix_clock
from tests._version_search_env import FakeBilling, SearchEnv, mark_embedder

SEARCH_VEC = "search_vecs"
_MARK4 = mark_embedder(4)


def mark_embed3(texts: list[str]) -> list[list[float]]:
    """SQLite 시험의 표지어 벡터에서 앞 세 성분. 넷째 성분은 늘 0이라 코사인 거리가 같다."""
    return [v[:DIM] for v in _MARK4(texts)]


class PgSearchEnv(PgVersionEnv):
    """판본을 설치한 PostgreSQL 저장소와 혼합 검색. ``install=False``면 판본 표가 없는 저장소다."""

    def __init__(self, d, monkeypatch, *, install: bool = True, prefix: str = "t882") -> None:
        from opencrab.stores.pg_vector_store import PgVectorStore

        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("LOCAL_DATA_DIR", str(d))
        self.d = d
        self._inputs = 0
        self.monkeypatch = monkeypatch
        self.billing = FakeBilling()
        super().__init__(prefix=prefix, vector_table=SEARCH_VEC)
        # 시험이 정한 본문별 벡터를 쓰는 저장소로 바꾼다. 같은 엔진과 표다.
        self.vec = PgVectorStore(self.engine, mark_embed3, dim=DIM, collection_name=SEARCH_VEC)
        self.hybrid = HybridQuery(self.vec, self.graph, doc_store=self.docs)
        self.user_id = create_user(self.sql, "owner", is_local=True)
        for pack in (PACK, OTHER):
            create_pack(self.sql, self.user_id, pack)
        if install:
            self.install()
        fix_clock(monkeypatch)

    next_input_path = VersionEnv.next_input_path

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    # -- 쓰기 --------------------------------------------------------------
    def record(self, batch: dict[str, Any], *, channel: str = "loader") -> dict[str, Any]:
        """공개 쓰기 함수로 판본 묶음 하나를 쓴다."""
        return record_versions(copy.deepcopy(batch), graph=self.graph, docs=self.docs, vec=self.vec, sql=self.sql,
                               principal=self.principal, channel=channel)

    def seed_node(self, node_id: str, *, pack: str = PACK, space: str = "resource",
                  node_type: str = "Document", props: dict | None = None) -> None:
        p = {"pack_id": pack, "owner_id": self.user_id, "name": node_id, **(props or {})}
        self.graph.upsert_node(node_type, node_id, p, space)
        self.docs.upsert_node_doc(space, node_type, node_id, p)
        self.sql.register_node(space, node_type, node_id)

    def seed_source(self, source_id: str, text: str, *, pack: str = PACK, space: str = "resource",
                    node_id: str | None = None, vector: bool = True) -> None:
        meta: dict[str, Any] = {"pack_id": pack, "space": space}
        if node_id is not None:
            meta["node_id"] = node_id
        self.docs.upsert_source(source_id, text, dict(meta))
        if vector:
            self.vec.upsert_texts([text], [dict(meta)], [source_id])

    def scalar(self, sql: str, params: tuple = ()) -> Any:
        """SQLite 시험의 ``?`` 자리표시자 질의를 이 스키마에서 실행한다."""
        with self.engine.connect() as conn:
            row = conn.exec_driver_sql(sql.replace("?", "%s"), tuple(params)).fetchone()
        return None if row is None else row[0]

    # -- 검색 입구 ----------------------------------------------------------
    def close(self) -> int:
        assert self.hybrid.stop_bm25_worker(timeout=10)
        return super().close()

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
        from opencrab.pack.read_scope import read_scope
        from opencrab.versions import search

        return search.resolve(graph=self.graph, docs=self.docs, vec=self.vec, sql=self.sql,
                              full_scope=read_scope(self.sql, principal or self.principal),
                              args=search.normalize_args(args))

    def rest(self, question: str, principal: Principal | None = None, **kw: Any) -> dict[str, Any]:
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

    # CLI ``query``를 이 환경의 저장소로 부른다. 저장소만 바꾸므로 SQLite 환경의 메서드를 그대로 쓴다.
    cli = SearchEnv.cli

    # -- 오라클 ------------------------------------------------------------
    def content_of(self) -> dict[str, str]:
        if not self.q("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                      "WHERE n.nspname = :s AND c.relname = 'content_sources'", s=self.schema):
            return {}
        return {str(s): str(c) for s, c in self.q(f'SELECT source_id, content_id FROM "{self.schema}".content_sources')}

    def keep(self, accepted: set[str]):
        content = self.content_of()

        def ok(row_id: str) -> bool:
            if not str(row_id).startswith("vrev:"):
                return True
            return content.get(row_id, row_id) in accepted

        return ok
