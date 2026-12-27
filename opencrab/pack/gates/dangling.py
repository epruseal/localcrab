"""by-pack 산출물 무결성 점검 — dangling 엣지와 evidence/chunks 대사.

배경: 이전 증분에서 dangling 점검을 `source`/`target` 같은 **추측 키**로 인라인 수행해
전 엣지가 오탐으로 잡혔다. 교환 포맷의 실제 키는 엣지가 `source_id`/`target_id`,
노드가 `id` 다. 그 정본 키를 여기 한 곳에 고정해 추측을 원천 차단한다.

점검 두 가지 — **둘 다 판정에 반영한다.** 출력만 하고 판정에서 빠뜨리면 게이트가
초록인데 결함이 남는다:

  · dangling  — 모든 엣지의 `source_id`/`target_id` 가 `nodes.jsonl` 의 id 집합에 있다
  - 청크는 고유 id로 evidence, claim, policy 노드에 붙는다.
    evidence 노드는 같은 id의 청크를 갖고, 같은 id의 evidence 행은 한 줄이다.
    claim과 policy 청크는 metadata 공간과 검색 앵커가 노드와 일치해야 한다.
    같은 id의 노드 행은 전부 보고 판정하므로 행 순서는 결과를 바꾸지 않는다.
  - id나 space가 비어 있지 않은 문자열이 아닌 노드 행은 두 모드 모두 위반이다. 객체가 아닌 엣지 행과
    문자열이 아닌 엣지 참조는 dangling으로 센다.
  - `ev_lt_ok=True`는 기존 evidence 수 <= 청크 수 판정을 사용한다.
    evidence가 청크보다 많으면 이 완화 모드에서도 위반이다.
    이 레거시 모드는 청크 결속을 검사하지 않는다.
  - 적재기가 읽지 않는 최상위 필드가 엣지나 청크 행에 있으면 두 모드 모두 위반이다. 저장되지 않는다(#1168).

**판정만 하고 출력하지 않는다.** 어느 팩을 검사할지, 어떤 팩을 완화할지, 결과를 어떻게
보여줄지는 전부 호출자의 정책이다.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from opencrab.pack.gates.chunk_bindings import (
    blank_unusable_spaces,
    check_rows,
    chunk_binding_violations,
    count_distinct_ids,
    evidence_node_violations,
    is_ref,
    node_type_violations,
    split_unusable_nodes,
)
from opencrab.pack.jsonl_io import iter_jsonl, jsonl_exists
from opencrab.pack.schema import EDGE_KEY_ALIASES, unread_chunk_fields, unread_edge_fields

# 정본 키. 이 세 값이 이 모듈의 존재 이유다 — 추측 키로 인라인 점검하면 오탐이 난다.
EDGE_SRC = "source_id"
EDGE_TGT = "target_id"
NODE_ID = "id"


def check_pack(pack_dir: Path | str, *, ev_lt_ok: bool = False) -> dict[str, Any] | None:
    """팩 하나를 점검한다. 노드·엣지 파일이 없으면 `None`(검사 불가).

    반환 dict: `ok`·`nodes`·`edges`·`dangling`·`evidence`·`chunks`·`reasons`.
    `reasons` 는 위반 사유 목록이며 `ok` 가 True 면 빈 리스트다.
    """
    d = Path(pack_dir)
    nfile, efile, cfile = d / "nodes.jsonl", d / "edges.jsonl", d / "chunks.jsonl"
    if not (jsonl_exists(nfile) and jsonl_exists(efile)):
        return None

    extra: list[str] = []
    rows, unusable_spaces = blank_unusable_spaces(list(check_rows("node", iter_jsonl(nfile), extra)))
    # 노드 수와 evidence 수는 base처럼 입력 행으로 센다. 잘못된 행은 참조 판정에서만 빠진다.
    n_nodes = count_distinct_ids(rows)
    n_ev = sum(1 for row in rows if isinstance(row, dict) and row.get("space") == "evidence")
    # id를 집합 키로 쓰기 전에 문자열 id가 없는 행을 떼어 두 모드 모두 위반으로 보고한다.
    nodes, unusable_nodes = split_unusable_nodes(rows)
    ids = {row[NODE_ID] for row in nodes}
    n_edge = dangling = 0
    unread: Counter = Counter()
    for e in check_rows("edge", iter_jsonl(efile), extra):
        n_edge += 1
        if isinstance(e, dict):
            unread.update(("엣지", "properties", name) for name in unread_edge_fields(e))
        # 객체가 아닌 행과 문자열이 아닌 참조는 어떤 노드에도 닿지 않으므로 dangling이다.
        if (not isinstance(e, dict) or not is_ref(e.get(EDGE_SRC) or e.get("from_id"), ids)
                or not is_ref(e.get(EDGE_TGT) or e.get("to_id"), ids)):
            dangling += 1
    chunks = list(check_rows("chunk", iter_jsonl(cfile, missing_ok=True), extra, relaxed=ev_lt_ok))
    n_chunk = len(chunks)
    for chunk in chunks:
        if isinstance(chunk, dict):
            unread.update(("청크", "metadata", name) for name in unread_chunk_fields(chunk))

    reasons: list[str] = unusable_nodes + unusable_spaces
    if dangling:
        reasons.append("dangling>0")
    if ev_lt_ok:
        if n_ev > n_chunk:
            reasons.append("evidence<=chunks 위반")
    else:
        bindings = chunk_binding_violations(nodes, chunks) + evidence_node_violations(nodes, chunks)
        # 개수 사유는 결속 위반의 요약이므로 결속과 무관한 타입 오류로는 붙이지 않는다.
        if bindings and n_ev != n_chunk:
            reasons.append("evidence==chunks 위반")
        reasons.extend(bindings)
    reasons.extend(node_type_violations(rows))
    for (kind, home, name), count in sorted(unread.items()):
        alias = EDGE_KEY_ALIASES.get(name) if kind == "엣지" else None
        remedy = f"{alias!r}의 값과 다르다. 하나만 남긴다" if alias else f"{home}에 넣는다"
        reasons.append(f"{kind} 행 {count}줄의 최상위 필드 {name!r}은 저장되지 않는다. {remedy}")
    reasons.extend(extra)
    return {
        "ok": not reasons,
        "nodes": n_nodes,
        "edges": n_edge,
        "dangling": dangling,
        "evidence": n_ev,
        "chunks": n_chunk,
        "reasons": reasons,
    }
