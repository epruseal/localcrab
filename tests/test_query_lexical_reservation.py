"""#556 and #571: leg top hits in the combined result.

Designs: docs/issue-556-fusion.md, docs/issue-571-fusion-rank.md.
Contract: docs/ARCHITECTURE.md, "결합 결과의 레그 상위".
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from opencrab.ontology import query as query_module
from opencrab.ontology.query import (
    _FOLDED_MEMBERS,
    HybridQuery,
    QueryResult,
    _fusion_line,
    _reserve_leg_tops,
)

FUSION = "fusion:"
LINE = "fusion: {} top keyword hit(s) fall outside the returned results; a larger limit can show them"


def _hybrid(vector=(), bm25=(), fts=()):
    """Build a HybridQuery whose legs return fixed lists."""
    hybrid = HybridQuery(MagicMock(available=False), MagicMock(available=False))
    hybrid._doc_store = MagicMock()
    hybrid._vector_search = MagicMock(return_value=[
        QueryResult(source="vector", node_id=nid, score=score, text=f"v {nid}")
        for nid, score in vector
    ])
    hybrid._bm25_search = MagicMock(return_value=[
        {"source": "bm25", "node_id": nid, "score": score, "text": f"b {nid}", "metadata": {}}
        for nid, score in bm25
    ])
    hybrid._fts_search = MagicMock(return_value=[
        {"source": "keyword", "node_id": nid, "score": score, "text": f"k {nid}",
         "metadata": {}}
        for nid, score in fts
    ])
    return hybrid


def _decoys(n):
    return [f"d{i:02d}" for i in range(n)]


def _fusion(warnings):
    return [w for w in warnings if w.startswith(FUSION)]


def test_rerank_keeps_bm25_top_hit_that_only_one_leg_returns():
    decoys = _decoys(12)
    hybrid = _hybrid(
        vector=[(d, 1.0 - i * 0.01) for i, d in enumerate(decoys)],
        bm25=[("gold", 50.0)] + [(d, 40.0 - i) for i, d in enumerate(decoys)],
        fts=[(d, 9.0 - i * 0.1) for i, d in enumerate(decoys)],
    )
    outcome = hybrid.query("rare common", pack_ids=["pack-a"], limit=5)
    ids = [r.node_id for r in outcome.results]
    assert len(ids) == 5
    assert "gold" in ids
    assert ids[-1] == "gold"
    assert _fusion(outcome.warnings) == []
    scores = [r.score for r in outcome.results]
    assert scores == sorted(scores, reverse=True)


def test_flat_merge_keeps_bm25_top_hit_that_vector_ranked_low():
    decoys = _decoys(8)
    hybrid = _hybrid(
        vector=[(d, 0.9 - i * 0.01) for i, d in enumerate(decoys)] + [("gold", 0.01)],
        bm25=[("gold", 50.0)],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False, use_fts=False)
    ids = [r.node_id for r in outcome.results]
    assert ids == ["d00", "d01", "d02", "gold"]
    assert _fusion(outcome.warnings) == []


def test_unchanged_when_every_leg_top_is_inside_the_window(monkeypatch):
    legs = dict(
        vector=[("a", 0.9), ("b", 0.8)],
        bm25=[("a", 9.0), ("c", 8.0)],
        fts=[("b", 3.0)],
    )
    outcome = _hybrid(**legs).query("q", pack_ids=["pack-a"], limit=10)
    monkeypatch.setattr(
        "opencrab.ontology.query._reserve_leg_tops",
        lambda items, place_ids, window: items,
    )
    plain = _hybrid(**legs).query("q", pack_ids=["pack-a"], limit=10)
    assert [r.node_id for r in outcome.results] == [r.node_id for r in plain.results]
    assert _fusion(outcome.warnings) == []


def _items(*ids):
    return [{"node_id": nid} for nid in ids]


def test_window_four_keeps_a_lexical_top_that_was_already_inside():
    items = _items("A", "B", "C", "F", "M")
    out = _reserve_leg_tops(items, ["M", "F"], 4)
    assert [i["node_id"] for i in out] == ["A", "B", "F", "M", "C"]
    assert len(out) == len(items)
    assert {id(x) for x in out} == {id(x) for x in items}


def test_window_two_moves_one_top_and_warns_for_the_displaced_one():
    assert [i["node_id"] for i in _reserve_leg_tops(_items("A", "F", "M"), ["M", "F"], 2)] == ["A", "M", "F"]
    hybrid = _flat_hybrid(vector=[("A", 1.0, "va", {}), ("F", 0.9, "vf", {}), ("M", 0.05, "vm", {})], bm25=["M"], fts=["F"])
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=2, use_rerank=False)
    assert [r.node_id for r in outcome.results] == ["A", "M"]
    assert _fusion(outcome.warnings) == [LINE.format(1)]


def test_window_one_moves_nothing_and_counts_the_top():
    hybrid = _hybrid(
        vector=[("d00", 0.9)],
        bm25=[("gold", 50.0), ("d00", 40.0)],
        fts=[("d00", 3.0)],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=1)
    assert [r.node_id for r in outcome.results] == ["d00"]
    assert len(_fusion(outcome.warnings)) == 1


def _with_neighbour(hybrid):
    hybrid._graph_expand = MagicMock(return_value=[QueryResult(source="graph", node_id="G", score=0.01, text="g")])
    return hybrid


@pytest.mark.parametrize("limit", [1, 2, 4, 10])
def test_a_vector_or_graph_top_outside_the_window_gives_no_line(limit):
    """부르는 쪽이 할 일이 없다. 어휘 1위는 어느 창에도 있다(#1275)."""
    words = _decoys(12)
    hybrid = _with_neighbour(_hybrid(vector=[("V", 0.05)], bm25=[(d, 50.0 - i) for i, d in enumerate(words)],
                                     fts=[(d, 30.0 - i) for i, d in enumerate(words)]))
    full = [r.node_id for r in hybrid.query("q", pack_ids=["pack-a"], limit=50).results]
    assert full[:10] == words[:10] and {"V", "G"} <= {*full[10:]}
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=limit)
    assert [r.node_id for r in outcome.results] == words[:limit]
    assert _fusion(outcome.warnings) == []


def test_a_graph_top_outside_the_window_of_the_flat_merge_gives_no_line():
    hybrid = _with_neighbour(_flat_hybrid(vector=[("V", 0.9, "v", {})], bm25=["M"]))
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=2, use_rerank=False)
    assert [r.node_id for r in outcome.results] == ["V", "M"]
    assert _fusion(outcome.warnings) == []


def test_folded_member_top_moves_its_group_once():
    rep = {"node_id": "R", _FOLDED_MEMBERS: [{"node_id": "M1"}, {"node_id": "M2"}]}
    items = [*_items("A", "B", "C", "D"), rep]
    out = _reserve_leg_tops(items, ["M1", "M2"], 4)
    assert [i["node_id"] for i in out[:4]] == ["A", "B", "C", "R"]
    assert _fusion_line(["M1", "M2"], out[:4]) == [] and _fusion_line(["M1", "M2"], out[:3]) == [LINE.format(2)]
    flat = [x["node_id"] for i in out for x in [i, *i.get(_FOLDED_MEMBERS, [])]]
    assert len(flat) == len(set(flat))


def test_top_that_is_not_in_the_results_takes_no_place():
    out = _reserve_leg_tops(_items("A", "B", "C", "F"), ["gone", "F"], 2)
    assert [i["node_id"] for i in out] == ["A", "F", "B", "C"]


def test_a_first_hit_that_the_ranking_dropped_is_not_counted(monkeypatch):
    real = query_module._fold_identical_bodies
    monkeypatch.setattr(query_module, "_fold_identical_bodies", lambda items: [i for i in real(items) if i["node_id"] != "M"])
    outcome = _flat_hybrid(vector=[("A", 1.0, "va", {})], bm25=["M"]).query("q", pack_ids=["pack-a"], limit=1, use_rerank=False)
    assert [r.node_id for r in outcome.results] == ["A"] and _fusion(outcome.warnings) == []


def test_limit_zero_and_negative_keep_the_old_slice():
    decoys = _decoys(6)
    legs = dict(
        vector=[(d, 0.9 - i * 0.01) for i, d in enumerate(decoys)],
        bm25=[("gold", 50.0)] + [(d, 40.0 - i) for i, d in enumerate(decoys)],
        fts=[(d, 3.0 - i * 0.1) for i, d in enumerate(decoys)],
    )
    zero = _hybrid(**legs).query("q", pack_ids=["pack-a"], limit=0)
    assert zero.results == []
    assert _fusion(zero.warnings) == []
    neg = _hybrid(**legs).query("q", pack_ids=["pack-a"], limit=-2)
    full = _hybrid(**legs).query("q", pack_ids=["pack-a"], limit=100)
    assert [r.node_id for r in neg.results] == [r.node_id for r in full.results][:-2]
    assert _fusion(neg.warnings) == []


def _flat_hybrid(vector, bm25=(), fts=()):
    """Flat merge keeps the vector value of a node that the vector leg also returns."""
    hybrid = HybridQuery(MagicMock(available=False), MagicMock(available=False))
    hybrid._doc_store = MagicMock()
    hybrid._vector_search = MagicMock(return_value=[
        QueryResult(source="vector", node_id=nid, score=score, text=text, metadata=dict(meta))
        for nid, score, text, meta in vector
    ])
    hybrid._bm25_search = MagicMock(return_value=[
        {"source": "bm25", "node_id": nid, "score": 5.0, "text": f"b {nid}", "metadata": {}}
        for nid in bm25
    ])
    hybrid._fts_search = MagicMock(return_value=[
        {"source": "keyword", "node_id": nid, "score": 3.0, "text": f"k {nid}", "metadata": {}}
        for nid in fts
    ])
    return hybrid


def test_query_keeps_fts_top_that_was_already_inside_the_window():
    hybrid = _flat_hybrid(
        vector=[("A", 1.0, "va", {}), ("B", 0.9, "vb", {}), ("C", 0.8, "vc", {}),
                ("F", 0.7, "vf", {}), ("M", 0.05, "vm", {})],
        bm25=["M"],
        fts=["F"],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False)
    assert [r.node_id for r in outcome.results] == ["A", "B", "F", "M"]
    assert _fusion(outcome.warnings) == []


def test_query_moves_the_group_of_a_folded_member_top():
    same = {"pack_id": "pack-a"}
    hybrid = _flat_hybrid(
        vector=[("A", 1.0, "va", {}), ("B", 0.9, "vb", {}), ("C", 0.8, "vc", {}),
                ("D", 0.7, "vd", {}), ("R", 0.2, "same body", same),
                ("M1", 0.1, "same body", same)],
        bm25=["M1"],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False)
    assert [r.node_id for r in outcome.results] == ["A", "B", "C", "R"]
    rep = outcome.results[-1]
    assert [m.node_id for m in rep.folded_members] == ["M1"]
    flat = [x for r in outcome.results for x in [r.node_id, *(m.node_id for m in r.folded_members)]]
    assert len(flat) == len(set(flat))
    assert _fusion(outcome.warnings) == []


# --- #571: the lexical legs keep their first two hits ---


def test_rerank_keeps_two_bm25_hits_that_only_one_leg_returns():
    decoys = _decoys(16)
    hybrid = _hybrid(
        vector=[(d, 1.0 - i * 0.01) for i, d in enumerate(decoys)],
        bm25=[("gold1", 50.0), ("gold2", 49.0)] + [(d, 40.0 - i) for i, d in enumerate(decoys)],
        fts=[(d, 9.0 - i * 0.1) for i, d in enumerate(decoys)],
    )
    outcome = hybrid.query("rare common", pack_ids=["pack-a"], limit=8)
    ids = [r.node_id for r in outcome.results]
    assert len(ids) == 8
    assert ids[-2:] == ["gold1", "gold2"]
    assert _fusion(outcome.warnings) == []
    scores = [r.score for r in outcome.results]
    assert scores == sorted(scores, reverse=True)


def test_flat_merge_keeps_the_bm25_second_hit_that_vector_ranked_low():
    decoys = _decoys(8)
    hybrid = _hybrid(
        vector=[(d, 0.9 - i * 0.01) for i, d in enumerate(decoys)]
        + [("gold1", 0.02), ("gold2", 0.01)],
        bm25=[("gold1", 50.0), ("gold2", 49.0)],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False, use_fts=False)
    assert [r.node_id for r in outcome.results] == ["d00", "d01", "gold1", "gold2"]
    assert _fusion(outcome.warnings) == []


def _ladder(limit):
    hybrid = _flat_hybrid(
        vector=[("A", 1.0, "va", {}), ("B", 0.9, "vb", {}), ("C", 0.8, "vc", {}),
                ("D", 0.7, "vd", {}), ("E", 0.6, "ve", {}), ("M1", 0.05, "vm1", {}),
                ("M2", 0.04, "vm2", {}), ("F1", 0.03, "vf1", {})],
        bm25=["M1", "M2"],
        fts=["F1"],
    )
    return hybrid.query("q", pack_ids=["pack-a"], limit=limit, use_rerank=False)


def test_window_four_keeps_both_first_hits_before_a_second_hit():
    outcome = _ladder(4)
    assert [r.node_id for r in outcome.results] == ["A", "B", "M1", "F1"]
    assert _fusion(outcome.warnings) == []


def test_window_five_gives_no_line_for_the_second_hit_past_the_cap():
    outcome = _ladder(5)
    assert [r.node_id for r in outcome.results] == ["A", "B", "C", "M1", "F1"]
    assert _fusion(outcome.warnings) == []


@pytest.mark.parametrize(("limit", "shown", "lost"), [(1, ["A"], 2), (2, ["A", "M1"], 1), (3, ["A", "B", "M1"], 1)])
def test_a_small_window_warns_only_for_the_first_hits(limit, shown, lost):
    outcome = _ladder(limit)
    assert [r.node_id for r in outcome.results] == shown
    assert _fusion(outcome.warnings) == [LINE.format(lost)]


def test_window_eight_keeps_every_lexical_second_hit():
    outcome = _ladder(8)
    assert [r.node_id for r in outcome.results] == ["A", "B", "C", "D", "E", "M1", "M2", "F1"]
    assert _fusion(outcome.warnings) == []


def test_query_keeps_the_fts_second_hit():
    hybrid = _flat_hybrid(
        vector=[("A", 1.0, "va", {}), ("B", 0.9, "vb", {}), ("C", 0.8, "vc", {}),
                ("D", 0.7, "vd", {}), ("F2", 0.05, "vf2", {})],
        fts=["A", "F2"],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False, use_bm25=False)
    assert [r.node_id for r in outcome.results] == ["A", "B", "C", "F2"]
    assert _fusion(outcome.warnings) == []


def test_query_moves_the_group_of_a_folded_second_hit():
    same = {"pack_id": "pack-a"}
    hybrid = _flat_hybrid(
        vector=[("A", 1.0, "va", {}), ("B", 0.9, "vb", {}), ("C", 0.8, "vc", {}),
                ("D", 0.7, "vd", {}), ("R", 0.2, "same body", same),
                ("M2", 0.1, "same body", same)],
        bm25=["A", "M2"],
    )
    outcome = hybrid.query("q", pack_ids=["pack-a"], limit=4, use_rerank=False, use_fts=False)
    assert [r.node_id for r in outcome.results] == ["A", "B", "C", "R"]
    assert [m.node_id for m in outcome.results[-1].folded_members] == ["M2"]
    flat = [x for r in outcome.results for x in [r.node_id, *(m.node_id for m in r.folded_members)]]
    assert len(flat) == len(set(flat))
    assert _fusion(outcome.warnings) == []
