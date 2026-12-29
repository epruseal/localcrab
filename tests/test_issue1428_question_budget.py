"""#1428: 서버를 다시 확인하는 동안의 질문과 첫 연결의 시간 예산."""

from __future__ import annotations

import asyncio
import threading
from contextlib import nullcontext

import httpx
import pytest

from opencrab.stores import resilient_embedding as re_
from opencrab.stores._embedding_utils import EmbeddingAnswerError, LocalModelUnavailableError
from tests.test_issue1254_slow_embedding_server import WAIT, _ask, _counts, _Server, _settle
from tests.test_issue1428_dead_embedding_server import _Clock, _in_background, _remote


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setattr(re_, "_ASK_NEXT_AFTER", 0.02)


def test_second_question_waits_for_its_own_answer():
    first, second = _Server(1).hold(), _Server(2).hold()

    def remote(texts):
        return (first if texts == ["하나"] else second)(texts)

    chain = re_.ResilientEmbeddingFunction(remote, _Server(9), health_ttl=0)
    chain._mark_unhealthy(0, "", 0)
    try:
        assert _ask(chain, "하나") == [[9, 0.0]]
        assert first.asked.wait(WAIT)
        thread, got = _in_background(lambda: _ask(chain, "둘"))
        assert second.asked.wait(WAIT)
        thread.join(0.15)
        assert thread.is_alive()
        first.free.set()
        thread.join(0.1)
        assert thread.is_alive()
        second.free.set()
        thread.join(WAIT)
        assert got == [[[2, 0.0]]] and _counts(chain) == (1, 0, 1)
    finally:
        first.free.set()
        second.free.set()
        _settle()
    assert not chain._checking


@pytest.mark.parametrize("retry", [True, False])
def test_another_result_does_not_change_the_wait(retry):
    remote, local = _Server(1).hold(), _Server(9)
    chain = re_.ResilientEmbeddingFunction([remote, _Server(2)], local)
    chain._mark_unhealthy(1, "", 0)
    if retry:
        chain._mark_unhealthy(0, "", 0)
        chain.retry_now()
        chain._mark_unhealthy(1, "", 1)
    # 첫 요청을 시작한 뒤, 대기 여부를 보기 전에 다른 요청을 끝낸다.
    def ask(texts):
        if texts == ["다른 요청"]:
            return _Server(3, fail=not retry)(texts)
        chain._try(0, ["다른 요청"], [""])
        return remote(texts)

    chain._primaries[0] = ask
    thread, got = _in_background(lambda: _ask(chain, "질문"))
    try:
        assert remote.asked.wait(WAIT)
        if retry:
            assert local.asked.wait(2)
        else:
            thread.join(0.15)
            assert thread.is_alive() and not local.calls
    finally:
        remote.free.set()
        thread.join(WAIT)
        _settle()
    assert got == [[[9 if retry else 1, 0.0]]]


@pytest.mark.parametrize("refuse", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_check_ends_even_on_cancellation_or_thread_error(monkeypatch, refuse, cancel):
    def remote(texts):
        if cancel:
            raise asyncio.CancelledError
        raise httpx.ConnectTimeout("down")

    def no_thread(self):
        raise RuntimeError("no thread")

    if refuse:
        monkeypatch.setattr(threading.Thread, "start", no_thread)
    chain = re_.ResilientEmbeddingFunction(remote, _Server(9), health_ttl=0)
    chain._mark_unhealthy(0, "", 0)
    with pytest.raises(asyncio.CancelledError) if cancel else nullcontext():
        assert _ask(chain, "질문") == [[9, 0.0]]
    _settle()
    assert not chain._checking and chain._failures == [1 if cancel else 2]


def test_late_refusal_after_local_error():
    release = threading.Event()

    def remote(texts):
        assert release.wait(3)
        raise EmbeddingAnswerError("other model")

    def local(texts):
        release.set()
        raise LocalModelUnavailableError("no model")

    chain = re_.ResilientEmbeddingFunction(remote, local, health_ttl=0)
    chain._mark_unhealthy(0, "", 0)
    with pytest.raises(EmbeddingAnswerError, match="other model"):
        _ask(chain, "질문")
    counts = chain._usage.snapshot()
    assert counts["primary_failures"] == counts["fallback_failures"] == 1
    assert not chain._checking


@pytest.mark.parametrize(("gap", "expected"), [(599, True), (600, False), (601, False)])
def test_end_of_memory(monkeypatch, gap, expected):
    clock = _Clock()
    monkeypatch.setattr(re_, "_FAILURE_MEMORY_SECONDS", 600 / 20)
    chain = re_.ResilientEmbeddingFunction(_Server(1), _Server(9), clock=clock, health_ttl=15 / 20)
    chain._mark_unhealthy(0, "", 0)
    clock.now += (15 + gap) / 20
    assert chain._is_retry_target(0) is expected


def _pair(clock, timeout=8.0):
    return re_.ResilientEmbeddingFunction(
        [_remote("http://127.0.0.1:1", 8.0), _remote("http://127.0.0.1:2", timeout)], _Server(9), clock=clock,
    )


@pytest.mark.parametrize(("delay", "limit", "expected"), [(0.3, 8, 1.7), (0.3, 1, 1), (2, 8, None), (3, 8, None)])
def test_two_connections_share_the_first_two_seconds(monkeypatch, delay, limit, expected):
    clock = _Clock()
    chain = _pair(clock, limit)
    calls = []
    release = threading.Event()

    def post(url, *, timeout, **kw):
        calls.append((clock.now, timeout.connect, timeout.read))
        if len(calls) == 1:
            clock.now += delay
            if expected is not None:
                release.wait(3)
        else:
            release.set()
        raise httpx.ConnectTimeout("down")

    monkeypatch.setattr(httpx, "post", post)
    try:
        assert _ask(chain, "질문") == [[9, 0.0]]
    finally:
        release.set()
    assert calls[0] == (100, 2, 8)
    if expected is None:
        assert len(calls) == 1 and chain._failures == [1, 0] and _counts(chain) == (0, 1, 1)
    else:
        assert calls[1] == pytest.approx((100 + delay, expected, limit))
        assert max(start + timeout for start, timeout, _ in calls) == pytest.approx(102)


def test_limits_do_not_leak_to_other_questions_batches_writes_or_repairs(monkeypatch):
    clock = _Clock()
    chain = _pair(clock)
    chain.remotes[1]._batch = 1
    entered, release = threading.Event(), threading.Event()
    seen = []

    def post(url, *, timeout, json, **kw):
        text = json["input"][0]
        if ":1/" in url:
            clock.now += 0.3
            raise httpx.ConnectError("down")
        seen.append((text, round(timeout.connect, 3), timeout.read))
        if text == "하나":
            entered.set()
            assert release.wait(WAIT)
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [{"embedding": [1, 0]}]})

    monkeypatch.setattr(httpx, "post", post)

    def ask_first():
        with re_.question():
            return chain(["하나", "뒷묶음"])

    thread, got = _in_background(ask_first)
    try:
        assert entered.wait(WAIT)
        assert _ask(chain, "둘") == [[1, 0]]
        assert chain(["쓰기"]) == [[1, 0]]
        chain.retry_now()
        with re_.remote_only():
            assert _ask(chain, "수리") == [[1, 0]]
    finally:
        release.set()
        thread.join(WAIT)
    assert got == [[[1, 0], [1, 0]]]
    assert seen == [("하나", 1.7, 8), ("둘", 2, 8), ("쓰기", 2, 8), ("수리", 2, 8), ("뒷묶음", 2, 8)]
