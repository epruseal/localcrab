"""그래프 확장의 점수는 실제 홉으로 줄고, 목록은 가까운 이웃부터다(#1151)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from opencrab.ontology.query import HybridQuery
from tests.test_capped_graph_reads import _seed, store  # noqa: F401

A = "pack-a"


def _expand(graph, anchors, depth):
    return HybridQuery(MagicMock(available=False), graph)._graph_expand(anchors, depth=depth, limit=50, pack_ids=[A])


def _seen(results):
    return [(r.node_id, r.graph_context["depth"], pytest.approx(r.score)) for r in results]


def test_a_direct_neighbour_comes_before_a_heavier_edge_three_hops_away(store):  # noqa: F811
    # 0.7 * 0.85 ** 2는 1홉의 0.5보다 크다. 점수만으로 줄 세우면 n3이 앞선다.
    _seed(store, [(i, A, "concept") for i in ("a", "n1", "n2", "n3")],
          [("a", "about", "n1", A), ("n1", "contains", "n2", A), ("n2", "supports", "n3", A)])
    assert _seen(_expand(store, ["a"], 3)) == [("n1", 1, 0.5), ("n2", 2, 0.5525), ("n3", 3, 0.7 * 0.85 ** 2)]


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_the_requested_depth_does_not_change_the_score_of_a_direct_neighbour(store, depth):  # noqa: F811
    _seed(store, [("a", A, "concept"), ("n1", A, "concept")], [("a", "supports", "n1", A)])
    assert _seen(_expand(store, ["a"], depth)) == [("n1", 1, 0.7)]


def test_the_order_does_not_follow_the_anchors(store):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("a", "b", "a1", "a2", "b1", "b0")],
          [("a", "about", "a1", A), ("a1", "supports", "a2", A), ("b", "supports", "b1", A), ("b", "about", "b0", A)])
    # 홉과 점수가 같은 a1과 b0은 출발 노드의 차례를 지킨다.
    assert [r.node_id for r in _expand(store, ["a", "b"], 2)] == ["b1", "a1", "b0", "a2"]


def test_a_node_that_two_anchors_reach_takes_the_nearer_edge(store):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("a", "mid", "shared", "b")],
          [("a", "about", "mid", A), ("mid", "supports", "shared", A), ("b", "about", "shared", A)])
    found = {r.node_id: r for r in _expand(store, ["a", "b"], 2)}
    assert found["shared"].graph_context["anchor_id"] == "b" and found["shared"].score == 0.5
    assert found["shared"].graph_context["edge_endpoints"] == {"from_id": "b", "to_id": "shared"}
    assert sorted(found) == ["mid", "shared"]


def test_a_replaced_edge_takes_the_place_of_its_own_anchor(store):  # noqa: F811
    # x에는 a가 먼저 닿지만 c의 엣지가 이긴다. 그 자리는 c의 차례이므로 b의 y가 앞선다.
    _seed(store, [(i, A, "concept") for i in ("a", "b", "c", "x", "y")],
          [("a", "about", "x", A), ("b", "supports", "y", A), ("c", "supports", "x", A)])
    results = _expand(store, ["a", "b", "c"], 1)
    assert [(r.node_id, r.graph_context["anchor_id"]) for r in results] == [("y", "b"), ("x", "c")]


def test_a_revision_anchor_keeps_its_turn(store):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("b", "both", "b1")], [("b", "about", "both", A), ("b", "about", "b1", A)])
    arrivals = {}
    rows = [{"anchor_id": "vrev:1", "node_type": "Item", "props": {"id": i, "pack_id": A},
             "edge": {"to_id": i, "relation": "about", "content_id": "vrev:1", "arrival": "logical_target"}}
            for i in ("both", "r1", "b")]
    version = SimpleNamespace(expand=lambda *_a, **_k: (rows, {"both": [{"status": "x"}], "b": [{"status": "y"}]}))
    hybrid = HybridQuery(MagicMock(available=False), store)
    results = hybrid._graph_expand(["vrev:1", "b"], depth=1, limit=50, pack_ids=[A], version=version, arrivals=arrivals)
    assert [(r.node_id, r.graph_context["anchor_id"]) for r in results] == [
        ("both", "vrev:1"), ("r1", "vrev:1"), ("b1", "b")]
    assert arrivals == {"both": [{"status": "x"}], "b": [{"status": "y"}]}
