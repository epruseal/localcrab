"""판본 팩 fork의 판본 쪽 수집, 대응표, 쓰기(#808 계약 11.3절, #807 모델 10.2절, S-12 fork 해제).

``opencrab.pack.fork.fork_pack``이 이 함수들을 부른다. 수집은 호출자가 연 읽기 스냅숏 하나에서 한다.
복사 대상은 그 스냅숏의 순번 경계 B에서 현재 상태가 있는 판본과 그 상태가 가리키는 개정본이다. 과거 상태,
과거 개정본, 철회되어 현재 상태가 없는 판본은 복사하지 않는다. 판본 표가 없거나 팩에 논리 대상이 없으면
수집 결과가 ``None``이고 기존 fork가 그대로 돈다.

대응표는 논리 대상 id에 기존 ``fork_remap.remap_id``를 쓰고, 판본 id, 개정본 id, 원문 id를 새 논리 대상 id로
다시 계산한다. 판본 노드(논리 대상과 개정본)와 개정본 엣지의 속성은 바꾸지 않는다. 바꾸는 참조는 개정본
엣지의 도착, 근거 원문, 선행 판본, 청크 메타데이터의 ``content_id``뿐이다. 그래서 모든 새 id가 예약 전에 정해진다.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Container
from dataclasses import dataclass, field
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.grammar.validator import validate_node
from opencrab.pack.fork_remap import leftover_ids, remap_id
from opencrab.pack.ownership import record_pack_write
from opencrab.pack.write_gate import NODE_STAMPED
from opencrab.versions import identity as vid
from opencrab.versions import owned
from opencrab.versions import write as vwrite
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.request import InlineContent, Item

CHANNELS = vwrite.CHANNELS
UNRESOLVED = "version_fork_unresolved_reference"
INVALID_NODE = "version_fork_invalid_node"
TOO_LONG = "version_identifier_too_long"
# 판본 쓰기 묶음 하나의 판본 수 상한. 연결 성분 하나가 상한을 넘으면 그 성분만으로 묶음 하나를 만든다.
BATCH_VERSIONS = 200

# 저장소가 노드와 엣지 속성에 넣는 정체 열. 판본 쓰기가 다시 넣으므로 복사할 속성에서 뺀다.
_NODE_STORAGE_KEYS = frozenset({"id", "node_id", "space", "node_type", "node_digest", "pack_id"})
_EDGE_STORAGE_KEYS = frozenset({"from_id", "relation", "to_id", "pack_id", "edge_key", "from_type", "to_type",
                                "edge_digest"})


class VersionForkError(Exception):
    """쓰기 전, 예약 전의 거부. 대상 팩 등록 행도 만들지 않는다."""

    def __init__(self, error: str, detail: str) -> None:
        super().__init__(f"{error}: {detail}")
        self.error = error
        self.detail = detail

    def response(self) -> dict[str, Any]:
        return {"error": ErrorName(self.error), "detail": self.detail}


def _unresolved(detail: str) -> VersionForkError:
    return VersionForkError(UNRESOLVED, detail)


@dataclass
class Target:
    old: str
    axis_kind: str
    origin: str  # 새 행의 ``forked_from_id``. 최초 원자료 논리 대상 id다.
    node_type: str
    space: str
    # 저장 정체 열과 ``pack_id``를 뺀 속성. 쓰기 때 대상 팩과 호출자로 다시 찍는다. 원본에 있던 ``node_id``는 남긴다(#1462).
    props: dict[str, Any]
    new: str = ""


@dataclass
class Revision:
    old: str
    version_old: str
    node_type: str
    props: dict[str, Any]
    texts: list[str]
    sources_old: list[str]
    edges: list[tuple[str, str, dict[str, Any]]]
    content: InlineContent | None = None


@dataclass
class Copy:
    """원본 판본 하나의 현재 상태."""

    old: str
    target_old: str
    jurisdiction: str
    source_key: str
    parallel_key: str
    version_key: str
    seq: int
    row: dict[str, Any]
    attrs: dict[str, Any]
    evidence: list[dict[str, Any]]
    content_old: str = ""
    new: str = ""
    state_digest: str = ""


@dataclass
class Collected:
    epoch: str
    boundary: int
    targets: dict[str, Target]
    units: list[tuple[str, str, str | None]]
    copies: dict[str, Copy]
    revisions: dict[str, Revision]
    owned_nodes: set[str]
    owned_sources: set[str]
    mapping: dict[str, str] = field(default_factory=dict)
    groups: list[list[str]] = field(default_factory=list)
    vectors: dict[str, list[float]] = field(default_factory=dict)

    @property
    def new_revisions(self) -> set[str]:
        return {r.content.content_id for r in self.revisions.values() if r.content is not None}

    @property
    def revision_edges(self) -> int:
        return sum(len(r.edges) for r in self.revisions.values())

    @property
    def new_sources(self) -> set[str]:
        return {sid for r in self.revisions.values() if r.content is not None for sid in r.content.source_ids()}


def _props(raw: Any, drop: frozenset[str]) -> dict[str, Any]:
    from opencrab.common.graph_identity import parse_properties_object

    return {k: v for k, v in parse_properties_object(raw).items() if k not in drop}


def target_count(conn: sqlite3.Connection, pack_id: str) -> int:
    """팩의 논리 대상 수. 판본 표가 없으면 0이다."""
    if not owned.tables_present(conn):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM logical_targets WHERE pack_id = ?", (pack_id,)).fetchone()[0])


def current_count(conn: sqlite3.Connection, pack_id: str) -> int:
    """팩의 현재 상태 판본 수. 판본 표가 없으면 0이다."""
    if not owned.tables_present(conn):
        return 0
    return int(conn.execute(
        "SELECT COUNT(*) FROM versions v JOIN version_states s ON s.version_id = v.version_id "
        "AND s.recorded_to_seq IS NULL WHERE v.pack_id = ?", (pack_id,)).fetchone()[0])


def collect(conn: sqlite3.Connection, pack_id: str) -> Collected | None:
    """원본 팩의 판본 구성 행을 읽는다. 호출자의 읽기 스냅숏 안에서 부른다."""
    if not owned.tables_present(conn):
        return None
    return collect_owned(conn, pack_id, owned.pack_owned(conn, pack_id))


def collect_owned(conn: Any, pack_id: str, pack_rows: dict[str, set]) -> Collected | None:
    """사전 수집 스냅숏에서 소유 범위와 판본 행을 함께 읽는다."""
    rows = conn.execute("SELECT logical_id, axis_kind, forked_from_id FROM logical_targets WHERE pack_id = ?",
                        (pack_id,)).fetchall()
    if not rows:
        return None
    epoch, boundary, _us = vwrite._clock(conn)
    targets: dict[str, Target] = {}
    for logical_id, axis_kind, forked_from_id in rows:
        node = conn.execute("SELECT node_type, space_id, properties FROM graph_nodes WHERE node_id = ?",
                            (logical_id,)).fetchone()
        if node is None:
            raise _unresolved("a logical target has no graph node")
        targets[logical_id] = Target(
            old=logical_id, axis_kind=str(axis_kind), origin=forked_from_id or logical_id,
            node_type=str(node[0]), space=str(node[1]),
            props={k: v for k, v in _props(node[2], _NODE_STORAGE_KEYS - {"node_id"}).items() if k != "owner_id"})
    units = [(str(r[0]), str(r[1]), r[2]) for r in conn.execute(
        "SELECT u.logical_id, u.jurisdiction, u.time_zone FROM result_units u "
        "JOIN logical_targets t ON t.logical_id = u.logical_id WHERE t.pack_id = ?", (pack_id,))]
    columns = ", ".join(f"s.{c}" for c in vid.STATE_COLUMNS)
    copies: dict[str, Copy] = {}
    for r in conn.execute(
            "SELECT v.version_id, v.logical_id, v.jurisdiction, v.source_key, v.parallel_key, v.version_key, "
            f"s.recorded_from_seq, s.attrs, {columns} FROM versions v JOIN version_states s "  # noqa: S608
            "ON s.version_id = v.version_id AND s.recorded_to_seq IS NULL WHERE v.pack_id = ?", (pack_id,)):
        copies[r[0]] = Copy(
            old=r[0], target_old=r[1], jurisdiction=r[2], source_key=r[3], parallel_key=r[4], version_key=r[5],
            seq=int(r[6]), attrs=dict(r[7]) if isinstance(r[7], dict) else json.loads(r[7] or '{}'),
            row=dict(zip(vid.STATE_COLUMNS, r[8:], strict=True)), evidence=[], content_old=str(r[8]))
    for copy in copies.values():
        copy.evidence = [
            {"purpose": e[0], "ordinal": e[1], "source_id": e[2], "offset_bytes": e[3], "length_bytes": e[4]}
            for e in conn.execute(
                "SELECT purpose, ordinal, source_id, offset_bytes, length_bytes FROM state_evidence "
                "WHERE version_id = ? AND recorded_from_seq = ? ORDER BY purpose, ordinal", (copy.old, copy.seq))]
    revisions: dict[str, Revision] = {}
    for copy in copies.values():
        cid = copy.content_old
        owner = conn.execute("SELECT version_id FROM content_revisions WHERE content_id = ?", (cid,)).fetchone()
        if owner is None or owner[0] != copy.old:
            raise _unresolved("a current state points to a revision of another version")
        node = conn.execute("SELECT node_type, properties FROM graph_nodes WHERE node_id = ?", (cid,)).fetchone()
        sources = conn.execute(
            "SELECT cs.source_id, s.text FROM content_sources cs JOIN doc_sources s ON s.source_id = cs.source_id "
            "WHERE cs.content_id = ? ORDER BY cs.ordinal", (cid,)).fetchall()
        if node is None or not sources:
            raise _unresolved("a current revision has no node or no body source")
        edges = [(str(e[0]), str(e[1]), _props(e[2], _EDGE_STORAGE_KEYS)) for e in conn.execute(
            "SELECT relation, to_id, properties FROM graph_edges WHERE from_id = ?", (cid,))]
        revisions[cid] = Revision(old=cid, version_old=copy.old, node_type=str(node[0]),
                                  props=_props(node[1], _NODE_STORAGE_KEYS), texts=[str(s[1]) for s in sources],
                                  sources_old=[str(s[0]) for s in sources], edges=edges)
    return Collected(epoch=epoch, boundary=boundary, targets=targets, units=units, copies=copies,
                     revisions=revisions, owned_nodes=set(pack_rows["nodes"]), owned_sources=set(pack_rows["sources"]))


def leftover_references(col: Collected, group: list[str], old_ids: Container[str]) -> Counter[str]:
    """쓴 묶음의 대상, 개정본과 그 엣지에 남은 옛 id의 수. 판본의 속성은 바꾸지 않고 베낀다."""
    found: Counter[str] = Counter()
    members = set(group)
    for old in group:
        found.update(leftover_ids(col.targets[old].props, old_ids, old))
    for rev in col.revisions.values():
        target_old = col.copies[rev.version_old].target_old
        if target_old not in members:
            continue
        found.update(leftover_ids(rev.props, old_ids, target_old))
        for _relation, _to_old, eprops in rev.edges:
            found.update(leftover_ids(eprops, old_ids))
    return found


def _check_type(target: Target, node_type: str, props: dict[str, Any], name: str) -> None:
    """일반 노드와 같은 검사를 쓰기 전에 한다(#1088). 개정본의 공간은 논리 대상의 공간이다."""
    checked = validate_node(target.space, node_type, props)
    if not checked.valid:
        raise VersionForkError(INVALID_NODE, f"the grammar rejects {name}: {checked.short_error()}")


def remap(col: Collected, salt: str) -> None:
    """대응표를 만들고 모든 참조가 그 안에서 풀리는지 본다. 풀리지 않으면 ``VersionForkError``다."""
    for target in col.targets.values():
        # 대상은 사본의 팩과 소유자를 적은 뒤에 검사하고 쓴다. 개정본은 적기 전의 속성을 검사한다.
        stamped = {**target.props, **dict.fromkeys(NODE_STAMPED, "fork")}
        _check_type(target, target.node_type, stamped, repr(target.old))
        target.new = remap_id(target.old, salt)
        if len(target.new) > vid.LOGICAL_ID_LIMIT:
            raise VersionForkError(TOO_LONG, f"a logical target id is {len(target.new)} characters after the fork "
                                             f"remap, past the {vid.LOGICAL_ID_LIMIT}-character limit")
        col.mapping[target.old] = target.new
        if "node_id" in target.props:
            target.props["node_id"] = target.new
    for copy in col.copies.values():
        copy.new = vid.version_id(col.targets[copy.target_old].new, copy.jurisdiction, copy.source_key,
                                  copy.parallel_key, copy.version_key)
        col.mapping[copy.old] = copy.new

    def content_of(cid: str, path: tuple[str, ...]) -> str:
        rev = col.revisions[cid]
        if rev.content is not None:
            return rev.content.content_id
        if cid in path:
            raise _unresolved("revision edges form a cycle")
        edges = []
        for relation, to_old, eprops in rev.edges:
            if to_old in col.targets:
                to_new = col.targets[to_old].new
            elif to_old in col.revisions:
                to_new = content_of(to_old, (*path, cid))
            else:
                raise _unresolved("a revision edge points to a revision that is not a current state")
            edges.append((relation, to_new, eprops))
        target = col.targets[col.copies[rev.version_old].target_old]
        _check_type(target, rev.node_type, rev.props, f"a revision of {target.old!r}")
        body, chunks = rev.texts[0], rev.texts[1:]
        cdigest = vid.content_digest(rev.node_type, rev.props, body, chunks, edges)
        new_cid = vid.content_id(col.copies[rev.version_old].new, cdigest)
        rev.content = InlineContent(node_type=rev.node_type, properties=dict(rev.props), body=body, chunks=chunks,
                                    edges=edges, body_digest=vid.body_digest(rev.node_type, rev.props, body),
                                    content_digest=cdigest, content_id=new_cid)
        col.mapping[cid] = new_cid
        col.mapping.update(zip(rev.sources_old, rev.content.source_ids(), strict=True))
        return new_cid

    for cid in sorted(col.revisions):
        content_of(cid, ())
    source_owner = {sid: rev for rev in col.revisions.values() for sid in rev.sources_old}
    links: list[list[str]] = []
    for copy in col.copies.values():
        rev = col.revisions[copy.content_old]
        assert rev.content is not None
        evidence = []
        for e in copy.evidence:
            new_source = col.mapping.get(e["source_id"]) if e["source_id"] in source_owner else None
            if new_source is None:
                raise _unresolved("evidence points to a source that is not in a current revision")
            evidence.append({**e, "source_id": new_source})
            links.append([copy.target_old, col.copies[source_owner[e["source_id"]].version_old].target_old])
        for _relation, to_old, _props in rev.edges:
            other = to_old if to_old in col.targets else col.copies[col.revisions[to_old].version_old].target_old
            links.append([copy.target_old, other])
        row = dict(copy.row)
        row["content_id"] = rev.content.content_id
        predecessor = row.get("predecessor_version_id")
        if predecessor is not None:
            if predecessor not in col.copies:
                raise _unresolved("predecessor_version_id names a version without a current state")
            row["predecessor_version_id"] = col.copies[predecessor].new
            links.append([copy.target_old, col.copies[predecessor].target_old])
        attrs = dict(copy.attrs)
        attrs["forked_from"] = {"version_id": copy.old, "recorded_from_seq": copy.seq, "epoch": col.epoch,
                                "boundary_seq": col.boundary}
        copy.row, copy.attrs, copy.evidence = row, attrs, evidence
        copy.state_digest = vid.state_digest(row, attrs, evidence)
    col.groups = _groups(col, links)


def _groups(col: Collected, links: list[list[str]]) -> list[list[str]]:
    """연결 성분을 나누지 않고 판본 수 상한까지 모은 묶음. 묶음은 논리 대상 id 목록이다."""
    from opencrab.pack.move import MoveNodes

    versions_of: dict[str, int] = {t: 0 for t in col.targets}
    for copy in col.copies.values():
        versions_of[copy.target_old] += 1
    components = MoveNodes._components(set(col.targets), [], links)
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for component in sorted(components, key=lambda c: min(t.encode() for t in c)):
        count = sum(versions_of[t] for t in component)
        if current and size + count > BATCH_VERSIONS:
            batches.append(current)
            current, size = [], 0
        current.extend(sorted(component, key=str.encode))
        size += count
    if current:
        batches.append(current)
    return batches


def attach_vectors(col: Collected, records: list[dict[str, Any]]) -> None:
    """원본 개정본 원문의 임베딩을 붙인다. 재임베딩하지 않는다(#200)."""
    by_id = {r.get("id"): r for r in records if isinstance(r, dict)}
    for rev in col.revisions.values():
        for sid in rev.sources_old:
            record = by_id.get(sid)
            embedding = record.get("embedding") if record is not None else None
            if not embedding:
                raise _unresolved("a revision source has no vector")
            col.vectors[sid] = list(embedding)


def endpoint(col: Collected, node_id: str) -> str | None:
    """일반 엣지 끝점의 새 id. 판본 노드가 아니면 ``None``, 복사하지 않는 판본 노드면 거부한다."""
    if node_id not in col.owned_nodes:
        return None
    new = col.mapping.get(node_id)
    if new is None:
        raise _unresolved("an edge points to a revision that is not a current state")
    return new


# ---------------------------------------------------------------------------
# 쓰기
# ---------------------------------------------------------------------------


def _item(index: int, target: Target, copy: Copy | None, content: InlineContent | None) -> Item:
    return Item(
        index=index, op="record", axis_kind=target.axis_kind, event=target.axis_kind == "event",
        logical_id=target.new, space=target.space, node_type=target.node_type, target_properties=None,
        jurisdiction=copy.jurisdiction if copy else "", source_key=copy.source_key if copy else "",
        parallel_key=copy.parallel_key if copy else "", version_key=copy.version_key if copy else "",
        unit_zone=None, version_id=copy.new if copy else "", expected=None, content=content)


def write_group(col: Collected, group: list[str], *, shared: Any, graph: Any, docs: Any, vec: Any, sql: Any,
                principal: Any, pack: str, incarnation: str, channel: str) -> int:
    """묶음 하나를 공유 쓰기 단위 하나와 새 순번 하나로 쓴다. 쓴 판본 수를 낸다."""
    from opencrab.pack.write_gate import authorize_fork_copy
    from opencrab.stores.sql_store import shared_write_unit

    stores = vwrite._Stores(graph, docs, vec, sql)
    try:
        with shared_write_unit(sql) as conn:
            shared.validate_pack_writes({pack: incarnation})
            shared._uow.requested_pack = pack
            authorize_fork_copy(sql, principal, pack)
            vwrite.require_enabled(conn)
            shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
            return _write_group(conn, col, group, stores, principal, pack, channel)
    except VersionWriteError:
        raise
    except Exception as exc:
        name = vwrite._trigger_name(exc)
        if name is None:
            raise
        raise VersionWriteError(name, detail="a protection rule rejected the fork write") from exc


def _write_group(conn: sqlite3.Connection, col: Collected, group: list[str], stores: Any, principal: Any,
                 pack: str, channel: str) -> int:
    from opencrab.ontology.builder import validate_node_input

    members = set(group)
    _epoch, last_seq, _us = vwrite._clock(conn)
    seq = last_seq + 1
    conn.execute("UPDATE record_clock SET last_seq = ? WHERE id = 1", (seq,))
    for index, old in enumerate(group):
        target = col.targets[old]
        props = validate_node_input(target.props, space=target.space, node_type=target.node_type,
                                    principal=principal, pack_id=pack, origin="server")
        shim = vwrite.Planned(item=_item(index, target, None, None), state={"kind": "absent"}, result="recorded",
                              axis_kind=target.axis_kind)
        vwrite._write_target(conn, stores, shim, pack, props, seq, forked_from_id=target.origin)
    for logical_old, jurisdiction, zone in sorted(col.units):
        if logical_old in members:
            conn.execute("INSERT INTO result_units (logical_id, jurisdiction, time_zone) VALUES (?, ?, ?)",
                         (col.targets[logical_old].new, jurisdiction, zone))
    copies = sorted((c for c in col.copies.values() if c.target_old in members), key=lambda c: c.new.encode())
    plans = []
    for index, copy in enumerate(copies):
        target = col.targets[copy.target_old]
        rev = col.revisions[copy.content_old]
        conn.execute("INSERT INTO versions (version_id, logical_id, pack_id, jurisdiction, source_key, parallel_key, "
                     "version_key, first_recorded_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (copy.new, target.new, pack, copy.jurisdiction, copy.source_key, copy.parallel_key,
                      copy.version_key, seq))
        plans.append((vwrite.Planned(
            item=_item(index, target, copy, rev.content), state={"kind": "absent"}, result="recorded",
            axis_kind=target.axis_kind, new_version=True, new_content=True, row=copy.row, attrs=copy.attrs,
            evidence=copy.evidence, state_digest=copy.state_digest), rev))
    for planned, _rev in plans:
        vwrite._write_content_node(conn, stores, planned, pack)
    for planned, rev in plans:
        vwrite._write_content(conn, stores, planned, pack, seq, [col.vectors[s] for s in rev.sources_old])
    for planned, _rev in plans:
        vwrite._write_state(conn, planned, seq)
    units = sorted({planned.item.overlap_unit for planned, _rev in plans if planned.axis_kind == "valid"})
    for unit in units:
        found = vwrite.overlapping_versions(conn, unit)
        if found:
            raise VersionWriteError("version_period_overlap", version_id=found[0],
                                    detail="current versions of one unit overlap in their certain period")
    _epoch, _seq, last_us = vwrite._clock(conn)
    recorded_us = max(time.time_ns() // 1000, last_us + 1)
    conn.execute("UPDATE record_clock SET last_recorded_us = ? WHERE id = 1", (recorded_us,))
    conn.execute("INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) VALUES (?, ?, ?, ?)",
                 (seq, recorded_us, getattr(principal, "user_id", None), channel))
    record_pack_write(stores.sql, pack, ingested=True)
    if vwrite._before_commit_hook is not None:
        vwrite._before_commit_hook(conn)
    return len(copies)
