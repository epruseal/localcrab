"""#1439: 임베딩 서버가 일부만 답할 때 틀린 벡터를 저장하거나 받을 수 있는 답을 버리지 않는다.

가짜 전송과 가짜 시계를 쓰고 실제 서버에 보내지 않는다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import json as json_
import queue
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from opencrab.stores import resilient_embedding as re_
from opencrab.stores._embedding_utils import EmbeddingAnswerError, LocalModelUnavailableError
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction, remote_only
from tests.test_issue1254_slow_embedding_server import WAIT, _ask, _Server, _settle
from tests.test_issue1428_dead_embedding_server import _in_background
from tests.test_llamacpp_embedding_windows import MARKERS, _words
from tests.test_llamacpp_embedding_windows import make as make  # 고정물
from tests.test_pack_repair_rows import NAMED, _apply_with, _embed, _lose_names, _plan
from tests.test_pack_repair_rows import single_registry as single_registry  # 고정물
from tests.test_pack_repair_rows import world as single  # noqa: F401  (고정물)
from tests.test_prepared_load import _chunk, _first_load, _node
from tests.test_prepared_load import world as loads_of  # noqa: F401  (고정물)

GOOD, OTHER, ZERO, NAN = [1.0, 0.0], [0.0, 1.0], [0.0, 0.0], [float("nan"), 1.0]


def _usage(chain: ResilientEmbeddingFunction) -> tuple[Any, ...]:
    """처리와 실패의 수. 앞의 둘은 원격, 뒤의 둘은 폴백이다."""
    seen = chain._usage.snapshot()
    return tuple(seen[key] for key in ("primary_calls", "primary_failures", "fallback_calls", "fallback_failures"))


def _no_model(_texts):
    raise LocalModelUnavailableError("no model", log_reason="llama_cpp_missing")


class _World:
    """HTTP 서버 여럿과 시계. 요청을 보내면 답이 올 때를 적어 두고, 기다리는 쪽이 그때로 시계를 옮긴다.

    서버는 ``(걸리는 시간, 답)``이나 연결 제한을 받아 그것을 돌려주는 함수다. 답이 예외이면 그 예외로 끝난다.
    """

    now = 100.0

    def __init__(self, monkeypatch, *servers: Any, local: Any = _no_model, timeout: float = 8.0) -> None:
        self.servers, self.sent = list(servers), []
        world = self

        class Thread:
            def __init__(self, *, target, args, **_kw):
                self.run = lambda: target(*args)

            def start(self):
                began = world.now
                self.run()
                world.now = began

        class Answers:
            def __init__(self):
                self.items = []

            def put(self, item):
                self.items.append((world.now, item))

            def get(self, timeout=None):
                self.items.sort(key=lambda each: each[0])
                if not self.items or (timeout is not None and self.items[0][0] > world.now + timeout):
                    assert timeout is not None, "올 답이 없는데 끝없이 기다린다"
                    world.now += timeout
                    raise queue.Empty
                at, item = self.items.pop(0)
                world.now = max(world.now, at)
                return item

        monkeypatch.setattr(re_, "threading", SimpleNamespace(Thread=Thread, Lock=threading.Lock, local=threading.local))
        monkeypatch.setattr(re_, "queue", SimpleNamespace(SimpleQueue=Answers, Empty=queue.Empty))
        monkeypatch.setattr(httpx, "post", self._post)
        monkeypatch.setattr(re_, "_ASK_NEXT_AFTER", 0.3)  # conftest가 늘려 둔 제품의 값
        self.chain = ResilientEmbeddingFunction(
            [OpenAIEmbeddingFunction(f"http://127.0.0.1:{k + 1}/v1", "m", dim=2, timeout=timeout) for k in range(len(servers))],
            local, clock=lambda: self.now, attempt_budget=2 * timeout)

    def _post(self, url, *, json, timeout, **_kw):
        index = int(url.split(":")[2].split("/")[0]) - 1
        self.sent.append((index, round(self.now - 100, 3), json["input"], round(timeout.connect, 3)))
        server = self.servers[index]
        took, answer = server(timeout.connect) if callable(server) else server
        self.now += took
        if isinstance(answer, Exception):
            raise answer
        vectors = [answer.get(text, GOOD) if isinstance(answer, dict) else answer for text in json["input"]]
        return httpx.Response(200, request=httpx.Request("POST", url),
                              content=json_.dumps({"data": [{"embedding": v} for v in vectors]}))

    def ask(self, text: str = "질문") -> tuple[Any, float]:
        """답이나 예외와 걸린 시간."""
        began = self.now
        try:
            got: Any = _ask(self.chain, text)
        except Exception as exc:  # noqa: BLE001 -- 시험이 예외를 본다.
            got = exc
        return got, round(self.now - began, 3)


def _dead(connect: float) -> tuple[float, Any]:
    return connect, httpx.ConnectTimeout("no answer")


def _refused(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://127.0.0.1/v1")
    return httpx.HTTPStatusError("no", request=request, response=httpx.Response(status, request=request))


# ───────────────────── 지금 되는 것 ─────────────────────


@pytest.mark.parametrize("count", [1, 2])
def test_one_bad_text_leaves_the_others_and_the_next_batch(monkeypatch, count):
    """글 하나에 늘 영벡터를 주는 서버. 그 글만 거부되고, 바로 뒤의 묶음은 같은 서버가 답한다."""
    w = _World(monkeypatch, *[(0.0, {"나쁨": ZERO})] * count)
    assert w.chain(["가", "나쁨", "다"]) == [GOOD, ZERO, GOOD]
    asked = len(w.sent)
    assert w.chain(["라", "마"]) == [GOOD, GOOD]
    assert [(index, texts) for index, _, texts, _ in w.sent[asked:]] == [(0, ["라", "마"])]
    assert w.chain._failures == [0] * count
    with remote_only():  # 한 건씩 다시 하는 수리
        assert [w.chain([text]) for text in ("가", "나쁨", "다")] == [[GOOD], [ZERO], [GOOD]]


@pytest.mark.parametrize("count", [1, 2])
def test_healthy_servers_get_one_request_for_each_question_and_batch(monkeypatch, count):
    w = _World(monkeypatch, *[(0.05, GOOD)] * count)
    assert w.ask() == ([GOOD], 0.05)
    assert w.chain([str(n) for n in range(33)]) == [GOOD] * 33
    assert [(index, len(texts), connect) for index, _, texts, connect in w.sent] == [(0, 1, 2), (0, 32, 2), (0, 1, 2)]
    assert _usage(w.chain) == (2, 0, 0, 0)


@pytest.mark.parametrize(("count", "after_five"), [(1, 0), (2, 0.3)])
def test_only_the_first_question_waits_for_dead_servers(monkeypatch, count, after_five):
    """#1428의 기준. 첫 질문은 연결 제한 안에, 그 뒤의 질문은 1초 안에 폴백으로 간다."""
    w = _World(monkeypatch, *[_dead] * count, local=lambda texts: [OTHER] * len(texts))
    waits = []
    for gap in (0, 5, 60, 130, 130, 300):
        w.now += gap
        answer, waited = w.ask()
        assert answer == [OTHER]
        waits.append(waited)
    assert waits == [2, after_five, *[pytest.approx(0.3 * count)] * 4]


# ───────────────────── 2: 줄어든 연결 제한 ─────────────────────


def _slow_connection(connect: float) -> tuple[float, Any]:
    return (1.8, GOOD) if connect >= 1.8 else _dead(connect)


def test_a_shortened_connection_is_not_an_outage(monkeypatch, caplog):
    """둘째 서버에 남은 1.7초로는 연결되지 않는다. 바로 뒤의 적재는 온전한 제한으로 물어 성공한다."""
    w = _World(monkeypatch, _dead, _slow_connection)
    answer, waited = w.ask()
    assert isinstance(answer, LocalModelUnavailableError) and waited == 2
    assert [connect for *_, connect in w.sent] == [2, 1.7]
    assert w.chain._failures == [1, 0] and _usage(w.chain)[1] == 2
    assert "임베딩 primary 실패 (primary[1])" not in caplog.text
    assert w.chain(["글"]) == [GOOD]
    assert w.sent[-1][0] == 1 and w.sent[-1][3] == 2


def test_a_question_asks_such_a_server_briefly_until_it_answers(monkeypatch):
    w = _World(monkeypatch, _dead, _slow_connection, local=lambda texts: [OTHER] * len(texts))
    assert w.ask() == ([OTHER], 2)
    assert w.ask() == ([OTHER], 0.3)  # 뒤에서 끝난 이 요청이 온전한 제한으로 성공한다.
    assert w.ask() == ([GOOD], 1.8)


def test_the_brief_wait_ends_after_a_while(monkeypatch):
    w = _World(monkeypatch, _dead, _slow_connection, local=lambda texts: [OTHER] * len(texts))
    w.ask()
    w.chain._unhealthy_until[0] = w.now + 10_000
    w.now += re_._FAILURE_MEMORY_SECONDS
    assert w.ask() == ([GOOD], 1.8)


def test_questions_in_a_row_do_not_wait_for_such_a_server(monkeypatch):
    """다른 질문이 그 서버를 확인하는 중이어도 짧게 기다린다. 확인이 장애로 끝나면 그 뒤는 장애의 규칙을 따른다."""
    w = _World(monkeypatch, _dead, _slow_connection, local=lambda texts: [OTHER] * len(texts))
    w.ask()
    w.chain._checking = {1}
    assert w.ask() == ([OTHER], 0.3)
    w = _World(monkeypatch, _dead, _dead, local=lambda texts: [OTHER] * len(texts))
    assert [w.ask()[1] for _ in range(3)] == [2, 0.3, 0]
    assert w.chain._failures == [1, 1] and w.chain._brief_until == [0, 0]


def test_an_outage_counted_in_the_meantime_is_not_made_brief(monkeypatch):
    """줄인 제한으로 물은 요청이 끝나기 전에 적재가 그 서버의 장애를 셌다. 늦은 답이 그 장애를 짧은 기다림으로 바꾸지 않는다."""
    def second(connect):
        w.chain._mark_unhealthy(1, "", w.chain._outages[1])
        return _dead(connect)

    w = _World(monkeypatch, _dead, second, local=lambda texts: [OTHER] * len(texts))
    w.ask()
    assert w.chain._failures == [1, 1] and w.chain._brief_until == [0, 0]


def test_a_forced_check_ends_the_brief_wait(monkeypatch):
    w = _World(monkeypatch, _dead, _slow_connection, local=lambda texts: [OTHER] * len(texts))
    w.ask()
    for primary, alive in zip(w.chain.remotes, (False, True), strict=True):
        primary.ping = lambda alive=alive: alive
    assert w.chain.force_check() and w.ask() == ([GOOD], 1.8)


def test_a_shorter_setting_is_still_an_outage(monkeypatch):
    """설정한 제한이 남은 예산보다 짧으면 줄인 것이 아니다."""
    w = _World(monkeypatch, _dead, _dead, timeout=1.0)
    w.ask()
    assert [connect for *_, connect in w.sent] == [1, 1] and w.chain._failures == [1, 1]


def test_an_error_other_than_the_connection_is_still_an_outage(monkeypatch):
    w = _World(monkeypatch, _dead, (0.1, _refused(503)))
    w.ask()
    assert w.chain._failures == [1, 1]


def test_the_full_limit_of_a_later_batch_is_an_outage(monkeypatch):
    """둘째 서버가 줄인 제한 안에 첫 묶음에 답하고, 다음 묶음에는 온전한 제한 안에도 연결하지 못했다."""
    w = _World(monkeypatch, _dead, lambda connect: (0.0, GOOD) if connect < 2 else _dead(connect), local=lambda texts: [OTHER] * len(texts))
    with re_.question():
        assert w.chain([f"글 {k}" for k in range(33)]) == [OTHER] * 33
    assert [round(limit, 1) for *_, limit in w.sent] == [2.0, 1.7, 2.0] and w.chain._failures == [1, 1]


# ───────────────────── 3, 4: 쓸 수 없는 벡터 ─────────────────────


@pytest.mark.parametrize("bad", [ZERO, NAN])
def test_only_the_bad_text_goes_to_the_next_server(monkeypatch, caplog, bad):
    w = _World(monkeypatch, (0.0, {"나쁨": bad}), (0.0, OTHER))
    assert w.chain(["가", "나쁨", "다"]) == [GOOD, OTHER, GOOD]
    assert [(index, texts) for index, _, texts, _ in w.sent] == [(0, ["가", "나쁨", "다"]), (1, ["나쁨"])]
    assert w.chain._failures == [0, 0] and _usage(w.chain) == (2, 0, 0, 0)
    assert "쓸 수 없는 벡터가 있다 (primary[0]): 글 3개 중 1개" in caplog.text and "나쁨" not in caplog.text


@pytest.mark.parametrize("ask", [lambda w: w.ask("나쁨")[0], lambda w: w.chain(["나쁨"])], ids=["question", "write"])
@pytest.mark.parametrize("count", [1, 2])
def test_the_local_model_gets_the_text_that_no_server_could_embed(monkeypatch, ask, count):
    w = _World(monkeypatch, *[(0.0, ZERO)] * count, local=lambda texts: [OTHER] * len(texts))
    with re_.fallback_trace() as trace:
        assert ask(w) == [OTHER]
    assert trace.last_from_fallback and _usage(w.chain) == (0, count, 1, 0) and w.chain._failures == [0] * count


def test_a_bad_answer_stays_when_the_local_model_gives_one_too(monkeypatch):
    """모두 나쁜 벡터를 주면 그 벡터를 돌려준다. 저장소가 그 행만 거부한다."""
    w = _World(monkeypatch, (0.0, {"나쁨": ZERO}), local=lambda texts: [ZERO] * len(texts))
    assert w.chain(["가", "나쁨"]) == [GOOD, ZERO]
    assert _usage(w.chain) == (1, 0, 0, 1)


def test_a_dead_server_after_a_bad_answer_does_not_lose_the_batch(monkeypatch, caplog):
    def broken(_texts):
        raise RuntimeError("원문")

    w = _World(monkeypatch, (0.0, {"나쁨": ZERO}), _dead, local=broken)
    assert w.chain(["가", "나쁨"]) == [GOOD, ZERO]
    assert w.chain._failures == [0, 1]
    assert "임베딩 폴백을 쓸 수 없다: RuntimeError" in caplog.text and "원문" not in caplog.text


@pytest.mark.parametrize("local", [lambda texts: [ZERO] * len(texts), _no_model], ids=["zero", "error"])
def test_a_bad_local_vector_waits_for_the_server_that_came_back(monkeypatch, local):
    """원격이 되살아나는 중이라 폴백을 먼저 불렀다. 폴백의 벡터를 쓸 수 없으면 원격의 답을 기다린다."""
    w = _World(monkeypatch, (0.0, _refused(503)), local=local)
    w.ask()
    w.servers[0] = (1.5, GOOD)
    w.now += 16
    with re_.fallback_trace() as trace:
        assert w.ask() == ([GOOD], 1.5)
    assert not trace.last_from_fallback and _usage(w.chain) == (1, 1, 0, 2)


LONG = "가" * 9000 + "나" * 9000


@pytest.mark.parametrize("ask", [lambda w: w.ask(LONG)[0], lambda w: w.chain([LONG])], ids=["question", "write"])
def test_a_bad_window_of_a_long_text_is_asked_again(monkeypatch, ask):
    w = _World(monkeypatch, (0.0, {"나" * 9000: ZERO}), (0.0, OTHER))
    [vector] = ask(w)
    assert vector == pytest.approx([0.5 ** 0.5, 0.5 ** 0.5])
    assert [texts for *_, texts, _ in w.sent] == [["가" * 9000, "나" * 9000], ["나" * 9000]]


def test_the_rest_of_a_long_text_does_not_stand_for_it(monkeypatch):
    w = _World(monkeypatch, (0.0, {"나" * 9000: ZERO}))
    assert w.chain([LONG, "다"]) == [ZERO, GOOD]


def test_a_late_answer_does_not_replace_a_good_window(monkeypatch):
    """둘째 서버가 [좋음, 나쁨]으로 먼저 답하고, 첫 서버가 [나쁨, 좋음]으로 늦게 답한다."""
    first, second = LONG[:9000], LONG[9000:]
    w = _World(monkeypatch, (1.0, {first: ZERO, second: OTHER}), (0.1, {first: GOOD, second: ZERO}))
    [vector] = w.ask(LONG)[0]
    assert vector == pytest.approx([0.5 ** 0.5, 0.5 ** 0.5]) and _usage(w.chain) == (2, 0, 0, 0)


def test_an_answer_that_gives_nothing_new_is_not_counted(monkeypatch):
    """늦은 답의 좋은 창은 이미 받은 것이다. 버린 답은 처리로 세지 않고, 폴백이 이어지는 것도 끝내지 않는다."""
    first, second = LONG[:9000], LONG[9000:]
    half = {second: ZERO}
    w = _World(monkeypatch, (1.0, half), (0.1, half), local=lambda texts: [OTHER] * len(texts))
    w.ask(LONG)
    assert _usage(w.chain) == (1, 0, 1, 0)

    w = _World(monkeypatch, (0.0, _refused(503)), local=lambda texts: [OTHER if text == first else ZERO for text in texts])
    w.ask(LONG)
    w.servers[0], w.now = (1.5, half), w.now + 16
    assert w.ask(LONG) == ([ZERO], 1.5)
    assert _usage(w.chain) == (0, 1, 2, 0) and w.chain._usage.snapshot()["fallback_since"] is not None


@pytest.mark.parametrize("value", [0.0, float("nan")])
def test_the_local_model_does_not_pool_a_bad_window(make, value):  # noqa: F811
    """로컬 모델이 스스로 나눈 창도 합치기 전에 본다."""
    local = make()
    text = f"{MARKERS[0]} {_words(40)} {MARKERS[2]}"
    local([text])
    whole = local._llm.create_embedding
    local._llm.create_embedding = lambda part: (
        {"data": [{"embedding": [value] * 4}]} if MARKERS[2] in part else whole(part))
    [vector] = local([text])
    assert not re_.usable_vector(vector)


def test_a_late_answer_without_a_usable_vector_is_a_failure(monkeypatch):
    """둘째 서버가 먼저 답해 버린 답도 센다. 늦은 예외와 같다. 늦은 정상 답은 세지 않는다."""
    for answer, failures in ((ZERO, 1), (OTHER, 0)):
        w = _World(monkeypatch, (1.0, answer), (0.1, GOOD))
        assert w.ask() == ([GOOD], 0.4)
        assert _usage(w.chain) == (1, failures, 0, 0) and w.chain._failures == [0, 0]


def test_a_bad_answer_ends_the_outage(monkeypatch):
    """나쁜 벡터를 준 서버도 답은 했다. 앞선 장애의 셈을 이어 가지 않는다."""
    w = _World(monkeypatch, (0.0, _refused(503)), local=lambda texts: [OTHER] * len(texts))
    w.chain(["가"])
    w.servers[0], w.now = (0.0, ZERO), w.now + 16
    assert w.chain(["나"]) == [OTHER] and w.chain._failures == [0]


# ───────────────────── 5: 다음 서버로 넘어갈 시각 ─────────────────────


def test_late_errors_do_not_move_the_next_request(monkeypatch):
    """0.57초마다 오는 503이 대기를 다시 시작하지 않으므로 여섯째 서버에 보낼 연결 예산이 남는다."""
    w = _World(monkeypatch, *[(0.57, _refused(503))] * 5, (0.1, GOOD), local=lambda texts: [OTHER] * len(texts))
    assert w.ask()[0] == [GOOD]
    assert [at for _, at, *_ in w.sent] == pytest.approx([0, 0.3, 0.6, 0.9, 1.2, 1.5])
    assert w.sent[-1][3] == pytest.approx(0.5)


def test_an_error_of_every_waiting_server_moves_on_at_once(monkeypatch):
    w = _World(monkeypatch, (0.1, _refused(503)), (0.1, GOOD))
    assert w.ask() == ([GOOD], 0.2)


# ───────────────────── 6: 거부 사유 ─────────────────────


@pytest.mark.parametrize("dimension_first", [False, True])
def test_each_question_tells_its_own_reason(monkeypatch, dimension_first):
    """한 질문에는 503, 다른 질문에는 차원 오류가 온다. 다음 질문은 그 장애를 처음 센 까닭을 말한다."""
    monkeypatch.setattr(re_, "_ASK_NEXT_AFTER", 0.01)
    refusal, down = "returned 3 dimensions", "server down"
    gates = {"차원": _Server(1).hold(), "멈춤": _Server(1).hold()}

    def remote(texts):
        gates[texts[0]](texts)
        raise EmbeddingAnswerError(refusal) if texts == ["차원"] else RuntimeError(down)

    both = threading.Barrier(2)

    def local(texts):
        if texts != ["다음"]:
            both.wait(WAIT)  # 두 실패를 모두 적은 뒤에 사유를 고른다.
        _no_model(texts)

    chain = ResilientEmbeddingFunction(remote, local)
    asked = {name: _in_background(lambda name=name: _ask(chain, name)) for name in gates}
    assert all(gate.asked.wait(WAIT) for gate in gates.values())
    first, second = ("차원", "멈춤") if dimension_first else ("멈춤", "차원")
    gates[first].free.set()
    for _ in range(int(WAIT / 0.01)):
        if chain._failures == [1]:
            break
        threading.Event().wait(0.01)
    gates[second].free.set()
    for thread, _ in asked.values():
        thread.join(WAIT)
    _settle()
    [ours], [theirs] = asked["차원"][1], asked["멈춤"][1]
    assert isinstance(ours, EmbeddingAnswerError) and refusal in str(ours)
    assert isinstance(theirs, LocalModelUnavailableError)
    with pytest.raises(EmbeddingAnswerError if dimension_first else LocalModelUnavailableError):
        _ask(chain, "다음")
    assert chain._failures == [1]


def test_a_skipped_server_tells_the_reason_of_that_skip():
    """건너뛰기로 정한 바로 뒤에 다른 요청이 새 장애의 사유를 적는다."""
    def stopped(_texts):
        raise RuntimeError("server down")

    chain = ResilientEmbeddingFunction(stopped, _no_model)
    with pytest.raises(LocalModelUnavailableError):
        chain(["가"])

    class Lock:
        left = 2  # 시작할 자리를 읽은 뒤와 건너뛸지 읽은 뒤

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.left -= 1
            if self.left == 0:
                chain._refused[0] = "새 장애"

    chain._state_lock = Lock()
    with pytest.raises(LocalModelUnavailableError):
        chain(["나"])
    assert chain._refused == ["새 장애"]


def test_a_server_left_out_by_a_budget_tells_its_last_reason(monkeypatch):
    """시도 예산이나 연결 예산으로 묻지 않은 서버가 앞서 답을 거부당했으면 그 까닭을 말한다."""
    now = [100.0]

    def slow(_texts):
        now[0] += 8
        raise TimeoutError

    def refused(_texts):
        raise EmbeddingAnswerError("returned 3 dimensions")

    chain = ResilientEmbeddingFunction([slow, slow, refused], _no_model, clock=lambda: now[0], attempt_budget=16)
    for _ in range(2):  # 둘째 호출은 앞의 둘이 예산을 다 쓴다.
        with pytest.raises(EmbeddingAnswerError, match="3 dimensions"):
            chain(["글"])
        now[0] += 60
    assert chain._failures == [2, 2, 1]

    w = _World(monkeypatch, *[_dead] * 7, (0.0, [1.0, 0.0, 0.0]))
    with pytest.raises(EmbeddingAnswerError, match="3 dimensions"):
        w.chain(["글"])
    for gap in (16, 700):  # 장애의 기억이 끝난 뒤에도 마지막 답은 거부였다.
        w.now += gap
        w.chain._resume = 0
        w.sent.clear()
        answer, _ = w.ask()
        assert isinstance(answer, EmbeddingAnswerError) and 7 not in [index for index, *_ in w.sent]


# ───────────────────── 저장소까지 ─────────────────────


@pytest.mark.parametrize("second", [False, True])
@pytest.mark.parametrize("incremental", [True, False])
def test_a_load_keeps_the_rows_next_to_a_bad_text(loads_of, incremental, second):  # noqa: F811
    """서버 하나이면 나쁜 글의 행만 거부하고, 둘째 서버가 답하면 모두 저장한다."""
    loads = loads_of()
    dep = loads.dep

    def faulty(texts):
        return [[0.0] * len(vector) if text == "본문 1" else vector for text, vector in zip(texts, dep.embedder(texts), strict=True)]

    dep.vec._ef = chain = ResilientEmbeddingFunction([faulty, dep.embedder] if second else faulty, _no_model)
    nodes, chunks = [_node(f"c{i}") for i in range(1, 4)], [_chunk(i) for i in range(1, 4)]
    _first_load(loads, nodes, chunks, incremental, True, {"c1", "c2", "c3"})
    assert set(loads.rows()["chunks"]) == ({"c1", "c2", "c3"} if second else {"c2", "c3"})
    assert set(chain._failures) == {0}


@pytest.mark.parametrize("second", [False, True])
def test_a_repair_fails_only_the_row_of_the_bad_text(single, monkeypatch, second):  # noqa: F811
    _lose_names(single, *NAMED)
    bad = NAMED[1]

    def faulty(texts):
        return [[0.0] * 4 if "가산 1" in text else _embed([text])[0] for text in texts]

    chain = ResilientEmbeddingFunction([faulty, _embed] if second else faulty, _no_model)
    out = _apply_with(single, _plan(single), chain)
    assert out["failed"] == ([] if second else [{"id": bad, "reason": "unusable_vector"}])
    assert out["repaired"] == [node for node in NAMED if second or node != bad]
    assert set(chain._failures) == {0}


# ───────────────────── 벡터가 아닌 답(#1476) ─────────────────────


@pytest.mark.parametrize("bad", [None, [], [98765.25], [98765.25, 0.0, 0.0], [None, None], [98765.25, "비공개"], [10**400, 0]])
def test_only_the_text_without_a_vector_goes_to_the_next_server(monkeypatch, caplog, bad):
    """같은 글이 두 번 있어도 그 자리만 다음 서버와 폴백에 간다. 답한 서버는 쉬지 않는다."""
    local = []

    def fallback(texts):
        local.append(texts)
        return [OTHER] * len(texts)

    w = _World(monkeypatch, (0.0, {"비공개": bad}), (0.0, ZERO), local=fallback)
    texts = ["가", "비공개", "가", "다"]
    assert w.chain(texts) == [GOOD, OTHER, GOOD, GOOD]
    assert [(index, group) for index, _, group, _ in w.sent] == [(0, texts), (1, ["비공개"])]
    assert local == [["비공개"]] and w.chain._failures == [0, 0]
    assert "글 4개 중 1개" in caplog.text
    assert "비공개" not in caplog.text and "98765.25" not in caplog.text


@pytest.mark.parametrize("nothing", [None, [], [None, None]])
def test_an_answer_without_a_vector_does_not_rest_the_server(monkeypatch, nothing):
    """노드처럼 글 하나만 물은 요청이다. 길이가 없는 답은 다른 모델이라는 증거가 아니다."""
    w = _World(monkeypatch, (0.0, {"나쁨": nothing}))
    assert w.chain(["나쁨"]) == [ZERO]
    assert w.chain(["가"]) == [GOOD]
    assert w.chain._failures == [0] and _usage(w.chain) == (1, 1, 0, 1)


@pytest.mark.parametrize("texts", [["비공개"], ["비공개", "빈"], ["비공개", "비공개", "없음"]])
def test_an_answer_of_another_length_only_rests_the_server(monkeypatch, caplog, texts):
    """길이가 있는 벡터가 모두 틀리면 다른 모델의 답이다(#1233). 글 하나뿐일 때도 그렇다."""
    w = _World(monkeypatch, (0.0, {"비공개": [98765.25], "빈": [], "없음": None}))
    for group in (texts, ["가"]):
        with pytest.raises(EmbeddingAnswerError, match="returned 1 dimensions, but EMBED_DIM is 2") as info:
            w.chain(group)
        for output in (str(info.value), repr(info.value), caplog.text):
            assert "비공개" not in output and "98765.25" not in output
    assert len(w.sent) == 1 and w.chain._failures == [1]
