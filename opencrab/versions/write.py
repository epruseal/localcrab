"""판본 쓰기 함수 ``record_versions``(#808 계약 W-01, 7절~9절, #807 모델 7.2절).

묶음 하나가 단일 SQLite 공유 작업 단위 하나다. 외부 입구(MCP, REST, CLI, by-pack 적재기)는
``opencrab.versions.entry``를 거쳐 이 함수를 부른다(#848, U2). 순서는 입력 검증, 임베딩,
``BEGIN IMMEDIATE``, 팩 세대 확인, 적재 빌드 대조, 상태 읽기와 판정, 시계 행, 논리 대상, 결과 단위, 판본,
개정본(그래프 노드, 노드 문서, 엣지, 벡터, 원문, 재검증, 등록), 상태와 근거, 중첩 검사, ``record_tx``,
COMMIT이다.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from opencrab.grammar import causal
from opencrab.pack.ownership import record_pack_write
from opencrab.versions import identity as vid
from opencrab.versions import loader_build as loader_builds
from opencrab.versions import schema as vschema
from opencrab.versions.decide import CONFLICT, REFUSALS, decide, public_state
from opencrab.versions.errors import VersionWriteError, trigger_error_name
from opencrab.versions.request import Batch, InlineContent, Item, parse_batch
from opencrab.versions.timevalue import (
    Boundary,
    boundary,
    check_period,
    core,
    parse,
    resolve,
    tzdata_version,
)

CHANNELS = ("mcp", "rest", "cli", "loader")

# 시험이 확정 직전 중단과 실패를 주입하는 지점(W-T11). 제품 코드는 값을 넣지 않는다.
_before_commit_hook: Callable[[sqlite3.Connection], None] | None = None


def _unavailable(detail: str) -> VersionWriteError:
    return VersionWriteError("version_write_unavailable", detail=detail)


def _canonical(value: Any) -> str:
    """정규 JSON 문자열. 묶음 안 선언 대조에 쓴다."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _shared_file(graph: Any, docs: Any, vec: Any, sql: Any) -> Any:
    from opencrab.stores._single_file import SharedSqliteFile, is_single_file

    try:
        single = is_single_file(graph, docs, vec, sql)
    except Exception as exc:  # noqa: BLE001 -- 섞인 배치도 판본 쓰기를 받지 않는다.
        raise _unavailable("version writes need one shared SQLite unit of work") from exc
    shared = getattr(sql, "shared_file", None)
    if not single or not isinstance(shared, SharedSqliteFile):
        raise _unavailable("version writes need one shared SQLite unit of work")
    return shared


def require_installed(graph: Any, docs: Any, vec: Any, sql: Any) -> None:
    """단일 SQLite가 판본 쓰기를 받는지 쓰기 전에 읽어 본다. 아니면 쓰기와 같은 오류다."""
    require_enabled(_shared_file(graph, docs, vec, sql).connection())


def require_enabled(conn: sqlite3.Connection) -> None:
    """판본 쓰기 켜짐과 외래 키 전제를 확인한다(#811 I-05, 설계 2판)."""
    state = vschema.schema_state(conn)
    if state != vschema.VersionSchemaState.INSTALLED:
        raise _unavailable("version writes are not enabled in this store" if state == "absent"
                           else "version schema is partially installed")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise _unavailable("version writes need foreign key enforcement")


# ---------------------------------------------------------------------------
# 상태 읽기
# ---------------------------------------------------------------------------


def read_state(conn: sqlite3.Connection, version_id: str, epoch: str) -> dict[str, Any]:
    """8.2절의 저장 상태 셋 가운데 하나."""
    if conn.execute("SELECT 1 FROM versions WHERE version_id = ?", (version_id,)).fetchone() is None:
        return {"kind": "absent"}
    cur = conn.execute(
        "SELECT recorded_from_seq, state_digest FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
        (version_id,),
    ).fetchone()
    if cur is not None:
        return {"kind": "current", "epoch": epoch, "seq": cur[0], "digest": cur[1]}
    last = conn.execute(
        "SELECT recorded_from_seq, recorded_to_seq FROM version_states WHERE version_id = ? "
        "ORDER BY recorded_from_seq DESC LIMIT 1", (version_id,),
    ).fetchone()
    return {"kind": "retracted", "epoch": epoch, "last_seq": last[0], "retracted_seq": last[1]}


def _clock(conn: sqlite3.Connection) -> tuple[str, int, int]:
    row = conn.execute("SELECT epoch, last_seq, last_recorded_us FROM record_clock WHERE id = 1").fetchone()
    return str(row[0]), int(row[1]), int(row[2])


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


@dataclass
class Planned:
    item: Item
    state: dict[str, Any]
    result: str
    axis_kind: str
    new_target: bool = False
    new_unit: bool = False
    unit_zone: str | None = None
    new_version: bool = False
    new_content: bool = False
    row: dict[str, Any] | None = None
    attrs: dict[str, Any] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    state_digest: str | None = None


def _source_rows(conn: sqlite3.Connection, content_id: str) -> list[tuple[int, str]]:
    return [(int(r[0]), str(r[1])) for r in conn.execute(
        "SELECT ordinal, source_id FROM content_sources WHERE content_id = ? ORDER BY ordinal", (content_id,))]


def _boundary_cols(prefix: str, b: Boundary | None) -> dict[str, Any]:
    if b is None:
        return {f"{prefix}_kind": None, f"{prefix}_us": None, f"{prefix}_hi_us": None,
                f"{prefix}_precision": None, f"{prefix}_original": None}
    return {f"{prefix}_kind": b.kind, f"{prefix}_us": b.us, f"{prefix}_hi_us": b.hi_us,
            f"{prefix}_precision": b.precision, f"{prefix}_original": b.original}


def _state_row(item: Item, source_zone: str | None, unit_zone: str | None,
               purposes: set[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """항목의 ``time``을 상태 열과 ``attrs``로 바꾼다(#808 계약 7.3절, 7.4절)."""
    t, i = item.time, item.index
    origin = t.get("time_origin", {})
    zones: dict[str, Any] = {}
    row: dict[str, Any] = {col: None for col in vid.STATE_COLUMNS}
    row["never_effective"] = 0
    row["content_id"] = item.content_id
    attrs: dict[str, Any] = {}

    def need_origin(name: str, purpose: str) -> None:
        if name not in origin:
            raise VersionWriteError("time_boundary_required", item=i, detail=f"time_origin.{name} is required")
        if origin[name]["kind"] == "source_text" and purpose not in purposes:
            raise VersionWriteError("time_evidence_required", item=i,
                                    detail=f"{name} from source text needs {purpose} evidence")

    if item.event:
        ev = t.get("event_at")
        if ev is None:
            raise VersionWriteError("time_boundary_required", item=i, detail="event_at is required")
        if ev == {"kind": "unknown"}:
            row["event_kind"] = "unknown"
        elif isinstance(ev, str):
            # 사건 시각의 끝은 다음 정밀도 단위의 시작이다. 그 순간이 없는 날짜는 포함 종료와 같이 거부한다.
            inst = resolve(parse(ev, item=i), source_zone=source_zone, unit_zone=unit_zone, item=i, need_end=True)
            row.update(event_kind="value", event_us=inst.us, event_end_us=inst.end_us,
                       event_precision=inst.precision, event_original=ev)
            zones["event_at"] = inst.zone_source
            need_origin("event_at", "event")
        else:
            raise VersionWriteError("invalid_time_value", item=i, detail="event_at must be a value or unknown")
    elif t.get("never_effective"):
        if any(k in t for k in ("valid_from", "valid_to", "end_kind")):
            raise VersionWriteError("invalid_time_value", item=i,
                                    detail="never_effective excludes valid_from, valid_to and end_kind")
        if "end" not in purposes or "decided" not in item.source_dates:
            raise VersionWriteError("end_evidence_required", item=i,
                                    detail="never_effective needs end evidence and the decided source date")
        row.update(never_effective=1, end_kind="never_effective")
    else:
        start = boundary(t.get("valid_from"), side="start", source_zone=source_zone, unit_zone=unit_zone, item=i)
        end = boundary(t.get("valid_to"), side="end", source_zone=source_zone, unit_zone=unit_zone, item=i)
        check_period(start, end, item=i)
        end_kind = t.get("end_kind")
        if end_kind is not None:
            if end.kind == "unbounded":
                raise VersionWriteError("end_kind_requires_end", item=i, detail="end_kind needs a valid_to boundary")
            if "end" not in purposes:
                raise VersionWriteError("end_evidence_required", item=i, detail="end_kind needs end evidence")
        for name, b in (("valid_from", start), ("valid_to", end)):
            if b.kind in ("value", "uncertain"):
                zones[name] = b.zone_source
                need_origin(name, name)
        row.update(_boundary_cols("valid_from", start))
        row.update(_boundary_cols("valid_to", end))
        row["end_kind"] = end_kind
        row["core_from_us"], row["core_to_us"] = core(start, end)
        if end.inclusive:
            attrs["valid_to_inclusive"] = True
    if not item.event:
        row["basis_kind"] = t.get("basis_kind")
    if item.predecessor is not None:
        row["predecessor_version_id"] = item.predecessor["version_id"]
    if origin:
        attrs["time_origin"] = {k: dict(v) for k, v in origin.items()}
    if zones:
        attrs["time_zone_source"] = zones
    if item.source_dates:
        attrs["source_dates"] = dict(item.source_dates)
    attrs["tzdata_version"] = tzdata_version()
    return row, attrs


class _Planner:
    def __init__(self, conn: sqlite3.Connection, batch: Batch, principal: Any = None, channel: str = "loader") -> None:
        self.conn = conn
        self.channel = channel
        self.principal = principal
        self.target_props: dict[str, dict[str, Any]] = {}
        self.batch = batch
        self.pack = batch.pack_id
        self.epoch, self.last_seq, self.last_us = _clock(conn)
        self.batch_versions = {it.version_id: it for it in batch.items}
        self.inline: dict[str, tuple[Item, InlineContent]] = {
            it.content.content_id: (it, it.content) for it in batch.items if it.content is not None}
        self.unit_zones: dict[tuple[str, str], tuple[str | None, int]] = {}
        self.target_axes: dict[str, str] = {}
        # 새 논리 대상의 첫 선언(공간, 유형, 속성, 항목 번호). 묶음 순서가 결과를 바꾸지 않도록 뒤 항목과 대조한다.
        self.target_decls: dict[str, tuple[str, str, str, int]] = {}
        # 결과 단위마다 묶음이 선언한 첫 시간대. 항목 계획 전에 모아 묶음 순서가 결과를 바꾸지 않게 한다.
        # 서로 다른 선언의 충돌은 unit()이 항목마다 거부한다.
        self.batch_zones: dict[tuple[str, str], str] = {}
        for it in batch.items:
            if it.op == "record" and it.unit_zone is not None:
                self.batch_zones.setdefault((it.logical_id, it.jurisdiction), it.unit_zone)
        # 같은 묶음의 기록 항목이 등록할 논리 대상 id. 내용 엣지의 도착이 될 수 있다.
        self.batch_targets = {it.logical_id: it for it in batch.items if it.op == "record"}
        self.causal_warnings: list[tuple[str, str]] = []
        # fork 사본 재입력 검사를 마친 논리 대상 id.
        self.fork_checked: set[str] = set()
        # 저장된 논리 대상의 속성이 보낸 것과 다르다는 경고(#1170). 같은 말은 한 번만 적는다. 적재기에는 없다.
        # 적재기의 팩은 노드 파일이 속성을 정하고, 증분 적재가 그 값을 쓴다.
        self.warnings: dict[str, None] = {}

    # 참조 해석 --------------------------------------------------------------

    def source_text(self, source_id: str, item: int) -> tuple[str, str]:
        """근거 원문의 본문과 판본 팩."""
        for _cid, (_it, content) in self.inline.items():
            ids = content.source_ids()
            if source_id in ids:
                return content.texts()[ids.index(source_id)], self.pack
        row = self.conn.execute(
            "SELECT s.text, v.pack_id FROM content_sources cs JOIN doc_sources s ON s.source_id = cs.source_id "
            "JOIN content_revisions r ON r.content_id = cs.content_id JOIN versions v ON v.version_id = r.version_id "
            "WHERE cs.source_id = ?", (source_id,),
        ).fetchone()
        if row is None:
            raise VersionWriteError("version_reference_invalid", item=item,
                                    detail="evidence source is not a version content source")
        return str(row[0]), str(row[1])

    def own_sources(self, item: Item) -> list[str]:
        if item.content is not None:
            return item.content.source_ids()
        return [sid for _n, sid in _source_rows(self.conn, item.content_ref or "")]

    def evidence(self, item: Item) -> list[dict[str, Any]]:
        own = None
        out: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for e in item.evidence:
            if "source_id" in e:
                source_id = e["source_id"]
            else:
                own = own if own is not None else self.own_sources(item)
                if e["ordinal"] >= len(own):
                    raise VersionWriteError("version_reference_invalid", item=item.index,
                                            detail="evidence ordinal is outside the content sources")
                source_id = own[e["ordinal"]]
            text, pack = self.source_text(source_id, item.index)
            if pack != self.pack:
                raise VersionWriteError("version_owner_mismatch", item=item.index, version_id=item.version_id,
                                        detail="evidence source belongs to a different pack")
            if "offset_bytes" in e and e["offset_bytes"] + e["length_bytes"] > len(text.encode("utf-8")):
                raise VersionWriteError("version_reference_invalid", item=item.index,
                                        detail="evidence locator is outside the source text")
            n = counts.get(e["purpose"], 0)
            counts[e["purpose"]] = n + 1
            out.append({"purpose": e["purpose"], "ordinal": n, "source_id": source_id,
                        "offset_bytes": e.get("offset_bytes"), "length_bytes": e.get("length_bytes")})
        return out

    def check_endpoint(self, to_id: str, item: Item) -> None:
        """내용 엣지의 도착은 같은 팩의 논리 대상 id나 개정본 id다(#807 모델 8절, #808 계약 7.7절).

        같은 묶음이 등록할 논리 대상과 개정본도 받는다. 판정은 묶음 순서와 무관하다.
        """
        if to_id in self.batch_targets or to_id in self.inline:
            return
        row = self.conn.execute("SELECT pack_id FROM logical_targets WHERE logical_id = ?", (to_id,)).fetchone()
        if row is None:
            row = self.conn.execute(
                "SELECT v.pack_id FROM content_revisions r JOIN versions v ON v.version_id = r.version_id "
                "WHERE r.content_id = ?", (to_id,)).fetchone()
        if row is None or row[0] != self.pack:
            raise VersionWriteError("version_edge_endpoint_mismatch", item=item.index, version_id=item.version_id,
                                    detail="an edge target must be a logical target or a content revision "
                                           "of the same pack")

    # 대상과 결과 단위 ---------------------------------------------------------

    def target(self, item: Item) -> tuple[str, bool]:
        conn, i = self.conn, item.index
        stored = conn.execute("SELECT pack_id, axis_kind FROM logical_targets WHERE logical_id = ?",
                              (item.logical_id,)).fetchone()
        axis = "event" if item.event else "valid"
        node = conn.execute("SELECT node_type, space_id, properties FROM graph_nodes WHERE node_id = ?",
                            (item.logical_id,)).fetchone()
        if node is not None:
            from opencrab.common.graph_identity import parse_properties_object

            try:
                kept = parse_properties_object(node[2])
            except Exception:  # noqa: BLE001
                kept = {}
            owner = kept.get("pack_id")
            if owner != self.pack:
                from opencrab.pack.write_gate import identity_reject_message

                raise VersionWriteError("version_owner_mismatch", item=i, version_id=item.version_id,
                                        detail=identity_reject_message("node", item.logical_id, "foreign_pack"))
            if node[0] != item.node_type or node[1] != item.space:
                raise VersionWriteError("logical_target_mismatch", item=i, version_id=item.version_id,
                                        detail="space or node_type differs from the stored target node")
        if stored is not None:
            if stored[0] != self.pack:
                raise VersionWriteError("version_owner_mismatch", item=i, version_id=item.version_id,
                                        detail="the logical target belongs to a different pack")
        if node is not None and self.channel != "loader":
            from opencrab.common.graph_identity import different_properties

            sent = {k: v for k, v in (item.target_properties or {}).items() if (k, v) != ("pack", self.pack)}
            if names := different_properties(kept, sent, sent):
                self.warnings[f"{item.logical_id}: a version write does not change the properties of a stored target; "
                              f"these differ from target.properties: {names}"] = None
        if stored is not None:
            if stored[1] != axis:
                raise VersionWriteError("axis_kind_conflict", item=i, version_id=item.version_id,
                                        detail="the logical target has a different axis kind")
            return axis, False
        known = self.target_axes.get(item.logical_id)
        if known is not None and known != axis:
            raise VersionWriteError("axis_kind_conflict", item=i, version_id=item.version_id,
                                    detail="items give different axis kinds")
        self.target_axes[item.logical_id] = axis
        if node is None:
            # 속성은 정규 JSON 바이트로 대조한다. 파이썬 비교는 true와 1을 같다고 본다.
            decl = (item.space, item.node_type, _canonical(item.target_properties or {}))
            first = self.target_decls.get(item.logical_id)
            if first is None:
                self.target_decls[item.logical_id] = (*decl, i)
            elif first[:3] != decl:
                raise VersionWriteError("logical_target_mismatch", item=i, version_id=item.version_id,
                                        detail=f"item {first[3]} declares the new target differently")
        if node is None:
            self.refuse_promoted(item, item.node_type, item.target_properties)
        if node is None and item.logical_id not in self.target_props:
            from opencrab.ontology.builder import validate_node_input

            try:
                self.target_props[item.logical_id] = validate_node_input(
                    item.target_properties or {}, space=item.space, node_type=item.node_type,
                    principal=self.principal, pack_id=self.pack, origin="client")
            except ValueError as exc:
                raise VersionWriteError("invalid_request", item=i, detail=f"target node is not valid: {exc}") from exc
        return axis, True

    def refuse_promoted(self, item: Item, node_type: str, properties: dict[str, Any] | None) -> None:
        """클라이언트는 새 주장 노드를 promoted로 만들지 못한다(#1090). 적재기의 파일은 정본이라 보지 않는다."""
        from opencrab.ontology.claim_status import ClaimStatusError, refuse_new_promoted

        if self.channel == "loader":
            return
        try:
            refuse_new_promoted(node_type, properties)
        except ClaimStatusError as exc:
            raise VersionWriteError("invalid_request", item=item.index, version_id=item.version_id, detail=str(exc)) from exc

    def unit(self, item: Item, axis: str) -> tuple[str | None, bool]:
        key = (item.logical_id, item.jurisdiction)
        row = self.conn.execute("SELECT time_zone FROM result_units WHERE logical_id = ? AND jurisdiction = ?",
                                key).fetchone()
        if row is not None:
            stored = row[0]
            if item.unit_zone is not None and item.unit_zone != stored:
                raise VersionWriteError("result_unit_time_zone_conflict", item=item.index, version_id=item.version_id,
                                        detail="jurisdiction_time_zone differs from the stored result unit")
            return stored, False
        seen = self.unit_zones.get(key)
        if seen is not None:
            zone_, first = seen
            if item.unit_zone is not None and zone_ is not None and item.unit_zone != zone_:
                raise VersionWriteError("result_unit_time_zone_conflict", item=item.index,
                                        version_id=item.version_id,
                                        detail=f"item {first} gives a different jurisdiction_time_zone")
            if zone_ is None and item.unit_zone is not None:
                self.unit_zones[key] = (item.unit_zone, first)
            return self.unit_zones[key][0], False
        zone_ = item.unit_zone if item.unit_zone is not None else self.batch_zones.get(key)
        if axis == "valid" and zone_ is None:
            raise VersionWriteError("time_zone_required", item=item.index, version_id=item.version_id,
                                    detail="the first version of a result unit needs jurisdiction_time_zone")
        self.unit_zones[key] = (zone_, item.index)
        return zone_, True

    # 항목 ------------------------------------------------------------------

    def reject_fork_copy(self, item: Item) -> None:
        """fork 사본의 원자료 재입력을 거부한다(#808 계약 11.3절).

        쓰기 팩 안에 ``forked_from_id``가 이 논리 대상 id인 논리 대상이 있으면 거부한다. 원본 팩과 중간 fork
        팩이 살아 있든 지워졌든 같은 오류가 나도록 판본 소유와 논리 대상 소유 검사보다 먼저 한다.
        """
        if item.logical_id in self.fork_checked:
            return
        if self.conn.execute("SELECT 1 FROM logical_targets WHERE pack_id = ? AND forked_from_id = ?",
                             (self.pack, item.logical_id)).fetchone() is not None:
            raise VersionWriteError("fork_copy_reingest_forbidden", item=item.index, version_id=item.version_id,
                                    detail="this pack holds a fork copy of the target")
        self.fork_checked.add(item.logical_id)

    def warn_causal(self, item: Item, content: InlineContent) -> None:
        """같은 묶음에서 먼저 도착 공간을 찾는다. 뒤 항목의 노드는 아직 그래프에 없다."""
        for relation, to_id, props in content.edges:
            if relation not in causal.CAUSAL_NAMES:
                continue
            target = self.batch_targets.get(to_id)
            space = target.space if target else None
            if space is None and to_id in self.inline:
                space = self.inline[to_id][0].space
            if space is None:
                row = self.conn.execute("SELECT space_id FROM graph_nodes WHERE node_id = ?", (to_id,)).fetchone()
                if row is None or row[0] is None:
                    continue
                space = str(row[0])
            if lacking := causal.missing(item.space, relation, space, props):
                self.causal_warnings.append((causal.edge_text(content.content_id, relation, to_id),
                                             causal.warning(item.space, relation, space, lacking)))

    def plan(self, item: Item) -> Planned:
        conn, i = self.conn, item.index
        if item.op == "record":
            self.reject_fork_copy(item)
        version_row = conn.execute("SELECT logical_id, pack_id FROM versions WHERE version_id = ?",
                                   (item.version_id,)).fetchone()
        if version_row is not None and version_row[1] != self.pack:
            raise VersionWriteError("version_owner_mismatch", item=i, version_id=item.version_id,
                                    detail="the version belongs to a different pack")
        state = read_state(conn, item.version_id, self.epoch)
        if item.op == "retract":
            # 철회는 행을 만들지 않는다. 미등록 판본의 철회는 표가 거부한다. 등록된 판본의 철회도 대상의
            # 공간, 유형, 축과 결과 단위 시간대를 기록 항목과 같이 검증한다(7.1절~7.3절).
            axis = "event" if item.event else "valid"
            if version_row is not None:
                if version_row[0] != item.logical_id:
                    raise VersionWriteError("version_identity_conflict", item=i, version_id=item.version_id,
                                            detail="the stored version names a different logical target")
                axis, _new = self.target(item)
                self.unit(item, axis)
            return Planned(item=item, state=state, result=decide("retract", item.expected, state), axis_kind=axis)
        axis, new_target = self.target(item)
        unit_zone, new_unit = self.unit(item, axis)
        planned = Planned(item=item, state=state, result="", axis_kind=axis, new_target=new_target,
                          new_unit=new_unit, unit_zone=unit_zone, new_version=version_row is None)
        if item.content is not None:
            exists = conn.execute("SELECT version_id FROM content_revisions WHERE content_id = ?",
                                  (item.content.content_id,)).fetchone()
            if exists is not None and exists[0] != item.version_id:
                raise VersionWriteError("version_identity_conflict", item=i, version_id=item.version_id,
                                        detail="content_id names a revision of a different version")
            planned.new_content = exists is None
            if planned.new_content:
                self.refuse_promoted(item, item.content.node_type, item.content.properties)
                for _relation, to_id, _props in item.content.edges:
                    self.check_endpoint(to_id, item)
        else:
            ref = conn.execute("SELECT version_id FROM content_revisions WHERE content_id = ?",
                               (item.content_ref,)).fetchone()
            if ref is None or ref[0] != item.version_id:
                raise VersionWriteError("version_reference_invalid", item=i, version_id=item.version_id,
                                        detail="content_id is not a revision of this version")
        if item.predecessor is not None:
            pid = item.predecessor["version_id"]
            prow = conn.execute("SELECT logical_id FROM versions WHERE version_id = ?", (pid,)).fetchone()
            in_batch = self.batch_versions.get(pid)
            if (prow is None or prow[0] != item.logical_id) and (
                    in_batch is None or in_batch.op != "record" or in_batch.logical_id != item.logical_id):
                raise VersionWriteError("version_reference_invalid", item=i, version_id=item.version_id,
                                        detail="predecessor is not a version of the same logical target")
        evidence = self.evidence(item)
        purposes = {e["purpose"] for e in evidence}
        source_zone = self.batch.sources.get(item.source_key)
        row, attrs = _state_row(item, source_zone, unit_zone, purposes)
        digest = vid.state_digest(row, attrs, evidence)
        planned.row, planned.attrs, planned.evidence, planned.state_digest = row, attrs, evidence, digest
        planned.result = decide("record", item.expected, state, digest)
        if self.channel != "loader" and item.content is not None:
            self.warn_causal(item, item.content)
        return planned


def _refusal(p: Planned) -> VersionWriteError:
    item = p.item
    if p.result == CONFLICT:
        return VersionWriteError(CONFLICT, item=item.index, version_id=item.version_id,
                                 detail="the stored state differs from expected", state=public_state(p.state))
    return VersionWriteError(p.result, item=item.index, version_id=item.version_id,
                             detail="this change needs an expected state")


# ---------------------------------------------------------------------------
# 쓰기
# ---------------------------------------------------------------------------


@dataclass
class _Stores:
    graph: Any
    docs: Any
    vec: Any
    sql: Any


def _check_node(stores: _Stores, item: Item, pack: str, node_type: str, node_id: str) -> None:
    from opencrab.pack.write_gate import identity_reject_message, node_identity_conflict

    reason = node_identity_conflict(stores.graph, stores.docs, stores.vec, space=item.space,
                                    node_type=node_type, node_id=node_id, pack_id=pack)
    if reason:
        raise VersionWriteError("version_owner_mismatch", item=item.index, version_id=item.version_id,
                                detail=identity_reject_message("node", node_id, reason))


def _write_target(conn: sqlite3.Connection, stores: _Stores, p: Planned, pack: str,
                  props: dict[str, Any] | None, seq: int, *, forked_from_id: str | None = None) -> None:
    """논리 대상 노드와 ``logical_targets`` 행. fork 사본은 ``forked_from_id``에 최초 원자료 id를 받는다."""
    item = p.item
    exists = conn.execute("SELECT 1 FROM graph_nodes WHERE node_id = ?", (item.logical_id,)).fetchone()
    if exists is None:
        assert props is not None
        _check_node(stores, item, pack, item.node_type, item.logical_id)
        stores.graph.upsert_node(item.node_type, item.logical_id, props, item.space)
        # 색인 실패를 묶음 전체의 되돌림으로 전파하는 문서 쓰기다(9.1절).
        stores.docs.write_version_node_doc(item.space, item.node_type, item.logical_id, props)
    conn.execute("INSERT INTO logical_targets (logical_id, pack_id, axis_kind, first_recorded_seq, forked_from_id) "
                 "VALUES (?, ?, ?, ?, ?)", (item.logical_id, pack, p.axis_kind, seq, forked_from_id))


def _endpoint(conn: sqlite3.Connection, to_id: str, pack: str, item: Item) -> tuple[str, str]:
    from opencrab.common.graph_identity import parse_properties_object

    row = conn.execute("SELECT node_type, space_id, properties FROM graph_nodes WHERE node_id = ?", (to_id,)).fetchone()
    owner = None
    if row is not None:
        try:
            owner = parse_properties_object(row[2]).get("pack_id")
        except Exception:  # noqa: BLE001
            owner = None
    # 계획 단계의 ``check_endpoint``가 도착 종류를 이미 정했다. 여기서는 쓰기 시점의 노드와 소유를 다시 본다.
    if row is None or owner != pack:
        raise VersionWriteError("version_edge_endpoint_mismatch", item=item.index, version_id=item.version_id,
                                detail="an edge target must be a logical target or a content revision of the same pack")
    return str(row[0]), str(row[1])


def _recompute_digest(conn: sqlite3.Connection, content: InlineContent) -> str:
    """저장된 노드, 엣지, 원문 행으로 ``content_digest``를 다시 계산한다(#807 모델 3.1절)."""
    from opencrab.common.graph_identity import parse_properties_object

    node = conn.execute("SELECT node_type, properties FROM graph_nodes WHERE node_id = ?",
                        (content.content_id,)).fetchone()
    edges = [(str(r[0]), str(r[1]), parse_properties_object(r[2])) for r in conn.execute(
        "SELECT relation, to_id, properties FROM graph_edges WHERE from_id = ?", (content.content_id,))]
    texts = []
    for source_id in content.source_ids():
        row = conn.execute("SELECT text FROM doc_sources WHERE source_id = ?", (source_id,)).fetchone()
        texts.append(None if row is None else str(row[0]))
    if node is None or any(t is None for t in texts):
        return ""
    props = parse_properties_object(node[1])
    return vid.content_digest(str(node[0]), props, texts[0], texts[1:], edges)


def _write_content_node(conn: sqlite3.Connection, stores: _Stores, p: Planned, pack: str) -> None:
    """개정본 노드와 그 노드 문서. 묶음의 모든 개정본 노드를 엣지보다 먼저 쓴다."""
    item, content = p.item, p.item.content
    assert content is not None
    cid = content.content_id
    _check_node(stores, item, pack, content.node_type, cid)
    props = dict(content.properties)
    props["pack_id"] = pack
    stores.graph.upsert_node(content.node_type, cid, props, item.space)
    stores.docs.write_version_node_doc(item.space, content.node_type, cid, props)


def _check_edge(stores: _Stores, item: Item, pack: str, relation: str, to_type: str, to_space: str, to_id: str) -> None:
    from opencrab.grammar.validator import validate_edge
    from opencrab.pack.write_gate import edge_identity_conflict, identity_reject_message

    if not validate_edge(item.space, to_space, relation).valid:
        raise VersionWriteError("invalid_request", item=item.index, version_id=item.version_id,
                                detail=f"edge relation {relation!r} is not valid for the grammar")
    content = item.content
    assert content is not None
    cid = content.content_id
    reason = edge_identity_conflict(stores.graph, from_type=content.node_type, from_id=cid, relation=relation,
                                    to_type=to_type, to_id=to_id, pack_id=pack)
    if reason:
        raise VersionWriteError("version_owner_mismatch", item=item.index, version_id=item.version_id,
                                detail=identity_reject_message("edge", f"{cid}->{to_id}", reason))


def _check_sources(stores: _Stores, item: Item, pack: str, ids: list[str]) -> None:
    from opencrab.pack.write_gate import identity_reject_message, source_identity_conflict

    for source_id in ids:
        reason = source_identity_conflict(stores.docs, stores.vec, source_id=source_id, pack_id=pack)
        if reason:
            raise VersionWriteError("version_owner_mismatch", item=item.index, version_id=item.version_id,
                                    detail=identity_reject_message("source", source_id, reason))


def _write_content(conn: sqlite3.Connection, stores: _Stores, p: Planned, pack: str, seq: int,
                   vectors: list[list[float]]) -> None:
    """개정본의 엣지, 벡터, 원문과 판본 구성 행."""
    item, content = p.item, p.item.content
    assert content is not None
    cid = content.content_id
    for relation, to_id, eprops in sorted(content.edges, key=lambda e: (e[0].encode(), e[1].encode())):
        to_type, to_space = _endpoint(conn, to_id, pack, item)
        _check_edge(stores, item, pack, relation, to_type, to_space, to_id)
        stores.graph.upsert_edge(content.node_type, cid, relation, to_type, to_id, {**eprops, "pack_id": pack})
    ids, texts = content.source_ids(), content.texts()
    _check_sources(stores, item, pack, ids)
    metas = [{"pack_id": pack, "content_id": cid, "role": "body" if n == 0 else "chunk", "ordinal": n}
             for n in range(len(ids))]
    # A fork and a migration copy stored vectors. A new vector was checked when it was made.
    stores.vec.upsert_precomputed(texts, metas, ids, vectors, copied=True)
    for source_id, text, meta in zip(ids, texts, metas):
        stores.docs.upsert_source(source_id, text, meta)
    if _recompute_digest(conn, content) != content.content_digest:
        raise VersionWriteError("version_digest_mismatch", item=item.index, version_id=item.version_id,
                                detail="stored rows do not reproduce the content digest")
    conn.execute("INSERT INTO content_revisions (content_id, version_id, content_digest, body_digest, "
                 "first_recorded_seq) VALUES (?, ?, ?, ?, ?)",
                 (cid, item.version_id, content.content_digest, content.body_digest, seq))
    conn.executemany(
        "INSERT INTO content_sources (content_id, ordinal, role, source_id, text_digest) VALUES (?, ?, ?, ?, ?)",
        [(cid, n, meta["role"], sid, vid.text_digest(text)) for n, (sid, text, meta) in enumerate(zip(ids, texts, metas))],
    )


_STATE_INSERT = (
    "INSERT INTO version_states (version_id, recorded_from_seq, recorded_to_seq, state_digest, attrs, "
    + ", ".join(vid.STATE_COLUMNS) + ") VALUES (?, ?, NULL, ?, ?, " + ", ".join("?" * len(vid.STATE_COLUMNS)) + ")"
)


def _write_state(conn: sqlite3.Connection, p: Planned, seq: int) -> None:
    item = p.item
    conn.execute("UPDATE version_states SET recorded_to_seq = ? WHERE version_id = ? AND recorded_to_seq IS NULL",
                 (seq, item.version_id))
    if item.op == "retract":
        return
    assert p.row is not None
    attrs = json.dumps(p.attrs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    conn.execute(_STATE_INSERT, (item.version_id, seq, p.state_digest, attrs,
                                 *(p.row[col] for col in vid.STATE_COLUMNS)))
    conn.executemany(
        "INSERT INTO state_evidence (version_id, recorded_from_seq, purpose, ordinal, source_id, offset_bytes, "
        "length_bytes) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(item.version_id, seq, e["purpose"], e["ordinal"], e["source_id"], e["offset_bytes"], e["length_bytes"])
         for e in p.evidence],
    )


def overlapping_versions(conn: sqlite3.Connection, unit: tuple[str, str, str, str]) -> list[str]:
    """중첩 금지 단위 하나의 현재 상태 확정 중첩(#807 모델 9절)."""
    rows = conn.execute(
        "SELECT s.version_id, s.core_from_us, s.core_to_us FROM version_states s "
        "JOIN versions v ON v.version_id = s.version_id WHERE v.logical_id = ? AND v.jurisdiction = ? "
        "AND v.source_key = ? AND v.parallel_key = ? AND s.recorded_to_seq IS NULL "
        "AND s.core_from_us IS NOT NULL ORDER BY s.core_from_us, s.version_id", unit,
    ).fetchall()
    found: list[str] = []
    max_end = None
    for version_id, start, end in rows:
        if max_end is not None and max_end > start:
            found.append(str(version_id))
        max_end = end if max_end is None else max(max_end, end)
    return found


def _iso(us: int) -> str:
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=us)).isoformat().replace("+00:00", "Z")


def _trigger_name(exc: BaseException) -> str | None:
    """보호 트리거의 거부를 찾는다. 저장소가 감싼 예외도 원인 사슬을 따라 본다."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, sqlite3.DatabaseError):
            name = trigger_error_name(cur)
            if name is not None:
                return name
        cur = cur.__cause__ or cur.__context__
    return None


def embedding_texts(batch: Batch) -> dict[str, list[str]]:
    """개정본마다 임베딩할 글. 묶음 안의 같은 개정본은 한 번만 낸다."""
    out: dict[str, list[str]] = {}
    for item in batch.items:
        if item.content is not None and item.content.content_id not in out:
            out[item.content.content_id] = item.content.texts()
    return out


def _embed(batch: Batch, vec: Any, copies: dict[str, list[float]] | None = None) -> dict[str, list[list[float]]]:
    out: dict[str, list[list[float]]] = {}
    for content_id, texts in embedding_texts(batch).items():
        if not copies:
            out[content_id] = vec.prepare_upsert_vectors(texts)
            continue
        missing = [text for text in texts if text not in copies]
        fresh = iter(vec.prepare_upsert_vectors(missing) if missing else [])
        out[content_id] = [copies[t] if t in copies else next(fresh) for t in texts]
    return out


def _preview_owners(planner: _Planner, stores: _Stores, p: Planned) -> None:
    """실제로 새로 쓸 노드와 엣지, 원문만 대조한다."""
    item, pack = p.item, planner.pack
    if p.new_target and item.logical_id in planner.target_props:
        _check_node(stores, item, pack, item.node_type, item.logical_id)
    if not p.new_content:
        return
    content = item.content
    assert content is not None
    _check_node(stores, item, pack, content.node_type, content.content_id)
    for relation, to_id, _ in sorted(content.edges, key=lambda e: (e[0].encode(), e[1].encode())):
        # 쓰기는 묶음의 노드를 모두 만든 뒤에 엣지를 쓴다.
        if to_id in planner.batch_targets:
            target = planner.batch_targets[to_id]
            to_type, to_space = target.node_type, target.space
        elif to_id in planner.inline:
            parent, revision = planner.inline[to_id]
            to_type, to_space = revision.node_type, parent.space
        else:
            to_type, to_space = _endpoint(planner.conn, to_id, pack, item)
        _check_edge(stores, item, pack, relation, to_type, to_space, to_id)
    _check_sources(stores, item, pack, content.source_ids())


def _dry_run(conn: sqlite3.Connection, batch: Batch, principal: Any, channel: str = "loader",
             *, stores: _Stores | None = None, savepoint: Callable[[], AbstractContextManager] = nullcontext) -> dict[str, Any]:
    """이관은 옛 행의 소유를 따로 검사하므로 저장소를 넘기지 않는다."""
    planner = _Planner(conn, batch, principal, channel)
    items = []
    for item in batch.items:
        entry: dict[str, Any] = {"item": item.index, "version_id": item.version_id, "content_id": item.content_id}
        try:
            planned = planner.plan(item)
            if stores is not None and planned.result not in (*REFUSALS, "unchanged"):
                # PostgreSQL은 조회 오류를 소유 거부로 바꿔도 저장점으로 돌아가야 다음 항목을 읽을 수 있다.
                with savepoint():
                    _preview_owners(planner, stores, planned)
            entry["state"] = public_state(planned.state)
            entry["result"] = planned.result
        except VersionWriteError as exc:
            entry["result"] = exc.error
            entry["detail"] = exc.detail
            if exc.error == "version_owner_mismatch":
                if stores is not None:
                    entry.update(exc.payload())
            else:
                # 상태는 이 팩의 판본과 미등록 판본에만 낸다.
                owner = conn.execute("SELECT pack_id FROM versions WHERE version_id = ?", (item.version_id,)).fetchone()
                if owner is None or owner[0] == batch.pack_id:
                    entry["state"] = public_state(read_state(conn, item.version_id, planner.epoch))
        items.append(entry)
    return {"dry_run": True, "epoch": planner.epoch, "items": items, **_warned(planner)}


def _warned(planner: _Planner) -> dict[str, list[str]]:
    warnings = list(planner.warnings)
    warnings.extend(f"{edge}: {text}" for edge, text in causal.fold_warnings(planner.causal_warnings))
    return {"warnings": warnings} if warnings else {}


def start_incarnation(pack_id: str, *, graph: Any, docs: Any, vec: Any, sql: Any) -> str | int:
    """묶음 여럿을 쓰는 호출이 시작할 때의 팩 세대(#1001). 모든 ``record_versions``에 그대로 넘긴다.

    팩이 없거나 저장소가 판본 쓰기를 받지 않으면 빈 문자열이다. 어느 세대와도 같지 않으므로 그 뒤에 생긴
    팩에도 쓰지 않는다. 거부의 이유는 첫 ``record_versions``가 지금의 순서대로 알린다. 인가도 거기서 한다.
    """
    from opencrab.pack.ownership import PackNotFoundError
    from opencrab.versions import pg_delete

    try:
        if pg_delete.applies(graph):
            from opencrab.versions import pg_write

            with pg_write.transaction(pg_write.stores_for_call(graph, docs, vec, sql), preview=True) as db:
                return pg_write.incarnation(db, pack_id)
        return _shared_file(graph, docs, vec, sql).pack_incarnation(pack_id) or ""
    except (VersionWriteError, PackNotFoundError, RuntimeError):  # 단일 SQLite는 없는 팩에 RuntimeError를 낸다.
        return ""


def require_incarnation(found: str | int, expected: str | int | None) -> None:
    """``expected``가 있으면 읽은 세대가 그 값이어야 한다(#1001)."""
    if expected is not None and found != expected:
        from opencrab.stores._single_file import PackWriteRejectedError

        raise PackWriteRejectedError("the pack was made again after the call started")


def record_versions(batch: Any, *, graph: Any, docs: Any, vec: Any, sql: Any, principal: Any,
                    channel: str, hybrid: Any = None, loader_build: Any = None,
                    migration: Any = None, expected_incarnation: str | int | None = None) -> dict[str, Any]:
    """판본 묶음 하나를 쓴다. 거부는 ``VersionWriteError``다(#808 계약 14절).

    ``loader_build``는 by-pack 적재기(채널 ``loader``)만 넘긴다(#848). 검증된 빌드 식별
    (``loader_build.LoaderBuild``)이다. 쓰기 트랜잭션 안에서 팩의 빌드 기록과 대조하고 이 빌드로 둔다.
    모든 항목이 ``unchanged``이어도 기록 갱신은 확정한다. ``dry_run``은 대조만 한다.
    ``expected_incarnation``은 묶음 여럿을 쓰는 호출이 넘기는 ``start_incarnation``의 값이다. 지금 팩의 세대가
    다르면 ``PackWriteRejectedError``다.
    """
    if channel not in CHANNELS:
        raise ValueError(f"unsupported channel: {channel!r}")
    if loader_build is not None and channel != "loader":
        raise ValueError("loader_build is only for the loader channel")
    parsed = parse_batch(batch, stored_form=getattr(graph, "stored_form", None), stores=(graph, docs, vec))
    if migration is not None and (loader_build is None or parsed.dry_run):
        raise _unavailable("migration requires an approved loader build")
    from opencrab.versions import pg_delete

    if pg_delete.applies(graph):
        # #882: PostgreSQL은 판본을 설치한 저장소에서만 쓴다. 설치 판정과 저장소 결속은 ``pg_write``가 한다.
        if migration is not None:
            raise _unavailable("version migration needs the single SQLite store")
        from opencrab.versions import pg_write

        return pg_write.record(parsed, graph=graph, docs=docs, vec=vec, sql=sql, principal=principal,
                               channel=channel, hybrid=hybrid, loader_build=loader_build,
                               expected_incarnation=expected_incarnation)
    shared = _shared_file(graph, docs, vec, sql)
    from opencrab.pack.write_gate import authorize

    conn = shared.connection()
    if parsed.dry_run and shared.in_unit_of_work:
        raise _unavailable("dry_run reads outside a write transaction")
    # 별도 엔진 연결에서 인가하면 소유자가 바뀐 뒤의 빌드와 판본 상태가 섞인다.
    # 읽기와 쓰기 모두 인가, 세대, 빌드와 미리보기를 같은 시점에서 판정한다.
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise _unavailable("version writes need foreign key enforcement")
    with shared.read_transaction() as snapshot:
        authorize(sql, principal, parsed.pack_id, snapshot=snapshot)
        require_enabled(snapshot)
        incarnation = shared.pack_incarnation(parsed.pack_id, snapshot=snapshot)
        if incarnation is None:
            raise _unavailable("the single SQLite store has no pack incarnation")
        require_incarnation(incarnation, expected_incarnation)
        if loader_build is not None:
            loader_builds.check(snapshot, parsed.pack_id, loader_build)
        if parsed.dry_run:
            views = _Stores(graph.read_view(snapshot), docs.read_view(snapshot), vec.read_view(snapshot), sql)
            return _dry_run(snapshot, parsed, principal, channel, stores=views)
        copies = None
        if migration:
            old = migration.check(snapshot, parsed, principal)
            copies = old.copies(snapshot, (text for item in parsed.items for text in item.content.texts()))
    # 임베딩 전 교체는 여기서, 임베딩 중 교체는 쓰기 트랜잭션의 validate_pack_writes에서 막는다.
    if shared.pack_incarnation(parsed.pack_id) != incarnation:
        from opencrab.stores._single_file import PackWriteRejectedError

        raise PackWriteRejectedError("pack incarnation changed during authorization")
    vectors = _embed(parsed, vec, copies) if migration else _embed(parsed, vec)
    from opencrab.stores.sql_store import shared_write_unit

    stores = _Stores(graph, docs, vec, sql)
    current: list[Item | None] = [None]
    try:
        with shared_write_unit(sql, safe_log=True) as wconn:
            shared.validate_pack_writes({parsed.pack_id: incarnation})
            shared._uow.requested_pack = parsed.pack_id
            authorize(sql, principal, parsed.pack_id)
            require_enabled(wconn)
            shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
            old = migration.check(wconn, parsed, principal) if migration else None
            if loader_build is not None:
                loader_builds.claim(wconn, parsed.pack_id, loader_build)
            result = _write(wconn, parsed, stores, principal, channel, vectors, current)
            if old is not None:
                old.finish(wconn, stores)
                if any(old.counts.values()):
                    record_pack_write(sql, parsed.pack_id, ingested=False)
                for source_id in old.sources:
                    migration.sources.pop(source_id)
    except VersionWriteError:
        raise
    except Exception as exc:
        name = _trigger_name(exc)
        if name is None:
            raise
        item = current[0]
        raise VersionWriteError(name, item=None if item is None else item.index,
                                version_id=None if item is None else item.version_id,
                                detail="a protection rule rejected the write") from exc
    if result.get("seq") is not None and hybrid is not None:
        try:
            hybrid.invalidate_bm25_cache()
        except Exception:  # noqa: BLE001 -- 다음 질의의 재구축이 회복한다(9.4절).
            pass
    return result


def _write(conn: sqlite3.Connection, batch: Batch, stores: _Stores, principal: Any, channel: str,
           vectors: dict[str, list[list[float]]], current: list[Item | None]) -> dict[str, Any]:
    planner = _Planner(conn, batch, principal, channel)
    plans: list[Planned] = []
    for item in batch.items:
        current[0] = item
        planned = planner.plan(item)
        if planned.result in REFUSALS:
            raise _refusal(planned)
        plans.append(planned)
    current[0] = None
    items_out = [{"item": p.item.index, "version_id": p.item.version_id, "content_id": p.item.content_id,
                  "result": p.result} for p in plans]
    changing = [p for p in plans if p.result != "unchanged"]
    if not changing:
        return {"epoch": planner.epoch, "seq": None, "recorded_at": None, "items": items_out,
                **_warned(planner)}
    seq = planner.last_seq + 1
    conn.execute("UPDATE record_clock SET last_seq = ? WHERE id = 1", (seq,))
    pack = batch.pack_id

    def utf8(value: str) -> bytes:
        return value.encode("utf-8")

    for p in sorted((p for p in changing if p.new_target), key=lambda p: utf8(p.item.logical_id)):
        if conn.execute("SELECT 1 FROM logical_targets WHERE logical_id = ?", (p.item.logical_id,)).fetchone():
            continue
        current[0] = p.item
        _write_target(conn, stores, p, pack, planner.target_props.get(p.item.logical_id), seq)
    for p in sorted((p for p in changing if p.new_unit), key=lambda p: (utf8(p.item.logical_id),
                                                                         utf8(p.item.jurisdiction))):
        if conn.execute("SELECT 1 FROM result_units WHERE logical_id = ? AND jurisdiction = ?",
                        (p.item.logical_id, p.item.jurisdiction)).fetchone():
            continue
        current[0] = p.item
        conn.execute("INSERT INTO result_units (logical_id, jurisdiction, time_zone) VALUES (?, ?, ?)",
                     (p.item.logical_id, p.item.jurisdiction, p.unit_zone))
    for p in sorted((p for p in changing if p.new_version), key=lambda p: utf8(p.item.version_id)):
        current[0] = p.item
        it = p.item
        conn.execute("INSERT INTO versions (version_id, logical_id, pack_id, jurisdiction, source_key, parallel_key, "
                     "version_key, first_recorded_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (it.version_id, it.logical_id, pack, it.jurisdiction, it.source_key, it.parallel_key,
                      it.version_key, seq))
    new_contents = sorted((p for p in changing if p.new_content), key=lambda p: utf8(p.item.content_id or ""))
    # 모든 새 개정본 노드를 엣지보다 먼저 쓴다. 같은 묶음의 개정본을 가리키는 엣지가 id 순서와 무관하다.
    for p in new_contents:
        current[0] = p.item
        _write_content_node(conn, stores, p, pack)
    for p in new_contents:
        current[0] = p.item
        _write_content(conn, stores, p, pack, seq, vectors[p.item.content_id or ""])
    for p in sorted(changing, key=lambda p: utf8(p.item.version_id)):
        current[0] = p.item
        _write_state(conn, p, seq)
    units: dict[tuple[str, str, str, str], Item] = {}
    for p in changing:
        if p.axis_kind == "valid":
            units.setdefault(p.item.overlap_unit, p.item)
    for unit, item in sorted(units.items(), key=lambda kv: kv[1].index):
        found = overlapping_versions(conn, unit)
        if found:
            raise VersionWriteError("version_period_overlap", item=item.index, version_id=found[0],
                                    detail="current versions of one unit overlap in their certain period")
    current[0] = None
    _epoch, _seq, last_us = _clock(conn)
    recorded_us = max(time.time_ns() // 1000, last_us + 1)
    conn.execute("UPDATE record_clock SET last_recorded_us = ? WHERE id = 1", (recorded_us,))
    user = getattr(principal, "user_id", None)
    conn.execute("INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) VALUES (?, ?, ?, ?)",
                 (seq, recorded_us, user, channel))
    record_pack_write(stores.sql, pack, ingested=True)
    if _before_commit_hook is not None:
        _before_commit_hook(conn)
    return {"epoch": planner.epoch, "seq": seq, "recorded_at": _iso(recorded_us), "items": items_out,
            **_warned(planner)}
