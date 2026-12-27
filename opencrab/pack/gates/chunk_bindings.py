"""score와 dangling의 기본 경로가 청크 결속을 함께 검사한다.

판정은 같은 id의 노드 행 전부를 기준으로 한다. 행 순서는 결과를 바꾸지 않는다.
청크 쪽 판정은 score와 dangling이 함께 쓴다. evidence 노드 쪽 판정은 종전 개수 판정을
대신하므로 dangling만 쓴다.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from opencrab.pack.normalize import (
    RowError,
    is_hashable,
    resolve_node_space_type,
    row_error,
    scalar_meta,
)
from opencrab.pack.normalize import valid_id as _valid_id

# 튜플은 해시할 수 없는 space 값도 예외 없이 비교한다.
RULE_SPACES = ("claim", "policy")
BOUND_SPACES = (*RULE_SPACES, "evidence")
_EXTRA_ERRORS = frozenset({
    RowError.PROPERTIES, RowError.LABEL, RowError.METADATA, RowError.MISSING_TEXT, RowError.TEXT,
})


def check_rows(kind: str, rows, extra: list[str], *, relaxed: bool = False):
    """입력 순서대로 행을 내고 기존 참조 검사와 결속 검사가 세지 않는 사유만 더한다."""
    for number, row in enumerate(rows, 1):
        reason = row_error(kind, row)
        if reason in _EXTRA_ERRORS:
            extra.append(f"{kind} {number}행 {reason}")
        elif relaxed and kind == "chunk" and reason in (RowError.OBJECT, RowError.ID):
            extra.append(f"chunk id 문자열 아님 {_short(_chunk_id(row))}")
        yield row


def _short(ident) -> str:
    return str(ident)[:8]


def _chunk_id(chunk):
    return chunk.get("id") if isinstance(chunk, dict) else None


def node_type_violations(nodes: list) -> list[str]:
    """적재기가 처리하지 못하는 node_type을 노드 행마다 보고한다. 두 게이트가 함께 쓴다.

    적재기는 null과 정수 같은 미등록 값을 공간 기본 타입으로 바꾸고, 해시할 수 없는 값에서만
    예외를 낸다(`normalize.resolve_node_space_type`). 게이트도 같은 값만 위반으로 본다.
    id가 잘못된 행도 센다. 빼면 id를 망가뜨린 행의 타입 오류가 사라져 점수가 오른다(#735).
    """
    return [f"node 타입 오류 {_short(node.get('id'))}" for node in nodes
            if isinstance(node, dict) and not is_hashable(node.get("node_type", "Concept"))]


def count_distinct_ids(rows: list) -> int:
    """입력 행의 id 수를 base처럼 집합으로 센다.

    id가 없거나 null이거나 해시할 수 없는 행과 객체가 아닌 행은 한 행씩 센다.
    그래서 잘못된 행이 참조 판정에서 빠져도 입력 행 수는 줄지 않는다.
    """
    keyed = [row["id"] for row in rows
             if isinstance(row, dict) and row.get("id") is not None and is_hashable(row["id"])]
    return len(set(keyed)) + len(rows) - len(keyed)


def is_ref(value, ids) -> bool:
    """참조 값이 문자열이고 ids에 있으면 참이다.

    문자열만 받으므로 JSON의 true와 1이 같은 키로 맞지 않고, 목록 값도 예외를 내지 않는다.
    """
    return isinstance(value, str) and value in ids


def split_rows(rows: list, kind: str) -> tuple[list[dict], list[str]]:
    """객체가 아닌 행을 떼어 내고 위반으로 돌려준다."""
    usable = [row for row in rows if isinstance(row, dict)]
    return usable, [f"{kind} 행 객체 아님"] * (len(rows) - len(usable))


def split_unusable_nodes(nodes: list) -> tuple[list[dict], list[str]]:
    """id가 비어 있지 않은 문자열이 아닌 노드 행을 떼어 내고 위반으로 돌려준다.

    두 게이트는 노드 id를 사전과 집합의 키로 쓰므로 그 전에 이 함수를 부른다.
    """
    usable, violations = [], []
    for node in nodes:
        if isinstance(node, dict) and _valid_id(node.get("id")):
            usable.append(node)
        else:
            ident = node.get("id") if isinstance(node, dict) else None
            violations.append(f"node id 문자열 아님 또는 누락 {_short(ident)}")
    return usable, violations


def blank_unusable_spaces(nodes: list) -> tuple[list, list[str]]:
    """space가 비어 있지 않은 문자열이 아닌 노드 행을 위반으로 돌려주고, 그 행은 space가 빈 사본으로 바꾼다.

    두 게이트는 space를 키로 쓰고 비교하므로 그 전에 이 함수를 부른다. 객체가 아닌 행은 그대로 둔다.
    """
    rows, violations = [], []
    for node in nodes:
        if isinstance(node, dict) and not _valid_id(node.get("space")):
            violations.append(f"node space 문자열 아님 또는 누락 {_short(node.get('id'))}")
            node = {**node, "space": ""}
        rows.append(node)
    return rows, violations


def _index_nodes(nodes: list[dict]):
    """문자열 id의 노드 행 전부와, 표현이 다른 행이 있는 id를 돌려준다."""
    rows = defaultdict(list)
    for node in nodes:
        ident = node.get("id")
        if _valid_id(ident):
            rows[ident].append(node)
    conflicting = {
        ident for ident, group in rows.items()
        if len({json.dumps(node, sort_keys=False, ensure_ascii=False) for node in group}) > 1
    }
    return rows, conflicting


def chunk_binding_violations(nodes: list[dict], chunks: list[dict]) -> list[str]:
    """청크마다 노드 결속 오류를 반환한다. score와 dangling이 함께 쓴다."""
    rows, conflicting = _index_nodes(nodes)
    violations = []
    counts = Counter(ident for ident in map(_chunk_id, chunks) if _valid_id(ident))
    for ident, count in counts.items():
        if count > 1:
            violations.append(f"chunk id 중복 {_short(ident)}")
        # 노드의 결함이므로 청크마다가 아니라 id마다 한 번 센다(#735).
        if ident in conflicting:
            violations.append(f"chunk node id 충돌 {_short(ident)}")
    for chunk in chunks:
        ident = _chunk_id(chunk)
        if not _valid_id(ident):
            violations.append(f"chunk id 문자열 아님 {_short(ident)}")
            continue
        group = rows.get(ident)
        if not group:
            violations.append(f"chunk id≠node {_short(ident)}")
            continue
        if ident in conflicting:
            continue  # 위에서 셌다.
        node = group[0]
        node_type = node.get("node_type", "Concept")
        if not is_hashable(node_type):
            continue  # node_type_violations가 보고한다.
        space = node.get("space")
        metadata = chunk.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        display_id = scalar_meta({"node_id": metadata.get("node_id")}).get("node_id")
        if space == "evidence":
            if display_id and not is_ref(display_id, rows):
                violations.append(f"chunk metadata node_id 팩에 없음 {_short(ident)}")
            continue
        if space not in RULE_SPACES:
            violations.append(f"chunk space 허용 밖 {_short(ident)}")
            continue
        if resolve_node_space_type(space, node_type)[0] != space:
            violations.append(f"chunk node 적재 space 불일치 {_short(ident)}")
        if metadata.get("space") != space:
            violations.append(f"chunk metadata space 불일치 {_short(ident)}")
        if display_id and display_id != ident:
            violations.append(f"chunk metadata node_id 불일치 {_short(ident)}")
    return violations


def evidence_node_violations(nodes: list[dict], chunks: list[dict]) -> list[str]:
    """evidence 노드 쪽 결속 오류를 반환한다. 종전 개수 판정을 대신하므로 dangling만 쓴다.

    nodes는 split_unusable_nodes를 거친 행이다. 잘못된 id는 그 함수가 이미 보고했다.
    """
    rows, conflicting = _index_nodes(nodes)
    chunk_ids = {ident for ident in map(_chunk_id, chunks) if _valid_id(ident)}
    violations = []
    for ident, group in rows.items():
        evidence_rows = sum(1 for node in group if node.get("space") == "evidence")
        if evidence_rows > 1:
            violations.append(f"evidence 노드 중복 {_short(ident)}")
        if evidence_rows and ident not in chunk_ids:
            violations.append(f"evidence chunk 미존재 {_short(ident)}")
        bound = any(node.get("space") in BOUND_SPACES for node in group)
        if bound and ident in conflicting and ident not in chunk_ids:
            violations.append(f"node id 충돌 {_short(ident)}")
    return violations
