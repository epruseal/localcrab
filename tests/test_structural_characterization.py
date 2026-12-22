"""구조적 중복 통합 리팩토링의 회귀 안전망 — 특성화(characterization) 테스트.

목적: "이상적 동작"이 아니라 **현재 코드의 실제 출력을 그대로 박제**한다.
곧 진행할 "구조적 중복 통합" 리팩토링이 동작을 바꾸면 이 테스트가 깨져야 한다.

대상:
1. Pack v1 행 정규화(opencrab.pack.neo4j_export).
2. codex_workers validate_bundle — 3워커(landscape/github_trending/soeak)의 verdict 로직.

모든 값은 실제로 함수를 호출해 확인한 뒤 박았다(추측 없음).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
CRABHARNESS_DIR = REPO_ROOT / "crabharness"

# crabharness 패키지(crabharness, codex_workers)는 crabharness/ 디렉토리를
# sys.path 에 추가해야 import 된다. codex_workers 는 crabharness 패키지 안이
# 아니라 형제 디렉토리이므로 `crabharness.codex_workers` 가 아닌
# `codex_workers` 로 import 한다.
if str(CRABHARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(CRABHARNESS_DIR))



# ===========================================================================
# 대상 1: Pack v1 행 정규화
# ===========================================================================

from opencrab.pack.neo4j_export import (  # noqa: E402
    _clean_props,
    _normalise_edge,
    _normalise_node,
    _sha_id,
    _stable_json,
)

# ---------------------------------------------------------------------------
# 1a. _stable_json (sort_keys, ensure_ascii=False)
# ---------------------------------------------------------------------------

def test_stable_json_sorts_keys_and_keeps_unicode():
    value = {"b": 1, "a": 2, "z": [3, 2, 1], "k": "한글"}
    expected = '{"a": 2, "b": 1, "k": "한글", "z": [3, 2, 1]}'
    assert _stable_json(value) == expected


def test_stable_json_uses_default_str_for_nonserializable():
    class Weird:
        def __str__(self) -> str:
            return "WEIRD"

    assert _stable_json({"x": Weird()}) == '{"x": "WEIRD"}'


# ---------------------------------------------------------------------------
# 1b. _sha_id (sha256 hexdigest[:16])
# ---------------------------------------------------------------------------

def test_sha_id_format_and_value():
    value = {"b": 1, "a": 2, "z": [3, 2, 1]}
    assert _sha_id("neo4j-node", value) == "neo4j-node:eefcd84b3571238c"


# ---------------------------------------------------------------------------
# 1c. _clean_props
# ---------------------------------------------------------------------------

def test_clean_props_returns_same_object_identity():
    # opencrab._clean_props 는 dict 를 그대로(동일 객체) 반환한다.
    src = {"x": 1}
    assert _clean_props(src) is src


@pytest.mark.parametrize("bad", [[1, 2], None, "str", 42])
def test_clean_props_coerces_nondict_to_empty(bad):
    assert _clean_props(bad) == {}


# ---------------------------------------------------------------------------
# 1d. _normalise_node
# ---------------------------------------------------------------------------

def test_normalise_node_full_row():
    row = {"props": {"id": "n1", "name": "Doc A", "node_type": None}, "labels": ["Document", "Thing"]}
    assert _normalise_node(row) == {
        "kind": "node",
        "payload": {
            "id": "n1",
            "label": "Doc A",
            "space": "",
            "node_type": "Document",
            "labels": ["Document", "Thing"],
            "properties": {"id": "n1", "name": "Doc A", "node_type": None},
            "evidence_refs": [],
        },
    }


def test_normalise_node_ontology_space_and_type_fallback():
    row = {"props": {"id": "n3", "ontology_space": "subject", "type": "Custom"}, "labels": []}
    payload = _normalise_node(row)["payload"]
    assert payload["space"] == "subject"
    assert payload["node_type"] == "Custom"


def test_normalise_node_evidence_refs_fallback():
    row = {"props": {"id": "n4", "evidence_ids": ["e1"]}, "labels": ["Evidence"]}
    assert _normalise_node(row)["payload"]["evidence_refs"] == ["e1"]


def test_normalise_node_no_id_uses_sha_fallback():
    row = {"props": {"name": "anon"}, "labels": ["Persona"]}
    assert _normalise_node(row)["payload"]["id"] == "neo4j-node:2aee2ff09778d50e"


def test_normalise_node_missing_props_key():
    assert _normalise_node({}) == {
        "kind": "node",
        "payload": {
            "id": "neo4j-node:44136fa355b3678a",
            "label": "neo4j-node:44136fa355b3678a",
            "space": "",
            "node_type": "",
            "labels": [],
            "properties": {},
            "evidence_refs": [],
        },
    }


# ---------------------------------------------------------------------------
# 1e. _normalise_edge
# ---------------------------------------------------------------------------

def test_normalise_edge_full_row():
    erow = {
        "source_props": {"id": "s1", "space": "concept"},
        "target_props": {"id": "t1", "space": "policy"},
        "rel_props": {"confidence": 0.9, "evidence_refs": ["e1"]},
        "relation": "CONSTRAINS",
        "source_labels": ["Entity"],
        "target_labels": ["Policy"],
    }
    expected = {
        "kind": "edge",
        "payload": {
            "from_id": "s1",
            "to_id": "t1",
            "from_space": "concept",
            "to_space": "policy",
            "relation": "constrains",
            "properties": {"confidence": 0.9, "evidence_refs": ["e1"]},
            "confidence": 0.9,
            "evidence_refs": ["e1"],
            "source_labels": ["Entity"],
            "target_labels": ["Policy"],
            "id": "neo4j-edge:d02587770989d957",
        },
    }
    assert _normalise_edge(erow) == expected


def test_normalise_edge_relation_none_uses_rel_props():
    erow = {
        "source_props": {"id": "s"},
        "target_props": {"id": "t"},
        "rel_props": {"relation": "FALLBACK"},
        "relation": None,
        "source_labels": [],
        "target_labels": [],
    }
    assert _normalise_edge(erow)["payload"]["relation"] == "fallback"


def test_normalise_edge_id_from_rel_props_id():
    # rel_props["id"]가 있으면 _edge_id가 그 값을 쓴다.
    erow = {
        "source_props": {"id": "s"},
        "target_props": {"id": "t"},
        "rel_props": {"id": "REL_ID_X"},
        "relation": "R",
        "source_labels": [],
        "target_labels": [],
    }
    assert _normalise_edge(erow)["payload"]["id"] == "REL_ID_X"


def test_normalise_edge_missing_keys():
    payload = _normalise_edge({})["payload"]
    assert payload["relation"] == ""
    assert payload["from_space"] == "" and payload["to_space"] == ""
    assert payload["confidence"] is None
    assert payload["evidence_refs"] == []


# ===========================================================================
# 대상 2: codex_workers validate_bundle (3 워커)
#
# semantic 스코어링: ANTHROPIC_API_KEY 가 없으면 heuristic fallback 경로로
# 결정적 동작한다. semantic_questions 가 비어 있으면 heuristic 은 0.5 를 반환.
# 결정성 보장을 위해 monkeypatch 로 ANTHROPIC_API_KEY 를 제거한다.
# ===========================================================================

from codex_workers.github_trending.adapter import validate_bundle as gh_validate  # noqa: E402
from codex_workers.landscape.adapter import validate_bundle as ls_validate  # noqa: E402
from codex_workers.soeak.adapter import validate_soeak_bundle as so_validate  # noqa: E402
from crabharness.models import (  # noqa: E402
    ArtifactBundle,
    MissionSpec,
    MissionSuccessCriteria,
)


@pytest.fixture(autouse=True)
def _no_anthropic_key(monkeypatch):
    # semantic 경로를 결정적인 heuristic fallback 으로 고정한다.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def _mission(required_fields=None, threshold=0.8, min_semantic=0.0):
    return MissionSpec(
        mission_id="m",
        objective="o",
        target_object="t",
        success_criteria=MissionSuccessCriteria(
            required_fields=required_fields if required_fields is not None else [],
            completeness_threshold=threshold,
            min_semantic_score=min_semantic,
        ),
    )


def _bundle(summary):
    return ArtifactBundle(run_id="r", mission_id="m", worker_id="w", job_id="j", summary=summary)


# ---------------------------------------------------------------------------
# 2a. github_trending.validate_bundle
# ---------------------------------------------------------------------------

def test_gh_validate_full_pass():
    r = gh_validate(_bundle({"repos_count": 5}), _mission(["repos"]))
    assert (r.status, r.completeness_score, r.semantic_score) == ("pass", 1.0, 0.5)
    assert r.semantic_verdict == "keep"
    assert r.next_action == "promote"
    assert r.issues == []


def test_gh_validate_empty_bundle_fails():
    # repos_count=0 -> passed=0 & issues -> fail/reject.
    r = gh_validate(_bundle({"repos_count": 0}), _mission(["repos"]))
    assert (r.status, r.completeness_score, r.next_action) == ("fail", 0.0, "reject")
    assert r.semantic_verdict == "discard"
    assert [i.code for i in r.issues] == ["missing_repos"]


def test_gh_validate_partial_completeness_retry():
    # required=["repos","stars"]: repos ok, stars(미정의 필드) 부재 -> 0.5 < 0.8 -> retry.
    r = gh_validate(_bundle({"repos_count": 5}), _mission(["repos", "stars"]))
    assert (r.status, r.completeness_score, r.next_action) == ("retry", 0.5, "retry")
    assert r.semantic_verdict == "discard"
    assert [i.code for i in r.issues] == ["missing_stars"]


def test_gh_validate_empty_required_fields_defaults_to_repos():
    # required_fields=[] -> ["repos"] fallback.
    r = gh_validate(_bundle({"repos_count": 5}), _mission([]))
    assert (r.status, r.completeness_score) == ("pass", 1.0)


# ---------------------------------------------------------------------------
# 2b. soeak.validate_soeak_bundle
# ---------------------------------------------------------------------------

def test_soeak_validate_full_pass():
    bundle = _bundle(
        {
            "bidders_count": 3,
            "reserve_price_count": 2,
            "db_exists": True,
            "case": {"winner_rate": 0.9},
            "progress": {},
        }
    )
    r = so_validate(bundle, _mission(["bidders", "reserve_prices"]))
    assert (r.status, r.completeness_score, r.semantic_score) == ("pass", 1.0, 0.5)
    assert (r.semantic_verdict, r.next_action) == ("keep", "promote")
    assert r.issues == []


def test_soeak_validate_db_missing_and_zero_counts_fails():
    bundle = _bundle({"bidders_count": 0, "reserve_price_count": 0, "db_exists": False})
    r = so_validate(bundle, _mission(["bidders", "reserve_prices"]))
    assert (r.status, r.completeness_score, r.next_action) == ("fail", 0.0, "reject")
    assert [i.code for i in r.issues] == ["missing_bidders", "missing_reserve_prices", "missing_db"]


def test_soeak_validate_fatal_progress_forces_retry():
    # completeness=1.0 이지만 fatal_progress error issue -> status retry(pass 아님).
    bundle = _bundle(
        {
            "bidders_count": 3,
            "reserve_price_count": 2,
            "db_exists": True,
            "progress": {"fatal": True},
        }
    )
    r = so_validate(bundle, _mission(["bidders", "reserve_prices"]))
    assert (r.status, r.completeness_score, r.next_action) == ("retry", 1.0, "retry")
    assert r.semantic_verdict == "keep"  # verdict 는 completeness/semantic 기준이라 keep
    assert [i.code for i in r.issues] == ["fatal_progress"]


def test_soeak_validate_empty_required_fields_zero_completeness():
    # soeak 는 landscape/gh 와 달리 required_fields 에 'or' fallback 이 없다.
    # required=[] -> 루프 미실행 -> passed=0, checks_total=1 -> completeness 0.0.
    # passed==0 이지만 issues 가 비어 fail 조건(passed==0 and issues) 미충족 -> retry.
    bundle = _bundle({"bidders_count": 3, "reserve_price_count": 2, "db_exists": True})
    r = so_validate(bundle, _mission([]))
    assert (r.status, r.completeness_score, r.next_action) == ("retry", 0.0, "retry")
    assert r.semantic_verdict == "discard"
    assert r.issues == []


def test_soeak_validate_custom_case_field_present():
    # 'bidders'/'reserve_prices' 외 필드는 case dict 에서 조회.
    bundle = _bundle({"db_exists": True, "case": {"winner_rate": 0.5}})
    r = so_validate(bundle, _mission(["winner_rate"]))
    assert (r.status, r.completeness_score, r.next_action) == ("pass", 1.0, "promote")
    assert r.issues == []


# ---------------------------------------------------------------------------
# 2c. landscape.validate_bundle
#     semantic_score = max(heuristic, _domain_semantic_score) 이므로 도메인
#     스코어가 결정적으로 우세할 수 있다. full-pass 케이스의 0.613 박제.
# ---------------------------------------------------------------------------

def _landscape_full_summary():
    return {
        "documents": [{"x": 1}],
        "use_cases": [
            {
                "title": "u",
                "statement": "s",
                "category": "construction_ai",
                "publisher": "P",
                "outcomes": ["o1"],
                "capabilities": ["c1"],
            }
        ],
        "categories": ["construction_ai", "landscape_ai"],
        "publishers": ["P"],
    }


def test_landscape_validate_full_pass_with_domain_semantic_score():
    r = ls_validate(_bundle(_landscape_full_summary()), _mission(threshold=0.8))
    assert (r.status, r.completeness_score) == ("pass", 1.0)
    # _domain_semantic_score: 0.2 + 0.3 + (1/4)*0.2 + (1/6)*0.15 + (1/4)*0.15 = 0.6125 -> 0.613
    assert r.semantic_score == 0.613
    assert (r.semantic_verdict, r.next_action) == ("keep", "promote")
    assert r.issues == []


def test_landscape_validate_empty_bundle_fails():
    # documents/use_cases 둘 다 비면 status=fail, next=reject (특수 분기).
    r = ls_validate(_bundle({"documents": [], "use_cases": [], "categories": []}), _mission(threshold=0.8))
    assert (r.status, r.completeness_score, r.next_action) == ("fail", 0.0, "reject")
    assert r.semantic_score == 0.5  # heuristic (no questions), domain score 0 -> max=0.5
    assert r.semantic_verdict == "discard"
    assert [i.code for i in r.issues] == [
        "missing_source_documents",
        "missing_use_cases",
        "insufficient_category_coverage",
    ]


def test_landscape_validate_single_category_warning_still_passes():
    # docs+use_cases 있고 카테고리 1개 -> warning issue 만 -> error 아님 -> pass.
    summary = {
        "documents": [{"x": 1}],
        "use_cases": [{"category": "construction_ai"}],
        "categories": ["construction_ai"],
        "publishers": [],
    }
    r = ls_validate(_bundle(summary), _mission(threshold=0.8))
    assert (r.status, r.completeness_score, r.next_action) == ("pass", 1.0, "promote")
    assert r.semantic_score == 0.5
    assert [i.code for i in r.issues] == ["insufficient_category_coverage"]


def test_landscape_validate_min_semantic_gate_blocks_pass():
    # min_semantic_score=0.9 > 0.613 -> status retry, verdict discard.
    r = ls_validate(_bundle(_landscape_full_summary()), _mission(threshold=0.8, min_semantic=0.9))
    assert (r.status, r.completeness_score, r.semantic_score) == ("retry", 1.0, 0.613)
    assert (r.semantic_verdict, r.next_action) == ("discard", "retry")


def test_nemotron_builder_jsonl_handles_use_lf_newline_argument():
    tree = ast.parse((SCRIPTS_DIR / "build_nemotron_personas_korea_pack.py").read_text())
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "open"
        and any(keyword.arg == "newline" and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "\n" for keyword in node.keywords)
    ]
    assert calls
