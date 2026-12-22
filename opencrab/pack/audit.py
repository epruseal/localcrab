"""팩 정합성 진단(#237 1단계): 그래프, 노드 문서, 원문, 등록부, 벡터를 읽기 전용으로 대조한다.

``opencrab packs audit``의 본체다. 저장소 객체를 만들지 않고 SQLite 파일을 ``mode=ro``로 연다. 저장소
factory는 표와 색인을 만들 수 있기 때문이다. ``write.lock``을 잡지 않는다. 단일 SQLite는 연결 하나의 읽기
트랜잭션에서 모든 표를 본다. 다섯 파일 배치는 파일마다 연결이 있어 파일 사이의 공통 스냅숏이 없다.
그래서 진단하는 동안 어느 파일이든 바뀌면 판정하지 않고 거부한다.

노드 id를 흘려 읽고 묶음마다 저장소별 행을 모아 ``judge`` 하나로 판정한다. 팩 하나의 진단은 그 팩의
행만 읽는다. 팩 하나와 전체가 같은 판정 함수를 쓰므로 전체 진단의 팩별 결과와 팩 하나의 결과가 같다.

출력에는 건수와 id만 싣는다. 본문과 속성 값은 싣지 않는다. 검사 표와 사용법은
``docs/pack-contract-layer.md``의 "팩 정합성 진단" 절에 있다.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import struct
import time
import types
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

from opencrab.pack.load import _json_string_present
from opencrab.pack.ownership import anchor_node_id
from opencrab.stores._sql_dialect import SQLITE
from opencrab.versions import admin
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError

SCHEMA = "localcrab.pack-audit/v1"
DEFAULT_LIMIT = 20
_BATCH = 500
_ENDPOINT_CACHE = 50_000

PASS, WARN, FAIL = "pass", "warn", "fail"
# 검사와 판정. fail은 읽는 사람이 틀리거나 빠진 결과를 보는 상태다. warn은 읽기 결과를 바꾸지 않거나
# 계약이 남겨 두기로 한 상태다(#696).
CHECKS: dict[str, str] = {
    "pack_unregistered": FAIL,
    "pack_partial": FAIL,
    "pack_creating": WARN,
    "edge_endpoint_missing": FAIL,
    "edge_endpoint_type_differs": FAIL,
    "edge_endpoint_owner_differs": WARN,
    "graph_missing": FAIL,
    "document_missing": FAIL,
    "document_type_differs": FAIL,
    "document_space_differs": FAIL,
    "document_owner_differs": FAIL,
    "source_owner_differs": FAIL,
    "registry_missing": WARN,
    "registry_type_differs": WARN,
    "vector_owner_differs": FAIL,
    "vector_orphan": FAIL,
    "rows_without_pack": WARN,
    "json_not_standard": FAIL,
}
_VECTOR_CHECKS = ("vector_owner_differs", "vector_orphan")
# 이 명령이 보지 않는 것. pass를 "모두 맞다"로 읽지 않게 결과에 싣는다.
_NEVER_CHECKED = (
    {"name": "source_coverage", "reason": "no_manifest"},
    {"name": "vector_presence", "reason": "not_implemented"},
    {"name": "property_values", "reason": "not_implemented"},
    {"name": "vector_metadata_owner", "reason": "not_implemented"},
    # 증분 적재는 지운 노드와 옛 공간의 등록부 행을 남긴다. 읽기 결과를 바꾸지 않으므로 결함이 아니다.
    {"name": "registry_leftovers", "reason": "normal_after_incremental_load"},
    {"name": "node_bm25", "reason": "other_command", "command": "opencrab packs bm25-index verify"},
    {"name": "versions", "reason": "other_command", "command": "opencrab versions verify"},
)

Owner = str | None


# ---------------------------------------------------------------------------
# 판정
# ---------------------------------------------------------------------------


@dataclass
class NodeState:
    """노드 id 하나에 대해 저장소들이 말하는 것."""

    graph: tuple[Owner, str, str | None] | None = None  # 소유 팩, 형, 공간
    docs: list[tuple[Owner, str, str]] = field(default_factory=list)
    registry: list[tuple[str, str]] = field(default_factory=list)  # 형, 공간
    has_vector: bool = False
    vector: Owner = None
    has_source: bool = False
    source: Owner = None
    title_anchor: bool = False  # 제목 백필이 만든 앵커. 문서와 등록부 행을 만들지 않는다.

    @property
    def source_only(self) -> bool:
        return self.graph is None and not self.docs and self.has_source


def judge(state: NodeState) -> dict[str, set[Owner]]:
    """어긋난 검사 이름마다 그 어긋남에 걸친 소유 팩을 돌려준다. 맞으면 빈 dict다."""
    found: dict[str, set[Owner]] = defaultdict(set)
    if state.graph is None:
        if state.docs:
            found["graph_missing"].update(owner for owner, _, _ in state.docs)
        if state.has_vector and not state.docs and not state.has_source:
            found["vector_orphan"].add(state.vector)
        if state.has_vector and state.has_source and state.vector != state.source:
            found["vector_owner_differs"].update((state.vector, state.source))
        return dict(found)

    owner, node_type, space = state.graph
    if not state.docs and not state.title_anchor:
        found["document_missing"].add(owner)
    for doc_owner, doc_type, doc_space in state.docs:
        if doc_space != space:
            found["document_space_differs"].update((owner, doc_owner))
            continue
        if doc_type != node_type:
            found["document_type_differs"].update((owner, doc_owner))
        if doc_owner != owner:
            found["document_owner_differs"].update((owner, doc_owner))
    registered = [kind for kind, kind_space in state.registry if kind_space == space]
    if not registered and not state.title_anchor:
        found["registry_missing"].add(owner)
    if any(kind != node_type for kind in registered):
        found["registry_type_differs"].add(owner)
    if state.has_source and state.source != owner:
        found["source_owner_differs"].update((owner, state.source))
    if state.has_vector and state.vector != owner:
        found["vector_owner_differs"].update((owner, state.vector))
    return dict(found)


class _Findings:
    """검사별 건수, 팩별 건수와 제한된 예시."""

    def __init__(self, pack: str | None, limit: int) -> None:
        self.pack = pack
        self.limit = limit
        self.counts: Counter[str] = Counter()
        self.by_pack: dict[str, Counter[str]] = defaultdict(Counter)
        self.samples: dict[str, dict[str, None]] = defaultdict(dict)

    def add(self, check: str, owners: Iterable[Owner], sample: str) -> None:
        owners = set(owners)
        if self.pack is not None and self.pack not in owners:
            return
        self.counts[check] += 1
        for owner in owners:
            if owner is not None:
                self.by_pack[owner][check] += 1
        if len(self.samples[check]) < self.limit:
            self.samples[check][sample] = None


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


def _owner(value: Any) -> Owner:
    """저장된 ``pack_id``의 소유 팩. 빈 값, 0, false는 없는 것이다(``SqlDialect.json_truthy_text``와 같다)."""
    return str(value) if value else None


def _batches(items: Iterable[Any], size: int = _BATCH) -> Iterator[list[Any]]:
    it = iter(items)
    while batch := list(islice(it, size)):
        yield batch


def _in(column: str) -> str:
    return f"{column} IN (SELECT value FROM json_each(?))"


class _Table:
    """JSON 열에 ``pack_id``를 담은 표 하나. 팩 색인이 있으면 그 색인의 식을 그대로 쓴다.

    색인이 있는 표에는 깨진 JSON이 들어가지 못하므로 식이 예외를 내지 않는다. 색인이 없는 표는 깨진 행을
    소유 팩 없음으로 읽는 식을 쓴다.
    """

    def __init__(self, conn: sqlite3.Connection, name: str, id_column: str, json_column: str) -> None:
        self.conn = conn
        self.name = name
        self.id = id_column
        self.json = json_column
        plain = SQLITE.json_get(json_column, "pack_id")
        want = "".join(f"on{name}({plain})".lower().split())
        self.index = next((str(index) for index, sql in conn.execute(
            "SELECT name, sql FROM main.sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
            (name,)) if "".join(sql.lower().split()).replace('"', "").endswith(want)), None)
        self.pack = plain if self.index else SQLITE.json_get_safe(json_column, "pack_id")
        self.absent = f"({self.pack} IS NULL OR {self.pack} = '' OR {self.pack} = 0)"

    def rows(self, columns: str, pack: str | None) -> Iterator[tuple]:
        """팩 하나 또는 전체의 행. 마지막 열은 저장된 ``pack_id``다."""
        if pack is None:
            hint = f' INDEXED BY "{self.index}"' if self.index else ""
            return self.conn.execute(f"SELECT {columns}, {self.pack} FROM {self.name}{hint}")
        return self.conn.execute(f"SELECT {columns}, {self.pack} FROM {self.name} WHERE {self.pack} = ?", (pack,))

    def foreign(self, columns: str, key: str, ids: str, pack: str) -> Iterator[tuple]:
        """``key`` 열이 ``ids``에 드는 행 가운데 소유 팩이 ``pack``이 아닌 것."""
        return self.conn.execute(f"SELECT {columns}, {self.pack} FROM {self.name} "
                                 f"WHERE {_in(key)} AND {self.pack} IS NOT ?", (ids, pack))

    def lookup(self, columns: str, ids: str, spaces: str | None = None) -> Iterator[tuple]:
        where = _in(self.id) + (f" AND {_in('space')}" if spaces is not None else "")
        args = (ids,) if spaces is None else (ids, spaces)
        return self.conn.execute(f"SELECT {self.id}, {columns}, {self.pack} FROM {self.name} WHERE {where}", args)


class _Vectors:
    """``vec0`` 표의 소유 팩. 그림자 표만 읽고 벡터 본문은 읽지 않는다.

    소유 팩은 파티션 키 ``pack_id``이고 청크마다 하나다. ``_chunks``의 ``rowids``와 ``validity``가 그 청크의
    산 행을 말한다.
    """

    def __init__(self, conn: sqlite3.Connection, table: str, partition: str) -> None:
        self.conn = conn
        quoted = table.replace('"', '""')
        self.chunks, self.rowids = f'"{quoted}_chunks"', f'"{quoted}_rowids"'
        self.partition = partition
        self.owners = {chunk: _owner(owner) for chunk, owner in conn.execute(
            f"SELECT chunk_id, {partition} FROM {self.chunks}")}

    def rows(self, pack: str | None) -> Iterator[tuple[str, Owner]]:
        if pack is None:
            for node_id, chunk in self.conn.execute(f"SELECT id, chunk_id FROM {self.rowids}"):
                yield node_id, self.owners.get(chunk)
            return
        for validity, rowids in self.conn.execute(
                f"SELECT validity, rowids FROM {self.chunks} WHERE {self.partition} = ?", (pack,)):
            live = [rowid for i, rowid in enumerate(struct.unpack(f"<{len(rowids) // 8}q", rowids))
                    if validity[i // 8] >> (i % 8) & 1]
            for batch in _batches(live):
                for (node_id,) in self.conn.execute(
                        f"SELECT id FROM {self.rowids} WHERE {_in('rowid')}", (json.dumps(batch),)):
                    yield node_id, pack

    def lookup(self, ids: str) -> Iterator[tuple[str, Owner]]:
        for node_id, chunk in self.conn.execute(
                f"SELECT id, chunk_id FROM {self.rowids} WHERE {_in('id')}", (ids,)):
            yield node_id, self.owners.get(chunk)


def _spaces(conn: sqlite3.Connection, table: str) -> str:
    """``(space, node_id)`` 키의 표에 있는 공간 목록(JSON 배열). 키 색인을 건너뛰며 읽는다."""
    return json.dumps([row[0] for row in conn.execute(
        f"WITH RECURSIVE s(x) AS (SELECT min(space) FROM {table} UNION ALL "
        f"SELECT (SELECT min(space) FROM {table} WHERE space > s.x) FROM s WHERE s.x IS NOT NULL) "
        "SELECT x FROM s WHERE x IS NOT NULL")])


class _Store:
    """진단이 읽는 표 전부. 단일 SQLite에서는 네 연결이 같은 연결이다."""

    def __init__(self, graph: sqlite3.Connection, docs: sqlite3.Connection, sql: sqlite3.Connection,
                 vectors: _Vectors | None) -> None:
        for conn, table, key in ((graph, "graph_nodes", ["node_id"]),
                                 (graph, "graph_edges", ["from_id", "relation", "to_id"]),
                                 (docs, "doc_nodes", ["space", "node_id"]), (docs, "doc_sources", ["source_id"]),
                                 (sql, "ontology_nodes", None), (sql, "packs", None)):
            columns = conn.execute(f"PRAGMA main.table_info({table})").fetchall()
            found = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
            if not columns or (key is not None and found != key):
                raise AdminError("unsupported_layout", f"the store has no current {table} table", RC_UNSUPPORTED)
        self.nodes = _Table(graph, "graph_nodes", "node_id", "properties")
        self.edges = _Table(graph, "graph_edges", "from_id", "properties")
        self.docs = _Table(docs, "doc_nodes", "node_id", "properties")
        self.sources = _Table(docs, "doc_sources", "source_id", "metadata")
        self.tables = (self.nodes, self.edges, self.docs, self.sources)
        self.sql = sql
        self.vectors = vectors
        self.doc_spaces = _spaces(docs, "doc_nodes")
        self.registry_spaces = _spaces(sql, "ontology_nodes")
        self._source_tag = SQLITE.json_get_safe("metadata", "source")
        self.packs = {str(pack): str(status) for pack, status in sql.execute("SELECT pack_id, status FROM packs")}

    def source_rows(self, pack: str | None) -> Iterator[tuple[str, Owner]]:
        """원문의 (id, 소유 팩).

        ``pack_id``가 없으면 ``source``가 소유 팩이다(``load._doc_owner_pred``). 등록된 팩의 이름일 때만
        그렇게 읽는다. ``source``에는 파일 이름 같은 출처도 들어가기 때문이다.
        """
        for source_id, tag, raw in self.sources.rows(f"source_id, {self._source_tag}", pack):
            yield source_id, self._source_owner(raw, tag)
        if pack in self.packs:
            for source_id, tag in self.sources.conn.execute(
                    f"SELECT source_id, {self._source_tag} FROM doc_sources WHERE {self.sources.absent}"):
                if tag == pack:
                    yield source_id, pack

    def _source_owner(self, raw: Any, tag: Any) -> Owner:
        return _owner(raw) or (tag if isinstance(tag, str) and tag in self.packs else None)

    def in_graph(self, ids: list[str]) -> set[str]:
        return {row[0] for row in self.nodes.conn.execute(
            f"SELECT node_id FROM graph_nodes WHERE {_in('node_id')}", (json.dumps(ids),))}

    def states(self, ids: list[str]) -> dict[str, NodeState]:
        """id마다 모든 저장소의 행을 모은다."""
        out = {node_id: NodeState() for node_id in ids}
        wanted = json.dumps(ids)
        for node_id, node_type, space, raw in self.nodes.lookup("node_type, space_id", wanted):
            out[node_id].graph = (_owner(raw), node_type, space)
        for node_id, node_type, space, raw in self.docs.lookup("node_type, space", wanted, self.doc_spaces):
            out[node_id].docs.append((_owner(raw), node_type, space))
        for node_id, node_type, space in self.sql.execute(
                f"SELECT node_id, node_type, space FROM ontology_nodes WHERE {_in('node_id')} AND {_in('space')}",
                (wanted, self.registry_spaces)):
            out[node_id].registry.append((node_type, space))
        for source_id, tag, raw in self.sources.lookup(self._source_tag, wanted):
            out[source_id].has_source, out[source_id].source = True, self._source_owner(raw, tag)
        if self.vectors is not None:
            for node_id, owner in self.vectors.lookup(wanted):
                out[node_id].has_vector, out[node_id].vector = True, owner
        bare = [node_id for node_id, state in out.items() if state.graph is not None and not state.docs]
        if bare:
            for (node_id,) in self.nodes.conn.execute(
                    f"SELECT node_id FROM graph_nodes WHERE {_in('node_id')} AND node_type = 'Dataset' "
                    f"AND {SQLITE.json_get_safe('properties', 'created_by')} = 'title-backfill'",
                    (json.dumps(bare),)):
                owner = out[node_id].graph[0]
                out[node_id].title_anchor = owner is not None and node_id == anchor_node_id(owner)
        return out


# ---------------------------------------------------------------------------
# 진단
# ---------------------------------------------------------------------------


class _Audit:
    def __init__(self, store: _Store, pack: str | None, limit: int) -> None:
        self.store = store
        self.pack = pack
        self.found = _Findings(pack, limit)
        self.rows: dict[str, Counter[Owner]] = defaultdict(Counter)
        self.expected: Counter[str] = Counter()
        self._endpoints: dict[str, tuple[str, Owner]] = {}

    def _judge(self, ids: list[str]) -> None:
        for node_id, state in self.store.states(ids).items():
            if state.source_only and self.pack in (None, state.source):
                self.expected["sources_only"] += 1
            if state.title_anchor and self.pack in (None, state.graph[0]):
                self.expected["title_anchors"] += 1
            for check, owners in judge(state).items():
                self.found.add(check, owners, node_id)

    def _streams(self) -> Iterator[tuple[str, Iterator[tuple[str, Any]]]]:
        store, pack = self.store, self.pack
        yield "graph_nodes", store.nodes.rows("node_id", pack)
        yield "doc_nodes", store.docs.rows("node_id", pack)
        yield "doc_sources", store.source_rows(pack)
        if store.vectors is not None:
            yield "vectors", store.vectors.rows(pack)

    def nodes(self) -> None:
        """id마다 한 번 판정한다.

        팩 하나는 그 팩의 id 집합을 기억한다. 전체는 그래프에 있는 id를 그래프 차례에서 판정하고, 그 뒤의
        표에서는 그래프에 없는 id만 판정한다. 기억하는 것은 그래프에 없는 id뿐이다.
        """
        seen: set[str] = set()
        for table, stream in self._streams():
            for batch in _batches(stream):
                self.rows[table].update(_owner(owner) for _, owner in batch)
                ids = [node_id for node_id in dict.fromkeys(row[0] for row in batch) if node_id not in seen]
                if self.pack is None and table != "graph_nodes":
                    known = self.store.in_graph(ids)
                    ids = [node_id for node_id in ids if node_id not in known]
                if self.pack is not None or table != "graph_nodes":
                    seen.update(ids)
                if ids:
                    self._judge(ids)

    def edges(self) -> None:
        """엣지의 끝점을 본다. 팩 하나는 그 팩의 엣지와, 그 팩의 노드에 닿은 다른 팩의 엣지를 본다."""
        columns, table = "from_id, from_type, to_id, to_type, relation", self.store.edges
        for batch in _batches(table.rows(columns, self.pack)):
            self.rows["graph_edges"].update(_owner(row[-1]) for row in batch)
            self._judge_edges(batch)
        if self.pack is None:
            return
        seen: set[tuple[str, str, str]] = set()
        for nodes in _batches(self.store.nodes.rows("node_id", self.pack)):
            ids = json.dumps([row[0] for row in nodes])
            for key in ("from_id", "to_id"):
                for batch in _batches(table.foreign(columns, key, ids, self.pack)):
                    fresh = {(row[0], row[4], row[2]): row for row in batch}
                    self._judge_edges([row for edge, row in fresh.items() if edge not in seen])
                    seen.update(fresh)

    def _judge_edges(self, batch: list[tuple]) -> None:
        cache = self._endpoints
        if len(cache) > _ENDPOINT_CACHE:
            cache.clear()
        missing = {row[i] for row in batch for i in (0, 2)} - cache.keys()
        cache.update((node_id, (node_type, _owner(raw))) for node_id, node_type, raw
                     in self.store.nodes.lookup("node_type", json.dumps(sorted(missing))))
        for from_id, from_type, to_id, to_type, _relation, raw in batch:
            owner = _owner(raw)
            hits: dict[str, tuple[str, set[Owner]]] = {}
            for node_id, stored_type in ((from_id, from_type), (to_id, to_type)):
                node = cache.get(node_id)
                if node is None:
                    hits.setdefault("edge_endpoint_missing", (node_id, {owner}))
                    continue
                node_type, node_owner = node
                if node_type != stored_type:
                    hits.setdefault("edge_endpoint_type_differs", (node_id, {owner}))[1].add(node_owner)
                # 소유 팩이 없는 옛 노드로 가는 엣지는 저장소가 허용한다. rows_without_pack이 센다.
                if owner is not None and node_owner not in (None, owner):
                    hits.setdefault("edge_endpoint_owner_differs", (node_id, {owner}))[1].add(node_owner)
            for check, (node_id, owners) in hits.items():
                self.found.add(check, owners, node_id)

    def packs(self, registered: dict[str, str]) -> None:
        used = {owner for rows in self.rows.values() for owner in rows if owner is not None}
        for pack in sorted(used - registered.keys()):
            self.found.add("pack_unregistered", {pack}, pack)
        for pack, status in sorted(registered.items()):
            if status in ("partial", "creating") and self.pack in (None, pack):
                self.found.add(f"pack_{status}", {pack}, pack)

    def rows_without_pack(self) -> dict[str, dict[str, int]]:
        """소유 팩이 없는 행을 표마다 센다. ``fallback_tagged``의 뜻은 #325의 전역 카운트와 같다."""
        tables: dict[str, dict[str, int]] = {}
        for table in self.store.tables:
            tagged = " OR ".join(_json_string_present(SQLITE, table.json, key) for key in ("source", "source_id"))
            count = tag_count = 0
            for node_id, tag in table.conn.execute(
                    f"SELECT {table.id}, ({tagged}) FROM {table.name} WHERE {table.absent}"):
                count += 1
                tag_count += bool(tag)
                self.found.add("rows_without_pack", (), node_id)
            tables[table.name] = {"count": count, "fallback_tagged": tag_count}
        return tables

    def json_values(self) -> None:
        """표준 JSON이 아닌 값. SQLite의 JSON 함수는 ``NaN``을 읽으므로 엄격한 ``json_valid``로 가린다."""
        for table in self.store.tables:
            where, args = f"NOT json_valid({table.json})", ()
            if self.pack is not None:
                where, args = f"{table.pack} = ? AND {where}", (self.pack,)
            for node_id, raw in table.conn.execute(
                    f"SELECT {table.id}, {table.pack} FROM {table.name} WHERE {where}", args):
                self.found.add("json_not_standard", {_owner(raw)}, node_id)


def _report(audit: _Audit, *, unowned: dict[str, dict[str, int]] | None, skipped: list[dict[str, str]],
            status: str | None) -> dict[str, Any]:
    found, pack = audit.found, audit.pack
    skip_names = {item["name"] for item in skipped}
    checks: dict[str, Any] = {}
    for name, severity in CHECKS.items():
        if name in skip_names or ("vectors" in skip_names and name in _VECTOR_CHECKS):
            continue
        count = found.counts[name]
        checks[name] = {"gate": severity if count else PASS, "count": count, "samples": list(found.samples[name])}
    if unowned is not None:
        checks["rows_without_pack"]["tables"] = unowned
    gates = {check["gate"] for check in checks.values()}
    tables = ["graph_nodes", "graph_edges", "doc_nodes", "doc_sources"]
    tables += ["vectors"] if "vectors" not in skip_names else []
    out: dict[str, Any] = {
        "schema": SCHEMA,
        "scope": {"pack_id": pack, "status": status} if pack is not None else {"all": True},
        "gate": next((gate for gate in (FAIL, WARN) if gate in gates), PASS),
        "coverage_mode": "best_effort",
        "counts": {name: sum(audit.rows[name].values()) for name in tables}
        | {name: audit.expected[name] for name in ("sources_only", "title_anchors")},
        "checks": checks,
        "not_checked": [*skipped, *_NEVER_CHECKED],
    }
    if pack is not None:
        # 팩 색인이 없어 그 팩의 행을 찾으려고 전체를 한 번 훑은 표. 판정은 색인이 있을 때와 같다.
        out["full_scans"] = [table.name for table in audit.store.tables if table.index is None]
    else:
        out["packs_with_findings"] = {name: dict(counts) for name, counts in sorted(found.by_pack.items())}
    return out


def audit_store(store: _Store, pack: str | None, *, limit: int = DEFAULT_LIMIT, json_values: bool = False,
                vectors_reason: str | None = None) -> dict[str, Any]:
    """열린 표를 진단한다. ``pack``이 ``None``이면 전체다."""
    audit = _Audit(store, pack, limit)
    registered = store.packs
    audit.nodes()
    audit.edges()
    if pack is not None and pack not in registered and not any(audit.rows.values()):
        raise AdminError("pack_not_found", "no registered pack and no stored row has this pack_id", RC_UNSUPPORTED)
    audit.packs(registered)
    skipped = [] if store.vectors is not None else [{"name": "vectors", "reason": vectors_reason or "unavailable"}]
    unowned = None
    if pack is None:
        unowned = audit.rows_without_pack()
    else:
        skipped.append({"name": "rows_without_pack", "reason": "whole_store_only", "command": "--all"})
    if json_values:
        audit.json_values()
    else:
        skipped.append({"name": "json_not_standard", "reason": "not_requested", "command": "--json-values"})
    return _report(audit, unowned=unowned, skipped=skipped, status=registered.get(pack) if pack is not None else None)


# ---------------------------------------------------------------------------
# 파일 열기
# ---------------------------------------------------------------------------


def _vectors(conn: sqlite3.Connection, table: str | None) -> tuple[_Vectors | None, str | None]:
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    if table is None or table not in admin.vec_tables(conn):
        return None, "vector_table_not_found"
    layout = SqliteVecStore._ann_layout(types.SimpleNamespace(_table=table), conn)  # type: ignore[arg-type]
    if layout is None:
        return None, "vector_layout_unknown"
    return _Vectors(conn, table, layout[0]), None


@contextlib.contextmanager
def _reading(paths: dict[str, Path], *, immutable: bool) -> Iterator[dict[str, sqlite3.Connection]]:
    """파일마다 읽기 전용 연결을 열고 읽기 트랜잭션을 시작한다. 같은 파일은 연결 하나를 나눠 쓴다.

    파일이 여럿이면 블록이 끝날 때 어느 파일도 바뀌지 않았는지 본다. 여러 파일에 걸친 쓰기의 앞부분만
    읽으면 없는 결함이 나오기 때문이다.
    """
    with contextlib.ExitStack() as stack:
        conns: dict[Path, sqlite3.Connection] = {}
        watch: list[sqlite3.Connection] = []
        if len(set(paths.values())) > 1:
            for path in dict.fromkeys(paths.values()):
                watch.append(admin.connect_read(path, immutable=False))
                stack.callback(watch[-1].close)
        before = _data_versions(watch)
        for path in paths.values():
            if path not in conns:
                conns[path] = conn = admin.connect_read(path, immutable=immutable)
                stack.callback(conn.close)
                conn.execute("BEGIN")
                conn.execute("SELECT count(*) FROM main.sqlite_master").fetchone()
        yield {name: conns[path] for name, path in paths.items()}
        if _data_versions(watch) != before:
            raise AdminError("store_changed", "a store file changed during the audit; run it again when no writer runs",
                             RC_UNSUPPORTED)


def _data_versions(conns: list[sqlite3.Connection]) -> list[int]:
    """다른 연결의 커밋마다 바뀌는 값. 같은 연결의 값끼리만 비교할 수 있다."""
    return [conn.execute("PRAGMA data_version").fetchone()[0] for conn in conns]


_ROLES = ("graph", "docs", "sql", "vec")


def _five_files(settings: Any) -> dict[str, Path]:
    from opencrab.stores._single_file import reject_single_root

    root = Path(settings.local_data_dir)
    try:
        reject_single_root(str(root))
    except RuntimeError as exc:
        raise AdminError("store_binding_refused", str(exc)) from exc
    paths = {"graph": root / "graph.db", "docs": root / "doc_store.db", "sql": root / "opencrab.db"}
    if settings.vector_backend_resolved == "sqlite-vec":
        paths["vec"] = root / settings.vector_db_file
    missing = [path.name for path in paths.values() if not path.is_file()]
    if missing:
        raise AdminError("store_not_found", f"missing store files: {', '.join(missing)}")
    return paths


def audit_packs(settings: Any, pack: str | None, *, file: str | None = None, limit: int = DEFAULT_LIMIT,
                json_values: bool = False) -> dict[str, Any]:
    """설정이 가리키는 저장소, 또는 백업 세트의 ``single.db``(``file``)를 진단한다."""
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        if file is not None:
            source, paths = "file", dict.fromkeys(_ROLES, admin.backup_file(file))
        elif getattr(settings, "storage_mode", None) != "local":
            raise AdminError("unsupported_backend", "packs audit reads local SQLite stores only", RC_UNSUPPORTED)
        elif settings.single_sqlite_file:
            # 공유 수명 잠금을 쥔 채 읽는다. 복원(독점 잠금)과 겹치지 않는다.
            path, _ident = stack.enter_context(admin.bound_store(settings))
            source, paths = "store", dict.fromkeys(_ROLES, path)
        else:
            source, paths = "store", _five_files(settings)
        conns = stack.enter_context(_reading(paths, immutable=file is not None))
        vectors, reason = None, "backend_not_supported"
        if "vec" in conns:
            table = settings.vector_collection
            if file is not None:  # 백업의 컬렉션 이름은 지금 설정과 다를 수 있다.
                table = admin._primary_vec_table(conns["vec"], table)
            vectors, reason = _vectors(conns["vec"], table)
        store = _Store(conns["graph"], conns["docs"], conns["sql"], vectors)
        out = audit_store(store, pack, limit=limit, json_values=json_values, vectors_reason=reason)
    out["source"] = source
    out["snapshot"] = "single" if len(set(paths.values())) == 1 else "per_file"
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return out
