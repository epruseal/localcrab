"""손상 JSON 엣지 행이 이미 있는 DB에서 엣지 팩 색인 생성이 실패한 뒤의 동작 (#822).

색인이 있으면 SQLite가 손상 행을 거부한다. 그래서 시험은 색인을 지운 DB에 손상 행을 넣고, 색인 생성에 실패하는
쓰기를 하나 한 다음 고치기, 삭제, 팩 삭제, 팩 이동을 본다.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from opencrab.auth import principal_scope
from opencrab.common.graph_identity import GraphPropertyCorruptionError, canonical_edge_digest
from opencrab.pack import load as pack_load
from opencrab.pack.move import MoveConflictError
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_graph_store import LocalGraphStore
from tests.test_atomic_pack_delete import (
    _single_env,  # noqa: F401
    populated,  # noqa: F401
)
from tests.test_atomic_pack_delete import _state as _delete_state
from tests.test_issue822_edge_pack_index_build import (
    CREATE,
    DROP,
    _has_index,
    _raw_edge,
    _seed,
    pair,  # noqa: F401
)
from tests.test_pack_move import _apply as _move_apply
from tests.test_pack_move import _plan as _move_plan
from tests.test_pack_move import env as move_env  # noqa: F401

# ``attempt``가 거짓이면 색인 생성을 시도하지 않는다. 이 변경 전의 동작이며, 결과가 같아야 한다.
both_attempts = pytest.mark.parametrize("attempt", [True, False])
_BROKEN = '{"pack_id": "p"'


def _corrupt_after_a_failed_build(graph, write, sql: str, params, attempt: bool) -> None:
    """색인 없는 DB에 손상 행을 만들고, 색인 생성에 실패하는 쓰기를 하나 한다. 그 쓰기는 저장된다."""
    conn = graph._conn
    conn.execute(DROP)
    assert conn.execute(sql, params).rowcount == 1
    conn.commit()
    graph._edge_pack_index_failed = not attempt
    write()
    assert graph._edge_pack_index_failed and not _has_index(conn)
    assert graph.get_node("Document", "after-failed-build") is not None


@pytest.mark.parametrize("repair", ["UPDATE graph_edges SET properties='{}' WHERE relation='corrupt'",
                                    "DELETE FROM graph_edges WHERE relation='corrupt'"])
def test_corrupt_row_costs_one_attempt_per_store_until_repaired(tmp_path, caplog, repair):
    """저장소 객체마다 한 번 시도하고 경고 하나를 남긴다. SQL로 고치거나 지우면 다음 객체가 만든다."""
    path = str(tmp_path / "graph.db")

    def write(round_: int) -> tuple[int, int, bool]:
        store = LocalGraphStore(path)
        seen: list[str] = []
        caplog.clear()
        try:
            store._conn.set_trace_callback(seen.append)
            for i in range(3):
                store.upsert_node("Document", f"r{round_}-{i}", {"pack_id": "z"})
            store._conn.set_trace_callback(None)
            assert store.get_node("Document", f"r{round_}-2") is not None
            attempts = seen.count(CREATE)
            warned = [r for r in caplog.records if r.name == "opencrab.stores.local_graph_store"]
            return attempts, len(warned), _has_index(store._conn)
        finally:
            store.close()

    seed = LocalGraphStore(path)
    _seed(seed._conn)
    _raw_edge(seed._conn, "p1", "p6", _BROKEN, relation="corrupt")
    seed._conn.commit()
    seed.close()
    with caplog.at_level(logging.WARNING, logger="opencrab.stores.local_graph_store"):
        assert write(0) == (1, 1, False)
        assert write(1) == (1, 1, False)
        conn = sqlite3.connect(path)
        found = conn.execute("SELECT from_id, relation, to_id FROM graph_edges WHERE NOT json_valid(properties)"
                             " AND relation='corrupt'").fetchall()
        assert found == [("p1", "corrupt", "p6")]
        assert conn.execute(repair).rowcount == 1
        conn.commit()
        conn.close()
        assert write(2) == (1, 0, True)
        assert write(3) == (0, 0, True)


@both_attempts
@pytest.mark.parametrize("op", ["upsert", "update", "delete", "delete_node"])
def test_store_still_refuses_to_touch_a_corrupt_row(pair, attempt, op):  # noqa: F811
    """저장소 메서드는 전부터 손상 행을 고치거나 지우지 않는다(#402). 실패한 생성 뒤에도 거부가 같고 행이 남는다."""
    graph, _docs = pair
    for node in ("a", "b", "c"):
        graph.upsert_node("Document", node, {"pack_id": "p"})
    assert graph.upsert_edge("Document", "a", "rel", "Document", "b", {"pack_id": "p"})
    assert graph.upsert_edge("Document", "b", "rel", "Document", "c", {"pack_id": "p"})
    _corrupt_after_a_failed_build(
        graph, lambda: graph.upsert_node("Document", "after-failed-build", {"pack_id": "p"}),
        "UPDATE graph_edges SET properties=? WHERE from_id='a'", (_BROKEN,), attempt)
    before = [tuple(row) for row in graph._conn.execute("SELECT * FROM graph_edges ORDER BY from_id")]
    digest = canonical_edge_digest("a", "rel", "b", "Document", "Document", {"pack_id": "p"})
    with pytest.raises(GraphPropertyCorruptionError):
        if op == "upsert":
            graph.upsert_edge("Document", "a", "rel", "Document", "b", {"pack_id": "p"})
        elif op == "update":
            graph.update_edge("Document", "a", "rel", "Document", "b", {"pack_id": "p", "x": 1},
                              expected_current_digest=digest, owner_pack_id="p")
        elif op == "delete":
            graph.delete_edge("a", "rel", "b", owner_pack_id="p")
        else:
            graph.delete_node("Document", "a")
    assert [tuple(row) for row in graph._conn.execute("SELECT * FROM graph_edges ORDER BY from_id")] == before
    # 정상 행은 그대로 지울 수 있다.
    assert graph.delete_edge("b", "rel", "c", owner_pack_id="p") is True


@both_attempts
@pytest.mark.parametrize("incident", [False, True])
def test_pack_delete_with_a_corrupt_row(populated, attempt, incident):  # noqa: F811
    """남의 팩의 손상 행은 삭제를 막지 않는다. 지울 노드에 붙은 손상 행은 전처럼 거부하고 아무것도 바꾸지 않는다."""
    _path, shared, graph, docs, vec, sql, principal = populated

    def write() -> None:
        with shared.unit_of_work():
            shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
            graph.upsert_node("Document", "after-failed-build", {"pack_id": "q"}, "concept")

    _corrupt_after_a_failed_build(
        graph, write, "INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) "
        "VALUES ('Thing',?,'corrupt','Thing','q2',?)", ("n" if incident else "q1", _BROKEN), attempt)
    with principal_scope(principal):
        if incident:
            before = _delete_state(shared)
            with pytest.raises(RuntimeError, match="delete reference properties are invalid"):
                pack_load.delete_pack("p", graph, docs, vec, sql=sql)
            assert _delete_state(shared) == before
            shared.connection().execute("DELETE FROM graph_edges WHERE relation='corrupt'")
            shared.connection().commit()
        assert pack_load.delete_pack("p", graph, docs, vec, sql=sql) == (1, 1, 1)
    left = shared.connection().execute("SELECT from_id FROM graph_edges").fetchall()
    assert [tuple(row) for row in left] == ([] if incident else [("q1",)])


@both_attempts
@pytest.mark.parametrize("incident", [False, True])
def test_pack_move_with_a_corrupt_row(move_env, attempt, incident):  # noqa: F811
    """옮기지 않는 손상 행은 이동을 막지 않는다. 옮길 노드 사이의 손상 행은 전처럼 계획에서 거부한다."""
    env = move_env

    def write() -> None:
        with env.shared.unit_of_work():
            env.shared.validate_pack_writes({"other": env.shared.pack_incarnation("other")})
            env.graph.upsert_node("Document", "after-failed-build", {"pack_id": "other"}, "resource")

    ends = ("a", "z") if incident else ("x", "y")
    _corrupt_after_a_failed_build(
        env.graph, write, "INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) "
        "VALUES ('Document',?,'corrupt','Document',?,?)", (*ends, _BROKEN), attempt)
    with env.shared.unit_of_work() as conn:
        nbm.drain(conn, env.docs._row_to_node, 100)
    if incident:
        with pytest.raises(MoveConflictError, match="invalid_json"):
            _move_plan(env)
        return
    assert _move_apply(env, _move_plan(env))["verified"]
    assert env.graph.get_node("Document", "a")["pack_id"] == "destination-long"
    row = env.conn.execute("SELECT properties FROM graph_edges WHERE relation='corrupt'").fetchone()
    assert row[0] == _BROKEN
