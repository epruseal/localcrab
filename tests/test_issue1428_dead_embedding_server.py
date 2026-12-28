"""#1428: 질문은 꺼진 임베딩 서버를 기다리지 않는다.

가짜 서버는 사건으로 멈추고 푼다. 연결과 답의 제한 시간은 루프백의 실제 소켓으로 본다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
import pytest

from opencrab.ontology.query import _EMBED_FALLBACK_WARNING
from opencrab.stores import openai_embedding, resilient_embedding
from opencrab.stores._embedding_utils import EmbeddingAnswerError, LocalModelUnavailableError
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import (
    RemoteUnavailableError,
    ResilientEmbeddingFunction,
    fallback_trace,
)
from tests.test_issue1254_slow_embedding_server import (  # noqa: F401 -- ask_soon과 env는 fixture다.
    WAIT,
    _ask,
    _counts,
    _raises,
    _Server,
    _settle,
    ask_soon,
    env,
    needs_fts,
)


class _Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def _failed_once(count: int, local: Any) -> tuple[ResilientEmbeddingFunction, list[_Server], _Clock]:
    """한 번 실패한 뒤 건너뛸 기한이 지난 서버들이다. 다음 질문에는 답하지 않고 멈춘다."""
    clock = _Clock()
    servers = [_Server(k + 1, fail=True) for k in range(count)]
    chain = ResilientEmbeddingFunction([*servers], local, clock=clock)
    if isinstance(local, _Server):
        assert _ask(chain, "처음") == [[local.mark, 0.0]]
    else:
        with pytest.raises(Exception):  # noqa: B017 -- 폴백의 예외는 시험마다 다르다.
            _ask(chain, "처음")
    assert chain._failures == [1] * count
    clock.now += 16
    for server in servers:
        server.asked.clear()
        server.hold()
    return chain, servers, clock


def _in_background(ask: Any) -> tuple[threading.Thread, list[Any]]:
    got: list[Any] = []

    def run() -> None:
        try:
            got.append(ask())
        except BaseException as exc:  # noqa: BLE001 -- 시험이 예외를 본다.
            got.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, got


# ───────────────────── 최근에 실패한 서버 ─────────────────────


@pytest.mark.parametrize("count", [1, 2])
def test_a_question_does_not_wait_for_servers_that_failed_lately(ask_soon, count):  # noqa: F811
    local = _Server(9)
    chain, servers, clock = _failed_once(count, local)
    with fallback_trace() as trace:
        assert _ask(chain, "질문") == [[9, 0.0]]
    assert trace.last_from_fallback and all(server.asked.wait(WAIT) for server in servers)
    assert _counts(chain) == (0, count, 2) and chain._failures == [1] * count
    # 뒤에서 끝난 실패도 한 번 세고, 건너뛰는 간격은 두 배가 된다.
    for server in servers:
        server.free.set()
    _settle()
    assert _counts(chain) == (0, 2 * count, 2) and chain._failures == [2] * count
    assert chain._unhealthy_until == [clock.now + 30] * count
    assert _ask(chain, "건너뜀") == [[9, 0.0]] and [len(server.calls) for server in servers] == [2] * count


@pytest.mark.parametrize("count", [1, 2])
def test_the_question_after_the_return_uses_the_server(ask_soon, count):  # noqa: F811
    local = _Server(9)
    chain, servers, _clock = _failed_once(count, local)
    for server in servers:
        server.fail = False
    assert _ask(chain, "돌아온 뒤 첫 질문") == [[9, 0.0]]
    for server in servers:
        server.free.set()
    _settle()
    assert chain._failures == [0] * count and _counts(chain) == (0, count, 2)
    ask_soon()
    with fallback_trace() as trace:
        assert _ask(chain, "둘째 질문") == [[1, 0.0]]
    assert not trace.last_from_fallback and _counts(chain) == (1, count, 2)


@pytest.mark.parametrize("failed", [0, 1])
def test_a_slow_server_without_a_late_failure_is_waited_for(ask_soon, failed):  # noqa: F811
    """최근에 실패하지 않은 서버가 늦으면 모델을 올리는 중일 수 있다. 그 답을 기다린다(#1254)."""
    servers, local = [_Server(1).hold(), _Server(2).hold()], _Server(9)
    chain = ResilientEmbeddingFunction([*servers], local, health_ttl=0)
    chain._mark_unhealthy(failed, "", 0)
    asking, got = _in_background(lambda: _ask(chain, "질문"))
    assert all(server.asked.wait(WAIT) for server in servers)
    asking.join(0.2)
    assert asking.is_alive() and local.calls == []
    servers[1 - failed].free.set()
    asking.join(WAIT)
    assert got == [[[2 - failed, 0.0]]] and local.calls == []
    servers[failed].free.set()
    _settle()


def test_the_fallback_answers_when_only_the_server_that_failed_lately_is_left(ask_soon):  # noqa: F811
    first, second, local = _Server(1, fail=True).hold(), _Server(2).hold(), _Server(9)
    chain = ResilientEmbeddingFunction([first, second], local, health_ttl=0)
    chain._mark_unhealthy(1, "", 0)
    asking, got = _in_background(lambda: _ask(chain, "질문"))
    assert first.asked.wait(WAIT) and second.asked.wait(WAIT)
    first.free.set()
    asking.join(WAIT)
    assert got == [[[9, 0.0]]] and _counts(chain) == (0, 1, 1)
    second.free.set()
    _settle()


def test_questions_during_one_outage_count_it_once(ask_soon):  # noqa: F811
    chain, (server,), _clock = _failed_once(1, _Server(9))
    assert _ask(chain, "하나") == [[9, 0.0]]
    assert server.asked.wait(WAIT)
    # 계속 꺼져 있으면 확인 중에 들어온 질문은 자기 연결이 실패할 때까지 기다린다.
    pending = []
    try:
        for text in ("둘", "셋"):
            server.asked.clear()
            asking, got = _in_background(lambda text=text: _ask(chain, text))
            pending.append((asking, got))
            assert server.asked.wait(WAIT)
            asking.join(0.1)
            assert asking.is_alive()
    finally:
        server.free.set()
    for asking, got in pending:
        asking.join(WAIT)
        assert got == [[[9, 0.0]]]
    _settle()
    assert len(server.calls) == 4 and chain._failures == [2] and _counts(chain) == (0, 4, 4)


# ───────────────────── 폴백이 답하지 못할 때 ─────────────────────


@pytest.mark.parametrize("error", [LocalModelUnavailableError("no model"), RuntimeError("broken")], ids=["no model", "error"])
def test_the_late_answer_is_used_when_the_fallback_has_none(ask_soon, caplog, error):  # noqa: F811
    chain, (server,), _clock = _failed_once(1, _raises(error))
    server.fail = False
    caplog.clear()

    def ask() -> Any:
        with fallback_trace() as trace:
            trace.last_from_fallback = True
            return _ask(chain, "질문"), trace.last_from_fallback

    asking, got = _in_background(ask)
    assert server.asked.wait(WAIT)
    asking.join(0.2)
    assert asking.is_alive()
    server.free.set()
    asking.join(WAIT)
    assert got == [([[1, 0.0]], False)] and _counts(chain) == (1, 1, 0)
    assert "임베딩 폴백을 쓸 수 없다" not in caplog.text


def test_the_error_is_the_same_when_nobody_answers(ask_soon):  # noqa: F811
    missing = LocalModelUnavailableError("no model")
    chain, (server,), clock = _failed_once(1, _raises(missing))
    server.free.set()
    with pytest.raises(LocalModelUnavailableError) as caught:
        _ask(chain, "질문")
    assert caught.value is missing
    clock.now += 60
    chain._primaries[0] = _raises(EmbeddingAnswerError("the other model"))
    with pytest.raises(EmbeddingAnswerError, match="the other model"):
        _ask(chain, "질문")


# ───────────────────── 그대로인 것 ─────────────────────


@pytest.mark.parametrize("remote_only", [False, True], ids=["write", "remote only"])
def test_a_write_and_a_repair_wait_for_the_server(ask_soon, remote_only):  # noqa: F811
    local = _Server(9)
    chain, (server,), _clock = _failed_once(1, local)
    server.fail = False
    count = len(local.calls)

    def ask() -> Any:
        with resilient_embedding.remote_only() if remote_only else nullcontext():
            return _ask(chain, "글") if remote_only else chain(["글"])

    asking, got = _in_background(ask)
    assert server.asked.wait(WAIT)
    asking.join(0.2)
    assert asking.is_alive()
    server.free.set()
    asking.join(WAIT)
    assert got == [[[1, 0.0]]] and len(local.calls) == count


def test_a_repair_gets_its_error_when_the_server_fails(ask_soon):  # noqa: F811
    local = _Server(9)
    chain, (server,), _clock = _failed_once(1, local)
    server.free.set()
    with resilient_embedding.remote_only(), pytest.raises(RemoteUnavailableError):
        _ask(chain, "글")
    assert len(local.calls) == 1


# ───────────────────── 질의 ─────────────────────


@needs_fts
def test_a_query_tells_of_the_fallback_until_the_server_is_back(env, ask_soon):  # noqa: F811
    """질의는 임베딩을 다른 스레드에서 먼저 부른다. 폴백의 기록은 그 스레드에서 질의로 옮겨진다(#709)."""
    answer = env.embed
    remote = _Server(1, fail=True)
    chain = ResilientEmbeddingFunction(remote, lambda texts: answer(texts), health_ttl=0)
    env.vec._ef = chain
    plain = env.ask()
    assert plain.results and plain.warnings.count(_EMBED_FALLBACK_WARNING) == 1
    remote.hold()
    waited = env.ask()
    assert waited.warnings == plain.warnings and len(waited.results) == len(plain.results)
    assert _counts(chain) == (0, 1, 2)  # 멈춘 요청은 아직 끝나지 않았다.
    remote.free.set()
    _settle()
    chain._primaries[0] = lambda texts: answer(texts)
    ask_soon()
    assert _EMBED_FALLBACK_WARNING not in env.ask().warnings


# ───────────────────── 연결과 답의 제한 시간 ─────────────────────


@pytest.fixture
def full():
    """연결을 더 받지 않는 주소. 대기 줄을 채워 두어 새 연결 요청이 버려진다."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)
    held = [socket.socket() for _ in range(3)]
    try:
        for one in held:
            one.setblocking(False)
            one.connect_ex(listener.getsockname())
        with socket.socket() as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(listener.getsockname())
            except TimeoutError:
                pass
            except ConnectionRefusedError:
                pytest.skip("이 환경은 대기열이 차면 연결을 즉시 거부한다.")
            else:
                pytest.skip("이 환경에서는 대기열이 차지 않았다.")
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
    finally:
        for one in (*held, listener):
            one.close()


@pytest.fixture
def slow():
    """연결은 바로 받고 답은 0.8초 뒤에 하는 서버."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.8)
            body = json.dumps({"data": [{"index": 0, "embedding": [1.0, 0.0]}], "model": "m"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()


def _remote(base: str, timeout: float) -> OpenAIEmbeddingFunction:
    return OpenAIEmbeddingFunction(api_base=base, model="m", dim=2, timeout=timeout)


def test_a_server_that_takes_no_connection_is_left_soon(full, monkeypatch):
    monkeypatch.setattr(openai_embedding, "_CONNECT_SECONDS", 0.2, raising=False)
    start = time.monotonic()
    with pytest.raises(httpx.ConnectTimeout):
        _remote(full, 5.0)(["글"])
    assert time.monotonic() - start < 4


def test_an_answer_later_than_the_connection_limit_is_used(slow, monkeypatch):
    monkeypatch.setattr(openai_embedding, "_CONNECT_SECONDS", 0.2, raising=False)
    assert _remote(slow, WAIT)(["글"]) == [[1.0, 0.0]]
    with pytest.raises(httpx.ReadTimeout):
        _remote(slow, 0.3)(["글"])


@pytest.mark.parametrize(("timeout", "connect"), [(8.0, 2.0), (1.0, 1.0)])
def test_only_the_connection_has_the_shorter_limit(monkeypatch, timeout, connect):
    seen: list[httpx.Timeout] = []

    def post(*_: Any, timeout: Any, **__: Any) -> Any:
        seen.append(httpx.Timeout(timeout))
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(httpx.ConnectError):
        _remote("http://127.0.0.1:1/v1", timeout)(["글"])
    assert seen == [httpx.Timeout(timeout, connect=connect)]


def test_the_first_question_leaves_two_dead_servers_at_the_connection_limit(full, ask_soon, monkeypatch):  # noqa: F811
    monkeypatch.setattr(resilient_embedding, "_ASK_NEXT_AFTER", 0.3)
    local = _Server(9)
    chain = ResilientEmbeddingFunction([_remote(full, 5.0), _remote(full, 5.0)], local)
    post, calls = httpx.post, []

    def timed(*args, timeout, **kwargs):
        calls.append((time.monotonic(), timeout.connect, timeout.read))
        return post(*args, timeout=timeout, **kwargs)

    monkeypatch.setattr(httpx, "post", timed)
    start = time.monotonic()
    assert _ask(chain, "질문") == [[9, 0.0]]
    assert _counts(chain) == (0, 2, 1) and len(calls) == 2
    assert all(read == 5.0 for _, _, read in calls)
    assert 0 < calls[1][1] < calls[0][1] <= 2.0
    assert calls[1][0] + calls[1][1] == pytest.approx(calls[0][0] + calls[0][1], abs=0.1)
    print("연결 제한", calls[0][1], calls[1][1], "경과", time.monotonic() - start)
