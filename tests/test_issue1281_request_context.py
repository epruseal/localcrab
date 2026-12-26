"""#1281: 요청은 같은 연결의 앞 요청이 남긴 문맥 변수를 보지 않는다.

앞부분은 실제 서버에 요청 여럿을 한 연결로 보낸다. 뒷부분은 이 프로세스에서 두 앱을 직접 부른다.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import http.client
import json
import re
from pathlib import Path

import pytest

from apps.api import main as api
from opencrab.auth import Principal, current_principal, principal_scope
from opencrab.mcp import http_app as http_mod
from opencrab.mcp.tools import request_queued_at
from opencrab.observability import search_trace
from tests.test_issue932_http_shutdown import _WAIT, embedding, serve  # noqa: F401 -- fixtures

_REPO_ROOT = Path(__file__).resolve().parent.parent
_OTHER: contextvars.ContextVar[str | None] = contextvars.ContextVar("probe1281", default=None)


@pytest.mark.parametrize("app", ["cli", "rest"])
def test_no_request_starts_with_the_principal_of_an_earlier_one(serve, app):  # noqa: F811
    server = serve(entry=("-m", "tests._request_context_probe", app), PYTHONPATH=str(_REPO_ROOT))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    # uvicorn이 읽기를 멈췄다가 요청 안에서 다시 켤 만큼 큰 본문이다. 그때 요청의 문맥이 연결에 남는다.
    big = {**ping, "params": {"pad": "x" * 300_000}}
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=_WAIT)
    with contextlib.closing(conn):
        conn.connect()
        sock = conn.sock
        for _ in range(3):
            assert server.post(big, conn)[0] == 200
            conn.request("POST", "/mcp", json.dumps(ping), {"content-type": "application/json"})
            answer = conn.getresponse()
            answer.read()
            assert answer.status == 401
        assert conn.sock is sock  # 여섯 요청이 한 연결로 갔다
    seen = re.findall(r"probe1281 /mcp (\S+)", server.text())
    assert seen == ["unbound"] * 6


@pytest.fixture(params=["cli", "rest"])
def app(request, monkeypatch):
    app = http_mod.create_app() if request.param == "cli" else api.app

    def install(inner) -> None:
        monkeypatch.setattr(app, "middleware_stack", inner)

    return app, install


async def _call(app, path: str = "/mcp") -> None:
    scope = {"type": "http", "method": "GET", "path": path, "headers": [], "query_string": b""}
    await app(scope, None, None)


def test_the_app_starts_with_no_context_variable_of_the_server(app):
    app, install = app
    seen = {}

    async def inner(scope, receive, send):  # noqa: ARG001
        with contextlib.suppress(LookupError):
            seen["principal"] = current_principal()
        seen.update(
            queued=request_queued_at.get(), sink=search_trace._sink.get(), stack=search_trace._stack.get(),
            meta=search_trace._meta.get(), request=search_trace._request.get(), other=_OTHER.get(),
        )

    install(inner)

    async def run() -> None:
        with principal_scope(Principal(user_id="u-earlier", is_local=False, disabled=False)):
            request_queued_at.set(1.0)
            search_trace._sink.set(object())
            search_trace._stack.set((1,))
            search_trace._meta.set({"tool": "earlier"})
            search_trace._request.set(7)
            _OTHER.set("earlier")
            await _call(app)
            assert current_principal().user_id == "u-earlier"  # 부른 쪽의 문맥은 그대로다

    asyncio.run(run())
    assert seen == {"queued": None, "sink": None, "stack": (), "meta": {}, "request": None, "other": None}


def test_a_value_of_the_request_reaches_neither_the_server_nor_the_next_request(app):
    app, install = app
    seen: list[str | None] = []

    async def inner(scope, receive, send):  # noqa: ARG001
        seen.append(_OTHER.get())
        _OTHER.set("this request")

    install(inner)

    async def run() -> None:
        await _call(app)
        await _call(app)
        seen.append(_OTHER.get())

    asyncio.run(run())
    assert seen == [None, None, None]


@pytest.mark.parametrize("cancelled_by", ["server", "end of the loop"])
def test_a_cancelled_request_ends_only_after_its_own_cleanup(app, cancelled_by):
    app, install = app
    steps: list[str] = []

    async def inner(scope, receive, send):  # noqa: ARG001
        steps.append("start")
        try:
            await asyncio.sleep(_WAIT)
        except asyncio.CancelledError:
            steps.append("cancelled")
            await asyncio.sleep(0.05)
            steps.append("clean")
            raise

    install(inner)

    async def run() -> None:
        request = asyncio.create_task(_call(app))
        await asyncio.wait([request], timeout=0.05)  # 요청은 끝나지 않고 기다린다
        assert steps == ["start"]
        request.add_done_callback(lambda task: steps.append("ended" if task.cancelled() else "wrong end"))
        if cancelled_by == "server":
            request.cancel()
            await asyncio.wait([request])

    asyncio.run(run())  # 끝나면서 남은 작업을 모두 취소한다
    assert steps == ["start", "cancelled", "clean", "ended"]


@pytest.mark.parametrize("kind", [RuntimeError, SystemExit, KeyboardInterrupt])
def test_an_error_of_the_request_reaches_the_server_and_not_the_loop(app, kind):
    app, install = app
    error = kind("sentinel1281")

    async def inner(scope, receive, send):
        raise error

    install(inner)

    async def run() -> str:
        with pytest.raises(kind) as caught:
            await _call(app)
        assert caught.value is error
        await asyncio.sleep(0)
        return "the loop goes on"

    assert asyncio.run(run()) == "the loop goes on"
