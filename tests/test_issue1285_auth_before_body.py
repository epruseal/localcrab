"""#1285: REST도 본문을 읽기 전에 토큰을 확인하고, 두 앱은 상한을 넘는 본문을 끝까지 읽지 않는다.

실제 uvicorn에 본문을 덜 보낸다. 앱이 본문을 기다리면 답이 오지 않는다.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

import opencrab.auth as auth_mod
from apps.api import main as api
from opencrab.mcp import http_app as http_mod
from tests.test_mcp_auth_unavailable import _TOOLS_LIST, _exclusive_lock
from tests.test_mcp_auth_unavailable import env as mcp  # noqa: F401 -- fixture
from tests.test_rest_auth_unavailable import _route_cases
from tests.test_rest_auth_unavailable import env as rest  # noqa: F401 -- fixture

_WAIT = 20
_LIMIT = 32 * 1024 * 1024
_REFUSED = {"detail": "Invalid or missing bearer token."}


@contextlib.contextmanager
def _serve(app):
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", ws="none", log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _WAIT
        while not server.started:
            assert time.monotonic() < deadline and thread.is_alive()
            time.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(_WAIT)


@pytest.fixture(params=["rest", "mcp"])
def server(request):
    """(포트, 경로, 맞는 토큰). 두 앱을 차례로 띄운다."""
    env = request.getfixturevalue(request.param)
    app, path = (api.app, "/api/ingest") if request.param == "rest" else (http_mod.create_app(), "/mcp")
    with _serve(app) as port:
        yield port, path, env.secret


def _send(port, path, *parts, token=None, length=None, method="POST"):
    """머리와 준 조각만 보내고 답을 읽는다. ``length``가 없으면 길이를 알리지 않는 본문이다."""
    head = [f"{method} {path} HTTP/1.1", "host: localhost", "content-type: application/json", "connection: close"]
    head.append("transfer-encoding: chunked" if length is None else f"content-length: {length}")
    if token is not None:
        head.append(f"authorization: Bearer {token}")
    if length is None:
        parts = [b"%x\r\n%s\r\n" % (len(part), part) for part in parts]
    with contextlib.closing(socket.create_connection(("127.0.0.1", port), _WAIT)) as conn:
        conn.sendall("\r\n".join([*head, "", ""]).encode() + b"".join(parts[:1]))
        for part in parts[1:]:
            time.sleep(0.1)  # 앱이 조각을 따로 받게 한다
            conn.sendall(part)
        answer = b"".join(iter(lambda: conn.recv(65536), b""))
    top, _, body = answer.partition(b"\r\n\r\n")
    status, *headers = top.decode().lower().split("\r\n")
    return int(status.split()[1]), headers, json.loads(body or b"null")


@pytest.fixture
def lookups(monkeypatch):
    """REST가 토큰 저장소에 물은 토큰. 이벤트 루프를 막은 조회는 따로 표시한다."""
    asked, real = [], auth_mod.verify_token

    def verify(store, presented):
        try:
            asyncio.get_running_loop()
            asked.append("blocked the loop")
        except RuntimeError:
            asked.append(presented)
        return real(store, presented)

    monkeypatch.setattr(auth_mod, "verify_token", verify)
    return asked


# ---------------------------------------------------------------------------
# REST의 토큰이 먼저다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, "junk"])
def test_every_rest_route_refuses_a_bad_token_before_the_body(rest, lookups, caplog, token):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    cases = _route_cases()
    with _serve(api.app) as port:
        for method, path in cases:
            path = path.replace("{", "").replace("}", "")
            status, headers, body = _send(port, path, b'{"te', token=token, length=100, method=method)
            assert (status, body) == (401, _REFUSED), (method, path)
            assert "www-authenticate: bearer" in headers
    assert lookups == ([] if token is None else [token] * len(cases))
    # 요청마다 한 번 적는다. 첫 줄 뒤의 횟수는 다음 줄에 붙으려고 남는다.
    reason = "no_credential" if token is None else "unknown_token"
    assert [r.getMessage() for r in caplog.records if " token " in r.getMessage()] == [
        f"REST token refused ({reason}); answering 401"
    ]
    assert api._AUTH_LOG.seen[reason][1] == len(cases) - 1


def test_a_locked_token_store_answers_503_before_the_body(rest, lookups):  # noqa: F811
    with _serve(api.app) as port, _exclusive_lock(rest.db_path):
        status, headers, body = _send(port, "/api/ingest", b'{"te', token=rest.secret, length=100)
    assert (status, body) == (503, {"detail": "Authentication temporarily unavailable"})
    assert "retry-after: 5" in headers and "cache-control: no-store" in headers
    assert lookups == [rest.secret]


def test_a_good_token_is_looked_up_once_and_only_for_its_own_request(rest, lookups):  # noqa: F811
    with _serve(api.app) as port:
        assert _send(port, "/api/ingest", b"{" * 20, token=rest.secret, length=20)[0] == 422
        assert _send(port, "/api/manifest", token=rest.secret, length=0, method="GET")[0] == 200
        assert lookups == [rest.secret] * 2
        assert _send(port, "/api/manifest", length=0, method="GET")[::2] == (401, _REFUSED)
        assert _send(port, "/api/ingest", b"{" * 20, token="junk", length=20)[::2] == (401, _REFUSED)


def test_the_answer_of_one_request_never_serves_another(rest):  # noqa: F811
    """상태를 요청마다 복사하지 않는 서버에서도 앞 요청의 토큰이 다음 요청을 통과시키지 않는다."""
    shared = {}

    async def app(scope, receive, send):
        scope["state"] = shared
        await api.app(scope, receive, send)

    client = TestClient(app)
    assert client.get("/api/manifest", headers=rest.headers).status_code == 200
    assert client.get("/api/manifest").status_code == 401


# ---------------------------------------------------------------------------
# 두 앱의 본문 크기 상한
# ---------------------------------------------------------------------------


def _assert_too_large(answer, path, limit):
    status, headers, body = answer
    assert (status, body) == (413, {"detail": f"Request body is larger than {limit} bytes"})
    assert path != "/mcp" or "cache-control: no-store" in headers


def test_a_declared_length_over_the_limit_is_413_before_the_body(server):
    port, path, token = server
    _assert_too_large(_send(port, path, token=token, length=_LIMIT + 1), path, _LIMIT)
    assert _send(port, path, length=_LIMIT + 1)[0] == 401
    assert _send(port, path, token="junk", length=_LIMIT + 1)[0] == 401


def test_an_undeclared_length_is_counted_and_the_limit_itself_passes(server, monkeypatch):
    port, path, token = server
    monkeypatch.setattr(http_mod, "MAX_BODY_BYTES", 1000)
    good = json.dumps(_TOOLS_LIST).encode()
    allowed = 200 if path == "/mcp" else 422  # REST는 본문을 다 읽고 모델이 거부한다
    end = b""  # 길이 0인 마지막 조각
    _assert_too_large(_send(port, path, b" " * 600, b" " * 401, token=token), path, 1000)
    assert _send(port, path, good + b" " * (999 - len(good)), b" ", end, token=token)[0] == allowed
    assert _send(port, path, good.ljust(1000), token=token, length=1000)[0] == allowed
    assert _send(port, path, b" " * 1001)[0] == 401


def test_the_rest_of_a_large_body_is_dropped_and_the_connection_stays(server, monkeypatch):
    """보내는 중인 클라이언트가 연결 끊김 대신 413을 읽는다."""
    port, path, token = server
    monkeypatch.setattr(http_mod, "MAX_BODY_BYTES", 1000)
    size = 4 * 1024 * 1024  # 소켓 버퍼보다 크다
    head = f"POST {path} HTTP/1.1\r\nhost: localhost\r\nauthorization: Bearer {token}\r\ncontent-length: {size}\r\n\r\n"
    with contextlib.closing(socket.create_connection(("127.0.0.1", port), _WAIT)) as conn:
        conn.sendall(head.encode() + b" " * size)
        conn.sendall(b"GET /healthz HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\n\r\n")
        answers = b"".join(iter(lambda: conn.recv(65536), b""))
    assert re.findall(rb"HTTP/1\.1 (\d+) ", answers) == [b"413", b"200"]


def test_a_broken_mcp_body_is_still_a_parse_error(mcp):  # noqa: F811
    with _serve(http_mod.create_app()) as port:
        status, _, body = _send(port, "/mcp", b"{" * 20, token=mcp.secret, length=20)
    assert (status, body["error"]["code"]) == (400, -32700)
