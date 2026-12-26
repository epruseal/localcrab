"""도구 호출마다 INFO 한 줄로 걸린 시간과 단계별 합을 남긴다(#573).

줄에는 등록된 도구 이름, 수와 시간, 도구가 답한 오류의 고정 이름(#1261)만 적는다. 질의, 팩 이름,
노드 id, 사용자와 예외 문장은 적지 않는다. 기록이 실패해도 호출의 답과 예외는 그대로다. 줄의 뜻은
``docs/observability-rules.md``의 "도구 호출의 경계"에 있다. 읽는 도구는
``scripts/tool_call_times.py``다.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.locking import LifetimeLockWaitCancelledError, WriteLockWaitCancelledError
from opencrab.observability.search_trace import active, observe

logger = logging.getLogger(__name__)

_numbers = itertools.count(1)
_CANCELLED = (
    KeyboardInterrupt, SystemExit, asyncio.CancelledError,
    WriteLockWaitCancelledError, LifetimeLockWaitCancelledError,
)
# 답에서 결과의 수를 셀 목록. 앞의 것을 먼저 쓴다.
_RESULT_LISTS = ("results", "nodes", "edges", "packs")


class PhaseTotals:
    """단계 이름마다 걸린 시간의 합과 횟수만 든다. 이벤트는 쌓지 않는다.

    ``search_trace.span``이 부르는 이름만 있다. 호출 하나의 단계는 모두 한 스레드에서
    돈다. 새 스레드는 관측기를 물려받지 않으므로 잠금이 없다.
    """

    def __init__(self) -> None:
        self.failed = False
        self.totals: dict[str, tuple[float, int]] = {}
        self._started: dict[int, float] = {}
        self._next = 0

    def allocate(self) -> int:
        self._next += 1
        return self._next

    def emit(self, kind: str, operation: str, **fields: Any) -> None:
        if kind == "start":
            self._started[fields["span_id"]] = time.perf_counter()
        elif kind == "end":
            seconds = time.perf_counter() - self._started.pop(fields["span_id"])
            total, count = self.totals.get(operation, (0.0, 0))
            self.totals[operation] = (total + seconds, count + 1)


def timed_call(
    tool: str, call: Callable[[], Any], *, classify: Callable[[BaseException], str | None] = lambda exc: None,
    answered: Sequence[BaseException] = (),
) -> Any:
    """``call``을 부르고 줄 하나를 남긴다. 답과 예외는 그대로 돌려준다.

    ``tool``은 고정된 이름이어야 한다. ``classify``는 입구마다 다른 예외의 ``status``를 정한다.
    None이면 취소는 ``cancelled``, 그 밖은 ``exception``이다. ``answered``는 ``call``이 오류 답으로 바꾼
    예외를 담는 목록이다. 그 가운데 취소가 있으면 답이 있어도 ``cancelled``다.
    """
    if not logger.isEnabledFor(logging.INFO):
        return call()
    number, at, started = next(_numbers), datetime.now(UTC), time.perf_counter()
    phases = PhaseTotals()
    result: Any = None
    status = "exception"
    try:
        # 하네스의 관측기가 걸려 있으면 그대로 둔다. 그때 줄에는 단계가 없다.
        with observe(phases) if active() is None else nullcontext():
            result = call()
        if any(isinstance(exc, _CANCELLED) for exc in answered):
            status = "cancelled"
        else:
            status = "tool_error" if isinstance(result, dict) and "error" in result else "ok"
        return result
    except BaseException as exc:
        status = classify(exc) or ("cancelled" if isinstance(exc, _CANCELLED) else "exception")
        raise
    finally:
        _write(number, tool, at, started, status, result, phases)


def _write(
    number: int, tool: str, at: datetime, started: float, status: str, result: Any, phases: PhaseTotals,
) -> None:
    try:
        seconds = time.perf_counter() - started
        answer = result if isinstance(result, dict) else {}
        found = next((answer[key] for key in _RESULT_LISTS if isinstance(answer.get(key), list)), None)
        warnings = answer.get("warnings")
        # 단계 하나라도 놓쳤으면 나머지의 합도 적지 않는다.
        totals = {} if phases.failed else phases.totals
        error = answer.get("error")
        # 새 칸은 ``tool_call`` 앞에 둔다. 앞 판의 읽는 도구는 뒤에 칸이 더 있는 줄을 읽지 못한다.
        name = f"error={error} " if isinstance(error, ErrorName) else ""
        logger.info(
            "%stool_call id=%d at=%s tool=%s seconds=%.3f status=%s results=%s warnings=%d phases=%s",
            name, number, at.strftime("%Y-%m-%dT%H:%M:%SZ"), tool, seconds, status,
            "-" if found is None else len(found), len(warnings) if isinstance(warnings, list) else 0,
            ",".join(f"{name}:{total:.3f}x{count}" for name, (total, count) in totals.items()) or "-",
        )
    except Exception:  # noqa: BLE001 -- 기록의 실패는 답과 원래 예외를 바꾸지 않는다.
        pass
