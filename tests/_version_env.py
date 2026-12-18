"""판본 쓰기 시험의 단일 SQLite 환경(#839, #808 U1).

실제 이관기가 만든 지원 스키마 파일 위에 네 저장소를 열고 판본 스키마를 내부 설치 함수로 설치한다.
합성 자료만 쓴다.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from opencrab.auth import Principal, create_user
from opencrab.pack.ownership import create_pack
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore, shared_write_unit
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from opencrab.versions import schema as vschema
from opencrab.versions.verify import violations
from opencrab.versions.write import record_versions

DIM = 4
PACK = "p1"
OTHER = "p2"


def embed(texts):
    return [[float(len(t) % 5) + 0.1, 1.0, float(sum(map(ord, t)) % 7), 0.5] for t in texts]


class VersionEnv:
    def __init__(self, d: Path, monkeypatch, *, install: bool = True, entry: str = "direct") -> None:
        from scripts.probe_single_db_crash import _supported_single_fixture

        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("LOCAL_DATA_DIR", str(d))
        self.d = d
        # 쓰기 입구(#848). ``direct``는 쓰기 함수를 바로 부른다. 나머지는 ``tests/_version_entry.py``를 거친다.
        self.entry = entry
        self._inputs = 0
        self.path = _supported_single_fixture(d, dim=DIM)
        self.open()
        self.user_id = create_user(self.sql, "owner", is_local=True)
        for pack in (PACK, OTHER):
            create_pack(self.sql, self.user_id, pack)
        if install:
            self.install()

    def open(self) -> None:
        self.shared = SharedSqliteFile(str(self.path))
        kw = {"shared": self.shared}
        self.graph = LocalGraphStore(str(self.path), **kw)
        self.docs = LocalSQLDocStore(str(self.path), **kw)
        self.vec = SqliteVecStore(str(self.path), embedding_function=embed, dim=DIM, **kw)
        self.sql = SQLStore(f"sqlite:///{self.path}", **kw)

    def close(self) -> None:
        for store in (self.vec, self.docs, self.graph, self.sql):
            store.close()

    def reopen(self) -> None:
        self.close()
        self.open()

    def install(self) -> None:
        with shared_write_unit(self.sql) as conn:
            vschema.install(conn)

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    @property
    def conn(self):
        return self.shared.connection()

    @property
    def channel(self) -> str:
        """이 입구가 ``record_tx.channel``에 남기는 값."""
        from tests._version_entry import CHANNELS

        return CHANNELS[self.entry]

    def next_input_path(self, name: str) -> Path:
        """입구 어댑터가 묶음을 쓰는 새 파일 경로."""
        self._inputs += 1
        folder = self.d / "entry-inputs"
        folder.mkdir(exist_ok=True)
        return folder / f"{self._inputs:04d}-{name}"

    def direct(self, batch: dict[str, Any], *, channel: str = "loader") -> dict[str, Any]:
        """쓰기 함수를 바로 부른다. 경합 상대와 입구 무관 준비에 쓴다."""
        return record_versions(copy.deepcopy(batch), graph=self.graph, docs=self.docs, vec=self.vec, sql=self.sql,
                               principal=self.principal, channel=channel)

    def record(self, batch: dict[str, Any]) -> dict[str, Any]:
        """시험 대상 입구로 쓴다."""
        if self.entry == "direct":
            return self.direct(batch)
        from tests._version_entry import record

        return record(self, copy.deepcopy(batch))

    def violations(self) -> dict[str, int]:
        return violations(self.conn, self.vec._table)

    def scalar(self, sql: str, params: tuple = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return None if row is None else row[0]

    def loader_rows(self) -> list[tuple]:
        """판본 순번이 그대로여도 바뀔 수 있는 적재 기록은 별도로 비교한다."""
        return [tuple(row) for row in self.conn.execute(
            "SELECT pack_id, build_id, built_at_us, built_at FROM version_loader_builds ORDER BY pack_id")]

    def counts(self) -> dict[str, int]:
        """판본 표와 시계의 행 수. 되돌림 시험이 전후를 비교한다."""
        out: dict[str, Any] = {}
        if vschema.tables_present(self.conn):
            out = {t: self.scalar(f"SELECT count(*) FROM {t}") for t in vschema.TABLES}  # noqa: S608
            out["last_seq"] = self.scalar("SELECT last_seq FROM record_clock")
            out["last_recorded_us"] = self.scalar("SELECT last_recorded_us FROM record_clock")
            out["record_tx_by"] = self.conn.execute("SELECT seq, recorded_us, recorded_by FROM record_tx").fetchall()
        for table in ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", "doc_source_integrity",
                      "doc_sources_fts", "doc_nodes_bm25_docs", "doc_nodes_bm25_pending", "ontology_nodes"):
            out[table] = self.scalar(f"SELECT count(*) FROM {table}")  # noqa: S608
        out["vectors"] = self.scalar(f"SELECT count(*) FROM {self.vec._table}")  # noqa: S608
        return out

    def seed_node(self, node_id: str, *, pack: str = PACK, space: str = "resource",
                  node_type: str = "Document", props: dict | None = None) -> None:
        """일반 노드 하나를 기존 쓰기 경로로 쓴다."""
        with shared_write_unit(self.sql):
            self.shared.validate_pack_writes({pack: self.shared.pack_incarnation(pack)})
            self.shared._uow.requested_pack = pack
            p = {"pack_id": pack, "owner_id": self.user_id, "name": node_id, **(props or {})}
            self.graph.upsert_node(node_type, node_id, p, space)
            self.docs.upsert_node_doc(space, node_type, node_id, p)
            self.sql.register_node(space, node_type, node_id)


def law_item(logical_id: str = "law:L:art3", version_key: str = "rev1", *, body: str = "Article 3 text",
             chunks: list[str] | None = None, valid_from: Any = "2026-01-01", valid_to: Any = None,
             source_key: str = "src-a", jurisdiction: str = "KR", parallel_key: Any = None,
             expected: Any = None, evidence: list | None = None, edges: list | None = None,
             time_extra: dict | None = None, op: str = "record", **extra: Any) -> dict[str, Any]:
    """유효 축 조문 판본 항목 하나."""
    vf = valid_from if isinstance(valid_from, dict) or valid_from is None else {"kind": "value", "value": valid_from}
    vt = {"kind": "unbounded"} if valid_to is None else (
        valid_to if isinstance(valid_to, dict) else {"kind": "value", "value": valid_to})
    time_obj: dict[str, Any] = {"valid_from": vf, "valid_to": vt, "time_origin": {}}
    for name, b in (("valid_from", vf), ("valid_to", vt)):
        if isinstance(b, dict) and b.get("kind") in ("value", "uncertain"):
            time_obj["time_origin"][name] = {"kind": "operator"}
    if vf is None:
        del time_obj["valid_from"]
    time_obj.update(time_extra or {})
    item: dict[str, Any] = {
        "op": op,
        "target": {"logical_id": logical_id, "space": "resource", "node_type": "Document",
                   "properties": {"title": logical_id}},
        "version": {"jurisdiction": jurisdiction, "source_key": source_key, "version_key": version_key,
                    "jurisdiction_time_zone": "Asia/Seoul"},
    }
    if parallel_key is not None:
        item["version"]["parallel_key"] = parallel_key
    if op == "record":
        item["content"] = {"node_type": "Document", "properties": {"title": logical_id}, "body": body,
                           "chunks": list(chunks or []), "edges": list(edges or [])}
        item["time"] = time_obj
        if evidence is not None:
            item["evidence"] = evidence
    if expected is not None:
        item["expected"] = expected
    item.update(extra)
    return item


def event_item(event_key: str, *, body: str = "event body", event_at: Any = "2026-03-01T10:00:00Z",
               source_key: str = "session-1", expected: Any = None, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "op": "record",
        "target": {"event_key": event_key, "space": "resource", "node_type": "Document", "axis_kind": "event",
                   "properties": {"title": event_key}},
        "version": {"source_key": source_key},
        "content": {"node_type": "Document", "properties": {"title": event_key}, "body": body},
        "time": {"event_at": event_at, "time_origin": {"event_at": {"kind": "source_field", "field": "ts"}}},
    }
    if event_at == {"kind": "unknown"}:
        item["time"]["time_origin"] = {}
    if expected is not None:
        item["expected"] = expected
    item.update(extra)
    return item


def batch(*items: dict[str, Any], pack: str = PACK, dry_run: bool = False,
          sources: dict | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"pack_id": pack, "items": list(items)}
    if dry_run:
        out["dry_run"] = True
    if sources is not None:
        out["sources"] = sources
    return out
