"""엣지와 양 끝 노드는 한 팩에 있다 (#696, #353)."""

from __future__ import annotations

import contextlib
import json

import pytest

from opencrab.auth import principal_scope
from opencrab.stores.sql_store import shared_write_unit
from tests._pack_dates_env import old_edge
from tests._version_env import PACK
from tests.test_atomic_pack_delete import _single_env, _state, populated  # noqa: F401 -- fixtures
from tests.test_grammar_meanings_1089 import _observed, with_stores
from tests.test_load_edge_endpoints import _edge, _round
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_query_text_1068 import _call, env  # noqa: F401 -- fixture
from tests.test_single_incremental_load import OTHER, _node
from tests.test_single_incremental_load import PACK as LOADED

RULE = ("an edge and both of its nodes must be in one pack. Use a node of this pack, or write the edge in the pack "
        "that has both nodes")


# ───────────────────── 단일 파일 저장소의 둘째 검사. p의 노드는 n, q의 노드는 q1과 q2다 ─────────────────────


def _write(populated, source, target, *, swallow=False):  # noqa: F811
    """p의 쓰기 단위에서 노드 하나를 고치고 엣지를 하나 쓴다."""
    shared, graph = populated[1:3]
    with shared.unit_of_work():
        shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
        graph.upsert_node("Thing", "new", {"pack_id": "p"}, "concept")
        try:
            return graph.upsert_edge("Thing", source, "rel", "Thing", target, {"pack_id": "p"})
        except RuntimeError:
            if not swallow:
                raise


@pytest.mark.parametrize("ends", [("n", "q1"), ("q1", "n"), ("q1", "q2")])
def test_the_store_refuses_an_edge_to_a_node_of_another_pack(populated, ends):  # noqa: F811
    before = _state(populated[1])
    with pytest.raises(RuntimeError, match="endpoint owner is not validated"):
        _write(populated, *ends)
    assert _state(populated[1]) == before


def test_a_caller_that_swallows_the_refusal_commits_nothing(populated):  # noqa: F811
    before = _state(populated[1])
    with pytest.raises(RuntimeError):
        _write(populated, "n", "q1", swallow=True)
    assert _state(populated[1]) == before


def test_an_old_file_without_the_delete_tables_has_the_check(populated):  # noqa: F811
    """이 표가 없는 단일 파일은 팩의 세대를 확인하지 않는다. 끝 노드의 소유는 본다."""
    shared, graph = populated[1:3]
    conn = shared.connection()
    conn.execute("DROP TABLE pack_delete_active")
    conn.execute("DROP TABLE pack_delete_operations")
    conn.commit()
    for target, refused in (("q1", True), ("n", False)):
        with pytest.raises(RuntimeError, match="endpoint owner") if refused else contextlib.nullcontext():
            with shared.unit_of_work():
                graph.upsert_node("Thing", f"new-{target}", {"pack_id": "p"}, "concept")
                graph.upsert_edge("Thing", "n", "rel", "Thing", target, {"pack_id": "p"})
        assert (graph.get_node("Thing", f"new-{target}") is None) is refused
    assert [tuple(row) for row in conn.execute("SELECT from_id, to_id FROM graph_edges")] == [("n", "n")]


@pytest.mark.parametrize("target, stored", [("new", True), ("q1", True), ("nowhere", False)])
def test_the_store_accepts_its_own_and_unowned_nodes(populated, target, stored):  # noqa: F811
    conn = populated[1].connection()
    conn.execute("UPDATE graph_nodes SET properties = '{}' WHERE node_id = 'q1'")
    conn.commit()
    assert bool(_write(populated, "n", target)) is stored
    assert conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0] == stored


def test_an_endpoint_that_cannot_be_read_is_refused(populated):  # noqa: F811
    conn = populated[1].connection()
    conn.execute("UPDATE graph_nodes SET properties = '[]' WHERE node_id = 'q1'")
    conn.commit()
    with pytest.raises(RuntimeError, match="cannot be decoded"):
        _write(populated, "n", "q1")
    assert conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0] == 0


# ───────────────────── 거부 문장 ─────────────────────


def _give_away(env, table, where):  # noqa: F811
    with shared_write_unit(env.sql) as conn:
        assert conn.execute(f"UPDATE {table} SET properties = json_set(properties, '$.pack_id', 'secret-pack') "
                            f"WHERE {where}").rowcount == 1


@with_stores
def test_the_refusal_names_the_node_and_the_way_out(env):  # noqa: F811
    _observed(env)
    edge = {"from_space": "evidence", "from_id": "ev-1", "relation": "mentions", "to_space": "subject", "to_id": "org-1"}
    _give_away(env, "graph_nodes", "node_id = 'org-1'")
    answer = _call(env, "ontology_add_edge", who=env.principal, **edge, pack_id=PACK)["error"]
    assert answer.startswith("org-1: this node is already attributed to a different pack") and answer.endswith(RULE)
    ingested = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[edge])
    assert ingested["edge_errors"] == [f"ev-1→org-1: {answer}"]
    assert ingested["retryable"] is False and ingested["reject_codes"] == ["foreign_pack_identity"]
    assert "secret-pack" not in json.dumps([answer, ingested])


@with_stores
def test_the_refusal_of_an_edge_that_another_pack_owns(env):  # noqa: F811
    _observed(env)
    edge = {"from_space": "evidence", "from_id": "ev-1", "relation": "mentions", "to_space": "subject", "to_id": "org-1"}
    assert "error" not in _call(env, "ontology_add_edge", who=env.principal, **edge, pack_id=PACK)
    _give_away(env, "graph_edges", "from_id = 'ev-1' AND to_id = 'org-1'")
    said = "edge identity is already attributed to a different pack; only that pack can write this edge again"
    assert _call(env, "ontology_add_edge", who=env.principal, **edge, pack_id=PACK)["error"] == f"ev-1: {said}"
    ingested = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[edge])
    assert ingested["edge_errors"] == [f"ev-1->org-1: {said}"]


# ───────────────────── 이미 있는 팩 사이의 엣지 ─────────────────────


def test_a_reload_keeps_an_old_edge_between_packs(load):  # noqa: F811
    """적재기는 그 행을 건너뛰고 센다. 저장된 엣지는 지우지 않는다."""
    if getattr(load.env, "shared", None) is None:
        pytest.skip("둘째 검사는 단일 파일에만 있다")
    nodes, own, old = [_node("a1"), _node("a2")], _edge("e1", "a1", "a2"), _edge("e2", "a1", "o1")
    _round(load, nodes, [own])
    with shared_write_unit(load.env.sql) as conn:
        old_edge(conn, ("Document", "a1"), "cites", ("Document", "o1"), {"pack_id": LOADED})
    for _ in range(2):
        counts, edges = _round(load, nodes, [own, old])
        assert tuple(counts) == (1, 1, 0) and set(edges) == {("a1", "cites", "a2"), ("a1", "cites", "o1")}
    with principal_scope(load.env.principal):
        assert load.env.graph.get_node("Document", "o1")["pack_id"] == OTHER
