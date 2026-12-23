"""Existing reads leave version revision rows out (#841, #809 R2, Q-T15).

The data is written with the real version write function (#839) into a real
single SQLite file. It holds a past, a current and a future version of one
article, a content edge from each revision to a logical target, an event
target, ordinary nodes, an ordinary edge, and an ordinary edge that points at
a revision (#808 contract 9.3 allows that write).

#809 10.1: no listing, neighbour expansion, relation lookup or count may
return a revision node (``vrev:``) or an edge with a revision at either end.
Logical targets and event targets (``evt:``) still appear.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack.diagnostics import graph_edges_axis, graph_nodes_axis
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions.schema import CONTENT_PREFIX
from tests._version_env import OTHER, PACK, VersionEnv, batch, event_item, law_item

ARTICLE = "law:L:art3"
TARGET = "law:L"


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    yield e
    assert e.violations() == {}
    e.close()


def _seed_edge(env, from_id, relation, to_id, *, pack=PACK, from_type="Document", to_type="Document"):
    """One ordinary edge through the existing graph write path."""
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({pack: env.shared.pack_incarnation(pack)})
        env.shared._uow.requested_pack = pack
        env.graph.upsert_edge(from_type, from_id, relation, to_type, to_id, {"pack_id": pack})


def _is_rev(value) -> bool:
    return isinstance(value, str) and value.startswith(CONTENT_PREFIX)


@pytest.fixture
def world(env):
    """Seed the world and return the ids the tests check."""
    env.seed_node("plain-a", props={"source_package_title": "aaa general title"})
    env.seed_node("plain-b")
    env.record(batch(law_item(TARGET, version_key="base")))
    past = env.record(batch(law_item(
        ARTICLE, "v2020", body="past text", valid_from="2020-01-01", valid_to="2024-01-01",
        edges=[{"relation": "cites", "to_id": TARGET}],
    )))["items"][0]
    current = env.record(batch(law_item(
        ARTICLE, "v2024", body="current text", valid_from="2024-01-01", valid_to="2030-01-01",
        edges=[{"relation": "cites", "to_id": TARGET}],
    )))["items"][0]
    future = env.record(batch(law_item(
        ARTICLE, "v2030", body="future text", valid_from="2030-01-01",
        edges=[{"relation": "cites", "to_id": TARGET}],
    )))["items"][0]
    env.record(batch(event_item("e1")))
    revisions = {past["content_id"], current["content_id"], future["content_id"]}
    # Ordinary edges: one between ordinary nodes, one from an ordinary node
    # into a revision (#808 9.3). "raises" sorts after "cites", so a LIMIT 1
    # read without the condition would return the revision edge first.
    _seed_edge(env, "plain-a", "raises", "plain-b")
    _seed_edge(env, "plain-a", "cites", current["content_id"])
    assert len(revisions) == 3 and all(_is_rev(r) for r in revisions)
    return {"revisions": revisions, "current": current["content_id"]}


def _ctx(env):
    from unittest.mock import MagicMock

    return {"graph": env.graph, "vector": env.vec, "docs": env.docs, "sql": env.sql,
            "hybrid": MagicMock(), "billing": MagicMock(),
            "impact": ImpactEngine(env.graph)}


def _call(env, tool, **kw):
    from opencrab.mcp.tools import graph as graph_tools
    from opencrab.mcp.tools import query as query_tools

    fn = getattr(graph_tools, tool, None) or getattr(query_tools, tool)
    with principal_scope(env.principal), patch("opencrab.mcp.tools._get_context", return_value=_ctx(env)):
        return fn(**kw)


def _all_pack_node_ids(env, pack=PACK) -> set[str]:
    rows = env.conn.execute(
        "SELECT node_id FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ?", (pack,)
    ).fetchall()
    return {r[0] for r in rows}


def _edge_rows(env, pack=PACK) -> list[tuple[str, str, str]]:
    return [tuple(r) for r in env.conn.execute(
        "SELECT from_id, relation, to_id FROM graph_edges WHERE json_extract(properties, '$.pack_id') = ?",
        (pack,),
    ).fetchall()]


def test_seeded_store_holds_revision_rows(env, world):
    """Control: the rows the later tests expect to be hidden are really there."""
    ids = _all_pack_node_ids(env)
    assert world["revisions"] <= ids
    edges = _edge_rows(env)
    assert any(_is_rev(f) for f, _r, _t in edges)
    assert ("plain-a", "cites", world["current"]) in edges


def test_list_nodes_leaves_revisions_out_of_rows_and_total(env, world):
    expected = {nid for nid in _all_pack_node_ids(env) if not _is_rev(nid)}
    out = _call(env, "ontology_list_nodes", pack_id=PACK, limit=1000)
    got = {n["node_id"] for n in out["nodes"]}
    assert got == expected
    assert out["total"] == len(expected)
    assert {ARTICLE, TARGET, "plain-a", "plain-b"} <= got
    assert any(nid.startswith("evt:") for nid in got)
    # Without pack_id the scope is every readable pack: same rule.
    everything = _call(env, "ontology_list_nodes", limit=1000)
    assert not any(_is_rev(n["node_id"]) for n in everything["nodes"])
    assert everything["total"] == len(everything["nodes"])


def test_list_nodes_limit_is_not_spent_on_revisions(env, world):
    expected = {nid for nid in _all_pack_node_ids(env) if not _is_rev(nid)}
    out = _call(env, "ontology_list_nodes", pack_id=PACK, limit=len(expected))
    assert {n["node_id"] for n in out["nodes"]} == expected


def test_list_nodes_space_filter_and_both_count_paths_agree(env, world, monkeypatch):
    expected = {nid for nid in _all_pack_node_ids(env) if not _is_rev(nid)}
    in_space = {
        r[0] for r in env.conn.execute(
            "SELECT node_id FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ? AND space_id = ?",
            (PACK, "resource"),
        ) if not _is_rev(r[0])
    }
    assert env.graph._pack_index_reads_exact() is True
    index_total = env.graph.count_exported_nodes_scoped([PACK])
    index_space = env.graph.count_exported_nodes_scoped([PACK], space="resource")
    assert (index_total, index_space) == (len(expected), len(in_space))
    spaced = _call(env, "ontology_list_nodes", pack_id=PACK, space="resource", limit=1000)
    assert {n["node_id"] for n in spaced["nodes"]} == in_space and spaced["total"] == len(in_space)
    monkeypatch.setattr(type(env.graph), "_pack_index_reads_exact", lambda self: False)
    assert env.graph.count_exported_nodes_scoped([PACK]) == index_total
    assert env.graph.count_exported_nodes_scoped([PACK], space="resource") == index_space


def test_count_with_include_revisions_counts_every_row(env, world, monkeypatch):
    every = _all_pack_node_ids(env)
    assert env.graph.count_exported_nodes_scoped([PACK], include_revisions=True) == len(every)
    monkeypatch.setattr(type(env.graph), "_pack_index_reads_exact", lambda self: False)
    assert env.graph.count_exported_nodes_scoped([PACK], include_revisions=True) == len(every)


def test_residue_diagnosis_axes_still_count_every_row(env, world):
    """#407 axes are exact row counts of the pack, revisions included."""
    nodes = graph_nodes_axis(env.graph, PACK)
    edges = graph_edges_axis(env.graph, PACK)
    assert nodes == {"state": "known", "count": len(_all_pack_node_ids(env))}
    assert edges == {"state": "known", "count": len(_edge_rows(env))}
    listed = env.graph.count_exported_edges_scoped([PACK])
    assert listed == len([e for e in _edge_rows(env) if not (_is_rev(e[0]) or _is_rev(e[2]))])
    assert edges["count"] > listed


def test_list_edges_leaves_revision_edges_out(env, world):
    out = _call(env, "ontology_list_edges", pack_id=PACK, limit=1000)
    pairs = set()
    for e in out["edges"]:
        src = e["source_props"].get("node_id") or e["source_props"].get("id")
        dst = e["target_props"].get("node_id") or e["target_props"].get("id")
        pairs.add((src, e["relation"], dst))
    expected = {e for e in _edge_rows(env) if not (_is_rev(e[0]) or _is_rev(e[2]))}
    assert pairs == expected
    assert ("plain-a", "raises", "plain-b") in pairs
    assert out["total"] == len(expected)
    assert env.graph.count_exported_edges_scoped([PACK]) == len(expected)


@pytest.mark.parametrize("scoped", [True, False])
def test_neighbours_never_reach_or_start_at_revisions(env, world, scoped):
    kw = {"pack_ids": [PACK]} if scoped else {}
    around_target = env.graph.find_neighbors(TARGET, direction="both", depth=2, limit=100, **kw)
    assert not any(_is_rev(r["properties"].get("node_id") or r["properties"].get("id")) for r in around_target)
    assert not any(_is_rev(r["from_id"]) or _is_rev(r["to_id"]) for r in around_target)
    # LIMIT 1 from plain-a: the revision edge must not take the only slot.
    one = env.graph.find_neighbors("plain-a", direction="out", depth=1, limit=1, **kw)
    assert [r["to_id"] for r in one] == ["plain-b"]
    for rev in world["revisions"]:
        assert env.graph.find_neighbors(rev, direction="both", depth=2, limit=100, **kw) == []


def test_relation_lookups_and_lever_simulation_skip_revisions(env, world):
    rels = ["cites", "raises"]
    scoped = env.graph.find_by_relations_scoped("plain-a", rels, [PACK], "both", 1)
    assert [r["properties"].get("node_id") or r["properties"].get("id") for r in scoped] == ["plain-b"]
    unscoped = env.graph.find_by_relations("plain-a", rels, "both", 1)
    assert [r["properties"].get("node_id") or r["properties"].get("id") for r in unscoped] == ["plain-b"]
    for rev in world["revisions"]:
        assert env.graph.find_by_relations_scoped(rev, rels, [PACK], "both", 20) == []
        assert env.graph.find_by_relations(rev, rels, "both", 20) == []
    # Control: three revisions cite the target, so an "in" lookup without the
    # condition returns them.
    assert sum(1 for f, r, t in _edge_rows(env) if t == TARGET and r == "cites" and _is_rev(f)) == 3
    target_in = env.graph.find_by_relations_scoped(TARGET, rels, [PACK], "in", 20)
    assert target_in == []
    assert env.graph.find_by_relations(TARGET, rels, "in", 20) == []
    env.seed_node("plain-lever", space="lever", node_type="Lever")
    _seed_edge(env, "plain-lever", "raises", "plain-b", from_type="Lever")
    _seed_edge(env, "plain-lever", "raises", world["current"], from_type="Lever")
    sim = _call(env, "ontology_lever_simulate", lever_id="plain-lever", direction="raises", magnitude=0.5)
    assert [o["node_id"] for o in sim["predicted_outcome_changes"]] == ["plain-b"]


def test_find_path_does_not_pass_through_revisions(env, world):
    assert env.graph.find_path("plain-a", "plain-b")
    assert env.graph.find_path("plain-a", TARGET) == []
    assert env.graph.find_path("plain-a", world["current"]) == []
    assert env.graph.find_path(world["current"], TARGET) == []


def test_scoped_export_used_by_pack_export_leaves_revisions_out(env, world):
    nodes = env.graph.export_nodes_scoped([PACK], 1000)
    assert not any(_is_rev(n["props"].get("node_id") or n["props"].get("id")) for n in nodes)
    edges = env.graph.export_edges_scoped([PACK], 1000)
    for e in edges:
        for side in ("source_props", "target_props"):
            assert not _is_rev(e[side].get("node_id") or e[side].get("id"))


@pytest.mark.parametrize("index_only", [True, False])
def test_pack_list_counts_every_row_but_title_skips_revisions(env, monkeypatch, index_only):
    """content_pack_list: node_count is the pack size; the source title
    fallback never comes from a revision's properties (design verdict 1)."""
    item = law_item(ARTICLE, "v1", body="text")
    item["content"]["properties"]["source_package_title"] = "zzz revision title"
    env.record(batch(item, pack=OTHER))
    env.seed_node("plain-o", pack=OTHER, props={"source_package_title": "aaa general title"})
    if not index_only:
        monkeypatch.setattr(type(env.graph), "_pack_index_reads_exact", lambda self: False)
    rows = {r["pack_id"]: r for r in env.graph.list_packs(0)}
    assert rows[OTHER]["sample_title"] == "aaa general title"
    assert rows[OTHER]["node_count"] == len(_all_pack_node_ids(env, OTHER))


def test_store_without_version_rows_lists_the_same(env):
    """Control: no version data, the reads give every row as before."""
    env.seed_node("only-a")
    env.seed_node("only-b")
    _seed_edge(env, "only-a", "raises", "only-b")
    ids = _all_pack_node_ids(env)
    out = _call(env, "ontology_list_nodes", pack_id=PACK, limit=1000)
    assert {n["node_id"] for n in out["nodes"]} == ids and out["total"] == len(ids)
    assert env.graph.count_exported_nodes_scoped([PACK]) == env.graph.count_exported_nodes_scoped(
        [PACK], include_revisions=True
    )
    edges = _call(env, "ontology_list_edges", pack_id=PACK, limit=1000)
    assert edges["total"] == len(_edge_rows(env))
