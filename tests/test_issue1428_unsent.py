"""#1428: 연결 예산을 다 쓴 뒤 보내지 못한 요청의 차례와 오류."""

import asyncio
import logging
import sqlite3
import threading

import httpx
import pytest

from opencrab.stores import resilient_embedding as re_
from opencrab.stores._embedding_utils import EmbeddingAnswerError, LocalModelUnavailableError
from tests.test_issue1254_slow_embedding_server import (  # noqa: F401
    _ask,
    _counts,
    _Server,
    env,
    needs_fts,
)
from tests.test_issue1428_dead_embedding_server import _Clock, _remote
from tests.test_issue1428_question_budget import _pair


def _sync(monkeypatch):
    def unavailable(self):
        raise RuntimeError("no thread")

    monkeypatch.setattr(threading.Thread, "start", unavailable)


@pytest.mark.parametrize("retry", [False, True])
def test_unsent_goes_first_next_time(monkeypatch, caplog, retry):
    clock = _Clock()
    chain = _pair(clock)
    if retry:
        chain._mark_unhealthy(1, "", 0)
        clock.now += 121
    _sync(monkeypatch)
    sent = []

    def post(url, *, timeout, **kw):
        sent.append(url)
        if ":1/" in url:
            clock.now += timeout.connect
            raise httpx.ConnectTimeout("down")
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [{"embedding": [1, 0]}]})

    monkeypatch.setattr(httpx, "post", post)
    with caplog.at_level(logging.INFO, logger=re_.__name__):
        assert _ask(chain, "첫째") == [[9, 0]]
    clock.now += 121
    assert _ask(chain, "둘째") == [[1, 0]]
    assert len(sent) == 2 and _counts(chain) == (1, 1, 1)
    assert "연결 예산" in caplog.text and "모든 primary 장애" not in caplog.text
    assert not chain._checking


def test_unsent_does_not_report_an_old_refusal(monkeypatch):
    clock = _Clock()
    chain = _pair(clock)
    _sync(monkeypatch)

    def post(url, *, timeout, json, **kw):
        if json["input"] == ["거부"]:
            raise EmbeddingAnswerError("old refusal")
        if json["input"] == ["성공"]:
            return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [{"embedding": [1, 0]}]})
        clock.now += timeout.connect
        raise httpx.ConnectTimeout("down")

    def unavailable(texts):
        raise LocalModelUnavailableError("no model")

    monkeypatch.setattr(httpx, "post", post)
    chain._fallback = unavailable
    assert chain._try(1, ["거부"], [""] * 2) is None
    clock.now += 121
    assert chain._try(1, ["성공"], [""] * 2) == [[1, 0]]
    with pytest.raises(LocalModelUnavailableError):
        _ask(chain, "질문")
    assert _counts(chain) == (0, 2, 0)


def test_cancelled_start_leaves_no_check(monkeypatch):
    def cancel(self):
        raise asyncio.CancelledError

    monkeypatch.setattr(threading.Thread, "start", cancel)
    chain = re_.ResilientEmbeddingFunction(_Server(1), _Server(2), health_ttl=0)
    chain._mark_unhealthy(0, "", 0)
    with pytest.raises(asyncio.CancelledError):
        _ask(chain, "질문")
    assert not chain._checking


@needs_fts
def test_store_retry_starts_a_new_embedding_call(env, monkeypatch):  # noqa: F811
    clock, limits = _Clock(), []
    find = env.vec.query
    attempts = []

    def fails_once(*args, **kwargs):
        attempts.append(find(*args, **kwargs))
        if len(attempts) == 1:
            clock.now += 3
            raise sqlite3.OperationalError
        return attempts[-1]

    def post(url, *, timeout, json, **kwargs):
        limits.append(timeout.connect)
        vector = env.embed(json["input"])[0]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [{"embedding": vector}]})

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(env.vec, "query", fails_once)
    env.vec._ef = re_.ResilientEmbeddingFunction([_remote("http://127.0.0.1:1", 8), _Server(2)], _Server(9), clock=clock)
    assert env.ask().results and len(attempts) == 2
    assert limits == [2, 2]
