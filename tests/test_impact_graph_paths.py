"""
ImpactEngine 그래프 연동 경로 테스트.

opencrab/ontology/impact.py의 analyse()/lever_simulate()는 그래프 스토어의
available=True 분기(이웃 탐색, 교차 space 승격, find_by_relations 기반
시뮬레이션)와, 노드가 없거나 레버가 아니거나 읽지 못한 때의 답(#1072)을
FakeGraphStore로 직접 검증한다.
"""
from __future__ import annotations

import pytest

from opencrab.ontology.impact import ImpactEngine

# #147: pack_ids is now a required keyword on analyse()/lever_simulate() and
# is threaded straight through to get_node_by_id_scoped()/find_neighbors().
# FakeGraphStore doesn't implement scope filtering itself (it's a plain
# id->value stub), so the exact contents don't matter to these tests -- only
# that a scope is supplied, matching the new call shape.
PACK_IDS = ["p1"]


class FakeGraphStore:
    """impact.py가 소비하는 정확한 3개 메서드 형태만 흉내낸다."""

    def __init__(self, available=True, node=None, neighbors=None, relations=None):
        self.available = available
        self._node = node
        self._neighbors = neighbors if neighbors is not None else []
        # relations: dict keyed by tuple(relations-list) -> list to return
        self._relations = relations or {}

        self.neighbour_calls = 0
        self._raise_on_get_node = False
        self._raise_on_find_neighbors = False
        self._raise_on_find_by_relations = False

    def get_node_by_id_scoped(self, node_id, pack_ids):
        if self._raise_on_get_node:
            raise RuntimeError("node lookup boom")
        return self._node

    def find_neighbors(
        self,
        node_id,
        direction="both",
        depth=1,
        limit=50,
        pack_ids=None,
        include_unpackaged=False,
    ):
        self.neighbour_calls += 1
        if self._raise_on_find_neighbors:
            raise RuntimeError("neighbor traversal boom")
        return self._neighbors

    def find_by_relations(self, node_id, relations, direction="out", limit=20):
        if self._raise_on_find_by_relations:
            raise RuntimeError("relation query boom")
        return self._relations.get(tuple(relations), [])

    def find_by_relations_scoped(
        self, node_id, relations, pack_ids, direction="out", limit=20
    ):
        """#147: what `lever_simulate` calls now.

        The real implementations constrain anchor, other endpoint AND the
        edge itself in the query, before LIMIT -- the edge half in
        particular cannot be reproduced by a caller, because
        `find_by_relations` never returns edge properties. This double
        applies the endpoint half to its canned rows so that a fixture with
        out-of-scope rows still exercises the scoped path. The edge half is
        each store's own; the isolation suite pins it rather than this file.
        """
        if self._raise_on_find_by_relations:
            raise RuntimeError("relation query boom")
        if not pack_ids or not relations:
            return []
        allowed = set(pack_ids)
        return [
            r
            for r in self._relations.get(tuple(relations), [])
            if (r.get("properties") or {}).get("pack_id") in allowed
        ][:limit]


# ---------------------------------------------------------------------------
# Normal
# ---------------------------------------------------------------------------


class TestAnalyseNormal:
    def test_cross_space_neighbors_escalate_i3_and_i7(self):
        # node has no "space" property -> exercises the space_for_node_type()
        # fallback (line ~131) as well as the cross-space escalation.
        node = {"id": "pol-1", "node_type": "Policy"}
        neighbors = [
            {
                "properties": {"id": "pol-2", "space": "policy"},
                "labels": ["Policy"],
                "relation_type": "affects",
            },
            {
                # no "space" property -> must be inferred from label "Outcome"
                "properties": {"id": "out-1"},
                "labels": ["Outcome"],
                "relation_type": "raises",
            },
        ]
        graph = FakeGraphStore(available=True, node=node, neighbors=neighbors)
        engine = ImpactEngine(graph)

        result = engine.analyse("pol-1", change_type="update", depth=2, pack_ids=PACK_IDS)

        assert result.space == "policy"
        assert result.node_type == "Policy"
        assert result.affected_spaces == ["outcome", "policy"]

        triggered_ids = {t["id"] for t in result.triggered}
        # Policy baseline (I4,I5) + update change (I1,I5,I6) + always I1
        # + cross-space escalation (I3) + outcome-space escalation (I7).
        assert triggered_ids == {"I1", "I3", "I4", "I5", "I6", "I7"}
        assert result.to_dict()["found"] is True

    @pytest.mark.parametrize("change_type, expected", [
        ("create", {"I1", "I2", "I6"}), ("delete", {"I1", "I2", "I3", "I5", "I6"}), ("unmapped_change", {"I1", "I2"}),
    ])
    def test_the_change_type_adds_categories(self, change_type, expected):
        graph = FakeGraphStore(node={"id": "x", "node_type": "NoSuchType"})
        result = ImpactEngine(graph).analyse("x", change_type, pack_ids=PACK_IDS)
        assert {t["id"] for t in result.triggered} == expected

    def test_lever_simulate_builds_outcomes_and_concepts_with_predicted_delta(self):
        # #147: lever_simulate gates on get_node_by_id_scoped(lever_id, ...)
        # and then reads relations through find_by_relations_scoped, which
        # constrains anchor/endpoint/edge in the store. So both the anchor
        # and each related node need a pack_id inside PACK_IDS for this
        # "found and in-scope" test to reach the outcome/concept building
        # code rather than the out-of-scope short-circuit.
        outcomes_raw = [
            {"properties": {"id": "out-1", "pack_id": "p1"}, "labels": ["Outcome"], "relation_type": "raises"},
            {"properties": {"id": "out-2", "pack_id": "p1"}, "labels": ["KPI"], "relation_type": "lowers"},
        ]
        concepts_raw = [
            {"properties": {"id": "c-1", "pack_id": "p1"}, "labels": ["Concept"], "relation_type": "affects"},
        ]
        graph = FakeGraphStore(
            available=True,
            node={"id": "lev-1", "node_type": "Lever", "pack_id": "p1"},
            relations={
                ("raises", "lowers", "stabilizes", "optimizes"): outcomes_raw,
                ("affects",): concepts_raw,
            },
        )
        engine = ImpactEngine(graph)

        result = engine.lever_simulate("lev-1", direction="raises", magnitude=0.5, pack_ids=PACK_IDS)

        assert result["predicted_outcome_changes"] == [
            {"node_id": "out-1", "node_type": "Outcome", "name": None, "relation": "raises", "predicted_delta": 0.5},
            {"node_id": "out-2", "node_type": "KPI", "name": None, "relation": "lowers", "predicted_delta": -0.5},
        ]
        assert result["affected_concepts"] == [{"node_id": "c-1", "node_type": "Concept", "name": None}]
        assert "confidence" not in result

    @pytest.mark.parametrize("props, name", [
        ({"name": "n", "title": "t", "label": "l"}, "n"),
        ({"title": "t", "label": "l"}, "t"),
        ({"label": "l"}, "l"),
        ({"name": "  ", "title": "t"}, "t"),
        ({"name": None, "title": 2024}, "2024"),
        ({"name": ["a"], "title": {"b": 1}}, None),
        ({"name": "o", "title": "t"}, "t"),  # a loader stored the id as the name
        ({"name": "o"}, None),
        ({"id": " o ", "name": " o "}, None),  # the id keeps its spaces
        ({"id": " o ", "name": " o ", "title": "t"}, "t"),
        ({"description": "d"}, None),
    ])
    def test_the_name_of_an_outcome(self, props, name):
        row = {"properties": {"id": "o", "pack_id": "p1", **props}, "labels": ["Outcome"], "relation_type": "raises"}
        graph = FakeGraphStore(node={"id": "lev", "node_type": "Lever"},
                               relations={("raises", "lowers", "stabilizes", "optimizes"): [row]})
        got = ImpactEngine(graph).lever_simulate("lev", "raises", 0.5, pack_ids=PACK_IDS)
        assert [o["name"] for o in got["predicted_outcome_changes"]] == [name]


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------


class TestAnalyseAndSimulateErrors:
    def test_an_invalid_direction_is_an_error(self):
        with pytest.raises(ValueError, match="invalid_dir"):
            ImpactEngine(FakeGraphStore(available=False)).lever_simulate("lev1", "invalid_dir", 0.5, pack_ids=[])

    def test_analyse_degrades_when_get_node_by_id_raises(self):
        graph = FakeGraphStore(available=True)
        graph._raise_on_get_node = True
        engine = ImpactEngine(graph)

        result = engine.analyse("n-1", pack_ids=PACK_IDS)

        assert result.space is None
        assert result.node_type is None
        assert result.found is None and result.triggered == [] and graph.neighbour_calls == 0
        assert "unknown whether it exists" in result.summary

    def test_analyse_degrades_when_find_neighbors_raises(self):
        graph = FakeGraphStore(available=True, node={"id": "n-1", "node_type": "Lever"})
        graph._raise_on_find_neighbors = True
        engine = ImpactEngine(graph)

        result = engine.analyse("n-1", pack_ids=PACK_IDS)

        assert result.space == "lever" and result.found is True and result.triggered
        assert result.affected_nodes == []
        assert result.affected_spaces == []

    def test_lever_simulate_degrades_when_find_by_relations_raises(self):
        # #147: the anchor must resolve (in-scope) first, otherwise the missing
        # lever -- not find_by_relations raising -- would be what actually
        # produces the empty lists below.
        graph = FakeGraphStore(available=True, node={"id": "lev-1", "node_type": "Lever"})
        graph._raise_on_find_by_relations = True
        engine = ImpactEngine(graph)

        result = engine.lever_simulate("lev-1", direction="raises", magnitude=0.5, pack_ids=PACK_IDS)

        assert result["predicted_outcome_changes"] == []
        assert result["affected_concepts"] == []


# ---------------------------------------------------------------------------
# Edge
# ---------------------------------------------------------------------------


class TestAnalyseAndSimulateEdges:
    def test_analyse_node_not_found_and_zero_neighbors(self):
        graph = FakeGraphStore(available=True, node=None, neighbors=[])
        engine = ImpactEngine(graph)

        result = engine.analyse("missing-node", change_type="unmapped_change", pack_ids=PACK_IDS)

        assert result.space is None
        assert result.node_type is None
        assert result.affected_nodes == []
        assert result.affected_spaces == []
        assert result.found is False and result.triggered == [] and graph.neighbour_calls == 0
        assert result.summary == "Node 'missing-node' was not found in the packs that you can read."

    @pytest.mark.parametrize("node, is_lever, predicted", [
        ({"node_type": "Lever"}, True, True),
        ({"node_type": "PriceLever", "space": "lever"}, True, True),
        ({"node_type": "Concept"}, False, False),
        ({"node_type": "Lever", "space": "concept"}, False, False),
        # The base grammar does not know this type and the row has no space.
        ({"node_type": "NoSuchType"}, None, True),
    ])
    def test_only_a_known_other_space_is_not_a_lever(self, node, is_lever, predicted):
        row = {"properties": {"id": "o", "pack_id": "p1"}, "labels": ["Outcome"], "relation_type": "raises"}
        graph = FakeGraphStore(node={"id": "x", **node},
                               relations={("raises", "lowers", "stabilizes", "optimizes"): [row]})
        got = ImpactEngine(graph).lever_simulate("x", "raises", 0.5, pack_ids=PACK_IDS)
        assert (got["found"], got["is_lever"], got["node_type"]) == (True, is_lever, node["node_type"])
        assert bool(got["predicted_outcome_changes"]) is bool(got["impact_categories"]) is predicted
        assert (got["note"] == f"Node 'x' is a node of type {node['node_type']}, not a lever. There is no prediction."
                ) is (is_lever is False)
        assert ("unknown whether it is a lever" in got["note"]) is (is_lever is None)

    @pytest.mark.parametrize("failed", [False, True])
    def test_a_lever_that_was_not_found_has_no_prediction(self, failed):
        graph = FakeGraphStore(node=None)
        graph._raise_on_get_node = failed
        got = ImpactEngine(graph).lever_simulate("x", "raises", 0.5, pack_ids=PACK_IDS)
        assert (got["found"], got["is_lever"], got["node_type"]) == (None if failed else False, None, None)
        assert got["predicted_outcome_changes"] == got["affected_concepts"] == got["impact_categories"] == []
        assert ("graph_error" in got) is failed
        assert ("was not found" in got["note"]) is not failed

    def test_lever_simulate_no_matching_relations(self):
        # #147: the anchor must resolve (in-scope) so this exercises "no
        # matching relations" rather than the anchor-missing short-circuit.
        graph = FakeGraphStore(
            available=True, node={"id": "lev-1", "node_type": "Lever"}, relations={}
        )
        engine = ImpactEngine(graph)

        result = engine.lever_simulate("lev-1", direction="optimizes", magnitude=0.2, pack_ids=PACK_IDS)

        assert result["predicted_outcome_changes"] == []
        assert result["affected_concepts"] == []
        assert result["is_lever"] is True and result["impact_categories"] == ["I5", "I7"]
