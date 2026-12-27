"""팩 소스 행 → 라이브 스토어 표현의 **순수** 정규화 계층.

여기 있는 것은 전부 부작용 없는 결정적 변환이다 — 스토어 쓰기·env·파일 I/O 없음.
적재 경로, 증분 대조, 문법 정합 게이트가 **같은 함수**를 봐야 하므로 이 모듈이 정본이다.

**왜 분리했는가.** 2026-08-04 이관 전에는 같은 판정이 세 곳에 있었다:
  1. 적재기의 엣지 해석부 인라인 (실제 적재 경로, 정본)
  2. 문법 정합 게이트의 재구현
  3. 엣지 skip 리포트가 표만 가져다 자체 해석
게이트가 정본을 재구현하면 게이트 통과가 적재 성공을 뜻하지 않게 된다. 실제로
`transform_node` 가 커스텀 필드를 못 읽어 그 필드가 라이브에 도달하지 못한 사고와
같은 계층 문제다. 해석은 `resolve_node_space_type()` / `resolve_edge()` 하나뿐이다.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from opencrab.common import provenance
from opencrab.common.graph_identity import without_other_space
from opencrab.common.pack_tags import apply_pack_tag
from opencrab.grammar.manifest import NODE_TYPE_SPACE, SPACES, space_for_node_type
from opencrab.pack.schema import (
    NODE_TYPE_OVERRIDE,
    SPACE_DEFAULT_TYPE,
    absorb_legacy_top_level,
)
from opencrab.schemas.loader import installed_schema
from opencrab.stores._graph_common import _valid_space

# 저장소 밖의 적재 스크립트가 쓰는 이름이다(#1105).
_GRAMMAR_NODE_TYPES: frozenset[str] = frozenset(NODE_TYPE_SPACE)

# 세 표는 **불변**이다. 모듈 최상단의 평범한 dict/set 이면 소비자 한 곳이
# `REL_MAP["X"] = ...` 한 줄로 적재기·게이트·리포트의 판정을 전역에서 바꿀 수 있다 —
# 적대 검증이 실증했다(REL_MAP_ISOLATED: False, 2026-08-04). 지금 그런 코드는 없지만
# 표를 정본으로 모은 목적이 "판정이 한 곳에서만 정해진다"이므로 가능성 자체를 없앤다.
#
# 원본 graphrag/dump 관계 → 9-space 정규화 관계
REL_MAP: Mapping[str, str] = MappingProxyType({
    # 외부 GraphRAG 내보내기 (부품 목록)
    "HAS_ASSEMBLY":        "part_of",       # 반전: Vehicle→Assembly → Assembly part_of Vehicle
    "HAS_PART":            "part_of",       # 반전: Assembly→Part → Part part_of Assembly
    "HAS_PART_NUMBER":     "related_to",    # concept→concept
    "SHOWN_IN":            "mentions",      # 반전: Part→Diagram → Diagram mentions Part (resource→concept)
    "USED_IN_MODEL":       "part_of",
    "INSTANCE_OF":         "subclass_of",
    "USES_CANONICAL_PART": "related_to",
    # 대화 기록 팩
    "HAS_SESSION":         "contains",      # resource/Project → evidence/LogEntry
    # 디자인 시스템 팩
    "ACHIEVES":            "contributes_to",  # concept→outcome
    "ENABLES":             "contributes_to",  # concept→outcome
    "AFFECTS":             "optimizes",       # lever→outcome
    "HAS_CHUNK":           "contains",        # resource→evidence
    "HAS_RESOURCE":        "owns",            # subject→resource
    "HAS_TOKEN_CATEGORY":  "mentions",        # resource→concept
    "SERVES":              "serves",          # concept→community
    "HAS_MARKUP":          "has_markup",      # concept→resource
    "HAS_STYLE":           "has_style",       # concept→resource
    "HAS_COMPONENT":       "has_component",   # subject→concept
    "ENSURES":             "ensures",         # policy→outcome
    "COMPLIES_WITH":       "complies_with",   # claim→policy
    "HAS_VARIANT":         "has_variant",     # concept→lever
    "GUIDED_BY":           "guided_by",       # concept→claim
    "DEFINES":             "defines",         # resource→policy, subject→concept
    "HAS_CATEGORY":        "has_category",    # subject→subject
    "HAS_MODE":            "has_mode",        # resource→lever
    "STATES":              "states",          # resource→claim
    "PROTECTS":            "protects",        # policy→community
    # SUPPORTS: 공간쌍별로 다르게 처리 → LABEL_SPACE_OVERRIDE 참조
    # claim→evidence 는 반전해서 evidence→claim:supports
    # 나머지(claim→outcome 등)는 아래 기본값 사용
    "SUPPORTS":            "supports",
    # 법령과 지침 팩
    "EVIDENCES":           "contains",        # resource→evidence
    "CITES":               "cites",           # policy→evidence
    "GOVERNS":             "governs",         # subject→claim, subject→policy
    "MEASURED_BY":         "measured_by",     # subject→lever
    "TARGETS":             "targets",         # subject→outcome
    "HAS_DOMAIN":          "has_domain",      # subject→subject
    # 공통 canonical (대문자 → lowercase 정규화)
    "DESCRIBES":           "describes",
    "CONTAINS":            "contains",
    "MENTIONS":            "mentions",
    "OWNS":                "owns",
    "DERIVED_FROM":        "derived_from",
    "EVIDENCED_BY":        "evidenced_by",
    "CLUSTERS":            "clusters",
    "PART_OF":             "part_of",
    "DEPENDS_ON":          "related_to",
    "SCOPES":              "scopes",
    "REQUIRES_APPROVAL":   "governs",
    "CONTRIBUTES_TO":      "contributes_to",
    "PREDICTS":            "related_to",
    "STABILIZES":          "optimizes",
    "CONSTRAINS":          "governs",
    "OPTIMIZES":           "optimizes",
    "RAISES":              "raises",
    "LOWERS":              "lowers",
    "RELATED_TO":          "related_to",
    # 인용문 팩
    "EXEMPLIFIES":         "exemplifies",     # evidence→concept: exemplifies (supports 아님)
})

# 원본 방향을 반전시켜야 하는 관계
REVERSE_RELATIONS: frozenset[str] = frozenset({
    "HAS_ASSEMBLY",
    "HAS_PART",
    "SHOWN_IN",
})

# (label, src_space, tgt_space) → (relation, reverse)
# REL_MAP이 공간쌍을 구분 못 하는 경우 명시 매핑. 3-tuple로 정확히 분기.
LABEL_SPACE_OVERRIDE: Mapping[tuple[str, str, str], tuple[str, bool]] = MappingProxyType({
    ("STABILIZES", "lever", "outcome"): ("stabilizes", False),
    ("CONSTRAINS", "policy", "lever"): ("constrains", False),
    # ── SUPPORTS ─────────────────────────────────────────────────────────────
    ("SUPPORTS", "claim",     "evidence"): ("supports",      True),   # 반전 → evidence→claim:supports
    ("SUPPORTS", "claim",     "outcome"):  ("supports",      False),  # claim→outcome:supports
    ("SUPPORTS", "lever",     "evidence"): ("evidenced_by",  False),
    ("SUPPORTS", "policy",    "evidence"): ("supports",      False),  # 문법의 뜻이 "정책이 근거의 뒷받침을 받는다"다
    ("SUPPORTED_BY", "policy", "evidence"): ("supports",     False),
    ("SUPPORTS", "outcome",   "evidence"): ("evidenced_by",  False),
    ("SUPPORTS", "concept",   "evidence"): ("evidenced_by",  False),
    ("SUPPORTS", "community", "evidence"): ("evidenced_by",  False),
    ("SUPPORTS", "subject",   "evidence"): ("evidenced_by",  False),
    ("SUPPORTS", "resource",  "evidence"): ("derived_from",  False),
    # ── CITES ─────────────────────────────────────────────────────────────────
    ("CITES",    "resource",  "evidence"): ("derived_from",  False),  # article→evidence
    # ── DEFINES ───────────────────────────────────────────────────────────────
    ("DEFINES",  "concept",   "concept"):  ("related_to",    False),  # 표준 관계로 흡수
    # ── MEASURED_BY ───────────────────────────────────────────────────────────
    ("MEASURED_BY", "concept", "concept"):  ("related_to",    False),  # 표준 관계로 흡수
    ("MEASURED_BY", "concept", "claim"):    ("measured_by",   False),  # grammar 보강
    ("MEASURED_BY", "concept", "lever"):    ("measured_by",   False),  # grammar 보강
    ("MEASURED_BY", "concept", "resource"): ("measured_by",   False),  # grammar 보강
    # ── TARGETS ───────────────────────────────────────────────────────────────
    ("TARGETS",  "concept",   "outcome"):  ("contributes_to", False),  # 표준 관계로 흡수
    # ── GOVERNS ───────────────────────────────────────────────────────────────
    ("GOVERNS",  "concept",   "policy"):   ("governs",       False),  # grammar 신규
    ("GOVERNS",  "concept",   "resource"): ("governs",       False),  # grammar 보강
    # ── HAS_DOMAIN ────────────────────────────────────────────────────────────
    ("HAS_DOMAIN", "policy",  "concept"):  ("scopes",        False),  # grammar 신규
    # ── CITES ─────────────────────────────────────────────────────────────────
    ("CITES",      "resource", "resource"): ("cites",        False),  # Law→LawText
    # ── EVIDENCED_BY ──────────────────────────────────────────────────────────
    ("EVIDENCED_BY", "resource", "evidence"): ("contains",   False),  # resource→evidence: contains
    ("EVIDENCED_BY", "claim",    "evidence"): ("supports",   True),   # 반전 → evidence→claim:supports
    # ── SCOPES ────────────────────────────────────────────────────────────────
    ("SCOPES",       "policy",   "resource"): ("classifies", False),  # policy→resource: classifies (scopes 없음)
    # ── 대화 아카이브 팩 (2026-07-05) ────────────────
    # supported_by(claim→evidence)는 evidence_for의 역방향 중복이라 의도적 미매핑(skip). 같은 근거의 중복 적재를 막는다
    ("ORGANIZES",    "concept",  "evidence"): ("evidenced_by", False),  # 세션조직 concept→turn evidence
    ("ORGANIZES",    "resource", "resource"): ("cites",        False),  # 세션→세션 조직
    ("CONTAINS_TURN", "evidence", "concept"): ("describes",    False),  # LogEntry→Topic. 주장→개념은 이 뜻이 아니다
    ("PRODUCED",     "subject",  "evidence"): ("evidenced_by", False),  # 발화 주체→evidence
    ("HAS_EVIDENCE", "resource", "evidence"): ("contains",     False),  # 세션문서→turn
    ("EVIDENCE_FOR", "evidence", "claim"):    ("supports",     False),  # turn→claim
    ("HAS_CLAIM",    "resource", "claim"):    ("states",       False),  # 세션문서→claim
    ("CONSTRAINS",   "policy",   "resource"): ("restricts",    False),  # 정책→세션 제약
    ("ORGANIZES",    "concept",  "resource"): ("governs",      False),  # 세션조직 concept→세션문서
    ("ABOUT",        "resource", "concept"):  ("mentions",     False),  # 세션문서→주제 concept
    ("SUPPORTS_OUTCOME", "claim", "outcome"): ("supports",     False),  # claim→성과 (2026-07-06 회수)
    ("MENTIONS_MODEL", "resource", "concept"): ("mentions",    False),  # 세션→모델 concept (2026-07-06 회수)
    ("ABOUT",        "claim",    "concept"):  ("describes",    False),  # 주장→주제 concept (#1114)
    ("HAS_SESSION",  "community", "resource"): ("clusters",    False),  # 묶음→구성원 자료 (#1114)
    # (미매핑 의도적 skip: claim→evidence supported_by=evidence_for 중복,
    #  concept→claim organizes=grammar 쌍 부재)
    # ── 관찰이 가리키는 자료 (#1114). 무엇으로 가리키는지는 아래 LABEL_KIND ──────
    ("LINKS_TO",       "evidence", "resource"): ("cites",      False),
    ("HAS_ATTACHMENT", "evidence", "resource"): ("cites",      False),
    # ── 의존과 방향 없는 영향 (#1114) ─────────────────────────────────────────
    ("DEPENDS_ON",   "concept",  "concept"):  ("depends_on",   False),
    ("AFFECTS",      "lever",    "outcome"):  ("affects",      False),
    ("INFLUENCES",   "lever",    "outcome"):  ("affects",      False),
    # ── 행정 문서 팩 ────────────────────────────────────────────────────────
    ("CONTAINS",     "policy",   "evidence"): ("cites",      False),  # policy→evidence: cites
    ("MENTIONS",     "resource", "resource"): ("cites",      False),  # resource→resource: cites
    ("CONTAINS",     "resource", "resource"): ("cites",      False),  # resource→resource: cites
    ("DESCRIBES",    "resource", "concept"):  ("mentions",   False),  # resource→concept: mentions
    ("EVIDENCED_BY", "concept",  "resource"): ("measured_by",False),  # concept→resource: measured_by
    ("CITES",        "policy",   "resource"): ("classifies", False),  # policy→resource: classifies
    ("REQUIRES_APPROVAL","policy","subject"): ("requires_approval", False),  # policy→subject: requires_approval
    ("PREDICTS",     "concept",  "outcome"):  ("predicts",   False),  # concept→outcome: predicts
    ("AFFECTS",      "lever",    "concept"):  ("affects",    False),  # lever→concept: affects
    ("CONSTRAINS",   "concept",  "outcome"):  ("constrains", False),  # concept→outcome: constrains
    ("PART_OF",      "resource", "concept"):  ("mentions",   False),  # resource→concept: mentions
    # AdminRule/Guideline → resource/Document 전환 후 처리
    ("DEFINES",      "resource", "resource"): ("cites",      False),  # resource→resource: cites (AdminRule→Guideline)
    ("COMPLIES_WITH","claim",    "resource"): ("states",     True),   # 반전 → resource→claim:states
    ("SCOPES",       "resource", "concept"):  ("mentions",   False),  # resource→concept: mentions
})

# (label, src_space, tgt_space) → 엣지 속성 kind. 관계 이름이 `cites` 하나로 모이므로 라벨의 뜻을 여기 남긴다.
LABEL_KIND: Mapping[tuple[str, str, str], str] = MappingProxyType({
    ("LINKS_TO", "evidence", "resource"): "link",
    ("HAS_ATTACHMENT", "evidence", "resource"): "attachment",
})

# (label, src_space, tgt_space) → #1114 앞에서 저장하던 관계. 새 이름의 저장이 실패하면 적재기가 옛 엣지를 남긴다.
FORMER_RELATION: Mapping[tuple[str, str, str], str] = MappingProxyType({
    ("DEPENDS_ON", "concept", "concept"): "related_to",
    ("SUPPORTS", "policy", "evidence"): "cites",
    ("AFFECTS", "lever", "outcome"): "optimizes",
})


def _json_text(value) -> str | None:
    """값의 JSON 글. JSON이나 UTF-8로 적을 수 없으면 None이다."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        text.encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None
    return text


def flatten_props(d: dict) -> dict:
    """노드와 엣지의 속성 값(#1108). 원시값과 원시값의 목록은 그대로, null은 빈 글, 나머지는 JSON 글이다.

    NaN이나 고립 서러게이트가 든 목록은 그래프 저장소가 거부하므로 글로 적는다.
    """
    out: dict = {}
    for k, v in d.items():
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
        elif v is None:
            out[k] = ""
        else:
            text = _json_text(v)
            if text is None:
                out[k] = str(v)
            elif isinstance(v, list) and all(isinstance(i, (str, int, float, bool)) for i in v):
                out[k] = v
            else:
                out[k] = text
    return out


def _keep_origin(out: dict, raw: Mapping | None) -> dict:
    """정제한 `out`에 원본 행의 출처(`provenance`)만 객체로 되돌린다(#1092). JSON으로 적을 수 없는 객체는 글로 남는다."""
    value = raw.get(provenance.KEY) if isinstance(raw, Mapping) else None
    if isinstance(value, dict) and _json_text(value) is not None:
        out[provenance.KEY] = value
    return out


def fill_kind(props: dict, label: str, from_space: str, to_space: str) -> None:
    """라벨이 뜻하는 `kind`를 적는다. 팩이 적은 값은 비어 있어도 그대로 둔다(#1114)."""
    kind = LABEL_KIND.get(((label or "").upper(), from_space, to_space))
    if kind and "kind" not in props:
        props["kind"] = kind


def edge_properties(pack_name: str, row: dict, label: str, from_space: str, to_space: str) -> dict:
    """팩 소스 엣지 행 → 저장할 속성. 적재와 판본 이관이 함께 쓴다(#1108). 두 끝과 관계는 넣지 않는다.

    팩 태그는 행의 속성을 합친 뒤에 붙인다. 파일에 든 다른 팩의 `pack_id`가 소유를 바꾸지 못하며, 그 값은
    `origin_pack_id`로 남는다. 파일의 `source_label`이 비어 있으면 행의 라벨을 적는다.
    """
    props = flatten_props(row.get("properties") or {})
    fill_kind(props, label, from_space, to_space)
    props["source_label"] = props.get("source_label") or label
    if props.get("pack_id") and props["pack_id"] != pack_name:
        props["origin_pack_id"] = props["pack_id"]
    apply_pack_tag(props, pack_name)
    return props


def scalar_meta(d: dict) -> dict:
    """청크 메타데이터를 스칼라(str/int/float/bool)만 남도록 정제한다.

    flatten_props와 달리 list 와 객체를 str() 로 직렬화하고 None 은 키를 제거한다. 저장된 벡터와
    doc_sources(JSON TEXT)가 이 규칙으로 만들어졌으므로 규칙을 바꾸면 다음 적재가 모든 행을
    바뀐 것으로 본다.
    """
    out: dict = {}
    for k, v in (d or {}).items():
        if v is None:
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
        else:
            out[k] = str(v)
    return out


# 저장소 밖의 적재 스크립트가 쓰는 옛 이름(#773).
chroma_safe_meta = scalar_meta


def resolve_node_space_type(space: str, node_type: str) -> tuple[str, str]:
    """원본 (space, node_type) → **적재기가 실제로 쓰는** (space, node_type).

    transform_node 의 앞부분을 그대로 뽑은 것이다. 문법 정합 게이트가 이 판정을
    재구현하면 게이트 통과가 적재 성공을 뜻하지 않게 되므로 양쪽이 이 함수를 공용한다.

    순서가 계약이다:
      1. 설치한 스키마 팩의 타입이면 NODE_TYPE_OVERRIDE 를 쓰지 않는다(#1088)
      2. 문법이 그 타입에 정한 space 를 적은 노드의 space 는 바꾸지 않는다(#1140). evidence/TextUnit 이
         그렇다. space 가 그대로인 매핑(concept/Entity → Concept)은 쓴다
      3. 그 밖에는 NODE_TYPE_OVERRIDE 명시 매핑이 먼저다
      4. 그 space 의 타입이 아니면 space 기반 fallback → skip 방지
         (미등록 타입, 그리고 subject/Document 처럼 다른 space 전용인 타입)
    """
    if node_type in NODE_TYPE_OVERRIDE and installed_schema(node_type) is None:
        mapped, own = NODE_TYPE_OVERRIDE[node_type], space_for_node_type(node_type)
        # space 가 없는 행에서 문법에 없는 타입의 own 도 None 이다. 둘을 같다고 보지 않는다
        if own is None or own != space or mapped[0] == space:
            space, node_type = mapped
    if space_for_node_type(node_type) != space:
        return SPACE_DEFAULT_TYPE.get(space, (space, node_type))
    return space, node_type


class RowError(StrEnum):
    OBJECT = "행이 객체가 아니다"
    ID = "id에 비어 있지 않은 문자열이 필요하다"
    TYPE = "node_type을 해석할 수 없다"
    SPACE = "space를 해석할 수 없다"
    SOURCE = "source_id에 비어 있지 않은 문자열이 필요하다"
    TARGET = "target_id에 비어 있지 않은 문자열이 필요하다"
    LABEL = "label이 문자열이 아니다"
    PROPERTIES = "properties가 객체가 아니다"
    METADATA = "metadata가 객체가 아니다"
    MISSING_TEXT = "text가 없다"
    TEXT = "text가 문자열이 아니다"


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(value)


def is_hashable(value) -> bool:
    try:
        hash(value)
    except TypeError:
        return False
    return True


def row_error(kind: str, row: object) -> RowError | None:
    """적재할 수 없는 행의 첫 사유를 돌려준다. 입력값은 싣지 않는다."""
    if not isinstance(row, dict):
        return RowError.OBJECT
    if kind != "edge" and not valid_id(row.get("id")):
        return RowError.ID
    if kind == "chunk":
        if "text" not in row:
            return RowError.MISSING_TEXT
        if not isinstance(row["text"], str):
            return RowError.TEXT
        if row.get("metadata") and not isinstance(row["metadata"], dict):
            return RowError.METADATA
        return None
    if kind == "node":
        node_type = row.get("node_type", "Concept")
        if not is_hashable(node_type):
            return RowError.TYPE
        if not is_hashable(row.get("space")):
            # 일부 유형은 원래 공간을 쓰지 않고 재분류한다(#1168).
            try:
                resolve_node_space_type(row["space"], node_type)
            except TypeError:
                return RowError.SPACE
    elif kind == "edge":
        if not valid_id(row.get("source_id") or row.get("from_id")):
            return RowError.SOURCE
        if not valid_id(row.get("target_id") or row.get("to_id")):
            return RowError.TARGET
        label = row.get("label")
        relation = row.get("relation")
        if not label and relation is not None and relation != "":
            label = relation
        if label is not None and not isinstance(label, str):
            return RowError.LABEL
    if row.get("properties") and not isinstance(row["properties"], dict):
        return RowError.PROPERTIES
    return None


def resolve_edge(
    label: str, from_space: str, to_space: str
) -> tuple[str, str, str, bool]:
    """원본 (라벨, 양끝 space) → (from_space, relation, to_space, 반전여부).

    적재기 load_edges() 의 라벨 해석부를 그대로 뽑은 것이다. 반전이 일어나면 반환되는
    from_space/to_space 는 **이미 뒤바뀐** 값이며, 호출부는 src/tgt 도 함께 바꿔야 한다.

    lookup 은 대소문자를 무시한다(원본 라벨은 호출부가 properties.source_label 로 보존).
    어느 표에도 없으면 lowercase 로 귀착시켜 grammar 에 직접 맡긴다 — 정보 보존 우선.
    """
    lookup = (label or "").upper()
    override = LABEL_SPACE_OVERRIDE.get((lookup, from_space, to_space))
    if override:
        relation, do_reverse = override
        if do_reverse:
            from_space, to_space = to_space, from_space
            return from_space, relation, to_space, True
        return from_space, relation, to_space, False
    relation = REL_MAP.get(lookup)
    if relation is None:
        # lowercase fallback: grammar에 직접 있는 relation이면 통과
        relation = (label or "").lower()
    if lookup in REVERSE_RELATIONS:
        from_space, to_space = to_space, from_space
        return from_space, relation, to_space, True
    return from_space, relation, to_space, False


def transform_node(pack_name: str, row: dict) -> tuple[str, str, str, dict]:
    """팩 소스 노드 행 → (space, node_type, node_id, props) 결정적 변환.

    적재(load_nodes)와 증분 대조(load_nodes_incremental)가 공용한다 —
    라이브 properties와의 동일성 비교가 이 변환의 결정성에 의존하므로
    비결정 요소(시각·난수) 삽입 금지.
    """
    node_id   = row["id"]
    space     = row.get("space", "concept")
    node_type = row.get("node_type", "Concept")

    # node_type 오버라이드 (구형/커스텀 타입 → grammar 기본 타입).
    # 판정 자체는 resolve_node_space_type 가 정본 — 게이트도 같은 함수를 본다.
    original_type = node_type
    space, node_type = resolve_node_space_type(space, node_type)

    # 레거시 호환: 2026-08-03 이전 생산자는 커스텀 필드를 노드 최상위에 펼쳤고
    # 이 함수가 중첩 "properties"만 읽어 그 필드들이 라이브에 하나도 실리지 않았다
    # (실측 확인). 재빌드 없이 회수하려면 최상위도 흡수해야 한다.
    # 중첩 값이 우선한다 — 정본 위치가 중첩이기 때문이다(schema.absorb_legacy_top_level 정본,
    # cloud.py 도 같은 함수를 쓴다 — 22c82c6). flatten_props 는 값 단위
    # 변환이라 흡수 전/후 어느 시점에 적용해도 최종 승자 값은 같다.
    # statement 폴백은 흡수 전 값(_nested_only)만 본다(아래 사유).
    _nested_only = flatten_props(row.get("properties") or {})
    raw_props = absorb_legacy_top_level(row)
    # 노드의 공간과 다른 속성 ``space``는 저장하지 않는다. 문서와 벡터의 글에만 남기 때문이다(#1169).
    props = without_other_space(_keep_origin(flatten_props(raw_props), raw_props), space)
    # 원본 타입 보존 (오버라이드된 경우)
    # 흡수분이 로더가 계산한 original_type을 덮지 않도록, 레거시 값이 있어도 실제 원본 타입을 쓴다.
    if original_type != node_type:
        props["original_type"] = original_type

    # 일관 태깅. `pack_id` 가 유일한 소유 키다 — 폐기 별칭 `pack` 은 여기서 버린다
    # (#159/#171). 이 자리는 `pack_name` 이 구성상 권위이므로 입력에 실려 온 다른
    # 값은 낡은 값이고, 예외를 던지면 그 노드가 로더의 skip 으로 유실된다.
    apply_pack_tag(props, pack_name)
    if row.get("degree") is not None:  # 주지 않은 값을 지어내지 않는다(#1155).
        props.setdefault("degree", row["degree"])
    label = row.get("label") or node_id
    # schema 필수 필드 자동 채움
    if node_type == "Document" and not props.get("title"):
        props["title"] = label
    if node_type in ("Team", "Org", "Outcome", "Lever") and not props.get("name"):
        props["name"] = label
    # 발동 조건도 _nested_only로 본다. 흡수 후 props를 보면, 최상위에 statement 키를 가진
    # 팩이 생기는 순간 흡수분이 그대로 statement가 되어 같은 무음 변경이 재발한다
    # (현재 데이터에는 최상위 statement 0건이라 미발현, 2026-08-04 검증 지적).
    if node_type in ("Claim", "CollectionCompleteness", "Covariate") and not _nested_only.get("statement"):
        # 폴백 소스는 _nested_only(정본 위치)만 본다. 레거시 최상위 흡수분을 여기 끌어들이면
        # 이미 적재된 Claim의 statement가 여러 팩에서 조용히 바뀐다. 실측 확인 결과 그 변화가
        # 개선이 아니었다: 완결 문장인 label이 짧은 명사구인 description으로 대체되는
        # 식으로 완결 문장이 단편으로 퇴화한다.
        # 흡수는 없던 필드를 회수하는 것이지 기존 라이브 값을 바꾸는 것이 아니다.
        props["statement"] = (_nested_only.get("text") or _nested_only.get("description")
                              or label)
    if node_type == "CollectionCompleteness":
        if props.get("status") not in ("pass", "retry", "fail"):
            props["status"] = "pass"
        props.setdefault("score", 1.0)
    if node_type == "Policy":
        if not props.get("name"):
            props["name"] = label
        if not props.get("rule_type"):
            props["rule_type"] = "classification"
    if node_type == "User":
        if not props.get("name"):
            props["name"] = label
        # User 스키마는 name/email/role 을 모두 required 로 잡는데 팩 소스의
        # 저자 노드에는 이메일이 없다. 채우지 않으면 add_node 가 ValueError 를
        # 던지고 load_nodes 가 skip 으로 삼켜, 그 저자에게 달린 엣지만 남아
        # 영구 dangling 이 된다(2026-07-29 실측: 저자 몇 명의 누락이 많은 dangling 엣지로 번졌다).
        # .invalid 는 RFC 2606 이 "절대 resolve 되지 않는다"고 예약한 TLD 라
        # 합성값임이 자명하고 실제 주소와 충돌하지 않는다.
        if not props.get("email"):
            props["email"] = f"{node_id}@local.invalid"
            props["email_synthesized"] = True
    # enum 위반 교정(2026-07-29): validate_node_properties 는 required 뿐 아니라
    # enum 도 검사한다. 위반값이 들어가면 add_node 가 ValueError → load_nodes 가
    # skip 으로 삼켜버린다(log.debug 라 사유가 보이지 않음).
    #
    # 교정 범위. 정본 위치인 중첩 properties 에 위반값이 있으면 이 경로가 교정한다.
    # 레거시 팩의 최상위 값도 위의 흡수를 거쳐 props 에 들어오므로 같이 교정된다
    # (Document.format 의 예: 'pdf(pdftotext)').
    #
    # 원값은 <field>_original 로 보존한다. 대체값은 스키마 default(plain) 및
    # 최소권한 원칙(viewer)을 따른다. CollectionCompleteness.status 는 위에서 처리.
    # 미커버 enum(enum 보유 7타입 11필드 중 나머지)은 현재 위반 0건이라 비차단.
    if node_type == "Document" and props.get("format") not in (
        None, "markdown", "pdf", "html", "plain",
    ):
        props["format_original"] = props["format"]
        props["format"] = "plain"
    if node_type == "User" and props.get("role") not in (
        None, "admin", "editor", "viewer", "agent", "analyst", "engineer",
    ):
        props["role_original"] = props["role"]
        props["role"] = "viewer"
    # label→name 일반화(2026-07-22): 팩 소스의 label은 top-level 필드라 여기서
    # props에 보존하지 않으면 라이브에서 표시이름이 완전 유실된다
    # (실측: Concept 대부분과 Topic 전건에 name 이 없었다). UUID 오염 방지를
    # 위해 실제 label 보유 행에만 주입. Concept 등은 타입 스키마가 없어
    # unknown 필드 제약도 없음(validate_node_properties는 required·enum만 검사).
    if row.get("label"):
        props.setdefault("label", row["label"])
        props.setdefault("name", row["label"])

    return space, node_type, node_id, props


def transform_chunk_meta(pack_name: str, row: dict) -> dict:
    """팩 소스 청크 행 → 벡터/doc_sources 저장용 meta dict 결정적 변환.

    load_chunks(전량)와 load_chunks_incremental(증분 대조)이 공용한다 —
    라이브 metadata와의 동일성 비교가 이 변환의 결정성에 의존한다.
    """
    # 원본 청크 메타(char_start/char_end, evidence_index, 지리·매출 코드 등)
    # 전체 보존 — 스칼라로 정제. doc_sources(JSON)에도 동일 사용.
    meta: dict = _keep_origin(scalar_meta(row.get("metadata")), row.get("metadata"))
    # 원본 문서 경로는 source_doc 으로 보존(아래 source=pack_name 과 충돌 방지)
    if "source" in meta:
        meta["source_doc"] = meta.pop("source")
    # 권위 필드는 항상 pack_name 으로 고정(기존 적재분과 의미 일치 — pack 필터/삭제 호환).
    # `source` 는 doc 축의 레거시 폴백 소유 태그라 유지한다(`load._doc_owner_pred`).
    # 폐기 별칭 `pack` 은 버린다(#159/#171).
    apply_pack_tag(meta, pack_name)
    meta["source"]  = pack_name
    if row.get("document_id"):
        meta["document_id"] = row["document_id"]
    return meta


# 청크가 소속 space 를 못 얻을 때의 기본값(#110). 청크는 evidence 공간의 레코드다.
CHUNK_DEFAULT_SPACE = "evidence"


def raw_chunk_space(row: dict) -> str | None:
    """원본 청크 행 metadata 의 space 가 유효하면 그 문자열, 아니면 None.

    원본 행 dict 를 읽는다. `transform_chunk_meta` 는 입력 행을 바꾸지 않으므로
    호출 순서와 무관하게 이 함수는 원본 값을 본다. 변환 결과 안의 문자열화된 값
    (list/dict 가 `"[]"`/`"{}"` 로 바뀐 것)은 참조하지 않는다. 그 값을 참조하면 무효
    값이 유효한 문자열로 둔갑해 라이브 값을 덮는다. 유효 판정은 읽기 쪽
    (`_space_passes`)과 같은 `_valid_space` 다.
    """
    md = row.get("metadata")
    return _valid_space(md.get("space")) if isinstance(md, dict) else None


def resolve_chunk_space(row: dict, live_meta: dict | None = None) -> str:
    """청크 space 결정: 유효한 원본 값, 없으면 유효한 라이브 값, 없으면 evidence."""
    raw = raw_chunk_space(row)
    if raw is not None:
        return raw
    live = _valid_space(live_meta.get("space")) if isinstance(live_meta, dict) else None
    return live if live is not None else CHUNK_DEFAULT_SPACE


def dropped_node_space(row: dict, props: dict) -> bool:
    """``transform_node``가 이 행의 속성 ``space``를 노드의 공간과 달라서 뺐는가(#1169)."""
    return "space" in (row.get("properties") or {}) and "space" not in props


def unknown_chunk_space(row: dict) -> str | None:
    """청크 행의 ``metadata.space``가 공간의 이름이 아니면 그 값을 적은 JSON이다(#1169). 저장하는 값은 바꾸지 않는다."""
    md = row.get("metadata")
    given = md.get("space") if isinstance(md, dict) else None
    return None if given is None or given in tuple(SPACES) else json.dumps(given, ensure_ascii=False)


def with_chunk_space(meta: dict, space: str) -> dict:
    """`transform_chunk_meta` 결과에 결정된 space 를 정확히 하나 넣는다."""
    meta["space"] = space
    return meta
