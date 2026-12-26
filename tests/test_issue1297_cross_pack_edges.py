"""#1297: 팩 하나의 엣지 목록에 다른 팩의 노드로 가는 엣지가 나온다. 읽을 수 없는 팩은 드러나지 않는다.

순서, 상한과 읽는 비용은 ``test_capped_graph_reads.py``가 본다.
"""
from __future__ import annotations

import pytest

from tests.test_node_listing_583 import FOREIGN, world  # noqa: F401 -- fixture

X, Y = "conv", "other"


@pytest.fixture
def packs(world):  # noqa: F811
    for pack in (X, Y, FOREIGN):
        world.add(pack, f"{pack}-1")
        world.add(pack, f"{pack}-2")
    return world


def _link(world, source, target, pack=None, relation="relates"):  # noqa: F811
    world.graph.upsert_edge("Document", source, relation, "Document", target, {"pack_id": pack} if pack else {})


def _listed(world, principal=None, **kw):  # noqa: F811
    answer = world.call("ontology_list_edges", principal, **kw)
    assert "error" not in answer, answer
    return [(e["source_props"]["id"], e["target_props"]["id"]) for e in answer["edges"]], answer


@pytest.mark.parametrize("own", [X, None])
def test_an_edge_to_another_pack_is_in_the_list_of_its_own_pack(packs, own):
    _link(packs, f"{X}-1", f"{Y}-1", own)
    _link(packs, f"{X}-1", f"{X}-2", own)

    edges, answer = _listed(packs, pack_id=X)

    assert edges == [(f"{X}-1", f"{X}-2"), (f"{X}-1", f"{Y}-1")]
    assert answer["total"] == 2 and "truncated" not in answer and "warnings" not in answer
    assert [e["target_props"]["pack_id"] for e in answer["edges"]] == [X, Y]
    assert _listed(packs, pack_id=Y)[0] == []
    assert _listed(packs)[0] == edges


def test_the_pack_of_the_edge_comes_before_the_pack_of_its_source(packs):
    _link(packs, f"{Y}-1", f"{X}-1", X)
    _link(packs, f"{Y}-1", f"{Y}-2", X)

    assert _listed(packs, pack_id=X)[0] == [(f"{Y}-1", f"{X}-1"), (f"{Y}-1", f"{Y}-2")]
    assert _listed(packs, pack_id=Y)[0] == []


def test_an_edge_that_touches_an_unreadable_pack_leaves_no_trace(packs):
    _link(packs, f"{X}-1", f"{X}-2", X)
    before = [packs.call("ontology_list_edges", pack_id=X, limit=limit) for limit in (1, 200)]
    _link(packs, f"{X}-1", f"{FOREIGN}-1", X)
    _link(packs, f"{FOREIGN}-1", f"{X}-1", X)
    _link(packs, f"{X}-1", f"{X}-2", FOREIGN, relation="cites")

    assert [packs.call("ontology_list_edges", pack_id=X, limit=limit) for limit in (1, 200)] == before
    assert _listed(packs, pack_family=X)[0] == [(f"{X}-1", f"{X}-2")]
    refused = packs.call("ontology_list_edges", pack_id=FOREIGN)
    absent = packs.call("ontology_list_edges", pack_id="absent")
    assert refused["edges"] == [] and {**refused, "pack_id_filter": None} == {**absent, "pack_id_filter": None}
    # Bob은 자기 팩만 읽는다. X의 엣지는 Bob에게도 나오지 않는다.
    assert _listed(packs, packs.bob, pack_id=FOREIGN)[0] == []


def test_naming_more_packs_never_removes_an_edge(packs):
    _link(packs, f"{X}-1", f"{Y}-1", X)
    _link(packs, f"{X}-1", f"{X}-2", X)
    alone = _listed(packs, pack_id=X)[0]

    assert _listed(packs, pack_family=X)[0] == alone
    assert _listed(packs, pack_id=X, pack_family="absent")[0] == alone
    assert _listed(packs, pack_id=Y, pack_family=X)[0] == alone


def test_a_page_that_is_cut_says_so(packs):
    for target in (f"{X}-2", f"{Y}-1", f"{Y}-2"):
        _link(packs, f"{X}-1", target, X)
    for limit in (1, 2, 3):
        edges, answer = _listed(packs, pack_id=X, limit=limit)
        assert len(edges) == limit and answer.get("truncated", False) == (limit < 3)
