"""팩 정합성 진단(#237 1단계): 그래프, 노드 문서, 원문, 벡터를 읽기 전용으로 대조한다.

``opencrab packs audit``의 본체다. 저장소 객체를 만들지 않고 SQLite 파일을 ``mode=ro``로 연다. 저장소
factory는 표와 색인을 만들 수 있기 때문이다. ``write.lock``을 잡지 않는다. 단일 SQLite는 연결 하나의 읽기
트랜잭션에서 모든 표를 본다. 다섯 파일 배치는 파일마다 연결이 있어 파일 사이의 공통 스냅숏이 없다.
그래서 진단하는 동안 어느 파일이든 바뀌면 판정하지 않고 거부한다.

노드 id를 흘려 읽고 묶음마다 저장소별 행을 모아 ``judge`` 하나로 판정한다. 본 id를 기억하지 않으므로
메모리는 묶음, 벡터 청크, 팩과 유형 이름의 수를 따른다. 관계의 요구(#1093)만 요구에 맞는 엣지가 있는 노드마다 수 하나를
쥔다. 팩 하나의 진단은 그 팩의 행만 읽는다. 팩 하나와 전체가 같은 판정 함수를 쓰므로 전체 진단의 팩별 결과와 팩 하나의 결과가 같다.

출력에는 건수와 id, 엣지의 관계 이름만 싣는다. 본문과 속성 값은 싣지 않는다. 검사 표와 사용법은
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
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import chain, islice
from pathlib import Path
from typing import Any

from opencrab.common.provenance import Coverage
from opencrab.grammar import causal
from opencrab.grammar.manifest import NODE_TYPE_SPACE, SPACES, node_space
from opencrab.grammar.validator import validate_edge
from opencrab.ontology.bm25 import _MAX_PROPERTY_TEXT, _TEXT_FIELDS, _node_text
from opencrab.ontology.claim_status import CLAIM, PROMOTED
from opencrab.pack import delete_rows
from opencrab.pack.fork_remap import ids_before_forks, own_tails_before_forks
from opencrab.pack.gates.relations import RequirementCount
from opencrab.pack.load import _json_string_present
from opencrab.pack.ownership import PACK_ID_COLUMN_LIMIT, anchor_node_id
from opencrab.schemas.loader import installed_types
from opencrab.stores._graph_common import _valid_space, decode_properties
from opencrab.stores._sql_dialect import SQLITE, json_valid_expr
from opencrab.versions import admin
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError
from opencrab.versions.owned import owned_node_ids

SCHEMA = "localcrab.pack-audit/v1"
DEFAULT_LIMIT = 20
_BATCH = 500
_ENDPOINT_CACHE = 50_000
_NAMES = 40  # 싣는 유형 이름의 수

PASS, WARN, FAIL = "pass", "warn", "fail"
# 검사와 판정. fail은 읽는 사람이 틀리거나 빠진 결과를 보는 상태다. warn은 읽기 결과를 바꾸지 않거나, 바꿔도
# 다른 검색으로 찾을 수 있거나, 계약이 남겨 두기로 한 상태다(#696, #1129).
CHECKS: dict[str, str] = {
    "pack_unregistered": FAIL,
    "pack_partial": FAIL,
    "pack_creating": WARN,
    "edge_endpoint_missing": FAIL,
    "edge_endpoint_type_differs": FAIL,
    "edge_endpoint_owner_differs": WARN,
    "edge_not_in_grammar": WARN,
    "relation_requirement": WARN,
    "claim_promoted_without_evidence": WARN,
    "causal_basis_missing": WARN,
    "causal_evidence_missing": WARN,
    "graph_missing": FAIL,
    "document_missing": FAIL,
    "document_type_differs": FAIL,
    "document_space_differs": FAIL,
    "property_space_differs": WARN,
    "document_owner_differs": FAIL,
    "source_owner_differs": FAIL,
    "vector_owner_differs": FAIL,
    "vector_orphan": FAIL,
    "vector_table_not_configured": WARN,
    "vector_text_differs": FAIL,
    "vector_text_incomplete": WARN,
    "vector_missing": WARN,
    "source_node_missing": WARN,
    "source_node_owner_differs": WARN,
    "node_type_unknown": WARN,
    "node_space_differs": WARN,
    "rows_without_pack": WARN,
    "json_not_standard": FAIL,
}
# 벡터의 글을 읽는 검사. 글 열이 없는 벡터 표에서는 하지 않는다.
_TEXT_CHECKS = ("vector_text_differs", "vector_text_incomplete")
_VECTOR_CHECKS = ("vector_owner_differs", "vector_orphan", *_TEXT_CHECKS, "vector_missing")
# 이 명령이 보지 않는 것. pass를 "모두 맞다"로 읽지 않게 결과에 싣는다.
_NEVER_CHECKED = (
    {"name": "source_coverage", "reason": "no_manifest"},
    {"name": "property_values", "reason": "not_implemented"},
    # 노드와 엣지의 등록부에는 #635 앞의 판이 쓴 행만 남는다. 읽는 기능이 없으므로 결함이 아니다.
    {"name": "registry", "reason": "no_longer_written"},
    {"name": "source_fts", "reason": "other_command", "command": "opencrab packs source-fts-orphans"},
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
    has_vector: bool = False
    vector: Owner = None  # 파티션
    vector_meta: Owner = None  # 메타데이터의 pack_id. 파티션과 다른 벡터는 팩으로 한정한 검색에 나오지 않는다.
    vector_text_differs: bool = False  # 벡터의 글이 그 id의 원문이나 노드의 글이 아니다(#1165).
    vector_text: str | None = None  # 벡터의 글
    lost_fields: tuple[str, ...] = ()  # 값이 벡터의 글에 없는 노드의 본문 속성(#1268).
    has_source: bool = False
    source: Owner = None
    title_anchor: bool = False  # 제목 백필이 만든 앵커. 문서 행을 만들지 않는다.
    space: str | None = None  # 읽기가 보는 그래프 노드의 공간. 속성의 공간이 열보다 먼저다.
    other_property_space: bool = False  # 문서의 속성에 적힌 공간이 그래프 노드의 공간과 다르다(#1169).
    vector_missing: bool = False  # 글이 있는 원문인데 벡터가 없다(#1129).
    raw_copy: bool = False  # 벡터가 없는 fork의 원문. fork는 원본에 없는 벡터를 만들지 않는다.
    node_missing: bool = False  # 원문의 ``node_id``가 가리키는 노드가 그래프에 없다.
    foreign_node: bool = False  # 원문의 ``node_id``가 다른 팩의 노드를 가리킨다.

    @property
    def source_only(self) -> bool:
        return self.graph is None and not self.docs and self.has_source


def text_differs(node_id: str, vector: str, source: str | None) -> bool:
    """벡터의 글이 그 id의 원문의 글이, 원문이 없으면 노드의 글이 아닌가(#1165).

    노드의 글은 id로 시작한다(``bm25._node_text``). 그래서 노드의 속성을 읽지 않고 정한다. fork가 복사한 벡터의
    글에는 원본의 id가 있다. 도구가 만든 id는 포크가 앞의 팩 id도 바꾸므로 나머지만 견준다(#1232).
    """
    if source is not None:
        return vector != source
    heads = [_node_text({"node_id": known}) for known in ids_before_forks(node_id)]
    if any(vector == head or vector.startswith(head + " ") for head in heads):
        return False
    for tail in own_tails_before_forks(node_id):
        pack_id, found, rest = vector.partition(_node_text({"node_id": tail, "node_type": "TextUnit"}))
        # 팩 id에는 쌍점이 없다. 있으면 다른 글의 본문에 이 id가 나온 것이다.
        if found and 0 < len(pack_id) <= PACK_ID_COLUMN_LIMIT and ":" not in pack_id and (not rest or rest[0] == " "):
            return False
    return True


def _has_value(vector: str, value: Any) -> bool:
    """본문 속성의 값이 글에 있는가. 목록과 사전은 안의 값이 모두 있으면 된다. 키의 이름과 차례는 보지 않는다.

    글에는 목록과 사전이 ``str`` 꼴로 들어 있다. 본문 속성의 목록이 짧던 때의 글에는 풀려 있고 긴 값이 잘려 있다.
    """
    if isinstance(value, str):
        return value[:_MAX_PROPERTY_TEXT] in vector
    if str(value) in vector:
        return True
    rest = [value]
    while rest:
        item = rest.pop()
        if isinstance(item, (dict, list)):
            rest.extend(item.values() if isinstance(item, dict) else item)
        elif item is not None and str(item)[:_MAX_PROPERTY_TEXT] not in vector and (
                not isinstance(item, str) or repr(item)[1:-1] not in vector):  # str 꼴은 줄 바꿈과 따옴표를 바꿔 적는다.
            return False
    return True


def missing_fields(node_id: str, vector: str, props: Mapping[str, Any]) -> tuple[str, ...]:
    """노드의 본문 속성 가운데 값이 벡터의 글 어디에도 없는 것의 이름(#1268).

    글 전체가 같은지는 보지 않는다. 속성의 차례가 다르거나 같은 값이 다른 이름의 속성으로 들어 있으면 뜻이 같다.
    fork가 복사한 글은 원본의 값으로 만든 것이므로 보지 않는다. 빈 값은 ``_node_text``도 넣지 않는다.
    """
    head = _node_text({"node_id": node_id})
    if vector != head and not vector.startswith(head + " "):
        return ()
    return tuple(name for name in _TEXT_FIELDS if (value := props.get(name)) and not _has_value(vector, value))


def owns_node_vector(state: NodeState) -> bool:
    """벡터의 칸이 이 그래프 노드의 것인가. 원문이 있으면 원문의 칸이고, 소유 팩이 다르면 다른 검사가 센다."""
    return (state.graph is not None and not state.has_source and state.vector_text is not None
            and state.graph[0] is not None and state.graph[0] == state.vector)


def other_text(node_id: str, state: NodeState, vector: str, source: str | None) -> bool:
    """벡터에 다른 쪽의 글이 있는가. 칸의 주인과 벡터의 소유 팩이 다르면 다른 검사가 센다."""
    owner = state.source if state.has_source else state.graph[0] if state.graph else None
    return owner is not None and owner == state.vector and text_differs(node_id, vector, source)


def note_missing_vector(node_id: str, state: NodeState, source: str | None) -> None:
    """글이 있는 원문에 벡터가 없으면 ``state``에 적는다. fork의 원문은 복사할 때부터 없었는지 알 수 없어 따로 둔다."""
    if not state.has_vector and source and source.strip():
        state.raw_copy = len(ids_before_forks(node_id)) > 1
        state.vector_missing = not state.raw_copy


def judge(state: NodeState) -> dict[str, set[Owner]]:
    """어긋난 검사 이름마다 그 어긋남에 걸친 소유 팩을 돌려준다. 맞으면 빈 dict다."""
    found: dict[str, set[Owner]] = defaultdict(set)
    if state.vector_text_differs:
        found["vector_text_differs"].add(state.vector)
    if state.lost_fields:
        found["vector_text_incomplete"].add(state.vector)
    if state.vector_missing:
        found["vector_missing"].add(state.source)
    if state.node_missing:
        found["source_node_missing"].add(state.source)
    if state.foreign_node:
        found["source_node_owner_differs"].add(state.source)
    if state.graph is None:
        owners = {owner for owner, _, _ in state.docs}
        if state.docs:
            found["graph_missing"].update(owners)
            if state.has_source and state.source not in owners:
                found["source_owner_differs"].update((*owners, state.source))
        elif state.has_source:
            owners = {state.source}
        if state.has_vector and not owners:
            found["vector_orphan"].add(state.vector)
        elif state.has_vector and (state.vector not in owners or state.vector_meta != state.vector):
            found["vector_owner_differs"].update((*owners, state.vector))
        return dict(found)

    owner, node_type, space = state.graph
    if not state.docs and not state.title_anchor:
        found["document_missing"].add(owner)
    for doc_owner, doc_type, doc_space in state.docs:
        if doc_owner != owner:
            found["document_owner_differs"].update((owner, doc_owner))
        if doc_space != space:
            found["document_space_differs"].update((owner, doc_owner))
            continue
        if doc_type != node_type:
            found["document_type_differs"].update((owner, doc_owner))
        if state.other_property_space:
            found["property_space_differs"].update((owner, doc_owner))
    if state.has_source and state.source != owner:
        found["source_owner_differs"].update((owner, state.source))
    if state.has_vector and (state.vector != owner or state.vector_meta != owner):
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
    """비어 있지 않은 문자열만 팩 이름이다."""
    return value if isinstance(value, str) and value else None


def _owner_expr(column: str, pack: str) -> str:
    """배열과 객체의 첫 글자가 있는 값만 JSON 형을 확인한다. 보통 이름은 색인에서 바로 읽는다."""
    return (f"CASE WHEN substr({pack}, 1, 1) IN ('[', '{{') THEN "
            f"CASE WHEN json_type({column}, '$.pack_id') = 'text' THEN {pack} END ELSE {pack} END")


def _standard(column: str) -> str:
    """같은 객체에 같은 키가 둘이면 거부한다. 깨진 값에는 json_tree를 부르지 않는다."""
    return (f"CASE WHEN json_valid({column}) THEN NOT EXISTS (SELECT 1 FROM json_tree({column}) "
            "GROUP BY parent, key HAVING count(*) > 1) ELSE 0 END")


def _batches(items: Iterable[Any]) -> Iterator[list[Any]]:
    it = iter(items)
    while batch := list(islice(it, _BATCH)):
        yield batch


def _in(column: str) -> str:
    return f"{column} IN (SELECT value FROM json_each(?))"


class _Table:
    """JSON 열에 ``pack_id``를 담은 표 하나. 팩 색인이 있으면 그 색인의 식을 그대로 쓴다.

    색인이 있는 표에는 깨진 JSON이 들어가지 못하므로 식이 예외를 내지 않는다. 색인이 없는 표는 깨진 행을
    소유 팩 없음으로 읽는 식을 쓴다. ``json_values``이면 행마다 표준 JSON인지도 함께 읽는다. SQLite의 JSON
    함수는 ``NaN``을 읽으므로 엄격한 ``json_valid``로 가린다.
    """

    def __init__(self, conn: sqlite3.Connection, name: str, id_column: str, json_column: str,
                 json_values: bool) -> None:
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
        self.scan = f'{name} INDEXED BY "{self.index}"' if self.index else name
        # 읽기는 속성의 공간이 글이면 열보다 먼저 쓴다(_merge_space).
        self.given_space = SQLITE.json_field(json_column, "'$.space'", safe=True).text
        self.owner = _owner_expr(json_column, self.pack)
        self.valid = _standard(json_column) if json_values else "1"
        self.absent = f"({self.pack} IS NULL OR {self.pack} = '' OR {self.pack} = 0)"
        # _owner가 팩 이름으로 읽지 않는 값. 숫자는 문자열보다 앞에 놓인다.
        self.unowned = f"coalesce({self.owner}, '') <= ''"

    def _scope(self, pack: str) -> str:
        # 색인으로 찾은 값이 배열이나 객체의 표기와 같을 수 있다.
        guard = f" AND {self.owner} IS NOT NULL" if pack.startswith(("[", "{")) else ""
        return f"{self.pack} = ?{guard}"

    def rows(self, columns: str, pack: str | None) -> Iterator[tuple]:
        """팩 하나 또는 전체의 행. 끝의 두 열은 표준 JSON인지와 저장된 ``pack_id``다."""
        columns = f"{columns}, {self.valid}, {self.owner}"
        if pack is None:
            return self.conn.execute(f"SELECT {columns} FROM {self.scan}")
        return self.conn.execute(f"SELECT {columns} FROM {self.name} WHERE {self._scope(pack)}", (pack,))

    def of_types(self, node_types: list[str], pack: str | None) -> Iterator[tuple]:
        """유형이 ``node_types``에 드는 노드의 (id, 유형, 저장된 ``pack_id``)."""
        hint = f' INDEXED BY "{self.index}"' if pack is not None and self.index else ""
        scope = f" AND {self._scope(pack)}" if pack is not None else ""
        return self.conn.execute(
            f"SELECT node_id, node_type, {self.owner} FROM {self.name}{hint} WHERE {_in('node_type')}{scope}",
            (json.dumps(node_types), *([] if pack is None else [pack])))

    def foreign(self, columns: str, key: str, ids: str, pack: str) -> Iterator[tuple]:
        """``key`` 열이 ``ids``에 드는 행 가운데 소유 팩이 ``pack``이 아닌 것."""
        return self.conn.execute(f"SELECT {columns}, {self.owner} FROM {self.name} "
                                 f"WHERE {_in(key)} AND {self.owner} IS NOT ?", (ids, pack))

    def lookup_owner(self, ids: str) -> Iterator[tuple]:
        return self.conn.execute(f"SELECT {self.id}, {self.owner} FROM {self.name} WHERE {_in(self.id)}", (ids,))

    def lookup(self, columns: str, ids: str, spaces: str | None = None) -> Iterator[tuple]:
        where = _in(self.id) + (f" AND {_in('space')}" if spaces is not None else "")
        args = (ids,) if spaces is None else (ids, spaces)
        return self.conn.execute(f"SELECT {self.id}, {columns}, {self.owner} FROM {self.name} WHERE {where}", args)


def _source_tag(table: _Table) -> str:
    """배열과 객체도 owner 식에서 NULL이 되지만 source로 메우지 않는다."""
    tag = SQLITE.json_field(table.json, "'$.source'", safe=True).text
    return f"CASE WHEN {table.absent} THEN {tag} END"


def _registered_source(tag: Any, packs: Container[str]) -> Owner:
    """source에는 파일 이름도 들어가므로 등록된 팩 이름만 받는다."""
    return tag if isinstance(tag, str) and tag in packs else None


class _Vectors:
    """``vec0`` 표의 소유 팩. 그림자 표만 읽고 벡터 본문은 읽지 않는다.

    소유 팩은 파티션 키 ``pack_id``이고 청크마다 하나다. ``_chunks``의 ``rowids``는 그 청크의 자리에 있던 행
    번호다. 지운 행의 번호도 남을 수 있으므로 행 표의 ``chunk_id``가 같은 것만 읽는다.
    """

    def __init__(self, conn: sqlite3.Connection, table: str, partition: str, metadata: str,
                 document: str | None) -> None:
        self.conn = conn
        quoted = table.replace('"', '""')
        self.chunks, self.rowids = f'"{quoted}_chunks"', f'"{quoted}_rowids"'
        self.auxiliary, self.metadata = f'"{quoted}_auxiliary"', f"a.{metadata}"
        self.meta_owner = _owner_expr(self.metadata, SQLITE.json_get_safe(self.metadata, "pack_id"))
        self.partition = partition
        self.has_text, self.text = document is not None, f"a.{document}" if document else "NULL"
        self.owners = {chunk: _owner(owner) for chunk, owner in conn.execute(
            f"SELECT chunk_id, {partition} FROM {self.chunks}")}

    def rows(self, pack: str | None, json_values: bool) -> Iterator[tuple[str, None, int, Owner]]:
        valid = _standard(self.metadata) if json_values else "1"
        join = f" LEFT JOIN {self.auxiliary} a ON a.rowid = r.rowid" if json_values else ""
        select = f"SELECT r.id, r.chunk_id, {valid} FROM {self.rowids} r{join}"
        if pack is None:
            for node_id, chunk, ok in self.conn.execute(select):
                yield node_id, None, ok, self.owners.get(chunk)
            return
        for chunk, rowids in self.conn.execute(
                f"SELECT chunk_id, rowids FROM {self.chunks} WHERE {self.partition} = ?", (pack,)):
            for batch in _batches(struct.unpack(f"<{len(rowids) // 8}q", rowids)):
                for node_id, _, ok in self.conn.execute(
                        f"{select} WHERE {_in('r.rowid')} AND r.chunk_id = ?", (json.dumps(batch), chunk)):
                    yield node_id, None, ok, pack

    def lookup(self, ids: str) -> Iterator[tuple[str, Owner, Owner, str]]:
        """id마다 파티션의 소유 팩, 메타데이터의 소유 팩과 벡터의 글."""
        for node_id, chunk, raw, text in self.conn.execute(
                f"SELECT r.id, r.chunk_id, {self.meta_owner}, {self.text} FROM {self.rowids} r "
                f"LEFT JOIN {self.auxiliary} a ON a.rowid = r.rowid WHERE {_in('r.id')}", (ids,)):
            yield node_id, self.owners.get(chunk), _owner(raw), text or ""


def _spaces(conn: sqlite3.Connection, table: str) -> str:
    """``(space, node_id)`` 키의 표에 있는 공간 목록(JSON 배열). 키 색인을 건너뛰며 읽는다."""
    return json.dumps(delete_rows.distinct(conn, table, "space"))


class _Store:
    """진단이 읽는 표 전부. 단일 SQLite에서는 네 연결이 같은 연결이다."""

    def __init__(self, graph: sqlite3.Connection, docs: sqlite3.Connection, sql: sqlite3.Connection,
                 vectors: _Vectors | None, *, json_values: bool = False) -> None:
        for conn, table, key in ((graph, "graph_nodes", ["node_id"]),
                                 (graph, "graph_edges", ["from_id", "relation", "to_id"]),
                                 (docs, "doc_nodes", ["space", "node_id"]), (docs, "doc_sources", ["source_id"]),
                                 (sql, "packs", None)):
            columns = conn.execute(f"PRAGMA main.table_info({table})").fetchall()
            found = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
            if not columns or (key is not None and found != key):
                raise AdminError("unsupported_layout", f"the store has no current {table} table", RC_UNSUPPORTED)
        self.nodes = _Table(graph, "graph_nodes", "node_id", "properties", json_values)
        self.edges = _Table(graph, "graph_edges", "from_id", "properties", json_values)
        self.docs = _Table(docs, "doc_nodes", "node_id", "properties", json_values)
        self.sources = _Table(docs, "doc_sources", "source_id", "metadata", json_values)
        self.tables = (self.nodes, self.edges, self.docs, self.sources)
        self.json_values = json_values
        self.vectors = vectors
        self.other_vectors: dict[str, int] = {}
        self.doc_spaces = _spaces(docs, "doc_nodes")
        # 바이트로 견준다. UTF-8이 아닌 값이 진단을 멈추지 않게 한다. 글이 아닌 값은 빈 글로 읽는다. 키가 없으면 NULL이다.
        kind = f"json_type(CASE WHEN {json_valid_expr('properties')} THEN properties END, '$.space')"
        self._doc_given_space = f"CASE WHEN {kind} IS NOT NULL THEN CAST(COALESCE({self.docs.given_space}, '') AS BLOB) END"
        self._source_tag = _source_tag(self.sources)
        # 글인 값만 노드를 가리킨다. 바이트로 읽는다. UTF-8이 아닌 값이 진단을 멈추지 않게 한다.
        named = SQLITE.json_field("metadata", "'$.node_id'", safe=True).text
        self._source_node = f"CAST({named} AS BLOB)"
        self.packs = {str(pack): str(status) for pack, status in sql.execute("SELECT pack_id, status FROM packs")}

    def source_rows(self, pack: str | None) -> Iterator[tuple[str, Any, Owner]]:
        """원문의 (id, 표준 JSON인지, 소유 팩).

        ``pack_id``가 없으면 ``source``가 소유 팩이다(``load._doc_owner_pred``). 등록된 팩의 이름일 때만
        그렇게 읽는다. ``source``에는 파일 이름 같은 출처도 들어가기 때문이다.
        """
        table = self.sources
        # 팩 색인이 있으면 두 조건을 따로 찾고, 없으면 표를 한 번만 훑는다.
        stream = table.rows(f"source_id, {self._source_tag}", pack if table.index else None)
        if pack in self.packs and table.index:
            stream = chain(stream, table.conn.execute(
                f"SELECT source_id, {self._source_tag}, {table.valid}, {table.owner} FROM doc_sources "
                f"WHERE {table.absent} AND {SQLITE.json_get('metadata', 'source')} = ?", (pack,)))
        for source_id, tag, valid, raw in stream:
            owner = self._source_owner(raw, tag)
            if pack is None or owner == pack:
                yield source_id, valid, owner

    def origins(self, pack: str | None) -> Iterator[tuple[str, Iterator[tuple[str, Any, Owner]]]]:
        """출처를 적는 행의 갈래마다 (id, JSON 본문, 소유 팩)."""
        nodes = self.nodes.rows(f"node_id, properties, node_type, space_id, {self.nodes.given_space}", pack)
        yield "evidence_nodes", (
            (node_id, raw, _owner(owner)) for node_id, raw, node_type, space, given, _valid, owner in nodes
            if node_space(_valid_space(given) or space, node_type) == "evidence")
        for batch in _batches(self.source_rows(pack)):
            owners = {source_id: owner for source_id, _valid, owner in batch}
            yield "sources", ((row[0], row[1], owners[row[0]]) for row in
                              self.sources.lookup("metadata", json.dumps(list(owners))))

    def _source_owner(self, raw: Any, tag: Any) -> Owner:
        if raw:
            return _owner(raw)
        return _registered_source(tag, self.packs)

    def in_graph(self, ids: list[str], pack: str | None) -> set[str]:
        """그래프에 있는 id. ``pack``이 있으면 그 팩의 노드만 본다."""
        return {node_id for node_id, raw in self.nodes.lookup_owner(json.dumps(ids))
                if pack is None or _owner(raw) == pack}

    def states(self, ids: list[str], pack: str | None = None) -> dict[str, NodeState]:
        """id마다 모든 저장소의 행을 모은다. ``pack``이 있으면 다른 팩의 원문은 소유 팩만 읽는다."""
        out = {node_id: NodeState() for node_id in ids}
        wanted = json.dumps(ids)
        for node_id, node_type, space, given, raw in self.nodes.lookup(
                f"node_type, space_id, {self.nodes.given_space}", wanted):
            out[node_id].graph = (_owner(raw), node_type, space)
            out[node_id].space = _valid_space(given) or space or None
        for node_id, node_type, space, given, raw in self.docs.lookup(
                f"node_type, space, {self._doc_given_space}", wanted, self.doc_spaces):
            state = out[node_id]
            state.docs.append((_owner(raw), node_type, space))
            if given is not None and state.graph is not None and space == state.graph[2]:
                state.other_property_space = given != (state.space or "").encode("utf-8", "surrogatepass")
        mine = wanted
        if pack is not None:
            for source_id, tag, raw in self.sources.lookup(self._source_tag, wanted):
                if (owner := self._source_owner(raw, tag)) != pack:
                    out[source_id].has_source, out[source_id].source = True, owner
            mine = json.dumps([node_id for node_id, state in out.items() if not state.has_source])
        texts, shown = {}, {}  # 원문의 글과 원문이 가리키는 노드 id
        for source_id, tag, pointed, text, raw in self.sources.lookup(
                f"{self._source_tag}, {self._source_node}, text", mine):
            out[source_id].has_source, out[source_id].source = True, self._source_owner(raw, tag)
            texts[source_id] = text
            if pointed and (named := pointed.decode("utf-8", "surrogatepass")) != source_id:
                shown[source_id] = named
        if self.vectors is not None:
            for node_id, owner, meta_owner, text in self.vectors.lookup(wanted):
                state = out[node_id]
                state.has_vector, state.vector, state.vector_meta = True, owner, meta_owner
                if self.vectors.has_text:
                    state.vector_text = text
                    state.vector_text_differs = other_text(node_id, state, text, texts.get(node_id))
            for node_id, text in texts.items():
                note_missing_vector(node_id, out[node_id], text)
        if shown:
            names = json.dumps(list(set(shown.values())))
            targets = {key: _owner(raw) for key, raw in self.nodes.lookup_owner(names)}
            for source_id, named in shown.items():
                state = out[source_id]
                state.node_missing = named not in targets
                if state.source and (owner := targets.get(named)):
                    state.foreign_node = owner != state.source
        bare = [node_id for node_id, state in out.items() if state.graph is not None and not state.docs]
        if bare:
            for (node_id,) in self.nodes.conn.execute(
                    f"SELECT node_id FROM graph_nodes WHERE {_in('node_id')} AND node_type = 'Dataset' "
                    f"AND {SQLITE.json_get_safe('properties', 'created_by')} = 'title-backfill'",
                    (json.dumps(bare),)):
                owner = out[node_id].graph[0]
                out[node_id].title_anchor = owner is not None and node_id == anchor_node_id(owner)
        return out

    def read_lost_fields(self, states: Mapping[str, NodeState]) -> None:
        """노드의 속성을 읽어 벡터의 글에 없는 본문 속성을 ``states``에 적는다. 손상된 속성은 견주지 않는다."""
        ids = json.dumps([node_id for node_id, state in states.items() if owns_node_vector(state)])
        # 바이트로 읽는다. UTF-8이 아닌 값이 진단을 멈추지 않게 한다.
        for node_id, raw in self.nodes.conn.execute(
                f"SELECT node_id, CAST(properties AS BLOB) FROM graph_nodes WHERE {_in('node_id')}", (ids,)):
            try:
                props, _corrupted = decode_properties(raw.decode("utf-8", "surrogatepass"))
            except (AttributeError, UnicodeDecodeError):
                continue
            state = states[node_id]
            state.lost_fields = missing_fields(node_id, state.vector_text or "", props)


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
        self.types = NODE_TYPE_SPACE | {name: spec["space"] for name, spec in installed_types().items()}
        self.unknown_types: Counter[str] = Counter()
        self.other_spaces: Counter[tuple[str, str | None]] = Counter()
        self.bare_nodes: Counter[str] = Counter()
        self.lost_fields: Counter[str] = Counter()
        self._endpoints: dict[str, tuple[str, Owner, str | None]] = {}
        self.requirements = RequirementCount(limit)
        self.basis = causal.BasisCount(limit)

    def _in_scope(self, owner: Owner) -> bool:
        return self.pack is None or owner == self.pack

    def _judged_before(self, table: str, space: str | None, state: NodeState) -> bool:
        """앞 차례의 표나 같은 표의 앞 행에서 이미 판정한 id인가. 본 id를 기억하는 대신 행으로 정한다."""
        spaces = [doc_space for owner, _, doc_space in state.docs if self._in_scope(owner)]
        if table == "doc_nodes":
            return space != min(spaces, default=space)
        if table == "doc_sources":
            return bool(spaces)
        return bool(spaces) or (state.has_source and self._in_scope(state.source))

    def _judge(self, table: str, ids: dict[str, str | None]) -> None:
        bare: dict[str, str] = {}
        states = self.store.states(list(ids), self.pack)
        if table == "graph_nodes":  # 범위의 그래프 노드는 이 차례에서만 판정한다.
            self.store.read_lost_fields(states)
        for node_id, state in states.items():
            if table != "graph_nodes" and self._judged_before(table, ids[node_id], state):
                continue
            if state.source_only and self.pack in (None, state.source):
                self.expected["sources_only"] += 1
            if state.title_anchor and self.pack in (None, state.graph[0]):
                self.expected["title_anchors"] += 1
            if state.raw_copy and self.pack in (None, state.source):
                self.expected["forked_sources_without_vector"] += 1
            if state.graph is not None and self._in_scope(state.graph[0]):
                self._judge_type(node_id, state)
                # 원문이 있으면 원문의 검사가 본다. 앵커는 팩의 기록이고 내용이 아니다.
                owner, node_type, _ = state.graph
                if self.store.vectors is not None and not (
                        state.has_vector or state.has_source or node_id == anchor_node_id(owner or "")):
                    bare[node_id] = node_type
            self.lost_fields.update(state.lost_fields)
            for check, owners in judge(state).items():
                self.found.add(check, owners, node_id)
        if bare:  # 판본의 노드는 일부러 벡터 없이 쓴다.
            for node_id in owned_node_ids(self.store.nodes.conn, bare):
                del bare[node_id]
            self.bare_nodes.update(bare.values())

    def _judge_type(self, node_id: str, state: NodeState) -> None:
        """노드의 유형과 공간을 문법, 설치한 스키마와 견준다(#1129)."""
        owner, node_type, _ = state.graph  # type: ignore[misc]
        if node_type not in self.types:
            self.unknown_types[node_type] += 1
            self.found.add("node_type_unknown", {owner}, node_id)
        elif state.space not in (None, self.types[node_type]):
            # 문법에 없는 공간은 속성에 적힌 임의의 글일 수 있으므로 싣지 않는다.
            self.other_spaces[node_type, state.space if state.space in SPACES else None] += 1
            self.found.add("node_space_differs", {owner}, node_id)

    def _streams(self) -> Iterator[tuple[str, Iterator[tuple[str, str | None, Any, Any]]]]:
        """표마다 (id, 공간, 표준 JSON인지, 소유 팩)."""
        store, pack = self.store, self.pack
        yield "graph_nodes", store.nodes.rows("node_id, NULL", pack)
        yield "doc_nodes", store.docs.rows("node_id, space", pack)
        yield "doc_sources", ((node_id, None, valid, owner) for node_id, valid, owner in store.source_rows(pack))
        if store.vectors is not None:
            yield "vectors", store.vectors.rows(pack, store.json_values)

    def nodes(self) -> None:
        """id마다 한 번 판정한다. 범위의 행이 처음 나오는 표와 공간의 차례에서 판정한다."""
        for table, stream in self._streams():
            for batch in _batches(stream):
                self._count(table, batch)
                ids: dict[str, str | None] = {}
                for node_id, space, _valid, _raw in batch:
                    ids[node_id] = min(space, ids[node_id]) if ids.get(node_id) is not None else space
                if table != "graph_nodes":
                    for node_id in self.store.in_graph(list(ids), self.pack):
                        del ids[node_id]
                if ids:
                    self._judge(table, ids)

    def _count(self, table: str, batch: list[tuple]) -> None:
        """행을 소유 팩별로 세고 표준 JSON이 아닌 행을 적는다."""
        self.rows[table].update(_owner(row[-1]) for row in batch)
        for row in batch:
            if table == "vectors" and row[-1] is None:
                self.found.add("rows_without_pack", (), row[0])
            if not row[-2]:
                self.found.add("json_not_standard", {_owner(row[-1])}, row[0])

    def edges(self) -> None:
        """엣지의 끝점을 본다. 팩 하나는 그 팩의 엣지와, 그 팩의 노드에 닿은 다른 팩의 엣지를 본다."""
        # 속성은 인과를 뜻하는 관계에서만 읽는다(#1091).
        names = ", ".join(f"'{name}'" for name in sorted(causal.CAUSAL_NAMES))
        columns = f"from_id, from_type, to_id, to_type, relation, CASE WHEN relation IN ({names}) THEN properties END"
        table = self.store.edges
        for batch in _batches(table.rows(columns, self.pack)):
            self._count("graph_edges", batch)
            self._judge_edges(batch)
        if self.pack is None:
            return
        for nodes in _batches(self.store.nodes.rows("node_id", self.pack)):
            ids = json.dumps([row[0] for row in nodes])
            for key in ("from_id", "to_id"):
                for batch in _batches(table.foreign(columns, key, ids, self.pack)):
                    # 두 끝점이 모두 이 팩의 노드인 엣지는 from_id 차례에서 이미 보았다.
                    self._judge_edges(batch, skip_from_pack=key == "to_id")

    def _judge_edges(self, batch: list[tuple], *, skip_from_pack: bool = False) -> None:
        cache = self._endpoints
        if len(cache) > _ENDPOINT_CACHE:
            cache.clear()
        bases = [decode_properties(row[5])[0] for row in batch]  # 손상된 행은 빈 속성이고 근거가 없는 것으로 센다
        named = {node_id for props in bases for node_id in causal.evidence_ids(props)}
        missing = ({row[i] for row in batch for i in (0, 2)} | named) - cache.keys()
        cache.update((node_id, (node_type, _owner(raw), node_space(_valid_space(given) or space, node_type)))
                     for node_id, node_type, space, given, raw
                     in self.store.nodes.lookup(f"node_type, space_id, {self.store.nodes.given_space}", json.dumps(sorted(missing))))
        for (from_id, from_type, to_id, to_type, relation, *_, raw), props in zip(batch, bases, strict=True):
            if skip_from_pack and cache.get(from_id, ("", None, None))[1] == self.pack:
                continue
            owner = _owner(raw)
            hits: dict[str, tuple[str, set[Owner]]] = {}
            for node_id, stored_type in ((from_id, from_type), (to_id, to_type)):
                node = cache.get(node_id)
                if node is None:
                    hits.setdefault("edge_endpoint_missing", (node_id, {owner}))
                    continue
                node_type, node_owner, _space = node
                if node_type != stored_type:
                    hits.setdefault("edge_endpoint_type_differs", (node_id, {owner}))[1].add(node_owner)
                # 소유 팩이 없는 옛 노드로 가는 엣지는 저장소가 허용한다. rows_without_pack이 센다.
                if owner is not None and node_owner not in (None, owner):
                    hits.setdefault("edge_endpoint_owner_differs", (node_id, {owner}))[1].add(node_owner)
            spaces = [cache[node_id][2] if node_id in cache else None for node_id in (from_id, to_id)]
            if None not in spaces and not validate_edge(*spaces, relation).valid:
                hits["edge_not_in_grammar"] = (f"{from_id} -[{relation}]-> {to_id}", {owner})
            ends = [cache.get(node_id) for node_id in (from_id, to_id)]
            if all(end is not None and end[1] == owner for end in ends):
                self.requirements.add_edge(relation, *((node_id, end[0], end[2]) for node_id, end
                                                       in zip((from_id, to_id), ends, strict=True)))
            if self._in_scope(owner):  # 개정본에서 나가는 엣지도 센다(#1091)
                if self.basis.add((from_id, spaces[0]), relation, (to_id, spaces[1]), props):
                    hits["causal_basis_missing"] = (causal.edge_text(from_id, relation, to_id), {owner})
                unknown = [node_id for node_id in causal.evidence_ids(props) if cache.get(node_id, ("", None, None))[2] != "evidence"]
                if unknown and causal.is_causal(spaces[0], relation, spaces[1]):
                    hits["causal_evidence_missing"] = (unknown[0], {owner})
            for check, (node_id, owners) in hits.items():
                self.found.add(check, owners, node_id)

    def relations(self) -> None:
        """유형 스키마의 관계 요구를 채우지 못한 노드. ``edges``가 센 수를 쓰므로 그 뒤에 부른다(#1093)."""
        types = [name for name in self.types if self.requirements.requirements(name)]
        no_evidence: dict[str, Owner] = {}
        for node_id, node_type, raw in self.store.nodes.of_types(types, self.pack):
            if (owner := _owner(raw)) is not None and (unmet := self.requirements.judge(node_id, node_type)):
                self.found.add("relation_requirement", {owner}, node_id)
                if node_type == CLAIM and any(rule.asks_evidence for rule in unmet):
                    no_evidence[node_id] = owner
        # 상태는 근거가 없는 주장만 읽는다(#1090). 거의 모든 주장에는 근거가 있다.
        status = SQLITE.json_get_safe("properties", "status")
        for batch in _batches(no_evidence):
            for node_id, value, _pack in self.store.nodes.lookup(status, json.dumps(batch)):
                if value == PROMOTED:
                    self.found.add("claim_promoted_without_evidence", {no_evidence[node_id]}, node_id)

    def provenance(self) -> dict[Owner, Coverage]:
        """근거 노드와 원문 행에 출처가 적힌 수를 소유 팩별로 센다(#1092). 판정하지 않는다."""
        by_owner: dict[Owner, Coverage] = defaultdict(Coverage)
        for kind, stream in self.store.origins(self.pack):
            for row_id, raw, owner in stream:
                try:
                    values = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    values = None
                by_owner[owner].add(kind, values if isinstance(values, dict) else {}, owner, row_id)
        return by_owner

    def packs(self, registered: dict[str, str]) -> None:
        used = {owner for rows in self.rows.values() for owner in rows if owner is not None}
        for pack in sorted(used - registered.keys()):
            self.found.add("pack_unregistered", {pack}, pack)
        for pack, status in sorted(registered.items()):
            if status in ("partial", "creating"):
                self.found.add(f"pack_{status}", {pack}, pack)

    def rows_without_pack(self) -> dict[str, dict[str, int]]:
        """소유 팩이 없는 행을 표마다 센다. ``fallback_tagged``의 뜻은 #325의 전역 카운트와 같다.

        ``pack_id``가 문자열이 아닌 행은 ``source``로 소유를 정하지 않으므로 태그가 있어도 세지 않는다.
        """
        tables: dict[str, dict[str, int]] = {}
        for table in self.store.tables:
            # 앞서 센 소유 누락이 없으면 다시 읽지 않는다. 원문은 source로 소유를 메웠을 수 있다.
            if table is not self.store.sources and not self.rows[table.name][None]:
                tables[table.name] = {"count": 0, "fallback_tagged": 0}
                continue
            tagged = " OR ".join(_json_string_present(SQLITE, table.json, key) for key in ("source", "source_id"))
            count = tag_count = 0
            for node_id, tag in table.conn.execute(
                    f"SELECT {table.id}, ({table.absent} AND ({tagged})) FROM {table.scan} WHERE {table.unowned}"):
                count += 1
                tag_count += bool(tag)
                self.found.add("rows_without_pack", (), node_id)
            tables[table.name] = {"count": count, "fallback_tagged": tag_count}
        if self.rows["vectors"][None]:
            tables["vectors"] = {"count": self.rows["vectors"][None]}
        return tables


def _report(audit: _Audit, *, unowned: dict[str, dict[str, int]] | None, skipped: list[dict[str, str]],
            status: str | None) -> dict[str, Any]:
    found, pack = audit.found, audit.pack
    skip_names = {item["name"] for item in skipped}
    checks: dict[str, Any] = {}
    for name, severity in CHECKS.items():
        if name == "vector_table_not_configured":
            if tables_with_rows := audit.store.other_vectors:
                checks[name] = {"gate": severity, "count": len(tables_with_rows), "tables": tables_with_rows, "samples": []}
            continue
        if name in skip_names or ("vectors" in skip_names and name in _VECTOR_CHECKS):
            continue
        count = found.counts[name]
        checks[name] = {"gate": severity if count else PASS, "count": count, "samples": list(found.samples[name])}
    checks["relation_requirement"]["requirements"] = audit.requirements.report()
    checks["causal_basis_missing"]["relations"] = audit.basis.report()
    if "vector_text_incomplete" in checks:
        checks["vector_text_incomplete"]["fields"] = dict(audit.lost_fields.most_common())
    checks["node_type_unknown"]["types"] = dict(audit.unknown_types.most_common(_NAMES))
    checks["node_space_differs"]["spaces"] = [
        {"node_type": node_type, "space": space, "expected": audit.types[node_type], "count": count}
        for (node_type, space), count in audit.other_spaces.most_common()]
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
    if "vectors" not in skip_names:
        # 결함인지 가릴 수 없는 빈칸이다. 읽는 사람이 유형으로 가린다.
        out["counts"] |= {"forked_sources_without_vector": audit.expected["forked_sources_without_vector"],
                          "nodes_without_vector": audit.bare_nodes.total()}
        out["nodes_without_vector"] = dict(audit.bare_nodes.most_common(_NAMES))
    if pack is not None:
        # 팩 색인이 없어 그 팩의 행을 찾으려고 전체를 한 번 훑은 표. 판정은 색인이 있을 때와 같다.
        out["full_scans"] = [table.name for table in audit.store.tables if table.index is None]
    else:
        out["packs_with_findings"] = {name: dict(counts) for name, counts in sorted(found.by_pack.items())}
    return out


def audit_store(store: _Store, pack: str | None, *, limit: int = DEFAULT_LIMIT,
                vectors_reason: str | None = None, provenance: bool = False) -> dict[str, Any]:
    """열린 표를 진단한다. ``pack``이 ``None``이면 전체다."""
    if pack == "":  # 빈 값을 가진 행은 팩의 행이 아니다.
        raise AdminError("pack_not_found", "the pack id is empty", RC_UNSUPPORTED)
    audit = _Audit(store, pack, limit)
    registered = store.packs
    audit.nodes()
    audit.edges()
    audit.relations()
    if pack is not None and pack not in registered and not any(audit.rows.values()):
        raise AdminError("pack_not_found", "no registered pack and no stored row has this pack_id", RC_UNSUPPORTED)
    audit.packs(registered)
    skipped = [] if store.vectors is not None else [{"name": "vectors", "reason": vectors_reason or "unavailable"}]
    if store.vectors is not None and not store.vectors.has_text:
        skipped += [{"name": name, "reason": "no_document_column"} for name in _TEXT_CHECKS]
    unowned = None
    if pack is None:
        unowned = audit.rows_without_pack()
    else:
        skipped.append({"name": "rows_without_pack", "reason": "whole_store_only", "command": "--all"})
    if not store.json_values:
        skipped.append({"name": "json_not_standard", "reason": "not_requested", "command": "--json-values"})
    if not provenance:
        skipped.append({"name": "provenance", "reason": "not_requested", "command": "--provenance"})
    out = _report(audit, unowned=unowned, skipped=skipped, status=registered.get(pack) if pack is not None else None)
    if provenance:
        by_owner = audit.provenance()
        kinds = ("evidence_nodes", "sources")
        if pack is not None:
            out["provenance"] = by_owner[pack].report(kinds)
        else:
            owners = {*registered, *chain.from_iterable(audit.rows.values())} - {None}
            out["provenance_by_pack"] = {owner: by_owner[owner].report(kinds) for owner in sorted(owners)}
    return out


# ---------------------------------------------------------------------------
# 파일 열기
# ---------------------------------------------------------------------------


def _vectors(conn: sqlite3.Connection, table: str | None) -> tuple[_Vectors | None, str | None]:
    from opencrab.stores.sqlite_vec_store import SqliteVecStore, vec0_auxiliary

    # SQLite의 표 이름은 대소문자를 가리지 않는다. 벡터 저장소도 그런 설정으로 열린다.
    table = next((name for name in admin.vec_tables(conn) if table is not None and name.lower() == table.lower()),
                 None)
    if table is None:
        return None, "vector_table_not_found"
    layout = SqliteVecStore._ann_layout(types.SimpleNamespace(_table=table), conn)  # type: ignore[arg-type]
    if layout is None:
        return None, "vector_layout_unknown"
    return _Vectors(conn, table, *layout, vec0_auxiliary(conn, table, "document")), None


@contextlib.contextmanager
def _reading(paths: dict[str, Path], *, immutable: bool) -> Iterator[dict[str, sqlite3.Connection]]:
    """파일마다 읽기 전용 연결을 연다. 같은 파일은 연결 하나를 나눠 쓴다.

    파일이 하나면 읽기 트랜잭션 하나에서 읽는다. 파일이 여럿이면 트랜잭션을 열지 않고, 블록이 끝날 때 어느
    파일도 바뀌지 않았는지 본다. 여러 파일에 걸친 쓰기의 앞부분만 읽으면 없는 결함이 나오기 때문이다. WAL이
    아닌 파일(``opencrab.db``)은 읽기 트랜잭션이 다른 연결의 커밋을 막으므로 길게 쥐지 않는다.
    """
    with contextlib.ExitStack() as stack:
        conns: dict[Path, sqlite3.Connection] = {}
        watch: list[sqlite3.Connection] = []
        several = len(set(paths.values())) > 1
        try:
            if several:
                for path in dict.fromkeys(paths.values()):
                    watch.append(admin.connect_read(path, immutable=False))
                    stack.callback(watch[-1].close)
            before = _data_versions(watch)  # 이 읽기부터 가져오기의 독점 잠금을 막는다(#973).
        finally:
            if several:  # 그 앞에 단일 파일이 되었으면, 옛 파일을 읽지 못한 오류보다 이것을 먼저 알린다.
                _refuse_single_root(paths["graph"].parent)
        for path in paths.values():
            if path not in conns:
                conns[path] = conn = admin.connect_read(path, immutable=immutable)
                stack.callback(conn.close)
                if not watch:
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


def _refuse_single_root(root: Path) -> None:
    from opencrab.stores._single_file import reject_single_root

    try:
        reject_single_root(str(root))
    except RuntimeError as exc:
        raise AdminError("store_binding_refused", str(exc)) from exc


def _five_files(settings: Any) -> dict[str, Path]:
    root = Path(settings.local_data_dir)
    _refuse_single_root(root)
    paths = {"graph": root / "graph.db", "docs": root / "doc_store.db", "sql": root / "opencrab.db"}
    if settings.vector_backend_resolved == "sqlite-vec":
        paths["vec"] = root / settings.vector_db_file
    missing = [path.name for path in paths.values() if not path.is_file()]
    if missing:
        raise AdminError("store_not_found", f"missing store files: {', '.join(missing)}")
    return paths


@admin.readable_store()
def audit_packs(settings: Any, pack: str | None, *, file: str | None = None, limit: int = DEFAULT_LIMIT,
                json_values: bool = False, provenance: bool = False) -> dict[str, Any]:
    """설정이 가리키는 저장소, 또는 백업 세트의 ``single.db``(``file``)를 진단한다."""
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        if file is not None:
            source, paths = "file", dict.fromkeys(_ROLES, admin.backup_file(file))
        elif not settings.is_local:
            raise AdminError("unsupported_backend", "packs audit reads local SQLite stores only", RC_UNSUPPORTED)
        elif settings.single_sqlite_file:
            # 공유 수명 잠금을 쥔 채 읽는다. 복원(독점 잠금)과 겹치지 않는다.
            path, _ident = stack.enter_context(admin.bound_store(settings))
            source, paths = "store", dict.fromkeys(_ROLES, path)
        else:
            source, paths = "store", _five_files(settings)
        conns = stack.enter_context(_reading(paths, immutable=file is not None))
        vectors, reason = None, "backend_not_supported"
        names = admin.vec_tables(conns["vec"]) if "vec" in conns else []
        table = settings.vector_collection if "vec" in conns else ""
        if "vec" in conns:
            if file is not None and len(names) == 1:  # 백업의 컬렉션 이름은 지금 설정과 다를 수 있다.
                table = names[0]
            vectors, reason = _vectors(conns["vec"], table)
        store = _Store(conns["graph"], conns["docs"], conns["sql"], vectors, json_values=json_values)
        for name in names:
            if name.lower() == table.lower():
                continue
            quoted = name.replace('"', '""')
            count = conns["vec"].execute(f'SELECT count(*) FROM main."{quoted}_rowids"').fetchone()[0]
            if count:
                store.other_vectors[name] = count
        out = audit_store(store, pack, limit=limit, vectors_reason=reason, provenance=provenance)
    out["source"] = source
    out["snapshot"] = "single" if len(set(paths.values())) == 1 else "per_file"
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return out
