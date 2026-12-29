"""
ResilientEmbeddingFunction — 다중 원격(LM Studio 등) ↔ 로컬 GGUF 자동 폴백 EF

변경 이유:
  - LM Studio(원격 GPU)가 재시작/점검 중일 때도 검색이 멈추지
    않도록, 동일 모델(KURE-v1)의 로컬 GGUF 를 폴백으로 자동 사용.
  - 원격 GPU 서버가 한 대뿐이면 그 서버가 죽는 순간 바로 GGUF(CPU, 느림)로
    떨어진다. primary 를 "리스트"로 받아 순서대로 시도하게 확장해, 2번째
    원격 서버가 있으면 GGUF 로 내려가기 전에 그것부터 시도한다
    (OPENAI_API_BASE="http://a:1234/v1,http://b:1234/v1" 콤마 다중 지정).
  - 한 번 ping 실패 시 health_ttl 동안 해당 primary 를 건너뛰어 불필요한
    타임아웃 대기를 방지. 각 primary 는 "독립" TTL 을 가진다 — 1번이 죽어
    있어도 2번은 매 호출마다 정상적으로 우선 시도된다(1번의 장애가 2번
    시도까지 지연시키지 않음).

동작 원칙:
  - primary 는 단일 EF 또는 EF 리스트 모두 허용(단일이면 길이 1 리스트로
    정규화 — 기존 호출부/테스트 100% 하위호환).
  - healthy 한 primary 를 리스트 순서대로 시도. 첫 성공 즉시 반환.
  - 각 primary 에서 예외 발생 → 경고 로그 후 해당 primary 만 unhealthy 마킹,
    다음 primary 로 계속. 로그는 인덱스 라벨(primary[i]), 예외 형 이름과 HTTP
    상태 코드를 싣는다. 엔드포인트 URL과 외부 예외 문장은 싣지 않는다(#593).
    모델과 차원이 다르면 가린 모델 이름과 조치 또는 차원 안내를 남긴다(#1233).
  - 질의의 질문(``question()``)은 0.3초 안에 답이 없을 때 다음 primary 에도 같은 글을 보내고 먼저 온 답을 쓴다.
    모델을 내려놓은 서버가 깨어나는 몇 초를 기다리지 않는다. 쓰기와 적재는 차례로만 보낸다(#1254).
    남은 요청이 모두 장애 후 첫 확인이면 폴백을 앞당긴다. 확인 중에 다시 물으면 자기 답을 기다린다(#1428).
  - 모든 primary 가 unhealthy 이거나 전부 실패 → fallback 호출. ``remote_only()`` 안에서는 부르지 않고
    예외를 낸다(#967).
  - health_ttl(기본 15s) 동안 해당 primary 장애 캐시 → 불필요한 재시도 방지.
    연속 실패하면 건너뜀 간격을 두 배씩 늘려 max_backoff(기본 120s)까지 키운다
    (15, 30, 60, 120, 120...). 성공하면 연속 실패 횟수가 0으로 돌아간다.
  - attempt_budget 이 있으면 한 호출에서 첫 시도 이후 경과 시간이 예산 이상일 때
    이미 실패한 적이 있는 primary(재시도 대상)를 더 시도하지 않는다(호출당 실패
    시도 시간 상한). 한 번도 실패하지 않은 primary 는 예산과 무관하게 시도한다.
    건너뜀 기한이 지난 뒤 오래 시도하지 않은 primary 도 같다(#594).
    예산에 걸려 건너뛴 첫 재시도 대상은 다음 호출의 첫 후보가 된다(굶김 방지).
    설계: docs/issue-581-embed-backoff.md
  - 모든 엔드포인트와 fallback 이 같은 모델(KURE-v1)을 낸다고 전제한다.
  - primary 가 하나도 없으면 fallback 이 주된 길이다(#1443). 폴백으로 세거나 알리지 않는다.

대안:
  - Circuit breaker 패턴: health_ttl 대신 실패 횟수 기반.
    구현 복잡도 대비 이득이 적어 TTL 방식 채택.
  - primary 를 늘 동시(병렬) 호출 후 first-success 채택: 불필요한 API 사용량
    증가(모든 요청이 N배) 및 레이스 컨디션 복잡도 대비 이득이 적어 제외.
    순차 시도가 대부분의 장애(서버 다운)에서 충분히 빠르다(ping 실패는
    보통 즉시 커넥션 에러). 질문의 답이 늦을 때만 다음 primary 에도 묻는다(#1254).
  - 프로세스 재시작 시 헬스 캐시 초기화됨 → primary 가 살아있으면
    다음 호출에서 바로 복귀.
"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from opencrab.stores import openai_embedding
from opencrab.stores._embedding_utils import (
    EmbeddingAnswerError,
    LocalModelUnavailableError,
    l2_normalize,
    usable_vector,
)

logger = logging.getLogger(__name__)


# ── 폴백 사용 기록 (#709) ─────────────────────────────────────────────────
# 로컬 GGUF 폴백의 벡터는 원격 primary 의 벡터와 약간 다르다. 그래서 폴백이 질의
# 문장을 임베딩하면 벡터 점수와 순위가 달라질 수 있다. 질의 경로가 그 사실을
# 응답에 알릴 수 있도록, 한 구간 안에서 이 스레드의 마지막 성공 임베딩 호출을 폴백이
# 처리했는지 기록한다. 기록은 스레드마다 따로 있어 다른 스레드의 동시 질의가 보거나
# 바꾸지 못한다.
_trace_local = threading.local()


class FallbackTrace:
    """``fallback_trace()`` 구간 하나의 기록. ``last_from_fallback`` 은 구간 안의 마지막
    성공 임베딩 호출을 폴백이 처리했으면 True 다. 성공한 호출이 없으면 False 다."""

    def __init__(self) -> None:
        self.last_from_fallback = False


@contextmanager
def fallback_trace() -> Iterator[FallbackTrace]:
    """이 스레드에서 구간 안의 마지막 성공 임베딩 호출을 폴백이 처리했는지 기록한다(#709).

    primary 가 성공하면 False, 폴백이 성공하면 True 로 덮는다. 그래서 앞선 호출이 폴백을
    썼어도 뒤의 재시도를 primary 가 처리하면 False 가 된다. 임베딩이나 장문 풀링이 예외로
    끝난 호출은 호출자에게 벡터를 돌려주지 않았으므로 기록을 바꾸지 않는다. 구간이 겹치면
    가장 안쪽 구간만 기록을 받고, 안쪽 구간이 닫히면 바깥 구간이 다시 받는다. 구간 밖의
    호출과 다른 스레드의 호출은 기록하지 않는다.
    """
    trace = FallbackTrace()
    previous = getattr(_trace_local, "current", None)
    _trace_local.current = trace
    try:
        yield trace
    finally:
        _trace_local.current = previous


def _record_backend(from_fallback: bool) -> None:
    """이 스레드의 구간에 적는다. 다른 스레드에서 만든 벡터를 넘겨받은 쪽도 부른다(#1254)."""
    trace = getattr(_trace_local, "current", None)
    if trace is not None:
        trace.last_from_fallback = from_fallback


# ── 원격과 폴백의 사용 집계 (#89) ─────────────────────────────────────────
class EmbeddingUsage:
    """임베딩 호출을 원격과 폴백이 각각 몇 번 처리하고 몇 번 실패했는지 센 집계.

    한 번은 체인이 배치 하나를 엔드포인트에 맡긴 것이다. 문장 수, 창 수나 HTTP 요청 수가 아니다. 한 배치에서
    원격 둘이 실패하고 폴백이 처리하면 원격 실패 2, 폴백 처리 1 이다. 건너뛴 원격은
    세지 않는다. 시각 읽기, 증가와 상태 전환을 한 락 안에서 하므로 여러 스레드가 함께
    적어도 수가 빠지지 않고, ``snapshot()`` 의 값은 모두 같은 시점의 것이다.
    """

    def __init__(self, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._lock = threading.Lock()
        self._now = now
        self._counting_since = now()
        self._primary_calls = 0
        self._primary_failures = 0
        self._fallback_calls = 0
        self._fallback_failures = 0
        self._last_primary_at: datetime | None = None
        self._last_primary_failure_at: datetime | None = None
        self._last_fallback_at: datetime | None = None
        self._fallback_since: datetime | None = None

    def primary_succeeded(self) -> None:
        with self._lock:
            self._primary_calls += 1
            self._last_primary_at = self._now()
            self._fallback_since = None

    def primary_failed(self) -> None:
        with self._lock:
            self._primary_failures += 1
            self._last_primary_failure_at = self._now()

    def fallback_succeeded(self) -> None:
        with self._lock:
            self._fallback_calls += 1
            self._last_fallback_at = self._now()
            if self._fallback_since is None:
                self._fallback_since = self._last_fallback_at

    def fallback_failed(self) -> None:
        with self._lock:
            self._fallback_failures += 1

    def snapshot(self) -> dict[str, int | str | None]:
        """운영자에게 보이는 값. 시각은 UTC ISO 8601 이고, 없으면 None 이다.

        ``fallback_since`` 는 원격이 마지막으로 처리한 뒤 폴백이 처음 처리한 시각이다.
        처리가 끝난 순서로 정한다. 원격 장애가 시작한 시각이 아니다. 주소, 모델 이름과
        예외 문장은 싣지 않는다."""

        def text(at: datetime | None) -> str | None:
            return None if at is None else at.isoformat(timespec="seconds")

        with self._lock:
            return {
                "counting_since": text(self._counting_since),
                "primary_calls": self._primary_calls,
                "primary_failures": self._primary_failures,
                "fallback_calls": self._fallback_calls,
                "fallback_failures": self._fallback_failures,
                "last_primary_at": text(self._last_primary_at),
                "last_primary_failure_at": text(self._last_primary_failure_at),
                "last_fallback_at": text(self._last_fallback_at),
                "fallback_since": text(self._fallback_since),
            }


# 이 프로세스의 모든 체인이 함께 적는 집계. 서버는 ``GET /status`` 로, ``opencrab ingest`` 는
# 끝 요약으로 보인다. 프로세스를 다시 시작하면 0 이 된다.
PROCESS_USAGE = EmbeddingUsage()


def _label(index: int) -> str:
    """로그용 primary 식별 라벨(#593). 인덱스는 OPENAI_API_BASE 콤마 목록(빈 항목 제외)의 0부터 센
    순서다. 엔드포인트 URL은 사용자 정보나 내부 호스트를 담을 수 있어 싣지 않는다."""
    return f"primary[{index}]"


def _failure_summary(exc: BaseException) -> str:
    """primary 실패 로그에 싣는 예외 요약(#593). 예외 형 이름과, 예외가 HTTP 응답을
    가지면 그 상태 코드만 담는다. 외부 예외 문장은 요청 URL 등을 담으므로 싣지 않는다.
    상태 코드 읽기가 실패하면 형 이름만 낸다(관측이 폴백 흐름을 바꾸지 않게 한다).
    모델 거부는 조치 안내를 싣고 로컬 폴백 실패는 사유 코드만 싣는다."""
    name = type(exc).__name__
    if isinstance(exc, EmbeddingAnswerError):
        return f"{name}: {exc.log_reason}"
    if isinstance(exc, LocalModelUnavailableError):
        return f"{name} reason={exc.log_reason}" if exc.log_reason else name
    try:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    except Exception:
        status = None
    if isinstance(status, int) and not isinstance(status, bool):
        return f"{name} status={status}"
    return name


# ── 장문 윈도우 분할 (KURE n_ctx 8192 초과 방지, 2026-07-22) ─────────────
# 이 창은 원격 primary 의 한도에 맞춘 것이다. 로컬 GGUF 폴백은 한도가 더 작아
# 받은 창을 토큰 수로 다시 나눈다(#657).
# 서버(llama.cpp)는 초과 입력을 head 절단해 임베딩하므로 후반부 신호가 유실된다.
# 한도 초과 텍스트는 윈도우로 나눠 각각 임베딩한 뒤 mean pooling + L2 정규화로
# 벡터 1개를 복원한다. 문자 기준 근사(한국어 XLM-R ~2자/토큰, 보수 마진).
EMBED_WINDOW_CHARS = int(os.environ.get("EMBED_WINDOW_CHARS", "9000"))
_WINDOW_MIN_TAIL = 1500  # 꼬리 윈도우가 이보다 짧으면 직전에 병합(평균 희석 방지)

def _split_windows(text: str) -> list[str]:
    if len(text) <= EMBED_WINDOW_CHARS:
        return [text]
    ws = [text[i:i + EMBED_WINDOW_CHARS] for i in range(0, len(text), EMBED_WINDOW_CHARS)]
    if len(ws) > 1 and len(ws[-1]) < _WINDOW_MIN_TAIL:
        ws[-2] += ws[-1]
        ws.pop()
    return ws


# 건너뜀 기한이 지난 뒤 이 시간(초) 동안 시도되지 않은 primary 는 상태를 모르므로
# 재시도 대상으로 세지 않는다(#594). 앞쪽 primary 가 계속 성공하면 뒤쪽 primary 의
# 실패 기록은 복구 뒤에도 지워지지 않는다. 근거: docs/issue-657-fallback-long-input.md
_FAILURE_MEMORY_SECONDS = 600.0

# 질문의 답이 이 시간(초) 안에 오지 않으면 다음 primary 에도 같은 글을 보낸다(#1254). 깨어 있는 서버는 그 안에
# 답한다. 모델을 내려놓은 서버는 다시 올리는 데 몇 초가 걸린다.
_ASK_NEXT_AFTER = 0.3
_is_question: ContextVar[bool] = ContextVar("embedding_is_question", default=False)


@contextmanager
def question() -> Iterator[None]:
    """이 블록의 임베딩은 사람이 답을 기다리는 질문이다. 늦으면 다음 primary 에도 묻는다(#1254).

    받은 글의 수로는 가리지 못한다. 적재의 묶음도 같은 글을 하나로 합치면 글 하나가 된다.
    """
    token = _is_question.set(True)
    try:
        yield
    finally:
        _is_question.reset(token)


_is_remote_only: ContextVar[bool] = ContextVar("embedding_is_remote_only", default=False)


class RemoteUnavailableError(RuntimeError):
    """``remote_only()`` 안에서 어느 primary 도 벡터를 주지 않았다."""


@contextmanager
def remote_only() -> Iterator[None]:
    """이 블록의 임베딩은 폴백을 쓰지 않는다. 모든 primary 가 실패하면 ``RemoteUnavailableError`` 다(#967).

    긴 글의 폴백 벡터는 창을 합친 근사다. 원격의 벡터로 바꾸려는 수리가 쓴다. 이 체인을 부르는 임베딩만 막는다.
    요청의 표(``_prepared_embeddings``)에 미리 만들어 둔 벡터는 보지 않는다.
    """
    token = _is_remote_only.set(True)
    try:
        yield
    finally:
        _is_remote_only.reset(token)


class _Call:
    """한 호출의 글, 지금까지 받은 벡터와 원격의 거부 사유다. 함께 도는 다른 호출과 나누지 않는다(#1439)."""

    def __init__(self, texts: list[str], servers: int) -> None:
        self.texts = texts
        self.vectors: list[list[float]] = [[] for _ in texts]
        self.left = set(range(len(texts)))  # 쓸 수 있는 벡터를 아직 받지 못한 글의 자리
        self.refused = [""] * servers

    def add(self, places: list[int], vectors: list[list[float]], who: str) -> bool:
        """답을 담는다. 쓸 벡터를 하나라도 새로 얻었으면 참이다. 먼저 받은 쓸 수 있는 벡터는 바꾸지 않는다."""
        before, bad = len(self.left), 0
        for k, vector in zip(places, vectors, strict=True):
            usable = usable_vector(vector)
            bad += not usable
            if k in self.left:
                self.vectors[k] = vector
                if usable:
                    self.left.discard(k)
        if bad:
            logger.warning("임베딩 답에 쓸 수 없는 벡터가 있다 (%s): 글 %d개 중 %d개", who, len(places), bad)
        return len(self.left) < before


class ResilientEmbeddingFunction:
    """primary EF(들) 장애 시 fallback EF 로 자동 전환.

    Parameters
    ----------
    primary : Any | list[Any]
        정상 운용 EF. OpenAIEmbeddingFunction 권장. 리스트로 여러 개
        넘기면 순서대로 시도(다중 원격 엔드포인트 체인). 단일 EF 를 넘기면
        길이 1 리스트로 정규화된다(기존 호출부 하위호환). 빈 리스트이면 fallback 만 쓴다(#1443).
    fallback : Any
        모든 primary 장애 시 사용하는 EF. LlamaCppEmbeddingFunction 권장.
    health_ttl : float
        각 primary 첫 장애 후 재시도 금지 시간(초). 기본 15s. primary 별로
        독립적으로 추적된다(죽은 1번이 매 호출마다 2번 시도까지 지연시키지
        않음). 낮추면 빠른 복귀, 높이면 타임아웃 낭비 감소. 연속 실패하면
        두 배씩 늘어난다.
    max_backoff : float
        건너뜀 간격의 상한(초). 기본 120s. 실제 상한은 max(max_backoff,
        health_ttl). health_ttl 과 같게 두면 백오프가 꺼진다.
    attempt_budget : float | None
        한 호출에서 첫 시도 이후 경과 시간이 이 값(초) 이상이면 이미 실패한
        적이 있는 primary(재시도 대상)를 더 시도하지 않는다. 한 번도 실패하지
        않은 primary 는 예산과 무관하게 시도한다. None 이면 상한 없음. 양수여야
        한다. 시도 직전에 읽은 경과 시간(clock() - t0)이 예산 이상이면 재시도
        대상을 새로 시작하지 않고, 그 뒤에는 실패 이력이 없거나 오래됐다고(#594)
        읽은 primary 만 시도한다. 호출의 첫 시도는 이 검사를 받지 않는다.
    clock : Callable[[], float]
        시계. 기본 time.monotonic. 시험이 가상 시계를 넣는다.
    """

    def __init__(
        self,
        primary: Any | list[Any],
        fallback: Any,
        health_ttl: float = 15.0,
        max_backoff: float = 120.0,
        attempt_budget: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primaries: list[Any] = list(primary) if isinstance(primary, list) else [primary]
        if attempt_budget is not None and attempt_budget <= 0:
            raise ValueError("attempt_budget 은 양수여야 합니다")
        self._fallback = fallback
        self._health_ttl = health_ttl
        self._max_backoff = max_backoff
        self._attempt_budget = attempt_budget
        self._clock = clock
        # primary 별 독립 unhealthy TTL. 인덱스로 추적(동일 EF 인스턴스
        # 중복 등록 엣지케이스에도 안전).
        self._unhealthy_until: list[float] = [0.0] * len(self._primaries)
        # 예산으로 줄인 연결 제한을 넘긴 primary 를 질문이 짧게만 기다릴 기한(#1439). 장애가 아니므로 건너뛰지 않는다.
        self._brief_until: list[float] = [0.0] * len(self._primaries)
        # primary 별 연속 실패 횟수(성공하면 0). 건너뜀 간격 계산에 쓴다.
        self._failures: list[int] = [0] * len(self._primaries)
        # primary 별로 지금까지 센 실패의 수. 성공해도 줄지 않는다. 함께 기다린 요청들의 실패를 가린다(#1254).
        self._outages: list[int] = [0] * len(self._primaries)
        # primary 별 마지막 장애가 응답의 거부였으면 그 문장(#1233). 그 밖에는 빈 글이다. 그 장애로 건너뛰는 호출만 읽는다.
        # 서버에 물은 호출은 제가 받은 사유를 쓴다(#1439).
        self._refused: list[str] = [""] * len(self._primaries)
        # 다음 호출이 스캔을 시작할 위치. 예산에 걸려 건너뛴 첫 재시도 대상의
        # 위치를 기록해 그 대상이 굶지 않게 한다. 평소 0.
        self._resume = 0
        # _unhealthy_until/_failures/_resume 의 읽기·쓰기를 보호한다(#577 이후
        # 도구가 여러 스레드에서 같은 인스턴스를 쓴다). 쥔 채 원격 호출은 하지 않는다.
        self._state_lock = threading.Lock()
        # 첫 확인을 보낸 서버 번호만 둔다. 다른 질문에 글이나 답을 넘기지 않는다.
        self._checking: set[int] = set()
        # 폴백 사용 횟수. 폴백은 설계상 정상 동작이지만 CPU 라 10배 이상 느리다.
        # 2026-08-04 적재에서 primary 가 통째로 오배선돼 전량이 이 경로로 갔는데,
        # WARNING 154줄 외에 집계가 없어 43분이 지나서야 발견됐다. 이 인스턴스의
        # 집계와 프로세스 집계에 함께 적는다(#89).
        self._usage = EmbeddingUsage()
        self._usages = (self._usage, PROCESS_USAGE)

    def _embed_chain(self, input: list[str]) -> tuple[list[list[float]], bool]:
        """시도 대상 primary 를 순서대로 시도 → 전부 실패/건너뜀 시 fallback.

        시도 대상: 한 번도 실패하지 않았거나 건너뜀 기한이 지난 primary.
        스캔은 _resume 위치부터 시작해 한 바퀴 돈다. 예산은 이미 실패한 적이
        있는 primary(재시도 대상, _is_retry_target)에만 걸리고, 호출의 첫 시도는 예산 검사를
        받지 않는다. 예산에 걸린 재시도 대상은 건너뛰고 스캔을 계속한다(뒤에
        한 번도 실패하지 않은 primary 가 있을 수 있다).

        쓸 수 없는 벡터(영벡터, 유한하지 않은 값)를 받은 글만 다음 primary 와 폴백에 다시 묻는다. 그 서버는 답했으므로
        건너뛰게 하지 않는다. 모두 그런 벡터만 준 글은 그 벡터를 돌려준다. 저장소가 그 행만 거부한다(#1439).

        반환값은 (벡터 목록, 폴백의 벡터를 썼는지)다. 폴백 기록(#709)은 공개 호출이
        풀링까지 끝낸 뒤 ``__call__`` 이 남긴다."""
        if not input:
            return [], False
        if not self._primaries:
            return self._ask_local(input), False

        skipped: list[int] = []
        unsent: set[int] = set()
        call = _Call(input, len(self._primaries))
        turns = self._turns(skipped, call.refused)
        rest = None
        # 서버가 하나이고 최근에 실패하지 않았으면 함께 기다릴 것이 없다.
        if _is_question.get() and (len(self._primaries) > 1 or self._is_retry_target(0)):
            rest = self._ask_together(call, turns, skipped, unsent)
        else:
            self._ask_in_turn(call, turns)
        first_skipped = skipped[0] if skipped else None
        with self._state_lock:
            # 건너뛴 재시도 대상이 있으면 성공해도 그 차례를 남긴다.
            self._resume = 0 if first_skipped is None else first_skipped
        if not call.left:
            return call.vectors, False

        if _is_remote_only.get():
            if all(call.vectors):
                return call.vectors, False
            raise RemoteUnavailableError("no remote embedding server answered")

        # 폴백을 부른 까닭을 기록한다. 예산으로 건너뛴 서버를 장애로 보고하지 않는다.
        if all(call.vectors):
            logger.info("임베딩 폴백: 로컬 GGUF (primary 가 쓸 수 없는 벡터를 준 글 %d개)", len(call.left))
        elif first_skipped in unsent:
            logger.info("임베딩 폴백: 로컬 GGUF (연결 예산 소진, primary 미시도)")
        elif first_skipped is not None:
            logger.info(
                "임베딩 폴백: 로컬 GGUF (시도 예산 %.0fs 소진, 재시도 대상 primary 미시도)",
                self._attempt_budget,
            )
        else:
            logger.info("임베딩 폴백: 로컬 GGUF (모든 primary 장애, unhealthy 또는 최근에 실패해 답을 기다리지 않음)")
        used, places = False, sorted(call.left)
        error: Exception | None = None
        try:
            used = call.add(places, self._fallback([input[k] for k in places]), "fallback")
        except Exception as exc:  # noqa: BLE001 -- 남은 답이 없으면 아래에서 올린다.
            error = exc
        for usage in self._usages:
            usage.fallback_succeeded() if used else usage.fallback_failed()
        # 폴백이 답하지 못하면 기다리지 않고 둔 요청의 답이 남은 길이다(#1428).
        if rest is not None and call.left:
            rest()
        if not call.left:
            return call.vectors, used
        answered = all(call.vectors)
        if error is not None and (answered or isinstance(error, (LocalModelUnavailableError, EmbeddingAnswerError))):
            logger.warning("임베딩 폴백을 쓸 수 없다: %s", _failure_summary(error))
        if error is None or answered:
            return call.vectors, used
        if isinstance(error, LocalModelUnavailableError) and (refused := next(filter(None, call.refused), "")):
            # 대체할 모델이 없으면 원격의 답을 거부한 것이 고칠 까닭이다(#1233). 다른 예외는 형을 바꾸지 않는다.
            raise EmbeddingAnswerError(refused) from error
        raise error

    def _ask_local(self, input: list[str]) -> list[list[float]]:
        """원격이 없는 설정에서 로컬 모델에 묻는다. 주된 길이므로 primary 의 자리에 센다(#1443)."""
        if _is_remote_only.get():
            raise RemoteUnavailableError("no remote embedding server is configured")
        call, used = _Call(input, 0), False
        try:
            used = call.add(list(range(len(input))), self._fallback(input), "local")
        except Exception as exc:
            logger.warning("로컬 임베딩 실패: %s", _failure_summary(exc))
            raise
        finally:
            for usage in self._usages:
                usage.primary_succeeded() if used else usage.primary_failed()
        return call.vectors

    def _turns(self, skipped: list[int], refused: list[str]) -> Iterator[int]:
        """시도할 primary 의 번호를 차례로 낸다. 건너뜀 기한과 예산은 그 차례가 왔을 때 본다. 예산에 걸려 건너뛴
        번호는 ``skipped`` 에, 건너뛰게 한 장애가 거부였으면 그 문장을 ``refused`` 에 적는다."""
        count = len(self._primaries)
        t0 = self._clock()
        with self._state_lock:
            start = self._resume
        attempted = False
        for k in range(count):
            i = (start + k) % count
            with self._state_lock:
                down = self._clock() < self._unhealthy_until[i]
                late = (
                    not down
                    and attempted
                    and self._attempt_budget is not None
                    and self._clock() - t0 >= self._attempt_budget
                    and self._recent_failure(i)
                )
                if down or late:  # 건너뛰게 한 그 장애의 사유다. 잠금을 놓으면 새 장애가 바꿀 수 있다.
                    refused[i] = self._refused[i]
            if late:
                skipped.append(i)
            if down or late:
                continue
            attempted = True
            yield i

    def _try(
        self, index: int, input: list[str], refused: list[str], first_connect: float | None = None,
    ) -> list[list[float]] | None:
        """primary 하나를 부른다. 실패하면 기록하고 건너뛰게 한 뒤 None 이다. 쓸 수 있는 벡터가 하나도 없는 답은 실패로만 센다.
        ``first_connect`` 는 질문의 남은 연결 예산이다. 그것으로 줄인 제한 안에 연결하지 못한 서버는 건너뛰지 않는다(#1439)."""
        with self._state_lock:
            outage = self._outages[index]
        primary = self._primaries[index]
        try:
            if first_connect is not None:
                out = primary(input, first_connect=first_connect)
            else:
                out = primary(input)
        except Exception as exc:
            for usage in self._usages:
                usage.primary_failed()
            if isinstance(exc, openai_embedding.ConnectBudgetError):
                with self._state_lock:
                    if outage == self._outages[index]:  # 그사이 장애를 셌으면 장애의 규칙을 따른다.
                        self._brief_until[index] = self._clock() + _FAILURE_MEMORY_SECONDS
                logger.info("임베딩 연결 예산 소진 (%s): 줄인 제한 안에 연결하지 못했다", _label(index))
                return None
            logger.warning(
                "임베딩 primary 실패 (%s): %s → 다음 엔드포인트 시도",
                _label(index),
                _failure_summary(exc),
            )
            refused[index] = exc.log_reason if isinstance(exc, EmbeddingAnswerError) else ""
            self._mark_unhealthy(index, refused[index], outage)
            return None
        with self._state_lock:
            self._failures[index] = 0
            self._unhealthy_until[index] = self._brief_until[index] = 0.0
        if not any(map(usable_vector, out)):  # 기다리지 않고 둔 답도 센다.
            for usage in self._usages:
                usage.primary_failed()
        return out

    def _keep(self, index: int, call: _Call, places: list[int], out: list[list[float]]) -> bool:
        """primary 의 답을 담고 쓴 것을 센다. 더 물을 글이 없으면 참이다."""
        if call.add(places, out, _label(index)):
            for usage in self._usages:
                usage.primary_succeeded()
        return not call.left

    def _ask_in_turn(self, call: _Call, turns: Iterator[int]) -> None:
        for i in turns:
            places = sorted(call.left)
            out = self._try(i, [call.texts[k] for k in places], call.refused)
            if out is not None and self._keep(i, call, places, out):
                return

    def _ask_together(
        self, call: _Call, turns: Iterator[int], skipped: list[int], unsent: set[int],
    ) -> Callable[[], None]:
        """질문을 묻고, 답이 늦으면 다음 primary 에도 물어 먼저 온 답을 쓴다(#1254).

        기다리는 요청이 모두 실패하면 바로 다음으로 간다. 늦게 온 답은 버린다. 성공이면 그 서버의 실패 기록만 지우고
        사용 집계에 넣지 않으며, 예외이면 다른 실패와 같이 센다. 요청은 취소하지 않는다. 그 요청이 서버의 모델을
        올려 다음 질의가 빨라진다. 스레드는 프로세스의 끝을 막지 않게 데몬이다.

        남은 요청이 모두 복구 확인이면 폴백을 앞당긴다(#1428). 같은 서버를 이미 확인하는 중이면 자기 답을 기다린다.
        기다릴지는 보낼 때 정한다. 수리는 연결 예산을 나누지 않고 끝까지 기다린다.
        돌려주는 것은 남은 답을 기다리는 함수다. 폴백도 답하지 못한 호출이 부른다.
        """
        answers: queue.SimpleQueue[tuple[int, list[int], list[list[float]] | BaseException | None]] = queue.SimpleQueue()
        waiting: set[int] = set()

        checks: set[int] = set()
        repair = _is_remote_only.get()
        deadline: float | None = None

        def finish(index: int) -> None:
            with self._state_lock:
                self._checking.discard(index)

        def ask(index: int, places: list[int], checking: bool, remaining: float | None) -> None:
            out: list[list[float]] | BaseException | None
            try:
                out = self._try(index, [call.texts[k] for k in places], call.refused, remaining)
            except BaseException as exc:  # noqa: BLE001 -- 부른 스레드가 취소를 올린다.
                out = exc
            finally:
                if checking:
                    finish(index)
            answers.put((index, places, out))

        def take(timeout: float | None = None) -> bool:
            index, places, out = answers.get(timeout=timeout)
            waiting.discard(index)
            if isinstance(out, BaseException):
                raise out
            return out is not None and self._keep(index, call, places, out)

        def rest() -> None:
            while waiting and not take():
                pass

        for i in turns:
            # 시도 예산과 같은 순서로 기록해야 다음 호출이 가장 먼저 밀린 서버부터 묻는다.
            sent_at, places, remaining = self._clock(), sorted(call.left), None
            if not repair and isinstance(self._primaries[i], openai_embedding.OpenAIEmbeddingFunction):
                if deadline is None:  # 첫 서버는 제 제한을 그대로 쓴다.
                    deadline = sent_at + openai_embedding._CONNECT_SECONDS
                elif (remaining := deadline - sent_at) <= 0:
                    skipped.append(i)
                    unsent.add(i)
                    with self._state_lock:
                        if self._failures[i]:  # 마지막 답이 거부였고 그 뒤에 답한 적이 없다. 오래됐어도 까닭은 그것이다.
                            call.refused[i] = self._refused[i]
                    continue
            waiting.add(i)
            with self._state_lock:
                checking = not repair and i not in self._checking and self._recent_failure(i)
                if checking:
                    self._checking.add(i)
                # 줄인 제한을 넘긴 서버는 다른 질문이 확인하는 중이어도 짧게 기다린다. 이어지는 질문이 2초씩 늦지 않는다.
                if checking or (not repair and sent_at < self._brief_until[i]):
                    checks.add(i)
            try:
                threading.Thread(target=ask, args=(i, places, checking, remaining), name="embedding-primary", daemon=True).start()
            except RuntimeError:  # 스레드를 더 만들 수 없다. 여기서 묻는다.
                ask(i, places, checking, remaining)
            except BaseException:
                if checking:
                    finish(i)
                raise
            with suppress(queue.Empty):
                while waiting:  # 늦은 오류가 와도 다시 재지 않는다. 남은 서버에 보낼 연결 예산이 줄기 때문이다(#1439).
                    if take(max(0.0, sent_at + _ASK_NEXT_AFTER - self._clock())):
                        return rest
        while not waiting.issubset(checks):
            if take():
                break
        return rest

    @property
    def remotes(self) -> list[Any]:
        """primary 의 목록. 하나씩 물어 볼 때 쓴다."""
        return list(self._primaries)

    @property
    def fallback_calls(self) -> int:
        """폴백(로컬 GGUF, CPU)으로 처리한 배치 수."""
        return int(self._usage.snapshot()["fallback_calls"] or 0)

    @property
    def primary_calls(self) -> int:
        """primary(원격 GPU)로 처리한 배치 수."""
        return int(self._usage.snapshot()["primary_calls"] or 0)

    def __call__(self, input: list[str]) -> list[list[float]]:
        """healthy 한 primary 를 순서대로 시도 → 전부 실패/unhealthy 시 fallback.
        장문은 윈도우 분할→개별 임베딩→mean pooling+L2 정규화로 벡터 1개 복원."""
        if not input:
            return []
        expanded: list[str] = []
        spans: list[tuple[int, int]] = []
        for text in input:
            ws = _split_windows(text)
            spans.append((len(expanded), len(expanded) + len(ws)))
            expanded.extend(ws)

        vecs, from_fallback = self._embed_chain(expanded)

        if len(expanded) == len(input):
            _record_backend(from_fallback)
            return vecs
        out: list[list[float]] = []
        for a, b in spans:
            # 쓸 수 없는 창을 합치면 나머지 창만 담은 벡터가 된다. 그 창을 그대로 돌려줘 저장소가 거부하게 한다(#967, #1439).
            bad = [v for v in vecs[a:b] if not usable_vector(v)]
            if bad or b - a == 1:
                out.append(bad[0] if bad else vecs[a])
            else:
                n = b - a
                dim = len(vecs[a])
                pooled = [sum(vecs[j][k] for j in range(a, b)) / n for k in range(dim)]
                out.append(l2_normalize(pooled))
        # #709: 풀링이 예외로 끝나면 이 줄에 닿지 않아 기록이 바뀌지 않는다.
        _record_backend(from_fallback)
        return out

    # ------------------------------------------------------------------
    # 헬스 TTL 관리 (primary 별 독립)
    # ------------------------------------------------------------------

    def _is_retry_target(self, index: int) -> bool:
        """연속 실패 횟수가 양수이고 그 실패 기록이 오래되지 않았으면 True(#594)."""
        with self._state_lock:
            return self._recent_failure(index)

    def _recent_failure(self, index: int) -> bool:
        """호출자가 상태 잠금을 쥐고 읽는다."""
        return self._failures[index] > 0 and self._clock() < self._unhealthy_until[index] + _FAILURE_MEMORY_SECONDS

    def _mark_unhealthy(self, index: int, refused: str, outage: int) -> None:
        """연속 실패 횟수를 올리고 건너뜀 기한을 정한다. 간격은 health_ttl 에서
        시작해 실패마다 두 배가 되며 max(max_backoff, health_ttl) 에서 멈춘다.
        지수는 20 에서 자른다(큰 횟수에서 부동소수 넘침 방지).

        ``outage`` 는 요청을 보낼 때 읽은 ``_outages`` 다. 그 뒤에 다른 요청의 실패를 이미 셌으면 다시 세지 않는다. 서버가
        멈추면 질문 여럿이 그 답을 함께 기다리다 차례로 실패한다. 장애는 하나다(#1254)."""
        with self._state_lock:
            if outage != self._outages[index]:
                return
            self._refused[index] = refused
            self._outages[index] += 1
            self._failures[index] += 1
            failures = self._failures[index]
            cap = max(self._max_backoff, self._health_ttl)
            interval = min(self._health_ttl * 2 ** min(failures - 1, 20), cap)
            self._unhealthy_until[index] = self._clock() + interval
            self._brief_until[index] = 0.0  # 이제 장애다. 다음 확인은 장애의 규칙을 따른다.
        logger.info(
            "primary(%s) 를 %.0fs 동안 건너뜀 (연속 실패 %d회)",
            _label(index),
            interval,
            failures,
        )

    def retry_now(self) -> None:
        """건너뛰는 중인 primary 를 다음 호출이 다시 시도하게 한다(#1268). 요청은 보내지 않는다. 연속 실패 횟수와
        시도 예산은 그대로다. 글마다 실패를 가려야 하는 수리 명령이 쓴다."""
        with self._state_lock:
            now = self._clock()
            self._unhealthy_until = [min(until, now) for until in self._unhealthy_until]

    def force_check(self) -> bool:
        """모든 primary 를 핑해 성공한 것의 TTL 을 해제한다(선택). 운영
        스크립트에서 사용 가능. 하나라도 healthy 해지면 True 반환. 원격이 없으면 건너뛸 것도 없으므로 True 다(#1443)."""
        any_healthy = not self._primaries
        for i, ef in enumerate(self._primaries):
            if hasattr(ef, "ping") and ef.ping():
                with self._state_lock:
                    self._unhealthy_until[i] = self._brief_until[i] = 0.0
                    self._failures[i] = 0
                any_healthy = True
                logger.info("primary(%s) 헬스체크 성공 → 폴백 해제", _label(i))
        return any_healthy
