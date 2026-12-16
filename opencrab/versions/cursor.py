"""판본 읽기 커서와 팩 범위 digest(#809 계약 9.1절, 9.2절).

커서는 형식 버전을 가진 정규 JSON의 base64url이다. 서명은 없다. 뒤 페이지는 커서의 범위 인자로 지금
읽기 범위 안에서 팩 집합을 다시 만들고 digest를 비교한다.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any

from opencrab.versions.coords import MAX_US, MIN_US, ReadError

FORMAT = 1
_KEYS = frozenset({
    "format", "mode", "args", "epoch", "known_seq", "known_at", "known_at_source", "query_started_us",
    "valid_at", "window", "tzdata_version", "range", "digest", "total", "unknown_total", "last",
})


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def pack_digest(rows: list[tuple[str, Any, Any]]) -> str:
    """``(pack_id, incarnation, member_gen)`` 목록을 ``pack_id`` 바이트 순서로 놓은 정규 JSON의 SHA-256."""
    ordered = sorted(([p, i, m] for p, i, m in rows), key=lambda r: r[0].encode("utf-8"))
    return hashlib.sha256(canonical(ordered).encode("utf-8")).hexdigest()


def encode(payload: dict[str, Any]) -> str:
    body = {"format": FORMAT, **payload}
    raw = canonical(body).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _bad() -> ReadError:
    return ReadError("invalid_cursor", "the cursor is malformed")


_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_VALID_AT_KEYS = frozenset({"original", "precision", "at", "source"})


def decode(token: Any) -> dict[str, Any]:
    """커서를 읽는다. 응답이 낸 그대로의 문자열만 받는다(정규 JSON을 다시 인코딩해 같은지 본다).

    여기서는 커서 자체의 모양만 본다. 인자와 마지막 행 키의 모양은 ``read_args``가 모드에 맞춰 본다.
    """
    if not isinstance(token, str) or not token or len(token) > 2_000_000 or not _TOKEN.fullmatch(token):
        raise _bad()
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        body = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise _bad() from exc
    if not isinstance(body, dict) or set(body) != _KEYS or body.get("format") != FORMAT:
        raise _bad()
    checks = (
        body["mode"] in ("as_of", "history", "timeline"),
        isinstance(body["args"], dict),
        isinstance(body["epoch"], str),
        _int(body["known_seq"]) and body["known_seq"] >= 0,
        body["known_at"] is None or isinstance(body["known_at"], str),
        body["known_at_source"] in ("given", "seq", "current"),
        _us(body["query_started_us"]),
        body["valid_at"] is None or _valid_at(body["valid_at"]),
        body["window"] is None or _window(body["window"]),
        body["tzdata_version"] is None or isinstance(body["tzdata_version"], str),
        body["range"] is None or (isinstance(body["range"], list) and len(body["range"]) == 2
                                  and all(v is None or _us(v) for v in body["range"])),
        isinstance(body["digest"], str) and len(body["digest"]) == 64,
        _int(body["total"]) and body["total"] >= 0,
        body["unknown_total"] is None or (_int(body["unknown_total"]) and body["unknown_total"] >= 0),
        isinstance(body["last"], list) and len(body["last"]) >= 1,
    )
    if not all(checks):
        raise _bad()
    if encode({k: v for k, v in body.items() if k != "format"}) != token:
        raise _bad()
    return body


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _us(value: Any) -> bool:
    """응답 형식으로 낼 수 있는 UTC 마이크로초다."""
    return _int(value) and MIN_US <= value <= MAX_US


def _valid_at(value: Any) -> bool:
    return (isinstance(value, dict) and set(value) == _VALID_AT_KEYS
            and value["source"] in ("given", "current") and isinstance(value["precision"], str)
            and all(value[k] is None or isinstance(value[k], str) for k in ("original", "at")))


def _window(value: Any) -> bool:
    return isinstance(value, dict) and bool(value) and all(
        isinstance(k, str) and isinstance(v, list) and len(v) == 2 and all(_us(x) for x in v) and v[0] < v[1]
        for k, v in value.items()
    )
