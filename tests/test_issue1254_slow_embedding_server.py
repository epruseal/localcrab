"""#1254: 임베딩 서버가 늦으면 다음 서버에도 묻고, 기다리는 동안 낱말 검색을 먼저 한다.

서버는 사건(``threading.Event``)으로 멈추고 푸는 가짜다. 시간의 길이로 판정하지 않는다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from typing import Any

import pytest

from opencrab.ontology import leg_failure
from opencrab.ontology.leg_failure import LegFailedError
from opencrab.ontology.query import _EMBED_FALLBACK_WARNING, HybridQuery
from opencrab.ontology.reranker import Reranker
from opencrab.stores import _prepared_embeddings, resilient_embedding
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction, fallback_trace
from opencrab.versions.coords import ReadError
from tests._version_pg_env import PG_URL
from tests.test_issue1258_similarity import FAR, NEAR, OTHER, QUESTION, _Env, _shape
from tests.test_vector_store_parity import _drop_pg_table

WAIT = 30  # 사건을 기다리는 상한(초). 여기에 닿으면 시험은 실패다.
needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                               reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


# ───────────────────── 서버 여럿 ─────────────────────


class _Server:
    """``hold()``한 뒤에는 ``free``가 설 때까지 답하지 않는다. 답은 서버마다 다른 벡터다."""

    def __init__(self, mark: float, *, fail: bool = False) -> None:
        self.mark, self.fail = mark, fail
        self.calls: list[list[str]] = []
        self.asked, self.free = threading.Event(), threading.Event()
        self.free.set()

    def hold(self) -> _Server:
        self.free.clear()
        return self

    def __call__(self, input: list[str]) -> list[list[float]]:
        self.calls.append(list(input))
        self.asked.set()
        assert self.free.wait(WAIT)
        if self.fail:
            raise RuntimeError("server down")
        return [[self.mark, 0.0] for _ in input]


@pytest.fixture
def ask_soon(monkeypatch):
    """늦은 서버를 거의 기다리지 않게 한다. 돌려준 함수를 부르면 그 뒤의 답은 늦지 않은 것이 된다."""
    in_time = resilient_embedding._ASK_NEXT_AFTER
    monkeypatch.setattr(resilient_embedding, "_ASK_NEXT_AFTER", 0.01)
    return lambda: monkeypatch.setattr(resilient_embedding, "_ASK_NEXT_AFTER", in_time)


def _ask(chain: ResilientEmbeddingFunction, text: str) -> list[list[float]]:
    with resilient_embedding.question():
        return chain([text])


def _settle() -> None:
    """버린 요청의 스레드가 끝나기를 기다린다."""
    for thread in threading.enumerate():
        if thread.name in ("embedding-primary", "query-embedding"):
            thread.join(WAIT)
            assert not thread.is_alive()


def _counts(chain: ResilientEmbeddingFunction) -> tuple[Any, Any, Any]:
    usage = chain._usage.snapshot()
    return usage["primary_calls"], usage["primary_failures"], usage["fallback_calls"]


def test_a_slow_first_server_does_not_hold_the_answer_of_the_second(ask_soon):
    first, second, local = _Server(1).hold(), _Server(2), _Server(3)
    chain = ResilientEmbeddingFunction([first, second], local)
    with fallback_trace() as trace:
        assert _ask(chain, "질문") == [[2, 0.0]]
    assert first.calls == second.calls == [["질문"]] and local.calls == []
    assert not trace.last_from_fallback and _counts(chain) == (1, 0, 0)
    # 늦은 성공은 실패도 사용도 아니다.
    first.free.set()
    _settle()
    assert _counts(chain) == (1, 0, 0) and chain._failures == [0, 0]
    ask_soon()
    assert _ask(chain, "다음") == [[1, 0.0]] and second.calls == [["질문"]]


def test_a_late_success_ends_the_failures_of_its_server(ask_soon):
    now = [100.0]
    first, second = _Server(1, fail=True), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3), health_ttl=5, clock=lambda: now[0])
    _ask(chain, "하나")
    assert chain._failures == [1, 0]
    now[0] += 6
    first.fail = False
    first.hold()
    assert _ask(chain, "둘") == [[2, 0.0]] and chain._failures == [1, 0]
    first.free.set()
    _settle()
    assert chain._failures == [0, 0] and chain._unhealthy_until == [0, 0]


def test_a_late_error_makes_the_chain_skip_its_server(ask_soon):
    first, second = _Server(1, fail=True).hold(), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert _ask(chain, "질문") == [[2, 0.0]] and _counts(chain) == (1, 0, 0)
    first.free.set()
    _settle()
    assert _counts(chain) == (1, 1, 0) and chain._failures == [1, 0]
    assert _ask(chain, "다음") == [[2, 0.0]] and len(first.calls) == 1


def test_a_server_that_answers_in_time_is_the_only_one_asked():
    first, second = _Server(1), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert _ask(chain, "질문") == [[1, 0.0]]
    assert second.calls == [] and _counts(chain) == (1, 0, 0)


def test_an_error_asks_the_next_server_at_once():
    """실패한 서버 뒤에는 기다림이 없다. 여기서 기다리는 시간은 ``conftest``의 60초다."""
    first, second = _Server(1, fail=True), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    got: list[Any] = []
    asking = threading.Thread(target=lambda: got.append(_ask(chain, "질문")), daemon=True)
    asking.start()
    asking.join(WAIT)
    assert got == [[[2, 0.0]]] and _counts(chain) == (1, 1, 0)


@pytest.mark.parametrize("sooner", [0, 1])
def test_of_two_slow_servers_the_first_answer_counts(ask_soon, sooner):
    servers = [_Server(1).hold(), _Server(2).hold()]
    chain = ResilientEmbeddingFunction([*servers], _Server(3))
    got: list[Any] = []
    asking = threading.Thread(target=lambda: got.append(_ask(chain, "질문")), daemon=True)
    asking.start()
    assert all(server.asked.wait(WAIT) for server in servers)
    servers[sooner].free.set()
    asking.join(WAIT)
    assert got == [[[sooner + 1, 0.0]]] and _counts(chain) == (1, 0, 0)
    servers[1 - sooner].free.set()
    _settle()
    assert _counts(chain) == (1, 0, 0)


@pytest.mark.parametrize("sooner", [0, 1])
def test_the_fallback_answers_only_after_both_slow_servers_fail(ask_soon, sooner):
    servers, local = [_Server(1, fail=True).hold(), _Server(2, fail=True).hold()], _Server(3)
    chain = ResilientEmbeddingFunction([*servers], local)
    got: list[Any] = []

    def ask() -> None:
        with fallback_trace() as trace:
            got.append(_ask(chain, "질문"))
        got.append(trace.last_from_fallback)

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    assert all(server.asked.wait(WAIT) for server in servers)
    time.sleep(0.1)  # 두 요청을 모두 보낸 뒤의 기다림에 들어간다
    servers[sooner].free.set()
    asking.join(0.05)
    assert asking.is_alive() and local.calls == []
    servers[1 - sooner].free.set()
    asking.join(WAIT)
    assert got == [[[3, 0.0]], True] and _counts(chain) == (0, 2, 1) and chain._failures == [1, 1]


def test_a_skipped_server_is_not_asked_when_the_first_is_slow(ask_soon):
    first, second, third = _Server(1), _Server(2), _Server(3)
    chain = ResilientEmbeddingFunction([first, second, third], _Server(4))
    chain._mark_unhealthy(1, "", 0)
    first.hold()
    assert _ask(chain, "질문") == [[3, 0.0]] and second.calls == []
    first.free.set()
    _settle()


def test_a_retry_past_the_budget_keeps_its_turn_for_the_next_call(ask_soon):
    """예산을 넘긴 재시도 대상은 이번에 묻지 않고, 다음 호출의 첫 차례다(#581)."""
    first, second, third = _Server(1).hold(), _Server(2), _Server(3)
    chain = ResilientEmbeddingFunction([first, second, third], _Server(4), health_ttl=0, attempt_budget=0.001)
    chain._mark_unhealthy(1, "", 0)
    assert _ask(chain, "질문") == [[3, 0.0]] and second.calls == []
    ask_soon()
    assert _ask(chain, "다음") == [[2, 0.0]] and len(first.calls) == 1
    first.free.set()
    _settle()


@pytest.mark.parametrize("clock", [time.monotonic, lambda: 100.0], ids=["running clock", "stopped clock"])
def test_questions_that_waited_for_one_outage_count_it_once(ask_soon, clock):
    """질문 셋이 멈춘 서버를 함께 기다리다 실패해도 장애는 하나다. 그 뒤에 보낸 요청의 실패는 더 센다."""
    first, second = _Server(1, fail=True).hold(), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3), clock=clock)
    for text in ("하나", "둘", "셋"):
        assert _ask(chain, text) == [[2, 0.0]]
    first.free.set()
    _settle()
    assert len(first.calls) == 3 and chain._failures == [1, 0] and _counts(chain) == (3, 3, 0)
    chain.retry_now()
    assert _ask(chain, "넷") == [[2, 0.0]]
    _settle()
    assert chain._failures == [2, 0]


@pytest.mark.parametrize("refused", [1, 2])
def test_a_question_is_asked_without_a_new_thread(ask_soon, monkeypatch, refused):
    """스레드를 만들 수 없으면 부른 스레드에서 묻는다. 이미 보낸 요청의 답도 쓴다."""
    start, started = threading.Thread.start, []

    def limited(self: threading.Thread) -> None:
        if self.name == "embedding-primary":
            started.append(self)
            if len(started) >= refused:
                raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", limited)
    first, second = _Server(1), _Server(2, fail=True)
    if refused == 2:
        first.hold()
        threading.Timer(0.2, first.free.set).start()
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert _ask(chain, "질문") == [[1, 0.0]]
    assert len(first.calls) == 1 and len(second.calls) == refused - 1 and _counts(chain)[2] == 0


def test_an_answer_that_is_here_ends_the_asking(ask_soon, monkeypatch):
    """둘째를 부른 스레드에서 묻는 동안 첫째의 실패와 둘째의 성공이 함께 왔다. 셋째에는 묻지 않는다."""
    start, started = threading.Thread.start, []

    def only_the_first(self: threading.Thread) -> None:
        if self.name == "embedding-primary":
            started.append(self)
            if len(started) > 1:
                raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", only_the_first)
    first, third = _Server(1, fail=True).hold(), _Server(3)

    def second(input: list[str]) -> list[list[float]]:
        first.free.set()
        _settle()
        return [[2, 0.0]]

    chain = ResilientEmbeddingFunction([first, second, third], _Server(4))
    assert _ask(chain, "질문") == [[2, 0.0]] and third.calls == [] and _counts(chain) == (1, 1, 0)


def test_a_cancellation_reaches_the_caller(ask_soon):
    """취소는 서버의 실패가 아니다. 다음 서버로 넘어가지 않고 부른 쪽에 닿는다."""
    ask_soon()
    second = _Server(2)
    chain = ResilientEmbeddingFunction([_raises(asyncio.CancelledError()), second], _Server(3))
    with pytest.raises(asyncio.CancelledError):
        _ask(chain, "질문")
    assert second.calls == [] and _counts(chain) == (0, 0, 0) and chain._failures == [0, 0]


@pytest.mark.parametrize("texts", [["하나"], ["하나", "둘"], ["긴 글 " * 4000]], ids=["one", "batch", "windows"])
def test_a_write_goes_to_one_server_at_a_time(ask_soon, texts):
    """질문이 아닌 요청은 첫 서버가 늦어도 다른 서버에 보내지 않고, 부른 스레드에서 보낸다. 글이 하나인 묶음도 같다."""
    asked_by: list[Any] = []

    class Here(_Server):
        def __call__(self, input: list[str]) -> list[list[float]]:
            asked_by.append(threading.current_thread())
            return super().__call__(input)

    first, second = Here(1).hold(), _Server(2)
    threading.Timer(0.2, first.free.set).start()
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert len(chain(texts)) == len(texts)
    assert len(first.calls) == 1 and second.calls == []
    assert asked_by == [threading.current_thread()]


def test_a_long_question_asks_the_next_server_too(ask_soon):
    first, second = _Server(1).hold(), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert len(_ask(chain, "긴 글 " * 4000)) == 1
    assert len(second.calls) == 1 and len(second.calls[0]) > 1
    first.free.set()
    _settle()


def test_a_late_success_ends_the_failure_of_another_request(ask_soon):
    """첫 요청이 늦는 동안 다음 요청이 실패해 건너뛰게 했다. 늦은 성공은 그 기한도 지운다(#581의 완료 순서)."""
    first, second = _Server(1).hold(), _Server(2)
    chain = ResilientEmbeddingFunction([first, second], _Server(3))
    assert _ask(chain, "하나") == [[2, 0.0]]
    chain._mark_unhealthy(0, "", 0)
    assert chain._failures == [1, 0] and chain._unhealthy_until[0] > 0
    first.free.set()
    _settle()
    assert chain._failures == [0, 0] and chain._unhealthy_until == [0, 0]
    ask_soon()
    assert _ask(chain, "둘") == [[1, 0.0]]


def test_one_server_is_asked_in_the_thread_of_the_caller(ask_soon):
    asked_by: list[Any] = []

    def server(input: list[str]) -> list[list[float]]:
        asked_by.append(threading.current_thread())
        return [[1.0] for _ in input]

    assert _ask(ResilientEmbeddingFunction(server, _Server(3)), "질문") == [[1.0]]
    assert asked_by == [threading.current_thread()]


# ───────────────────── 낱말 검색 먼저 ─────────────────────


@pytest.fixture(params=["sqlite-vec", "pg"])
def env(request, tmp_path):
    if request.param == "pg" and not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL is not set")
    e = _Env(tmp_path, request.param)
    e.add(*NEAR)
    e.add(*FAR, doc="both")
    e.add(*OTHER, doc="node")
    e.add("b0", "다른 팩의 이야기", 0.1, pack="b")
    yield e
    _settle()
    e.close()
    _drop_pg_table(e.vec) if request.param == "pg" else e.vec.close()


@pytest.fixture
def no_start(monkeypatch):
    """임베딩을 먼저 부르지 않는 제품의 답을 준다. 대조군이다."""
    def ask(env: _Env, **kw: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(_prepared_embeddings, "start", lambda *_: None)
            return env.ask(**kw)

    return ask


def _raises(error: BaseException) -> Any:
    def fail(*_: Any, **__: Any) -> Any:
        raise error

    return fail


@needs_fts
def test_the_word_searches_end_while_the_server_is_silent(env, monkeypatch):
    """서버는 두 낱말 검색이 끝난 뒤에야 답한다. 임베딩을 먼저 기다리는 질의는 이 답을 받지 못한다."""
    words, order = threading.Event(), []
    for name in ("_bm25_search_with_warnings", "_fts_search"):
        def watched(self: Any, *args: Any, _find: Any = getattr(HybridQuery, name), _name: str = name, **kw: Any) -> Any:
            out = _find(self, *args, **kw)
            order.append((_name, threading.current_thread()))
            if len(order) == 2:
                words.set()
            return out

        monkeypatch.setattr(HybridQuery, name, watched)
    expected = _shape(env.ask())
    words.clear()
    order.clear()
    answer, asked_by, tables = env.embed.__call__, [], []

    def silent(texts: list[str]) -> list[list[float]]:
        asked_by.append(threading.current_thread())
        tables.append(_prepared_embeddings._current.get())
        assert words.wait(WAIT)
        return answer(texts)

    monkeypatch.setattr(type(env.embed), "__call__", lambda _self, texts: silent(texts))
    got = env.ask()
    assert _shape(got) == expected and got.results
    here = threading.current_thread()
    assert order == [("_bm25_search_with_warnings", here), ("_fts_search", here)]
    assert len(asked_by) == 1 and asked_by[0] is not here and tables == [None]


@needs_fts
@pytest.mark.parametrize("kw", [
    {}, {"use_bm25": False}, {"use_fts": False}, {"use_bm25": False, "use_fts": False}, {"use_rerank": False},
    {"packs": ("a", "b"), "prefer_pack": True}, {"packs": ("a", "b")}, {"spaces": ["evidence"]}, {"limit": 0}, {"packs": ()},
], ids=str)
def test_the_answer_and_the_requests_are_those_without_the_early_request(env, no_start, kw):
    plain = no_start(env, **kw)
    asked = dict(env.embed.asked)
    got = env.ask(**kw)
    assert _shape(got) == _shape(plain) and dict(env.embed.asked) == asked


@needs_fts
@pytest.mark.parametrize("kw", [{}, {"packs": ("a", "b"), "prefer_pack": True}], ids=["one search", "two searches"])
def test_a_server_that_is_down_is_asked_as_often_as_before(env, no_start, kw):
    env.embed.broken = True
    plain = no_start(env, **kw)
    asked = dict(env.embed.asked)
    got = env.ask(**kw)
    assert _shape(got) == _shape(plain) and dict(env.embed.asked) == asked == {QUESTION: 2}
    assert got.results and leg_failure.VECTOR_FAILED in got.warnings


@needs_fts
def test_a_request_that_failed_once_is_repeated_for_the_second_try(env):
    """먼저 부른 요청만 실패하면 의미 검색의 재시도가 새로 요청해 답한다."""
    answer = env.embed
    calls: list[int] = []

    class Once:
        def __call__(self, texts: list[str]) -> list[list[float]]:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("busy")
            return answer(texts)

    env.vec._ef = Once()
    got = env.ask()
    assert len(calls) == 2 and leg_failure.VECTOR_FAILED not in got.warnings
    assert any("the initial search failed" in line for line in got.warnings)


@needs_fts
def test_the_lists_are_joined_in_the_old_order(env, monkeypatch):
    seen: list[list[str]] = []
    join = Reranker.rerank

    def watched(self: Any, query: str, lists: list[list[dict[str, Any]]], *args: Any, **kw: Any) -> Any:
        seen.append([one[0]["source"] for one in lists])
        return join(self, query, lists, *args, **kw)

    monkeypatch.setattr(Reranker, "rerank", watched)
    env.ask()
    assert seen == [["vector", "bm25", "keyword"]]


@needs_fts
def test_the_warnings_keep_the_old_order(env, monkeypatch):
    env.embed.broken = True
    monkeypatch.setattr(HybridQuery, "_fts_search", _raises(LegFailedError("fts: x")))
    find = HybridQuery._bm25_search_with_warnings
    monkeypatch.setattr(HybridQuery, "_bm25_search_with_warnings",
                        lambda self, *a, **kw: (find(self, *a, **kw)[0], ["bm25: x"]))
    assert env.ask().warnings[:3] == [leg_failure.VECTOR_FAILED, "bm25: x", "fts: x"]


@needs_fts
def test_all_three_searches_failed_is_an_error(env, monkeypatch):
    env.embed.broken = True
    monkeypatch.setattr(HybridQuery, "_fts_search", _raises(LegFailedError("fts: x")))
    with pytest.raises(ReadError):
        env.ask(use_bm25=False)


@needs_fts
def test_the_fallback_is_told_when_the_early_request_used_it(env):
    """폴백이 만든 벡터의 경고는 먼저 부른 스레드에서 질의로 옮겨진다. 원격이 답한 질의에는 없다."""
    remote = _Server(1, fail=True)
    env.vec._ef = ResilientEmbeddingFunction(remote, env.embed, health_ttl=0)
    assert env.ask().warnings.count(_EMBED_FALLBACK_WARNING) == 1
    env.vec._ef = ResilientEmbeddingFunction(env.embed, remote)
    assert _EMBED_FALLBACK_WARNING not in env.ask().warnings


@needs_fts
def test_an_error_of_a_word_search_leaves_the_request_behind(env, monkeypatch):
    """질의를 끝내는 예외는 서버의 답을 기다리지 않는다."""
    free, answer = threading.Event(), env.embed.__call__
    monkeypatch.setattr(type(env.embed), "__call__", lambda _self, texts: [free.wait(WAIT), answer(texts)][1])
    monkeypatch.setattr(HybridQuery, "_bm25_search_with_warnings", _raises(MemoryError()))
    try:
        with pytest.raises(MemoryError):
            env.ask()
        assert not free.is_set()
    finally:
        free.set()


@needs_fts
def test_nothing_is_asked_when_no_vector_search_will_run(env):
    env.ask(packs=())
    _settle()
    assert not env.embed.asked
    env.vec._available, before = False, env.vec._available
    env.ask()
    env.vec._available = before
    _settle()
    assert not env.embed.asked


@needs_fts
def test_an_open_table_with_the_vector_starts_no_request(env):
    with _prepared_embeddings.reused():
        env.vec._embed([QUESTION])
        env.ask()
        _settle()
        assert not env.embed.asked


@needs_fts
def test_a_table_that_repeats_no_request_starts_none(env):
    """쓰기의 표는 실패한 글을 다시 부르지 않고 앞의 예외를 올린다. 두 번째 검색도 같다."""
    env.embed.broken = True
    with _prepared_embeddings.request_scope("test"):
        _prepared_embeddings.prepare(env.vec, [[QUESTION]])
        assert leg_failure.VECTOR_FAILED in env.ask().warnings
        _settle()
        assert not env.embed.asked


def test_the_error_of_the_early_request_is_the_error_of_the_embedding(env):
    env.vec._ef = _raises(LookupError("busy"))
    with _prepared_embeddings.reused():
        _prepared_embeddings.start(env.vec, QUESTION)
        with pytest.raises(LookupError, match="busy"):
            env.vec._embed([QUESTION])


def test_the_early_request_gives_its_vector_only_to_the_waiting_query(env):
    """스레드가 질의의 문맥을 물려받아도 표에 직접 쓰지 않는다. 직접 쓰면 폴백 기록이 질의에 닿지 않는다."""
    env.vec._ef = ResilientEmbeddingFunction(_raises(RuntimeError("down")), env.embed)
    with _prepared_embeddings.reused(), fallback_trace() as trace:
        coming = _prepared_embeddings._Coming(env.vec, QUESTION)
        coming.run()  # 이 스레드의 문맥에서 돈다. 문맥을 물려받은 스레드와 같다
        assert _prepared_embeddings.known(env.vec, QUESTION) is None and not trace.last_from_fallback
        coming.join = lambda: None  # type: ignore[method-assign]
        assert coming.result() == env.embed([QUESTION]) and trace.last_from_fallback


@needs_fts
@pytest.mark.parametrize("at", ["make", "start"])
def test_a_query_without_a_new_thread_answers_the_same(env, monkeypatch, at):
    expected, start = _shape(env.ask()), threading.Thread.start

    def refused(self: threading.Thread) -> None:
        if self.name in ("query-embedding", "embedding-primary"):
            raise RuntimeError("can't start new thread")
        start(self)

    if at == "make":  # 데몬 스레드를 금한 하위 인터프리터는 만들 때 거부한다
        monkeypatch.setattr(_prepared_embeddings, "_Coming", _raises(RuntimeError("daemon threads are disabled")))
    else:
        monkeypatch.setattr(threading.Thread, "start", refused)
    assert _shape(env.ask()) == expected and env.embed.asked == {QUESTION: 1}


@needs_fts
def test_a_query_asks_the_second_server_and_a_write_does_not(env, ask_soon):
    """첫 서버가 답하지 않아도 질의는 둘째의 벡터로 답한다. 글 하나의 쓰기는 첫 서버를 기다린다."""
    expected, answer = _shape(env.ask()), env.embed
    first = _Server(0).hold()
    env.vec._ef = ResilientEmbeddingFunction([first, answer], _Server(0))
    assert _shape(env.ask()) == expected and answer.asked == {QUESTION: 1}
    answer.asked.clear()
    first.mark = 1.0
    threading.Timer(0.2, first.free.set).start()
    env.vec.upsert_texts(["새 글"], [{"pack_id": "a", "space": "evidence", "node_id": "new"}], ["new"])
    assert not answer.asked and first.calls[-1] == ["새 글"]


@needs_fts
def test_the_second_try_of_the_vector_search_asks_the_second_server_too(env, ask_soon, monkeypatch):
    find, calls = env.vec.query, []

    def fails_once(*args: Any, **kw: Any) -> Any:
        calls.append(find(*args, **kw))
        if len(calls) == 1:
            raise sqlite3.OperationalError
        return calls[-1]

    monkeypatch.setattr(env.vec, "query", fails_once)
    first, answer = _Server(0).hold(), env.embed
    env.vec._ef = chain = ResilientEmbeddingFunction([first, answer], _Server(0))
    assert env.ask().results and len(calls) == 2 and answer.asked == {QUESTION: 2}
    assert _counts(chain) == (2, 0, 0), "두 번 가운데 하나가 첫 서버의 실패를 기다렸다"
    first.free.set()


@needs_fts
def test_queries_at_the_same_time_keep_their_own_vector(env, monkeypatch):
    """두 질의의 임베딩이 함께 떠 있어도 각자 자기 벡터와 자기 기록을 받는다."""
    both, answer = threading.Barrier(2, timeout=WAIT), env.embed
    answer.cosine["다른 질문"] = 0.32

    class Remote:
        def __call__(self, texts: list[str]) -> list[list[float]]:
            both.wait()
            if texts == [QUESTION]:
                raise RuntimeError("down")
            return answer(texts)

    env.vec._ef = ResilientEmbeddingFunction(Remote(), answer)
    got: dict[str, Any] = {}

    def ask(question: str) -> None:
        got[question] = env.hybrid.query(question, pack_ids=["a"], limit=3, use_bm25=False, use_fts=False)

    threads = [threading.Thread(target=ask, args=(q,), daemon=True) for q in (QUESTION, "다른 질문")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert [r.node_id for r in got[QUESTION].results][0] == "near" and _EMBED_FALLBACK_WARNING in got[QUESTION].warnings
    assert [r.node_id for r in got["다른 질문"].results][0] == "far" and _EMBED_FALLBACK_WARNING not in got["다른 질문"].warnings
