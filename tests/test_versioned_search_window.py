"""다음 창, 좌표 오류, 기록선 변경(#842, #810 계약 HS1 H-T07, H-T13, H-T14). 세 입구의 시간 인자(#868).

세 입구(MCP ``ontology_query``, REST ``/api/query``, CLI ``query``)를 실제 처리기로 부른다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import HTTPException

from opencrab.mcp.tools import ToolArgumentError
from opencrab.ontology.query import HybridQuery
from opencrab.services import result_caps
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import admin, coords
from opencrab.versions.search import ARG_NAMES
from tests._version_env import batch, law_item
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


def rev_ids(resp: dict) -> set[str]:
    assert "error" not in resp, resp
    return {i["node_id"] for i in resp["results"] if str(i["node_id"]).startswith("vrev:")}


def replay_args(as_of: dict) -> dict:
    out = {"known_seq": as_of["known_seq"], "epoch": as_of["epoch"]}
    if as_of["valid_window"] is not None:
        out["valid_window"] = as_of["valid_window"]
    return out


def cli_argv(args: dict) -> list[str]:
    """좌표 인자 사전을 CLI 옵션으로 바꾼다. ``valid_window``는 JSON이다."""
    out: list[str] = []
    for name, value in args.items():
        out += ["--" + name.replace("_", "-"), json.dumps(value) if name == "valid_window" else str(value)]
    return out


def cli_json(env, *argv: str) -> dict:
    res = env.cli("omega", *argv)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def seed(env) -> dict[str, str]:
    """다섯 조문의 현재 판본과 일반 노드 셋."""
    out = env.record(batch(*(law_item(f"law:W:{i}", "a", body=f"zz-near omega article {i}", valid_from="2025-01-01")
                             for i in range(5))))
    for i in range(3):
        env.seed_node(f"plain:{i}", props={"summary": f"omega plain {i}"})
    return {f"law:W:{i}": item["content_id"] for i, item in enumerate(out["items"])}


def change_after_first_window(env, ids: dict[str, str]) -> str:
    """정정 하나, 철회 하나, 새 판본 하나. 새 판본의 개정본 id를 돌려준다."""
    vid = {r[0]: r[1] for r in env.conn.execute("SELECT logical_id, version_id FROM versions")}
    env.record(batch(law_item("law:W:0", "a", body="zz-near omega article 0 fixed", valid_from="2025-01-01",
                              expected=expected(env, vid["law:W:0"]))))
    env.record(batch(law_item("law:W:1", "a", op="retract", expected=expected(env, vid["law:W:1"]))))
    new = env.record(batch(law_item("law:W:9", "a", body="zz-near omega article new", valid_from="2025-01-01")))
    return new["items"][0]["content_id"]


PAGE = 3


@pytest.fixture
def paged(monkeypatch):
    """실제 예산 절단으로 한 쪽에 결과 ``PAGE``개만 들어가게 한다(``next_offset``은 예산 절단에서만 생긴다).

    입구가 기본 예산으로 부르면 예약 블록을 더한 ``R(PAGE)``의 크기를 예산으로 준다. 그 밖의 호출은 그대로다.
    """
    real = result_caps.apply_response_budget
    default = result_caps.QUERY_RESPONSE_CHAR_BUDGET

    def apply(response, *, budget=default, offset=0, measure=result_caps._wire_length, reserve=None):
        n = len(response["results"])
        if budget == default and n > PAGE:
            probe = dict(response)
            if reserve is not None:
                probe[reserve[0]] = reserve[1]
            budget = measure(result_caps._truncated_response(probe, PAGE, n, offset))
        return real(response, budget=budget, offset=offset, measure=measure, reserve=reserve)

    monkeypatch.setattr(result_caps, "apply_response_budget", apply)


FIRST_ARGS = [{}, {"valid_at": "2029-06-01"}, {"known_at": "2030-01-01T00:00:00Z"},
              {"valid_at": "2029-06-01", "known_at": "2030-01-01T00:00:00Z"}]


@pytest.mark.parametrize("first_args", FIRST_ARGS, ids=["none", "valid_at", "known_at", "both"])
def test_mcp_next_window_keeps_the_first_selection(env, paged, first_args):
    """H-T07 MCP: 9절대로 바꾼 재호출은 첫 창과 같은 판본 선택이다. 첫 좌표를 남기면 ``conflicting_coordinates``다."""
    ids = seed(env)
    first = env.query("omega", limit=10, **first_args)
    assert first["next_offset"] == PAGE and "as_of" in first
    old_revs = set(ids.values())
    new = change_after_first_window(env, ids)
    nxt = env.query("omega", limit=10, offset=first["next_offset"], **replay_args(first["as_of"]))
    page = rev_ids(nxt)
    assert page and page <= old_revs and new not in page
    assert nxt["as_of"]["known_seq"] == first["as_of"]["known_seq"]
    assert nxt["as_of"]["valid_window"] == first["as_of"]["valid_window"]
    assert rev_ids(first) | page | rev_ids(env.query("omega", limit=10, offset=2 * PAGE,
                                                     **replay_args(first["as_of"]))) == old_revs
    if first_args:
        kept = env.query("omega", limit=10, offset=PAGE, **first_args, **replay_args(first["as_of"]))
        assert kept["error"] == "conflicting_coordinates"
    fresh = set()
    for offset in range(0, 10, PAGE):
        fresh |= rev_ids(env.query("omega", limit=10, offset=offset))
    assert new in fresh and ids["law:W:1"] not in fresh


def rest_call(env, offset: int, args: dict) -> dict:
    """REST 호출. 좌표 오류는 MCP 모양(``{"error": ...}``)으로 돌려준다."""
    try:
        return env.rest("omega", limit=10, offset=offset, **args)
    except HTTPException as exc:
        assert exc.status_code == 400, exc
        return exc.detail


def cli_call(env, offset: int, args: dict) -> dict:
    """CLI 호출(``--json-envelope``). 좌표 오류는 종료 코드 1과 표준 출력 JSON이다."""
    res = env.cli("omega", "--limit", "10", "--offset", str(offset), *cli_argv(args))
    out = json.loads(res.stdout)
    assert res.exit_code == (1 if "error" in out else 0), res.output
    return out


@pytest.mark.parametrize("call", [rest_call, cli_call], ids=["rest", "cli"])
@pytest.mark.parametrize("first_args", FIRST_ARGS, ids=["none", "valid_at", "known_at", "both"])
def test_rest_and_cli_next_window_keeps_the_first_selection(env, paged, call, first_args):
    """H-T07 REST와 CLI(#868): MCP와 같은 첫 호출 넷. 바꾼 재호출은 첫 창과 같은 판본 선택이고, 첫 좌표를 남기면
    ``conflicting_coordinates``이며, 좌표 없는 호출은 새 기록을 본다."""
    ids = seed(env)
    first = call(env, 0, first_args)
    assert first["next_offset"] == PAGE and "as_of" in first
    if first_args:
        assert first["as_of"] == env.query("omega", limit=10, **first_args)["as_of"]
    old_revs = set(ids.values())
    new = change_after_first_window(env, ids)
    nxt = call(env, PAGE, replay_args(first["as_of"]))
    page = rev_ids(nxt)
    assert page and page <= old_revs and new not in page
    assert nxt["as_of"]["known_seq"] == first["as_of"]["known_seq"]
    assert nxt["as_of"]["valid_window"] == first["as_of"]["valid_window"]
    assert rev_ids(first) | page | rev_ids(call(env, 2 * PAGE, replay_args(first["as_of"]))) == old_revs
    if first_args:
        kept = call(env, PAGE, {**first_args, **replay_args(first["as_of"])})
        assert kept["error"] == "conflicting_coordinates"
    fresh = set()
    for offset in range(0, 10, PAGE):
        fresh |= rev_ids(call(env, offset, {}))
    assert new in fresh and ids["law:W:1"] not in fresh


def seed_history(env) -> dict:
    """한 조문의 rev1(2025-01-01~2025-06-01) 기록과 정정, rev2(2025-06-01~) 기록과 정정.

    좌표마다 고르는 개정본이 다르다. 기록 순번마다 그 기록 시각을 돌려준다.
    """
    def recorded_at() -> str:
        seq = env.scalar("SELECT last_seq FROM record_clock")
        return coords.iso(env.scalar("SELECT recorded_us FROM record_tx WHERE seq = ?", (seq,)))

    def vid(version_key: str) -> str:
        return env.scalar("SELECT version_id FROM versions WHERE version_key = ?", (version_key,))

    out: dict = {}
    item = env.record(batch(law_item("law:L:art3", "rev1", body="zz-near omega first draft", valid_from="2025-01-01",
                                     valid_to="2025-06-01")))["items"][0]
    out["draft"], out["t_draft"] = item["content_id"], recorded_at()
    item = env.record(batch(law_item("law:L:art3", "rev1", body="zz-near omega first fixed", valid_from="2025-01-01",
                                     valid_to="2025-06-01", expected=expected(env, vid("rev1")))))["items"][0]
    out["fixed"] = item["content_id"]
    item = env.record(batch(law_item("law:L:art3", "rev2", body="zz-mid omega second text",
                                     valid_from="2025-06-01")))["items"][0]
    out["rev2"], out["t_rev2"] = item["content_id"], recorded_at()
    item = env.record(batch(law_item("law:L:art3", "rev2", body="zz-mid omega second fixed", valid_from="2025-06-01",
                                     expected=expected(env, vid("rev2")))))["items"][0]
    out["rev2_fixed"] = item["content_id"]
    env.seed_node("plain:1", props={"summary": "omega plain words"})
    return out


COORDINATE_CASES = [
    ({}, "rev2_fixed"),
    ({"valid_at": "2025-03-01"}, "fixed"),
    ({"known_at": "t_rev2"}, "rev2"),
    ({"valid_at": "2025-03-01", "known_at": "t_draft"}, "draft"),
]


@pytest.mark.parametrize("args,picked", COORDINATE_CASES, ids=["none", "valid_at", "known_at", "both"])
def test_three_entries_pick_the_same_versions_at_the_same_coordinates(env, args, picked):
    """#868: MCP, REST, CLI가 같은 좌표에서 같은 개정본과 같은 ``as_of``를 낸다. 좌표마다 고른 개정본이 다르다."""
    h = seed_history(env)
    args = {k: (h[v] if k == "known_at" else v) for k, v in args.items()}
    mcp = env.query("omega", limit=10, **args)
    rest = env.rest("omega", limit=10, **args)
    cli = cli_json(env, "--limit", "10", *cli_argv(args))
    assert rev_ids(mcp) == rev_ids(rest) == rev_ids(cli) == {h[picked]}
    assert mcp["as_of"] == rest["as_of"] == cli["as_of"]
    if "known_at" in args:
        assert mcp["as_of"]["known_at_source"] == "given"
    if "valid_at" in args:
        assert mcp["as_of"]["valid_at_source"] == "given"

    def blocks(resp: dict) -> dict:
        return {i["node_id"]: i["version"] for i in resp["results"] if "version" in i}

    assert blocks(mcp) == blocks(rest) == blocks(cli)


def test_rest_and_cli_without_time_arguments_answer_as_before(env):
    """#868: 두 인자를 생략하거나 ``null``로 준 REST 응답과 생략한 CLI 응답은 HS1과 같은 현재 유효 조회다."""
    h = seed_history(env)
    omitted = env.rest("omega", limit=10)
    assert env.rest("omega", limit=10, valid_at=None, known_at=None) == omitted
    assert rev_ids(omitted) == {h["rev2_fixed"]}
    assert omitted["as_of"]["known_at_source"] == "current" and omitted["as_of"]["valid_at_source"] == "current"
    cli = cli_json(env, "--limit", "10")
    assert rev_ids(cli) == rev_ids(omitted) and cli["as_of"] == omitted["as_of"]


def test_first_window_without_versions_binds_the_next_window(env, paged):
    """H-T07: 판본 0인 범위의 첫 창도 ``next_offset``이 있으면 ``as_of``를 낸다. 그 좌표의 다음 창에는 뒤에
    기록한 판본이 없다."""
    for i in range(5):
        env.seed_node(f"plain:{i}", props={"summary": f"omega plain {i}"})
    first = env.query("omega", limit=10)
    assert first["next_offset"] == PAGE and "as_of" in first
    new = env.record(batch(law_item("law:N:1", "a", body="zz-near omega new", valid_from="2025-01-01")))
    content = new["items"][0]["content_id"]
    nxt = env.query("omega", limit=10, offset=PAGE, **replay_args(first["as_of"]))
    assert content not in rev_ids(nxt)
    assert rev_ids(nxt) == set()
    assert content in rev_ids(env.query("omega", limit=10))


def test_first_window_without_next_offset_and_versions_has_no_as_of(env):
    """8.1절: 인자 없음, 표식 거짓, 다음 창 없음이면 ``as_of``가 없다."""
    env.seed_node("plain:0", props={"summary": "omega plain"})
    resp = env.query("omega", limit=5)
    assert "next_offset" not in resp and "as_of" not in resp


def test_as_of_survives_the_response_budget(env, monkeypatch):
    """H-T07 예산 경계: ``as_of``를 더하면 예산을 넘는 결과 수에서도 응답이 예산 안이고 ``as_of``가 온전하다."""
    seed(env)
    full = env.query("omega", limit=20)
    assert "next_offset" not in full
    size = result_caps._wire_length(full)
    as_of_size = result_caps._wire_length(full["as_of"])
    budget = size - as_of_size // 2
    monkeypatch.setattr(result_caps, "QUERY_RESPONSE_CHAR_BUDGET", budget)
    cut = env.query("omega", limit=20)
    assert cut["as_of"] == full["as_of"]
    assert cut["total"] < full["total"] and cut["next_offset"] == cut["total"]
    assert result_caps._wire_length(cut) <= budget


# -- H-T13 기록선 변경 ---------------------------------------------------------

def rotate(env) -> None:
    with shared_write_unit(env.sql) as conn:
        admin.rotate_epoch(conn)


def test_epoch_change_between_resolution_and_legs_fails_the_whole_call(env):
    seed(env)
    real = env.hybrid._vector_search

    def inject(*a, **k):
        rotate(env)
        return real(*a, **k)

    env.hybrid._vector_search = inject
    resp = env.query("omega", limit=5)
    assert resp == {"error": "epoch_mismatch", "detail": resp["detail"]}
    assert "results" not in resp


def test_epoch_change_before_a_failed_vector_search_fails_the_whole_call(env):
    """낱말 검색이 먼저 읽고(#1254), 그 뒤에 기록선이 바뀌고, 의미 검색은 임베딩이 없어 아무것도 읽지 못한다."""
    seed(env)
    env.seed_source("doc:kappa", "kappa plain words", node_id="plain:kappa")
    real, env.vec._ef = env.hybrid._vector_search, _no_embedding
    before = env.query("kappa", limit=5)
    assert [r["node_id"] for r in before["results"]] == ["plain:kappa"]

    def inject(*a, **k):
        rotate(env)
        return real(*a, **k)

    env.hybrid._vector_search = inject
    resp = env.query("kappa", limit=5)
    assert resp == {"error": "epoch_mismatch", "detail": resp["detail"]}


def _no_embedding(texts):
    raise RuntimeError("no embedding server")


def test_epoch_change_during_the_first_search_fails_the_whole_call(env):
    seed(env)
    real = env.docs.node_bm25_search
    calls = {"n": 0}

    def inject(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            rotate(env)
        return real(*a, **k)

    env.docs.node_bm25_search = inject
    resp = env.query("omega", limit=5, pack_ids=None, auto_pack=True)
    assert calls["n"] >= 1
    assert resp.get("error") == "epoch_mismatch", resp


def test_epoch_change_fails_rest_and_cli(env, monkeypatch):
    from opencrab.ontology.query import HybridQuery

    seed(env)
    real = HybridQuery._fts_search

    def inject(self, *a, **k):
        rotate(env)
        return real(self, *a, **k)

    monkeypatch.setattr(HybridQuery, "_fts_search", inject)
    with pytest.raises(HTTPException) as exc:
        env.rest("omega", limit=5)
    assert exc.value.status_code == 400 and exc.value.detail["error"] == "epoch_mismatch"
    res = env.cli("omega", "--limit", "5")
    assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "epoch_mismatch"


# -- H-T14 인자 오류 -----------------------------------------------------------

BAD = [
    ({"known_seq": 1}, "conflicting_coordinates"),
    ({"epoch": "x"}, "conflicting_coordinates"),
    ({"known_at": "2030-01-01T00:00:00Z", "known_seq": 1, "epoch": "x"}, "conflicting_coordinates"),
    ({"valid_at": "2030-01-01", "valid_window": {"*": {"from": "2030-01-01T00:00:00.000000Z",
                                                       "to": "2030-01-01T00:00:00.000001Z"}}},
     "conflicting_coordinates"),
    ({"valid_at": "not a time"}, "invalid_time_value"),
    ({"known_at": "2030-01-01T00:00:00"}, "time_zone_required"),
    ({"known_seq": -1, "epoch": "x"}, "invalid_known_seq"),
    ({"valid_window": {}}, "invalid_time_value"),
]


@pytest.mark.parametrize("args,error", BAD)
def test_mcp_argument_errors_skip_search_and_billing(env, monkeypatch, args, error):
    seed(env)
    calls = {"n": 0}
    real = env.hybrid.query

    def spy(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    env.hybrid.query = spy
    if error == "invalid_known_seq":  # #1148: the schema refuses the value first.
        with pytest.raises(ToolArgumentError, match="'known_seq' must be at least 0"):
            env.query("omega", limit=5, **args)
    else:
        resp = env.query("omega", limit=5, **args)
        assert resp["error"] == error, resp
    assert calls["n"] == 0 and env.billing.calls == []


@pytest.mark.parametrize("install", [False, True], ids=["no_tables", "installed"])
def test_time_arguments_on_a_store_without_version_writes(tmp_path, monkeypatch, install):
    """H-T14: 판본 저장소가 아니면 시간 인자와 재현 인자가 ``version_read_unavailable``이다."""
    e = SearchEnv(tmp_path / "nv", monkeypatch, install=False)
    try:
        e.seed_node("plain:0", props={"summary": "omega plain"})
        if install:
            # 판본 표는 있으나 설치 완료 상태가 아닌 파일(partial): 설치 뒤 판본 트리거 하나를 지운다.
            e.install()
            with shared_write_unit(e.sql) as conn:
                name = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                    "AND name LIKE 'ver_trg_%' ORDER BY name LIMIT 1").fetchone()[0]
                conn.execute(f'DROP TRIGGER "{name}"')
        for name in ARG_NAMES:
            value = {"valid_at": "2030-01-01", "known_at": "2030-01-01T00:00:00Z", "known_seq": 1, "epoch": "x",
                     "valid_window": {"*": {"from": "2030-01-01T00:00:00.000000Z",
                                            "to": "2030-01-01T00:00:00.000001Z"}}}[name]
            args = {name: value}
            if name in ("known_seq", "epoch"):
                args = {"known_seq": 1, "epoch": "x"}
            resp = e.query("omega", limit=5, **args)
            assert resp["error"] == "version_read_unavailable", (name, resp)
        assert e.billing.calls == []
        with pytest.raises(HTTPException) as exc:
            e.rest("omega", known_seq=1, epoch="x")
        assert exc.value.detail["error"] == "version_read_unavailable"
        res = e.cli("omega", "--known-seq", "1", "--epoch", "x")
        assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "version_read_unavailable"
        assert_time_arguments_unavailable_on_rest_and_cli(e, monkeypatch)
        assert "as_of" not in e.rest("omega")
    finally:
        e.close()


def assert_time_arguments_unavailable_on_rest_and_cli(e, monkeypatch) -> None:
    """H-T14(#868): REST와 CLI의 ``valid_at``, ``known_at`` 각각이 ``version_read_unavailable``이고 검색이 없다."""
    calls = {"n": 0}
    real = HybridQuery.query

    def spy(self, *a, **k):
        calls["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(HybridQuery, "query", spy)
    for args in ({"valid_at": "2030-01-01"}, {"known_at": "2030-01-01T00:00:00Z"}):
        with pytest.raises(HTTPException) as exc:
            e.rest("omega", **args)
        assert (exc.value.status_code, exc.value.detail["error"]) == (400, "version_read_unavailable"), args
        res = e.cli("omega", *cli_argv(args))
        assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "version_read_unavailable", args
    assert calls["n"] == 0
    monkeypatch.setattr(HybridQuery, "query", real)


def test_time_arguments_on_a_registry_in_another_file(tmp_path, monkeypatch):
    """H-T14(#868): 판본 표와 등록부가 다른 파일인 배치도 REST와 CLI의 시간 인자가 ``version_read_unavailable``이다."""
    from opencrab.stores.sql_store import SQLStore

    e = SearchEnv(tmp_path / "split", monkeypatch)
    own = e.sql
    other = SQLStore(f"sqlite:///{tmp_path / 'registry.db'}")
    try:
        e.sql = other
        assert_time_arguments_unavailable_on_rest_and_cli(e, monkeypatch)
    finally:
        e.sql = own
        other.close()
        e.close()


W0, W1 = "2030-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000001Z"


def seed_havana(env) -> None:
    """서머타임 경계가 자정인 관할(쿠바)의 판본 하나. 그날 자정은 없거나 두 번이다."""
    item = law_item("law:H:1", "h", body="zz-near omega havana", valid_from="2018-01-01", jurisdiction="CU")
    item["version"]["jurisdiction_time_zone"] = "America/Havana"
    env.record(batch(item))


def state_errors(env) -> list[tuple[dict, str]]:
    """13절 오류 가운데 저장소 상태나 시간대 자료가 정하는 것. 이름마다 입력 하나."""
    epoch = env.scalar("SELECT epoch FROM record_clock")
    return [
        ({"valid_window": {"Mars/Base": {"from": W0, "to": W1}}}, "invalid_time_zone"),
        ({"known_at": "2031-01-01T00:00:00Z"}, "known_at_in_future"),
        ({"known_seq": 10 ** 9, "epoch": epoch}, "known_seq_in_future"),
        ({"known_seq": 1, "epoch": "not-the-epoch"}, "epoch_mismatch"),
        ({"valid_window": {"*": {"from": W1, "to": W0}}}, "invalid_range"),
        ({"valid_window": {"America/New_York": {"from": W0, "to": W1}}}, "valid_window_zone_missing"),
        ({"valid_at": "2019-11-03"}, "time_zone_ambiguous"),
        ({"valid_at": "2019-03-10"}, "time_nonexistent"),
    ]


def test_mcp_state_and_zone_errors_skip_search_and_billing(env, monkeypatch):
    """H-T14: 해석 단계의 오류 여덟. 검색과 계량 기록이 없다."""
    seed(env)
    seed_havana(env)
    calls = {"n": 0}
    real = HybridQuery.query

    def spy(self, *a, **k):
        calls["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(HybridQuery, "query", spy)
    for args, error in state_errors(env):
        resp = env.query("omega", limit=5, **args)
        assert resp.get("error") == error, (args, resp)
    assert calls["n"] == 0 and env.billing.calls == []


def test_rest_and_cli_replay_errors_use_the_mcp_names(env, monkeypatch):
    """H-T14: REST와 CLI의 재현 인자 오류는 MCP와 같은 이름이다. CLI는 종료 코드 1과 JSON이다."""
    seed(env)
    calls = {"n": 0}
    real = HybridQuery.query

    def spy(self, *a, **k):
        calls["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(HybridQuery, "query", spy)
    cases = [(args, error) for args, error in state_errors(env)
             if set(args) <= {"known_seq", "epoch", "valid_window"}]
    assert len(cases) == 5
    for args, error in cases:
        with pytest.raises(HTTPException) as exc:
            env.rest("omega", limit=5, **args)
        assert (exc.value.status_code, exc.value.detail["error"]) == (400, error)
        argv: list[str] = []
        if "known_seq" in args:
            argv += ["--known-seq", str(args["known_seq"]), "--epoch", args["epoch"]]
        if "valid_window" in args:
            argv += ["--valid-window", json.dumps(args["valid_window"])]
        res = env.cli("omega", "--limit", "5", *argv)
        assert res.exit_code == 1 and json.loads(res.stdout)["error"] == error, (args, res.output)
    assert calls["n"] == 0


@pytest.mark.parametrize("value", ["1.5", "x", "-1"])
def test_cli_known_seq_that_is_not_a_count_is_invalid_known_seq(env, value):
    """H-T14: CLI의 ``--known-seq``가 0 이상의 정수가 아니면 ``invalid_known_seq``다(사용법 오류가 아니다)."""
    seed(env)
    res = env.cli("omega", "--known-seq", value, "--epoch", "x")
    assert res.exit_code == 1, res.output
    assert json.loads(res.stdout)["error"] == "invalid_known_seq"


def test_rest_and_cli_time_argument_errors_use_the_mcp_names(env, monkeypatch):
    """H-T14(#868): REST와 CLI의 시간 인자 오류는 MCP와 같은 이름이다. 자동 선택을 켠 호출에서도 팩 선택, 검색,
    REST 계량 기록이 없다."""
    import apps.api.main as api
    from opencrab.services import pack_selection

    seed(env)
    seed_havana(env)
    calls = {"select": 0, "search": 0, "meter": 0}
    real = HybridQuery.query
    real_select = pack_selection.resolve_packs

    def spy(self, *a, **k):
        calls["search"] += 1
        return real(self, *a, **k)

    def select(*a, **k):
        calls["select"] += 1
        return real_select(*a, **k)

    def meter(*a, **k):
        calls["meter"] += 1

    monkeypatch.setattr(HybridQuery, "query", spy)
    monkeypatch.setattr(pack_selection, "resolve_packs", select)
    monkeypatch.setattr(api, "resolve_packs", select)
    monkeypatch.setattr(api, "_meter_call", meter)
    cases = [(args, error) for args, error in BAD + state_errors(env) if set(args) & {"valid_at", "known_at"}]
    assert {error for _, error in cases} == {"conflicting_coordinates", "invalid_time_value", "time_zone_required",
                                             "known_at_in_future", "time_zone_ambiguous", "time_nonexistent"}
    for args, error in cases:
        assert env.query("omega", limit=5, pack_ids=None, auto_pack=True, **args)["error"] == error, args
        with pytest.raises(HTTPException) as exc:
            env.rest("omega", limit=5, pack_ids=None, auto_pack=True, **args)
        assert (exc.value.status_code, exc.value.detail["error"]) == (400, error), args
        res = env.cli("omega", "--limit", "5", "--auto-pack", *cli_argv(args))
        assert res.exit_code == 1 and json.loads(res.stdout)["error"] == error, (args, res.output)
    # REST 필드 타입은 Any다. 문자열이 아닌 값도 422가 아니라 MCP 규칙의 같은 이름이다.
    for value in (20250301, True, ["2025-03-01"]):
        with pytest.raises(HTTPException) as exc:
            env.rest("omega", limit=5, valid_at=value)
        assert (exc.value.status_code, exc.value.detail["error"]) == (400, "invalid_time_value"), value
        with pytest.raises(HTTPException) as exc:
            env.rest("omega", limit=5, known_at=value)
        assert (exc.value.status_code, exc.value.detail["error"]) == (400, "invalid_time_value"), value
    assert calls == {"select": 0, "search": 0, "meter": 0}
    res = env.cli("omega", "--valid-at", "not a time", envelope=False)
    assert res.exit_code == 1 and "invalid_time_value" in res.output
    res = env.cli("omega", "--json-output", "--valid-at", "not a time", envelope=False)
    assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "invalid_time_value"
    # CLI가 JSON이 아닌 --valid-window를 해석하기 전에 쌍 검사가 먼저다(MCP와 같은 순서).
    res = env.cli("omega", "--valid-at", "2025-03-01", "--valid-window", "not json")
    assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "conflicting_coordinates"


def test_rest_and_cli_argument_errors(env):
    seed(env)
    with pytest.raises(HTTPException) as exc:
        env.rest("omega", known_seq=1)
    assert exc.value.status_code == 400 and exc.value.detail["error"] == "conflicting_coordinates"
    res = env.cli("omega", "--known-seq", "1")
    assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "conflicting_coordinates"
    res = env.cli("omega", "--valid-window", "not json")
    assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "invalid_time_value"
    res = env.cli("omega", "--known-seq", "1", envelope=False)
    assert res.exit_code == 1 and "conflicting_coordinates" in res.output
