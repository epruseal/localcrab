"""팩 시각 시험의 환경(#504). 저장소 배치마다 같은 시험 자료를 만들고, 쓰기 뒤에 어느 팩의 어느 시각이 움직였는지 읽는다.

배치는 넷이다. ``single``은 단일 SQLite, ``five``는 다섯 파일 SQLite, ``pg``는 공유 단위가 없는 PostgreSQL,
``pg-unit``은 공유 단위를 쓰는 PostgreSQL이다. 합성 자료와 가짜 임베딩만 쓴다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.common.timefmt import utc_seconds
from opencrab.execution._sql import write_connection
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import create_pack
from opencrab.pack.source_writer import write_source
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import OTHER, PACK

OLD = "2020-01-02T03:04:05Z"
TIMES = ("created_at", "ingested_at", "updated_at")


def age(sql: Any, **values: str | None) -> None:
    """모든 팩의 세 시각을 옛 값으로 되돌린다."""
    old = OLD.replace("T", " ").rstrip("Z") + ("" if sql._is_sqlite else "+00")
    params = {name: values.get(name, old) for name in TIMES}
    with write_connection(sql) as conn:
        conn.execute(text("UPDATE packs SET created_at = :created_at, ingested_at = :ingested_at, "
                          "updated_at = :updated_at"), params)


def times(sql: Any) -> dict[str, dict[str, str | None]]:
    with write_connection(sql) as conn:
        rows = conn.execute(text("SELECT pack_id, created_at, ingested_at, updated_at FROM packs")).fetchall()
    return {row[0]: {name: None if value is None else utc_seconds(str(value))
                     for name, value in zip(TIMES, row[1:])} for row in rows}


def moved(sql: Any) -> dict[str, str]:
    """``age`` 뒤에 바뀐 팩. ``in``은 주입일과 수정일이, ``out``은 수정일만 지금으로 바뀐 팩이다."""
    out = {}
    recent = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for pack, row in times(sql).items():
        if row["created_at"] != OLD:
            continue  # 이번 쓰기가 만든 팩이다. ``age`` 뒤의 값이 아니므로 따로 본다.
        fresh = {name for name in ("ingested_at", "updated_at") if row[name] is not None and row[name] != OLD}
        assert all(row[name] >= recent for name in fresh), row
        if fresh:
            assert "updated_at" in fresh, row
            out[pack] = "in" if "ingested_at" in fresh else "out"
    return out


def node_row(key: str, *, label: str | None = None, space: str = "resource",
             node_type: str = "Document") -> dict[str, Any]:
    return {"id": key, "space": space, "node_type": node_type, "label": label or key, "properties": {}}


def edge_row(key: str, source: str, target: str) -> dict[str, Any]:
    return {"id": key, "source_id": source, "target_id": target, "label": "CITES"}


def chunk_row(key: str, body: str, **extra: Any) -> dict[str, Any]:
    return {"id": key, "document_id": "a", "text": body, **extra}


def raw_write(sql: Any, operation: Any, pack: str) -> None:
    """지금의 검사가 막는 옛 자료를 저장소에 바로 쓴다."""
    shared = getattr(sql, "shared_file", None)
    if shared is None:
        operation()
        return
    with shared_write_unit(sql):
        shared.validate_pack_writes({pack: shared.pack_incarnation(pack)})
        shared._uow.requested_pack = pack
        operation()


def old_edge(conn: Any, source: tuple[str, str], relation: str, target: tuple[str, str], props: dict[str, Any]) -> None:
    """끝 노드가 다른 팩의 것인 옛 엣지를 단일 파일에 SQL로 넣는다. 저장소의 쓰기는 이런 엣지를 거부한다(#696)."""
    conn.execute("INSERT INTO graph_edges(from_type, from_id, relation, to_type, to_id, properties) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (*source, relation, *target, json.dumps(props)))


def store_edge(e: Any, source: tuple[str, str], relation: str, target: tuple[str, str], props: dict[str, Any]) -> None:
    """끝 노드가 다른 팩의 것인 엣지를 배치에 맞게 넣는다. 저장소의 쓰기는 단일 파일에서만 이런 엣지를 거부한다."""
    if getattr(e.sql, "shared_file", None) is None:
        e.graph.upsert_edge(*source, relation, *target, props)
        return
    with shared_write_unit(e.sql) as conn:
        old_edge(conn, source, relation, target, props)


def cross_edge(e: Any, source: str, target: str) -> None:
    """다른 팩이 소유한 엣지를 이 팩의 노드에 잇는다. 옛 저장소에 있는 모양이다."""
    store_edge(e, ("Document", source), "cites", ("Document", target), {"pack_id": OTHER, "owner_id": e.user_id})


class DatesEnv:
    def __init__(self, layout: str, d: Path, monkeypatch) -> None:
        self.layout = layout
        self.d = d
        self._files = 0
        self._pg = None
        self._hybrid = None
        if layout in ("single", "five"):
            from tests.test_single_incremental_load import _Env

            self._base = _Env(layout, d, monkeypatch)
            self.user_id = self._base.user_id
        else:
            self._open_pg(monkeypatch, unit=layout == "pg-unit")
        for name in ("graph", "docs", "vec", "sql", "builder"):
            setattr(self, name, getattr(self._base, name))
        if self._pg is not None:
            for key in ("o1", "o2"):
                self.node(key, pack=OTHER)
            self.edge("o1", "o2", pack=OTHER)
        self.node("a")
        self.node("b")
        self.edge("a", "b")
        self.source("s1")
        age(self.sql)

    def _open_pg(self, monkeypatch, *, unit: bool) -> None:
        from types import SimpleNamespace

        from opencrab.stores._pg_uow import PgUnitOfWork
        from tests._version_pg_env import PgVersionEnv

        self.d.mkdir()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(self.d))
        self._pg = pg = PgVersionEnv(prefix="t504")
        if unit:
            uow = PgUnitOfWork(pg.engine)
            for store in (pg.graph, pg.docs, pg.vec, pg.sql):
                store._pg_uow = uow
        self.user_id = create_user(pg.sql, "owner", is_local=True)
        for pack in (PACK, OTHER):
            create_pack(pg.sql, self.user_id, pack)
        self._base = SimpleNamespace(graph=pg.graph, docs=pg.docs, vec=pg.vec, sql=pg.sql, close=pg.close,
                                     builder=OntologyBuilder(pg.graph, pg.docs, pg.sql, vec=pg.vec))

    def close(self) -> None:
        """재빌드 스레드를 먼저 멈춘다. 남겨 두면 닫은 저장소에 다시 접속해 연결을 쥐고 있는다."""
        stopped = self._hybrid is None or self._hybrid.stop_bm25_worker(timeout=10)
        left = self._base.close()
        assert stopped, "BM25 재빌드 스레드가 멈추지 않았다"
        assert not left, f"닫히지 않은 PostgreSQL 연결 {left}개"

    @property
    def atomic(self) -> bool:
        return self.layout in ("single", "pg-unit")

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    def moved(self) -> dict[str, str]:
        return moved(self.sql)

    # --- 빌더와 원문 --------------------------------------------------------------------------------

    def node(self, key: str, *, pack: str = PACK, **kw: Any) -> dict[str, Any]:
        with principal_scope(self.principal):
            return self.builder.add_node("resource", "Document", key, {"title": key}, pack_id=pack, **kw)

    def edge(self, source: str, target: str, *, pack: str = PACK) -> dict[str, Any]:
        with principal_scope(self.principal):
            return self.builder.add_edge("resource", source, "cites", "resource", target, pack_id=pack)

    def source(self, key: str, body: str = "source text", *, pack: str = PACK, **kw: Any) -> dict[str, Any]:
        from opencrab.ontology.query import HybridQuery

        if self._hybrid is None:
            self._hybrid = HybridQuery(self.vec, self.graph, doc_store=self.docs)
        with principal_scope(self.principal):
            return write_source(self.sql, self._hybrid, self.docs, self.vec, graph=self.graph, text=body,
                                source_id=key, pack_id=pack, **kw)

    def raw(self, operation: Any, *, pack: str = PACK) -> None:
        raw_write(self.sql, operation, pack)

    def cross_edge(self, source: str, target: str) -> None:
        cross_edge(self, source, target)

    # --- 적재기 -------------------------------------------------------------------------------------

    def file(self, rows: list[dict[str, Any]]) -> Path:
        self._files += 1
        path = self.d / f"rows-{self._files}.jsonl"
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        return path

    def live(self, pack: str = PACK) -> dict[str, Any]:
        with principal_scope(self.principal):
            return pack_load.live_pack_state(pack, self.graph, self.docs, self.vec)

    def load_nodes(self, rows, *, incremental: bool = True):
        path = self.file(rows)
        live = self.live()
        with principal_scope(self.principal):
            if not incremental:
                return pack_load.load_nodes(PACK, path, self.builder, {})
            return pack_load.load_nodes_incremental(PACK, path, self.builder, {}, live["nodes"], self.graph,
                                                    self.docs, live["doc_node_spaces"], vec=self.vec, sql=self.sql)

    def load_edges(self, rows, id_map):
        with principal_scope(self.principal):
            return pack_load.load_edges(PACK, self.file(rows), self.builder, id_map)

    def load_chunks(self, rows, *, incremental: bool = True):
        path = self.file(rows)
        live = self.live()
        with principal_scope(self.principal):
            if not incremental:
                return pack_load.load_chunks(PACK, path, self.vec, self.docs, sql=self.sql)
            return pack_load.load_chunks_incremental(PACK, path, self.vec, self.docs, live["chunks"], sql=self.sql)

    def finalize(self, *, drop_nodes=(), drop_chunks=(), drop_edges=()):
        """``drop_*``만 입력에서 빠진 것으로 보고 마감한다."""
        live = self.live()
        nodes = set(live["nodes"]) - set(drop_nodes)
        chunks = set(live["chunks"]) - set(drop_chunks)
        with principal_scope(self.principal):
            return pack_load.incremental_finalize(
                PACK, self.graph, self.docs, self.vec, live, nodes, chunks, set(live["edges"]) - set(drop_edges),
                True, len(nodes), len(chunks), sql=self.sql)

    def delete(self, pack: str = PACK):
        with principal_scope(self.principal):
            return pack_load.delete_pack(pack, self.graph, self.docs, self.vec, sql=self.sql)
