"""그래프 확장의 점수표가 문법의 관계를 빠뜨리지 않는다(#1221)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from opencrab.grammar.manifest import META_EDGES, all_relations
from opencrab.ontology.query import _DEFAULT_EDGE_SCORE, _EDGE_WEIGHTS, HybridQuery
from tests.test_capped_graph_reads import _seed, store  # noqa: F401
from tests.test_query_result_links_1151 import A, _ask, _context, _hit

# 기본 점수를 쓰기로 정한 관계. 문법에 관계를 더하면 점수표나 이 목록 가운데 하나에 적는다.
DEFAULT = set("""
    affects can_approve can_derive_metric can_edit can_execute can_view cites classifies clusters complies_with
    constrains contributes_to defines degrades denies derived_from describes ensures evidenced_by exemplifies governs
    guided_by has_category has_column has_component has_domain has_markup has_mode has_style has_variant logged_as
    lowers manages measured_by member_of mentions optimizes owns parameterized_by permits predicts protects raises
    requires_approval restricts scopes serves stabilizes states summarizes targets timestamps
""".split())


def _weight(relation):
    return _EDGE_WEIGHTS.get(relation.upper(), _DEFAULT_EDGE_SCORE)


def test_each_relation_of_the_grammar_has_a_weight_or_is_a_default_on_purpose():
    weighted = {name.lower() for name in _EDGE_WEIGHTS}
    assert weighted | DEFAULT == set(all_relations()) and not weighted & DEFAULT


def test_no_relation_between_concepts_weighs_less_than_related_to():
    between, = [edge["relations"] for edge in META_EDGES
                if edge["from_space"] == edge["to_space"] == "concept"]
    assert {"related_to", "part_of", "subclass_of"} <= set(between)
    assert min(map(_weight, between)) == _weight("related_to")
    assert _weight("part_of") == _weight("subclass_of") == _weight("contains") == 0.65


@pytest.mark.parametrize("relation", ["part_of", "subclass_of"])
def test_the_clearer_relation_comes_before_related_to(store, relation):  # noqa: F811
    """확장한 이웃의 점수와, 결과에 붙일 엣지 하나를 고르는 순서다."""
    _seed(store, [(i, A, "concept") for i in ("a", "b", "c")], [("a", "related_to", "b", A), ("a", relation, "c", A)])
    found = HybridQuery(MagicMock(available=True), store)._graph_expand(["a"], 1, 10, pack_ids=[A])
    scores = {hit.node_id: hit.score for hit in found}
    assert scores["c"] > scores["b"]

    linked = _context(_ask(store, [_hit("a", 0.9), _hit("b", 0.8), _hit("c", 0.7)]))
    assert linked["a"]["anchor_id"] == "c" and linked["a"]["relation_type"] == relation
