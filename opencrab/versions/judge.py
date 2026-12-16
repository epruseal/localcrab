"""판본 판정(#809 계약 6.1절, 6.2절, 6.5절, 7.3절, 8절, #810 계약 5.2절, 5.3절).

판정은 두 형태다. 파이썬 형태는 결과 단위 상태와 응답 필드를 낸다. SQL 형태는 검색 레그가 상위 ``k``
전에 거르는 행 조건과 수용 id 집합이다. 두 형태는 같은 경계 규칙을 쓴다. 시험이 둘의 동등을 묶는다.

이 모듈은 저장소를 모른다. 시간 비교는 UTC 마이크로초 정수 비교뿐이다(#807 모델 4.1절).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# 정렬과 범위 비교에서 음의 무한 자리에 쓰는 값. 두 방언에서 정수로 남는다(#809 계약 11절).
NEG_INF = -(2 ** 62)

DEFINITE = "definite"
INDETERMINATE = "indeterminate"
BEFORE = "before"
AFTER = "after"
NEVER = "never_effective"

UNKNOWN_BOUNDARY = "unknown_boundary"
UNCERTAIN_BOUNDARY = "uncertain_boundary"
COARSE_VALUE = "coarse_value"

RESERVED_REVISION_PREFIX = "vrev:"
RESERVED_PREFIXES = ("ver:", "vrev:", "evt:")


def utf8(value: str) -> bytes:
    return value.encode("utf-8")


@dataclass(frozen=True)
class Bound:
    """경계 하나(#807 모델 4.2절). ``kind``가 ``None``이면 그 쪽 경계가 없다."""

    kind: str | None
    us: int | None = None
    hi_us: int | None = None
    precision: str | None = None
    original: str | None = None


def start_side(b: Bound, q0: int, q1: int) -> str:
    """시작 경계의 분류. ``in``, ``after``, ``straddle``, ``uncertain``, ``unknown``."""
    if b.kind == "unbounded":
        return "in"
    if b.kind == "value":
        assert b.us is not None
        if b.us <= q0:
            return "in"
        if b.us >= q1:
            return "after"
        return "straddle"
    if b.kind == "uncertain":
        assert b.us is not None and b.hi_us is not None
        if b.hi_us <= q0:
            return "in"
        if b.us >= q1:
            return "after"
        return "uncertain"
    return "unknown"


def end_side(b: Bound, q0: int, q1: int) -> str:
    """종료 경계의 분류. ``in``, ``before``, ``straddle``, ``uncertain``, ``unknown``."""
    if b.kind == "unbounded":
        return "in"
    if b.kind == "value":
        assert b.us is not None
        if b.us >= q1:
            return "in"
        if b.us <= q0:
            return "before"
        return "straddle"
    if b.kind == "uncertain":
        assert b.us is not None and b.hi_us is not None
        if b.us >= q1:
            return "in"
        if b.hi_us <= q0:
            return "before"
        return "uncertain"
    return "unknown"


@dataclass(frozen=True)
class Classified:
    kind: str  # DEFINITE, INDETERMINATE, BEFORE, AFTER, NEVER
    reason: str | None = None


def classify(never_effective: bool, start: Bound, end: Bound, q0: int, q1: int) -> Classified:
    """6.1절의 판본 분류. 질의 구간은 ``[q0, q1)``이다."""
    if never_effective:
        return Classified(NEVER)
    s, e = start_side(start, q0, q1), end_side(end, q0, q1)
    if s == "after":
        return Classified(AFTER)
    if e == "before":
        return Classified(BEFORE)
    if s == "in" and e == "in":
        return Classified(DEFINITE)
    if "unknown" in (s, e):
        return Classified(INDETERMINATE, UNKNOWN_BOUNDARY)
    if "uncertain" in (s, e):
        return Classified(INDETERMINATE, UNCERTAIN_BOUNDARY)
    return Classified(INDETERMINATE, COARSE_VALUE)


@dataclass(frozen=True)
class Judged:
    """결과 단위에 든 판본 하나의 ``B`` 상태와 분류."""

    version_id: str
    source_key: str
    parallel_key: str
    body_digest: str
    start: Bound
    end: Bound
    end_kind: str | None
    never_effective: bool
    has_condition: bool
    cls: Classified


def _end_value(b: Bound) -> int:
    assert b.us is not None
    return b.hi_us if b.kind == "uncertain" else b.us  # type: ignore[return-value]


def _start_value(b: Bound) -> int:
    assert b.us is not None
    return b.us


def _pick(items: list[Judged], value: Any, *, latest: bool) -> tuple[list[Judged], Judged]:
    """비교 값이 가장 늦은(또는 이른) 판본들과, 그 가운데 ``version_id`` 바이트 순서의 첫 판본."""
    best = max(value(j) for j in items) if latest else min(value(j) for j in items)
    tied = sorted((j for j in items if value(j) == best), key=lambda j: utf8(j.version_id))
    return tied, tied[0]


@dataclass
class UnitStatus:
    status: str
    reasons: list[str] = field(default_factory=list)
    candidates: list[Judged] = field(default_factory=list)
    ended: dict[str, Any] | None = None
    gap: dict[str, Any] | None = None
    not_yet_effective: dict[str, Any] | None = None
    integrity_warning: str | None = None
    # ended를 정한 판본들. 그 판본의 종료 근거를 단위 근거 행으로 낸다(6.3절).
    ending_versions: list[str] = field(default_factory=list)


def unit_status(judged: Iterable[Judged]) -> UnitStatus:
    """6.2절의 상태 하나. ``judged``가 비면 ``not_recorded``다(목록은 그 단위를 내지 않는다)."""
    items = list(judged)
    if not items:
        return UnitStatus("not_recorded")
    cands = sorted((j for j in items if j.cls.kind in (DEFINITE, INDETERMINATE)), key=lambda j: utf8(j.version_id))
    if cands:
        definite = [j for j in cands if j.cls.kind == DEFINITE]
        out = UnitStatus("selected", candidates=cands)
        by_unit: dict[tuple[str, str], int] = {}
        for j in definite:
            by_unit[(j.source_key, j.parallel_key)] = by_unit.get((j.source_key, j.parallel_key), 0) + 1
        overlap = any(n >= 2 for n in by_unit.values())
        digests: dict[str, set[str]] = {}
        for j in definite:
            digests.setdefault(j.parallel_key, set()).add(j.body_digest)
        if overlap or any(len(d) >= 2 for d in digests.values()):
            out.status = "conflict"
            if overlap:
                out.integrity_warning = "overlap_in_unit"
            return out
        reasons = sorted({j.cls.reason for j in cands if j.cls.kind == INDETERMINATE and j.cls.reason})
        if reasons:
            out.status = "indeterminate"
            out.reasons = reasons
            return out
        if len({j.parallel_key for j in definite}) >= 2 or any(j.has_condition for j in cands):
            out.status = "conditional"
        return out
    if all(j.cls.kind == NEVER for j in items):
        ids = sorted((j.version_id for j in items), key=utf8)
        return UnitStatus("ended", ended={"at": None, "end_kinds": [NEVER]}, ending_versions=ids)
    before = [j for j in items if j.cls.kind == BEFORE]
    after = [j for j in items if j.cls.kind == AFTER]
    if before and after:
        _t, prev = _pick(before, lambda j: _end_value(j.end), latest=True)
        _t2, nxt = _pick(after, lambda j: _start_value(j.start), latest=False)
        return UnitStatus("gap", gap={"previous_end": prev.end, "next_start": nxt.start})
    if after:
        _t, nxt = _pick(after, lambda j: _start_value(j.start), latest=False)
        return UnitStatus("not_yet_effective", not_yet_effective={"next_start": nxt.start})
    tied, rep = _pick(before, lambda j: _end_value(j.end), latest=True)
    if all(j.end_kind for j in tied):
        kinds = sorted({str(j.end_kind) for j in tied})
        return UnitStatus("ended", ended={"at": rep.end, "end_kinds": kinds},
                          ending_versions=[j.version_id for j in tied])
    return UnitStatus("gap", gap={"previous_end": rep.end, "next_start": None})


def in_period(axis_kind: str | None, state_present: bool, never_effective: bool, start: Bound, end: Bound,
              q0: int, q1: int) -> tuple[str, str | None]:
    """6.5절 개정본 도착의 기간 판정. (값, 사유)."""
    if axis_kind == "event":
        return "not_applicable", None
    if not state_present:
        return "not_recorded", None
    c = classify(never_effective, start, end, q0, q1)
    return c.kind, c.reason


def range_match(a0: int, a1: int, r0: int | None, r1: int | None) -> str | None:
    """7.3절. ``None``은 범위 밖이다."""
    if (r0 is not None and a1 <= r0) or (r1 is not None and a0 >= r1):
        return None
    if (r0 is None or a0 >= r0) and (r1 is None or a1 <= r1):
        return DEFINITE
    return INDETERMINATE


def valid_from_keys(kind: str | None, us: int | None, hi_us: int | None) -> tuple[int, int] | None:
    """7.2절 ``valid_from`` 축의 정렬 키 (하한, 상한). ``None``은 미상 묶음이다."""
    if kind == "unbounded":
        return NEG_INF, NEG_INF
    if kind == "value":
        assert us is not None
        return us, us
    if kind == "uncertain":
        assert us is not None and hi_us is not None
        return us, hi_us
    return None


def valid_from_interval(kind: str, us: int | None, hi_us: int | None) -> tuple[int, int]:
    """7.3절 ``valid_from`` 축 값 구간 ``[a0, a1)``. 시작 무한은 음의 무한 한 점이다."""
    if kind == "unbounded":
        return NEG_INF, NEG_INF + 1
    if kind == "value":
        assert us is not None
        return us, us + 1
    assert us is not None and hi_us is not None
    return us, hi_us


def state_kind(recorded_from_seq: int, first_recorded_seq: int, closed_at_from: bool) -> str:
    """8절. ``closed_at_from``은 같은 판본의 앞 상태가 이 순번에 닫혔는가다."""
    if recorded_from_seq == first_recorded_seq:
        return "initial"
    return "correction" if closed_at_from else "restoration"


# ---------------------------------------------------------------------------
# SQL 형태(#810 계약 5.2절, 5.3절)
# ---------------------------------------------------------------------------


def _window_rows(window: Mapping[str, tuple[int, int]]) -> list[tuple[str, int, int]]:
    return sorted(((k, int(v[0]), int(v[1])) for k, v in window.items()), key=lambda r: utf8(r[0]))


def window_values_sql(window: Mapping[str, tuple[int, int]], prefix: str = "w") -> tuple[str, dict[str, Any]]:
    """유효 구간 사전을 ``(zone, q0, q1)`` 행의 질의로 바꾼다. 두 방언 공통 문법이다.

    여러 행 ``VALUES`` 하나로 쓴다. ``UNION ALL`` 묶음은 SQLite의 복합 SELECT 항 수 상한(500)에 걸려
    IANA 시간대 전부를 담은 사전을 처리하지 못한다. 열 이름 ``column1``~``column3``은 두 방언이 같다.
    """
    rows = _window_rows(window)
    if not rows:
        return ("SELECT CAST(NULL AS TEXT) AS zone, CAST(NULL AS BIGINT) AS q0, CAST(NULL AS BIGINT) AS q1 "
                "WHERE 1 = 0"), {}
    parts, params = [], {}
    for n, (zone, q0, q1) in enumerate(rows):
        parts.append(f"(CAST(:{prefix}z{n} AS TEXT), CAST(:{prefix}a{n} AS BIGINT), CAST(:{prefix}b{n} AS BIGINT))")
        params.update({f"{prefix}z{n}": zone, f"{prefix}a{n}": q0, f"{prefix}b{n}": q1})
    return ("SELECT wv.column1 AS zone, wv.column2 AS q0, wv.column3 AS q1 FROM (VALUES "
            + ", ".join(parts) + ") AS wv"), params


def candidate_condition(s: str, q0: str, q1: str) -> str:
    """6.1절 분류의 확정 후보 또는 판정 불가 후보 조건. ``s``는 상태 행 별칭이다.

    뒤에 시작함(시작 ``value``나 ``uncertain``의 하한이 ``q1`` 이상)과 앞에 끝남(종료 ``value``가 ``q0`` 이하,
    또는 ``uncertain``의 상한이 ``q0`` 이하)이 아니고 ``never_effective``가 아니다. 유효 경계가 없는 상태(사건
    축)는 여기에 오지 않는다.
    """
    return (
        f"({s}.never_effective = 0 "
        f"AND NOT ({s}.valid_from_kind IN ('value', 'uncertain') AND {s}.valid_from_us >= {q1}) "
        f"AND NOT ({s}.valid_to_kind = 'value' AND {s}.valid_to_us <= {q0}) "
        f"AND NOT ({s}.valid_to_kind = 'uncertain' AND {s}.valid_to_hi_us <= {q0}))"
    )


def _plain(name: str) -> str:
    return name


def accepted_content_condition(content_expr: str, *, b_param: str, window_sql: str,
                               table: Callable[[str], str] = _plain) -> str:
    """개정본 id 식 하나에 대한 5.2절 3~5번 조건. 개정본을 가리키고 ``B``에 열린 상태가 있어야 한다.

    사건 축 판본은 받는다. 유효 축 판본은 결과 단위 시간대로 사전에서 구간을 고르고(키 ``*``가 있으면 그것)
    후보 조건을 건다. 사전은 ``*`` 하나이거나 시간대 이름들이므로 고른 행은 하나 이하다.
    """
    pick = f"FROM ({window_sql}) w WHERE w.zone = '*' OR w.zone = ru.time_zone"
    q0, q1 = f"(SELECT w.q0 {pick})", f"(SELECT w.q1 {pick})"
    return (
        f"EXISTS (SELECT 1 FROM {table('version_states')} vs "
        f"JOIN {table('versions')} vv ON vv.version_id = vs.version_id "
        f"JOIN {table('logical_targets')} vt ON vt.logical_id = vv.logical_id "
        f"LEFT JOIN {table('result_units')} ru ON ru.logical_id = vv.logical_id "
        "AND ru.jurisdiction = vv.jurisdiction "
        f"WHERE vs.content_id = {content_expr} AND vs.recorded_from_seq <= {b_param} "
        f"AND (vs.recorded_to_seq IS NULL OR vs.recorded_to_seq > {b_param}) "
        f"AND (vt.axis_kind = 'event' OR (vt.axis_kind = 'valid' AND {q0} IS NOT NULL "
        f"AND {candidate_condition('vs', q0, q1)})))"
    )


def acceptance_condition(row_id_expr: str, row_kind: str, *, b_param: str, window_sql: str,
                         table: Callable[[str], str] = _plain) -> str:
    """5.2절 1~5번의 행 조건. ``row_kind``는 ``source``(원문과 벡터 행) 또는 ``node``(노드와 노드 문서)다.

    예약 접두사 ``vrev:``가 아닌 행은 받는다. 원문 행은 ``content_sources``로 개정본을 찾고 찾지 못하면 받지
    않는다. 노드 행은 id가 개정본이다.
    """
    not_revision = f"substr({row_id_expr}, 1, {len(RESERVED_REVISION_PREFIX)}) <> '{RESERVED_REVISION_PREFIX}'"
    if row_kind == "source":
        content = (
            f"EXISTS (SELECT 1 FROM {table('content_sources')} acs WHERE acs.source_id = {row_id_expr} AND "
            + accepted_content_condition("acs.content_id", b_param=b_param, window_sql=window_sql, table=table)
            + ")"
        )
    elif row_kind == "node":
        content = accepted_content_condition(row_id_expr, b_param=b_param, window_sql=window_sql, table=table)
    else:
        raise ValueError(f"unsupported row kind: {row_kind!r}")
    return f"({not_revision} OR {content})"


def accepted_ids_query(*, b_param: str, window_sql: str, pack_condition: str,
                       table: Callable[[str], str] = _plain) -> str:
    """5.3절의 집합 형태. 범위의 개정본 원문 가운데 수용하는 ``source_id`` 전부.

    ``pack_condition``은 ``cv.pack_id``에 거는 레그의 범위 조건이다. 수용 조건은 범위를 넓히지 않는다.
    """
    return (
        f"SELECT cs.source_id FROM {table('content_sources')} cs "
        f"JOIN {table('content_revisions')} cr ON cr.content_id = cs.content_id "
        f"JOIN {table('versions')} cv ON cv.version_id = cr.version_id "
        f"WHERE {pack_condition} AND "
        + accepted_content_condition("cs.content_id", b_param=b_param, window_sql=window_sql, table=table)
    )


def window_for(window: Mapping[str, tuple[int, int]], time_zone: str | None) -> tuple[int, int] | None:
    """결과 단위 하나가 쓰는 구간. 키 ``*``가 있으면 그것이다."""
    if "*" in window:
        return window["*"]
    if time_zone is None:
        return None
    return window.get(time_zone)


def accepts(row_id: str, content_id: str | None, state: Mapping[str, Any] | None, axis_kind: str | None,
            time_zone: str | None, window: Mapping[str, tuple[int, int]]) -> bool:
    """5.2절 1~5번의 파이썬 형태. ``content_id``는 행이 가리키는 개정본, ``state``는 ``B``에 열린 상태다."""
    if not row_id.startswith(RESERVED_REVISION_PREFIX):
        return True
    if content_id is None or state is None:
        return False
    if axis_kind == "event":
        return True
    q = window_for(window, time_zone)
    if q is None:
        return False
    c = classify(bool(state["never_effective"]), state_bound(state, "valid_from"), state_bound(state, "valid_to"),
                 q[0], q[1])
    return c.kind in (DEFINITE, INDETERMINATE)


def state_bound(state: Mapping[str, Any], side: str) -> Bound:
    return Bound(state.get(f"{side}_kind"), state.get(f"{side}_us"), state.get(f"{side}_hi_us"),
                 state.get(f"{side}_precision"), state.get(f"{side}_original"))
