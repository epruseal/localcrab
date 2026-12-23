"""영향 분석과 레버 시뮬레이션은 읽기만 한다(#1072).

실제 저장소와 입구를 쓴다. 다른 파일 핸들이 ``write.lock``을 쥐면 이 프로세스의 획득은 다른 프로세스가 쥔 때와
같이 기다린다. 대기 상한을 짧게 두므로, 잠금을 기다리는 도구는 답 대신 오류를 낸다. 저장소는 이미 열려 있다. 서버의
첫 호출이 저장소를 여는 순서는 #684가 정한다.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import sqlite3
import time

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.config import get_settings
from opencrab.mcp import tools
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack.ownership import set_visibility
from opencrab.services.settled_scope import MAX_COMPUTATIONS
from tests._pack_dates_env import raw_write
from tests._version_entry import api_module
from tests._version_env import PACK
from tests.test_embed_outside_write_lock import dep  # noqa: F401 -- fixtures

SIMULATE = {"direction": "raises", "magnitude": 0.5}


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.3")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@contextlib.contextmanager
def busy(folder):
    """``write.lock``을 다른 열린 파일이 쥔 상태."""
    with (folder / "write.lock").open("ab") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        yield


def rows(dep) -> dict[str, list]:  # noqa: F811
    """모든 표의 모든 행. 가상 표는 그 자료를 담은 그림자 표로 본다."""
    if dep.mode == "pg":
        names = dep.env.q("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
        return {name: dep.env.q(f'SELECT to_jsonb(r)::text FROM "{name}" r ORDER BY 1') for (name,) in names}  # noqa: S608
    found = {}
    for file in sorted(dep.folder.glob("*.db")):
        with contextlib.closing(sqlite3.connect(file)) as conn:
            for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall():
                if not (sql or "").upper().startswith("CREATE VIRTUAL"):
                    found[f"{file.name}:{name}"] = conn.execute(f'SELECT * FROM "{name}"').fetchall()  # noqa: S608
    return found


def logged_impacts(dep, seconds: float = 20) -> list[dict]:  # noqa: F811
    """대기열이 남긴 분석의 감사 행. 하나가 생길 때까지 기다린다."""
    deadline = time.monotonic() + seconds
    while not (logged := dep.docs.get_audit_log(event_type="impact")) and time.monotonic() < deadline:
        time.sleep(0.05)
    return logged


@pytest.fixture
def seeded(dep):  # noqa: F811
    """레버 하나와 그 결과, 개념. 이름은 속성마다 다른 자리에 있다."""
    dep.context["impact"] = ImpactEngine(dep.graph)

    def node(space, node_type, node_id, **properties):
        out = dep.mcp("ontology_add_node", space=space, node_type=node_type, node_id=node_id,
                      properties=properties, pack_id=PACK)
        assert out["stores"]["graph"] == "ok", out

    node("lever", "Lever", "lev", name="price")
    node("outcome", "Outcome", "o-name", name="revenue", title="not used")
    node("outcome", "KPI", "o-title", title="churn")
    node("outcome", "Risk", "o-none", description="no name")
    node("concept", "Concept", "c-label", name=" ", label="demand")
    for relation, to_space, to_id in (
        ("raises", "outcome", "o-name"), ("lowers", "outcome", "o-title"), ("raises", "outcome", "o-none"),
        ("affects", "concept", "c-label"),
    ):
        out = dep.mcp("ontology_add_edge", from_space="lever", from_id="lev", relation=relation,
                      to_space=to_space, to_id=to_id, pack_id=PACK)
        assert out["stores"]["graph"] == "ok", out
    return dep


@pytest.fixture
def rest(dep):  # noqa: F811
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token

    api = api_module()
    ctx = api.app.state.context = api.ApiContext(
        settings=get_settings(), graph=dep.graph, vector=dep.vec, docs=dep.docs, sql=dep.sql,
        hybrid=dep.hybrid, impact=ImpactEngine(dep.graph),
    )
    token = issue_token(dep.sql, dep.user_id, "issue1072")[1]
    client = TestClient(api.app, raise_server_exceptions=False)
    yield lambda path, body: client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})
    ctx.records.close()


# --- 분석은 잠금을 기다리지 않고 아무 행도 바꾸지 않는다 ------------------------------------------


def test_the_analysis_answers_while_another_process_writes_and_stores_nothing(seeded):
    before = rows(seeded)
    assert before
    with busy(seeded.folder):
        impact = seeded.mcp("ontology_impact", node_id="lev")
        lever = seeded.mcp("ontology_lever_simulate", lever_id="lev", **SIMULATE)
    assert rows(seeded) == before
    # 세 배치에서 같은 값이다.
    lacking = {"basis_missing": ["method", "evidence_ids"]}  # #1091
    assert (impact["found"], impact["node_type"], impact["space"]) == (True, "Lever", "lever")
    assert {n["to_id"] for n in impact["affected_nodes"]} == {"o-name", "o-title", "o-none", "c-label"}
    assert impact["affected_spaces"] == ["concept", "lever", "outcome"]
    assert lever == {
        "lever_id": "lev", "direction": "raises", "magnitude": 0.5, "found": True, "node_type": "Lever",
        "is_lever": True,
        "predicted_outcome_changes": [
            {"node_id": "o-title", "node_type": "KPI", "name": "churn", "relation": "lowers", "predicted_delta": -0.5,
             **lacking},
            {"node_id": "o-name", "node_type": "Outcome", "name": "revenue", "relation": "raises",
             "predicted_delta": 0.5, **lacking},
            {"node_id": "o-none", "node_type": "Risk", "name": None, "relation": "raises", "predicted_delta": 0.5,
             **lacking},
        ],
        "affected_outcomes": [],
        "affected_concepts": [{"node_id": "c-label", "node_type": "Concept", "name": "demand", **lacking}],
        "impact_categories": ["I5", "I7"],
        "note": "Lever 'lev' moved in direction 'raises' with magnitude 0.50. 3 of the 3 predicted changes come from an "
                "edge that does not tell how its effect is known or which evidence shows it. basis_missing names what is "
                "missing.",
    }


def test_the_rest_analysis_answers_while_another_process_writes(seeded, rest):
    before = rows(seeded)
    with busy(seeded.folder):
        response = rest("/api/impact", {"node_id": "lev"})
        assert response.status_code == 200, response.text
    # 단일 파일의 대기열은 잠금을 얻지 못한 기록을 버린다(#945). 표를 비교할 기록은 잠금이 풀린 뒤에 남긴다.
    if not logged_impacts(seeded, seconds=1):
        assert rest("/api/impact", {"node_id": "lev"}).json() == response.json()
    assert response.json() == seeded.mcp("ontology_impact", node_id="lev")
    assert {row["subject_id"] for row in logged_impacts(seeded)} == {seeded.user_id}
    changed = {name for name, held in rows(seeded).items() if held != before[name]}
    assert {name.rsplit(":", 1)[-1] for name in changed} <= {"audit_log", "sqlite_sequence"}


def test_a_node_deleted_between_the_two_reads_is_found_without_neighbours(seeded, monkeypatch):
    """한계: 두 조회는 한 시점이 아니다. 답은 오류가 아니라 앞 조회의 노드와 뒤 조회의 이웃이다."""
    real = seeded.graph.find_neighbors

    def after_delete(*args, **kwargs):
        raw_write(seeded.sql, lambda: seeded.graph.delete_node("Lever", "lev"), PACK)
        assert not seeded.graph.get_nodes_by_id("lev")
        return real(*args, **kwargs)

    monkeypatch.setattr(seeded.graph, "find_neighbors", after_delete)
    got = seeded.mcp("ontology_impact", node_id="lev")
    assert (got["found"], got["affected_nodes"], "graph_error" in got) == (True, [], False)


# --- 도중에 읽을 수 없게 된 팩 --------------------------------------------------------------------


@pytest.mark.parametrize("point", ["get_node_by_id_scoped", "find_neighbors", "find_by_relations_scoped"])
@pytest.mark.parametrize("tool", ["ontology_impact", "ontology_lever_simulate", "/api/impact"])
def test_a_pack_withdrawn_during_the_analysis_leaves_no_trace(seeded, rest, monkeypatch, tool, point):
    owner = seeded.principal
    reader = Principal(user_id=create_user(seeded.sql, "reader"), is_local=False, disabled=False)
    set_visibility(seeded.sql, owner, PACK, "public-read")

    def ask():
        if tool == "/api/impact":
            api = api_module()
            auth = api.AuthContext(user_id=reader.user_id, tier="api", principal=reader)
            monkeypatch.setitem(api.app.dependency_overrides, api.require_auth, lambda: auth)
            response = rest(tool, {"node_id": "lev"})
            assert response.status_code == 200, response.text
            return response.json()
        arguments = {"node_id": "lev"} if tool == "ontology_impact" else {"lever_id": "lev", **SIMULATE}
        with monkeypatch.context() as patch, principal_scope(reader):
            patch.setattr(tools, "_get_context", lambda: seeded.context)
            return tools.dispatch_tool(tool, arguments)

    assert ask()["found"] is True
    real, calls = getattr(seeded.graph, point), []

    def withdraw(*args, **kwargs):
        out = real(*args, **kwargs)
        if not calls:
            set_visibility(seeded.sql, owner, PACK, "private")
        calls.append(1)
        return out

    monkeypatch.setattr(seeded.graph, point, withdraw)
    raced = ask()
    if (point == "find_neighbors") == (tool == "ontology_lever_simulate") and point != "get_node_by_id_scoped":
        assert calls == [] and raced["found"] is True  # 이 도구는 이 조회를 쓰지 않는다
        return
    assert calls
    assert raced == ask() and raced["found"] is False
    assert not {"revenue", "churn", "demand", "price"} & set(json.dumps(raced).replace('"', " ").split())


@pytest.mark.parametrize("tool", ["ontology_impact", "ontology_lever_simulate", "/api/impact"])
def test_a_scope_that_shrinks_every_time_is_an_error(seeded, rest, monkeypatch, tool):
    left = [frozenset(f"p{n}" for n in range(size)) for size in range(MAX_COMPUTATIONS + 1, 0, -1)]
    with monkeypatch.context() as patch:
        patch.setattr(tools, "_current_read_scope", lambda ctx: left.pop(0))
        patch.setattr(api_module(), "read_scope", lambda sql, principal: left.pop(0))
        if tool == "/api/impact":
            response = rest(tool, {"node_id": "lev"})
            assert response.status_code == 503
            body = response.json()["detail"]
        else:
            arguments = {"node_id": "lev"} if tool == "ontology_impact" else {"lever_id": "lev", **SIMULATE}
            body = seeded.mcp(tool, **arguments)
    assert body["error"] == "read_scope_changed" and left == []
    if tool == "/api/impact":
        # 답이 정해지지 않은 요청은 감사 행도 남기지 않는다. 대기열은 넣은 순서대로 쓴다.
        assert rest(tool, {"node_id": "lev", "change_type": "delete"}).status_code == 200
        assert [row["details"]["change_type"] for row in logged_impacts(seeded)] == ["delete"]
