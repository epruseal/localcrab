"""어긋난 노드 행의 수리(#951, #305): 진단(``opencrab.pack.audit``)이 찾은 행을 근거가 있을 때만 고친다.

``opencrab packs repair-rows``의 본체다. 단일 SQLite 배치만 받는다. id 하나의 여러 표를 한 트랜잭션에서
바꿀 수 있는 배치이기 때문이다.

- 있는 그래프 노드와 엣지는 바꾸지 않는다. 노드가 그래프에 있으면 문서와 벡터를 그래프에 맞춘다.
- 그래프에 없는 문서 행은 지우지 않고 그래프에 되살린다. 그 문서 행은 바꾸지 않는다.
- 어긋난 표만 쓴다. 고칠 근거가 없는 id는 이유와 함께 보고한다.

계획(``plan``)은 읽기만 한다. 적용(``apply``)은 다시 만든 계획의 지문이 승인한 지문과 같을 때만 쓴다. id마다
트랜잭션 하나이고, 잠금 안에서 그 id의 행을 다시 읽어 계획과 비교하며, 확정하기 전에 결과를 다시 읽어 확인한다.
벡터 행의 지문을 적은 목록(``read_rebuild_list``)을 주면, 그 벡터가 그대로인 행의 벡터를 원격 임베딩으로 다시
만든다(#967). 다른 어긋남이 없어도 된다.

원장은 없다. 중간에 끝나면 끝난 id는 온전하고 나머지는 그대로다. 되돌리기는 백업 세트의 복원이다.

결과와 로그에는 id, 고정된 이유와 예외의 형 이름만 싣는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opencrab.common.graph_identity import parse_properties_object, without_other_space
from opencrab.common.json_walk import same_json
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.builder import validate_node_input
from opencrab.pack import audit, write_gate
from opencrab.pack.ownership import record_pack_write
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.stores._fts_rowid_guard import size_total
from opencrab.stores._vector_base import InvalidEmbeddingError, sanitize_metadata
from opencrab.stores.embedding_reach import (
    REMOTE_LIMIT,
    Tokenizer,
    TokenizerError,
    fallback_model_path,
    reads_to_the_end,
)
from opencrab.stores.resilient_embedding import _split_windows, remote_only
from opencrab.versions import admin
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError
from opencrab.versions.owned import is_reserved, owned_node_ids, owned_source_ids

logger = logging.getLogger(__name__)

SCHEMA = "localcrab.pack-repair/v1"
# 이 명령이 고치는 검사. 나머지 검사는 건수만 보고한다.
REPAIRABLE = ("graph_missing", "document_missing", "document_type_differs", "document_space_differs",
              "document_owner_differs", "vector_owner_differs", "vector_text_differs", "vector_text_incomplete",
              "vector_missing")
REBUILD = "vector_rebuild"  # 진단의 검사가 아니다. 목록이 시킨 벡터를 다시 만드는 일이다.
_MATCH_TERMS = 50
_EMBED_BATCH = 32  # 임베딩 요청 하나에 싣는 id의 수
_PROBE = "opencrab"  # 임베딩 서버가 답하는지 보는 글


class _SkipError(Exception):
    """이 id를 고치지 않는다. 인자는 고정된 이유다."""


@dataclass
class _Rows:
    """id 하나에 대해 저장소가 가진 것 전부와 소유를 정하는 근거."""

    node_id: str
    graph: tuple[str, str | None, str] | None  # 형, 공간, 속성
    docs: list[tuple[str, str, str, str]]  # 공간, 형, 속성, 시각
    source: tuple[str, str] | None  # 본문, 메타데이터
    vector: tuple[str | None, str | None, str | None, str] | None  # 파티션, 본문, 메타데이터, 임베딩의 지문
    edges: dict[str, int]  # 이 노드에 닿은 엣지 수, 엣지의 소유 팩마다
    version_owned: bool
    index_ok: bool  # BM25 색인이 있는 문서 행 전부와 맞고 없는 문서의 색인이 없다


@dataclass
class _Action:
    rows: _Rows
    owner: str
    basis: str
    classes: list[str]
    writes: list[str]
    space: str | None = None
    node_type: str | None = None
    props: dict[str, Any] = field(default_factory=dict)
    replaces: list[str] = field(default_factory=list)  # 행을 내주는 다른 팩
    vector: tuple[str, dict[str, Any]] | None = None  # 쓸 벡터의 본문과 메타데이터
    lost: int = 0  # 문서에만 있거나 그래프와 값이 달라 문서에서 없어지는 속성의 수
    other_lost: int = 0  # 지울 다른 공간의 문서에 있고, 수리 뒤 남는 문서에는 없거나 값이 다른 속성의 수(#1455)

    def public(self) -> dict[str, Any]:
        out = {"id": self.rows.node_id, "classes": self.classes, "writes": self.writes, "owner": self.owner,
               "basis": self.basis}
        out |= {"replaces_owner": self.replaces} if self.replaces else {}
        out |= {"document_values_replaced": self.lost} if self.lost else {}
        return out | ({"other_space_values_lost": self.other_lost} if self.other_lost else {})


def _object(raw: str | None) -> dict[str, Any]:
    """저장된 JSON 객체. 같은 키가 둘이면 SQLite와 Python이 다른 값을 읽으므로 받지 않는다."""
    try:
        return parse_properties_object(raw or "{}")
    except (ValueError, RecursionError) as exc:
        raise _SkipError("invalid_json") from exc


def _pack(raw: str | None) -> str | None:
    """JSON 문자열의 ``pack_id``."""
    return audit._owner(_object(raw).get("pack_id"))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8", "surrogatepass")).hexdigest()


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


def _index_matches(conn: sqlite3.Connection, space: str, node_id: str, node_type: str, raw: str,
                   updated: Any) -> bool:
    """문서 행 하나의 BM25 매핑, 소유 팩, 용어와 용어 수가 문서와 맞는가.

    용어별 빈도까지는 보지 않는다. 어휘 전체를 읽어야 하므로 ``packs bm25-index verify``가 본다.
    """
    props = _object(raw)
    entry = conn.execute(f"SELECT doc_key, pack_id, dl, updated_at FROM main.{bm25.DOCS} "
                         "WHERE space = ? AND node_id = ?", (space, node_id)).fetchone()
    if entry is None:
        return False
    limit = dict(tuple(row) for row in conn.execute(f"SELECT key, value FROM main.{bm25.META}")).get("max_text_chars")
    terms = bm25.node_terms({"node_id": node_id, "node_type": node_type, "properties": props},
                            bm25._decode_chars(limit))
    size = conn.execute(f"SELECT sz FROM main.{bm25.FTS}_docsize WHERE id = ?", (entry[0],)).fetchone()
    if (entry[1], entry[2], entry[3]) != (_pack(raw) or "", len(terms), str(updated or "")):
        return False
    if size is None or size_total(size[0]) != len(terms):
        return False
    distinct = sorted(set(terms))
    for start in range(0, len(distinct), _MATCH_TERMS):
        query = " AND ".join('"' + term.replace('"', '""') + '"' for term in distinct[start:start + _MATCH_TERMS])
        if conn.execute(f"SELECT 1 FROM main.{bm25.FTS} WHERE {bm25.FTS} MATCH ? AND rowid = ?",
                        (query, entry[0])).fetchone() is None:
            return False
    return True


def _read(conn: sqlite3.Connection, table: str, node_id: str, spaces: list[str]) -> _Rows:
    """id 하나의 행을 모두 읽는다. 계획, 잠금 안의 재검사와 확정 전 확인이 같은 함수를 쓴다."""
    def one(sql: str) -> tuple | None:
        row = conn.execute(sql, (node_id,)).fetchone()
        return None if row is None else tuple(row)

    graph = one("SELECT node_type, space_id, properties FROM main.graph_nodes WHERE node_id = ?")
    # 문서의 키는 (공간, id)다. 공간 목록을 함께 주어야 키 색인을 쓴다.
    in_spaces = "node_id = ? AND space IN (SELECT value FROM json_each(?))"
    keys = (node_id, json.dumps(spaces + ([graph[1]] if graph and graph[1] and graph[1] not in spaces else [])))
    docs = [tuple(row) for row in conn.execute(
        f"SELECT space, node_type, properties, updated_at FROM main.doc_nodes WHERE {in_spaces} ORDER BY space", keys)]
    mapped = {row[0] for row in conn.execute(f"SELECT space FROM main.{bm25.DOCS} WHERE {in_spaces}", keys)}
    pending = conn.execute(f"SELECT 1 FROM main.{bm25.PENDING} WHERE {in_spaces}", keys).fetchone()
    vector = one(f'SELECT pack_id, document, metadata, embedding FROM main."{table}" WHERE node_id = ?')
    edges: Counter[str] = Counter()
    for (raw,) in conn.execute("SELECT properties FROM main.graph_edges WHERE from_id = ? UNION ALL "
                               "SELECT properties FROM main.graph_edges WHERE to_id = ? AND from_id <> to_id",
                               (node_id, node_id)):
        edges[_pack(raw) or ""] += 1
    return _Rows(
        node_id=node_id,
        graph=graph,
        docs=docs,
        source=one("SELECT text, metadata FROM main.doc_sources WHERE source_id = ?"),
        vector=vector and (*vector[:3], hashlib.sha256(vector[3]).hexdigest()),
        edges=dict(edges),
        version_owned=is_reserved(node_id) or bool(owned_node_ids(conn, [node_id]) | owned_source_ids(conn, [node_id])),
        index_ok=pending is None and mapped == {doc[0] for doc in docs} and all(
            _index_matches(conn, space, node_id, kind, raw, at) for space, kind, raw, at in docs),
    )


def _all_spaces(conn: sqlite3.Connection) -> list[str]:
    """문서와 문서의 색인에 있는 공간 이름."""
    spaces: set[str] = set()
    for table in ("doc_nodes", bm25.DOCS, bm25.PENDING):
        spaces.update(json.loads(audit._spaces(conn, table)))
    return sorted(spaces)


def _state(rows: _Rows) -> audit.NodeState:
    """진단의 판정 함수에 줄 상태."""
    owner = _pack(rows.graph[2]) if rows.graph else None
    title_anchor = False
    if rows.graph and rows.graph[0] == "Dataset" and owner and rows.node_id == audit.anchor_node_id(owner):
        title_anchor = not rows.docs and _object(rows.graph[2]).get("created_by") == "title-backfill"
    state = audit.NodeState(
        graph=(owner, rows.graph[0], rows.graph[1]) if rows.graph else None,
        docs=[(_pack(raw), kind, space) for space, kind, raw, _ in rows.docs],
        has_vector=rows.vector is not None, vector=audit._owner(rows.vector[0]) if rows.vector else None,
        vector_meta=_pack(rows.vector[2]) if rows.vector else None,
        has_source=rows.source is not None, source=_pack(rows.source[1]) if rows.source else None,
        title_anchor=title_anchor,
    )
    if rows.vector is not None:
        state.vector_text = rows.vector[1] or ""
        state.vector_text_differs = audit.other_text(
            rows.node_id, state, state.vector_text, rows.source[0] if rows.source else None)
        if rows.graph is not None and audit.owns_node_vector(state):
            state.lost_fields = audit.missing_fields(
                rows.node_id, state.vector_text, _object(rows.graph[2]))
    elif rows.source is not None:
        audit.note_missing_vector(rows.node_id, state, rows.source[0])
    return state


def _pack_states(conn: sqlite3.Connection, user_id: str) -> dict[str, tuple[str, bool]]:
    """팩마다 세대와, 이 사용자가 지금 쓸 수 있는지."""
    pending = {row[0] for row in conn.execute(
        "SELECT pack_id FROM main.pack_delete_operations WHERE state = 'pending'")}
    return {pack: (str(incarnation), owner == user_id and status == "ready" and pack not in pending)
            for pack, owner, status, incarnation in conn.execute(
                "SELECT pack_id, owner_id, status, incarnation FROM main.packs")}


# ---------------------------------------------------------------------------
# 판단
# ---------------------------------------------------------------------------


def _edge_basis(rows: _Rows, owner: str, accepted: bool) -> str:
    """다른 팩의 행이 있는 id를 그래프 소유 팩의 것으로 정하는 근거."""
    if accepted:
        return "accepted"
    if set(rows.edges) == {owner}:
        return "graph_owner_edges"
    raise _SkipError("no_owner_basis")


def _decide(rows: _Rows, packs: dict[str, tuple[str, bool]], principal: Any, accepted: bool,
            listed: str | None = None) -> _Action:
    """id 하나를 어떻게 고칠지 정한다. 근거가 없으면 ``_SkipError``다. ``listed``는 목록에 적힌 벡터의 지문이다."""
    if rows.version_owned:
        raise _SkipError("version_owned")
    if listed is not None and (rows.vector is None or rows.vector[3] != listed):
        # 목록을 만든 뒤에 누가 벡터를 새로 썼다. 다른 어긋남이 있어도 그 벡터를 덮어쓰지 않는다.
        raise _SkipError("vector_changed")
    state = _state(rows)
    if state.has_source and state.source is None:
        raise _SkipError("source_without_pack_id")
    classes = [name for name in REPAIRABLE if name in audit.judge(state)]
    if listed is not None:
        if not (rows.graph or rows.docs or rows.source):
            raise _SkipError("vector_orphan")
        classes.append(REBUILD)
    if not classes:
        raise _SkipError("nothing_to_repair")
    doc_owners = {owner for owner, _, _ in state.docs}
    if None in doc_owners:
        raise _SkipError("row_without_pack")
    if not rows.index_ok:
        raise _SkipError("bm25_stale")

    if state.graph is None and not state.docs:
        # 원문만 있다. 벡터를 원문의 팩과 글로 맞춘다.
        action = _Action(rows, str(state.source), "source", classes, [])
    elif state.graph is None:
        if len(rows.docs) > 1:
            raise _SkipError("ambiguous_document")
        space, kind, raw, _ = rows.docs[0]
        [owner] = doc_owners
        others = {state.source} if state.has_source else set()
        others |= {state.vector, state.vector_meta or state.vector} if state.has_vector else set()
        if others - {owner}:
            raise _SkipError("no_owner_basis")
        action = _Action(rows, str(owner), "document", classes, ["graph"], space, kind, _object(raw))
        try:
            validate_node_input(action.props, space=space, node_type=kind, principal=principal,
                                pack_id=action.owner, origin="server")
        except ValueError as exc:
            raise _SkipError("rejected") from exc
    else:
        graph_owner, kind, space = state.graph
        if graph_owner is None:
            raise _SkipError("row_without_pack")
        if space is None:
            raise _SkipError("graph_without_space")
        if state.has_source and state.source != graph_owner:
            raise _SkipError("source_owner_differs")
        others = doc_owners - {graph_owner}
        if not state.docs and state.has_vector:
            others |= {state.vector} - {graph_owner}
        basis = _edge_basis(rows, graph_owner, accepted) if others else (
            "graph_and_document" if state.docs else "graph")
        props = _object(rows.graph[2])  # type: ignore[index]
        # 그래프 저장소가 더한 키다. 문서에는 없던 값이다.
        for key, value in (("id", rows.node_id), ("space", space)):
            if props.get(key) == value:
                del props[key]
        action = _Action(rows, graph_owner, basis, classes, [], space, kind, props)
        here = [_object(raw) for doc_space, _, raw, _ in rows.docs if doc_space == space]
        elsewhere = [_object(raw) for doc_space, _, raw, _ in rows.docs if doc_space != space]
        final = here[0] if here else props  # 수리 뒤에 남는 문서
        if not state.title_anchor and (graph_owner, kind, space) not in state.docs:
            action.writes.append("document")
            action.lost = sum(1 for doc in here for key, value in doc.items() if not same_json(props.get(key), value))
            final = props
        if elsewhere:
            action.writes.append("other_space_documents")
            # 위의 수와 달리, 값이 null인 속성이 없어지는 것도 센다.
            action.other_lost = sum(1 for doc in elsewhere for key, value in doc.items()
                                    if key not in final or not same_json(final[key], value))
        action.replaces = sorted(str(owner) for owner in others)

    if state.has_vector and state.vector is None:
        raise _SkipError("row_without_pack")
    text, meta = _vector_content(action)
    # 새로 만드는 벡터는 제품의 쓰기와 같이 글이 있을 때만 만든다. 노드만 있는 id의 빈칸은 일부러 비운 것일
    # 수 있으므로 그 노드를 쓸 때만 채운다(#1129).
    if (listed is not None or _vector_differs(action, text, meta)) if state.has_vector else (
            state.vector_missing or (text.strip() and {"graph", "document"} & set(action.writes))):
        action.vector = (text, meta)
        action.writes.append("vector")
    if state.has_vector and state.vector != action.owner:
        action.replaces = sorted({*action.replaces, str(state.vector)})
    if not all(packs.get(pack, ("", False))[1] for pack in (action.owner, *action.replaces)):
        raise _SkipError("pack_not_writable")
    return action


def _vector_differs(action: _Action, text: str, meta: dict[str, Any]) -> bool:
    """있는 벡터를 다시 써야 하는가. 소유 팩, 공간과, 다른 쪽의 글이 남았는지(#1165), 노드의 본문이 빠졌는지(#1268)를
    본다. 문서를 새로 쓸 때는 옛 문서로 만든 본문도 바꾼다."""
    partition, document, raw, _ = action.rows.vector  # type: ignore[misc]
    stored, source = _object(raw), action.rows.source
    if partition != action.owner or audit._owner(stored.get("pack_id")) != action.owner:
        return True
    # 그래프에 되살릴 노드의 벡터도 본다. 진단은 그래프에 없는 노드의 글을 보지 않는다.
    if audit.text_differs(action.rows.node_id, document or "", None if source is None else source[0]):
        return True
    if source is not None:
        return False
    if audit.missing_fields(action.rows.node_id, document or "", action.props):
        return True
    return stored.get("space") != meta["space"] or ("document" in action.writes and document != text)


def _vector_content(action: _Action) -> tuple[str, dict[str, Any]]:
    """그 id의 벡터 본문과 메타데이터. 원문이 있으면 원문이 만든다(#529).

    적재기는 파일의 ``source_id``를 그대로 둔다. 값은 벡터 저장소가 저장하는 꼴로 바꿔 둔다. 확정하기 전에 견준다.
    """
    rows = action.rows
    if rows.source is not None:
        text, raw = rows.source
        try:
            return text, sanitize_metadata({"source_id": rows.node_id} | _object(raw))
        except ValueError as exc:
            raise _SkipError("invalid_json") from exc
    text = _node_text({"node_id": rows.node_id, "node_type": action.node_type, "properties": action.props})
    meta = {"pack_id": action.owner, "source": action.owner, "node_id": rows.node_id, "space": action.space}
    return text, meta


def _fingerprint(action: _Action, packs: dict[str, tuple[str, bool]]) -> str:
    """그 id의 모든 행, 소유 근거, 관련 팩의 상태와 할 일의 지문."""
    concerned = sorted({action.owner, *action.replaces})
    return _digest([vars(action.rows), action.public(), [[pack, packs.get(pack)] for pack in concerned]])


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    actions: list[_Action]
    fingerprints: list[str]
    skipped: list[dict[str, Any]]
    not_repaired: dict[str, int]
    pack: str | None
    accepted: frozenset[str]
    rebuild: dict[str, str] = field(default_factory=dict)  # 목록의 id마다 다시 만들 벡터의 지문

    @property
    def sha256(self) -> str:
        return _digest([self.fingerprints, self.rebuild] if self.rebuild else self.fingerprints)

    def public(self) -> dict[str, Any]:
        scope: dict[str, Any] = {"pack_id": self.pack} if self.pack else {"all": True}
        scope |= {"rebuild_vectors": len(self.rebuild)} if self.rebuild else {}
        return {"schema": SCHEMA, "mode": "plan", "scope": scope,
                "plan_sha256": self.sha256, "repairs": [action.public() for action in self.actions],
                "skipped": self.skipped, "not_repaired": self.not_repaired}


def _evidence(rows: _Rows) -> dict[str, Any]:
    """소유를 정하지 못한 id를 운영자가 판단할 자료. 팩 id와 건수만 싣는다."""
    state = _state(rows)
    return {"graph": state.graph[0] if state.graph else None, "documents": [owner for owner, _, _ in state.docs],
            "source": state.source, "vector": state.vector, "edges": dict(sorted(rows.edges.items()))}


def read_rebuild_list(path: str) -> dict[str, str]:
    """벡터를 다시 만들 행의 목록(JSON Lines)을 id마다의 벡터 지문으로 읽는다(#967).

    줄마다 ``id``와 ``vector_sha``만 본다. ``scripts/find_truncated_vectors.py``의 ``rows.jsonl``이 이 꼴이다. 한 줄이라도
    틀리면 전부 거부한다. 줄의 내용은 싣지 않는다.
    """
    def refuse(reason: str) -> AdminError:
        return AdminError("invalid_rebuild_list", reason)

    def one_value(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        row = dict(pairs)
        if len(row) != len(pairs):
            raise ValueError("a key is there twice")
        return row

    def not_json(_name: str) -> None:
        raise ValueError("NaN and Infinity are not JSON")

    listed: dict[str, str] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise refuse(f"the list cannot be read: {type(exc).__name__}") from None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=one_value, parse_constant=not_json)
            node_id, sha = row["id"], row["vector_sha"]
            node_id.encode()  # 짝이 없는 서로게이트는 저장소에 물을 수 없다.
        except (ValueError, RecursionError, LookupError, TypeError, AttributeError):
            node_id = sha = None
        if not (node_id and isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)):
            raise refuse(f"line {number} is not a JSON object with id and vector_sha")
        if listed.setdefault(node_id, sha) != sha:
            raise refuse(f"line {number} gives another vector_sha for an id that is already in the list")
    if not listed:
        raise refuse("the list has no row")
    return listed


@admin.readable_store()
def plan(settings: Any, principal: Any, pack: str | None, *, accept: frozenset[str] = frozenset(),
         rebuild: Mapping[str, str] | None = None, strict: bool = True) -> Plan:
    """고칠 행의 계획을 만든다. 읽기만 한다. ``rebuild``는 ``read_rebuild_list``의 목록이다.

    ``strict``가 거짓이면 소유가 다투지 않는 ``accept``를 거부하지 않는다. 적용 뒤의 확인이 쓴다.
    """
    rebuild = dict(rebuild or {})
    # 단일 SQLite 배치가 아니면 bound_store가 unsupported_backend로 거부한다.
    table = settings.vector_collection
    with admin.bound_store(settings) as (path, _ident), contextlib.closing(
            admin.connect_read(path, immutable=False)) as conn:
        conn.execute("BEGIN")
        vectors, reason = audit._vectors(conn, table)
        if vectors is None:
            raise AdminError(str(reason), "the vector table of the settings is required", RC_UNSUPPORTED)
        if not bm25.is_ready(conn):
            raise AdminError("bm25_not_ready", "run opencrab packs bm25-index rebuild first")
        report = audit.audit_store(audit._Store(conn, conn, conn, vectors), pack, limit=sys.maxsize)
        found = {name: check for name, check in report["checks"].items() if check["count"]}
        broken = {name: set(found[name]["samples"]) for name in REPAIRABLE if name in found}
        packs = _pack_states(conn, principal.user_id)
        spaces = _all_spaces(conn)
        actions, skipped = [], []
        for node_id in sorted(set(rebuild).union(*broken.values())):
            rows = None
            try:
                rows = _read(conn, table, node_id, spaces)
                actions.append(_decide(rows, packs, principal, node_id in accept, rebuild.get(node_id)))
            except _SkipError as exc:
                entry = {"id": node_id, "reason": str(exc),
                         "classes": [name for name, ids in broken.items() if node_id in ids]
                         + [REBUILD] * (node_id in rebuild)}
                if rows is not None and str(exc) == "no_owner_basis":
                    entry["evidence"] = _evidence(rows)
                skipped.append(entry)
    used = {action.rows.node_id for action in actions if action.basis == "accepted"}
    unknown = accept - used - {entry["id"] for entry in skipped}  # 다른 이유로 건너뛴 id는 그 이유를 알린다.
    if unknown and strict:
        raise AdminError("accept_not_applicable", f"--accept-graph-owner ids without an owner conflict: {sorted(unknown)}")
    return Plan(actions, [_fingerprint(action, packs) for action in actions], skipped,
                {name: check["count"] for name, check in found.items() if name not in REPAIRABLE}, pack, accept, rebuild)


# ---------------------------------------------------------------------------
# 적용
# ---------------------------------------------------------------------------


class _RowFailedError(Exception):
    """한 id의 쓰기를 되돌린다. 인자는 고정된 이유다."""


def _write(action: _Action, stores: Any, vectors: list[list[float]] | None) -> None:
    """어긋난 표만 그 저장소의 쓰기 함수로 쓴다. 호출자가 공유 쓰기 단위를 연다."""
    uow, node_id, rows = stores.sql.shared_file._uow, action.rows.node_id, action.rows
    for space, _, raw, _ in rows.docs:
        # 다른 팩의 문서와 다른 공간의 남은 문서. 그 행의 팩 이름으로 지운다.
        doc_owner = _pack(raw)
        if (space != action.space and "other_space_documents" in action.writes) or (
                doc_owner != action.owner and "document" in action.writes):
            uow.requested_pack = doc_owner
            if not stores.doc.delete_node_doc(space, node_id):
                raise _RowFailedError("document_delete_failed")
    if "vector" in action.writes and rows.vector is not None:
        uow.requested_pack = audit._owner(rows.vector[0])
        stores.vector.delete([node_id])
    uow.requested_pack = action.owner
    if "graph" in action.writes:
        # 문서에서 되살리는 노드다. 문서와 벡터의 글은 그대로 두고 그래프에만 다른 `space`를 넣지 않는다(#1169).
        stores.graph.upsert_node(action.node_type, node_id, without_other_space(action.props, action.space), action.space)
    if "document" in action.writes:
        stores.doc.upsert_node_doc(action.space, action.node_type, node_id, action.props)
    if action.vector is not None:
        text, meta = action.vector
        stores.vector.upsert_precomputed([text], [dict(meta)], [node_id], vectors)


def _confirm(action: _Action, after: _Rows) -> None:
    """확정하기 전에 저장된 결과를 확인한다. 진단은 노드의 없어진 벡터와 색인을 판정하지 않으므로 따로 본다."""
    before = action.rows
    if set(audit.judge(_state(after))) & set(REPAIRABLE):
        raise _RowFailedError("still_inconsistent")
    if before.graph is not None and after.graph != before.graph:
        raise _RowFailedError("graph_changed")
    if before.graph is None and after.docs != before.docs:
        raise _RowFailedError("document_changed")
    if (after.source, after.edges) != (before.source, before.edges):
        raise _RowFailedError("other_rows_changed")
    if not after.index_ok:
        raise _RowFailedError("bm25_not_consistent")
    if action.vector is None:
        if after.vector != before.vector:
            raise _RowFailedError("vector_changed")
    elif after.vector is None or after.vector[:2] != (action.owner, action.vector[0]) or (
            not _object(after.vector[2]).items() >= action.vector[1].items()):
        raise _RowFailedError("vector_not_written")


def _ask(store: Any, texts: list[str]) -> list[list[float]]:
    """임베딩 요청 하나. 앞 요청의 실패로 건너뛰는 중인 서버에도 다시 묻는다. 글 하나의 실패가 뒤의 글을 막지 않게 한다."""
    if (retry_now := getattr(store._ef, "retry_now", None)) is not None:
        retry_now()
    return list(store.prepare_upsert_vectors(texts))


def _require_whole_readers(settings: Any, store: Any, approved: Plan) -> None:
    """목록을 준 실행의 벡터를 만들 원격이 모두 긴 글을 끝까지 읽는지 본다(#967). 아니면 잘린 벡터를 잘린 벡터로 바꾼다.

    목록에 없는 행의 벡터도 이 실행이 만들면 함께 본다. 토큰이 가장 많은 창으로 본다. 답하지 않는 원격도 받지 않는다.
    실행하는 동안 살아나 확인하지 않은 벡터를 만들 수 있다.
    """
    def refuse(reason: str) -> AdminError:
        return AdminError("remote_not_verified", f"no row was changed: {reason}")

    windows = [(action.rows.node_id, window) for action in approved.actions if action.vector
               for window in _split_windows(action.vector[0])]
    if not (approved.rebuild and windows):
        return
    remotes = getattr(store._ef, "remotes", [store._ef])
    if not remotes:
        raise refuse("OPENAI_API_BASE names no embedding server, and the local model cannot make these vectors")
    try:
        tokenizer = Tokenizer(fallback_model_path(settings))
        size, node_id, window = max((tokenizer.count(window), node_id, window) for node_id, window in windows)
    except (TokenizerError, ValueError) as exc:
        # 두 예외 모두 고정된 문장이다. 라이브러리의 문장은 글이나 경로를 담는다.
        raise refuse(f"the tokens of the texts cannot be counted: {exc}") from None
    if size > REMOTE_LIMIT:
        raise refuse(f"a part of the text of {node_id} has more than {REMOTE_LIMIT} tokens, and no server reads it to its end")
    for index, remote in enumerate(remotes):
        try:
            whole = reads_to_the_end(remote, tokenizer, window)
        except Exception as exc:
            raise refuse(f"embedding server {index} did not answer: {type(exc).__name__}") from None
        if not whole:
            raise refuse(f"embedding server {index} does not read the text of {node_id} to its end")


def _answers(store: Any) -> bool:
    try:
        _ask(store, [_PROBE])
    except Exception:  # noqa: BLE001 -- 까닭은 임베딩 체인이 기록한다.
        return False
    return True


def _embed(store: Any, texts: list[str]) -> tuple[list[list[float] | Exception], bool]:
    """앞에서부터 글마다 벡터나 예외, 그리고 서버가 답하는지. 답하지 않으면 거기서 멈춘다.

    쓸 수 없는 벡터가 섞인 답이면 그 글만 예외이고 다시 묻지 않는다(#1465). 요청이 실패하면 짧은 글 하나로 서버가
    답하는지 본다. 답하면 묶음을 한 건씩 다시 한다. 임베딩할 수 없는 글 하나가 묶음을 막지 않고, 멈춘 서버에 행마다
    시간 초과를 기다리지도 않는다.
    """
    try:
        return [*_ask(store, texts)], True
    except InvalidEmbeddingError as exc:  # 서버는 답했다.
        return [InvalidEmbeddingError([None]) if vector is None else vector for vector in exc.partial], True
    except Exception:  # noqa: BLE001 -- 실패한 까닭은 아래에서 글마다 가린다.
        if not _answers(store):
            return [], False
    made: list[list[float] | Exception] = []
    for text in texts:
        try:
            made += _ask(store, [text])
        except InvalidEmbeddingError as exc:
            made.append(exc)
        except Exception as exc:  # noqa: BLE001 -- 이 글의 행만 실패로 적는다.
            if not _answers(store):
                return made, False
            made.append(exc)
    return made, True


def _apply_one(action: _Action, fingerprint: str, stores: Any, principal: Any, table: str, accepted: bool,
               listed: str | None, vectors: list[list[float]] | None) -> bool:
    """id 하나를 고친다. 벡터를 다시 만들었는데 앞의 것과 바이트까지 같으면 참이다."""
    from opencrab.stores.sql_store import shared_write_unit

    shared = stores.sql.shared_file
    with shared_write_unit(stores.sql, safe_log=True) as conn:
        shared.require_write_layout(node_indexes=True, docs=stores.doc, graph=stores.graph, vec=stores.vector)
        packs = _pack_states(conn, principal.user_id)
        spaces = _all_spaces(conn)
        try:
            now = _decide(_read(conn, table, action.rows.node_id, spaces), packs, principal, accepted, listed)
        except _SkipError as exc:
            raise _RowFailedError("changed") from exc
        if _fingerprint(now, packs) != fingerprint:
            raise _RowFailedError("changed")
        concerned = {action.owner, *action.replaces}
        for pack in sorted(concerned):
            write_gate.authorize(stores.sql, principal, pack)
        shared.validate_pack_writes({pack: packs[pack][0] for pack in concerned})
        _write(action, stores, vectors)
        after = _read(conn, table, action.rows.node_id, spaces)
        _confirm(action, after)
        # 수리는 있던 내용을 맞출 뿐 새로 넣지 않는다(#504).
        for pack in sorted(concerned):
            record_pack_write(stores.sql, pack, ingested=False)
    return listed is not None and after.vector is not None and after.vector[3] == listed


def _event(run_id: str, phase: str, started: float, out: dict[str, Any]) -> None:
    """실행의 단계 하나. 식별자, 단계, 단조 경과 시간과 집계만 적는다. 기록 실패는 작업을 바꾸지 않는다."""
    with contextlib.suppress(Exception):
        logger.info(json.dumps({"schema": 1, "event": "pack_repair", "run_id": run_id, "phase": phase,
                                "elapsed": round(time.monotonic() - started, 3), "planned": len(out["repairs"]),
                                "repaired": len(out["repaired"]), "failed": len(out["failed"])}))


def apply(settings: Any, principal: Any, stores: Any, approved: Plan, *, plan_sha256: str,
          backup_to: str, pause: float = 0) -> dict[str, Any]:
    """승인한 계획을 적용한다. ``approved``는 방금 다시 만든 계획이다. ``pause``는 임베딩 묶음 사이에 쉴 초다."""
    if approved.sha256 != plan_sha256:
        raise AdminError("plan_changed", "the plan is not the approved one; review a new plan")
    started = time.monotonic()
    run_id = uuid.uuid4().hex
    out: dict[str, Any] = approved.public() | {"mode": "apply", "run_id": run_id, "backup": None, "repaired": [],
                                               "failed": [], "remaining": []}
    if approved.rebuild:
        out["same_vectors"] = []
    _event(run_id, "start", started, out)
    try:
        _require_whole_readers(settings, stores.vector, approved)
        if approved.actions:  # 고칠 것이 없으면 백업도 만들지 않는다. 실행 기록은 남긴다.
            out["backup"] = _backup(settings, backup_to)
            # 폴백의 벡터로 바꾸면 다시 고쳐야 한다(#967).
            with remote_only() if approved.rebuild else contextlib.nullcontext():
                _apply_all(settings, principal, stores, approved, out, pause,
                           lambda: _event(run_id, "batch", started, out))
            out["remaining"] = _remaining(settings, principal, approved, set(out["repaired"]))
    except BaseException as exc:
        _event(run_id, "failed" if isinstance(exc, Exception) else "cancelled", started, out)
        raise
    _event(run_id, "completed", started, out)
    return out | {"ok": not out["failed"] and out["remaining"] == []}


def _remaining(settings: Any, principal: Any, approved: Plan, done: set[str]) -> list[str] | None:
    """적용 뒤 같은 범위, 목록과 소유 승인에서 끝난 id를 빼고 다시 계획해 남은 id를 돌려준다. 계획하지 못하면 ``None``이고 성공이 아니다."""
    try:
        left = plan(settings, principal, approved.pack, accept=approved.accepted - done, strict=False,
                    rebuild={node_id: sha for node_id, sha in approved.rebuild.items() if node_id not in done})
        return [action.rows.node_id for action in left.actions]
    except AdminError:  # 이미 쓴 결과와 백업 위치를 잃지 않게 거부로 끝내지 않는다.
        return None


def _backup(settings: Any, backup_to: str) -> str:
    """백업 세트를 만들고 그 폴더를 돌려준다. 실패의 문장에는 경로가 있으므로 형 이름만 싣는다."""
    from opencrab.stores.backup import backup_single_root

    try:
        outcome = backup_single_root(Path(settings.single_sqlite_file).parent, backup_to, settings=settings)
    except Exception as exc:
        raise AdminError("backup_failed", f"no row was changed: {type(exc).__name__}") from exc
    return str(outcome.set_dir)


def _apply_all(settings: Any, principal: Any, stores: Any, approved: Plan, out: dict[str, Any], pause: float,
               batch_done: Callable[[], None]) -> None:
    pairs = list(zip(approved.actions, approved.fingerprints, strict=True))
    asked, down = False, False
    for start in range(0, len(pairs), _EMBED_BATCH):
        batch = pairs[start:start + _EMBED_BATCH]
        texts = {action.rows.node_id: action.vector[0] for action, _ in batch if action.vector is not None}
        made: dict[str, list[float] | Exception] = {}
        if texts and not down:
            if asked and pause:
                time.sleep(pause)
            asked = True
            # 임베딩은 오래 걸릴 수 있으므로 잠금 밖에서 만든다.
            vectors, answers = _embed(stores.vector, list(texts.values()))
            down = not answers
            made = dict(zip(texts, vectors, strict=False))
        for action, fingerprint in batch:
            node_id = action.rows.node_id
            try:
                if action.vector is not None and node_id not in made:
                    raise _RowFailedError("embedding_unavailable")
                vector = made.get(node_id)
                if isinstance(vector, InvalidEmbeddingError):
                    raise _RowFailedError("unusable_vector")
                if isinstance(vector, Exception):
                    raise vector
                same = _apply_one(action, fingerprint, stores, principal, settings.vector_collection,
                           node_id in approved.accepted, approved.rebuild.get(node_id), None if vector is None else [vector])
            except _RowFailedError as exc:
                out["failed"].append({"id": node_id, "reason": str(exc)})
            except Exception as exc:  # noqa: BLE001 -- 한 id의 실패가 다른 id를 막지 않는다. 문장은 싣지 않는다.
                out["failed"].append({"id": node_id, "reason": f"error: {type(exc).__name__}"})
            else:
                out["repaired"].append(node_id)
                if same:
                    out["same_vectors"].append(node_id)
        batch_done()
