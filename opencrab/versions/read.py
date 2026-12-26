"""판본 읽기의 세 모드(#809 계약 5절~9절).

한 호출은 읽기 트랜잭션 하나에서 좌표, 팩 범위와 digest, ``total``, 페이지, 확장을 읽는다. 거르기와
키셋은 질의의 ``WHERE``에 둔다. ``as_of``의 상태 판정만 질의가 고른 결과 단위를 읽은 뒤 파이썬
형태의 판정 함수가 한다(9.4절).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.grammar import causal
from opencrab.grammar.manifest import node_space
from opencrab.stores._graph_common import decode_properties
from opencrab.versions import coords, judge, read_sql, read_tx
from opencrab.versions import cursor as vcursor
from opencrab.versions.coords import ReadError
from opencrab.versions.judge import Bound
from opencrab.versions.read_args import Request
from opencrab.versions.timevalue import DATE_PRECISIONS

LOCATOR_VERSION = "1"  # ``ontology_get_source_range``의 locator 판과 같다
_ID_KEYS = ("row", "version_id", "logical_id", "pack_id", "jurisdiction", "source_key", "parallel_key",
            "version_key", "content_id", "body_digest", "node_type", "body_locator", "source_locator",
            "predecessor_version_id", "to_id", "to_type", "relation", "arrival_jurisdiction", "version_ref",
            "time_zone", "source_id")


# ---------------------------------------------------------------------------
# 정렬 키
# ---------------------------------------------------------------------------


class Rev:
    """내림차순 자리. 비교를 뒤집는다."""

    __slots__ = ("v",)

    def __init__(self, v: Any) -> None:
        self.v = v

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Rev) and self.v == other.v

    def __lt__(self, other: Rev) -> bool:
        return other.v < self.v

    def __le__(self, other: Rev) -> bool:
        return other.v <= self.v

    def __gt__(self, other: Rev) -> bool:
        return other.v > self.v

    def __ge__(self, other: Rev) -> bool:
        return other.v >= self.v

    def __hash__(self) -> int:
        return hash(self.v)


def _sk(value: Any) -> Any:
    """키 원소 하나의 비교 값. 문자열은 UTF-8 바이트, ``None``은 같은 자리의 문자열보다 앞이다."""
    if value is None:
        return (0, b"")
    if isinstance(value, str):
        return (1, value.encode("utf-8"))
    return (1, value)


def _cmp_key(key: list[Any], rev: int = 0) -> tuple:
    """행 키를 비교 튜플로 바꾼다. 앞 ``rev`` 자리는 뒤집는다."""
    return tuple(Rev(_sk(v)) if i < rev else _sk(v) for i, v in enumerate(key))


# ---------------------------------------------------------------------------
# 판본 행 읽기
# ---------------------------------------------------------------------------

_V = ("version_id", "logical_id", "pack_id", "jurisdiction", "source_key", "parallel_key", "version_key",
      "first_recorded_seq")
_S = ("recorded_from_seq", "recorded_to_seq", "content_id", "never_effective",
      "valid_from_kind", "valid_from_us", "valid_from_hi_us", "valid_from_precision", "valid_from_original",
      "valid_to_kind", "valid_to_us", "valid_to_hi_us", "valid_to_precision", "valid_to_original",
      "end_kind", "basis_kind", "event_kind", "event_us", "event_end_us", "event_precision", "event_original",
      "predecessor_version_id", "attrs")
_X = ("body_digest", "node_type", "body_source_id", "body_text_digest", "from_us", "to_us", "first_us",
      "axis_kind", "has_condition", "closed_at_from", "reopened")
COLUMNS = _V + _S + _X


def open_at(alias: str, b: str = ":b") -> str:
    return f"{alias}.recorded_from_seq <= {b} AND ({alias}.recorded_to_seq IS NULL OR {alias}.recorded_to_seq > {b})"


def version_select(r: read_tx.Reader, driver: str = "v") -> str:
    """판본 상태 행 질의의 머리. ``driver``는 바깥 반복의 표다(``v`` 판본, ``s`` 상태).

    SQLite는 내부 조인 순서를 바꾼다. 기록 표가 작으면 그 표를 바깥에 두어 정렬 색인을 놓친다. 그래서
    SQLite에서는 ``CROSS JOIN``으로 쓴 순서를 고정한다(``Reader.fixed_join``).
    """
    t = r.table
    j = r.fixed_join
    if driver == "s":
        head = (f"FROM {t('version_states')} s "
                f"{j} {t('versions')} v ON v.version_id = s.version_id ")
    elif driver == "v":
        head = (f"FROM {t('versions')} v "
                f"{j} {t('version_states')} s ON s.version_id = v.version_id ")
    else:
        raise ValueError(f"unknown driver: {driver}")
    return (
        "SELECT " + ", ".join(f"v.{c}" for c in _V) + ", " + ", ".join(f"s.{c}" for c in _S)
        + ", cr.body_digest, n.node_type, cs.source_id, cs.text_digest, rf.recorded_us, rt.recorded_us, "
        "fr.recorded_us, t.axis_kind, "
        # 행별 존재 검사는 LIMIT 1 스칼라 부속 질의로 쓴다. EXISTS는 PostgreSQL이 해시 부속 계획으로 바꿔
        # 페이지마다 표 전체를 읽을 수 있다(Q-T18 계획 시험).
        f"CASE WHEN (SELECT 1 FROM {t('state_evidence')} ce WHERE ce.version_id = s.version_id "
        "AND ce.recorded_from_seq = s.recorded_from_seq AND ce.purpose = 'condition' LIMIT 1) IS NOT NULL "
        "THEN 1 ELSE 0 END, "
        f"CASE WHEN (SELECT 1 FROM {t('version_states')} ps WHERE ps.version_id = s.version_id "
        "AND ps.recorded_to_seq = s.recorded_from_seq LIMIT 1) IS NOT NULL THEN 1 ELSE 0 END, "
        f"CASE WHEN s.recorded_to_seq IS NOT NULL AND (SELECT 1 FROM {t('version_states')} ns "
        "WHERE ns.version_id = s.version_id AND ns.recorded_from_seq = s.recorded_to_seq LIMIT 1) IS NOT NULL "
        "THEN 1 ELSE 0 END "
        + head
        + f"{j} {t('logical_targets')} t ON t.logical_id = v.logical_id "
        f"{j} {t('content_revisions')} cr ON cr.content_id = s.content_id "
        f"{j} {t('record_tx')} rf ON rf.seq = s.recorded_from_seq "
        f"{j} {t('record_tx')} fr ON fr.seq = v.first_recorded_seq "
        f"LEFT JOIN {t('record_tx')} rt ON rt.seq = s.recorded_to_seq "
        f"LEFT JOIN {t('graph_nodes')} n ON n.node_id = s.content_id "
        f"LEFT JOIN {t('content_sources')} cs ON cs.content_id = s.content_id AND cs.ordinal = 0 "
    )


def as_record(row: tuple) -> dict[str, Any]:
    rec = dict(zip(COLUMNS, row, strict=True))
    rec["never_effective"] = bool(rec["never_effective"])
    for k in ("has_condition", "closed_at_from", "reopened"):
        rec[k] = bool(rec[k])
    raw = rec["attrs"]
    rec["attrs"] = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    return rec


def bound_of(rec: dict[str, Any], side: str) -> Bound:
    return Bound(rec[f"{side}_kind"], rec[f"{side}_us"], rec[f"{side}_hi_us"], rec[f"{side}_precision"],
                 rec[f"{side}_original"])


def bound_json(b: Bound | None) -> dict[str, Any] | None:
    if b is None or b.kind is None:
        return None
    return {"kind": b.kind, "at": coords.iso(b.us) if b.us is not None else None,
            "hi_at": coords.iso(b.hi_us) if b.hi_us is not None else None,
            "precision": b.precision, "original": b.original}


def _locator(source_id: str | None, pack_id: str, digest: str | None) -> dict[str, str] | None:
    if source_id is None or digest is None:
        return None
    return {"version": LOCATOR_VERSION, "source_id": source_id, "pack_id": pack_id, "source_digest": digest}


def version_item(rec: dict[str, Any], b: int) -> dict[str, Any]:
    """6.6절의 판본 항목. 기록 기간은 ``B`` 가림을 적용한다."""
    masked = rec["recorded_to_seq"] is not None and rec["recorded_to_seq"] > b
    to_seq = None if masked else rec["recorded_to_seq"]
    to_us = None if masked else rec["to_us"]
    attrs = rec["attrs"]
    event = None
    if rec["event_kind"] is not None:
        event = {"kind": rec["event_kind"],
                 "at": coords.iso(rec["event_us"]) if rec["event_us"] is not None else None,
                 "end_at": coords.iso(rec["event_end_us"]) if rec["event_end_us"] is not None else None,
                 "precision": rec["event_precision"], "original": rec["event_original"]}
    item: dict[str, Any] = {
        "version_id": rec["version_id"], "logical_id": rec["logical_id"], "pack_id": rec["pack_id"],
        "jurisdiction": rec["jurisdiction"], "source_key": rec["source_key"], "parallel_key": rec["parallel_key"],
        "version_key": rec["version_key"], "content_id": rec["content_id"], "body_digest": rec["body_digest"],
        "node_type": rec["node_type"],
        "body_locator": _locator(rec["body_source_id"], rec["pack_id"], rec["body_text_digest"]),
        "state": {
            "recorded": {"from": coords.iso(rec["from_us"]), "from_seq": rec["recorded_from_seq"],
                         "to": coords.iso(to_us) if to_us is not None else None, "to_seq": to_seq},
            "valid_from": bound_json(bound_of(rec, "valid_from")),
            "valid_to": bound_json(bound_of(rec, "valid_to")),
            "valid_to_inclusive": bool(attrs.get("valid_to_inclusive", False)),
            "end_kind": rec["end_kind"],
            "never_effective": rec["never_effective"],
            "event_at": event,
            "basis_kind": rec["basis_kind"],
            "predecessor_version_id": rec["predecessor_version_id"],
            "source_dates": attrs.get("source_dates"),
            "time_origin": attrs.get("time_origin"),
        },
    }
    if rec["has_condition"]:
        item["legal_applicability"] = "not_determined"
    return item


def state_kind(rec: dict[str, Any]) -> str:
    return judge.state_kind(rec["recorded_from_seq"], rec["first_recorded_seq"], rec["closed_at_from"])


def closed_by(rec: dict[str, Any], b: int) -> str | None:
    to = rec["recorded_to_seq"]
    if to is None or to > b:
        return None
    return "correction" if rec["reopened"] else "retraction"


# ---------------------------------------------------------------------------
# 호출 문맥
# ---------------------------------------------------------------------------


@dataclass
class Ctx:
    reader: read_tx.Reader
    req: Request
    args: dict[str, Any]
    epoch: str
    b: int
    known_at: str | None
    known_at_source: str
    query_us: int
    packs: list[str]
    digest: str
    window: dict[str, tuple[int, int]] | None = None
    valid_at: dict[str, Any] | None = None
    tzdata_version: str | None = None
    rng: tuple[int | None, int | None] | None = None
    total: int = 0
    unknown_total: int | None = None
    last: list[Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)

    def p(self, **extra: Any) -> dict[str, Any]:
        out = dict(self.params)
        out.update(extra)
        return out


def _clock(r: read_tx.Reader) -> tuple[str, int, int]:
    t = r.table
    row = r.one("clock", f"SELECT c.epoch, x.seq, x.recorded_us FROM {t('record_clock')} c, {t('record_tx')} x "
                f"WHERE c.id = 1 AND x.seq = (SELECT max(seq) FROM {t('record_tx')})")
    if row is None:
        raise ReadError(read_tx.UNAVAILABLE, "version writes are not enabled in this store")
    return str(row[0]), int(row[1]), int(row[2])


def _pack_rows(r: read_tx.Reader, principal: Any) -> dict[str, tuple[Any, Any]]:
    inc = "incarnation" if r.incarnation else "NULL"
    gen = "member_gen" if r.member_gen else "NULL"
    rows = r.rows("packs", f"SELECT pack_id, {inc}, {gen} FROM {r.table('packs')} "
                  "WHERE status = 'ready' AND (owner_id = :uid OR visibility <> 'private')",
                  {"uid": getattr(principal, "user_id", None)})
    return {str(p): (i, g) for p, i, g in rows}


def _effective(readable: dict[str, tuple[Any, Any]], args: dict[str, Any]) -> list[str]:
    """5.4절. ``ontology_query``와 같은 요청 해석이다."""
    from opencrab.pack.read_scope import narrow
    from opencrab.services.pack_selection import family_members

    scope = frozenset(readable)
    family = args.get("pack_family")
    members = family_members(scope, family) if family is not None else []
    requested = list(args.get("pack_ids") or []) + members
    if family is not None and not requested:
        return []
    effective, _dropped = narrow(scope, requested)
    return sorted(effective, key=lambda p: p.encode("utf-8"))


def _resolve_known(r: read_tx.Reader, args: dict[str, Any], epoch: str, h: int, now_r: int) -> tuple[int, str | None, str]:
    t = r.table
    if "known_at" in args:
        k = coords.parse_known_at(args["known_at"])
        if k > now_r:
            raise ReadError("known_at_in_future", "known_at is after the current record time")
        row = r.one("known_at", f"SELECT max(seq) FROM {t('record_tx')} WHERE recorded_us <= :k", {"k": k})
        return int(row[0]) if row and row[0] is not None else 0, coords.iso(k), "given"
    if "known_seq" in args:
        if args["epoch"] != epoch:
            raise ReadError("epoch_mismatch", "epoch differs from the store record line")
        seq = int(args["known_seq"])
        if seq > h:
            raise ReadError("known_seq_in_future", "known_seq is after the current record boundary")
        if seq == 0:
            return 0, None, "seq"
        row = r.one("known_seq", f"SELECT recorded_us FROM {t('record_tx')} WHERE seq = :s", {"s": seq})
        assert row is not None
        return seq, coords.iso(int(row[0])), "seq"
    return h, coords.iso(now_r), "current"


def _begin(r: read_tx.Reader, req: Request, principal: Any) -> Ctx:
    """첫 페이지와 뒤 페이지의 공통 선행 조회(5.3절, 9.2절)."""
    # 5.3절 1번: 트랜잭션을 연 뒤 다른 조회보다 먼저 질의 시작 서버 시각을 정한다.
    started_us = coords.now_us()
    epoch, h, h_us = _clock(r)
    readable = _pack_rows(r, principal)
    cur = req.cursor
    args = cur["args"] if cur is not None else req.args
    packs = _effective(readable, args)
    digest = vcursor.pack_digest([(p, *readable[p]) for p in packs])
    read_tx.phase("scope")
    if cur is not None:
        if cur["epoch"] != epoch:
            raise ReadError("cursor_stale", "epoch_changed")
        if cur["digest"] != digest:
            raise ReadError("cursor_stale", "pack_changed")
        ctx = Ctx(r, req, args, epoch, int(cur["known_seq"]), cur["known_at"], cur["known_at_source"],
                  int(cur["query_started_us"]), packs, digest, total=int(cur["total"]),
                  unknown_total=cur["unknown_total"], last=list(cur["last"]))
        ctx.window = {k: (int(v[0]), int(v[1])) for k, v in cur["window"].items()} if cur["window"] else None
        ctx.valid_at = cur["valid_at"]
        ctx.tzdata_version = cur["tzdata_version"]
        ctx.rng = tuple(cur["range"]) if cur["range"] is not None else None  # type: ignore[assignment]
    else:
        query_us = started_us
        now_r = max(query_us, h_us)
        b, known_at, source = _resolve_known(r, args, epoch, h, now_r)
        ctx = Ctx(r, req, args, epoch, b, known_at, source, query_us, packs, digest)
    ctx.params = {"b": ctx.b}
    _scope_sql(ctx)  # 범위 인자를 미리 채워 ctx.p() 사본에도 들어가게 한다.
    return ctx


def _scope_sql(ctx: Ctx, alias: str = "v", *, source_keys: bool = True, logical_ids: bool = True) -> str:
    """팩 범위, 출처 한정, 대상 한정. 빈 범위는 호출자가 먼저 거른다."""
    r = ctx.reader
    parts = [r.in_array(f"{alias}.pack_id", "packs", ctx.packs, ctx.params)]
    if source_keys and ctx.args.get("source_keys"):
        parts.append(r.in_array(f"{alias}.source_key", "source_keys", ctx.args["source_keys"], ctx.params))
    if logical_ids and ctx.args.get("logical_ids"):
        parts.append(r.in_array(f"{alias}.logical_id", "logical_ids", ctx.args["logical_ids"], ctx.params))
    return " AND ".join(parts)


# ---------------------------------------------------------------------------
# 응답
# ---------------------------------------------------------------------------


def _common(ctx: Ctx, mode: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "mode": mode, "epoch": ctx.epoch, "known_seq": ctx.b, "known_at": ctx.known_at,
        "known_at_source": ctx.known_at_source, "query_started_at": coords.iso(ctx.query_us),
    }
    if "known_at" in ctx.args:
        out["known_at_original"] = ctx.args["known_at"]
    if mode == "as_of":
        va = dict(ctx.valid_at) if ctx.valid_at is not None else None
        out["valid_at_source"] = va.pop("source") if va is not None else "window"
        out["valid_at"] = va
        out["valid_window"] = coords.window_json(ctx.window) if ctx.window else None
    if mode in ("as_of", "timeline"):
        out["tzdata_version"] = ctx.tzdata_version
    return out


def _cursor_payload(ctx: Ctx, mode: str, last: list[Any]) -> str:
    return vcursor.encode({
        "mode": mode, "args": ctx.args, "epoch": ctx.epoch, "known_seq": ctx.b, "known_at": ctx.known_at,
        "known_at_source": ctx.known_at_source, "query_started_us": ctx.query_us, "valid_at": ctx.valid_at,
        "window": {k: [v[0], v[1]] for k, v in ctx.window.items()} if ctx.window else None,
        "tzdata_version": ctx.tzdata_version, "range": list(ctx.rng) if ctx.rng is not None else None,
        "digest": ctx.digest, "total": ctx.total, "unknown_total": ctx.unknown_total, "last": last,
    })


def _cap_row(row: dict[str, Any]) -> dict[str, Any]:
    from opencrab.services import result_caps

    cuts: list[dict[str, Any]] = []
    capped, changed = result_caps._cap(row, [], result_caps.QUERY_FIELD_CHAR_LIMIT, cuts, skip_keys=_ID_KEYS)
    if changed:
        capped = dict(capped)
        capped["truncation"] = {"limit_chars": result_caps.QUERY_FIELD_CHAR_LIMIT, "fields": cuts}
    return capped


def _finish(ctx: Ctx, mode: str, page: list[tuple[list[Any], dict[str, Any]]], more: bool) -> dict[str, Any]:
    """행 목록에 응답 예산을 적용하고 커서를 만든다(9.5절)."""
    from opencrab.services import result_caps

    def build(k: int, truncated: bool) -> dict[str, Any]:
        resp = _common(ctx, mode)
        resp["items"] = [row for _key, row in page[:k]]
        resp["total"] = ctx.total
        if mode == "timeline":
            resp["unknown_total"] = ctx.unknown_total
        cont = more or k < len(page)
        resp["next_cursor"] = _cursor_payload(ctx, mode, page[k - 1][0]) if cont and k > 0 else None
        resp["page_truncated"] = truncated
        return resp

    def sink(k: int) -> None:
        if ctx.reader.key_sink is not None:
            ctx.reader.key_sink.extend(list(key) for key, _row in page[:k])

    budget = result_caps.QUERY_RESPONSE_CHAR_BUDGET
    full = build(len(page), False)
    if result_caps._wire_length(full) <= budget:
        sink(len(page))
        return full
    lo, hi = 0, len(page) - 1  # 예산 안에 드는 가장 큰 k
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if result_caps._wire_length(build(mid, True)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    if lo == 0:
        # 오류 모양은 이 도구의 다른 오류와 같다(13절).
        return {"error": ErrorName("response_too_large"), "detail": "one row does not fit the response budget"}
    sink(lo)
    return build(lo, True)


# ---------------------------------------------------------------------------
# as_of
# ---------------------------------------------------------------------------


def _zones_sql(ctx: Ctx, *, source_keys: bool, logical_ids: bool) -> list[str]:
    t = ctx.reader.table
    rows = ctx.reader.rows(
        "zones",
        f"SELECT DISTINCT ru.time_zone FROM {t('versions')} v "
        f"JOIN {t('logical_targets')} lt ON lt.logical_id = v.logical_id "
        f"JOIN {t('result_units')} ru ON ru.logical_id = v.logical_id AND ru.jurisdiction = v.jurisdiction "
        f"WHERE lt.axis_kind = 'valid' AND v.first_recorded_seq <= :b AND "
        + _scope_sql(ctx, source_keys=source_keys, logical_ids=logical_ids),
        ctx.p(),
    )
    return sorted({str(z[0]) if z[0] is not None else "" for z in rows}, key=lambda z: z.encode("utf-8"))


def _as_of_coords(ctx: Ctx) -> None:
    """유효 좌표와 사전(5.3절 3번). 첫 페이지에서 한 번 정한다."""
    valid = coords.parse_valid_at(ctx.args.get("valid_at"), ctx.args.get("valid_window"), ctx.query_us)
    if valid.source == "window":
        ctx.valid_at = None
    elif valid.source == "current":
        ctx.valid_at = {"original": None, "precision": "microsecond", "at": coords.iso(ctx.query_us),
                        "source": "current"}
    else:
        assert valid.parsed is not None
        ctx.valid_at = {"original": valid.original, "precision": valid.precision,
                        "at": coords.iso(valid.fixed[0]) if valid.fixed else None, "source": "given"}
    if not ctx.packs:
        ctx.window = valid.given_window or ({"*": valid.fixed} if valid.fixed else {})
        if valid.is_date:
            ctx.tzdata_version = coords.zones().version()
        return
    if valid.is_date:
        zones = _zones_sql(ctx, source_keys=False, logical_ids=False)
        if "" in zones:
            raise ReadError("valid_window_zone_missing", "a result unit has no time zone")
        ctx.tzdata_version = coords.zones().version()
        ctx.window = coords.build_window(valid, zones)
        return
    if valid.given_window is not None and "*" not in valid.given_window:
        # 직접 읽는 결과 단위의 시간대만 미리 본다. 확장 도착은 판정할 때 본다(_judge_unit). 읽지 않는 관할의
        # 시간대를 요구하지 않는다(5.3절 3번).
        zones = _zones_sql(ctx, source_keys=True, logical_ids=True)
        if "" in zones:
            raise ReadError("valid_window_zone_missing", "a result unit has no time zone")
        coords.build_window(valid, zones)
    ctx.window = coords.build_window(valid, [])


def _unit_where(ctx: Ctx) -> str:
    t = ctx.reader.table
    return (
        f"FROM {t('versions')} v {ctx.reader.fixed_join} {t('logical_targets')} lt ON lt.logical_id = v.logical_id "
        "WHERE lt.axis_kind = 'valid' AND v.first_recorded_seq <= :b AND "
        + _scope_sql(ctx)
        + f" AND EXISTS (SELECT 1 FROM {t('version_states')} us WHERE us.version_id = v.version_id AND "
        + open_at("us") + ")"
    )


def _units_after(ctx: Ctx, start: tuple[str, str] | None, n: int, *, inclusive: bool) -> list[tuple[str, str]]:
    c = ctx.reader.collate
    where = _unit_where(ctx)
    params = ctx.p(n=n)
    if start is not None:
        where += " AND " + _keyset(["v.logical_id", "v.jurisdiction"], ["ul", "uj"], False, inclusive,
                                   [True, True], c)
        params.update(ul=start[0], uj=start[1])
    rows = ctx.reader.rows(
        "page:units",
        # 묶음 키와 정렬 키를 같은 대조 순서의 식으로 둔다. PostgreSQL이 C 대조 색인 순서로 묶게 한다.
        f"SELECT v.logical_id{c}, v.jurisdiction{c} {where} GROUP BY 1, 2 ORDER BY 1, 2 LIMIT :n", params)
    return [(str(a), str(b)) for a, b in rows]


def _unit_records(ctx: Ctx, logical_id: str, jurisdiction: str, *, source_keys: bool) -> list[dict[str, Any]]:
    params = ctx.p(l=logical_id, j=jurisdiction)
    rows = ctx.reader.rows(
        "page:unit_versions",
        version_select(ctx.reader) + "WHERE v.logical_id = :l AND v.jurisdiction = :j AND "
        "v.first_recorded_seq <= :b AND " + open_at("s") + " AND "
        + _scope_sql(ctx, source_keys=source_keys, logical_ids=False),
        params)
    recs = [as_record(r) for r in rows]
    return sorted(recs, key=lambda x: x["version_id"].encode("utf-8"))


def _zone_of(ctx: Ctx, logical_id: str, jurisdiction: str) -> str | None:
    row = ctx.reader.one("page:unit_zone",
                         f"SELECT time_zone FROM {ctx.reader.table('result_units')} "
                         "WHERE logical_id = :l AND jurisdiction = :j", {"l": logical_id, "j": jurisdiction})
    return None if row is None or row[0] is None else str(row[0])


def _judge_unit(ctx: Ctx, recs: list[dict[str, Any]], zone: str | None) -> tuple[judge.UnitStatus, dict[str, judge.Judged]]:
    assert ctx.window is not None
    q = judge.window_for(ctx.window, zone)
    if q is None:
        raise ReadError("valid_window_zone_missing", "valid_window lacks a time zone of a result unit")
    judged = {}
    for rec in recs:
        start, end = bound_of(rec, "valid_from"), bound_of(rec, "valid_to")
        judged[rec["version_id"]] = judge.Judged(
            rec["version_id"], rec["source_key"], rec["parallel_key"], rec["body_digest"], start, end,
            rec["end_kind"], rec["never_effective"], rec["has_condition"],
            judge.classify(rec["never_effective"], start, end, q[0], q[1]))
    return judge.unit_status(judged.values()), judged


def _evidence(ctx: Ctx, version_id: str, from_seq: int, purposes: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    t = ctx.reader.table
    c = ctx.reader.collate
    params = {"vid": version_id, "fs": from_seq}
    cond = ""
    if purposes is not None:
        cond = " AND se.purpose IN (" + ", ".join(f"'{p}'" for p in purposes) + ")"
    rows = ctx.reader.rows(
        "page:evidence",
        "SELECT se.purpose, se.ordinal, se.source_id, cs.text_digest, ev.pack_id, se.offset_bytes, "
        f"se.length_bytes FROM {t('state_evidence')} se "
        f"JOIN {t('content_sources')} cs ON cs.source_id = se.source_id "
        f"JOIN {t('content_revisions')} ecr ON ecr.content_id = cs.content_id "
        f"JOIN {t('versions')} ev ON ev.version_id = ecr.version_id "
        f"WHERE se.version_id = :vid AND se.recorded_from_seq = :fs{cond} "
        f"ORDER BY se.purpose{c}, se.ordinal", params)
    return [{"purpose": str(p), "ordinal": int(o), "source_id": str(s), "digest": str(d), "pack_id": str(pk),
             "offset_bytes": ob, "length_bytes": lb} for p, o, s, d, pk, ob, lb in rows]


def _evidence_row(rec: dict[str, Any], ev: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "row": "evidence", "version_id": rec["version_id"], "recorded_from_seq": rec["recorded_from_seq"],
        "purpose": ev["purpose"], "ordinal": ev["ordinal"],
        "source_locator": _locator(ev["source_id"], ev["pack_id"], ev["digest"]),
        "offset_bytes": ev["offset_bytes"], "length_bytes": ev["length_bytes"],
    }
    if ev["purpose"] == "end":
        row["end_kind"] = rec["end_kind"]
        row["decided"] = (rec["attrs"].get("source_dates") or {}).get("decided")
    return row


def _unit_row(logical_id: str, jurisdiction: str | None, status: str, **extra: Any) -> dict[str, Any]:
    row = {"row": "unit", "logical_id": logical_id, "jurisdiction": jurisdiction, "status": status,
           "reasons": [], "candidate_count": 0, "ended": None, "gap": None, "not_yet_effective": None,
           "integrity_warning": None, "time_zone": None}
    row.update(extra)
    return row


def _status_json(st: judge.UnitStatus) -> dict[str, Any]:
    def conv(d: dict[str, Any] | None) -> dict[str, Any] | None:
        if d is None:
            return None
        return {k: (bound_json(v) if isinstance(v, Bound) else v) for k, v in d.items()}

    return {"reasons": list(st.reasons), "candidate_count": len(st.candidates), "ended": conv(st.ended),
            "gap": conv(st.gap), "not_yet_effective": conv(st.not_yet_effective),
            "integrity_warning": st.integrity_warning}


def _unit_rows(ctx: Ctx, logical_id: str, jurisdiction: str) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    """결과 단위 하나의 행을 6.3절 키 순서로 낸다."""
    recs = _unit_records(ctx, logical_id, jurisdiction, source_keys=True)
    zone = _zone_of(ctx, logical_id, jurisdiction)
    st, _judged = _judge_unit(ctx, recs, zone)
    unit = [logical_id, jurisdiction]
    yield unit + [0], _unit_row(logical_id, jurisdiction, st.status, time_zone=zone, **_status_json(st))
    by_id = {r["version_id"]: r for r in recs}
    for vid in sorted(st.ending_versions, key=lambda v: v.encode("utf-8")):
        rec = by_id[vid]
        for ev in _evidence(ctx, vid, rec["recorded_from_seq"], ("end", "valid_to")):
            yield unit + [1, vid, ev["purpose"], ev["ordinal"]], _evidence_row(rec, ev)
    for cand in st.candidates:
        rec = by_id[cand.version_id]
        vid = cand.version_id
        row = {"row": "candidate", **version_item(rec, ctx.b), "inclusion": cand.cls.kind,
               "indeterminate_reason": cand.cls.reason}
        yield unit + [2, vid, 0], row
        for ev in _evidence(ctx, vid, rec["recorded_from_seq"]):
            yield unit + [2, vid, 1, ev["purpose"], ev["ordinal"]], _evidence_row(rec, ev)
        if ctx.args.get("expand") == "content_edges":
            for key, edge in _edge_rows(ctx, rec):
                yield unit + [2, vid, 2] + key, edge


# -- 확장(6.5절) --------------------------------------------------------------


def _node_in_scope(ctx: Ctx, node_id: str) -> tuple[str, str, str | None] | None:
    r = ctx.reader
    params: dict[str, Any] = {"nid": node_id}
    scope = r.node_scope("properties", "nscope", ctx.packs, params)
    row = r.one("page:node", f"SELECT node_type, node_id, space_id FROM {r.table('graph_nodes')} "
                f"WHERE node_id = :nid AND {scope}", params)
    return None if row is None else (str(row[0]), str(row[1]), node_space(row[2], str(row[0])))


def _target(ctx: Ctx, logical_id: str) -> str | None:
    r = ctx.reader
    params: dict[str, Any] = {"l": logical_id}
    cond = r.in_array("pack_id", "packs", ctx.packs, params)
    row = r.one("page:target", f"SELECT axis_kind FROM {r.table('logical_targets')} "
                f"WHERE logical_id = :l AND {cond}", params)
    return None if row is None else str(row[0])


def _units_of(ctx: Ctx, logical_id: str, *, source_keys: bool) -> list[str]:
    """직접 지정과 확장 도착의 결과 단위(6.4절). ``B``까지 기록된 판본의 관할이다. ``B``에 열린 상태가
    없는(철회된) 판본만 가진 관할도 들고, 그 단위는 ``not_recorded``로 판정된다."""
    c = ctx.reader.collate
    t = ctx.reader.table
    params = ctx.p(l=logical_id)
    rows = ctx.reader.rows(
        "page:target_units",
        f"SELECT v.jurisdiction FROM {t('versions')} v WHERE v.logical_id = :l "
        "AND v.first_recorded_seq <= :b AND "
        + _scope_sql(ctx, source_keys=source_keys, logical_ids=False)
        + f" GROUP BY v.jurisdiction ORDER BY v.jurisdiction{c}", params)
    return [str(x[0]) for x in rows]


def _edge_rows(ctx: Ctx, rec: dict[str, Any]) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    r = ctx.reader
    c = r.collate
    edges = r.rows("page:edges", f"SELECT relation, to_id, to_type, properties FROM {r.table('graph_edges')} "
                   f"WHERE from_id = :cid ORDER BY relation{c}, to_id{c}", {"cid": rec["content_id"]})
    for relation, to_id, to_type, raw in edges:
        relation, to_id = str(relation), str(to_id)
        node = _node_in_scope(ctx, to_id)
        if node is None:
            continue  # 읽기 범위 밖 도착은 내지 않는다
        base = {"row": "edge", "version_id": rec["version_id"], "content_id": rec["content_id"],
                "relation": relation, "to_id": to_id, "to_type": node[0]}
        if relation in causal.CAUSAL_NAMES:
            source = _node_in_scope(ctx, rec["content_id"])
            lacking = causal.missing(source[2] if source else None, relation, node[2], decode_properties(raw)[0])
            base |= {"basis_missing": lacking} if lacking else {}  # #1091
        axis = _target(ctx, to_id)
        if axis == "valid":
            jurs = _units_of(ctx, to_id, source_keys=False)
            if not jurs:
                yield [relation, to_id, None], {**base, "arrival": "logical_target", "arrival_jurisdiction": None,
                                                "status": "not_recorded", "candidate_count": 0, "time_zone": None}
            for j in jurs:
                recs = _unit_records(ctx, to_id, j, source_keys=False)
                zone = _zone_of(ctx, to_id, j)
                st, _ = _judge_unit(ctx, recs, zone)
                yield [relation, to_id, j], {**base, "arrival": "logical_target", "arrival_jurisdiction": j,
                                             "status": st.status, "candidate_count": len(st.candidates),
                                             "time_zone": zone}
            continue
        if axis == "event":
            yield [relation, to_id, None], {**base, "arrival": "logical_target", "arrival_jurisdiction": None,
                                            "status": "not_applicable"}
            continue
        pinned = _pinned(ctx, to_id)
        if pinned is not None:
            yield [relation, to_id, None], {**base, "arrival": "revision", "arrival_jurisdiction": None, **pinned}
            continue
        yield [relation, to_id, None], {**base, "arrival": "node", "arrival_jurisdiction": None,
                                        "status": "not_applicable"}


def _pinned(ctx: Ctx, content_id: str) -> dict[str, Any] | None:
    r = ctx.reader
    t = r.table
    params: dict[str, Any] = {"cid": content_id}
    cond = r.in_array("v.pack_id", "packs", ctx.packs, params)
    row = r.one("page:revision",
                f"SELECT v.version_id, v.logical_id, v.jurisdiction, v.source_key, v.parallel_key, v.version_key, "
                f"lt.axis_kind FROM {t('content_revisions')} cr JOIN {t('versions')} v ON v.version_id = cr.version_id "
                f"JOIN {t('logical_targets')} lt ON lt.logical_id = v.logical_id WHERE cr.content_id = :cid AND {cond}",
                params)
    if row is None:
        return None
    vid, lid, jur, sk, pk, vk, axis = (str(x) for x in row)
    ref = {"version_id": vid, "logical_id": lid, "jurisdiction": jur, "source_key": sk, "parallel_key": pk,
           "version_key": vk}
    out: dict[str, Any] = {"pinned": True, "version_ref": ref, "in_period": None, "in_period_reason": None,
                           "content_current": None}
    if axis == "event":
        out["in_period"] = "not_applicable"
        return out
    srow = r.rows("page:revision_state", version_select(r) + "WHERE s.version_id = :vid AND " + open_at("s"),
                  ctx.p(vid=vid))
    if not srow:
        out["in_period"] = "not_recorded"
        return out
    rec = as_record(srow[0])
    zone = _zone_of(ctx, lid, jur)
    assert ctx.window is not None
    q = judge.window_for(ctx.window, zone)
    if q is None:
        raise ReadError("valid_window_zone_missing", "valid_window lacks a time zone of a result unit")
    kind, reason = judge.in_period(axis, True, rec["never_effective"], bound_of(rec, "valid_from"),
                                   bound_of(rec, "valid_to"), q[0], q[1])
    out["in_period"], out["in_period_reason"] = kind, reason
    out["content_current"] = rec["content_id"] == content_id
    return out


# -- 직접 지정(6.4절) ----------------------------------------------------------


def _direct_units(ctx: Ctx) -> list[tuple[str, str | None, str | None]]:
    """``logical_ids``마다 (id, 관할 또는 None, 대체 상태 또는 None). 바이트 순서다."""
    out: list[tuple[str, str | None, str | None]] = []
    for lid in ctx.args["logical_ids"]:
        if not ctx.packs or _node_in_scope(ctx, lid) is None:
            out.append((lid, None, "not_found"))
            continue
        axis = _target(ctx, lid)
        if axis != "valid":
            out.append((lid, None, "not_applicable"))
            continue
        jurs = _units_of(ctx, lid, source_keys=True)
        if not jurs:
            out.append((lid, None, "not_recorded"))
            continue
        out.extend((lid, j, None) for j in jurs)
    return out


def _as_of(ctx: Ctx, first: bool) -> dict[str, Any]:
    limit = ctx.req.limit
    if first:
        _as_of_coords(ctx)
    direct = bool(ctx.args.get("logical_ids"))
    units: list[tuple[str, str | None, str | None]] | None = None
    if direct:
        units = _direct_units(ctx)
        if first:
            ctx.total = len(units)
    elif first:
        if ctx.packs:
            row = ctx.reader.one("total", "SELECT count(*) FROM (SELECT v.logical_id, v.jurisdiction "
                                 + _unit_where(ctx) + " GROUP BY v.logical_id, v.jurisdiction) x", ctx.p())
            ctx.total = int(row[0]) if row else 0
        else:
            ctx.total = 0
    read_tx.phase("total")
    last = _cmp_key(ctx.last) if ctx.last is not None else None
    page: list[tuple[list[Any], dict[str, Any]]] = []
    more = False

    def take(rows: Iterator[tuple[list[Any], dict[str, Any]]]) -> bool:
        nonlocal more
        for key, row in rows:
            if last is not None and _cmp_key(key) <= last:
                continue
            if len(page) == limit:
                more = True
                return True
            page.append((key, _cap_row(row)))
        return False

    start = (ctx.last[0], ctx.last[1]) if ctx.last is not None else None
    if units is not None:
        for lid, jur, fallback in units:
            if start is not None and _cmp_key([lid, jur]) < _cmp_key(list(start)):
                continue
            if fallback is not None:
                rows: Iterator[tuple[list[Any], dict[str, Any]]] = iter([([lid, None, 0],
                                                                           _unit_row(lid, None, fallback))])
            else:
                assert jur is not None
                rows = _unit_rows(ctx, lid, jur)
            if take(rows):
                break
    elif ctx.packs:
        cursor_unit, inclusive = start, True
        batch = limit + 1
        while True:
            got = _units_after(ctx, cursor_unit, batch, inclusive=inclusive)  # type: ignore[arg-type]
            if any(take(_unit_rows(ctx, lid, jur)) for lid, jur in got) or len(got) < batch:
                break
            # 마지막 단위는 끝까지 읽었다. 다음 묶음은 그 뒤 단위부터다.
            cursor_unit, inclusive = got[-1], False
    return _finish(ctx, "as_of", page, more)


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------


def _keyset(cols: list[str], names: list[str], desc: bool, inclusive: bool, collate: list[bool], c: str) -> str:
    """펼친 OR 형태의 키셋 조건. ``(c1, c2, ...) > (:k1, :k2, ...)``와 같다."""
    op = "<" if desc else ">"
    last_op = (op + "=") if inclusive else op
    parts = []
    for i in range(len(cols)):
        eqs = [f"{cols[j]} = :{names[j]}" for j in range(i)]
        o = last_op if i == len(cols) - 1 else op
        coll = c if collate[i] else ""
        parts.append("(" + " AND ".join(eqs + [f"{cols[i]}{coll} {o} :{names[i]}"]) + ")")
    return "(" + " OR ".join(parts) + ")"


def _history(ctx: Ctx, first: bool) -> dict[str, Any]:
    r = ctx.reader
    c = r.collate
    limit = ctx.req.limit
    desc = ctx.args.get("direction") == "desc"
    if not ctx.packs:
        ctx.total = 0 if first else ctx.total
        read_tx.phase("total")
        return _finish(ctx, "history", [], False)
    base = "WHERE s.recorded_from_seq <= :b AND " + _scope_sql(ctx)
    if first:
        t = r.table
        row = r.one("total", f"SELECT count(*) FROM {t('version_states')} s JOIN {t('versions')} v "
                    f"ON v.version_id = s.version_id " + base, ctx.p())
        ctx.total = int(row[0]) if row else 0
    read_tx.phase("total")
    rev = 3 if desc else 0
    last = _cmp_key(ctx.last, rev=rev) if ctx.last is not None else None
    page: list[tuple[list[Any], dict[str, Any]]] = []
    d = " DESC" if desc else ""
    # 커서의 상태부터 다시 읽는다(포함). 그 상태의 근거 행 중간에서 재개할 수 있기 때문이다.
    resume, inclusive = (ctx.last[:3], True) if ctx.last is not None else (None, True)
    batch = limit + 1
    while True:
        where = base
        params = ctx.p(n=batch)
        if resume is not None:
            where += " AND " + _keyset(["v.first_recorded_seq", "v.version_id", "s.recorded_from_seq"],
                                       ["k1", "k2", "k3"], desc, inclusive, [False, True, False], c)
            params.update(k1=resume[0], k2=resume[1], k3=resume[2])
        rows = r.rows("page:states", version_select(r) + where
                      + f" ORDER BY v.first_recorded_seq{d}, v.version_id{c}{d}, s.recorded_from_seq{d} LIMIT :n",
                      params)
        for raw in rows:
            rec = as_record(raw)
            skey = [rec["first_recorded_seq"], rec["version_id"], rec["recorded_from_seq"]]
            state_row = {"row": "state", **version_item(rec, ctx.b), "state_kind": state_kind(rec),
                         "closed_by": closed_by(rec, ctx.b)}
            entries = [(skey, state_row)]
            entries += [(skey + [ev["purpose"], ev["ordinal"]], _evidence_row(rec, ev))
                        for ev in _evidence(ctx, rec["version_id"], rec["recorded_from_seq"])]
            for key, row in entries:
                if last is not None and _cmp_key(key, rev=rev) <= last:
                    continue
                if len(page) == limit:
                    return _finish(ctx, "history", page, True)
                page.append((key, _cap_row(row)))
            resume, inclusive = skey, False
        if len(rows) < batch:
            return _finish(ctx, "history", page, False)


# ---------------------------------------------------------------------------
# timeline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Axis:
    name: str
    target: str | None  # logical_targets.axis_kind 조건
    known: str
    unknown: str | None
    keys: tuple[str, ...]  # 묶음 안 정렬 키 식(version_id 제외)
    range_lo: str | None = None
    range_hi: str | None = None


def _axis(name: str) -> Axis:
    if name == "event":
        return Axis("event", "event", "s.event_kind = 'value'", "s.event_kind = 'unknown'",
                    ("s.event_us", "s.event_end_us"), "s.event_us", "s.event_end_us")
    if name == "valid_from":
        a1 = (f"(CASE s.valid_from_kind WHEN 'value' THEN s.valid_from_us + 1 WHEN 'uncertain' "
              f"THEN s.valid_from_hi_us ELSE {judge.NEG_INF + 1} END)")
        return Axis("valid_from", "valid",
                    "s.never_effective = 0 AND s.valid_from_kind IN ('value', 'uncertain', 'unbounded')",
                    "(s.never_effective = 1 OR s.valid_from_kind = 'unknown')",
                    (read_sql.lo("s"), read_sql.hi("s")), read_sql.lo("s"), a1)
    return Axis("recorded", None, "1 = 1", None, ("v.first_recorded_seq",))


def _range_sql(ctx: Ctx, ax: Axis, params: dict[str, Any]) -> str:
    if ctx.rng is None:
        return ""
    r0, r1 = ctx.rng
    parts = []
    if ax.name == "recorded":
        if r0 is not None:
            parts.append("fr.recorded_us >= :r0")
            params["r0"] = r0
        if r1 is not None:
            parts.append("fr.recorded_us < :r1")
            params["r1"] = r1
    else:
        if r0 is not None:
            parts.append(f"{ax.range_hi} > :r0")
            params["r0"] = r0
        if r1 is not None:
            parts.append(f"{ax.range_lo} < :r1")
            params["r1"] = r1
    return (" AND " + " AND ".join(parts)) if parts else ""


def _timeline_base(ctx: Ctx, ax: Axis) -> str:
    where = "WHERE " + open_at("s") + " AND v.first_recorded_seq <= :b AND " + _scope_sql(ctx)
    if ax.target is not None:
        where += f" AND t.axis_kind = '{ax.target}'"
    return where


def _axis_value(ax: Axis, rec: dict[str, Any]) -> dict[str, Any] | None:
    if ax.name == "event":
        if rec["event_kind"] != "value":
            return None
        return {"kind": "value", "at": coords.iso(rec["event_us"]), "end_at": coords.iso(rec["event_end_us"]),
                "precision": rec["event_precision"], "original": rec["event_original"]}
    if ax.name == "valid_from":
        return bound_json(bound_of(rec, "valid_from"))
    return {"at": coords.iso(rec["first_us"]), "seq": rec["first_recorded_seq"]}


def _key_values(ax: Axis, rec: dict[str, Any]) -> list[Any]:
    if ax.name == "event":
        return [rec["event_us"], rec["event_end_us"]]
    if ax.name == "valid_from":
        k = judge.valid_from_keys(rec["valid_from_kind"], rec["valid_from_us"], rec["valid_from_hi_us"])
        assert k is not None
        return [k[0], k[1]]
    return [rec["first_recorded_seq"]]


def _interval(ax: Axis, rec: dict[str, Any]) -> tuple[int, int]:
    if ax.name == "event":
        return rec["event_us"], rec["event_end_us"]
    if ax.name == "valid_from":
        return judge.valid_from_interval(rec["valid_from_kind"], rec["valid_from_us"], rec["valid_from_hi_us"])
    return rec["first_us"], rec["first_us"] + 1


def _timeline(ctx: Ctx, first: bool) -> dict[str, Any]:
    r = ctx.reader
    c = r.collate
    t = r.table
    limit = ctx.req.limit
    desc = ctx.args.get("direction") == "desc"
    ax = _axis(ctx.args["axis"])
    if first and "range" in ctx.args:
        ctx.rng = coords.parse_range(ctx.args["range"])
        raw = ctx.args["range"]
        if any(isinstance(raw.get(k), str) and coords.parse_value(raw[k]).precision in DATE_PRECISIONS
               for k in ("from", "to")):
            ctx.tzdata_version = coords.zones().version()
    if not ctx.packs:
        if first:
            ctx.total, ctx.unknown_total = 0, (0 if ctx.rng is not None else None)
        read_tx.phase("total")
        return _finish(ctx, "timeline", [], False)
    base = _timeline_base(ctx, ax)
    count_from = (f"FROM {t('version_states')} s JOIN {t('versions')} v ON v.version_id = s.version_id "
                  f"JOIN {t('logical_targets')} t ON t.logical_id = v.logical_id "
                  f"JOIN {t('record_tx')} fr ON fr.seq = v.first_recorded_seq ")
    if first:
        params = ctx.p()
        known = r.one("total", f"SELECT count(*) {count_from}{base} AND {ax.known}{_range_sql(ctx, ax, params)}",
                      params)
        unknown = 0
        if ax.unknown is not None:
            u = r.one("total", f"SELECT count(*) {count_from}{base} AND {ax.unknown}", ctx.p())
            unknown = int(u[0]) if u else 0
        if ctx.rng is not None:
            ctx.total, ctx.unknown_total = int(known[0]) if known else 0, unknown
        else:
            ctx.total, ctx.unknown_total = (int(known[0]) if known else 0) + unknown, None
    read_tx.phase("total")
    d = " DESC" if desc else ""
    nk = len(ax.keys)
    page: list[tuple[list[Any], dict[str, Any]]] = []
    groups = ["known"] if (ctx.rng is not None or ax.unknown is None) else ["known", "unknown"]
    last = ctx.last
    if last is not None:
        groups = groups[groups.index(last[0]):] if last[0] in groups else []
    for group in groups:
        # 한 행을 더 읽어 다음 페이지가 있는지 본다. 묶음 끝에 닿으면 다음 묶음의 첫 질의로 넘어간다(12절).
        params = ctx.p(n=limit + 1 - len(page))
        # 시간 축 묶음은 상태 색인 순서로 읽는다. 기록 축과 시각 없는 묶음은 판본 색인 순서로 읽는다.
        driver = "s" if group == "known" and ax.name != "recorded" else "v"
        if group == "known":
            cols = list(ax.keys) + [f"{driver}.version_id"]
            where = base + f" AND {ax.known}" + _range_sql(ctx, ax, params)
        else:
            cols = ["v.version_id"]
            where = base + f" AND {ax.unknown}"
        if last is not None and last[0] == group:
            names = [f"k{i}" for i in range(len(cols))]
            where += " AND " + _keyset(cols, names, desc, False, [False] * (len(cols) - 1) + [True], c)
            params.update({nm: v for nm, v in zip(names, last[1:], strict=True)})
        order = ", ".join(f"{col}{c if col.endswith('.version_id') else ''}{d}" for col in cols)
        rows = r.rows(f"page:{group}", version_select(r, driver) + where + f" ORDER BY {order} LIMIT :n",
                      params)
        for raw in rows:
            rec = as_record(raw)
            if len(page) == limit:
                return _finish(ctx, "timeline", page, True)
            item = {"row": "version", **version_item(rec, ctx.b), "axis_value": _axis_value(ax, rec),
                    "axis_group": group, "state_kind": state_kind(rec)}
            if group == "unknown":
                item["axis_state"] = "never_effective" if rec["never_effective"] else "unknown"
                key = ["unknown", rec["version_id"]]
            else:
                key = ["known"] + _key_values(ax, rec)[:nk] + [rec["version_id"]]
            if ctx.rng is not None:
                a0, a1 = _interval(ax, rec)
                item["range_match"] = judge.range_match(a0, a1, ctx.rng[0], ctx.rng[1])
                if item["range_match"] == judge.INDETERMINATE:
                    # 7.3절. 한 순간 구간(값 시작, 기록 시각)은 부분 교차가 없다.
                    item["range_match_reason"] = "coarse_value" if ax.name == "event" else "uncertain_boundary"
            page.append((key, _cap_row(item)))
        last = None
    return _finish(ctx, "timeline", page, False)


# ---------------------------------------------------------------------------
# 입구
# ---------------------------------------------------------------------------


def read_versions(req: Request, *, graph: Any, docs: Any, vec: Any, sql: Any, principal: Any) -> dict[str, Any]:
    """정규화한 요청 하나를 읽는다. 오류는 ``ReadError``로 올린다."""
    with read_tx.open_reader(graph=graph, docs=docs, vec=vec, sql=sql) as reader:
        return read_with_reader(reader, req, principal)


def read_with_reader(reader: read_tx.Reader, req: Request, principal: Any) -> dict[str, Any]:
    """열린 읽기 트랜잭션 하나에서 요청 하나를 읽는다. ``versions verify --as``도 이 함수를 쓴다(#811 8.4절)."""
    mode = req.cursor["mode"] if req.cursor is not None else req.args["mode"]
    first = req.cursor is None
    ctx = _begin(reader, req, principal)
    if mode == "as_of":
        return _as_of(ctx, first)
    if mode == "history":
        return _history(ctx, first)
    return _timeline(ctx, first)


# ---------------------------------------------------------------------------
# 직접 읽기의 판본 필드(#809 계약 10.2절, #841)
# ---------------------------------------------------------------------------

_REF_KEYS = ("version_id", "logical_id", "jurisdiction", "source_key", "parallel_key", "version_key")


def node_snapshot(node_id: str, packs: list[str], *, graph: Any, docs: Any, vec: Any,
                  sql: Any) -> tuple[dict[str, Any] | None, dict[str, Any]] | None:
    """``ontology_get_node``의 노드와 판본 필드를 읽기 트랜잭션 하나에서 읽는다.

    돌려주는 값은 ``(노드, 판본 필드)``다. 노드는 ``get_node_by_id_scoped``와 같은 질의와 해석으로
    읽고, 범위 밖이거나 없으면 ``None``이다. 개정본 id는 ``version_ref``, 논리 대상 id는
    ``version_axis``를 판본 필드로 낸다. 판본 행이 없으면 판본 필드는 빈 dict다.

    판본 표가 없거나 판본 읽기를 할 수 없는 배치이면 ``None``을 돌려준다. 호출자는 기존 조회를 쓴다.
    그래서 판본 표가 없는 저장소의 응답은 지금과 같다. 그 밖의 읽기 오류는 그대로 올린다.
    작업 단위 안에서는 읽기 트랜잭션을 열 수 없으므로 오류다(``read_transaction``).
    """
    if not packs:
        return None
    try:
        with read_tx.open_reader(graph=graph, docs=docs, vec=vec, sql=sql) as r:
            packs = sorted(set(packs))
            row = _scoped_node_row(r, node_id, packs)
            if row is None:
                return None, {}
            return r.graph.scoped_node_props(row), _node_fields(r, node_id, packs)
    except ReadError as exc:
        if exc.error == read_tx.UNAVAILABLE:
            return None
        raise


def node_of_source(source_id: str, packs: list[str], *, graph: Any, docs: Any, vec: Any,
                   sql: Any) -> tuple[str, dict[str, Any]] | None:
    """개정본 원문이 속한 개정본의 id와 노드(#1120). 개정본의 원문이 아니거나 범위 밖이면 ``None``이다.

    판본을 설치하지 않은 저장소에는 예약 접두사를 가진 옛 일반 행이 있을 수 있으므로 표의 짝으로 정한다.
    """
    from opencrab.versions.schema import is_content_id

    if not is_content_id(source_id):
        return None
    try:
        with read_tx.open_reader(graph=graph, docs=docs, vec=vec, sql=sql) as r:
            row = r.one("source:revision", f"SELECT content_id FROM {r.table('content_sources')} "
                        "WHERE source_id = :s", {"s": source_id})
            node = _scoped_node_row(r, str(row[0]), packs) if row else None
            return (str(row[0]), r.graph.scoped_node_props(node)) if node else None
    except ReadError as exc:
        if exc.error == read_tx.UNAVAILABLE:
            return None
        raise


def _scoped_node_row(r: read_tx.Reader, node_id: str, packs: list[str]) -> tuple | None:
    """``get_node_by_id_scoped``의 질의를 이 트랜잭션에서 실행한다. 손상 JSON 재시도도 같다.

    PostgreSQL은 ``properties``가 JSONB라 손상 JSON이 없다. 오류가 나면 트랜잭션이 깨지므로
    재시도하지 않는다.
    """
    g = r.graph
    query, params = g.scoped_node_query(node_id, packs, safe=False)
    try:
        return r.one("node:body", query, params)
    except Exception as exc:
        if r.dialect != "sqlite" or not g._is_malformed_json_error(exc):
            raise
    query, params = g.scoped_node_query(node_id, packs, safe=True)
    return r.one("node:body_safe", query, params)


def _node_fields(r: read_tx.Reader, node_id: str, packs: list[str]) -> dict[str, Any]:
    """범위 안에서 찾은 노드의 판본 필드. 범위 확인은 호출자의 노드 질의가 했다."""
    from opencrab.versions.schema import is_content_id

    t = r.table
    if is_content_id(node_id):
        ref = _revision_ref(r, node_id, packs)
        return {} if ref is None else {"version_ref": ref}
    params = {"l": node_id}
    cond = r.in_array("pack_id", "packs", packs, params)
    row = r.one("node:axis", f"SELECT axis_kind FROM {t('logical_targets')} WHERE logical_id = :l AND {cond}",
                params)
    return {} if row is None else {"version_axis": str(row[0])}


def _revision_ref(r: read_tx.Reader, content_id: str, packs: list[str]) -> dict[str, Any] | None:
    """10.2절의 ``version_ref``. ``B``는 지금 기록 경계 ``H``다.

    상태는 이 개정본을 가리킨 기록 상태 가운데 ``recorded_from_seq <= B``인 가장 최근 상태 하나다.
    그 상태가 ``B``에 열려 있으면 ``current_use``가 참이다. 내용 정정이나 철회로 닫혔으면 거짓이고
    ``closed_by``가 닫은 쓰기의 종류를 적는다. 그런 상태가 없으면 ``state``는 ``None``이다.
    """
    t = r.table
    epoch, b, _b_us = _clock(r)
    params: dict[str, Any] = {"cid": content_id}
    cond = r.in_array("v.pack_id", "packs", packs, params)
    row = r.one("node:revision",
                "SELECT " + ", ".join(f"v.{k}" for k in _REF_KEYS) + f" FROM {t('content_revisions')} cr "
                f"JOIN {t('versions')} v ON v.version_id = cr.version_id WHERE cr.content_id = :cid AND {cond}",
                params)
    if row is None:
        return None
    ref: dict[str, Any] = {k: str(v) for k, v in zip(_REF_KEYS, row, strict=True)}
    ref.update({"epoch": epoch, "known_seq": b, "state": None, "current_use": None, "closed_by": None})
    srow = r.rows("node:revision_state",
                  version_select(r, "s") + "WHERE s.version_id = :vid AND s.content_id = :cid "
                  "AND s.recorded_from_seq <= :b ORDER BY s.recorded_from_seq DESC LIMIT 1",
                  {"vid": ref["version_id"], "cid": content_id, "b": b})
    if not srow:
        return ref
    rec = as_record(srow[0])
    ref["state"] = version_item(rec, b)["state"]
    closed = closed_by(rec, b)
    ref["current_use"] = closed is None
    ref["closed_by"] = closed
    return ref
