"""판본 쓰기 입구의 공통 어댑터(#808 계약 18절 U2, W-01, 14절).

MCP, REST, CLI, by-pack 적재기는 이 모듈을 거쳐 ``record_versions``를 부른다. 입구는 묶음 내용을 바꾸지
않고 자기 채널 값만 넘긴다. 거부는 ``refusal``이 14절 오류 객체와 분류로 바꾼다. 입구는 분류를 자기
응답 형태(MCP 객체, REST 상태 코드, CLI 종료 코드)로 옮긴다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.observability.error_origin import request_error, type_or_action
from opencrab.versions.errors import VersionWriteError

logger = logging.getLogger(__name__)

# 소유 오류 문장(#808 계약 14절). ``pack_ingest``와 같은 문장을 쓴다.
PACK_NOT_FOUND = "pack not found; use pack_create first"
PACK_NOT_WRITABLE = "PACK_NOT_WRITABLE: not the pack owner"

# 분류. REST 상태 코드와 CLI 보고가 이 값을 쓴다.
INPUT = "input"
CONFLICT = "conflict"
UNAVAILABLE = "unavailable"
NOT_FOUND = "not_found"
FORBIDDEN = "forbidden"

# 저장 상태나 다른 쓰기와 부딪힌 거부. 입력을 고쳐서가 아니라 상태를 다시 읽고 판단해 푼다.
CONFLICT_ERRORS = frozenset({
    "version_precondition_required",
    "version_state_conflict",
    "version_period_overlap",
    "version_content_immutable",
    "version_history_immutable",
    "version_owner_mismatch",
    "version_edge_endpoint_mismatch",
    "version_digest_mismatch",
    "reserved_id",
    "fork_copy_reingest_forbidden",
    "version_build_stale",
    "pack_write_rejected",
})


@dataclass(frozen=True)
class Refusal:
    """입구가 낼 거부 하나. ``payload``는 14절 오류 객체다."""

    kind: str
    payload: dict[str, Any]


def refusal(exc: BaseException) -> Refusal | None:
    """판본 쓰기의 거부를 분류한다. 판본 쓰기의 거부가 아니면 ``None``이다."""
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError
    from opencrab.stores._single_file import PackWriteRejectedError

    if isinstance(exc, VersionWriteError):
        payload = exc.payload()
        if exc.error == "version_write_unavailable":
            return Refusal(UNAVAILABLE, payload)
        return Refusal(CONFLICT if exc.error in CONFLICT_ERRORS else INPUT, payload)
    if isinstance(exc, PackNotFoundError):
        return Refusal(NOT_FOUND, {"error": PACK_NOT_FOUND, "item": None, "version_id": None, "detail": ""})
    if isinstance(exc, PackForbiddenError):
        return Refusal(FORBIDDEN, {"error": PACK_NOT_WRITABLE, "item": None, "version_id": None, "detail": ""})
    if isinstance(exc, PackWriteRejectedError):
        return Refusal(CONFLICT, {"error": ErrorName("pack_write_rejected"), "item": None, "version_id": None,
                                  "detail": "the pack changed during the write; read it again and retry"})
    return None


def failure(channel: str, exc: BaseException) -> dict[str, Any]:
    """예상 밖 실패의 응답. 예외 원문과 입력은 응답과 기록에 싣지 않고 형 이름만 쓴다(관측 규칙).

    ``OperatorActionError``의 고정 문장만 예외다(#947). MCP와 REST는 시작하지 못한 쓰기도 알린다(#1054). CLI의
    적재는 줄마다 저장하므로 알리지 않는다.
    """
    name = type_or_action(exc) if channel == "cli" else request_error(exc)
    try:
        logger.warning("version write failed: channel=%s error_type=%s", channel, name)
    except Exception:  # 관측 실패가 원래 오류를 바꾸지 않는다.
        pass
    return {"error": ErrorName("version_write_failed"), "item": None, "version_id": None,
            "detail": f"version write failed ({name})"}


def migration_plan(settings: Any, pack_id: str, folder: str) -> dict[str, Any]:
    """인가된 단일 파일만 열어 설치 전후의 이관 계획을 계산한다."""
    from opencrab.versions import admin, migration

    with admin.bound_store(settings) as (path, _):
        return migration.plan_file(path, pack_id, folder)


def migrate(pack_id: str, folder: str, approved: dict[str, Any], *, stores: Any, restart: bool) -> dict[str, Any]:
    """승인한 이관만 적재기 경로로 보낸다."""
    from opencrab.versions import migration

    return migration.apply_plan(pack_id, folder, approved, graph=stores.graph, docs=stores.doc,
                                vec=stores.vector, sql=stores.sql, restart=restart)


def start_incarnation(pack_id: str, **stores: Any) -> str | int:
    """묶음 여럿을 쓰는 입구가 시작할 때 읽는 팩 세대. ``record``의 ``expected_incarnation``에 넘긴다."""
    from opencrab.versions import write

    return write.start_incarnation(pack_id, **stores)


def record(batch: Any, *, graph: Any, docs: Any, vec: Any, sql: Any, principal: Any, channel: str,
           hybrid: Any = None, loader_build: Any = None,
           expected_incarnation: str | int | None = None) -> dict[str, Any]:
    """묶음 하나를 쓴다. 거부는 예외 그대로 올린다. 입구가 ``refusal``로 바꾼다."""
    from opencrab.versions.write import record_versions

    return record_versions(batch, graph=graph, docs=docs, vec=vec, sql=sql, principal=principal,
                           channel=channel, hybrid=hybrid, loader_build=loader_build,
                           expected_incarnation=expected_incarnation)


def plan_versions(batch: Any, *, graph: Any, docs: Any, vector: Any, sql: Any, principal: Any) -> Any:
    """판본 쓰기가 임베딩할 글이다(``opencrab.pack.prepared_write``, #331).

    개정본 하나가 묶음 하나다. ``dry_run``과 판본을 설치하지 않은 저장소는 임베딩하지 않는다.
    """
    from opencrab.pack.prepared_write import WritePlan, writable_pack
    from opencrab.versions import pg_delete
    from opencrab.versions.request import parse_batch
    from opencrab.versions.write import embedding_texts, require_installed

    parsed = parse_batch(batch, stored_form=getattr(graph, "stored_form", None), stores=(graph, docs, vector))
    if parsed.dry_run or writable_pack(sql, principal, parsed.pack_id) is None:
        return None
    if not pg_delete.applies(graph):  # PostgreSQL은 세대를 읽을 때 설치를 확인한다.
        require_installed(graph, docs, vector, sql)
    generation = version_generation(parsed.pack_id, graph=graph, docs=docs, vector=vector, sql=sql)
    return WritePlan(vector, embedding_texts(parsed).values(), generation, all_or_nothing=True)


def version_generation(pack_id: str, *, graph: Any, docs: Any, vector: Any, sql: Any) -> Any:
    """판본 쓰기의 팩 세대. PostgreSQL도 판본을 설치한 저장소에는 세대가 있다."""
    from opencrab.pack.ownership import PackNotFoundError
    from opencrab.pack.prepared_write import PackGeneration, read_generation
    from opencrab.versions import pg_delete

    if not pg_delete.applies(graph):
        return read_generation(sql, pack_id)
    from opencrab.versions import pg_write

    def read() -> int | None:
        with pg_write.transaction(pg_write.stores_for_call(graph, docs, vector, sql), preview=True) as db:
            try:
                return pg_write.incarnation(db, pack_id)
            except PackNotFoundError:
                return None

    return PackGeneration(read)
