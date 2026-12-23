"""옛 감사 행을 운영자가 지우는 명령의 본체(#1197).

노드와 엣지마다 남은 ``node_upsert``와 ``edge_upsert``만 지운다. ``query``, ``api_meter`` 같은 나머지는 사용량과
이력이 바뀌므로 지우지 않는다. 절차는 ``docs/migrations.md``의 "옛 감사 행의 정리" 절에 있다.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from opencrab.pack.incoming_edge_index import read_store
from opencrab.stores._sql_dialect import POSTGRES, SQLITE
from opencrab.stores._sql_doc_base import PRUNABLE_AUDIT_EVENTS, prunable_audit_summary_sql
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError

BATCH = 1000
# 잠금을 기다리는 쓰기는 0.1초마다 다시 시도한다(``locking._acquire``). 그보다 오래 쉬어 차례를 준다.
PAUSE = 0.15

NOTES = (
    "지운 행은 되돌릴 수 없다. --apply 전에 백업을 만든다.",
    "파일은 줄지 않는다. 지운 자리는 빈 쪽으로 남고 다음 쓰기가 다시 쓴다. "
    "파일을 줄이려면 서비스를 멈추고 VACUUM을 실행한다. 그 파일의 두 배까지 빈 디스크가 더 든다. 이 명령은 VACUUM을 하지 않는다.",
)


def parse_before(value: str, now: datetime | None = None) -> datetime:
    """ISO 8601 날짜나 시각을 UTC로 읽는다. 시간대가 없으면 UTC다. 앞으로 쓸 행을 고르는 미래의 시각은 거부한다."""
    moment = datetime.fromisoformat(value)
    moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    if moment > (now or datetime.now(UTC)):
        raise ValueError("미래의 시각이다")
    return moment


def _require_table(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='audit_log'").fetchone() is None:
        raise AdminError("unsupported_layout", "the store has no audit table", RC_UNSUPPORTED)


def plan(settings: Any, before: datetime) -> dict[str, Any]:
    """지울 행의 수, 처음과 끝 시각, 비게 될 대략의 바이트. 읽기 전용이고 잠금을 잡지 않는다."""
    if settings.is_local:
        def state(conn: sqlite3.Connection) -> list[Any]:
            _require_table(conn)
            indexed = conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='index' AND name='idx_audit_subject'")
            return conn.execute(prunable_audit_summary_sql(SQLITE, "main.audit_log", indexed.fetchone() is not None),
                                {"before": before.isoformat()}).fetchall()

        rows = read_store(settings, "doc_store.db", state)  # type: ignore[arg-type]
    else:
        rows = _pg_summary(settings, before)
    events = {name: {"rows": 0, "oldest": None, "newest": None, "approx_bytes": 0} for name in PRUNABLE_AUDIT_EVENTS}
    for name, count, oldest, newest, size in rows:
        events[name] = {"rows": int(count), "oldest": str(oldest), "newest": str(newest), "approx_bytes": int(size)}
    return {"before": before.isoformat(), "events": events,
            "rows": sum(event["rows"] for event in events.values()),
            "approx_bytes": sum(event["approx_bytes"] for event in events.values())}


def _pg_summary(settings: Any, before: datetime) -> list[Any]:
    from sqlalchemy import text

    from opencrab.stores.factory import _get_pg_engine

    # 저장소를 열면 빠진 표를 만든다. 계획은 읽기만 하므로 열지 않는다. 문서 저장소의 스키마는 public이다.
    with _get_pg_engine(settings.postgres_url).connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        if conn.execute(text("SELECT to_regclass('public.audit_log')")).scalar() is None:
            raise AdminError("unsupported_layout", "the store has no audit table", RC_UNSUPPORTED)
        indexed = conn.execute(text("SELECT to_regclass('public.idx_audit_subject')")).scalar() is not None
        return list(conn.execute(text(prunable_audit_summary_sql(POSTGRES, "public.audit_log", indexed)), {"before": before}))


def prune(settings: Any, before: datetime) -> Iterator[int]:
    """``before`` 앞의 행을 묶음마다 커밋하며 지우고, 지금까지 지운 수를 묶음마다 낸다.

    끊기면 커밋한 묶음까지 지워진 채로 남는다. 다시 부르면 남은 행부터 지운다.
    """
    from opencrab.stores.factory import make_doc_store

    if settings.is_local:
        # 없는 저장소를 만들거나 다른 배치를 열기 전에 거부한다.
        read_store(settings, "doc_store.db", _require_table)  # type: ignore[arg-type]
    docs = make_doc_store(settings)
    try:
        deleted, since = 0, None
        while rows := docs.prunable_audit_rows(before, since, BATCH):
            deleted += docs.delete_audit_rows([event_id for event_id, _at in rows])
            since = rows[-1][1]
            yield deleted
            if len(rows) < BATCH:
                break
            time.sleep(PAUSE)
    finally:
        docs.close()
