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
# 정규화한 요청의 UTF-8 바이트 상한(5.1절). 전체 IANA 시간대를 담은 valid_window를 다시 보낼 수 있어야 하고,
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
    """집합 인자. 빈 목록은 뜻이 갈리므로(전체 또는 없음) 받지 않는다. NUL 문자는 두 백엔드가 다르게
    다루므로 받지 않는다."""
    if value is None:
        return None
    if (not isinstance(value, list) or not value
            or not all(isinstance(v, str) and v and "\x00" not in v for v in value)):
        raise ReadError("invalid_argument", f"{name} must be a non-empty list of non-empty strings without NUL")
    return sorted(set(value), key=lambda v: v.encode("utf-8"))


def request_bytes(args: dict[str, Any]) -> int:
    """요청 크기(5.1절). 커서와 같은 정규 JSON의 UTF-8 바이트 수다. 응답 예산도 바이트로 잰다."""
    return len(vcursor.canonical(args).encode("utf-8"))


def _bad_cursor() -> ReadError:
    return ReadError("invalid_cursor", "the cursor is malformed")


def _str(v: Any) -> bool:
    return isinstance(v, str)


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _last_ok(mode: str, args: dict[str, Any], last: list[Any]) -> bool:
    """커서의 마지막 행 키가 그 모드의 행 키 모양인지 본다(6.3절, 7.2절, 8절)."""
    if mode == "history":
        return (len(last) in (3, 5) and _int(last[0]) and _str(last[1]) and _int(last[2])
                and (len(last) == 3 or (_str(last[3]) and _int(last[4]))))
    if mode == "timeline":
        if last[0] == "unknown":
            return args["axis"] != "recorded" and len(last) == 2 and _str(last[1])
        nk = 1 if args["axis"] == "recorded" else 2
        return (last[0] == "known" and len(last) == nk + 2 and all(_int(x) for x in last[1:-1])
                and _str(last[-1]))
    # as_of: [logical_id, jurisdiction, 꼬리]
    if len(last) < 3 or not _str(last[0]) or not (last[1] is None or _str(last[1])):
        return False
    tail = last[2:]
    if tail == [0]:
        return True
    if tail[0] == 1:
        return len(tail) == 4 and _str(tail[1]) and _str(tail[2]) and _int(tail[3])
    if tail[0] != 2 or len(tail) < 3 or not _str(tail[1]):
        return False
    rest = tail[2:]
    if rest == [0]:
        return True
    if rest[0] == 1:
        return len(rest) == 3 and _str(rest[1]) and _int(rest[2])
    return (rest[0] == 2 and len(rest) == 4 and _str(rest[1]) and _str(rest[2])
            and (rest[3] is None or _str(rest[3])))


def _cursor_request(token: Any, limit: int) -> Request:
    """커서를 읽고 저장소를 열기 전에 모양을 모두 검사한다(9.1절). 깨진 커서는 ``invalid_cursor``다."""
    cur = vcursor.decode(token)
    args = cur["args"]
    if "cursor" in args or "limit" in args or args.get("mode") != cur["mode"]:
        raise _bad_cursor()
    try:
        again = normalize(dict(args))
    except ReadError as exc:
        raise _bad_cursor() from exc
    if again.args != args or not _last_ok(cur["mode"], args, cur["last"]):
        raise _bad_cursor()
    return Request(args={}, limit=limit, cursor=cur)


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
        return _cursor_request(token, limit)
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
    if request_bytes(args) > REQUEST_CHAR_LIMIT:
        raise ReadError("request_too_large", "the request is too large")
    return Request(args=args, limit=limit)
