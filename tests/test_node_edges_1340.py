"""#1340: 한 노드의 관계를 모두 읽는다. ``ontology_list_edges``의 ``node_id``와 ``offset``.

팩의 범위와 차례는 ``test_issue1297_cross_pack_edges.py``와 ``test_capped_graph_reads.py``가 함께 본다.
"""
from __future__ import annotations

import json
import random
import sqlite3

import pytest

from opencrab.stores import _sql_graph_base as base
from opencrab.stores.local_graph_store import LocalGraphStore
from tests.test_capped_graph_reads import (  # noqa: F401 -- fixtures
    ROUTES,
    _edge_keys,
    _random_graph,
    _raw,
    _seed,
    _spy,
    _use_route,
    _want_edges,
    local,
    store,
)
from tests.test_node_listing_583 import FOREIGN, world  # noqa: F401 -- fixture
from tests.test_query_result_links_1151 import _set_props

X, Y = "conv", "other"


def _listed(world, principal=None, **kw):  # noqa: F811
    answer = world.call("ontology_list_edges", principal, **kw)
    assert "error" not in answer, answer
    return [(e["source_props"]["id"], e["relation"], e["target_props"]["id"]) for e in answer["edges"]], answer


def _link(world, source, relation, target, pack=X, **props):  # noqa: F811
    world.graph.upsert_edge("Document", source, relation, "Document", target, {**props, "pack_id": pack} if pack else props)


# ---------------------------------------------------------------------------
# 저장소
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_the_edges_of_a_node_and_the_pages_match_the_oracle(store, monkeypatch, route):  # noqa: F811
    _use_route(monkeypatch, route)
    if store._dialect.name == "sqlite":
        store._ensure_edge_pack_index(store._conn)
    rng = random.Random(1340)
    for _round in range(8):
        for table in ("graph_edges", "graph_nodes"):
            _raw(store, f"DELETE FROM {store._table(table)}")
        nodes, edges = _random_graph(rng)
        _seed(store, nodes, edges)
        for packs in (["p"], ["p", "q", "r"]):
            for owners in (None, ["p"], ["r", "q"]):
                for revisions in (False, True):
                    every = _want_edges(nodes, edges, packs, revisions, owners)
                    for node_id in (None, *dict.fromkeys(name for name, _p, _s in nodes[:6]), "nowhere"):
                        want = every if node_id is None else [key for key in every if node_id in (key[0], key[2])]
                        for limit, offset in ((1000, 0), (2, 0), (3, 1), (2, 4), (1000, 3), (5, len(want)), (1, 10**6)):
                            got = store.export_edges_scoped(
                                packs, limit, include_revisions=revisions, owner_packs=owners, node_id=node_id, offset=offset)
                            assert _edge_keys(got) == want[offset:offset + limit], (node_id, limit, offset)


@pytest.mark.parametrize("analyzed", [False, True])
def test_only_the_edges_of_the_node_are_read(local, monkeypatch, analyzed):  # noqa: F811
    """한 문장으로 읽는다. 다른 노드의 엣지가 많아도, 이웃이 그 관계로 가는 곳이 많아도 이 노드의 엣지만 색인으로 찾는다."""
    names = [f"n{i:04d}" for i in range(1500)]
    _seed(local, [("hub", "p", "s"), *((name, "p", "s") for name in names)],
          [("n0000", "r", name, "p") for name in names[1:]] + [(name, "r", "hub", "p") for name in names[:40]]
          + [("hub", "r", name, "p") for name in names[:30]])
    local._ensure_edge_pack_index(local._conn)
    if analyzed:
        _raw(local, "ANALYZE")
    assert len(_by_index(local, monkeypatch, "hub", offset=65)) == 5


@pytest.mark.parametrize("analyzed", [False, True])
@pytest.mark.parametrize("entering", [False, True])
def test_a_node_beside_a_hub_reads_its_own_edge_only(local, monkeypatch, entering, analyzed):  # noqa: F811
    """모든 엣지가 한 노드에 모여 있으면 통계의 평균이 표의 크기와 같다. 그래도 표를 훑지 않는다."""
    names = [f"n{i:04d}" for i in range(1500)]
    _seed(local, [("hub", "p", "s"), *((name, "p", "s") for name in names)],
          [(name, "r", "hub", "p") if entering else ("hub", "r", name, "p") for name in names])
    local._ensure_edge_pack_index(local._conn)
    if analyzed:
        _raw(local, "ANALYZE")
    assert len(_by_index(local, monkeypatch, "n0007")) == 1


def _by_index(local, monkeypatch, node_id, **kw):  # noqa: F811
    """한 노드의 엣지. 한 문장이 두 쪽의 엣지와 두 끝의 노드를 모두 색인으로 찾는지도 본다."""
    for owners in (None, ["p"]):
        ran = _spy(local, monkeypatch)
        found = local.export_edges_scoped(["p"], 10, owner_packs=owners, node_id=node_id, **kw)
        [(sql, params, _found)] = ran
        steps = [row[3] for row in local._conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        assert not [step for step in steps if step.startswith("SCAN")
                    and {"graph_edges", "graph_nodes", "a", "b"} & set(step.split())], steps
        edges = [step for step in steps if step.startswith("SEARCH graph_edges")]
        assert len(edges) == 2 and "(from_id=?)" in edges[0] and "(to_id=?" in edges[1], steps
        assert all(any(step.startswith(f"SEARCH {end} ") and "node_id=?" in step for step in steps) for end in "ab"), steps
    return found


def test_a_hidden_edge_of_the_old_key_leaves_no_trace(tmp_path):
    """옛 복합 키에서는 유형만 다른 두 엣지가 있을 수 있다. 읽을 수 없는 쪽은 중복으로도, 더 있다는 표시로도 나오지 않는다."""
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE graph_nodes (node_type TEXT, node_id TEXT, space_id TEXT, properties TEXT,"
                     " PRIMARY KEY (node_type, node_id))")
        conn.execute("CREATE TABLE graph_edges (from_type TEXT, from_id TEXT, relation TEXT, to_type TEXT, to_id TEXT,"
                     " properties TEXT, PRIMARY KEY (from_type, from_id, relation, to_type, to_id))")
        for kind, pack in {"L": "secret", "M": "p", "Z": "secret"}.items():
            conn.executemany("INSERT INTO graph_nodes VALUES (?, ?, NULL, ?)",
                             [(kind, name, json.dumps({"id": name, "pack_id": pack})) for name in ("n1", "n2")])
            conn.execute("INSERT INTO graph_edges VALUES (?, 'n1', 'r', ?, 'n2', ?)", (kind, kind, json.dumps({"pack_id": pack})))
        # 해독할 수 없는 속성은 안전한 문장으로 다시 읽는다. 자리는 그대로다.
        conn.execute("INSERT INTO graph_edges VALUES ('M', 'n1', 's', 'M', 'n2', '{bad')")
    old = LocalGraphStore(str(path))
    try:
        for node_id in ("n1", "n2"):
            for owners in (None, ["p"]):
                rows = old.export_edges_scoped(["p"], 10, owner_packs=owners, node_id=node_id)
                assert [(row["source_labels"], row["relation"], row["target_labels"]) for row in rows] == [
                    (["M"], "r", ["M"]), (["M"], "s", ["M"])]
                assert rows == old.export_edges_scoped(["p"], 10, owner_packs=owners)
                for offset in (1, 2):
                    assert old.export_edges_scoped(["p"], 10, owner_packs=owners, node_id=node_id, offset=offset) == rows[offset:]
        assert len(old.export_edges_scoped(["p", "secret"], 10, node_id="n1")) == 4
    finally:
        old.close()


def test_the_pages_of_the_whole_list_keep_the_order_of_a_large_scope(local, monkeypatch):  # noqa: F811
    monkeypatch.setattr(base, "_SMALL_SCOPE", 0)
    _seed(local, [(f"n{i:03d}", "p", "s") for i in range(300)], [(f"n{i:03d}", "r", f"n{i + 1:03d}", "p") for i in range(299)])
    whole = _edge_keys(local.export_edges_scoped(["p"], 1000))
    pages = [_edge_keys(local.export_edges_scoped(["p"], 70, offset=start)) for start in range(0, 420, 70)]
    assert len(whole) == 299 and sum(pages, []) == whole and pages[-1] == []


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------


@pytest.fixture
def linked(world):  # noqa: F811
    """``hub``로 들어오는 것, 나가는 것, 자기 자신으로 가는 것과 다른 노드끼리의 것."""
    for pack, name in ((X, "hub"), (X, "a"), (X, "b"), (Y, "y"), (FOREIGN, "f")):
        world.add(pack, name, name=f"{name}의 이름", text="본문 " * 50)
    _link(world, "a", "relates", "hub", method="review")
    _link(world, "hub", "cites", "b")
    _link(world, "b", "cites", "hub")
    _link(world, "hub", "relates", "hub")
    _link(world, "hub", "relates", "y", None)
    _link(world, "y", "relates", "hub", Y)
    _link(world, "a", "relates", "b")
    return world


HUB = [("a", "relates", "hub"), ("b", "cites", "hub"), ("hub", "cites", "b"), ("hub", "relates", "hub"),
       ("hub", "relates", "y"), ("y", "relates", "hub")]


def test_every_edge_of_the_node_comes_once_with_short_ends(linked):
    edges, answer = _listed(linked, node_id="hub")
    assert edges == HUB
    assert (answer["total"], answer["node_id_filter"], answer["pack_id_filter"]) == (6, "hub", None)
    assert "truncated" not in answer
    first = answer["edges"][0]
    assert first["source_props"] == {"id": "a", "name": "a의 이름", "space": "resource", "pack_id": X}
    assert first["target_props"] == {"id": "hub", "name": "hub의 이름", "space": "resource", "pack_id": X}
    assert (first["source_labels"], first["target_labels"]) == (["Document"], ["Document"])
    assert first["rel_props"]["method"] == "review"
    # 팩을 함께 주면 둘 다 맞는 것이다. 그 팩에 속한 엣지는 다른 팩의 노드로도 간다(#1297).
    assert _listed(linked, node_id="hub", pack_id=X)[0] == HUB[:5]
    assert _listed(linked, node_id="hub", pack_id=Y)[0] == HUB[5:]
    assert _listed(linked, node_id="y", pack_family=X)[0] == [HUB[4]]


def test_an_answer_without_the_node_is_as_before(linked):
    whole, answer = _listed(linked)
    assert whole == sorted([*HUB, ("a", "relates", "b")])
    assert set(answer) == {"edges", "total", "pack_id_filter"}
    assert answer["edges"][0]["source_props"]["text"].startswith("본문")
    for same in ({"node_id": None}, {"node_id": ""}, {"offset": 0}, {"offset": 0.0}):
        assert _listed(linked, **same)[1] == answer


@pytest.mark.parametrize("choice", [{}, {"node_id": "hub"}, {"pack_id": X}, {"node_id": "hub", "pack_id": X}])
def test_the_pages_join_to_the_whole_list(linked, choice):
    whole, _answer = _listed(linked, **choice)
    for limit in (1, 2, 4):
        joined, offset, more = [], 0, True
        while more:
            page, answer = _listed(linked, limit=limit, offset=offset, **choice)
            joined += page
            assert set(answer) - {"truncated"} == set(_answer), "건너뛴 수는 답에 싣지 않는다"
            offset, more = offset + limit, "truncated" in answer and offset <= len(whole)
        assert joined == whole and offset - limit < len(whole)
    assert _listed(linked, offset=len(whole), **choice)[1]["edges"] == []
    assert "truncated" not in _listed(linked, offset=2**63 - 1, **choice)[1]
    assert "truncated" not in _listed(linked, limit=0, offset=1, **choice)[1]


def test_an_unreadable_node_and_a_missing_node_give_the_same_answer(linked):
    _link(linked, "f", "relates", "f", FOREIGN)
    _link(linked, "hub", "affects", "f")
    _link(linked, "f", "affects", "hub", FOREIGN)
    _link(linked, "a", "affects", "hub", FOREIGN)
    assert _listed(linked, node_id="hub")[0] == HUB
    linked.add(X, "alone")
    linked.add(X, "vrev:1")
    _link(linked, "vrev:1", "relates", "hub")
    assert _listed(linked, node_id="hub")[0] == HUB
    answers = []
    for node_id in ("f", "nowhere", "alone", "vrev:1"):
        answer = _listed(linked, node_id=node_id)[1]
        assert answer.pop("node_id_filter") == node_id
        answers.append(json.dumps(answer, sort_keys=True))
    assert len(set(answers)) == 1 and json.loads(answers[0]) == {"edges": [], "total": 0, "pack_id_filter": None}
    assert _listed(linked, linked.bob, node_id="hub")[0] == []


def test_a_node_with_many_edges_is_read_with_a_short_answer(world):  # noqa: F811
    """이슈의 재현. 앞의 코드에서는 팩의 엣지를 모두 받아야 했다."""
    text = "이 항목은 지어낸 설명이다. " * 15
    world.add(X, "valve", name="밸브", description=text)
    for number in range(60):
        world.add(X, f"item-{number:03d}", name=f"항목 {number}", description=text)
    for number in range(59):
        _link(world, f"item-{number:03d}", "relates", f"item-{number + 1:03d}")
    for number in range(40):
        _link(world, f"item-{number:03d}", "affects", "valve", method="점검 기록")
    edges, answer = _listed(world, node_id="valve")
    assert edges == [(f"item-{number:03d}", "affects", "valve") for number in range(40)]
    assert len(json.dumps(answer, ensure_ascii=False)) < 20_000


def test_an_end_without_an_id_or_a_name_is_named_by_the_edge(linked):
    """옛 노드의 속성에는 id가 없을 수 있다. id를 이름으로 넣은 노드는 이름이 없는 것이다(#1151)."""
    _set_props(linked.graph, "graph_nodes", "node_id='a'", json.dumps({"pack_id": X}))
    _set_props(linked.graph, "graph_nodes", "node_id='b'", json.dumps({"pack_id": X, "id": "b", "name": "b"}))
    edges = _listed(linked, node_id="hub")[1]["edges"]
    assert [(e["source_props"]["id"], e["source_props"]["name"]) for e in edges[:2]] == [("a", None), ("b", None)]


def test_a_withheld_row_still_counts_as_a_place(linked):
    """해독하지 못한 엣지를 빼도 쪽의 자리는 그대로다. ``offset``에 ``limit``을 더하면 겹치지 않는다."""
    _set_props(linked.graph, "graph_edges", "from_id='b' AND to_id='hub'", "[1]")
    first, answer = _listed(linked, node_id="hub", limit=2)
    assert (first, answer["total"], answer["truncated"], answer["property_decode_error_count"]) == (HUB[:1], 1, True, 1)
    assert _listed(linked, node_id="hub", limit=9, offset=2)[0] == HUB[2:]


def test_the_missing_basis_of_an_edge_is_still_told(world):  # noqa: F811
    world.add(X, "cause", space="lever", node_type="Lever", name="조절")
    world.add(X, "result", space="outcome", node_type="Outcome", name="결과")
    world.graph.upsert_edge("Lever", "cause", "raises", "Outcome", "result", {"pack_id": X})
    [plain] = _listed(world)[1]["edges"]
    [edge] = _listed(world, node_id="cause")[1]["edges"]
    assert edge["basis_missing"] == plain["basis_missing"] == ["method", "evidence_ids"]


@pytest.mark.parametrize("offset", [-1, True, "3", 1.5, 2**63])
def test_a_bad_offset_is_refused_before_a_store_is_opened(monkeypatch, offset):
    from opencrab.mcp import tools

    monkeypatch.setattr(tools, "_get_context", lambda: pytest.fail("a store was opened"))
    assert tools.ontology_list_edges(node_id="hub", offset=offset) == {
        "error": "offset must be an integer of at least 0 and less than 2**63"}
