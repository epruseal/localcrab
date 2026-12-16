"""시간 값 문법과 경계 저장(#808 계약 7.3절, 7.4절, #807 모델 4절).

값의 형식이 정밀도를 정한다. 날짜 이하 정밀도는 결과 단위의 관할 시간대로, 오프셋 없는 일시는 출처
선언 시간대로 해석한다. 시간대를 물려받은 현지 일시는 순간이 하나일 때만 받는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from opencrab.versions.errors import VersionWriteError

MIN_US = -(2 ** 63)
MAX_US = 2 ** 63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
_DT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(Z|[+-]\d{2}:\d{2})?$"
)
DATE_PRECISIONS = ("year", "month", "day")


@lru_cache(maxsize=1)
def tzdata_version() -> str:
    """서버 IANA 자료의 판. 상태의 ``attrs``에 남긴다(#807 모델 4.1절)."""
    try:
        import tzdata  # type: ignore[import-not-found]

        return str(tzdata.IANA_VERSION)
    except Exception:  # noqa: BLE001 -- 선택 패키지다.
        pass
    from zoneinfo import TZPATH

    for root in TZPATH:
        try:
            with open(f"{root}/tzdata.zi", encoding="utf-8") as fh:
                first = fh.readline().strip()
            if first.startswith("# version "):
                return first.removeprefix("# version ").strip()
        except OSError:
            continue
    return "unknown"


def zone(name: Any, *, item: int | None = None) -> ZoneInfo:
    if not isinstance(name, str) or not name or name != name.strip():
        raise VersionWriteError("invalid_time_zone", item=item, detail="time zone must be an IANA name")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise VersionWriteError("invalid_time_zone", item=item, detail="unknown IANA time zone") from exc


def _us(dt: datetime) -> int:
    delta = dt - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


@dataclass(frozen=True)
class Parsed:
    text: str
    precision: str
    naive: datetime
    offset: str | None  # None은 오프셋 없음


def parse(text: Any, *, item: int | None = None) -> Parsed:
    bad = VersionWriteError("invalid_time_value", item=item, detail="unsupported time value")
    if not isinstance(text, str):
        raise bad
    m = _DATE_RE.match(text)
    try:
        if m:
            year, month, day = m.group(1), m.group(2), m.group(3)
            naive = datetime(int(year), int(month or 1), int(day or 1))
            precision = "day" if day else "month" if month else "year"
            return Parsed(text, precision, naive, None)
        m = _DT_RE.match(text)
        if not m:
            raise bad
        y, mo, d, h, mi, s, frac, off = m.groups()
        if int(h) > 23 or (s is not None and int(s) > 59):
            raise bad
        micro = int((frac or "").ljust(6, "0") or 0)
        naive = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0), micro)
        precision = "microsecond" if frac is not None else "second" if s is not None else "minute"
        if off is not None and off != "Z":
            oh, om = int(off[1:3]), int(off[4:6])
            if oh > 23 or om > 59:
                raise bad
        return Parsed(text, precision, naive, off)
    except ValueError as exc:
        raise bad from exc


def _next_unit(naive: datetime, precision: str) -> datetime:
    if precision == "year":
        return naive.replace(year=naive.year + 1, month=1, day=1)
    if precision == "month":
        return naive.replace(year=naive.year + (naive.month == 12), month=naive.month % 12 + 1, day=1)
    step = {"day": timedelta(days=1), "minute": timedelta(minutes=1), "second": timedelta(seconds=1),
            "microsecond": timedelta(microseconds=1)}[precision]
    return naive + step


def resolve_local(naive: datetime, tz: ZoneInfo, *, item: int | None = None) -> datetime:
    """현지 일시를 UTC로 바꾼다. 겹친 시각과 건너뛴 시각을 거부한다(7.3절의 역변환 판정)."""
    instants, back = [], []
    for fold in (0, 1):
        utc = naive.replace(tzinfo=tz, fold=fold).astimezone(UTC)
        instants.append(utc)
        back.append(utc.astimezone(tz).replace(tzinfo=None) == naive)
    if instants[0] == instants[1] and back[0]:
        return instants[0]
    if back[0] and back[1]:
        raise VersionWriteError("time_zone_ambiguous", item=item,
                                detail="local time is ambiguous; write it with an offset")
    raise VersionWriteError("time_nonexistent", item=item, detail="local time does not exist; write it with an offset")


@dataclass(frozen=True)
class Instant:
    us: int
    end_us: int | None  # 다음 정밀도 단위의 시작. ``need_end``가 거짓이면 날짜 정밀도에서 None이다
    precision: str
    zone_source: dict[str, str]


def _offset_delta(off: str) -> timedelta:
    if off == "Z":
        return timedelta(0)
    sign = 1 if off[0] == "+" else -1
    return sign * timedelta(hours=int(off[1:3]), minutes=int(off[4:6]))


def _checked_us(dt: datetime, item: int | None) -> int:
    us = _us(dt)
    if not MIN_US <= us <= MAX_US:
        raise VersionWriteError("invalid_time_value", item=item, detail="time value is out of range")
    return us


def resolve(parsed: Parsed, *, source_zone: str | None, unit_zone: str | None,
            item: int | None = None, need_end: bool = False) -> Instant:
    """값 하나를 UTC 마이크로초 구간 ``[us, end_us)``로 바꾼다.

    날짜 정밀도 값의 다음 단위 시작(관할 시간대의 다음 자정)은 ``need_end``가 참일 때만 푼다. 그 순간을
    쓰는 곳은 포함 종료와 사건 시각의 끝뿐이다. 그래서 다음 자정이 없는 날짜의 시작 값을 거부하지 않는다.
    달력 범위를 벗어나는 값은 ``invalid_time_value``다.
    """
    try:
        if parsed.precision in DATE_PRECISIONS:
            if unit_zone is None:
                raise VersionWriteError("time_zone_required", item=item,
                                        detail="date values need the unit time zone")
            tz = zone(unit_zone, item=item)
            start = resolve_local(parsed.naive, tz, item=item)
            end_us = None
            if need_end:
                end_us = _checked_us(resolve_local(_next_unit(parsed.naive, parsed.precision), tz, item=item), item)
            return Instant(_checked_us(start, item), end_us, parsed.precision,
                           {"kind": "result_unit", "name": tz.key})
        if parsed.offset is not None:
            dt = parsed.naive.replace(tzinfo=UTC) - _offset_delta(parsed.offset)
            end = dt + (_next_unit(parsed.naive, parsed.precision) - parsed.naive)
            return Instant(_checked_us(dt, item), _checked_us(end, item), parsed.precision, {"kind": "value"})
        if source_zone is None:
            raise VersionWriteError("time_zone_required", item=item,
                                    detail="a local date-time needs an offset or a source time zone")
        tz = zone(source_zone, item=item)
        dt = resolve_local(parsed.naive, tz, item=item)
        end = dt + (_next_unit(parsed.naive, parsed.precision) - parsed.naive)
        return Instant(_checked_us(dt, item), _checked_us(end, item), parsed.precision,
                       {"kind": "source_declaration", "name": tz.key})
    except (OverflowError, ValueError) as exc:
        raise VersionWriteError("invalid_time_value", item=item, detail="time value is out of range") from exc


BOUNDARY_KINDS = ("value", "uncertain", "unknown", "unbounded")


@dataclass(frozen=True)
class Boundary:
    kind: str
    us: int | None
    hi_us: int | None
    precision: str | None
    original: str | None
    inclusive: bool
    zone_source: dict[str, Any] | None


def boundary(raw: Any, *, side: str, source_zone: str | None, unit_zone: str | None,
             item: int | None = None) -> Boundary:
    """경계 객체 하나(#808 계약 7.4절). ``side``는 ``start`` 또는 ``end``다."""
    import json

    if raw is None:
        raise VersionWriteError("time_boundary_required", item=item, detail=f"{side} boundary is required")
    if not isinstance(raw, dict) or raw.get("kind") not in BOUNDARY_KINDS:
        raise VersionWriteError("invalid_time_value", item=item, detail="unsupported boundary object")
    kind = raw["kind"]
    allowed = {"value": {"kind", "value", "inclusive"}, "uncertain": {"kind", "lo", "hi", "inclusive"},
               "unknown": {"kind", "inclusive"}, "unbounded": {"kind", "inclusive"}}[kind]
    if set(raw) - allowed:
        raise VersionWriteError("invalid_time_value", item=item, detail="unsupported boundary field")
    inclusive = raw.get("inclusive", False)
    if not isinstance(inclusive, bool):
        raise VersionWriteError("invalid_time_value", item=item, detail="inclusive must be a boolean")
    if inclusive and (side != "end" or kind != "value"):
        raise VersionWriteError("inclusive_end_requires_date", item=item,
                                detail="only an end value can be inclusive")
    if kind in ("unknown", "unbounded"):
        return Boundary(kind, None, None, None, None, False, None)
    if kind == "value":
        parsed = parse(raw.get("value"), item=item)
        if inclusive and parsed.precision not in DATE_PRECISIONS:
            raise VersionWriteError("inclusive_end_requires_date", item=item,
                                    detail="an inclusive end needs date precision or lower")
        inst = resolve(parsed, source_zone=source_zone, unit_zone=unit_zone, item=item, need_end=inclusive)
        if inclusive:
            return Boundary("value", inst.end_us, None, parsed.precision, parsed.text, True, inst.zone_source)
        return Boundary("value", inst.us, None, parsed.precision, parsed.text, False, inst.zone_source)
    lo = parse(raw.get("lo"), item=item)
    hi = parse(raw.get("hi"), item=item)
    # 정밀도 열은 값 하나의 정밀도다. lo와 hi의 정밀도가 다르면 한 열로 적을 수 없으므로 거부한다.
    if lo.precision != hi.precision:
        raise VersionWriteError("invalid_time_value", item=item,
                                detail="uncertain boundary needs lo and hi of the same precision")
    lo_i = resolve(lo, source_zone=source_zone, unit_zone=unit_zone, item=item)
    hi_i = resolve(hi, source_zone=source_zone, unit_zone=unit_zone, item=item)
    if not lo_i.us < hi_i.us:
        raise VersionWriteError("invalid_time_value", item=item, detail="uncertain boundary needs lo < hi")
    precision = lo.precision
    original = json.dumps({"lo": lo.text, "hi": hi.text}, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    zone_source = lo_i.zone_source if lo_i.zone_source == hi_i.zone_source else {
        "lo": lo_i.zone_source, "hi": hi_i.zone_source}
    return Boundary("uncertain", lo_i.us, hi_i.us, precision, original, False, zone_source)


def core(start: Boundary, end: Boundary) -> tuple[int | None, int | None]:
    """확정 포함 구간(#807 모델 4.3절)."""
    s = {"value": start.us, "uncertain": start.hi_us, "unbounded": MIN_US}.get(start.kind)
    e = {"value": end.us, "uncertain": end.us, "unbounded": MAX_US}.get(end.kind)
    if s is None or e is None or s >= e:
        return None, None
    return s, e


def check_period(start: Boundary, end: Boundary, *, item: int | None = None) -> None:
    """확정 역전과 빈 기간을 거부한다(T-23, T-24, T-25)."""
    if start.kind not in ("value", "uncertain") or end.kind not in ("value", "uncertain"):
        return
    earliest_start = start.us
    latest_end = end.us if end.kind == "value" else end.hi_us
    assert earliest_start is not None and latest_end is not None
    if start.kind == "value" and end.kind == "value":
        if earliest_start > latest_end:
            raise VersionWriteError("invalid_period_reversed", item=item, detail="valid_from is after valid_to")
        if earliest_start == latest_end:
            raise VersionWriteError("invalid_period_empty", item=item, detail="valid period is empty")
        return
    # 불확정 끝은 [lo, hi)이므로 가장 늦은 끝은 hi 바로 앞이다.
    if end.kind == "uncertain":
        latest_end -= 1
    if earliest_start >= latest_end:
        raise VersionWriteError("invalid_period_reversed", item=item,
                                detail="the period is reversed for every possible boundary")
