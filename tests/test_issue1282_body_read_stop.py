"""#1282: 본문을 다 보내지 않은 요청이 서버의 정지를 늦추지 않는다.

앞부분은 실제 서버에 본문을 반만 보내고 SIGTERM을 보낸다. 뒷부분은 미들웨어를 직접 부른다.
"""
from __future__ import annotations

import asyncio
import contextlib
import socket
import time
import tomllib

import pytest
import uvicorn
from fastapi import Response
from packaging.requirements import Requirement

from apps.api import main as api
from opencrab.mcp import http_app as http_mod
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    _CLOSED,
    _WAIT,
    _node,
    clean_state,
    embedding,
    serve,
)
from tests.test_issue933_rest_shutdown import _CUT, _REPO_ROOT, _REST_ENTRY


@pytest.mark.parametrize(("name", "low", "floor"), [
    ("starlette", "0.38.2", "0.38.3"),  # HTTP 미들웨어가 두 겹이면 정지 때 503 대신 500을 보낸다.
    ("fastapi", "0.128.0", "0.128.1"),  # 토큰 앞뒤의 빈칸을 지우지 않아 맞는 토큰에 401로 답한다.
])
def test_the_floors_refuse_versions_with_a_different_answer(name, low, floor):
    """#1311: CI는 하한의 판을 돌리지 않으므로 하한을 되돌려도 다른 시험은 통과한다."""
    with (_REPO_ROOT / "pyproject.toml").open("rb") as source:
        dependencies = tomllib.load(source)["project"]["dependencies"]
    [found] = [req for req in map(Requirement, dependencies) if req.name.lower() == name]
    assert found.marker is None
    assert low not in found.specifier
    assert floor in found.specifier


@pytest.mark.parametrize(("app", "path", "timeout"), [
    ("cli", "/mcp", "20"), ("rest", "/mcp", "20"), ("rest", "/api/ingest", "20"),
    ("cli", "/mcp", "0.5"), ("rest", "/api/ingest", "0.5"),  # 유예보다 짧은 종료 시한
])
def test_half_a_body_does_not_delay_the_stop(serve, app, path, timeout):  # noqa: F811
    options = {"entry": _REST_ENTRY, "PYTHONPATH": str(_REPO_ROOT)} if app == "rest" else {}
    server = serve(MCP_HTTP_SHUTDOWN_TIMEOUT=timeout, **options)
    assert server.post(_node(0))[0] == 200  # 도구 저장소를 연다
    head = [f"POST {path} HTTP/1.1", "host: localhost", "content-type: application/json", "content-length: 100",
            f"authorization: Bearer {server.secret}"]
    with contextlib.closing(socket.create_connection(("127.0.0.1", server.port), _WAIT)) as conn:
        conn.sendall("\r\n".join([*head, "", '{"text"']).encode())
        time.sleep(1.0)  # 앱이 본문을 기다리기 시작한다
        seconds = server.stop()
        answer = b"".join(iter(lambda: conn.recv(65536), b"")).lower()

    log = server.text()
    assert seconds < 15, log[-3000:]
    assert answer.startswith(b"http/1.1 503 ") and b"\r\nretry-after: " in answer, answer
    assert b"\r\ncache-control: no-store\r\n" in answer
    assert _CUT not in log and "timeout graceful shutdown exceeded" not in log, log[-3000:]
    assert _CLOSED in log, log[-3000:]


def test_the_other_middlewares_see_the_503():
    for app in (http_mod.create_app(), api.app):
        assert app.user_middleware[-1].cls is http_mod.BodyReadRules


@pytest.mark.parametrize("name", ["cli", "rest"])
def test_a_complete_body_is_served_when_the_app_reads_it_after_the_grace(clean_state, monkeypatch, name):  # noqa: F811
    """토큰 확인이 유예 뒤에 끝난 요청이다. uvicorn과 앱의 미들웨어를 모두 지나서 읽는다."""
    app = http_mod.create_app() if name == "cli" else api.app
    bodies = []

    async def late(scope, receive, send):
        await asyncio.sleep(0.2)  # 서버가 본문을 다 받는다
        http_mod._begin_shutdown()
        bodies.append(await receive())
        await Response("done")(scope, receive, send)

    monkeypatch.setattr(http_mod, "_BODY_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(app, "router", late)
    monkeypatch.setattr(app, "middleware_stack", app.build_middleware_stack())

    async def run() -> bytes:
        server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", ws="none", log_config=None))
        serving = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        reader, writer = await asyncio.open_connection(*server.servers[0].sockets[0].getsockname())
        writer.write(b"POST /mcp HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\ncontent-length: 4\r\n\r\nbody")
        answer = await reader.read()
        writer.close()
        server.should_exit = True
        await serving
        return answer

    answer = asyncio.run(asyncio.wait_for(run(), _WAIT))
    assert answer.startswith(b"HTTP/1.1 200 "), answer
    assert bodies == [{"type": "http.request", "body": b"body", "more_body": False}]


# ---------------------------------------------------------------------------
# 미들웨어 둘만
# ---------------------------------------------------------------------------


@pytest.fixture
def grace(clean_state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(http_mod, "_BODY_GRACE_SECONDS", 0.3)


def _both(inner):
    return http_mod.EndBodyReadAtStop(http_mod.BodyReadRules(inner))


def _serve_one(receive, *, stop: bool = True):
    """본문을 끝까지 읽고 200으로 답하는 앱에 요청 하나를 보낸다."""
    sent, bodies = [], []

    async def inner(scope, receive, send):  # noqa: ARG001
        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": b"cut"})
                return
            body += message["body"]
            if not message["more_body"]:
                break
        bodies.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        sent.append(message)

    async def run() -> float:
        started = time.monotonic()
        if stop:
            http_mod._begin_shutdown()
        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        await asyncio.wait_for(_both(inner)(scope, receive, send), _WAIT)
        return time.monotonic() - started

    seconds = asyncio.run(run())
    return [m["status"] for m in sent if "status" in m], bodies, seconds


def _chunks(pause: float, count: int):
    left = iter(range(count))

    async def receive():
        await asyncio.sleep(pause)
        n = next(left)
        return {"type": "http.request", "body": b"x", "more_body": n < count - 1}

    return receive


def test_a_body_that_ends_within_the_grace_is_served(grace):
    assert _serve_one(_chunks(0.05, 3))[:2] == ([200], [b"xxx"])


def test_a_client_that_keeps_sending_small_parts_does_not_delay_the_stop(grace):
    """유예는 신호부터 잰다. 조각마다 다시 시작하지 않는다."""
    statuses, bodies, seconds = _serve_one(_chunks(0.005, 100_000))
    assert (statuses, bodies) == ([503], [])
    assert 0.3 <= seconds < 10


@pytest.mark.parametrize(("stop", "status"), [(True, 503), (False, 400)])
def test_a_read_that_the_server_ends_is_a_503_only_at_a_stop(grace, stop, status):
    """uvicorn 0.43과 0.44는 정지할 때 스스로 읽기를 끝낸다. 정지가 아니면 떠난 클라이언트다."""
    async def receive():
        return {"type": "http.disconnect"}

    assert _serve_one(receive, stop=stop)[0] == [status]


@pytest.mark.parametrize("pause", [0.35, 0.5])
def test_a_last_part_after_the_grace_is_too_late(grace, pause):
    statuses, bodies, seconds = _serve_one(_chunks(pause, 1))
    assert (statuses, bodies) == ([503], [])
    assert 0.3 <= seconds < pause + 5


def test_a_body_that_the_server_already_has_is_served_after_the_grace(grace, monkeypatch):
    monkeypatch.setattr(http_mod, "_BODY_GRACE_SECONDS", 0.0)

    async def receive():
        return {"type": "http.request", "body": b"x", "more_body": False}

    assert _serve_one(receive)[:2] == ([200], [b"x"])


def test_more_stop_signals_do_not_give_more_time(grace):
    async def receive():
        while True:
            await asyncio.sleep(0.1)
            http_mod._begin_shutdown()

    statuses, _, seconds = _serve_one(receive)
    assert statuses == [503] and seconds < 5


def test_a_signal_during_the_cleanup_of_a_cut_read_is_harmless(grace):
    errors = []

    async def receive():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _, context: errors.append(context))
        try:
            await asyncio.sleep(_WAIT)
        finally:
            http_mod._begin_shutdown()
            await asyncio.sleep(0.05)

    assert _serve_one(receive)[0] == [503]
    assert errors == []


def test_a_stop_reaches_a_read_that_waits(grace):
    """신호가 오기 전부터 기다리던 읽기다."""
    async def receive():
        asyncio.get_running_loop().call_later(0.1, http_mod._begin_shutdown)
        await asyncio.sleep(_WAIT * 2)

    statuses, _, seconds = _serve_one(receive, stop=False)
    assert statuses == [503] and 0.4 <= seconds < 5
    assert http_mod._body_reads == {}


def test_an_answer_that_started_before_the_cut_goes_on(grace):
    sent = []

    async def receive():
        await asyncio.sleep(_WAIT)

    async def inner(scope, receive, send):  # noqa: ARG001
        await send("start")
        assert await receive() == {"type": "http.disconnect"}
        await send("end")

    async def send(message):
        sent.append(message)

    async def run() -> None:
        http_mod._begin_shutdown()
        await _both(inner)({"type": "http", "headers": []}, receive, send)

    asyncio.run(run())
    assert sent == ["start", "end"]


def test_a_slow_body_is_read_to_its_end_without_a_stop(grace):
    assert _serve_one(_chunks(0.2, 3), stop=False)[:2] == ([200], [b"xxx"])


def test_a_request_whose_body_is_complete_keeps_its_own_wait(grace):
    """본문을 다 읽은 처리기가 기다리는 receive()는 연결 끊김을 보는 것이므로 끝내지 않는다."""
    calls = []

    async def receive():
        calls.append(time.monotonic())
        if len(calls) == 1:
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.sleep(0.6)
        return {"type": "http.disconnect"}

    async def inner(scope, receive, send):  # noqa: ARG001
        await receive()
        http_mod._begin_shutdown()
        assert await receive() == {"type": "http.disconnect"}
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def run():
        sent = []

        async def send(message):
            sent.append(message["status"])

        started = time.monotonic()
        await _both(inner)({"type": "http", "headers": []}, receive, send)
        return sent, time.monotonic() - started

    sent, seconds = asyncio.run(run())
    assert sent == [200] and seconds >= 0.6


@pytest.mark.parametrize("ended_by", ["cancel", "grace"])
def test_the_read_below_cleans_up_before_the_request_goes_on(grace, ended_by):
    steps = []

    async def receive():
        try:
            await asyncio.sleep(_WAIT)
        finally:
            await asyncio.sleep(0.05)
            steps.append("clean")

    async def inner(scope, receive, send):  # noqa: ARG001
        try:
            await receive()
        finally:
            steps.append("request")

    async def send(message):
        pass

    async def run() -> None:
        request = asyncio.create_task(_both(inner)({"type": "http", "headers": []}, receive, send))
        await asyncio.wait([request], timeout=0.05)
        if ended_by == "cancel":
            request.cancel()
        else:
            http_mod._begin_shutdown()
        await asyncio.wait([request])
        assert request.cancelled() is (ended_by == "cancel")

    asyncio.run(run())
    assert steps == ["clean", "request"]
    assert http_mod._body_reads == {}
