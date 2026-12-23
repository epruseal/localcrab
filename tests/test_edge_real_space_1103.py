"""엣지 쓰기는 선언한 공간이 끝점 노드의 실제 공간과 다르면 저장하지 않는다 (#1103)."""

from __future__ import annotations

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.pack.write_gate import EdgeSpaceMismatchError, edge_space_mismatch
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import PACK
from tests.test_grammar_meanings_1089 import _observed, _stored, with_stores
from tests.test_issue644_rest_request_input import api, data_dir, rest  # noqa: F401 -- fixtures
from tests.test_issue661_rejected_ingest_rows import _all_rows, _changed
from tests.test_query_text_1068 import _call, env  # noqa: F401 -- env is a fixture

# (선언한 시작 공간, 시작 id, 관계, 선언한 끝 공간, 끝 id)
SWAPPED = ("evidence", "org-1", "mentions", "subject", "ev-1")
WRONG_TO = ("evidence", "ev-1", "mentions", "concept", "org-1")
RIGHT = ("evidence", "ev-1", "mentions", "subject", "org-1")
# 요청마다 응답에 있어야 하는 실제 공간
REFUSED = {
    SWAPPED: ["node 'org-1' is in space 'subject'", "node 'ev-1' is in space 'evidence'", "look swapped"],
    ("claim", "ev-1", "supports", "outcome", "doc-1"): ["'ev-1' is in space 'evidence'", "'doc-1' is in space 'resource'"],
    ("claim", "ev-1", "supports", "outcome", "out-1"): ["'ev-1' is in space 'evidence'"],
    WRONG_TO: ["'org-1' is in space 'subject'"],
}


def _body(edge):
    return dict(zip(("from_space", "from_id", "relation", "to_space", "to_id"), edge, strict=True))


def _world(env):  # noqa: F811
    from tests.test_query_text_1068 import _node

    _observed(env)
    _node(env, "out-1", {"name": "기한 안에 낸 비율"}, "outcome", "KPI")


def _rows(env):  # noqa: F811
    """엣지를 적는 세 자리의 행 수. 거부된 쓰기는 어느 것도 바꾸지 않는다. 팩 앵커의 복구는 노드의 감사 행을 남긴다."""
    return [env.conn.execute(f"SELECT count(*) FROM {source}").fetchone()[0]
            for source in ("graph_edges", "ontology_edges", "audit_log WHERE event_type = 'edge_upsert'")]


def _set_node(env, node_id, **columns):  # noqa: F811
    with shared_write_unit(env.sql) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE graph_nodes SET {column} = ?, properties = json_remove(properties, '$.space') "
                         "WHERE node_id = ?", (value, node_id))


@with_stores
@pytest.mark.parametrize("edge", REFUSED)
def test_every_entry_refuses_a_space_that_the_node_does_not_have(env, edge):  # noqa: F811
    _world(env)
    before = _rows(env)

    answer = _call(env, "ontology_add_edge", who=env.principal, **_body(edge), pack_id=PACK)
    assert answer["valid"] is False
    for text in REFUSED[edge]:
        assert text in answer["error"]
    assert ("swapped" in answer["error"]) is (edge == SWAPPED)

    answer = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[_body(edge)])
    assert (answer["status"], answer["added_edges"]) == ("partial", 0)
    assert (answer["retryable"], answer["reject_codes"]) == (False, ["grammar_rejected"])
    assert _rows(env) == before
    assert all(text in answer["edge_errors"][0] for text in REFUSED[edge])

    package = {"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [], "edges": [_body(edge)]}
    answer = _call(env, "harness_promotion_apply", who=env.principal, package=package, pack_id=PACK)
    assert all(text in json.dumps(answer, ensure_ascii=False) for text in REFUSED[edge]), answer

    assert (_stored(env), _rows(env)) == (set(), before)


def test_the_rest_write_refuses_it_too(api, data_dir):  # noqa: F811
    for node_id, space, node_type in (("ev-1", "evidence", "Evidence"), ("org-1", "subject", "Org")):
        response = api.post("/api/nodes", {"space": space, "node_type": node_type, "node_id": node_id,
                                           "properties": {"title": node_id, "name": node_id}})
        assert response.status_code == 200, response.text
    before = _all_rows(data_dir)
    for edge in (SWAPPED, WRONG_TO):
        response = api.post("/api/edges", _body(edge))
        assert response.status_code == 422
        assert "'org-1' is in space 'subject'" in response.text
    assert _changed(before, _all_rows(data_dir)) == []
    assert api.post("/api/edges", _body(RIGHT)).status_code == 200


@with_stores
def test_the_other_edges_of_the_request_are_stored(env):  # noqa: F811
    _observed(env)
    answer = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[_body(SWAPPED), _body(RIGHT)])
    assert (answer["status"], answer["added_edges"], len(answer["edge_errors"])) == ("partial", 1, 1)
    assert _stored(env) == {("ev-1", "mentions", "org-1")}


@with_stores
def test_a_request_with_the_right_spaces_is_stored_as_before(env):  # noqa: F811
    _observed(env)
    answer = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[_body(RIGHT)])
    assert (answer["status"], _stored(env)) == ("ok", {("ev-1", "mentions", "org-1")}), answer


@with_stores
@pytest.mark.parametrize("columns,accepted", [
    ({"space_id": None}, True),                             # 유형의 공간이 subject다
    ({"space_id": None, "node_type": "PackType"}, True),    # 공간을 알 수 없다
    ({"node_type": "PackType"}, True),                      # 저장된 공간이 subject다
    ({"space_id": "concept"}, False),                       # 저장된 공간이 유형보다 먼저다
    ({"space_id": "concept", "node_type": "PackType"}, False),
    ({"space_id": None, "node_type": "Entity"}, False),     # 유형의 공간이 concept이다
])
def test_the_real_space_is_the_stored_space_and_then_the_space_of_the_type(env, columns, accepted):  # noqa: F811
    _observed(env)
    _set_node(env, "org-1", **columns)
    with principal_scope(env.principal):
        if accepted:
            env.builder.add_edge(*RIGHT, pack_id=PACK)
        else:
            with pytest.raises(EdgeSpaceMismatchError, match="'org-1' is in space 'concept', not 'subject'"):
                env.builder.add_edge(*RIGHT, pack_id=PACK)
    assert bool(_stored(env)) is accepted


@with_stores
def test_a_stored_space_outside_the_grammar_is_not_quoted(env):  # noqa: F811
    _observed(env)
    _set_node(env, "org-1", space_id="zz-stored-value")
    answer = _call(env, "ontology_add_edge", who=env.principal, **_body(RIGHT), pack_id=PACK)
    assert "'org-1' is in a space that is not in the grammar, not 'subject'" in answer["error"]
    assert "zz-stored-value" not in json.dumps(answer)


@with_stores
@pytest.mark.parametrize("edge", [SWAPPED, ("evidence", "ev-1", "mentions", "concept", "org-1")])
def test_the_space_of_a_node_in_another_pack_is_not_told(env, edge):  # noqa: F811
    _observed(env)
    with shared_write_unit(env.sql) as conn:
        conn.execute("UPDATE graph_nodes SET properties = json_set(properties, '$.pack_id', 'other-pack') "
                     "WHERE node_id = 'org-1'")
    answer = _call(env, "ontology_add_edge", who=env.principal, **_body(edge), pack_id=PACK)
    assert "attributed to a different pack" in answer["error"]
    assert "space" not in answer["error"] and "other-pack" not in answer["error"]
    ingested = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[_body(edge)])
    assert ingested["edge_errors"] == [f"{edge[1]}→{edge[4]}: {answer['error']}"]


@with_stores
def test_a_missing_endpoint_answers_as_before(env):  # noqa: F811
    _observed(env)
    edge = ("claim", "ev-1", "supports", "outcome", "nowhere")
    answer = _call(env, "ontology_add_edge", who=env.principal, **_body(edge), pack_id=PACK)
    assert answer["missing_nodes"] == ["outcome/nowhere"]


@with_stores
def test_the_check_reads_each_endpoint_once(env):  # noqa: F811
    _observed(env)
    read, reads = env.graph.get_node, []
    env.monkeypatch.setattr(env.graph, "get_node", lambda *key: reads.append(key) or read(*key))
    with principal_scope(env.principal):
        env.builder.add_edge(*RIGHT, pack_id=PACK)
    assert sorted(reads) == [("Org", "org-1"), ("TextUnit", "ev-1")]


@with_stores
def test_the_batch_check_of_the_loader_asks_for_the_same_space(env):  # noqa: F811
    """묶음 확인이 참이면 적재기는 `add_edge`를 부르지 않는다. 그래서 같은 것을 확인해야 한다."""
    _observed(env)

    def same_edge():
        incarnation = env.shared.pack_incarnation(PACK)
        return env.builder.unchanged_edges([(*RIGHT, {})], pack_id=PACK, _expected_pack_incarnation=incarnation)

    with principal_scope(env.principal):
        env.builder.add_edge(*RIGHT, pack_id=PACK, origin="server")
        assert same_edge() == [True]
        for columns, same in (({"space_id": None}, True), ({"space_id": "concept"}, False)):
            _set_node(env, "org-1", **columns)
            assert same_edge() == [same]


def test_swapped_ids_are_only_named_when_both_spaces_are_exchanged():
    same = edge_space_mismatch(("claim", "claim"), ("a", "b"), ("concept", "claim"))
    half = edge_space_mismatch(("evidence", "subject"), ("a", "b"), ("subject", "concept"))
    both = edge_space_mismatch(("evidence", "subject"), ("a", "b"), ("subject", "evidence"))
    assert ["swapped" in str(e) for e in (same, half, both)] == [False, False, True]
    assert edge_space_mismatch(("evidence", "subject"), ("a", "b"), (None, "subject")) is None
