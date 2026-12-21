"""by-pack 판본 입력 적재기의 빌드 기록(#808 계약 8.3절, W-T05b, #848).

옛 원자료 빌드의 입력을 다시 적재하면 뒤의 정정을 옛 값으로 되돌리는 정정이 된다. 그래서 적재기는 팩마다
마지막으로 적재한 빌드를 기록하고 그보다 옛 빌드의 실행을 거부한다. 이 기록은 적재기의 것이다. 판본 상태와
``state_digest``에 넣지 않는다.

판정은 판본 쓰기 트랜잭션 안에서 한다(``record_versions``의 ``loader_build``). 그래서 거부된 묶음은 기록도
바꾸지 않고, 모든 항목이 ``unchanged``인 묶음도 기록을 올린다. 겹친 옛 실행의 다음 묶음은 새 빌드가 올린
기록을 보고 거부된다.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opencrab.versions import schema as vschema
from opencrab.versions.errors import VersionWriteError

BUILD_FIELDS = frozenset({"id", "built_at"})
MAX_BUILD_ID_BYTES = 256
# 오프셋을 적은 일시. 빌드 순서는 순간으로 비교하므로 오프셋 없는 값은 받지 않는다.
_INSTANT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class LoaderBuild:
    """검증된 빌드 식별. ``built_at_us``는 UTC 마이크로초다."""

    id: str
    built_at: str
    built_at_us: int

    def public(self) -> dict[str, str]:
        return {"id": self.id, "built_at": self.built_at}


def _bad(detail: str) -> VersionWriteError:
    return VersionWriteError("invalid_request", detail=detail)


def parse_build(raw: Any) -> LoaderBuild:
    """``{"id": 문자열, "built_at": 오프셋을 적은 일시}``를 검증한다."""
    if not isinstance(raw, dict):
        raise _bad("build must be an object")
    extra = sorted(set(raw) - BUILD_FIELDS)
    if extra:
        raise _bad(f"build has unknown keys: {', '.join(map(str, extra))}")
    ident = raw.get("id")
    if not isinstance(ident, str) or not ident.strip():
        raise _bad("build.id must be a non-empty string")
    if len(ident.encode("utf-8")) > MAX_BUILD_ID_BYTES or "\x00" in ident:
        raise _bad("build.id is too long or has a NUL character")
    text = raw.get("built_at")
    if not isinstance(text, str) or _INSTANT.fullmatch(text) is None:
        raise _bad("build.built_at must be a date and time with an offset, for example 2026-12-17T09:00:00Z")
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _bad("build.built_at is not a valid date and time") from exc
    delta = when - _EPOCH
    us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return LoaderBuild(id=ident, built_at=text, built_at_us=us)


def require_table(conn: sqlite3.Connection) -> None:
    """적재 기록 표가 기대 정의로 있어야 한다. 없으면 ``versions install --apply``가 만든다."""
    state = vschema.loader_table_state(conn)
    if state != vschema.LoaderTableState.OK:
        raise VersionWriteError(
            "version_write_unavailable",
            detail="the loader build table is missing or differs; run versions install --apply",
        )


def recorded(conn: sqlite3.Connection, pack_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT build_id, built_at, built_at_us FROM main.{vschema.LOADER_TABLE} WHERE pack_id = ?",  # noqa: S608
        (pack_id,),
    ).fetchone()
    if row is None:
        return None
    return {"id": str(row[0]), "built_at": str(row[1]), "built_at_us": int(row[2])}


def check(conn: sqlite3.Connection, pack_id: str, build: LoaderBuild) -> None:
    """기록보다 옛 빌드와, 같은 시각의 다른 빌드를 거부한다. 같은 빌드의 재시작은 받는다."""
    require_table(conn)
    check_order(recorded(conn, pack_id), build)


def check_order(last: dict[str, Any] | None, build: LoaderBuild) -> None:
    """두 저장소의 빌드 기록에 같은 재시작 규칙을 적용한다."""
    if last is None:
        return
    if build.built_at_us > last["built_at_us"]:
        return
    if build.built_at_us == last["built_at_us"] and build.id == last["id"]:
        return
    raise VersionWriteError(
        "version_build_stale",
        detail="a build at or after this built_at was already loaded into the pack",
        state={"recorded_build": {"id": last["id"], "built_at": last["built_at"]}},
    )


def claim(conn: sqlite3.Connection, pack_id: str, build: LoaderBuild) -> None:
    """판정을 통과하면 기록을 이 빌드로 둔다. 호출자가 쓰기 트랜잭션을 연다."""
    check(conn, pack_id, build)
    conn.execute(
        f"INSERT INTO main.{vschema.LOADER_TABLE} (pack_id, build_id, built_at_us, built_at) "  # noqa: S608
        "VALUES (?, ?, ?, ?) ON CONFLICT (pack_id) DO UPDATE SET build_id = excluded.build_id, "
        "built_at_us = excluded.built_at_us, built_at = excluded.built_at",
        (pack_id, build.id, build.built_at_us, build.built_at),
    )
