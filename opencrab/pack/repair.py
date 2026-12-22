"""어긋난 노드 행의 수리(#951, #305): 진단(``opencrab.pack.audit``)이 찾은 행을 근거가 있을 때만 고친다.

``opencrab packs repair-rows``의 본체다. 단일 SQLite 배치만 받는다. id 하나의 여러 표를 한 트랜잭션에서
바꿀 수 있는 배치이기 때문이다.

- 있는 그래프 노드와 엣지는 바꾸지 않는다. 노드가 그래프에 있으면 문서, 등록부, 벡터를 그래프에 맞춘다.
- 그래프에 없는 문서 행은 지우지 않고 그래프에 되살린다. 그 문서 행은 바꾸지 않는다.
- 어긋난 표만 쓴다. 고칠 근거가 없는 id는 이유와 함께 보고한다.

계획(``plan``)은 읽기만 한다. 적용(``apply``)은 다시 만든 계획의 지문이 승인한 지문과 같을 때만 쓴다. id마다
트랜잭션 하나이고, 잠금 안에서 그 id의 행을 다시 읽어 계획과 비교하며, 확정하기 전에 결과를 다시 읽어 확인한다.
원장은 없다. 중간에 끝나면 끝난 id는 온전하고 나머지는 그대로다. 되돌리기는 백업 세트의 복원이다.

결과와 로그에는 id, 고정된 이유와 예외의 형 이름만 싣는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.builder import validate_node_input
from opencrab.pack import audit, write_gate
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.versions import admin
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError
from opencrab.versions.owned import is_reserved, owned_node_ids, owned_source_ids

logger = logging.getLogger(__name__)

SCHEMA = "localcrab.pack-repair/v1"
# 이 명령이 고치는 검사. 나머지 검사는 건수만 보고한다.
REPAIRABLE = ("graph_missing", "document_missing", "document_type_differs", "document_space_differs",
              "document_owner_differs", "vector_owner_differs", "registry_missing", "registry_type_differs")
_MATCH_TERMS = 50


class _SkipError(Exception):
    """이 id를 고치지 않는다. 인자는 고정된 이유다."""


@dataclass
class _Rows:
    """id 하나에 대해 저장소가 가진 것 전부와 소유를 정하는 근거."""

    node_id: str
    graph: tuple[str, str | None, str] | None  # 형, 공간, 속성
    docs: list[tuple[str, str, str, str]]  # 공간, 형, 속성, 시각
    registry: list[tuple[str, str]]  # 공간, 형
    source: tuple[str, str] | None  # 본문, 메타데이터
    vector: tuple[str | None, str | None, str | None] | None  # 파티션, 본문, 메타데이터
    edges: dict[str, int]  # 이 노드에 닿은 엣지 수, 엣지의 소유 팩마다
    version_owned: bool
    index_ok: bool  # 모든 문서 행의 BM25 색인이 문서와 맞다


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

    def public(self) -> dict[str, Any]:
        out = {"id": self.rows.node_id, "classes": self.classes, "writes": self.writes, "owner": self.owner,
               "basis": self.basis}
        return out | ({"replaces_owner": self.replaces} if self.replaces else {})


def _pack(raw: str | None) -> str | None:
    """JSON 문자열의 ``pack_id``."""
    try:
        value = json.loads(raw or "{}")
    except ValueError as exc:
        raise _SkipError("invalid_json") from exc
    if not isinstance(value, dict):
        raise _SkipError("invalid_json")
    return audit._owner(value.get("pack_id"))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8", "surrogatepass")).hexdigest()


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


def _index_matches(conn: sqlite3.Connection, space: str, node_id: str, node_type: str, raw: str,
                   updated: Any) -> bool:
    """문서 행 하나의 BM25 매핑, 소유 팩, 길이와 용어가 문서와 맞고 대기 키가 없는가."""
    if conn.execute(f"SELECT 1 FROM main.{bm25.PENDING} WHERE space = ? AND node_id = ?", (space, node_id)).fetchone():
        return False
    entry = conn.execute(f"SELECT doc_key, pack_id, dl, updated_at FROM main.{bm25.DOCS} "
                         "WHERE space = ? AND node_id = ?", (space, node_id)).fetchone()
    if entry is None:
        return False
    limit = dict(tuple(row) for row in conn.execute(f"SELECT key, value FROM main.{bm25.META}")).get("max_text_chars")
    terms = bm25.node_terms({"node_id": node_id, "node_type": node_type, "properties": json.loads(raw)},
                            bm25._decode_chars(limit))
    if (entry[1], entry[2], entry[3]) != (_pack(raw) or "", len(terms), str(updated or "")):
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
    # 문서와 등록부의 키는 (공간, id)다. 공간 목록을 함께 주어야 키 색인을 쓴다.
    in_spaces = "node_id = ? AND space IN (SELECT value FROM json_each(?))"
    keys = (node_id, json.dumps(spaces + ([graph[1]] if graph and graph[1] and graph[1] not in spaces else [])))
    docs = [tuple(row) for row in conn.execute(
        f"SELECT space, node_type, properties, updated_at FROM main.doc_nodes WHERE {in_spaces} ORDER BY space", keys)]
    registry = [tuple(row) for row in conn.execute(
        f"SELECT space, node_type FROM main.ontology_nodes WHERE {in_spaces} ORDER BY space", keys)]
    edges: Counter[str] = Counter()
    for (raw,) in conn.execute("SELECT properties FROM main.graph_edges WHERE from_id = ? UNION ALL "
                               "SELECT properties FROM main.graph_edges WHERE to_id = ? AND from_id <> to_id",
                               (node_id, node_id)):
        edges[_pack(raw) or ""] += 1
    return _Rows(
        node_id=node_id,
        graph=graph,
        docs=docs,
        registry=registry,
        source=one("SELECT text, metadata FROM main.doc_sources WHERE source_id = ?"),
        vector=one(f'SELECT pack_id, document, metadata FROM main."{table}" WHERE node_id = ?'),
        edges=dict(edges),
        version_owned=is_reserved(node_id) or bool(owned_node_ids(conn, [node_id]) | owned_source_ids(conn, [node_id])),
        index_ok=all(_index_matches(conn, space, node_id, kind, raw, at) for space, kind, raw, at in docs),
    )


def _all_spaces(conn: sqlite3.Connection) -> list[str]:
    """문서와 등록부에 있는 공간 이름."""
    spaces: set[str] = set()
    for table in ("doc_nodes", "ontology_nodes"):
        spaces.update(json.loads(audit._spaces(conn, table)))
    return sorted(spaces)


def _state(rows: _Rows) -> audit.NodeState:
    """진단의 판정 함수에 줄 상태."""
    owner = _pack(rows.graph[2]) if rows.graph else None
    title_anchor = False
    if rows.graph and rows.graph[0] == "Dataset" and owner and rows.node_id == audit.anchor_node_id(owner):
        title_anchor = not rows.docs and json.loads(rows.graph[2]).get("created_by") == "title-backfill"
    return audit.NodeState(
        graph=(owner, rows.graph[0], rows.graph[1]) if rows.graph else None,
        docs=[(_pack(raw), kind, space) for space, kind, raw, _ in rows.docs],
        registry=[(kind, space) for space, kind in rows.registry],
        has_vector=rows.vector is not None, vector=audit._owner(rows.vector[0]) if rows.vector else None,
        has_source=rows.source is not None, source=_pack(rows.source[1]) if rows.source else None,
        title_anchor=title_anchor,
    )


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


def _decide(rows: _Rows, packs: dict[str, tuple[str, bool]], principal: Any, accepted: bool) -> _Action:
    """id 하나를 어떻게 고칠지 정한다. 근거가 없으면 ``_SkipError``다."""
    if rows.version_owned:
        raise _SkipError("version_owned")
    state = _state(rows)
    classes = [name for name in REPAIRABLE if name in audit.judge(state)]
    if not classes:
        raise _SkipError("nothing_to_repair")
    if state.has_source and state.source is None:
        raise _SkipError("source_without_pack_id")
    doc_owners = {owner for owner, _, _ in state.docs}
    if None in doc_owners:
        raise _SkipError("row_without_pack")
    if not rows.index_ok:
        raise _SkipError("bm25_stale")

    if state.graph is None and not state.docs:
        # 원문만 있다. 벡터를 원문의 팩으로 바꾼다.
        action = _Action(rows, str(state.source), "source", classes, [])
    elif state.graph is None:
        if len(rows.docs) > 1:
            raise _SkipError("ambiguous_document")
        space, kind, raw, _ = rows.docs[0]
        [owner] = doc_owners
        others = {state.source} if state.has_source else set()
        others |= {state.vector} if state.has_vector else set()
        if others - {owner}:
            raise _SkipError("no_owner_basis")
        action = _Action(rows, str(owner), "document", classes, ["graph"], space, kind, json.loads(raw))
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
        props = json.loads(rows.graph[2])  # type: ignore[index]
        # 그래프 저장소가 더한 키다. 문서에는 없던 값이다.
        for key, value in (("id", rows.node_id), ("space", space)):
            if props.get(key) == value:
                del props[key]
        action = _Action(rows, graph_owner, basis, classes, [], space, kind, props)
        if not state.title_anchor and (graph_owner, kind, space) not in state.docs:
            action.writes.append("document")
        if any(doc_space != space for _, _, doc_space in state.docs):
            action.writes.append("other_space_documents")
        action.replaces = sorted(str(owner) for owner in others)

    if action.space is not None and not state.title_anchor and (action.node_type, action.space) not in state.registry:
        action.writes.append("registry")
    wrong_vector = state.has_vector and state.vector != action.owner
    if wrong_vector or (not state.has_vector and {"graph", "document"} & set(action.writes)):
        action.vector = _vector_content(action)
        if wrong_vector or action.vector is not None:
            action.writes.append("vector")
    if wrong_vector and state.vector is not None:
        action.replaces = sorted({*action.replaces, state.vector})
    if wrong_vector and state.vector is None:
        raise _SkipError("row_without_pack")
    if not all(packs.get(pack, ("", False))[1] for pack in (action.owner, *action.replaces)):
        raise _SkipError("pack_not_writable")
    return action


def _vector_content(action: _Action) -> tuple[str, dict[str, Any]] | None:
    """그 id의 벡터 본문과 메타데이터. 원문이 있으면 원문이 만든다(#529). 글이 없으면 ``None``이다."""
    rows = action.rows
    if rows.source is not None:
        text, raw = rows.source
        return (text, json.loads(raw) | {"source_id": rows.node_id}) if text.strip() else None
    text = _node_text({"node_id": rows.node_id, "node_type": action.node_type, "properties": action.props})
    meta = {"pack_id": action.owner, "source": action.owner, "node_id": rows.node_id, "space": action.space}
    return (text, meta) if text.strip() else None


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

    @property
    def sha256(self) -> str:
        return _digest(self.fingerprints)

    def public(self) -> dict[str, Any]:
        return {"schema": SCHEMA, "mode": "plan", "scope": {"pack_id": self.pack} if self.pack else {"all": True},
                "plan_sha256": self.sha256, "repairs": [action.public() for action in self.actions],
                "skipped": self.skipped, "not_repaired": self.not_repaired}


def _evidence(rows: _Rows) -> dict[str, Any]:
    """소유를 정하지 못한 id를 운영자가 판단할 자료. 팩 id와 건수만 싣는다."""
    state = _state(rows)
    return {"graph": state.graph[0] if state.graph else None, "documents": [owner for owner, _, _ in state.docs],
            "source": state.source, "vector": state.vector, "edges": dict(sorted(rows.edges.items()))}


def plan(settings: Any, principal: Any, pack: str | None, *, accept: frozenset[str] = frozenset()) -> Plan:
    """고칠 행의 계획을 만든다. 읽기만 한다."""
    if getattr(settings, "storage_mode", None) != "local" or not getattr(settings, "single_sqlite_file", ""):
        raise AdminError("unsupported_backend", "packs repair-rows supports the single SQLite file only",
                         RC_UNSUPPORTED)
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
        ids = dict.fromkeys(node_id for name in REPAIRABLE for node_id in found.get(name, {"samples": []})["samples"])
        packs = _pack_states(conn, principal.user_id)
        spaces = _all_spaces(conn)
        actions, skipped = [], []
        for node_id in sorted(ids):
            rows = None
            try:
                rows = _read(conn, table, node_id, spaces)
                actions.append(_decide(rows, packs, principal, node_id in accept))
            except _SkipError as exc:
                entry = {"id": node_id, "reason": str(exc),
                         "classes": [name for name in REPAIRABLE if node_id in found.get(name, {"samples": []})["samples"]]}
                if rows is not None and str(exc) == "no_owner_basis":
                    entry["evidence"] = _evidence(rows)
                skipped.append(entry)
    unknown = accept - {action.rows.node_id for action in actions if action.basis == "accepted"}
    if unknown:
        raise AdminError("accept_not_applicable", f"--accept-graph-owner ids without an owner conflict: {sorted(unknown)}")
    return Plan(actions, [_fingerprint(action, packs) for action in actions], skipped,
                {name: check["count"] for name, check in found.items() if name not in REPAIRABLE}, pack, accept)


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
        stores.graph.upsert_node(action.node_type, node_id, action.props, action.space)
    if "document" in action.writes:
        stores.doc.upsert_node_doc(action.space, action.node_type, node_id, action.props)
    if "registry" in action.writes:
        stores.sql.register_node(action.space, action.node_type, node_id)
    if "vector" in action.writes and action.vector is not None:
        text, meta = action.vector
        stores.vector.upsert_precomputed([text], [dict(meta)], [node_id], vectors)


def _confirm(action: _Action, after: _Rows) -> None:
    """확정하기 전에 저장된 결과를 확인한다. 진단은 없어진 벡터와 색인을 보지 않으므로 따로 본다."""
    before = action.rows
    if set(audit.judge(_state(after))) & set(REPAIRABLE):
        raise _RowFailedError("still_inconsistent")
    if not after.index_ok:
        raise _RowFailedError("bm25_not_consistent")
    if before.graph is not None and after.graph != before.graph:
        raise _RowFailedError("graph_changed")
    if before.graph is None and after.docs != before.docs:
        raise _RowFailedError("document_changed")
    if (after.source, after.edges) != (before.source, before.edges):
        raise _RowFailedError("other_rows_changed")
    if "vector" not in action.writes:
        if after.vector != before.vector:
            raise _RowFailedError("vector_changed")
    elif action.vector is None:
        if after.vector is not None:
            raise _RowFailedError("vector_not_written")
    elif after.vector is None or (after.vector[0], after.vector[1], _pack(after.vector[2])) != (
            action.owner, action.vector[0], action.owner):
        raise _RowFailedError("vector_not_written")


def _apply_one(action: _Action, fingerprint: str, stores: Any, principal: Any, table: str, accepted: bool) -> None:
    from opencrab.stores.sql_store import shared_write_unit

    # 임베딩은 오래 걸릴 수 있으므로 잠금 밖에서 만든다.
    vectors = stores.vector.prepare_upsert_vectors([action.vector[0]]) if action.vector is not None else None
    shared = stores.sql.shared_file
    with shared_write_unit(stores.sql, safe_log=True) as conn:
        shared.require_write_layout(node_indexes=True, docs=stores.doc, graph=stores.graph, vec=stores.vector)
        packs = _pack_states(conn, principal.user_id)
        spaces = _all_spaces(conn)
        try:
            now = _decide(_read(conn, table, action.rows.node_id, spaces), packs, principal, accepted)
        except _SkipError as exc:
            raise _RowFailedError("changed") from exc
        if _fingerprint(now, packs) != fingerprint:
            raise _RowFailedError("changed")
        concerned = {action.owner, *action.replaces}
        for pack in sorted(concerned):
            write_gate.authorize(stores.sql, principal, pack)
        shared.validate_pack_writes({pack: packs[pack][0] for pack in concerned})
        _write(action, stores, vectors)
        _confirm(action, _read(conn, table, action.rows.node_id, spaces))


def _event(phase: str, started: float, **counts: Any) -> None:
    logger.info(json.dumps({"schema": 1, "event": "pack_repair", "phase": phase,
                            "elapsed": round(time.monotonic() - started, 3), **counts}))


def apply(settings: Any, principal: Any, stores: Any, approved: Plan, *, plan_sha256: str,
          backup_to: str) -> dict[str, Any]:
    """승인한 계획을 적용한다. ``approved``는 방금 다시 만든 계획이다."""
    from opencrab.stores.backup import backup_single_root

    if approved.sha256 != plan_sha256:
        raise AdminError("plan_changed", "the plan is not the approved one; review a new plan")
    started = time.monotonic()
    out = approved.public() | {"mode": "apply", "backup": None, "repaired": [], "failed": []}
    if not approved.actions:
        return out | {"ok": True}
    outcome = backup_single_root(Path(settings.single_sqlite_file).parent, backup_to, settings=settings)
    if outcome.counts().get("error", 0):
        raise AdminError("backup_failed", "no row was changed")
    out["backup"] = str(outcome.set_dir)
    _event("start", started, repairs=len(approved.actions))
    for action, fingerprint in zip(approved.actions, approved.fingerprints, strict=True):
        node_id = action.rows.node_id
        try:
            _apply_one(action, fingerprint, stores, principal, settings.vector_collection,
                       node_id in approved.accepted)
        except _RowFailedError as exc:
            out["failed"].append({"id": node_id, "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 -- 한 id의 실패가 다른 id를 막지 않는다. 문장은 싣지 않는다.
            out["failed"].append({"id": node_id, "reason": f"error: {type(exc).__name__}"})
        else:
            out["repaired"].append(node_id)
    _event("completed", started, repaired=len(out["repaired"]), failed=len(out["failed"]))
    return out | {"ok": not out["failed"]}
