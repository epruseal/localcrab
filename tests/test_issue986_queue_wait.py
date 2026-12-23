"""HTTP 서버의 줄에서 기다린 시간도 쓰기 잠금의 상한에 든다(#986).

시계는 ``tools.monotonic``만 앞당긴다. 줄에 넣은 시각은 진짜 시계로 적히므로, 앞당긴 만큼이 줄에서 기다린 시간이 된다.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from contextlib import contextmanager
from time import monotonic

import pytest

from opencrab import locking
from opencrab.config import get_settings
from opencrab.mcp import http_app, tools
from tests.test_analysis_reads_only import busy
from tests.test_http_app_offload import (  # noqa: F401 -- fixture
    _call,
    _post,
    _run,
    _text,
    _until,
    env,
)

ADVICE = "the write did not start; send it again"


@pytest.fixture
def limit(monkeypatch):
    """상한 60초. 서버의 다른 대기는 이 시계를 쓰지 않는다."""
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "60")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def skip(monkeypatch):
    """``skip(초)``는 도구 계층의 시계를 앞당긴다."""
    ahead = [0.0]
    monkeypatch.setattr(tools, "monotonic", lambda: monotonic() + ahead[0])

    def forward(seconds):
        ahead[0] += seconds

    return forward


@pytest.fixture
def lock_timeouts(monkeypatch):
    """``write.lock``에 넘긴 대기 시간을 차례로 적는다."""
    seen = []
    real = locking.write_lock

    @contextmanager
    def spy(*args, **kwargs):
        seen.append(kwargs["timeout"])
        with real(*args, **kwargs):
            yield

    monkeypatch.setattr(locking, "write_lock", spy)
    return seen


def waits(caplog):
    head = "write lock wait timed out: "
    return [r.getMessage().removeprefix(head) for r in caplog.records if r.getMessage().startswith(head)]


def write_behind(env, forward):  # noqa: F811
    """쓰기 스레드가 바쁠 때 쓰기 하나를 보내고, 줄에 선 뒤 시계를 앞당긴다."""
    release = threading.Event()

    async def scenario(client):
        http_app._pool("write").submit(release.wait, 30)
        try:
            write = asyncio.create_task(_post(client, env, _call("probe_w", {"tag": "b"})))
            await _until(lambda: env.submits("mcp-write") == 2, "the write in the queue")
            forward()
        finally:
            release.set()
        return await write

    return _run(scenario)


def test_the_time_in_the_queue_is_part_of_the_limit(env, limit, skip, lock_timeouts):  # noqa: F811
    response = write_behind(env, lambda: skip(50))
    assert _text(response) == {"tag": "b"}
    assert len(lock_timeouts) == 1 and 0 < lock_timeouts[0] <= 10


def test_a_write_past_the_limit_still_takes_a_free_lock(env, limit, skip, lock_timeouts):  # noqa: F811
    response = write_behind(env, lambda: skip(1000))
    assert _text(response) == {"tag": "b"}
    assert lock_timeouts == [0.0]


def test_a_write_past_the_limit_fails_at_once_and_the_log_has_both_waits(env, limit, skip, tmp_path, caplog):  # noqa: F811
    with busy(tmp_path):
        response = write_behind(env, lambda: skip(1000))
    assert env.state.order == []
    assert ADVICE in json.dumps(response.json()) and "queued" not in response.text
    [line] = waits(caplog)
    found = re.fullmatch(r"purpose=mcp tool: probe_w queued=(\d+)\.\ds locks=(\d+)\.\ds limit=60s", line)
    assert found and int(found[1]) >= 1000 and int(found[2]) < 60


def test_a_later_item_of_a_batch_counts_the_wait_for_the_items_before_it(env, limit, skip, lock_timeouts, monkeypatch):  # noqa: F811
    leave = env.state.leave_write
    monkeypatch.setattr(env.state, "leave_write", lambda tag: (leave(tag), skip(40)))

    async def scenario(client):
        return await _post(client, env, [_call("probe_w", {"tag": tag}, rid=i) for i, tag in enumerate("abc")])

    assert len(_run(scenario).json()) == 3
    first, second, third = lock_timeouts
    assert 20 < first <= 60 and 0 < second <= 20 and third == 0.0


# --- 도구 계층만 ------------------------------------------------------------------------------------


class Clock:
    def __init__(self, monkeypatch, lock_wait=0.0):
        self.now, self.timeouts = 100.0, []

        @contextmanager
        def lock(*_args, timeout, **_kwargs):
            self.timeouts.append(timeout)
            self.now += lock_wait
            yield

        monkeypatch.setattr(tools, "monotonic", lambda: self.now)
        monkeypatch.setattr(locking, "write_lock", lock)
        monkeypatch.setattr(locking, "default_lock_wait_timeout", lambda: 10.0)


@pytest.fixture
def queued():
    """시각 96에 줄에 선 요청."""
    token = tools.request_queued_at.set(96.0)
    yield
    tools.request_queued_at.reset(token)


def test_a_first_write_shares_one_limit_and_leaves_out_its_embedding(monkeypatch, queued):
    clock = Clock(monkeypatch, lock_wait=2.5)
    monkeypatch.setattr(tools, "_context", {})
    monkeypatch.setattr(tools, "_get_context", dict)

    def plan(context):
        context()
        clock.now += 1000  # 임베딩

    with tools._planned_write_lock("test", plan):
        pass
    assert clock.timeouts == [6.0, 3.5]


def test_a_write_outside_the_queue_keeps_the_whole_limit(monkeypatch):
    clock = Clock(monkeypatch)
    with tools._write_lock():
        pass
    with tools._planned_write_lock("test", lambda context: None):
        pass
    assert clock.timeouts == [10.0, 10.0]


def test_the_time_to_open_the_single_file_is_not_a_lock_wait(monkeypatch, queued, caplog):
    from opencrab.stores import factory

    clock = Clock(monkeypatch)

    @contextmanager
    def slow_open(_settings):
        clock.now += 1000
        yield

    @contextmanager
    def busy_lock(*_args, timeout, **_kwargs):
        clock.now += timeout
        raise locking.WriteLockBusyError("busy")
        yield

    monkeypatch.setattr(factory, "hold_single_file", slow_open)
    monkeypatch.setattr(locking, "write_lock", busy_lock)
    with pytest.raises(locking.WriteLockBusyError), tools._write_lock("a write"):
        pytest.fail("the write ran without the lock")
    assert waits(caplog) == ["purpose=a write queued=4.0s locks=6.0s limit=10s"]


def test_a_timeout_at_the_initialisation_lock_records_both_waits(monkeypatch, queued, caplog):
    clock = Clock(monkeypatch)

    class Busy:
        def acquire(self, timeout):
            clock.now += timeout
            return False

    monkeypatch.setattr(tools, "_context_init_lock", Busy())
    with pytest.raises(locking.WriteLockBusyError, match="initialisation lock"), tools._write_lock("a write"):
        pytest.fail("the write ran without the lock")
    assert waits(caplog) == ["purpose=a write queued=4.0s locks=6.0s limit=10s"]
    assert clock.timeouts == []


def test_the_second_wait_records_the_first_one_too(monkeypatch, queued, caplog):
    clock = Clock(monkeypatch)
    lock_waits = iter([2.0, None])

    @contextmanager
    def lock(*_args, timeout, **_kwargs):
        wait = next(lock_waits)
        clock.now += timeout if wait is None else wait
        if wait is None:
            raise locking.WriteLockBusyError("busy")
        yield

    monkeypatch.setattr(locking, "write_lock", lock)
    monkeypatch.setattr(tools, "_context", {})
    monkeypatch.setattr(tools, "_get_context", dict)
    with pytest.raises(locking.WriteLockBusyError, match="busy"):
        with tools._planned_write_lock("test", lambda context: context() and None):
            pytest.fail("the write ran without the lock")
    assert waits(caplog) == ["purpose=test queued=4.0s locks=6.0s limit=10s"]


def test_a_stop_and_an_error_of_the_write_itself_are_not_timeouts(monkeypatch, queued, caplog):
    Clock(monkeypatch)
    inside = locking.WriteLockBusyError("inside the write")
    with pytest.raises(locking.WriteLockBusyError) as caught, tools._write_lock():
        raise inside
    assert caught.value is inside

    stop = locking.WriteLockWaitCancelledError("the server is stopping")

    @contextmanager
    def cancelled(*_args, **_kwargs):
        raise stop
        yield

    monkeypatch.setattr(locking, "write_lock", cancelled)
    with pytest.raises(locking.WriteLockWaitCancelledError) as caught, tools._write_lock():
        pytest.fail("the write ran without the lock")
    assert caught.value is stop and waits(caplog) == []
    # 두 실패 모두 초기화 잠금을 놓았다.
    freed = []

    def take():
        freed.append(tools._context_init_lock.acquire(timeout=0))
        if freed[0]:
            tools._context_init_lock.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join(10)
    assert freed == [True]
