"""판본 쓰기 입구별 응답 형태 시험(#848, #808 계약 14절, 18절 U2).

공통 계약 사례의 입구별 재실행은 ``tests/test_versions_write.py``와 ``tests/test_versions_integration.py``가
맡는다(``tests/_version_entry.py``). 이 모듈은 입구마다 다른 겉모양을 본다. MCP 도구 스키마와 오류 객체, REST
상태 코드와 인증, CLI 종료 코드와 표준 입력, 예상 밖 실패의 원문 비공개다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack.ownership import create_pack, set_visibility
from opencrab.versions.entry import PACK_NOT_FOUND, PACK_NOT_WRITABLE
from tests._version_entry import api_module, loader_line, next_build
from tests._version_env import PACK, VersionEnv, batch, law_item

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "issue848_record_versions_tool.json"
SECRET = "private-failure-text-848"
ERROR_KEYS = {"error", "item", "version_id", "detail"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    yield e
    assert e.violations() == {}
    e.close()


def _foreign_pack(env) -> str:
    other = create_user(env.sql, "someone-else")
    create_pack(env.sql, other, "p-foreign")
    set_visibility(env.sql, Principal(user_id=other, is_local=False, disabled=False), "p-foreign", "public-read")
    return "p-foreign"


def _boom(env, monkeypatch) -> None:
    def boom(_texts):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", boom)


def _no_secret(caplog) -> None:
    assert not any(SECRET in r.getMessage() for r in caplog.records)


# --- MCP ------------------------------------------------------------------------------------------


def _mcp(env, arguments):
    from opencrab.mcp import tools

    context = {"graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql, "hybrid": None}
    with mock.patch.object(tools, "_get_context", lambda: context), principal_scope(env.principal):
        return tools.dispatch_tool("ontology_record_versions", arguments)


def test_mcp_tool_schema_matches_the_golden_file():
    """도구 이름, 설명, 입력 스키마를 바이트로 고정한다. 바꾸면 이 파일과 도구 목록 문서를 함께 고친다."""
    from opencrab.mcp.tools import TOOLS

    entry = next(t for t in TOOLS if t["name"] == "ontology_record_versions")
    got = json.dumps(entry, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert got == GOLDEN.read_text(encoding="utf-8")


def test_mcp_success_and_error_payloads(env):
    out = _mcp(env, {"batch": batch(law_item())})
    assert out["seq"] == 1 and out["items"][0]["result"] == "recorded"
    assert env.scalar("SELECT channel FROM record_tx WHERE seq = 1") == "mcp"
    bad = _mcp(env, {"batch": batch(law_item("law:L:x", valid_from="nope"))})
    assert set(bad) == ERROR_KEYS and (bad["error"], bad["item"]) == ("invalid_time_value", 0)
    vid = out["items"][0]["version_id"]
    stale = {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": 99}
    conflict = _mcp(env, {"batch": batch(law_item(body="v2", expected=stale))})
    assert set(conflict) == ERROR_KEYS | {"state"} and conflict["error"] == "version_state_conflict"
    assert conflict["version_id"] == vid and conflict["state"]["recorded_from_seq"] == 1
    assert _mcp(env, {"batch": {}})["error"] == "invalid_request"


def test_mcp_ownership_sentences_match_pack_ingest(env):
    from opencrab.mcp.tools import pack as pack_tools

    missing = _mcp(env, {"batch": batch(law_item(), pack="no-such-pack")})
    assert missing == {"error": PACK_NOT_FOUND, "item": None, "version_id": None, "detail": ""}
    foreign = _mcp(env, {"batch": batch(law_item(), pack=_foreign_pack(env))})
    assert foreign["error"] == PACK_NOT_WRITABLE
    # pack_ingest와 같은 문장이다.
    source = Path(pack_tools.__file__).read_text(encoding="utf-8")
    assert PACK_NOT_FOUND in source and PACK_NOT_WRITABLE in source


def test_mcp_rejects_unknown_arguments_and_identity_keys(env):
    """도구 인자는 ``batch`` 하나다. 묶음 안의 신원 키는 디스패처가 먼저 거부한다(입구 차이, 14절)."""
    from opencrab.mcp.tools._registry import ForbiddenArgumentError, ToolArgumentError

    before = env.counts()
    with pytest.raises(ToolArgumentError):
        _mcp(env, {})
    with pytest.raises(ToolArgumentError):
        _mcp(env, {"batch": batch(law_item()), "pack_id": PACK})
    item = law_item()
    item["target"]["properties"]["owner_id"] = "someone"
    with pytest.raises(ForbiddenArgumentError):
        _mcp(env, {"batch": batch(item)})
    assert env.counts() == before


def test_mcp_unexpected_failure_hides_the_exception_text(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _boom(env, monkeypatch)
    out = _mcp(env, {"batch": batch(law_item())})
    assert out == {"error": "version_write_failed", "item": None, "version_id": None,
                   "detail": "version write failed (RuntimeError)"}
    assert any("error_type=RuntimeError" in r.getMessage() for r in caplog.records)
    _no_secret(caplog)


# --- REST -----------------------------------------------------------------------------------------


@pytest.fixture
def rest(env):
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token
    from opencrab.config import get_settings

    api = api_module()
    api.app.state.context = api.ApiContext(settings=get_settings(), graph=env.graph, vector=env.vec, docs=env.docs,
                                           sql=env.sql, hybrid=None, impact=None)
    token = issue_token(env.sql, env.user_id, "issue848-rest")[1]
    client = TestClient(api.app, raise_server_exceptions=True)
    return SimpleNamespace(api=api, client=client, headers={"Authorization": f"Bearer {token}"})


def _post(rest, body, *, headers=None):
    return rest.client.post("/api/versions", json=body, headers=rest.headers if headers is None else headers)


def test_rest_status_codes(env, rest, monkeypatch):
    metered: list[str] = []
    monkeypatch.setattr(rest.api, "_meter_call", lambda _ctx, _auth, path: metered.append(path))
    ok = _post(rest, batch(law_item()))
    assert ok.status_code == 200 and ok.json()["seq"] == 1
    assert env.scalar("SELECT channel FROM record_tx WHERE seq = 1") == "rest"
    # 확정한 묶음만 계량한다. unchanged와 dry_run은 쓰지 않았다.
    assert _post(rest, batch(law_item())).json()["seq"] is None
    assert _post(rest, batch(law_item("law:L:d"), dry_run=True)).status_code == 200
    assert metered == ["/api/versions"]
    bad = _post(rest, batch(law_item("law:L:x", valid_from="nope")))
    assert bad.status_code == 400 and set(bad.json()["detail"]) == ERROR_KEYS
    assert _post(rest, ["not", "an", "object"]).status_code == 400
    stale = {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": 99}
    conflict = _post(rest, batch(law_item(body="v2", expected=stale)))
    assert conflict.status_code == 409 and conflict.json()["detail"]["error"] == "version_state_conflict"
    needs = _post(rest, batch(law_item(body="v2")))
    assert needs.status_code == 409 and needs.json()["detail"]["error"] == "version_precondition_required"
    missing = _post(rest, batch(law_item(), pack="no-such-pack"))
    assert (missing.status_code, missing.json()["detail"]) == (404, PACK_NOT_FOUND)
    foreign = _post(rest, batch(law_item(), pack=_foreign_pack(env)))
    assert (foreign.status_code, foreign.json()["detail"]) == (403, PACK_NOT_WRITABLE)
    assert _post(rest, batch(law_item()), headers={}).status_code == 401
    with mock.patch.object(env.shared, "_hooks", [*env.shared._hooks, lambda c: c.execute("PRAGMA foreign_keys = OFF")]):
        assert _post(rest, batch(law_item("law:L:u"))).status_code == 503
    assert metered == ["/api/versions"]


def test_rest_unexpected_failure_is_500_without_the_exception_text(env, rest, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _boom(env, monkeypatch)
    got = _post(rest, batch(law_item()))
    assert got.status_code == 500
    assert got.json()["detail"] == {"error": "version_write_failed", "item": None, "version_id": None,
                                    "detail": "version write failed (RuntimeError)"}
    assert SECRET not in got.text
    _no_secret(caplog)


# --- CLI ------------------------------------------------------------------------------------------


def _cli(env, args, *, stdin=None):
    from click.testing import CliRunner

    from opencrab import cli

    stores = SimpleNamespace(graph=env.graph, vector=env.vec, doc=env.docs, sql=env.sql)
    with mock.patch.object(cli, "_versions_write_stores", lambda *, embeds: stores), \
            mock.patch("opencrab.auth.require_local_principal", lambda: env.principal):
        got = CliRunner().invoke(cli.main, ["versions", *args], input=stdin)
    if got.exception is not None and not isinstance(got.exception, SystemExit):
        raise got.exception
    lines = got.output.strip().splitlines()
    return got.exit_code, json.loads(lines[-1]), got.output


def test_cli_record_exit_codes_and_stdin(env):
    path = env.next_input_path("batch.json")
    path.write_text(json.dumps(batch(law_item())), encoding="utf-8")
    code, out, raw = _cli(env, ["record", "--input", str(path)])
    assert code == 0 and out["seq"] == 1 and len(raw.strip().splitlines()) == 1
    assert env.scalar("SELECT channel FROM record_tx WHERE seq = 1") == "cli"
    code, out, _ = _cli(env, ["record", "--input", "-"], stdin=json.dumps(batch(law_item("law:L:2"))))
    assert code == 0 and out["seq"] == 2
    before = env.counts()
    code, out, _ = _cli(env, ["record", "--input", "-", "--dry-run"], stdin=json.dumps(batch(law_item("law:L:3"))))
    assert code == 0 and out["items"][0]["result"] == "recorded" and env.counts() == before
    code, out, _ = _cli(env, ["record", "--input", "-"], stdin="{not json")
    assert code == 1 and out["error"] == "invalid_request"
    code, out, _ = _cli(env, ["record", "--input", "-"], stdin=json.dumps(batch(law_item(body="v2"))))
    assert code == 1 and set(out) == ERROR_KEYS and out["error"] == "version_precondition_required"
    code, out, _ = _cli(env, ["record", "--input", "-"], stdin=json.dumps(batch(law_item(), pack="no-such-pack")))
    assert code == 1 and out["error"] == PACK_NOT_FOUND
    assert env.counts() == before


@pytest.mark.parametrize("cmd", ["record", "load"])
@pytest.mark.parametrize("state", ["missing_store", "missing_table", "no_user", "disabled", "unavailable", "open_error"])
def test_cli_principal_is_required(env, cmd, state, caplog, monkeypatch):
    """인증 저장소 장애와 사용자가 없거나 비활성인 경우를 구분한다."""
    from click.testing import CliRunner
    from sqlalchemy import create_engine

    from opencrab import cli
    from opencrab.config import get_settings

    # env.d는 단일 root라서 사용자 안내보다 그 거부가 먼저 나온다(#973). 빈 새 폴더로 사용자 없음을 본다.
    data_dir = env.d / "new"
    data_dir.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(data_dir))
    get_settings.cache_clear()
    args = ["versions", cmd, "--input", "-"]
    if cmd == "load":
        args += ["--pack", PACK]
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        if state in ("no_user", "disabled"):
            conn.exec_driver_sql("CREATE TABLE users (user_id TEXT, is_local INTEGER, disabled INTEGER)")
        if state == "disabled":
            conn.exec_driver_sql("INSERT INTO users VALUES (?, 1, 1)", (SECRET,))
    sql = SimpleNamespace(_engine=engine, available=state != "unavailable", close=mock.Mock(wraps=engine.dispose))
    try:
        with mock.patch("opencrab.stores.factory.make_auth_sql_store") as auth_store, \
                mock.patch.object(cli, "_versions_write_stores") as write_stores:
            auth_store.return_value = None if state == "missing_store" else sql
            if state == "open_error":
                auth_store.side_effect = RuntimeError(SECRET)
            got = CliRunner().invoke(cli.main, args, input=json.dumps(batch(law_item())))
        auth_store.assert_called_once()
        write_stores.assert_not_called()
        if state not in ("missing_store", "open_error"):
            sql.close.assert_called_once_with()
    finally:
        engine.dispose()
    assert got.exit_code == 1 and isinstance(got.exception, SystemExit)
    assert len(got.stdout.splitlines()) == 1
    payload = json.loads(got.stdout)
    assert set(payload) == ERROR_KEYS and payload["item"] is None and payload["version_id"] is None
    if state in ("unavailable", "open_error"):
        assert payload["error"] == "version_write_failed"
        assert payload["detail"] == "version write failed (RuntimeError)"
        assert "channel=cli error_type=RuntimeError" in caplog.text
    else:
        assert payload["error"] == "principal_required"
        assert payload["detail"] == "an enabled local user is required"
    for text in (SECRET, "Could not open the SQL store", "opencrab init", "Traceback", str(env.d)):
        assert text not in got.output + caplog.text
    assert env.scalar("SELECT count(*) FROM record_tx WHERE seq > 0") == 0
    assert env.loader_rows() == []


def test_cli_unexpected_failure_hides_the_exception_text(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _boom(env, monkeypatch)
    code, out, raw = _cli(env, ["record", "--input", "-"], stdin=json.dumps(batch(law_item())))
    assert code == 1 and out["error"] == "version_write_failed" and SECRET not in raw
    _no_secret(caplog)


def test_cli_load_reports_and_exit_codes(env):
    path = env.next_input_path("versions.jsonl")
    path.write_text(json.dumps(loader_line(batch(law_item()), next_build(env))) + "\n", encoding="utf-8")
    code, report, _ = _cli(env, ["load", "--pack", PACK, "--input", str(path)])
    assert code == 0 and report["stopped"] is None and len(report["version_ids"]) == 1
    assert env.scalar("SELECT channel FROM record_tx WHERE seq = 1") == "loader"
    old = env.next_input_path("versions.jsonl")
    old.write_text(json.dumps(loader_line(batch(law_item("law:L:2")), {"id": "old", "built_at": "2020-01-01T00:00Z"}))
                   + "\n", encoding="utf-8")
    code, report, _ = _cli(env, ["load", "--pack", PACK, "--input", str(old)])
    assert code == 1 and report["stopped"]["error"]["error"] == "version_build_stale"
    code, report, _ = _cli(env, ["load", "--pack", PACK, "--input", str(old), "--dry-run"])
    assert code == 1 and report["mode"] == "dry_run"
    code, out, _ = _cli(env, ["load", "--pack", PACK, "--input", str(env.d / "absent.jsonl")])
    assert code == 1 and out["error"] == "invalid_request"
    bad = env.next_input_path("versions.jsonl")
    bad.write_text("{not json\n", encoding="utf-8")
    code, out, _ = _cli(env, ["load", "--pack", PACK, "--input", str(bad)])
    assert code == 1 and (out["error"], out["line"]) == ("invalid_request", 1)
    fill = env.next_input_path("versions.jsonl")
    fill.write_text(json.dumps(loader_line(batch(law_item(body="v2")), next_build(env))) + "\n", encoding="utf-8")
    code, report, _ = _cli(env, ["load", "--pack", PACK, "--input", str(fill), "--fill-expected"])
    assert code == 0 and report["filled"] == 1
    assert report["batches"][0]["items"][0]["result"] == "corrected"


@pytest.fixture
def busy_write_lock(rest, monkeypatch):
    """별도 스레드가 실제 write.lock을 잡는다. 인증 토큰 발급은 그 전에 마친다."""
    import threading

    from opencrab import locking

    ready, release = threading.Event(), threading.Event()

    def hold():
        with locking.write_lock(purpose=SECRET):
            ready.set()
            release.wait(timeout=30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert ready.wait(timeout=10)
        monkeypatch.setattr(locking, "default_lock_wait_timeout", lambda: 0.05)
        yield
    finally:
        release.set()
        holder.join(timeout=10)
        assert not holder.is_alive()


@pytest.mark.parametrize("modern", [False, True], ids=["legacy", "modern"])
def test_mcp_transport_lock_timeout(env, busy_write_lock, caplog, modern):
    from opencrab.mcp.server import MCPServer

    params = {"name": "ontology_record_versions", "arguments": {"batch": batch(law_item())}}
    if modern:
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                           "io.modelcontextprotocol/clientCapabilities": {}}
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    with principal_scope(env.principal):
        result = MCPServer()._handle_raw(json.dumps(req))["result"]
    if modern:
        assert result["isError"] is True
    out = json.loads(result["content"][0]["text"])
    assert out == {"error": "version_write_failed", "item": None, "version_id": None,
                   "detail": "version write failed (WriteLockBusyError: the write did not start; send it again)"}
    assert env.scalar("SELECT last_seq FROM record_clock") == 0
    assert SECRET not in caplog.text and "Traceback" not in caplog.text and "write.lock" not in caplog.text
    # 기다린 시간은 도구의 오류 기록과 따로 남는다(#986).
    assert "write lock wait timed out: purpose=mcp tool: ontology_record_versions queued=0.0s locks=" in caplog.text


def test_rest_transport_lock_timeout(env, rest, busy_write_lock, caplog):
    from fastapi.testclient import TestClient

    client = TestClient(rest.api.app, raise_server_exceptions=False)
    response = client.post("/api/versions", json=batch(law_item()), headers=rest.headers)
    assert (response.status_code, response.headers["Retry-After"]) == (503, "5")
    assert response.json()["detail"] == {"error": "version_write_failed", "item": None, "version_id": None,
                                         "detail": "version write failed (WriteLockBusyError: the write did not start; send it again)"}
    assert env.scalar("SELECT last_seq FROM record_clock") == 0
    assert SECRET not in caplog.text and "Traceback" not in caplog.text and "write.lock" not in caplog.text


@pytest.mark.parametrize("cmd", ["record", "load"])
def test_cli_principal_failure_json(env, cmd, caplog):
    from click.testing import CliRunner

    from opencrab import cli

    args = ["versions", cmd, "--input", "-"]
    if cmd == "load":
        args += ["--pack", PACK]
    with mock.patch("opencrab.auth.require_local_principal", side_effect=ValueError(SECRET)):
        got = CliRunner().invoke(cli.main, args, input=json.dumps(batch(law_item())))
    assert got.exit_code == 1 and isinstance(got.exception, SystemExit)
    assert json.loads(got.stdout)["error"] == "version_write_failed"
    assert SECRET not in got.output + caplog.text
    assert env.scalar("SELECT last_seq FROM record_clock") == 0


def test_cli_loader_guard_json(env, monkeypatch, caplog):
    from click.testing import CliRunner

    from opencrab import cli

    monkeypatch.delenv("LOCAL_DATA_DIR")
    monkeypatch.setattr("opencrab.locking.lock_data_dir", lambda: str(env.d))
    stores = SimpleNamespace(graph=env.graph, vector=env.vec, doc=env.docs, sql=env.sql)
    with mock.patch.object(cli, "_versions_write_stores", return_value=stores) as factory, \
            mock.patch("opencrab.auth.require_local_principal", return_value=env.principal):
        got = CliRunner().invoke(cli.main, ["versions", "load", "--input", "missing", "--pack", PACK])
    assert got.exit_code == 1 and json.loads(got.stdout)["error"] == "version_write_unavailable"
    assert "LOCAL_DATA_DIR" not in got.output + caplog.text
    factory.assert_not_called()
    assert env.scalar("SELECT last_seq FROM record_clock") == 0


def test_cli_load_embedding_missing_file_is_not_missing_input(env, monkeypatch, caplog):
    path = env.next_input_path("versions.jsonl")
    path.write_text(json.dumps(loader_line(batch(law_item()), next_build(env))) + "\n", encoding="utf-8")

    def fail(_texts):
        raise FileNotFoundError(SECRET)

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", fail)
    code, out, raw = _cli(env, ["load", "--pack", PACK, "--input", str(path)])
    assert code == 1 and out["error"] == "version_write_failed"
    assert SECRET not in raw + caplog.text and "FileNotFoundError" in out["detail"]
    assert env.loader_rows() == []


@pytest.mark.parametrize("cmd", ["record", "load"])
def test_cli_broken_user_table_returns_sanitized_json(env, cmd, caplog):
    from click.testing import CliRunner
    from sqlalchemy import create_engine

    from opencrab import cli

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (user_id TEXT, is_local INTEGER)")
    sql = SimpleNamespace(_engine=engine, available=True, close=engine.dispose)
    args = ["versions", cmd, "--input", "-"]
    if cmd == "load":
        args += ["--pack", PACK]
    with mock.patch("opencrab.stores.factory.make_auth_sql_store", return_value=sql):
        got = CliRunner().invoke(cli.main, args, input=json.dumps(batch(law_item())))
    assert got.exit_code == 1 and isinstance(got.exception, SystemExit)
    payload = json.loads(got.stdout)
    assert payload["error"] == "version_write_failed" and "OperationalError" in payload["detail"]
    assert "SELECT" not in got.output + caplog.text and "no such column" not in got.output + caplog.text
