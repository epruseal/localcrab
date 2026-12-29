"""판본 읽기 도구 ``ontology_versions``(#809 계약 5절, #840)와 쓰기 도구 ``ontology_record_versions``(#808 U2, #848).

얇은 어댑터다. 인자 정규화는 ``opencrab.versions.read_args``, 읽기는 ``opencrab.versions.read``가 한다.
최상위 ``required``는 비운다. 커서 단독 호출이 ``dispatch_tool``의 필수 인자 검사(#627)에 막히지 않게
하기 위해서다. 커서 없는 호출의 ``mode`` 누락은 처리기가 ``mode_required``로 거부한다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from opencrab.common.error_name import ErrorName

from ._registry import AccessTier, tool

logger = logging.getLogger(__name__)

_STRINGS = {"type": "array", "items": {"type": "string"}}
_SPAN = {
    "type": "object",
    "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
    "required": ["from", "to"],
}

DESCRIPTION = (
    "Read recorded versions by time. The first call needs mode, and mode=timeline needs axis. limit is from 1 "
    "to 1000 (default 100). mode=as_of selects the version that is valid in its period at valid_at "
    "for each result unit (logical_id, jurisdiction). mode=history returns every recorded state with its "
    "evidence rows. mode=timeline lists versions in axis order (event, valid_from or recorded). known_at, or "
    "known_seq with epoch, fixes what the store knew. Give the response known_seq, epoch and valid_window "
    "again to repeat a query. Pages continue with next_cursor; a cursor call takes only limit. The tool "
    "reports validity in period only. It does not decide legal applicability."
)

SCHEMA: dict[str, Any] = {
    "description": (
        "Read recorded versions by time: the version valid at a time (as_of), every recorded "
        "state (history), or a timeline. Details: tool_search."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["as_of", "history", "timeline"]},
            "valid_at": {"type": "string"},
            "valid_window": {"type": "object", "additionalProperties": _SPAN},
            "known_at": {"type": "string"},
            "known_seq": {"type": "integer", "minimum": 0},
            "epoch": {"type": "string"},
            "logical_ids": _STRINGS,
            "source_keys": _STRINGS,
            "pack_ids": _STRINGS,
            "pack_family": {"type": "string"},
            "axis": {"type": "string", "enum": ["event", "valid_from", "recorded"]},
            "range": {
                "type": "object",
                "properties": {"from": {"type": "string"}, "to": {"type": "string"},
                               "time_zone": {"type": "string"}},
            },
            "direction": {"type": "string", "enum": ["asc", "desc"]},
            "expand": {"type": "string", "enum": ["none", "content_edges"]},
            "limit": {"type": "integer", "minimum": 1},
            "cursor": {"type": "string"},
        },
        "required": [],
    },
}


@tool("ontology_versions", SCHEMA, details=DESCRIPTION, order=21, access=AccessTier.READ)
def ontology_versions(
    mode: Any = None,
    valid_at: Any = None,
    valid_window: Any = None,
    known_at: Any = None,
    known_seq: Any = None,
    epoch: Any = None,
    logical_ids: Any = None,
    source_keys: Any = None,
    pack_ids: Any = None,
    pack_family: Any = None,
    axis: Any = None,
    range: Any = None,  # noqa: A002 -- 계약의 인자 이름이다
    direction: Any = None,
    expand: Any = None,
    limit: Any = None,
    cursor: Any = None,
) -> dict[str, Any]:
    """판본 읽기 하나. 성공 응답 또는 ``{"error", "detail"}``을 돌려준다. ``None``은 생략과 같다."""
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _get_context, safe_tool_error
    from opencrab.versions import read, read_args
    from opencrab.versions.coords import ReadError

    arguments = {
        "mode": mode, "valid_at": valid_at, "valid_window": valid_window, "known_at": known_at,
        "known_seq": known_seq, "epoch": epoch, "logical_ids": logical_ids, "source_keys": source_keys,
        "pack_ids": pack_ids, "pack_family": pack_family, "axis": axis, "range": range, "direction": direction,
        "expand": expand, "limit": limit, "cursor": cursor,
    }
    try:
        req = read_args.normalize(arguments)
    except ReadError as exc:
        return exc.payload()
    try:
        ctx = _get_context()
        return read.read_versions(req, graph=ctx["graph"], docs=ctx["docs"], vec=ctx["vector"], sql=ctx["sql"],
                                  principal=current_principal())
    except ReadError as exc:
        return exc.payload()
    except Exception as exc:  # noqa: BLE001 -- 저장소 오류의 원문을 응답에 싣지 않는다
        return {"error": ErrorName("version_read_failed"), "detail": safe_tool_error("ontology_versions", exc)}


WRITE_DESCRIPTION = (
    "Record versions and events with their valid period or event time. The argument batch is one batch: "
    "{pack_id, items, sources, dry_run}. One call is one transaction: every item is written or none is. Each "
    "item declares the target state of one version (op=record) or closes its current state (op=retract). The "
    "server computes version_id and content_id and reports the result of each item: recorded, unchanged, "
    "corrected or retracted. To retry, send the same batch again; a committed item answers unchanged. A change "
    "to a recorded version needs expected (from an earlier response or a dry_run), else "
    "version_precondition_required. dry_run=true writes nothing and reports the stored state and the expected "
    "result of each item. The caller cannot set recorded time, sequence or recorder. The item format is "
    "docs/issue-808-write-contract.md section 7."
)

WRITE_SCHEMA: dict[str, Any] = {
    "description": (
        "Record versions and events with their valid period or event time. One batch is written "
        "completely or not at all. To retry, send the same batch again. dry_run=true writes "
        "nothing. Details: tool_search."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "batch": {
                "type": "object",
                "description": (
                    "One batch: {pack_id, items, sources, dry_run}. Item format: "
                    "docs/issue-808-write-contract.md section 7."
                ),
                "properties": {
                    "pack_id": {"type": "string"},
                    "items": {"type": "array", "items": {"type": "object"}},
                    "sources": {"type": "object"},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["pack_id", "items"],
            },
        },
        "required": ["batch"],
    },
}


def _record_error(exc: Exception) -> dict[str, Any]:
    """잠금 획득과 컨텍스트 초기화도 도구의 오류 경계에 포함한다."""
    from opencrab.versions import entry

    refused = entry.refusal(exc)
    return refused.payload if refused is not None else entry.failure("mcp", exc)


def _plan_record(get_context: Callable[[], dict[str, Any]], batch: Any) -> Any:
    from opencrab.auth import current_principal
    from opencrab.versions.entry import plan_versions

    ctx = get_context()
    return plan_versions(batch, graph=ctx["graph"], docs=ctx["docs"], vector=ctx["vector"], sql=ctx["sql"],
                         principal=current_principal())


@tool(
    "ontology_record_versions",
    WRITE_SCHEMA,
    details=WRITE_DESCRIPTION,
    argument_details={
        "batch": (
            "One version batch. Keys: pack_id (your pack), items (one item per version key: "
            "op, target, version, content, time, source_dates, evidence, predecessor, "
            "expected), sources ({source_key: {time_zone}}), dry_run (boolean)."
        ),
    },
    order=22,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_record,
    execution_error=_record_error,
)
def ontology_record_versions(batch: Any) -> dict[str, Any]:
    """판본 묶음 하나를 쓴다(#808 U2, #848). 성공 응답 또는 14절 오류 객체를 돌려준다.

    인자는 묶음 객체 하나다. 묶음의 모든 키(기록 축 키 포함)가 ``parse_batch``에 닿아 다른 입구와 같은
    오류 이름을 받는다(7.5절). 예상 밖 실패는 예외 원문 없이 형 이름만 기록한다.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _get_context
    from opencrab.versions import entry

    ctx = _get_context()
    return entry.record(batch, graph=ctx["graph"], docs=ctx["docs"], vec=ctx["vector"], sql=ctx["sql"],
                        principal=current_principal(), channel="mcp", hybrid=ctx.get("hybrid"))
