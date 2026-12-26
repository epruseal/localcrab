"""그래프 확장의 판본 도착(#842, #810 계약 HS1 H-T09, 6.5절).

개정본 앵커는 내용 엣지를 한 단계 확장한다. 고정 참조 도착은 수용 조건을 통과한 개정본만 결과다. 논리 대상 도착의
관할별 해석은 ``arrivals``로 결합 뒤 결과에 붙는다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import sqlite3

import pytest

from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import OTHER, PACK, batch, event_item, law_item
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch)
    yield e
    e.close()


def expected(env, version_id: str) -> dict:
    seq = env.scalar("SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                     (version_id,))
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": seq}


def plain_edge(env, from_id: str, to_id: str) -> None:
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.graph.upsert_edge("Document", from_id, "mentions", "Document", to_id, {"pack_id": PACK})


@pytest.fixture
def world(env):
    """앵커 X가 논리 대상(관할 둘)과 고정 참조 개정본 여럿을 가리킨다."""
    return build_world(env, plain_edge)


def build_world(env, edge) -> dict[str, str]:
    """``world`` 자료를 만든다. ``edge``는 일반 엣지 하나를 쓰는 저장소별 함수다(PostgreSQL 시험이 다시 쓴다)."""
    targets = [law_item("law:T:2", "k", jurisdiction="KR", valid_from="2025-01-01", body="target kr"),
               law_item("law:T:2", "u", jurisdiction="US", valid_from="2025-01-01", body="target us")]
    for t in targets:
        t["target"]["properties"]["summary"] = "omega logical target"
    env.record(batch(*targets))
    pins = env.record(batch(
        law_item("law:R:in", "i", valid_from="2025-01-01", body="pinned in"),
        law_item("law:R:before", "b", valid_from="2020-01-01", valid_to="2021-01-01", body="pinned before"),
        law_item("law:R:after", "a", valid_from="2031-01-01", body="pinned after"),
        law_item("law:R:fix", "f", valid_from="2025-01-01", body="pinned fix old"),
        law_item("law:R:gone", "g", valid_from="2025-01-01", body="pinned gone"),
    ))
    ids = {i["version_id"]: i for i in pins["items"]}
    by = {it["version_id"]: name for name, it in zip(["in", "before", "after", "fix_old", "gone"], pins["items"])}
    cid = {by[v]: i["content_id"] for v, i in ids.items()}
    vid = {by[v]: v for v in ids}
    fixed = env.record(batch(law_item("law:R:fix", "f", valid_from="2025-01-01", body="pinned fix new",
                                      expected=expected(env, vid["fix_old"]))))
    cid["fix_new"] = fixed["items"][0]["content_id"]
    env.record(batch(law_item("law:R:gone", "g", op="retract", expected=expected(env, vid["gone"]))))
    ev = env.record(batch(event_item("ev:pin", body="pinned event")))
    cid["event"] = ev["items"][0]["content_id"]
    edges = [{"relation": "cites", "to_id": "law:T:2"}] + [
        {"relation": "cites", "to_id": cid[k]} for k in ("in", "before", "after", "fix_old", "fix_new", "gone",
                                                         "event")]
    x = env.record(batch(law_item("law:X:1", "x", valid_from="2025-01-01", body="zz-near omega anchor",
                                  edges=edges)))
    cid["anchor"] = x["items"][0]["content_id"]
    env.seed_node("plain-a", props={"summary": "omega plain anchor"})
    edge(env, "plain-a", "law:T:2")
    return cid


def expand(env, anchors, **kw):
    table: dict = {}
    res = env.hybrid._graph_expand(anchors, 1, 20, pack_ids=[PACK], version=env.scope(**kw), arrivals=table)
    return res, table


def test_pinned_arrivals_pass_the_acceptance_condition(env, world):
    res, _ = expand(env, [world["anchor"]])
    got = {r.node_id for r in res}
    assert {world["in"], world["fix_new"], world["event"], "law:T:2"} <= got
    for gone in ("before", "after", "fix_old", "gone"):
        assert world[gone] not in got, gone
    pinned = {r.node_id: r.graph_context for r in res if r.node_id.startswith("vrev:")}
    assert all(ctx["pinned"] is True and ctx["depth"] == 1 for ctx in pinned.values())
    assert pinned[world["fix_new"]]["edge_endpoints"] == {"from_id": world["anchor"], "to_id": world["fix_new"]}


def test_pinned_never_effective_revision_is_not_a_result(env):
    """H-T09 시행 전 폐지: 고정 참조가 시행 전 폐지 개정본을 가리키면 그 도착은 결과가 아니다."""
    from tests._version_read_cases import never_item

    pins = env.record(batch(never_item("law:N:1", "n", decided="2024-06-01", body="pinned never"),
                            law_item("law:N:2", "m", valid_from="2025-01-01", body="pinned ok")))
    cid_never, cid_ok = (i["content_id"] for i in pins["items"])
    x = env.record(batch(law_item("law:X:8", "x", valid_from="2025-01-01", body="zz-near omega anchor",
                                  edges=[{"relation": "cites", "to_id": cid_never},
                                         {"relation": "cites", "to_id": cid_ok}])))
    res, _ = expand(env, [x["items"][0]["content_id"]])
    got = {r.node_id for r in res}
    assert cid_ok in got and cid_never not in got


def test_past_coordinates_change_the_pinned_arrivals(env, world):
    res, _ = expand(env, [world["anchor"]], valid_at="2020-06-01")
    got = {r.node_id for r in res}
    # 앵커 X는 2025년부터 유효하지만 확장은 앵커가 아니라 도착을 판정한다.
    assert world["before"] in got and world["in"] not in got


def test_old_revision_after_correction_is_not_a_result_even_in_period(env, world):
    """정정 뒤 옛 개정본은 ``in_period``가 ``definite``여도 결과가 아니다."""
    scope = env.scope()
    from opencrab.versions.read_tx import SqliteReader

    with env.shared.read_transaction() as conn:
        reader = SqliteReader(env.graph, conn)
        assert scope._accepts_node(reader, world["fix_old"]) is False
        assert scope._accepts_node(reader, world["fix_new"]) is True
    res, _ = expand(env, [world["anchor"]])
    assert world["fix_old"] not in {r.node_id for r in res}


def test_logical_target_with_two_jurisdictions_is_one_result_with_two_arrivals(env, world):
    res, table = expand(env, [world["anchor"]])
    assert [r.node_id for r in res].count("law:T:2") == 1
    rows = table["law:T:2"]
    assert sorted(r["arrival_jurisdiction"] for r in rows) == ["KR", "US"]
    assert all(r["from_content_id"] == world["anchor"] and r["status"] == "selected" for r in rows)


def test_mixed_anchors_give_the_same_arrivals_in_both_orders(env, world):
    a_res, a_table = expand(env, ["plain-a", world["anchor"]])
    b_res, b_table = expand(env, [world["anchor"], "plain-a"])
    assert a_table == b_table and len(a_table["law:T:2"]) == 2
    assert {r.node_id for r in a_res} == {r.node_id for r in b_res}


def test_plain_anchor_does_not_reach_revisions(env, world):
    for depth in (1, 2):
        res = env.hybrid._graph_expand(["plain-a", "law:T:2"], depth, 20, pack_ids=[PACK], version=env.scope(),
                                       arrivals={})
        assert not any(r.node_id.startswith("vrev:") for r in res), depth


def test_revision_anchor_expands_one_step_only(env, world):
    res = env.hybrid._graph_expand([world["anchor"]], 2, 20, pack_ids=[PACK], version=env.scope(), arrivals={})
    assert {r.graph_context["depth"] for r in res} == {1}
    assert "plain-a" not in {r.node_id for r in res}


def test_the_answer_has_the_arrivals_of_both_searches(env, world, monkeypatch):
    """#1249: 앞세운 팩의 검색만 닿은 앵커의 해석이 답에 있고, 두 검색이 다 준 해석은 한 번만 있다."""
    from opencrab.versions.search import VersionScope

    second = env.record(batch(law_item("law:X:2", "x2", valid_from="2025-01-01", body="zz-near omega anchor two",
                                       edges=[{"relation": "cites", "to_id": "law:T:2"}])))["items"][0]["content_id"]
    expand_all, searches = VersionScope.expand, []

    def fewer(self, anchors, *, packs, **kw):
        """팩이 여럿인 검색은 앵커의 몫이 모자라 둘째 앵커에 닿지 못한다."""
        searches.append("own" if len(packs) == 1 else "all")
        return expand_all(self, [a for a in anchors if len(packs) == 1 or a != second], packs=packs, **kw)

    def arrivals(**kw):
        searches.clear()
        found = {i["node_id"]: i for i in env.query("zz-near omega", limit=20, **kw)["results"]}
        return [(a["from_content_id"], a["arrival_jurisdiction"]) for a in found["law:T:2"]["arrivals"]]

    monkeypatch.setattr(VersionScope, "expand", fewer)
    first = [(world["anchor"], "KR"), (world["anchor"], "US")]
    assert arrivals(pack_ids=[PACK, OTHER]) == first and searches == ["all"]
    got = arrivals(pack_ids=None, auto_pack=True)
    assert searches == ["all", "own"] and got == [*first, (second, "KR"), (second, "US")]


def test_query_attaches_arrivals_after_the_merge(env, world):
    """도착 노드 자체가 앵커(BM25 적중)여도 결과의 ``arrivals``에 관할마다 해석 하나씩 있다."""
    resp = env.query("zz-near omega", limit=20)
    by_id = {i["node_id"]: i for i in resp["results"]}
    assert world["anchor"] in by_id and "law:T:2" in by_id
    assert by_id["law:T:2"]["source"] != "graph"  # BM25 레그 적중이라 앵커이기도 하다.
    arr = by_id["law:T:2"]["arrivals"]
    assert sorted(a["arrival_jurisdiction"] for a in arr) == ["KR", "US"]
    assert "arrivals" not in by_id["plain-a"] if "plain-a" in by_id else True
    for gone in ("before", "after", "fix_old", "gone"):
        assert world[gone] not in by_id, gone
