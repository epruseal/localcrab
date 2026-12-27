"""팩 품질 채점 — 루브릭 100점.

루브릭: 9-space 커버리지(25) · 공간 균형(10) · 소스 커버리지(20) ·
        근거 추적성(20) · 참조 무결성(15) · 규모/풍부도(10).

**이름이 `grade_pack` 인 이유.** 이 패키지에는 이미 `opencrab/ontology/pack_registry.py`
의 `_score_pack`(질의 적합도 랭킹)이 있고, 그쪽은 `float` 를 돌려주며 pack_id 완전일치에
`+100.0` 을 준다 — 이 루브릭의 "100점 만점"과 **숫자까지 같다.** 같은 이름이면 리뷰어와
미래의 자신을 확실히 속인다. 신규 진입자가 양보한다.

`opencrab/pack/assembler.py` 의 `_quality_report` 와도 다르다. 그쪽은 조립 산출물의
자체 점검(status pass/warn, checks 6종)이고, 이쪽은 **교환 포맷 팩의 품질 등급**이다.

**판정만 하고 출력하지 않는다.** 형식·argv·종료코드는 호출자 CLI 몫이다. 이전 판은
파일 전체가 모듈 최상위라 import 즉시 argv 를 읽고 `sys.exit(2)` 했다 — 라이브러리로
쓸 수 없었고, import 만으로 죽는 형태였다.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from opencrab.common.provenance import Coverage
from opencrab.ontology.claim_status import CLAIM
from opencrab.pack.gates.chunk_bindings import (
    blank_unusable_spaces,
    check_rows,
    chunk_binding_violations,
    count_distinct_ids,
    is_hashable,
    is_ref,
    node_type_violations,
    split_rows,
    split_unusable_nodes,
)
from opencrab.pack.gates.relations import count_rows, count_version_edges, is_own_row
from opencrab.pack.jsonl_io import iter_jsonl
from opencrab.pack.normalize import resolve_node_space_type
from opencrab.pack.schema import SPACE_DEFAULT_TYPE, absorb_legacy_top_level

NSPACES = ["subject", "community", "policy", "claim", "concept",
           "resource", "evidence", "lever", "outcome"]


def _type_after_load(row: dict) -> str:
    """적재기가 저장할 노드 유형. 글이 아닌 유형은 공간의 기본 유형이고, 문법에 없는 공간이면 빈 글이다."""
    space, node_type = row.get("space", "concept"), row.get("node_type", "Concept")
    if not isinstance(space, str):
        space = ""
    if not isinstance(node_type, str):
        node_type = SPACE_DEFAULT_TYPE.get(space, ("", ""))[1]
    space, node_type = resolve_node_space_type(space, node_type)
    return node_type if space in SPACE_DEFAULT_TYPE else ""


def grade_pack(pack_dir: Path | str, expected_sources: int | None = None) -> dict[str, Any]:
    """팩 하나를 채점한다. `nodes.jsonl` 이 없으면 `None`.

    반환 dict: `total`(0~100) · `sections`(항목별 점수) · `report`(표시용 줄 목록) ·
    `gaps`(감점 사유) · `counts` · `relations`(유형 스키마의 관계 요구마다 노드 수와 채우지 못한 수, #1093).

    `expected_sources` 생략 시 resource 노드 수로 자동 산정한다.
    """
    d = Path(pack_dir)

    extra: list[str] = []

    def load(kind):
        return list(check_rows(kind, iter_jsonl(d / f"{kind}s.jsonl", missing_ok=True), extra))

    nodes = load("node")
    edges = load("edge")
    chunks = load("chunk")
    if not nodes:
        return None
    # counts와 규모 항목은 base처럼 입력 행 수를 쓴다. 아래에서 떼어 내는 행도 센다.
    counts = {"nodes": len(nodes), "edges": len(edges), "chunks": len(chunks)}
    given_nodes = [n for n in nodes if isinstance(n, dict)]
    nodes, unusable_spaces = blank_unusable_spaces(nodes)
    # 공간 분포, 균형, 미상 키, 보고서도 입력 객체 행을 센다. 참조 판정만 걸러진 행을 쓴다.
    object_nodes = [n for n in nodes if isinstance(n, dict)]
    # id를 키로 쓰기 전에 문자열 id가 없는 노드 행과 객체가 아닌 행을 떼어 참조 무결성 위반으로 센다.
    nodes, unusable_nodes = split_unusable_nodes(nodes)
    edges, unusable_edges = split_rows(edges, "edge")
    chunks, unusable_chunks = split_rows(chunks, "chunk")

    force_src = expected_sources
    # 엣지 포맷 정규화: 대량 import 포맷(from_id/to_id/relation) → 채점 포맷(source_id/target_id/label)
    for e in edges:
        if "source_id" not in e and "from_id" in e:
            e['source_id'] = e['from_id']
        if "target_id" not in e and "to_id"   in e:
            e['target_id'] = e['to_id']
        if "label" not in e and "relation" in e:
            e['label'] = e['relation']

    nid = {n["id"]: n for n in nodes}
    by_space = defaultdict(list)
    for n in object_nodes:
        by_space[n['space']].append(n)
    res_ids = {n["id"] for n in nodes if n["space"] == "resource"}

    report, gaps = [], []
    def line(s):
        report.append(s)

    # ── 1. 9-space 커버리지 (25) ──
    s1 = 25
    for sp in NSPACES:
        cnt = len(by_space.get(sp, []))
        if cnt == 0:
            s1 -= 8
            gaps.append(f"[space] '{sp}' 공간 비어있음")
        elif cnt < 3:
            s1 -= 3
            gaps.append(f"[space] '{sp}' 노드 {cnt}개(<3)")
    s1 = max(0, s1)
    line(f"1. 9-space 커버리지     : {s1}/25   ({ {sp:len(by_space.get(sp,[])) for sp in NSPACES} })")

    # ── 2. 공간 균형 (10) — evidence 제외 ──
    non_ev = [n for n in object_nodes if n["space"] != "evidence"]
    sp_cnt = Counter(n["space"] for n in non_ev)
    total_ne = max(1, len(non_ev))
    # **비-evidence 가 하나도 없는 팩이 있다.** 그러면 `most_common(1)[0]` 이
    # `IndexError` 로 죽는다 — 채점기는 어떤 팩 모양에도 **리포트를 내야지 크래시하면
    # 안 된다**(2026-08-11 리뷰 지적). 균형은 "최다 space 가 얼마나 차지하는가"인데
    # 셀 것이 없으면 편중도 없다: 0 으로 본다.
    top_sp, top_n = sp_cnt.most_common(1)[0] if sp_cnt else ("(없음)", 0)
    ratio = top_n / total_ne
    if ratio <= 0.60:
        s2 = 10
    else:
        s2 = max(0, round(10 - (ratio - 0.60) * 50))
        gaps.append(f"[balance] '{top_sp}'가 비-evidence의 {ratio:.0%} 점유(>60%)")
    line(f"2. 공간 균형            : {s2}/10   (최다 비-evidence space '{top_sp}' {ratio:.0%})")

    # ── 3. 소스 커버리지 (20) — 청크 보유 소스 / 기대 소스 수 ──
    # 기대 소스 수는 분포 지표처럼 입력 resource 행으로 센다.
    n_res = count_distinct_ids([n for n in object_nodes if n["space"] == "resource"])
    expected_src = force_src if force_src else max(1, n_res)
    # 결측(None)·빈 문자열은 source 문자열로서 절대 계수되지 않는다(2026-08-13
    # 리뷰 결함 폐쇄) — 종전엔 `{c.get("source") for c in chunks}` 가 source 없는
    # 청크의 None 을 그대로 집합에 넣어 "소스 1개"로 잘못 세었다(document_id
    # 필드로만 소스를 표현하는 팩이 커버리지 0으로 억울하게 감점됨). 그 청크에
    # 유효한 resource `document_id` 가 있으면(무관 id 는 제외 — 합성 반례 0점
    # 유지) 폴백으로 그 resource 를 계수한다. source 문자열과 resource ID 가
    # 우연히 충돌하면 같은 원소로 뭉쳐 dedup 이 과소 방향으로만 틀어진다(과다
    # 계수는 없다).
    src_with_chunk = set()
    for c in chunks:
        s = c.get("source")
        if isinstance(s, str) and s:
            src_with_chunk.add(s)
        else:
            d_id = c.get("document_id")
            if is_ref(d_id, res_ids):         # resource 소속 검증형 폴백
                src_with_chunk.add(d_id)
    got = len(src_with_chunk)
    cov = min(1.0, got / expected_src)
    s3 = round(20 * cov)
    if got < expected_src:
        gaps.append(f"[source] 청크 보유 소스 {got}/{expected_src}")
    line(f"3. 소스 커버리지        : {s3}/20   (청크 보유 소스 {got}/{expected_src})")

    # ── 4. 근거 추적성 (20) — 유형 스키마가 요구하는 evidence 연결(#1093) ──
    # 적재한 뒤의 그래프에 남을 엣지만 센다. claim→resource처럼 적재기가 버리는 엣지는 근거가 아니다.
    # space가 없는 행은 적재기가 concept로 저장하므로 비우기 전의 행을 준다.
    requirements, stored = count_rows(given_nodes, edges)
    for node_id, node_type, _space in stored.values():
        requirements.judge(node_id, node_type)

    def evidence_rules(rules):
        return [rule for rule in rules if rule.asks_evidence]

    def traced(row):
        return (is_ref(row.get("id"), stored)
                and not evidence_rules(requirements.unmet(row["id"], _type_after_load(row))))
    # 분모는 기대치이므로 입력 행으로 센다. 연결 판정(분자)만 문자열 id를 요구한다. 판정하지 않는 id는 뺀다.
    need = [n for n in given_nodes if evidence_rules(requirements.requirements(_type_after_load(n)))
            and not is_own_row(str(n.get("id")), _type_after_load(n))]
    unlinked = [n for n in need if not traced(n)]
    unsupported = [node_id for node_id in requirements.promoted if evidence_rules(requirements.unmet(node_id, CLAIM))]
    linked = len(need) - len(unlinked)
    rate = linked / max(1, len(need))
    s4 = 20 if rate >= 0.90 else max(0, round(20 * rate / 0.90))
    if rate < 0.90:
        # 적재기처럼 label이 없으면 id를 쓴다. 걸러진 끝점 때문에 새로 이 줄에 오는 노드도 있다.
        gaps.append(f"[trace] 추적성 {rate:.0%}(<90%) 미연결 예: {[n.get('label', n.get('id')) for n in unlinked[:8]]}")
    line(f"4. 근거 추적성          : {s4}/20   ({linked}/{len(need)} = {rate:.0%})")

    # ── 5. 참조 무결성 (15) ──
    details = unusable_nodes + unusable_spaces + unusable_edges + unusable_chunks + node_type_violations(object_nodes)
    viol = len(details)
    for e in edges:
        if not is_ref(e.get("source_id"), nid):
            viol += 1
            details.append(f"edge src 미존재 {str(e.get('id'))[:8]}")
        if not is_ref(e.get("target_id"), nid):
            viol += 1
            details.append(f"edge tgt 미존재 {str(e.get('id'))[:8]}")
    for c in chunks:
        if not is_ref(c.get("document_id"), res_ids):
            viol += 1
            details.append(f"chunk doc_id≠resource {str(c.get('id'))[:8]}")
    binding_violations = chunk_binding_violations(nodes, chunks)
    viol += len(binding_violations)
    details.extend(binding_violations)
    # evidence_index 연속성 (없으면 미인덱싱으로 위반 처리)
    by_src = defaultdict(list)
    missing_idx = 0
    for c in chunks:
        # 명시적 `"metadata": null` 이면 `.get("metadata", {})` 의 기본값은 적용되지
        # 않는다(키가 존재하므로) — 그대로 `.get()` 을 부르면 `AttributeError` 로
        # 채점 전체가 죽는다(2026-08-13 리뷰 지적). `or {}` 로 None 도 흡수하지만
        # dict 도 None 도 아닌 값(문자열 등)은 truthy 라 `or {}` 를 통과해 버려
        # 여전히 AttributeError 로 죽는다(2026-08-13 리뷰 지적 #2) — dict 여부를
        # 직접 검사한다("어떤 팩 모양에도 리포트를 낸다" 계약).
        _meta = c.get("metadata")
        ei = (_meta if isinstance(_meta, dict) else {}).get("evidence_index")
        if ei is None:
            missing_idx += 1
            continue
        src = c.get("source")
        if not (isinstance(src, str) and src):
            src = None
            # source 결측 청크를 전부 같은 None 키로 묶으면 서로 무관한 청크들이
            # 한 그룹으로 뭉쳐 evidence_index 연속성을 오판한다(2026-08-13 리뷰
            # 지적). 섹션 3(소스 커버리지)과 같은 검증형 폴백을 쓴다 — source 가
            # 없으면 document_id 가 실제 resource 일 때만 그 resource 를 그룹 키로
            # 쓴다. 폴백도 안 되면(무관 document_id) 어느 그룹에도 넣지 않는다 —
            # 귀속 불가능한 청크를 억지로 묶는 것보다 연속성 판정에서 제외하는
            # 편이 안전하다.
            d_id = c.get("document_id")
            if is_ref(d_id, res_ids):
                src = d_id
        if src:
            by_src[src].append(ei)
    if missing_idx:
        viol += 1
        details.append(f'evidence_index 미부여 {missing_idx}건')
    for src, idxs in by_src.items():
        # 숫자가 아닌 값이 섞이면 정렬이 예외를 내므로 정렬 전에 불연속으로 본다.
        numeric = all(isinstance(i, (int, float)) and not isinstance(i, bool) for i in idxs)
        if not numeric or sorted(idxs) != list(range(1, len(idxs)+1)):
            viol += 1
            details.append(f'evidence_index 불연속 @{src}')
    # 노드 커스텀 필드 위치 — 최상위에 펼쳐져 있으면 소비자가 못 읽어 라이브에서 소실된다.
    # 로더(load_local_packs.transform_node)·MCP pack_ingest·build_pack_zip·split_by_pack이
    # 모두 중첩 "properties"만 읽는다. 2026-08-03 실측에서 많은 팩의 필드가
    # 이 형태로 죽어 있었고 어떤 게이트도 잡지 못했다. 팩당 1건으로 집계한다.
    struct_keys = {"id", "workspace_id", "label", "node_type", "space",
                    "source_type", "created_at", "properties", "degree"}
    stray_keys = Counter()
    for n in object_nodes:
        for k in n:
            if k not in struct_keys:
                stray_keys[k] += 1
    details.extend(extra)
    viol += len(extra)
    s5 = max(0, 15 - viol * 3)
    # 감점하지 않고 경고만 한다. 감점하면 -3이 pack_gate의 SCORE_THRESHOLD(90)를 넘겨
    # 통과하던 팩 일부를 신규 FAIL로 만들고, gate_check_packs가 그 팩들을 적재 대상에서
    # 뺀다. 로더가 레거시 최상위를 흡수하게 만든 목적과 정면으로 상쇄된다(2026-08-03 실측
    # 확인). 형태 이탈 차단은 생산자 계층(pack_lib.validate)이 맡는다.
    if stray_keys:
        gaps.append(f"[shape] 노드 최상위 비구조 키 {len(stray_keys)}종 {sum(stray_keys.values())}건 "
                    f"{sorted(stray_keys)[:5]} — 로더가 흡수하므로 라이브 도달은 되나 "
                    f"재빌드로 중첩 properties에 옮기는 것을 권장 (감점 없음)")
    if viol:
        gaps.append(f'[integrity] 위반 {viol}건: {details[:5]}')
    line(f"5. 참조 무결성          : {s5}/15   (위반 {viol}건)")

    # ── 6. 규모/풍부도 (10) ──
    s6 = 10
    for label, val, thr in [("nodes",counts["nodes"],250),("edges",counts["edges"],300),("chunks",counts["chunks"],120)]:
        if val < thr:
            s6 -= 3
            gaps.append(f'[scale] {label}={val}(<{thr})')
    s6 = max(0, s6)
    line(f"6. 규모/풍부도          : {s6}/10   (nodes={counts['nodes']} edges={counts['edges']} chunks={counts['chunks']})")

    total = s1+s2+s3+s4+s5+s6
    line("─"*52)
    types = [n.get("node_type") for n in object_nodes]
    line(f"   node_type: {dict(Counter(t for t in types if is_hashable(t)))}")
    unhashable_types = sum(1 for t in types if not is_hashable(t))
    if unhashable_types:
        line(f"   node_type 해시 불가 {unhashable_types}건")
    relations = requirements.report()
    if relations:
        line("   관계 요구 미달(감점 없음): " + "; ".join(
            f"{r['node_type']} {r['requires']} {r['unmet']}/{r['nodes']}" for r in relations))
    if unsupported:
        line(f"   근거 없는 promoted 주장(감점 없음): {len(unsupported)}건 예: {unsupported[:8]}")
    count_version_edges(d / "versions.jsonl", stored, requirements.basis)
    causal_edges = requirements.basis.report()
    if causal_edges:
        line("   인과 관계의 방법과 근거 누락(감점 없음): " + "; ".join(
            f"{r['relation']} 방법 {r['without_method']}/{r['edges']}, 근거 {r['without_evidence_ids']}/{r['edges']}"
            + (f" 예: {r['sample']}" if r["sample"] else "") for r in causal_edges))
    coverage = Coverage()
    for n in object_nodes:
        if n["space"] == "evidence":
            readable = isinstance(n.get("properties") or {}, dict)
            coverage.add("evidence_nodes", absorb_legacy_top_level(n) if readable else {}, n.get("workspace_id"), n.get("id"))
    for c in chunks:
        if isinstance(c.get("metadata"), dict):
            coverage.add("chunks", c["metadata"], c.get("workspace_id"), c.get("id"))
        else:
            coverage.add("chunks", {})
    origin = coverage.report(("evidence_nodes", "chunks"))
    line("   출처(감점 없음, 정한 자리+옛 이름): " + "; ".join(
        f"{kind} " + ", ".join(f"{name} {count['stored']}+{count['old_names']}/{part['rows']}"
                               for name, count in part["fields"].items())
        for kind, part in origin.items()))
    if gaps:
        line("\n[갭 목록]")
        for g in gaps:
            line('  - ' + g)
    line("\n"+"="*52)
    return {
        "total": total,
        "sections": {"space": s1, "balance": s2, "source": s3,
                     "trace": s4, "integrity": s5, "scale": s6},
        "report": report,
        "gaps": gaps,
        "counts": counts,
        "relations": relations,
        "promoted_without_evidence": {"count": len(unsupported), "samples": unsupported[:20]},
        "causal_edges": causal_edges,
        "provenance": origin,
    }
