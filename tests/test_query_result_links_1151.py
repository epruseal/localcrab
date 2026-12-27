"""함께 찾은 두 노드 사이의 엣지를 결과에 싣는다(#1151).

계약은 docs/ARCHITECTURE.md의 "함께 찾은 결과 사이의 관계"에 있다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import logging
import sqlite3
from unittest.mock import MagicMock

import pytest

from opencrab.ontology import leg_failure
from opencrab.ontology.query import HybridQuery, QueryResult
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT, cap_query_item
from tests.test_capped_graph_reads import _raw, _seed, store  # noqa: F401

A, B = "pack-a", "pack-b"


def _set_props(graph, table, where, props, **columns):
    """저장된 속성의 JSON 글을 쓰기 API 아래에서 바꾼다."""
    cast = "CAST(:p AS jsonb)" if graph._dialect.name == "postgres" else ":p"
    more = "".join(f", {name}=:{name}" for name in columns)
    _raw(graph, f"UPDATE {graph._table(table)} SET properties={cast}{more} WHERE {where}", {"p": props, **columns})


def _near(graph, node_id, packs, spaces=None):
    """``find_neighbors``가 주는 한 홉의 엣지 키."""
    rows = graph.find_neighbors(node_id, direction="both", depth=1, limit=50, pack_ids=packs, spaces=spaces)
    return sorted((r["from_id"], r["relation_type"], r["to_id"]) for r in rows)


def _keys(edges):
    return [(e["from_id"], e["relation"], e["to_id"]) for e in edges]


# --- 저장소의 읽기 -------------------------------------------------------------


def test_only_edges_with_both_ends_in_the_list_are_read(store):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("n1", "n2", "n3", "out")],
          [("n2", "supports", "n1", A), ("n1", "about", "n2", None), ("n1", "about", "out", A),
           ("out", "about", "n3", A), ("n1", "about", "n1", A)])
    edges = store.edges_among_scoped(["n1", "n2", "n3", "missing"], [A])
    assert _keys(edges) == [("n1", "about", "n2"), ("n2", "supports", "n1")]
    assert edges[0] == {"from_id": "n1", "relation": "about", "to_id": "n2", "from_type": "Item", "to_type": "Item"}


@pytest.mark.parametrize("ids,packs", [([], [A]), (["n1"], [A]), (["n1", "n2"], [])])
def test_a_list_without_a_pair_or_a_scope_gives_nothing(store, ids, packs):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])
    assert store.edges_among_scoped(ids, packs) == []


def test_the_scope_covers_both_nodes_and_the_edge(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("other", B, "concept"), ("loose", None, "concept")],
          [("n1", "about", "n2", B), ("n1", "about", "other", A), ("other", "about", "n2", A),
           ("n1", "about", "loose", A), ("loose", "about", "n2", None)])
    ids = ["n1", "n2", "other", "loose"]
    assert store.edges_among_scoped(ids, [A]) == []
    assert _keys(store.edges_among_scoped(ids, [A, B])) == [
        ("n1", "about", "n2"), ("n1", "about", "other"), ("other", "about", "n2")]


def test_spaces_keep_only_edges_inside_them(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "claim"), ("n3", A, "concept"), ("n4", A, None)],
          [("n1", "about", "n2", A), ("n2", "about", "n3", A), ("n1", "about", "n3", A), ("n1", "about", "n4", A)])
    ids = ["n1", "n2", "n3", "n4"]
    assert _keys(store.edges_among_scoped(ids, [A], ["concept"])) == [("n1", "about", "n3")]
    assert len(store.edges_among_scoped(ids, [A], ["concept", "claim"])) == 3
    assert _keys(store.edges_among_scoped(ids, [A], [])) == _keys(store.edges_among_scoped(ids, [A]))
    assert len(store.edges_among_scoped(ids, [A])) == 4


@pytest.mark.parametrize("column,props", [("claim", "concept"), ("concept", "claim")])
def test_a_space_must_match_in_the_column_and_in_the_properties(store, column, props):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])
    _set_props(store, "graph_nodes", "node_id='n2'", f'{{"id": "n2", "pack_id": "{A}", "space": "{props}"}}',
               space_id=column)
    assert store.edges_among_scoped(["n1", "n2"], [A], ["concept"]) == [] == _near(store, "n1", [A], ["concept"])


# 저장소가 받을 수 있지만 팩 하나로 읽히지 않는 값이다.
ODD_PACKS = ['{"id": "n2", "pack_id": []}', '{"id": "n2", "pack_id": {}}', '{"id": "n2", "pack_id": ["pack-a"]}',
             '{"id": "n2", "pack_id": 1.2345678901234567}', '{"id": "n2", "pack_id": ""}']


@pytest.mark.parametrize("table,where", [("graph_edges", "from_id='n1'"), ("graph_nodes", "node_id='n2'")])
@pytest.mark.parametrize("props", ODD_PACKS)
def test_an_odd_pack_value_is_judged_as_in_find_neighbors(store, table, where, props):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])
    _set_props(store, table, where, props)
    packs = [A, '["pack-a"]', "1.23456789012346"]
    found = _keys(store.edges_among_scoped(["n1", "n2"], packs))
    assert found == _near(store, "n1", packs)
    assert bool(found) == (table == "graph_edges" and props.endswith('""}'))


def test_a_pack_key_that_appears_twice_is_a_corrupted_row(store):  # noqa: F811
    if store._dialect.name == "postgres":
        pytest.skip("jsonb keeps one value for a key")
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])
    _set_props(store, "graph_nodes", "node_id='n2'", f'{{"id": "n2", "pack_id": "{A}", "pack_id": "{B}"}}')
    assert store.edges_among_scoped(["n1", "n2"], [A]) == [] == _near(store, "n1", [A])


def test_a_revision_is_not_an_end(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("vrev:1", A, "concept"), ("n2", A, "concept")],
          [("vrev:1", "about", "n1", A), ("n1", "about", "vrev:1", A), ("n1", "about", "n2", A)])
    assert _keys(store.edges_among_scoped(["n1", "n2", "vrev:1"], [A])) == [("n1", "about", "n2")]


@pytest.mark.parametrize("table,where", [("graph_edges", "from_id='n1'"), ("graph_nodes", "node_id='n2'")])
def test_a_corrupted_row_is_skipped(store, table, where, caplog):  # noqa: F811
    if store._dialect.name == "postgres":
        pytest.skip("jsonb rejects malformed JSON")
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("n3", A, "concept")],
          [("n1", "about", "n2", A), ("n3", "about", "n1", A)])
    _raw(store, "DROP INDEX idx_nodes_pack")  # 이 색인이 있으면 깨진 JSON을 쓸 수 없다.
    _raw(store, f"UPDATE {table} SET properties='{{bad' WHERE {where}")
    with caplog.at_level(logging.WARNING):
        assert _keys(store.edges_among_scoped(["n1", "n2", "n3"], [A])) == [("n3", "about", "n1")]
    said = " ".join(record.getMessage() for record in caplog.records)
    assert ("corrupted graph edge" in said) == (table == "graph_edges") and "n1" not in said


def test_one_id_with_two_types_gives_the_first_readable_type(tmp_path):
    """옛 복합 키 표에는 한 id의 행이 둘일 수 있다."""
    from opencrab.stores.local_graph_store import LocalGraphStore

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE graph_nodes (node_type TEXT, node_id TEXT, space_id TEXT, properties TEXT,"
                     " PRIMARY KEY (node_type, node_id))")
        conn.execute("CREATE TABLE graph_edges (from_type TEXT, from_id TEXT, relation TEXT, to_type TEXT, to_id TEXT,"
                     " properties TEXT, PRIMARY KEY (from_type, from_id, relation, to_type, to_id))")
        packs = {"Z": A, "M": A, "B": B}
        conn.executemany("INSERT INTO graph_nodes VALUES (?, ?, NULL, ?)", [
            (kind, i, f'{{"id": "{i}", "pack_id": "{pack}"}}') for kind, pack in packs.items() for i in ("n1", "n2")])
        conn.executemany("INSERT INTO graph_edges VALUES (?, 'n1', 'about', ?, 'n2', '{}')", [(k, k) for k in packs])
    old = LocalGraphStore(str(path))
    try:
        assert [e["from_type"] + e["to_type"] for e in old.edges_among_scoped(["n1", "n2"], [A])] == ["MM"]
    finally:
        old.close()


def test_more_edges_than_one_statement_reads(store):  # noqa: F811
    ids = [f"n{i:03d}" for i in range(30)]
    edges = [(a, "about", b, A) for a in ids for b in ids if a < b]
    _seed(store, [(i, A, "concept") for i in ids], edges)
    assert _keys(store.edges_among_scoped(ids[::-1], [A])) == sorted(e[:3] for e in edges)


# --- 질의의 결과 ---------------------------------------------------------------


def _hit(node_id, score, text=None):
    return {"source": "vector", "node_id": node_id, "score": score, "text": text or f"body of {node_id}",
            "metadata": {"node_id": node_id, "pack_id": A}}


def _ask(graph, hits, *, packs=(A,), rerank=True, limit=10, **args):
    hybrid = HybridQuery(MagicMock(available=True), graph)
    hybrid._vector_search = lambda *_a, **_k: [QueryResult(**hit) for hit in hits]
    return hybrid.query("question", pack_ids=list(packs), use_bm25=False, use_rerank=rerank, limit=limit, **args)


def _context(outcome):
    return {r.node_id: r.graph_context for r in outcome.results}


@pytest.mark.parametrize("rerank", [True, False])
def test_two_matched_nodes_show_the_edge_between_them(store, monkeypatch, rerank):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("n3", A, "concept")], [("n2", "supports", "n1", A)])
    hits = [_hit("n1", 0.9), _hit("n2", 0.8), _hit("n3", 0.7)]
    outcome = _ask(store, hits, rerank=rerank)
    edge = {"labels": ["Item"], "relation_type": "supports", "relationship_types": ["supports"], "depth": 1,
            "edge_endpoints": {"from_id": "n2", "to_id": "n1"}}
    assert _context(outcome) == {"n1": {"anchor_id": "n2", **edge}, "n2": {"anchor_id": "n1", **edge}, "n3": None}
    assert outcome.warnings == []
    # 순위, 점수, 그 밖의 칸은 엣지를 읽지 않을 때와 같다.
    monkeypatch.setattr(type(store), "edges_among_scoped", lambda *_a, **_k: [])
    without = _ask(store, hits, rerank=rerank)
    strip = [{**r.to_dict(), "graph_context": None} for r in outcome.results]
    assert strip == [r.to_dict() for r in without.results]


def test_a_graph_neighbour_keeps_its_context_and_its_edge_comes_last(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("far", A, "concept")],
          [("n1", "supports", "far", A), ("n1", "about", "n2", A)])
    context = _context(_ask(store, [_hit("n1", 0.9), _hit("n2", 0.8)]))
    assert context["far"] == {
        "anchor_id": "n1", "labels": ["Item"], "relation_type": "supports", "relationship_types": ["supports"],
        "depth": 1, "edge_endpoints": {"from_id": "n1", "to_id": "far"}}
    # far가 이미 보인 supports보다 아직 안 보인 about이 먼저다.
    assert context["n1"]["edge_endpoints"] == {"from_id": "n1", "to_id": "n2"}
    assert context["n1"]["more_edges"] == 1


@pytest.mark.parametrize("rerank", [True, False])
def test_two_graph_neighbours_tell_that_an_edge_between_them_exists(store, rerank):  # noqa: F811
    """둘 다 그래프 확장의 엣지를 이미 가졌으면 서로의 엣지는 수로만 알린다."""
    _seed(store, [(i, A, "concept") for i in ("n1", "g1", "g2")],
          [("n1", "about", "g1", A), ("n1", "about", "g2", A), ("g1", "contradicts", "g2", A)])
    context = _context(_ask(store, [_hit("n1", 0.9)], rerank=rerank))
    assert [context[i]["edge_endpoints"]["from_id"] for i in ("g1", "g2")] == ["n1", "n1"]
    assert [context[i]["more_edges"] for i in ("n1", "g1", "g2")] == [1, 1, 1]


def test_every_edge_of_a_triangle_is_shown(store):  # noqa: F811
    ids = ["n1", "n2", "n3"]
    _seed(store, [(i, A, "concept") for i in ids], [("n1", "about", "n2", A), ("n1", "about", "n3", A), ("n2", "about", "n3", A)])
    contexts = _context(_ask(store, [_hit(i, 0.9 - n / 10) for n, i in enumerate(ids)])).values()
    assert {tuple(c["edge_endpoints"].values()) for c in contexts} == {("n1", "n2"), ("n1", "n3"), ("n2", "n3")}
    assert {c["more_edges"] for c in contexts} == {1}


def test_the_heavier_relation_then_the_higher_result_comes_first(store):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("n1", "n2", "n3", "n4")],
          [("n1", "about", "n2", A), ("n4", "supports", "n1", A), ("n1", "supports", "n3", A)])
    context = _context(_ask(store, [_hit(i, 0.9 - n / 10) for n, i in enumerate(("n1", "n2", "n3", "n4"))]))
    assert context["n1"]["anchor_id"] == "n3" and context["n1"]["more_edges"] == 2


def test_only_the_returned_results_are_linked(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])
    outcome = _ask(store, [_hit("n1", 0.9), _hit("n2", 0.8)], limit=1)
    assert _context(outcome) == {"n1": None}


def test_a_folded_result_has_its_relation_too(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("n3", A, "concept")], [("n2", "about", "n3", A)])
    outcome = _ask(store, [_hit("n1", 0.9, "same"), _hit("n2", 0.8, "same"), _hit("n3", 0.7)])
    assert _context(outcome)["n3"]["anchor_id"] == "n2"
    member, = outcome.results[0].metadata["folded_duplicates"]["members"]
    assert member["node_id"] == "n2" and member["graph_context"]["anchor_id"] == "n3"


def test_an_edge_outside_the_scope_or_the_spaces_is_not_shown(store):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("n3", A, "claim")],
          [("n1", "about", "n2", B), ("n1", "about", "n3", A)])
    hits = [_hit("n1", 0.9), _hit("n2", 0.8), _hit("n3", 0.7)]
    assert set(_context(_ask(store, hits, spaces=["concept"])).values()) == {None}
    assert _context(_ask(store, hits))["n1"]["anchor_id"] == "n3"


def test_a_failed_read_keeps_the_results_and_says_so(store, monkeypatch):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept")], [("n1", "about", "n2", A)])

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret-mark")

    monkeypatch.setattr(type(store), "edges_among_scoped", boom)
    outcome = _ask(store, [_hit("n1", 0.9), _hit("n2", 0.8)])
    assert _context(outcome) == {"n1": None, "n2": None}
    # The relations of each result need the same read.
    assert outcome.warnings == [leg_failure.LINKS_FAILED, leg_failure.relations_failed(2, 2)]
    assert "secret-mark" not in "".join(outcome.warnings)


# --- 결과 노드의 직접 관계 ------------------------------------------------------


def _star(graph, near, space="concept", **more):
    """``hub``와 바로 이어진 노드 ``near``개."""
    ids = [f"p{n}" for n in range(near)]
    _seed(graph, [("hub", A, space), *((i, A, "concept") for i in ids)], [("hub", "about", i, A) for i in ids])


def _name(graph, node_id, name, pack=A):
    _set_props(graph, "graph_nodes", f"node_id='{node_id}'", f'{{"id": "{node_id}", "pack_id": "{pack}", "name": "{name}"}}')


def _relations(outcome):
    return {r.node_id: r.to_dict().get("relations") for r in outcome.results}


@pytest.mark.parametrize("rerank", [True, False])
def test_a_result_shows_the_relations_of_its_node(store, monkeypatch, rerank):  # noqa: F811
    _seed(store, [("hub", A, "concept"), ("up", A, "claim"), ("down", A, "evidence"), ("alone", A, "concept")],
          [("up", "raises", "hub", A), ("hub", "about", "down", A)])
    _name(store, "up", "거름망 청소")
    _name(store, "down", "down")  # 적재기가 이름 대신 넣은 id다.
    outcome = _ask(store, [_hit("hub", 0.9), _hit("alone", 0.8)], rerank=rerank, limit=2)
    found = _relations(outcome)
    assert sorted(found["hub"], key=lambda r: r["from_id"]) == [
        {"relation": "about", "from_id": "hub", "to_id": "down", "name": None},
        {"relation": "raises", "from_id": "up", "to_id": "hub", "name": "거름망 청소"}]
    assert "relations" not in outcome.results[1].to_dict() and outcome.warnings == []
    assert not any("more_relations" in r.to_dict() for r in outcome.results)
    # 다른 칸과 차례는 관계를 읽지 않을 때와 같다.
    monkeypatch.setattr(HybridQuery, "_add_relations", lambda *_a: None)
    without = _ask(store, [_hit("hub", 0.9), _hit("alone", 0.8)], rerank=rerank, limit=2)
    assert [{k: v for k, v in r.to_dict().items() if k != "relations"} for r in outcome.results] == [
        r.to_dict() for r in without.results]


@pytest.mark.parametrize("near", [4, 5, 6, 9])
def test_five_relations_are_shown_and_more_are_told(store, near):  # noqa: F811
    _star(store, near)
    [hub] = [r.to_dict() for r in _ask(store, [_hit("hub", 0.9)], limit=1).results]
    assert len({r["to_id"] for r in hub["relations"]}) == len(hub["relations"]) == min(near, 5)
    assert hub.get("more_relations") == (True if near > 5 else None)


@pytest.mark.parametrize(("space", "shown"), [
    ("evidence", False), ("resource", False), ("claim", True), ("lever", True), ("outcome", True), (None, True)])
def test_a_source_node_shows_no_relations(store, space, shown):  # noqa: F811
    _star(store, 7, space)
    [hub] = _ask(store, [_hit("hub", 0.9)], limit=1).results
    assert ("relations" in hub.to_dict()) == ("more_relations" in hub.to_dict()) == shown


def test_an_old_node_without_a_space_has_the_space_of_its_type(store):  # noqa: F811
    _star(store, 2, None)
    _raw(store, f"UPDATE {store._table('graph_nodes')} SET node_type='TextUnit' WHERE node_id='hub'")
    _raw(store, f"UPDATE {store._table('graph_edges')} SET from_type='TextUnit'")
    assert _relations(_ask(store, [_hit("hub", 0.9)], limit=1)) == {"hub": None}


def test_relations_stay_inside_the_packs_and_the_spaces(store):  # noqa: F811
    _seed(store, [("hub", A, "concept"), ("in", A, "concept"), ("claim", A, "claim"), ("other", B, "concept"), ("loose", None, "concept"),
                  ("behind", A, "concept")],
          [("hub", "about", "in", A), ("hub", "about", "claim", A), ("hub", "about", "other", A), ("hub", "about", "loose", A),
           ("hub", "about", "behind", B)])

    def ends(**args):
        [hub] = [r.to_dict() for r in _ask(store, [_hit("hub", 0.9)], limit=1, **args).results]
        assert "more_relations" not in hub
        return {r["to_id"] for r in hub.get("relations", [])}

    assert ends() == {"in", "claim"}
    assert ends(spaces=["concept"]) == {"in"}
    assert ends(spaces=["claim"]) == set()


def test_a_text_of_another_pack_does_not_show_the_relations_of_the_node(store):  # noqa: F811
    """노드와 원문이 같은 id로 다른 팩에 있는 옛 자료다. 지금의 쓰기는 이것을 거부한다."""
    _star(store, 2)
    for pack, shown in ((A, True), (B, False)):
        hit = {**_hit("hub", 0.9), "metadata": {"pack_id": pack}}
        [hub] = [r.to_dict() for r in _ask(store, [hit], packs=[A, B], limit=1).results]
        assert hub["metadata"]["pack_id"] == pack and ("relations" in hub) == shown


def test_a_failed_second_read_is_a_failed_relation_read(store, monkeypatch):  # noqa: F811
    _star(store, 2)
    monkeypatch.setattr(HybridQuery, "_result_links", lambda *_a: {})

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret-mark")

    monkeypatch.setattr(type(store), "edges_among_scoped", boom)
    outcome = _ask(store, [_hit("hub", 0.9)], limit=1)
    assert _relations(outcome) == {"hub": None} and outcome.warnings == [leg_failure.relations_failed(1, 1)]


def test_only_the_returned_places_read_their_relations(store, monkeypatch):  # noqa: F811
    _seed(store, [(i, A, "concept") for i in ("n1", "n2", "n3", "x")] + [("doc", A, "evidence")],
          [(i, "about", "x", A) for i in ("n1", "n2", "n3", "doc")])
    asked = []
    real = type(store).find_neighbors
    monkeypatch.setattr(HybridQuery, "_graph_expand", lambda *_a, **_k: [])
    monkeypatch.setattr(type(store), "find_neighbors", lambda self, **kw: asked.append(kw["node_id"]) or real(self, **kw))
    hits = [_hit("n1", 0.9, "same"), _hit("n2", 0.8, "same"), _hit("doc", 0.7), _hit("raw", 0.6), _hit("n3", 0.5)]
    outcome = _ask(store, hits, limit=3)
    assert [r.node_id for r in outcome.results] == ["n1", "doc", "raw"] and asked == ["n1"]
    [member] = outcome.results[0].metadata["folded_duplicates"]["members"]
    assert member["node_id"] == "n2" and "relations" not in member


def test_a_failed_relation_read_keeps_the_others_and_says_so(store, monkeypatch):  # noqa: F811
    _seed(store, [("n1", A, "concept"), ("n2", A, "concept"), ("x", A, "concept")], [("n1", "about", "x", A), ("n2", "about", "x", A)])
    real = type(store).find_neighbors

    def broken(self, **kw):
        if kw["node_id"] == "n1":
            raise RuntimeError("secret-mark")
        return real(self, **kw)

    monkeypatch.setattr(HybridQuery, "_graph_expand", lambda *_a, **_k: [])
    monkeypatch.setattr(type(store), "find_neighbors", broken)
    outcome = _ask(store, [_hit("n1", 0.9), _hit("n2", 0.8)])
    found = _relations(outcome)
    assert found["n1"] is None and [r["to_id"] for r in found["n2"]] == ["x"]
    assert outcome.warnings == [leg_failure.relations_failed(1, 2)] and "secret-mark" not in outcome.warnings[0]


def test_every_relation_to_one_neighbour_counts(store):  # noqa: F811
    """``find_neighbors``는 상대마다 엣지 하나만 준다. 다른 관계가 말없이 빠지면 답이 틀린다."""
    _seed(store, [("hub", A, "concept"), ("a", A, "concept"), ("b", A, "concept"), ("hid", B, "concept")],
          [("a", "affects", "hub", A), ("a", "raises", "hub", A), ("hub", "about", "a", A), ("hub", "about", "b", A),
           ("a", "about", "b", A), ("hub", "about", "hub", A), ("a", "lowers", "hub", B), ("hid", "raises", "hub", A)])
    _name(store, "a", "온도")

    def ask():
        [hub] = [r.to_dict() for r in _ask(store, [_hit("hub", 0.9)], limit=1).results]
        return [(r["from_id"], r["relation"], r["to_id"], r["name"]) for r in hub["relations"]], hub.get("more_relations")

    found, more = ask()
    assert sorted(found) == [("a", "affects", "hub", "온도"), ("a", "raises", "hub", "온도"), ("hub", "about", "a", "온도"),
                             ("hub", "about", "b", None)] and more is None
    assert {name for *_key, name in found[:2]} == {"온도", None}  # 상대마다 하나씩 먼저다.
    _seed(store, [], [("a", r, "hub", A) for r in ("r1", "r2")])
    found, more = ask()
    assert len(set(found)) == 5 and more is True


def test_another_relation_to_one_of_five_neighbours_is_told(store):  # noqa: F811
    _star(store, 5)
    _seed(store, [], [("p0", "raises", "hub", A)])
    [hub] = [r.to_dict() for r in _ask(store, [_hit("hub", 0.9)], limit=1).results]
    assert {end for r in hub["relations"] for end in (r["from_id"], r["to_id"])} == {"hub", *(f"p{n}" for n in range(5))}
    assert len(hub["relations"]) == 5 and hub["more_relations"] is True


def test_the_name_of_a_related_node_does_not_change_the_article_warning(store, monkeypatch):  # noqa: F811
    """상대의 글은 답에 없다. 이름에 법령이나 번호가 있어도 결과가 그 조문을 담은 것은 아니다(#664, #1302)."""
    monkeypatch.setattr(HybridQuery, "_graph_expand", lambda *_a, **_k: [])  # 상대가 결과가 되지 않는다.

    def warnings(neighbour):
        _name(store, "law", neighbour)
        hits = [_hit("hub", 0.9, "산림보호법 제9조"), _hit("n2", 0.8, "온실관리법"), _hit("n3", 0.7, "신고")]
        hybrid = HybridQuery(MagicMock(available=True), store, reference_warning=True)
        hybrid._vector_search = lambda *_a, **_k: [QueryResult(**hit) for hit in hits]
        outcome = hybrid.query("온실관리법 제9조의 신고", pack_ids=[A], use_bm25=False, limit=3)
        assert any(r.relations for r in outcome.results)
        return outcome.warnings

    _seed(store, [(i, A, "concept") for i in ("hub", "n2", "n3", "law")], [("hub", "about", "law", A)])
    first = warnings("이름")
    assert [line for line in first if "온실관리법 제9조" in line]
    assert warnings("온실관리법") == warnings("온실관리법 제9조") == first


def test_a_long_name_is_cut_and_the_ids_are_not():
    long = "가" * (QUERY_FIELD_CHAR_LIMIT + 1)
    relations = [{"relation": "about", "from_id": long, "to_id": "n2", "name": "짧다"},
                 {"relation": "about", "from_id": "n1", "to_id": long, "name": long}]
    item = QueryResult(source="vector", node_id="n1", score=1.0, text="글", relations=relations, more_relations=True).to_cap_item()
    capped = cap_query_item(item)
    assert capped["relations"] == [relations[0], {**relations[1], "name": long[:-1]}] and capped["more_relations"] is True
    assert capped["truncation"]["fields"] == [{"path": ["relations", 1, "name"], "original_chars": len(long)}]
    assert item["relations"][1]["name"] == long  # 넣은 값은 바뀌지 않는다.
