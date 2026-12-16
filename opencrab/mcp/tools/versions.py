"""판본 읽기 도구 ``ontology_versions``(#809 계약 5절, #840).

얇은 어댑터다. 인자 정규화는 ``opencrab.versions.read_args``, 읽기는 ``opencrab.versions.read``가 한다.
최상위 ``required``는 비운다. 커서 단독 호출이 ``dispatch_tool``의 필수 인자 검사(#627)에 막히지 않게
하기 위해서다. 커서 없는 호출의 ``mode`` 누락은 처리기가 ``mode_required``로 거부한다.
"""

from __future__ import annotations

import logging
from typing import Any

from ._registry import AccessTier, tool

logger = logging.getLogger(__name__)

_STRINGS = {"type": "array", "items": {"type": "string"}}
_SPAN = {
    "type": "object",
    "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
    "required": ["from", "to"],
}

DESCRIPTION = (
    "Read recorded versions by time. mode=as_of selects the version that is valid in its period at valid_at "
    "for each result unit (logical_id, jurisdiction). mode=history returns every recorded state with its "
    "evidence rows. mode=timeline lists versions in axis order (event, valid_from or recorded). known_at, or "
    "known_seq with epoch, fixes what the store knew. Give the response known_seq, epoch and valid_window "
    "again to repeat a query. Pages continue with next_cursor; a cursor call takes only limit. The tool "
    "reports validity in period only. It does not decide legal applicability."
)

SCHEMA: dict[str, Any] = {
    "description": DESCRIPTION,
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


@tool("ontology_versions", SCHEMA, order=21, access=AccessTier.READ)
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
        return read.read_versions(req, graph=ctx["neo4j"], docs=ctx["mongo"], vec=ctx["chroma"], sql=ctx["sql"],
                                  principal=current_principal())
    except ReadError as exc:
        return exc.payload()
    except Exception as exc:  # noqa: BLE001 -- 저장소 오류의 원문을 응답에 싣지 않는다
        return {"error": "version_read_failed", "detail": safe_tool_error("ontology_versions", exc)}
