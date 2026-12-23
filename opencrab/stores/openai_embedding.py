"""
OpenAI 호환 임베딩 함수

표준 OpenAI `/v1/embeddings` 엔드포인트를 httpx 로 직접 호출한다. LM Studio,
Ollama, vLLM, Text-Embeddings-Inference, 실제 OpenAI API 등 동일 스펙을 구현한
모든 서버에서 동작한다.

기본 모델은 한국어 검색용 KURE-v1(1024d)이다.

대안:
  - openai 패키지 사용: 추가 의존성이 필요해 제외.
  - sentence-transformers 직접: CPU 환경에서 느림 → 로컬 GGUF 폴백으로 대체.
  - httpx 직접 호출(채택): 의존성 최소(httpx 만 사용).

인증:
  - api_key 가 주어지면 Authorization: Bearer 헤더를 보낸다(실제 OpenAI /
    인증 게이트웨이용). 미설정 시 헤더 없이 호출(LM Studio 등 무인증 서버).
"""

import logging
from typing import Any

import httpx

from opencrab.stores._embedding_utils import l2_normalize

logger = logging.getLogger(__name__)

# httpx 는 응답을 받을 때마다 "httpx" logger 에 요청 URL 을 INFO 로 기록한다
# ('HTTP Request: POST <URL> "HTTP/1.1 200 OK"'). 운영 기본 수준(INFO)에서 임베딩 호출마다
# 엔드포인트 URL(사용자 정보 포함)이 남는다(#593). 이 logger 에 URL 인자를 고정 문구로 바꾸는
# filter 를 건다. 메서드와 상태 코드는 남는다. filter 는 이 logger 에 직접 기록된 레코드에만
# 적용되고 프로세스 안의 다른 httpx 호출에도 같이 적용된다. httpcore 의 DEBUG 기록(호스트와
# 포트를 담는다)은 대상이 아니다.
REDACTED_URL = "<url redacted>"


class _HttpxUrlRedactionFilter(logging.Filter):
    """"httpx" logger 레코드의 URL 인자를 :data:`REDACTED_URL` 로 바꾼다(#593)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(_is_url(a) for a in args):
            record.args = tuple(REDACTED_URL if _is_url(a) else a for a in args)
        return True


def _is_url(value: object) -> bool:
    return isinstance(value, httpx.URL) or (isinstance(value, str) and "://" in value)


def _install_httpx_url_redaction() -> None:
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _HttpxUrlRedactionFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_HttpxUrlRedactionFilter())


_install_httpx_url_redaction()


def _in_input_order(items: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """응답 항목을 입력 순서로 놓는다. 입력과 하나씩 짝지을 수 없으면 ``RuntimeError``다(#1074).

    항목의 ``index``는 그 벡터가 몇 번째 입력의 것인지다. 모든 항목에서 없거나 ``null``이면 배열 순서가 입력
    순서다.
    항목 수를 요청마다 본다. 배치 여럿이나 장문 창을 합친 뒤에는 넘친 수와 모자란 수가 가려진다.
    """
    if len(items) != count:
        raise RuntimeError(f"Embedding server returned {len(items)} vectors for {count} texts.")
    places = [item.get("index") for item in items]
    if all(place is None for place in places):
        return items
    if any(type(place) is not int for place in places) or sorted(places) != list(range(count)):
        raise RuntimeError("Embedding server returned indexes that do not match the texts.")
    return sorted(items, key=lambda item: item["index"])


class OpenAIEmbeddingFunction:
    """OpenAI 호환 /v1/embeddings 호출 EF.

    Parameters
    ----------
    api_base : str
        예: "http://localhost:1234/v1" 또는 "https://api.openai.com/v1"
    model : str
        임베딩 모델 id. 예: "text-embedding-kure-v1", "text-embedding-3-small"
    dim : int
        임베딩 차원 (KURE = 1024). 검증·로그용; 실제 clip 은 없음.
    timeout : float
        HTTP 타임아웃(초). 기본 30s. 네트워크 지연에 따라 조정.
    batch : int
        한 번에 보낼 최대 문자열 수. 서버 단일 요청 제한에 맞게 조정.
    api_key : str | None
        주어지면 Authorization: Bearer 헤더로 전송. 무인증 서버(LM Studio 등)는
        None(또는 빈 문자열)로 두면 헤더 없이 호출.
    """

    def __init__(
        self,
        api_base: str,
        model: str,
        dim: int = 1024,
        timeout: float = 30.0,
        batch: int = 32,
        api_key: str | None = None,
    ) -> None:
        self._api_base = api_base.rstrip("/")
        self._model = model
        self._dim = dim
        self._timeout = timeout
        self._batch = batch
        self._api_key = api_key or None

    @property
    def api_base(self) -> str:
        """호출 대상 엔드포인트. 로그에는 싣지 않는다(#593). 로그는 인덱스
        라벨(primary[i])로 엔드포인트를 구분한다."""
        return self._api_base

    def __call__(self, input: list[str]) -> list[list[float]]:
        """텍스트 리스트 → 임베딩 리스트 (batch 단위 처리)."""
        if not input:
            return []
        result: list[list[float]] = []
        for i in range(0, len(input), self._batch):
            chunk = input[i : i + self._batch]
            result.extend(self._embed_batch(chunk))
        return result

    # ------------------------------------------------------------------
    # 헬스체크
    # ------------------------------------------------------------------

    def ping(self) -> bool:
        """서버가 응답하면 True. ResilientEF 헬스 TTL 캐시에서 사용."""
        try:
            resp = httpx.get(
                f"{self._api_base}/models",
                headers=self._headers(),
                timeout=5.0,
            )
            return resp.status_code == 200
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 내부
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        """api_key 가 설정된 경우에만 Authorization 헤더를 반환."""
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        resp = httpx.post(
            f"{self._api_base}/embeddings",
            json={"model": self._model, "input": texts},
            headers=self._headers(),
            timeout=self._timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        vecs = [item["embedding"] for item in _in_input_order(data["data"], len(texts))]
        # KURE 등은 이미 L2 정규화된 벡터를 반환하나, 안전하게 재정규화.
        return [l2_normalize(v) for v in vecs]
