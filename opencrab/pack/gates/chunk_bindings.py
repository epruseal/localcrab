"""score와 dangling의 기본 경로가 청크 결속을 함께 검사한다."""
from __future__ import annotations

import json
from collections import Counter

from opencrab.pack.normalize import chroma_safe_meta, resolve_node_space_type


def chunk_binding_violations(nodes: list[dict], chunks: list[dict]) -> list[str]:
    """청크의 노드 결속 오류와 본문이 없는 evidence를 반환한다."""
    by_id = {}
    originals = {}
    conflicting = set()
    for node in nodes:
        ident = node["id"]
        original = json.dumps(node, sort_keys=False, ensure_ascii=False)
        if ident in originals and originals[ident] != original:
            conflicting.add(ident)
        originals[ident] = original
        by_id[ident] = node

    counts = Counter(chunk["id"] for chunk in chunks)
    violations = []
    for ident, count in counts.items():
        if count > 1:
            violations.append(f"chunk id 중복 {str(ident)[:8]}")
    for chunk in chunks:
        ident = chunk["id"]
        short = str(ident)[:8]
        node = by_id.get(ident)
        if node is None:
            violations.append(f"chunk id≠node {short}")
            continue
        space = node.get("space")
        if space == "evidence":
            continue
        if space not in {"claim", "policy"}:
            violations.append(f"chunk space 허용 밖 {short}")
            continue
        if not isinstance(ident, str) or not ident:
            violations.append(f"chunk id 문자열 아님 {short}")
        if ident in conflicting:
            violations.append(f"chunk node id 충돌 {short}")
        effective, _ = resolve_node_space_type(space, node.get("node_type", "Concept"))
        if effective != space:
            violations.append(f"chunk node 적재 space 불일치 {short}")
        metadata = chunk.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if metadata.get("space") != space:
            violations.append(f"chunk metadata space 불일치 {short}")
        display_id = chroma_safe_meta(metadata).get("node_id")
        if display_id and display_id != ident:
            violations.append(f"chunk metadata node_id 불일치 {short}")
    for ident, node in by_id.items():
        if node.get("space") == "evidence" and ident not in counts:
            violations.append(f"evidence chunk 미존재 {str(ident)[:8]}")
    return violations
