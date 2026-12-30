"""쓰기 요청 하나가 write.lock을 잡기 전에 만든 임베딩을 잠금 안에서 꺼내 쓴다(#331, #934).

임베딩은 몇 초가 걸리고 저장소를 읽지 않는다. 잠금 안에서 만들면 그동안 다른 프로세스의 쓰기가 모두
기다린다. 그래서 요청의 입구가 표를 열고(``request_scope``) 쓸 글을 미리 임베딩한 뒤(``prepare``) 잠금을
잡는다. 쓰기 함수는 이 표를 모른다. 벡터 저장소의 ``_embed``가 표를 먼저 보고, 없는 글만 그 자리에서 만든다.
그래서 준비가 빗나가도 저장 결과는 같고, 잠금 안에서 만든 수만 기록에 남는다.

값은 글로만 정해진다. 같은 글은 한 번이라도 성공하면 그 벡터를 쓰고, 실패만 했으면 준비하는 동안 다음
차례에 다시 시도한다. 잠금 안에서는 실패한 글을 다시 시도하지 않고 준비할 때의 예외를 올린다. 쓰기 함수는
그 자리에서 임베딩이 실패한 것과 같게 처리한다.

팩 적재의 표는 다르다(#1058). 글이 많고 적재가 실패한 글을 스스로 다시 시도하기 때문이다. ``prepare``에
``max_bytes``를 준 표는 준비할 때 받은 정상 벡터와, 쓸 수 없는 벡터를 받은 글만 갖는다. 잠금 안에서는 읽기만 한다.
묶음의 일부만 쓸 수 없는 벡터이면 정상 벡터를 부른 쪽이 준 글의 순서로 예외에 담는다(#1465).
"""

from __future__ import annotations

import contextvars
import logging
import sys
import threading
from array import array
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from opencrab.stores._vector_base import InvalidEmbeddingError
from opencrab.stores.resilient_embedding import _record_backend, fallback_trace, question

logger = logging.getLogger(__name__)

# 잠금 안에서 임베딩한 이유. 기록에는 이 낱말만 나온다.
NO_DEFAULT_PACK = "no_default_pack"
PREPARE_FAILED = "prepare_failed"
STATE_CHANGED = "state_changed"
MISMATCH = "mismatch"
OVER_LIMIT = "over_limit"

# 상한을 셈할 때 글과 벡터의 값 말고 한 건이 쓰는 메모리다(열쇠, 배열과 사전의 자리).
_ENTRY_BYTES = 400
# 적재의 준비는 묶음이 이만큼 잇달아 실패하면 임베딩 서버가 멈춘 것으로 보고 그만둔다.
_STOP_AFTER_FAILURES = 3


@dataclass
class _Table:
    # 열쇠는 임베딩 함수, 차원, 글이다(``_key``).
    vectors: dict[tuple[int, int, str], array[float]] = field(default_factory=dict)
    failures: dict[tuple[int, int, str], Exception] = field(default_factory=dict)
    preparing: bool = False
    retry: bool = False
    renew: bool = False
    locked: bool = False
    seconds: float = 0.0
    reason: str = MISMATCH
    expected: dict[str, str] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)
    inside: Counter[str] = field(default_factory=Counter)
    # 적재의 표만 쓴다. ``failed``는 답을 받지 못한 글의 수이고 그 실패 자체는 두지 않는다.
    max_bytes: int | None = None
    size: int = 0
    failed: int = 0
    # 다른 스레드가 만드는 중인 벡터다(``start``). 한 번만 꺼낸다.
    coming: dict[tuple[int, int, str], _Coming] = field(default_factory=dict)
    # 적재 안의 쓰기 하나가 여는 작은 표가 먼저 찾아볼 적재의 표다.
    load: _Table | None = None


class _Coming(threading.Thread):
    """질문을 임베딩하는 스레드(#1254). 질의가 답을 버려도 프로세스의 끝을 막지 않게 데몬이다."""

    def __init__(self, store: Any, text: str) -> None:
        super().__init__(name="query-embedding", daemon=True)
        self._make = lambda: store._embed([text])
        self._made: list[list[float]] = []
        self._failure: BaseException | None = None
        self._from_fallback = False

    def run(self) -> None:
        # 빈 문맥에서 만든다. 스레드가 부른 쪽의 문맥을 물려받는 파이썬(3.14의 설정)에서도 표에 직접 쓰지 않고
        # ``result``로만 넘긴다. 표에 직접 쓰면 폴백 기록이 빠진다.
        contextvars.Context().run(self._embed)

    def _embed(self) -> None:
        try:
            with question(), fallback_trace() as trace:
                self._made = self._make()
            self._from_fallback = trace.last_from_fallback
        except BaseException as exc:  # noqa: BLE001 -- 기다리는 스레드가 올린다.
            self._failure = exc

    def result(self) -> list[list[float]]:
        self.join()
        if self._failure is not None:
            raise self._failure
        _record_backend(self._from_fallback)  # 기록은 스레드마다 따로다(#709).
        return self._made


_current: ContextVar[_Table | None] = ContextVar("prepared_embeddings", default=None)


def _key(store: Any, text: str) -> tuple[int, int, str]:
    """벡터를 정하는 것은 임베딩 함수와 차원과 글이다.

    저장소 객체는 열쇠가 되지 못한다. PostgreSQL의 판본 쓰기와 포크는 저장소의 사본으로 쓴다.
    """
    return id(store._ef), store._dim, text


def embed(store: Any, texts: list[str], make: Callable[[list[str]], list[list[float]]]) -> list[list[float]]:
    """``texts``의 벡터를 표에서 꺼내고 없는 것만 ``make``로 만든다. 표가 없으면 ``make``를 그대로 부른다."""
    table = _current.get()
    if table is None:
        return make(texts)
    keys = [_key(store, text) for text in texts]
    found: dict[tuple[int, int, str], array[float] | None] = {}  # ``None``은 쓸 수 없는 벡터를 받은 글이다.
    # 적재에서는 쓸 수 없는 벡터를 받은 글을 다시 묻지 않는다. 그 글만 물은 답이 서버를 쉬게 할 수 있다(#1476).
    refused = table.failures if table.max_bytes is not None else table.load.failures if table.load is not None else {}
    missing = []
    for key in dict.fromkeys(keys):
        if key in table.vectors and not table.renew:
            found[key] = table.vectors[key]
            continue
        if table.load is not None and key in table.load.vectors:
            found[key] = table.load.vectors[key]
            continue
        failure = refused.get(key) or (None if table.retry else table.failures.get(key))
        if failure is not None:
            if not isinstance(failure, InvalidEmbeddingError):
                raise failure
            found[key] = None
            continue
        missing.append(key)
    if missing:
        if table.locked:
            table.inside[STATE_CHANGED if table.changed else table.reason] += len(missing)
        coming = table.coming.pop(missing[0], None) if len(missing) == 1 else None
        try:
            vectors: Sequence[list[float] | None] = make([text for *_, text in missing]) if coming is None else coming.result()
        except InvalidEmbeddingError as exc:
            vectors = exc.partial
        except Exception as exc:
            if table.preparing and table.max_bytes is not None:
                table.failed += len(missing)
            elif table.preparing:
                table.failures.update(dict.fromkeys(missing, exc))
            raise
        for key, made in zip(missing, vectors, strict=True):
            vector = found[key] = None if made is None else array("d", made)
            if vector is not None and (table.preparing or table.max_bytes is None):
                table.vectors[key] = vector
                table.failures.pop(key, None)
                table.size += sys.getsizeof(key[-1]) + len(vector) * vector.itemsize + _ENTRY_BYTES
            elif vector is None and table.preparing:
                table.failures[key] = InvalidEmbeddingError([None])
                table.size += sys.getsizeof(key[-1]) + _ENTRY_BYTES
    answer = [None if (vector := found[key]) is None else list(vector) for key in keys]
    if any(vector is None for vector in answer):
        raise InvalidEmbeddingError(answer)
    return answer


def ready(store: Any, text: str) -> bool:
    """열린 표에 이 글의 벡터가 있는가. 있으면 쓰기가 임베딩 서버를 부르지 않는다."""
    table = _current.get()
    return table is not None and _key(store, text) in table.vectors


def missing_under_lock(store: Any, text: str) -> bool:
    """잠금 안에서 새 임베딩이 필요한지 본다. 이미 실패한 글은 저장한 예외를 쓴다."""
    table = _current.get()
    if table is None or not table.locked:
        return False
    key = _key(store, text)
    return key not in table.vectors and key not in table.failures


def start(store: Any, text: str) -> None:
    """이 질문의 임베딩을 다른 스레드에서 먼저 부른다(#1254). 열린 표에서 이 글을 처음 찾는 ``embed``가 기다려서 쓴다.

    첫 요청을 앞당길 뿐이다. 요청의 수와, 실패한 뒤에 다시 부르는 규칙은 같다. ``embed``가 표의 벡터나 실패로 답할 글은
    부르지 않는다. 스레드는 임베딩 함수만 부르고 저장소의 연결을 쓰지 않는다.
    """
    table = _current.get()
    if table is None or not table.retry:  # 표는 질의(``reused``)가 연 것이어야 한다.
        return
    if not hasattr(type(store), "_embed") or not getattr(store, "available", False):
        return
    key = _key(store, text)
    if key in table.coming or (key in table.vectors and not table.renew):
        return
    try:
        coming = _Coming(store, text)
        coming.start()
    except RuntimeError:  # 스레드를 더 만들 수 없다. ``embed``가 부른 자리에서 만든다.
        return
    table.coming[key] = coming


def known(store: Any, text: str) -> list[float] | None:
    """열린 표에 있는 이 글의 벡터. 마지막으로 성공한 요청의 것이고, 없어도 만들지 않는다(#1258)."""
    table = _current.get()
    vector = None if table is None else table.vectors.get(_key(store, text))
    return None if vector is None else list(vector)


def prepare(
    store: Any, groups: Iterable[Sequence[str]], *, retry: bool = True, all_or_nothing: bool = False,
    max_bytes: int | None = None,
) -> None:
    """열린 표에 글 묶음을 채운다. 묶음 하나가 임베딩 호출 하나다. 실패는 표에 남기고 다음 묶음으로 간다.

    ``retry``가 거짓이면 이미 실패한 글을 다시 만들지 않는다. ``all_or_nothing``이면 첫 실패에서 멈춘다. 쓰기도
    그 글에서 요청 전체를 거부한다. 쓸 수 없는 저장소는 건너뛴다.

    ``max_bytes``를 주면 표가 적재의 표가 된다(모듈 설명). 글과 벡터의 크기가 이 값을 넘거나 묶음이 잇달아
    실패하면 준비를 그만둔다. 남은 글은 쓰기가 잠금 안에서 만든다.
    """
    table = _current.get()
    if table is not None and max_bytes is not None:
        table.max_bytes = max_bytes
    make = getattr(store, "prepare_upsert_vectors", None)
    if table is None or make is None or not getattr(store, "available", False):
        return
    started = monotonic()
    before = table.preparing, table.retry
    table.preparing, table.retry = True, retry
    streak = 0
    try:
        for group in groups:
            if group:
                try:
                    make(list(group))
                    streak = 0
                except Exception as exc:  # noqa: BLE001 -- 예외는 표에 있고, 쓰기가 자기 차례에 올린다.
                    if all_or_nothing:
                        break
                    # 쓸 수 없는 벡터를 준 서버는 답한 것이다(#1465).
                    streak = 0 if isinstance(exc, InvalidEmbeddingError) else streak + 1
            if max_bytes is not None:
                if table.failed:
                    table.reason = PREPARE_FAILED
                if table.size > max_bytes:
                    table.reason = OVER_LIMIT
                    break
                if streak >= _STOP_AFTER_FAILURES:
                    break
    finally:
        # 끝까지 읽지 않은 계획이 팩의 상태를 계속 쥐지 않게 한다.
        close = getattr(groups, "close", None)
        if close is not None:
            close()
        table.preparing, table.retry = before
        table.seconds += monotonic() - started


@contextmanager
def _open(table: _Table) -> Iterator[None]:
    token = _current.set(table)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def request_scope(label: str) -> Iterator[None]:
    """쓰기 요청 하나의 표를 연다. 요청이 끝나면 표를 버리고 기록 한 줄을 남긴다.

    기록 실패는 이미 저장한 쓰기의 결과나 원래 예외를 바꾸지 않는다.
    """
    table = _Table()
    try:
        with _open(table):
            yield
    finally:
        if table.vectors or table.failures or table.failed or table.inside:
            failed = len(table.failures) + table.failed
            with suppress(Exception):
                logger.info(
                    "write embeddings: %s texts=%d failed=%d seconds=%.3f under_lock=%d reasons=%s",
                    label, len(table.vectors) + failed, failed, table.seconds,
                    sum(table.inside.values()), ",".join(f"{k}:{v}" for k, v in sorted(table.inside.items())) or "-",
                )


@contextmanager
def reused(*, renew: bool = False) -> Iterator[Callable[[], None]]:
    """질의 하나가 같은 글로 두 번 찾을 때 임베딩을 한 번만 요청하게 한다(#1205).

    ``renew``이면 요청의 수를 바꾸지 않고 벡터를 ``known``에 남기기만 한다(#1258). 한 번 찾는 질의는 저장소의
    조회가 실패하면 질문을 다시 임베딩하고, 두 요청을 다른 모델이 처리할 수 있다. 바깥에 열린 표가 있으면 그 표를 쓴다.

    첫 검색에서는 실패한 글을 다시 요청할 수 있다. 내준 함수를 부른 뒤에는 요청하지 않고 앞의 예외를 올린다.
    그래서 임베딩 서버가 멈춰도 두 번 찾는 질의가 한 번 찾는 질의보다 더 기다리지 않는다.
    """
    if renew and _current.get() is not None:
        yield lambda: None
        return
    table = _Table(preparing=True, retry=True, renew=renew)

    def embed_no_more() -> None:
        table.retry = False

    with _open(table), question():
        yield embed_no_more


@contextmanager
def under_lock() -> Iterator[None]:
    """이 블록에서 새로 만드는 임베딩을 잠금 안에서 만든 것으로 센다."""
    table = _current.get()
    if table is None:
        yield
        return
    before, table.locked = table.locked, True
    try:
        yield
    finally:
        table.locked = before


def note_reason(reason: str) -> None:
    """이 뒤에 잠금 안에서 만드는 글의 이유를 정한다. 표가 없으면 아무것도 하지 않는다."""
    table = _current.get()
    if table is not None:
        table.reason = reason


def expect(kind: str, value: str) -> None:
    """준비할 때 정한 id다. ``decide``가 잠금 안에서 정한 값과 비교한다."""
    table = _current.get()
    if table is not None:
        table.expected[kind] = value


def decide(kind: str, value: str) -> None:
    """잠금 안에서 정한 id다. 준비할 때와 다르면 이 뒤의 임베딩은 다른 쓰기가 상태를 바꾼 탓이다."""
    table = _current.get()
    if table is None:
        return
    if table.expected.get(kind, value) == value:
        table.changed.discard(kind)
    else:
        table.changed.add(kind)


@contextmanager
def embedded_first(store: Any, texts: Sequence[str], *, check: bool = True) -> Iterator[None]:
    """첫 저장소에 커밋하기 전에 글을 임베딩해 둔다(#934).

    저장소마다 따로 커밋하는 배치에서 임베딩하는 동안 프로세스가 죽어도 그래프에만 행이 남지 않는다.
    요청의 표가 이미 열려 있으면 그 표를 쓰고, 이미 준비한 글은 다시 만들지 않는다. 적재의 표가 열려 있으면
    이 쓰기만의 표를 연다. 여기서 난 실패가 같은 글을 쓰는 뒤의 행까지 실패시키지 않는다.

    벡터 표의 차원이 저장소를 연 뒤에 다르게 정해졌으면 여기서 거부한다(#1494). 아직 아무것도 쓰지 않았다.
    임베딩하는 동안에도 정해질 수 있으므로 그 뒤에 본다.
    """
    table = _current.get()
    if table is None:
        table = _Table()
    elif table.max_bytes is not None:
        table = _Table(load=table, locked=table.locked, reason=table.reason, inside=table.inside)
    with nullcontext() if table is _current.get() else _open(table):
        # 준비가 이미 실패한 글은 쓰기가 자기 차례에 그 예외를 올린다.
        prepare(store, [texts], retry=False)
        require = getattr(store, "require_dimension", None)
        if check and require is not None and getattr(store, "available", False):
            require()
        yield
