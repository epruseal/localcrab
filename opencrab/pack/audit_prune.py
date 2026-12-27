"""옛 감사 행을 운영자가 지우는 명령의 본체(#1197).

노드와 엣지마다 남은 ``node_upsert``와 ``edge_upsert``만 지운다. ``query``, ``api_meter`` 같은 나머지는 사용량과
이력이 바뀌므로 지우지 않는다. 저장소를 여는 일은 빠진 표와 색인을 만들므로 거치지 않고 감사 표만 연다. 절차는
``docs/migrations.md``의 "옛 감사 행의 정리" 절에 있다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opencrab.locking import write_lock
from opencrab.pack.incoming_edge_index import store_file
from opencrab.stores._sql_dialect import POSTGRES, SQLITE, SqlDialect
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError

logger = logging.getLogger(__name__)

EVENTS = ("node_upsert", "edge_upsert")
BATCH = 1000
# 잠금을 기다리는 쓰기는 0.1초마다 다시 시도한다(``locking._acquire``). 그보다 오래 쉬어 차례를 준다.
PAUSE = 0.15

NOTES = (
    "지운 행은 되돌릴 수 없다. --apply 전에 백업을 만든다.",
    "파일은 줄지 않는다. 지운 자리는 빈 쪽으로 남고 다음 쓰기가 다시 쓴다. "
    "파일을 줄이려면 서비스를 멈추고 VACUUM을 실행한다. 그 파일의 두 배까지 빈 디스크가 더 든다. 이 명령은 VACUUM을 하지 않는다.",
)

_WHERE = f"event_type IN ({', '.join(repr(name) for name in EVENTS)}) AND timestamp < :before"
# SQLite는 시각을 글자로 견준다. 제품이 쓰는 UTC 표기가 아닌 행은 앞뒤를 틀릴 수 있어 고르지 않는다.
_WHERE_SQLITE = f"{_WHERE} AND timestamp GLOB '????-??-??T??:??:??*+00:00' AND event_id IS NOT NULL"

# 감사 행 하나가 세 값(details, subject_id, event_type) 밖에 쓰는 대략의 바이트. 키와 시각, 두 색인의 항목이다.
# 시각이 앞선 색인은 새 항목이 늘 한쪽 끝에 들어가 쪽의 절반만 찬다. 키 색인은 무작위라 7할쯤 찬다.
_ROW_BYTES = 220


@dataclass(frozen=True)
class _AuditTable:
    """배치 하나의 감사 표. ``read``는 행을, ``write``는 한 트랜잭션으로 바꾼 행 수를 낸다."""

    dialect: SqlDialect
    name: str
    where: str
    subject_index: bool
    read: Callable[[str, dict[str, Any]], list[Any]]
    write: Callable[[str, dict[str, Any]], int]

    def summary(self, before: datetime) -> list[Any]:
        """종류마다 (종류, 수, 처음과 끝 시각, 대략의 바이트). 선택 색인 ``idx_audit_subject``가 있으면 그 항목도 더한다."""
        details = "length(CAST(details AS BLOB))" if self.dialect is SQLITE else "pg_column_size(details)"
        return self.read(
            f"SELECT event_type, COUNT(*), MIN(timestamp), MAX(timestamp), SUM({details}"  # noqa: S608
            f" + {3 if self.subject_index else 1} * (COALESCE(length(subject_id), 0) + length(event_type))"
            f" + {_ROW_BYTES + (84 if self.subject_index else 0)})"
            f" FROM {self.name} WHERE {self.where} GROUP BY event_type", self._params(before))

    def oldest(self, before: datetime, since: Any) -> list[tuple[str, Any]]:
        """오래된 것부터 한 묶음의 (키, 시각). ``since``는 앞 묶음의 끝 시각이다. 그 앞을 다시 훑지 않는다."""
        later = "" if since is None else " AND timestamp >= :since"
        params = self._params(before) | {"lim": BATCH} | ({} if since is None else {"since": since})
        return [tuple(row) for row in self.read(
            f"SELECT event_id, timestamp FROM {self.name} WHERE {self.where}{later}"  # noqa: S608
            " ORDER BY timestamp LIMIT :lim", params)]

    def delete_rows(self, before: datetime, event_ids: list[str]) -> int:
        chosen, transform = self.dialect.in_string_array("event_id", ":ids")
        return self.write(f"DELETE FROM {self.name} WHERE {chosen} AND {self.where}",  # noqa: S608
                          self._params(before) | {"ids": transform(event_ids)})

    def _params(self, before: datetime) -> dict[str, Any]:
        return {"before": self.dialect.bind_value_for_timestamp(before)}


def _refuse_unless(table: bool, trigger: bool) -> None:
    if not table:
        raise AdminError("unsupported_layout", "the store has no audit table", RC_UNSUPPORTED)
    if trigger:  # 제품은 만들지 않는다. 다른 행까지 지우거나 삭제를 막을 수 있다.
        raise AdminError("unexpected_trigger", "the audit table has a trigger")


@contextlib.contextmanager
def _open(settings: Any, mode: str) -> Iterator[_AuditTable]:
    """``mode``는 SQLite의 ``ro``나 ``rw``다. 둘 다 없는 파일을 만들지 않는다."""
    if not settings.is_local:
        yield _open_pg(settings)
        return
    with store_file(settings, "doc_store.db") as path, contextlib.closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, isolation_level=None)
    ) as conn:
        def read(sql: str, params: dict[str, Any]) -> list[Any]:
            return conn.execute(sql, params).fetchall()

        def write(sql: str, params: dict[str, Any]) -> int:
            with write_lock(str(path.parent), purpose="packs prune-audit"):
                return conn.execute(sql, params).rowcount  # 문장 하나가 트랜잭션 하나다.

        found = {(kind, name) for kind, name in read(
            "SELECT type, CASE type WHEN 'trigger' THEN lower(tbl_name) ELSE name END FROM main.sqlite_master", {})}
        _refuse_unless(("table", "audit_log") in found, ("trigger", "audit_log") in found)
        yield _AuditTable(SQLITE, "main.audit_log", _WHERE_SQLITE, ("index", "idx_audit_subject") in found, read, write)


def _open_pg(settings: Any) -> _AuditTable:
    from sqlalchemy import text

    from opencrab.stores.factory import _get_pg_engine

    engine = _get_pg_engine(settings.postgres_url)
    if engine.dialect.name != "postgresql":  # SQLite의 URL이면 연결하는 것만으로 파일이 생긴다.
        raise AdminError("unsupported_backend", "POSTGRES_URL is not a PostgreSQL URL", RC_UNSUPPORTED)

    def read(sql: str, params: dict[str, Any]) -> list[Any]:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            return list(conn.execute(text(sql), params))

    def write(sql: str, params: dict[str, Any]) -> int:
        with engine.begin() as conn:
            return conn.execute(text(sql), params).rowcount

    # 문서 저장소의 스키마는 public이다.
    table, indexed, triggers = read(
        "SELECT to_regclass('public.audit_log') IS NOT NULL, to_regclass('public.idx_audit_subject') IS NOT NULL,"
        " (SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = to_regclass('public.audit_log') AND NOT tgisinternal)", {})[0]
    _refuse_unless(table, triggers > 0)
    return _AuditTable(POSTGRES, "public.audit_log", _WHERE, indexed, read, write)


def parse_before(value: str, now: datetime | None = None) -> datetime:
    """ISO 8601 날짜나 시각을 UTC로 읽는다. 시간대가 없으면 UTC다. 앞으로 쓸 행을 고르는 미래의 시각은 거부한다."""
    moment = datetime.fromisoformat(value)
    moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    if moment > (now or datetime.now(UTC)):
        raise ValueError("미래의 시각이다")
    return moment


def plan(settings: Any, before: datetime) -> dict[str, Any]:
    """지울 행의 수, 처음과 끝 시각, 비게 될 대략의 바이트. 읽기 전용이고 잠금을 잡지 않는다."""
    with _open(settings, "ro") as table:
        rows = table.summary(before)
    events = {name: {"rows": 0, "oldest": None, "newest": None, "approx_bytes": 0} for name in EVENTS}
    for name, count, oldest, newest, size in rows:
        events[name] = {"rows": int(count), "oldest": str(oldest), "newest": str(newest), "approx_bytes": int(size)}
    return {"before": before.isoformat(), "events": events,
            "rows": sum(event["rows"] for event in events.values()),
            "approx_bytes": sum(event["approx_bytes"] for event in events.values())}


def event(run_id: str, phase: str, started: float, deleted: int, batches: int) -> None:
    """실행의 시작과 끝에만 기록한다. 마지막으로 보고한 묶음까지 센다."""
    with contextlib.suppress(Exception):
        logger.info(json.dumps({"schema": 1, "event": "audit_prune", "run_id": run_id, "phase": phase,
                                "elapsed": round(time.monotonic() - started, 3), "deleted": deleted, "batches": batches}))


def prune(settings: Any, before: datetime) -> Iterator[int]:
    """``before`` 앞의 행을 묶음마다 커밋하며 지우고, 지금까지 지운 수를 묶음마다 낸다.

    끊기면 커밋한 묶음까지 지워진 채로 남는다. 다시 부르면 남은 행부터 지운다.
    """
    with _open(settings, "rw") as table:
        deleted, since = 0, None
        while rows := table.oldest(before, since):
            deleted += table.delete_rows(before, [event_id for event_id, _at in rows])
            since = rows[-1][1]
            yield deleted
            if len(rows) < BATCH:
                break
            time.sleep(PAUSE)
