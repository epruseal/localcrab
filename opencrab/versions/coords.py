"""판본 읽기의 좌표 해석(#809 계약 5.3절, 7.3절).

시간 값 문법과 역변환 판정은 쓰기 쪽 ``timevalue``를 그대로 쓴다. 시간대는 공급자에서 얻는다. 시험은
공급자를 바꿔 tzdata 판 변경을 만든다(Q-T10, Q-T22).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.versions import timevalue as tv
from opencrab.versions.errors import VersionWriteError

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UNIT = {"minute": 60_000_000, "second": 1_000_000, "microsecond": 1}


class ReadError(Exception):
    """판본 읽기의 오류 응답 ``{"error", "detail"}``(#809 계약 13절)."""

    def __init__(self, error: str, detail: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        return {"error": ErrorName(self.error), "detail": self.detail}


@dataclass(frozen=True)
class ZoneProvider:
    """IANA 이름을 시간대 객체로 바꾸고 tzdata 판을 낸다."""

    get: Callable[[str], tzinfo]
    version: Callable[[], str]


def _default_zone(name: str) -> tzinfo:
    return tv.zone(name)


DEFAULT_ZONES = ZoneProvider(_default_zone, tv.tzdata_version)
_zones: ZoneProvider = DEFAULT_ZONES


def zones() -> ZoneProvider:
    return _zones


def set_zone_provider(provider: ZoneProvider | None) -> None:
    """시험 전용. ``None``은 기본 공급자로 되돌린다."""
    global _zones
    _zones = provider or DEFAULT_ZONES


def _server_now_us() -> int:
    return time.time_ns() // 1000


# 질의 시작 서버 시각. 시험은 두 백엔드의 응답을 맞추려고 고정한다.
now_us: Callable[[], int] = _server_now_us


# 응답이 낼 수 있는 UTC 순간의 범위(0001-01-01T00:00:00Z ~ 9999-12-31T23:59:59.999999Z).
MIN_US = -62_135_596_800_000_000
MAX_US = 253_402_300_799_999_999


def iso(us: int) -> str:
    """UTC 마이크로초를 응답 형식으로 바꾼다. 연도는 늘 네 자리다(``strftime``은 플랫폼마다 다르다)."""
    dt = _EPOCH + timedelta(microseconds=us)
    return (f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}."
            f"{dt.microsecond:06d}Z")


def _bounded(*values: int) -> None:
    """달력 범위 밖의 순간은 응답 형식으로 낼 수 없으므로 입력 오류다."""
    if any(not MIN_US <= v <= MAX_US for v in values):
        raise ReadError("invalid_time_value", "time value is out of the calendar range")


def _wrap(exc: VersionWriteError) -> ReadError:
    return ReadError(exc.error, exc.detail)


def parse_value(text: Any) -> tv.Parsed:
    try:
        return tv.parse(text)
    except VersionWriteError as exc:
        raise _wrap(exc) from exc


def check_zone_name(name: Any) -> str:
    if not isinstance(name, str) or not name or name != name.strip():
        raise ReadError("invalid_time_zone", "time zone must be an IANA name")
    try:
        _zones.get(name)
    except VersionWriteError as exc:
        raise _wrap(exc) from exc
    except Exception as exc:  # noqa: BLE001
        raise ReadError("invalid_time_zone", "unknown IANA time zone") from exc
    return name


def instant_us(p: tv.Parsed) -> tuple[int, int]:
    """오프셋이 있는 일시의 ``[us, us + 정밀도 단위)``. 날짜 이하 정밀도나 오프셋 없는 값은 거부한다."""
    if p.precision in tv.DATE_PRECISIONS:
        raise ReadError("invalid_time_value", "a date value is not an instant")
    if p.offset is None:
        raise ReadError("time_zone_required", "a date-time needs an offset")
    try:
        dt = p.naive.replace(tzinfo=UTC) - _offset(p.offset)
        us = tv._checked_us(dt, None)
    except VersionWriteError as exc:
        raise _wrap(exc) from exc
    except (OverflowError, ValueError) as exc:
        raise ReadError("invalid_time_value", "time value is out of the calendar range") from exc
    _bounded(us, us + _UNIT[p.precision])
    return us, us + _UNIT[p.precision]


def _offset(off: str) -> timedelta:
    if off == "Z":
        return timedelta(0)
    sign = 1 if off[0] == "+" else -1
    return sign * timedelta(hours=int(off[1:3]), minutes=int(off[4:6]))


def local_start_us(naive: datetime, zone_name: str) -> int:
    """관할 시간대의 현지 일시 하나를 UTC로 바꾼다. 겹치거나 없는 시각은 거부한다(#808 계약 7.3절)."""
    try:
        us = tv._checked_us(tv.resolve_local(naive, _zones.get(zone_name)), None)  # type: ignore[arg-type]
    except VersionWriteError as exc:
        raise _wrap(exc) from exc
    except (OverflowError, ValueError) as exc:
        raise ReadError("invalid_time_value", "time value is out of range") from exc
    _bounded(us)
    return us


def date_window(p: tv.Parsed, zone_name: str) -> tuple[int, int]:
    """날짜 이하 정밀도 값의 관할 시간대 구간 ``[그 단위 시작, 다음 단위 시작)``."""
    try:
        nxt = tv._next_unit(p.naive, p.precision)
    except (OverflowError, ValueError) as exc:
        raise ReadError("invalid_time_value", "time value is out of range") from exc
    return local_start_us(p.naive, zone_name), local_start_us(nxt, zone_name)


_ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


def parse_window_instant(text: Any) -> int:
    """``valid_window``와 커서의 UTC 순간 문자열. 응답이 낸 형식만 받는다."""
    if not isinstance(text, str) or not _ISO_UTC.match(text):
        raise ReadError("invalid_time_value", "valid_window bounds must be UTC instants with microseconds")
    return instant_us(parse_value(text))[0]


@dataclass(frozen=True)
class ValidAt:
    """``as_of``의 유효 좌표. ``window``가 정해지지 않았으면 날짜 값이 결과 단위마다 구간을 만든다."""

    original: str | None
    precision: str
    source: str  # given, current, window
    parsed: tv.Parsed | None
    fixed: tuple[int, int] | None  # 키 "*"의 구간
    given_window: dict[str, tuple[int, int]] | None

    @property
    def is_date(self) -> bool:
        return self.parsed is not None and self.parsed.precision in tv.DATE_PRECISIONS


def parse_valid_at(valid_at: Any, valid_window: Any, query_us: int) -> ValidAt:
    if valid_window is not None:
        return ValidAt(None, "window", "window", None, None, parse_valid_window(valid_window))
    if valid_at is None:
        return ValidAt(None, "microsecond", "current", None, (query_us, query_us + 1), None)
    p = parse_value(valid_at)
    if p.precision in tv.DATE_PRECISIONS:
        return ValidAt(p.text, p.precision, "given", p, None, None)
    return ValidAt(p.text, p.precision, "given", p, instant_us(p), None)


def parse_valid_window(raw: Any) -> dict[str, tuple[int, int]]:
    if not isinstance(raw, dict) or not raw:
        raise ReadError("invalid_time_value", "valid_window must be a non-empty object")
    out: dict[str, tuple[int, int]] = {}
    for name, span in raw.items():
        if name != "*":
            check_zone_name(name)
        if not isinstance(span, dict) or set(span) != {"from", "to"}:
            raise ReadError("invalid_time_value", "valid_window entries need from and to")
        q0, q1 = parse_window_instant(span["from"]), parse_window_instant(span["to"])
        if q0 >= q1:
            raise ReadError("invalid_range", "valid_window from must be before to")
        out[name] = (q0, q1)
    if "*" in out and len(out) != 1:
        raise ReadError("invalid_time_value", "valid_window key * must be the only key")
    return out


def build_window(valid: ValidAt, zones_needed: list[str]) -> dict[str, tuple[int, int]]:
    """결과 단위 관할 시간대 전부를 키로 하는 구간 사전(5.3절 3번)."""
    if valid.given_window is not None:
        if "*" not in valid.given_window:
            missing = [z for z in zones_needed if z not in valid.given_window]
            if missing:
                raise ReadError("valid_window_zone_missing", "valid_window lacks a time zone of a result unit")
        return dict(valid.given_window)
    if valid.fixed is not None:
        return {"*": valid.fixed}
    assert valid.parsed is not None
    return {z: date_window(valid.parsed, z) for z in sorted(zones_needed, key=lambda z: z.encode("utf-8"))}


def window_json(window: dict[str, tuple[int, int]]) -> dict[str, dict[str, str]]:
    return {k: {"from": iso(v[0]), "to": iso(v[1])} for k, v in sorted(window.items(),
                                                                       key=lambda kv: kv[0].encode("utf-8"))}


def parse_range(raw: Any) -> tuple[int | None, int | None]:
    """``timeline``의 ``range``를 UTC 양 끝으로 바꾼다(7.3절)."""
    if not isinstance(raw, dict) or not raw or set(raw) - {"from", "to", "time_zone"}:
        raise ReadError("invalid_range", "range must be an object with from, to and time_zone")
    if raw.get("from") is None and raw.get("to") is None:
        raise ReadError("invalid_range", "range needs from or to")
    zone_name = raw.get("time_zone")
    if zone_name is not None:
        check_zone_name(zone_name)
    ends: list[int | None] = []
    for key in ("from", "to"):
        value = raw.get(key)
        if value is None:
            ends.append(None)
            continue
        p = parse_value(value)
        if p.precision in tv.DATE_PRECISIONS:
            if zone_name is None:
                raise ReadError("time_zone_required", "a date value in range needs time_zone")
            ends.append(local_start_us(p.naive, zone_name))
        else:
            ends.append(instant_us(p)[0])
    r0, r1 = ends
    if r0 is not None and r1 is not None and r0 >= r1:
        raise ReadError("invalid_range", "range from must be before to")
    return r0, r1


def parse_known_at(raw: Any) -> int:
    """``known_at``은 오프셋이 있는 일시다(T-33). 날짜 이하 정밀도는 거부한다."""
    p = parse_value(raw)
    if p.precision in tv.DATE_PRECISIONS:
        raise ReadError("invalid_time_value", "known_at must be a date-time with an offset")
    return instant_us(p)[0]
