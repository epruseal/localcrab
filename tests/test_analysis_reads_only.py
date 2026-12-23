"""영향 분석과 레버 시뮬레이션은 읽기만 한다(#1072).

실제 저장소와 입구를 쓴다. 다른 파일 핸들이 ``write.lock``을 쥐면 이 프로세스의 획득은 다른 프로세스가 쥔 때와
같이 기다린다. 대기 상한을 짧게 두므로, 잠금을 기다리는 도구는 답 대신 오류를 낸다.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import sqlite3

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.config import get_settings
from opencrab.mcp import tools
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack.ownership import set_visibility
from opencrab.services.settled_scope import MAX_COMPUTATIONS
from tests._version_entry import api_module
from tests._version_env import PACK
from tests.test_embed_outside_write_lock import dep  # noqa: F401 -- fixtures
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    embedding,
    serve,
)
from tests.test_issue945_rest_record_loss import start  # noqa: F401 -- fixture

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
    node("outcome", "Outcome", "o-none", description="no name")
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
    assert (impact["found"], impact["node_type"], impact["space"]) == (True, "Lever", "lever")
    assert {n["to_id"] for n in impact["affected_nodes"]} == {"o-name", "o-title", "o-none", "c-label"}
    assert impact["affected_spaces"] == ["concept", "lever", "outcome"]
    assert lever == {
        "lever_id": "lev", "direction": "raises", "magnitude": 0.5, "found": True, "node_type": "Lever",
        "is_lever": True,
        "predicted_outcome_changes": [
            {"node_id": "o-title", "node_type": "KPI", "name": "churn", "relation": "lowers", "predicted_delta": -0.5},
            {"node_id": "o-name", "node_type": "Outcome", "name": "revenue", "relation": "raises",
             "predicted_delta": 0.5},
            {"node_id": "o-none", "node_type": "Outcome", "name": None, "relation": "raises", "predicted_delta": 0.5},
        ],
        "affected_concepts": [{"node_id": "c-label", "node_type": "Concept", "name": "demand"}],
        "impact_categories": ["I5", "I7"],
        "note": "Lever 'lev' moved in direction 'raises' with magnitude 0.50.",
    }


def test_the_rest_analysis_answers_while_another_process_writes(seeded, rest):
    before = rows(seeded)
    with busy(seeded.folder):
        response = rest("/api/impact", {"node_id": "lev"})
        assert response.status_code == 200, response.text
    assert response.json() == seeded.mcp("ontology_impact", node_id="lev")
    changed = {name for name, held in rows(seeded).items() if held != before[name]}
    assert {name.rsplit(":", 1)[-1] for name in changed} <= {"audit_log", "sqlite_sequence"}


def test_the_first_call_of_a_server_answers_while_another_process_writes(start):  # noqa: F811
    """단일 파일의 서버는 도구 저장소를 처음 열 때도 잠금을 기다리지 않는다(#691)."""
    server = start()
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "ontology_impact", "arguments": {"node_id": "doc-945"}}}
    with busy(server.db.parent):
        status, body = server.server.post(call)
    assert status == 200, body
    assert json.loads(body["result"]["content"][0]["text"])["found"] is True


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
    steps = [frozenset(f"p{n}" for n in range(size)) for size in range(MAX_COMPUTATIONS + 1, 0, -1)]
    left = list(steps)
    monkeypatch.setattr(tools, "_current_read_scope", lambda ctx: left.pop(0))
    monkeypatch.setattr(api_module(), "read_scope", lambda sql, principal: left.pop(0))
    if tool == "/api/impact":
        response = rest(tool, {"node_id": "lev"})
        assert response.status_code == 503
        body = response.json()["detail"]
    else:
        arguments = {"node_id": "lev"} if tool == "ontology_impact" else {"lever_id": "lev", **SIMULATE}
        body = seeded.mcp(tool, **arguments)
    assert body["error"] == "read_scope_changed" and left == []
