"""판본 읽기 인자 정규화와 인자 오류(#809 계약 5.1절, 13절).

이 모듈은 저장소를 읽지 않는다. 순수 인자 오류는 여기서 모두 난다(Q-T16).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from opencrab.versions import coords
from opencrab.versions import cursor as vcursor
from opencrab.versions.coords import ReadError

MODES = ("as_of", "history", "timeline")
AXES = ("event", "valid_from", "recorded")
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
# 정규화한 요청의 직렬화 길이 상한(5.1절). 전체 IANA 시간대를 담은 valid_window를 다시 보낼 수 있어야 하고,
# 응답 예산에서 가장 큰 공통 필드, 커서, 행 하나를 뺀 값보다 작아야 한다. 시험이 두 조건을 고정한다(Q-T23).
REQUEST_CHAR_LIMIT = 131_072

_COMMON = {"known_at", "known_seq", "epoch", "logical_ids", "source_keys", "pack_ids", "pack_family", "limit"}
ALLOWED = {
    "as_of": _COMMON | {"valid_at", "valid_window", "expand"},
    "history": _COMMON | {"direction"},
    "timeline": _COMMON | {"axis", "range", "direction"},
}
ARG_NAMES = tuple(sorted(set().union(*ALLOWED.values()) | {"mode", "cursor"}))


@dataclass(frozen=True)
class Request:
    args: dict[str, Any]  # 정규화한 인자. 커서에 그대로 담는다
    limit: int
    cursor: dict[str, Any] | None = None


def _limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise ReadError("invalid_limit", f"limit must be an integer from 1 to {MAX_LIMIT}")
    return value


def _strings(name: str, value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ReadError("invalid_argument", f"{name} must be a list of non-empty strings")
    return sorted(set(value), key=lambda v: v.encode("utf-8"))


def normalize(raw: dict[str, Any]) -> Request:
    """호출 인자를 정규화한다. 명시적 ``null``은 생략과 같다."""
    given = {k: v for k, v in raw.items() if v is not None}
    unknown = set(given) - set(ARG_NAMES)
    if unknown:
        raise ReadError("invalid_argument", "unknown argument")
    limit = _limit(given.pop("limit", None))
    if "cursor" in given:
        token = given.pop("cursor")
        if given:
            raise ReadError("cursor_with_arguments", "a cursor takes only limit")
        return Request(args={}, limit=limit, cursor=vcursor.decode(token))
    mode = given.pop("mode", None)
    if mode is None:
        raise ReadError("mode_required", "mode is required")
    if mode not in MODES:
        raise ReadError("invalid_mode", "mode must be as_of, history or timeline")
    extra = set(given) - ALLOWED[mode]
    if extra:
        raise ReadError("argument_not_allowed_for_mode", "an argument is not allowed for this mode")
    if "valid_at" in given and "valid_window" in given:
        raise ReadError("conflicting_coordinates", "valid_at and valid_window cannot be given together")
    if "known_at" in given and ("known_seq" in given or "epoch" in given):
        raise ReadError("conflicting_coordinates", "known_at and known_seq cannot be given together")
    if ("known_seq" in given) != ("epoch" in given):
        raise ReadError("conflicting_coordinates", "known_seq and epoch must be given together")
    args: dict[str, Any] = {"mode": mode}
    if "known_seq" in given:
        seq = given["known_seq"]
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ReadError("invalid_known_seq", "known_seq must be an integer >= 0")
        if not isinstance(given["epoch"], str) or not given["epoch"]:
            raise ReadError("invalid_argument", "epoch must be a non-empty string")
        args["known_seq"], args["epoch"] = seq, given["epoch"]
    if "known_at" in given:
        coords.parse_known_at(given["known_at"])
        args["known_at"] = given["known_at"]
    if "valid_at" in given:
        p = coords.parse_value(given["valid_at"])
        if p.precision not in coords.tv.DATE_PRECISIONS:
            coords.instant_us(p)
        args["valid_at"] = given["valid_at"]
    if "valid_window" in given:
        window = coords.parse_valid_window(given["valid_window"])
        args["valid_window"] = coords.window_json(window)
    for name in ("logical_ids", "source_keys", "pack_ids"):
        values = _strings(name, given.get(name))
        if values is not None:
            args[name] = values
    if "pack_family" in given:
        from opencrab.services.pack_selection import validate_pack_family

        try:
            args["pack_family"] = validate_pack_family(given["pack_family"])
        except ValueError as exc:
            raise ReadError("invalid_argument", str(exc)) from exc
    if mode == "timeline":
        if "axis" not in given:
            raise ReadError("axis_required", "timeline needs axis")
        if given["axis"] not in AXES:
            raise ReadError("invalid_axis", "axis must be event, valid_from or recorded")
        args["axis"] = given["axis"]
        if "range" in given:
            coords.parse_range(given["range"])
            args["range"] = {k: given["range"][k] for k in sorted(given["range"]) if given["range"][k] is not None}
    if "direction" in given:
        if given["direction"] not in ("asc", "desc"):
            raise ReadError("invalid_argument", "direction must be asc or desc")
        args["direction"] = given["direction"]
    if "expand" in given:
        if given["expand"] not in ("none", "content_edges"):
            raise ReadError("invalid_argument", "expand must be none or content_edges")
        args["expand"] = given["expand"]
    if len(vcursor.canonical(args)) > REQUEST_CHAR_LIMIT:
        raise ReadError("request_too_large", "the request is too large")
    return Request(args=args, limit=limit)
