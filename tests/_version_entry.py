"""판본 쓰기 입구 어댑터(#848, #808 계약 18절 U2).

U1 사례를 각 입구로 다시 실행하려고 ``VersionEnv.record``가 이 모듈을 거친다. 어댑터는 입구를 실제로
거친다. MCP는 ``dispatch_tool``, REST는 ``TestClient``와 bearer 토큰, CLI는 ``CliRunner``, 적재기는
``versions.jsonl`` 파일과 ``load_versions``다. 각 입구가 싣는 14절 오류 객체를 같은 예외로 되돌린다. 오류
이름은 바꾸지 않는다. 입구가 원문을 싣지 않는 예상 밖 실패는 ``EntryError``다.

바꾸는 것은 저장소 구성뿐이다. MCP의 ``_get_context``, REST의 ``app.state.context``, CLI의 저장소 생성과
로컬 principal 조회를 시험 저장소로 돌린다.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ENTRIES = ("direct", "mcp", "rest", "cli", "loader")
CHANNELS = {"direct": "loader", "mcp": "mcp", "rest": "rest", "cli": "cli", "loader": "loader"}
# 예상 밖 실패의 원문을 응답에 싣지 않는 입구.
MASKING_ENTRIES = frozenset({"mcp", "rest", "cli"})

_REPO = Path(__file__).resolve().parent.parent
_API: Any = None


class EntryError(RuntimeError):
    """입구가 ``version_write_failed``로 낸 예상 밖 실패. 원문 대신 입구의 문장을 담는다."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(str(payload.get("detail")))
        self.payload = payload


def api_module() -> Any:
    """``apps/api/main.py``를 한 번 읽는다. ``apps``는 패키지가 아니다."""
    global _API
    if _API is None:
        spec = importlib.util.spec_from_file_location("api_main_issue848_entry", _REPO / "apps" / "api" / "main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _API = module
    return _API


def raise_payload(payload: dict[str, Any]) -> None:
    """입구의 오류 객체를 직접 호출과 같은 예외로 올린다."""
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError
    from opencrab.stores._single_file import PackWriteRejectedError
    from opencrab.versions.entry import PACK_NOT_FOUND, PACK_NOT_WRITABLE
    from opencrab.versions.errors import VersionWriteError

    error = payload.get("error")
    if error == PACK_NOT_FOUND:
        raise PackNotFoundError(error)
    if error == PACK_NOT_WRITABLE:
        raise PackForbiddenError(error)
    if error == "pack_write_rejected":
        raise PackWriteRejectedError(str(payload.get("detail")))
    if error == "version_write_failed":
        raise EntryError(payload)
    exc = VersionWriteError(str(error), item=payload.get("item"), version_id=payload.get("version_id"),
                            detail=str(payload.get("detail") or ""), state=payload.get("state"))
    exc.entry_payload = payload  # type: ignore[attr-defined]
    raise exc


def _mcp(env: Any, batch: Any) -> dict[str, Any]:
    from opencrab.auth import principal_scope
    from opencrab.mcp import tools

    context = {"graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql, "hybrid": None}
    with mock.patch.object(tools, "_get_context", lambda: context), principal_scope(env.principal):
        out = tools.dispatch_tool("ontology_record_versions", {"batch": batch})
    if "error" in out:
        raise_payload(out)
    return out


def _rest(env: Any, batch: Any) -> dict[str, Any]:
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token
    from opencrab.config import get_settings

    api = api_module()
    if getattr(env, "_rest_token", None) is None:
        env._rest_token = issue_token(env.sql, env.user_id, "issue848-entry")[1]
    api.app.state.context = api.ApiContext(settings=get_settings(), graph=env.graph, vector=env.vec,
                                           docs=env.docs, sql=env.sql, hybrid=None, impact=None)
    client = TestClient(api.app, raise_server_exceptions=True)
    resp = client.post("/api/versions", json=batch, headers={"Authorization": f"Bearer {env._rest_token}"})
    body = resp.json()
    if resp.status_code == 200:
        return body
    detail = body.get("detail")
    payload = detail if isinstance(detail, dict) else {"error": detail}
    payload = {**payload, "http_status": resp.status_code}
    raise_payload(payload)
    raise AssertionError("unreachable")


def _cli(env: Any, batch: Any) -> dict[str, Any]:
    from click.testing import CliRunner

    from opencrab import cli

    path = env.next_input_path("batch.json")
    path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    stores = SimpleNamespace(graph=env.graph, vector=env.vec, doc=env.docs, sql=env.sql)
    with mock.patch.object(cli, "_versions_write_stores", lambda *, embeds: stores), \
            mock.patch("opencrab.auth.require_local_principal", lambda: env.principal):
        got = CliRunner().invoke(cli.main, ["versions", "record", "--input", str(path)])
    if got.exception is not None and not isinstance(got.exception, SystemExit):
        raise got.exception
    out = json.loads(got.output.strip().splitlines()[-1])
    if got.exit_code != 0:
        assert "error" in out, got.output
        raise_payload(out)
    return out


def loader_line(batch: Any, build: dict[str, str]) -> Any:
    """묶음을 적재기 줄로 바꾼다. ``pack_id``와 불리언 ``dry_run``은 적재기 인자가 된다.

    자료형이 틀린 ``dry_run``은 줄에 남겨 줄 모양 거부(``invalid_request``)로 확인한다.
    """
    if not isinstance(batch, dict):
        return batch
    line = {k: copy.deepcopy(v) for k, v in batch.items()
            if k != "pack_id" and not (k == "dry_run" and isinstance(v, bool))}
    return {"build": build, **line}


def next_build(env: Any) -> dict[str, str]:
    env._build_counter = getattr(env, "_build_counter", 0) + 1
    when = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=env._build_counter)
    return {"id": f"build-{env._build_counter}", "built_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _loader(env: Any, batch: Any) -> dict[str, Any]:
    from opencrab.auth import principal_scope
    from opencrab.pack.load_versions import load_versions

    path = env.next_input_path("versions.jsonl")
    path.write_text(json.dumps(loader_line(batch, next_build(env)), ensure_ascii=False) + "\n", encoding="utf-8")
    pack = batch.get("pack_id") if isinstance(batch, dict) else None
    dry_run = isinstance(batch, dict) and batch.get("dry_run") is True
    with principal_scope(env.principal):
        report = load_versions(pack, path, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql,
                               dry_run=dry_run)
    if report["stopped"] is not None:
        raise_payload(report["stopped"]["error"])
    assert len(report["batches"]) == 1, report
    out = dict(report["batches"][0])
    out.pop("line")
    return out


ADAPTERS = {"mcp": _mcp, "rest": _rest, "cli": _cli, "loader": _loader}


def generate_entry_tests(metafunc: Any) -> None:
    """``entry`` 고정물을 쓰는 시험을 입구마다 돌린다. 모듈의 ``DIRECT_ONLY``에 든 시험은 직접 호출만 돈다.

    입구와 무관한 사례(스키마, 기존 경로, 참조 탐침)가 ``DIRECT_ONLY``다. 시험 모듈이
    ``pytest_generate_tests = generate_entry_tests``로 쓴다.
    """
    if "entry" not in metafunc.fixturenames:
        return
    name = metafunc.function.__name__
    only = getattr(metafunc.module, "DIRECT_ONLY", frozenset())
    values = ("direct",) if name in only else ENTRIES
    metafunc.parametrize("entry", values)


def record(env: Any, batch: Any) -> dict[str, Any]:
    return ADAPTERS[env.entry](env, batch)
