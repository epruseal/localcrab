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
import math
import re
import threading
import time
from typing import Any

import httpx

from opencrab.stores._embedding_utils import (
    EmbeddingAnswerError,
    l2_normalize,
    require_dim,
    told_kure_version,
)

logger = logging.getLogger(__name__)

# 연결을 기다리는 상한(초)이다(#1428). 모델을 올리는 서버도 연결은 바로 받는다. 연결되지 않는 서버를 답의 제한
# 시간까지 기다리지 않는다. 첫 연결 요청이 사라져도 1초 뒤에 다시 보내는 것까지 기다린다.
_CONNECT_SECONDS = 2.0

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


# 다른 이름으로 답한 서버의 목록을 다시 읽는 간격(초).
_MODELS_AGE = 600.0


def _shown(name: str) -> str:
    """기록과 오류에 적을 모델의 이름. 서버가 주는 값이므로 주소와 폴더는 적지 않는다(#593, #906).

    ``조직/이름``은 그대로 적는다. 그 밖에 빗금이 있으면 모델 파일의 경로일 수 있어 마지막 조각만 적는다.
    """
    if "://" not in name and not re.fullmatch(r"\w[\w.-]*/[^/\\]+", name):
        name = re.split(r"[/\\]", name)[-1]
    if not name or "://" in name:
        return "<name redacted>"
    return "".join(ch if ch.isalnum() or ch in ".-_/:@+" else "?" for ch in name[:80])


class ConnectBudgetError(httpx.ConnectTimeout):
    """질문의 남은 연결 예산으로 줄인 제한 안에 연결하지 못했다. 온전한 제한으로 물으면 답할 수 있다(#1439)."""


class OpenAIEmbeddingFunction:
    """OpenAI 호환 /v1/embeddings 호출 EF.

    Parameters
    ----------
    api_base : str
        예: "http://localhost:1234/v1" 또는 "https://api.openai.com/v1"
    model : str
        임베딩 모델 id. 예: "text-embedding-kure-v1", "text-embedding-3-small"
    dim : int
        임베딩 차원 (KURE = 1024). 서버가 다른 차원으로 답하면 EmbeddingAnswerError다. 옳은 벡터 사이의 몇 개만
        틀리면 그 자리가 영벡터다(#1476).
    timeout : float
        HTTP 타임아웃(초). 기본 30s. 네트워크 지연에 따라 조정. 연결은 이 값과 2초 가운데 작은 쪽까지만 기다린다.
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
        # 다른 이름으로 답한 서버의 마지막 목록(이름: root), 그것을 다시 읽을 시각, 경고한 이름(#1233).
        self._listed: dict[str, Any] = {}
        self._reread_at = -math.inf
        self._warned: set[str] = set()
        self._list_lock = threading.Lock()

    @property
    def api_base(self) -> str:
        """호출 대상 엔드포인트. 로그에는 싣지 않는다(#593). 로그는 인덱스
        라벨(primary[i])로 엔드포인트를 구분한다."""
        return self._api_base

    def __call__(self, input: list[str], *, first_connect: float | None = None) -> list[list[float]]:
        """질문의 남은 연결 예산은 첫 묶음에만 적용한다. 다음 묶음은 서버가 이미 답한 뒤다."""
        if not input:
            return []
        result: list[list[float]] = []
        for i in range(0, len(input), self._batch):
            chunk = input[i : i + self._batch]
            result.extend(self._embed_batch(chunk, first_connect if i == 0 else None))
        return result

    # ------------------------------------------------------------------
    # 헬스체크
    # ------------------------------------------------------------------

    def ping(self) -> bool:
        """서버가 응답하면 True. ResilientEF 헬스 TTL 캐시에서 사용."""
        try:
            return self._get_models().status_code == 200
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 내부
    # ------------------------------------------------------------------

    def _get_models(self) -> httpx.Response:
        return httpx.get(f"{self._api_base}/models", headers=self._headers(), timeout=5.0)

    def _check_model(self, answered: Any) -> None:
        """응답의 ``model``이 요청한 모델인지 본다(#1233).

        서버가 두 이름을 모두 목록에 두면 서로 다른 모델이므로 그 벡터를 거부한다. 두 항목의 ``root``가 같으면 한 모델의
        두 이름이다(vLLM). 답한 이름이 목록에 없으면 같은 모델의 다른 이름일 수 있다. 모델 하나만 띄우는 서버, 별칭을 주는
        게이트웨이, 판을 붙여 답하는 서버가 그렇다. 그때는 벡터를 쓰고 이름마다 경고를 한 번 남긴다. 목록을 읽지
        못하면 앞서 읽은 목록을 쓴다. 두 이름이 KURE의 다른 판이면 목록을 읽지 않고 거부한다. 차원이 같아 뒤에서 드러나지 않는다.
        """
        if not isinstance(answered, str) or not answered or answered.casefold() == self._model.casefold():
            return
        refusal = EmbeddingAnswerError(
            f"the embedding server answered with model {_shown(answered)}, not {_shown(self._model)}; "
            "if they are the same model, set OPENAI_EMBED_MODEL to the name in the answer"
        )
        if len({told_kure_version(self._model), told_kure_version(answered)} - {None}) > 1:
            raise refusal
        # 한 스레드만 읽고 나머지는 기다린다. 늦게 온 앞의 목록이 새 목록을 덮지 않는다.
        with self._list_lock:
            if time.monotonic() >= self._reread_at:
                read = self._read_models()
                if read is not None:
                    self._listed = read
                self._reread_at = time.monotonic() + _MODELS_AGE
            listed = self._listed
        asked, name = self._model.casefold(), answered.casefold()
        if asked in listed and name in listed:
            if listed[asked] and listed[asked] == listed[name]:
                return
            raise refusal
        if name not in self._warned:
            self._warned.add(name)
            logger.warning(
                "임베딩 서버가 다른 이름으로 답했다. 벡터는 쓴다: 요청 %s, 응답 %s", _shown(self._model), _shown(answered))

    def _read_models(self) -> dict[str, Any] | None:
        """``/models``의 이름과 ``root``. 읽지 못하면 ``None``이다."""
        try:
            resp = self._get_models()
            resp.raise_for_status()
            items = resp.json()["data"]
            return {item["id"].casefold(): item.get("root") for item in items} if isinstance(items, list) else None
        except Exception:  # noqa: BLE001 -- 목록이 없는 서버도 있다. 임베딩은 이미 받았다.
            return None

    def _headers(self) -> dict[str, str]:
        """api_key 가 설정된 경우에만 Authorization 헤더를 반환."""
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def _embed_batch(self, texts: list[str], first_connect: float | None = None) -> list[list[float]]:
        limit = min(self._timeout, _CONNECT_SECONDS)
        connect = limit if first_connect is None else min(limit, first_connect)
        try:
            resp = httpx.post(
                f"{self._api_base}/embeddings",
                json={"model": self._model, "input": texts},
                headers=self._headers(),
                timeout=httpx.Timeout(self._timeout, connect=connect),
            )
        except httpx.ConnectTimeout as exc:
            if connect < limit:
                raise ConnectBudgetError("the connection budget of the question ran out") from exc
            raise
        resp.raise_for_status()
        data = resp.json()
        vecs = [item["embedding"] for item in _in_input_order(data["data"], len(texts))]
        # 옳은 길이가 하나도 없으면 다른 모델의 답이다. ``null``과 빈 배열은 길이를 말하지 않는다(#1476).
        given = [v for v in vecs if v]
        if self._dim not in map(len, given):
            require_dim(given, self._dim, "the embedding server")
        self._check_model(data.get("model"))
        return [self._unit(v) for v in vecs]

    def _unit(self, vector: Any) -> list[float]:
        """길이가 1인 벡터. 벡터가 아니면 영벡터이고, 부른 쪽이 그 글만 다시 묻거나 거부한다(#1439, #1476).

        KURE 등은 이미 L2 정규화된 벡터를 반환하나, 안전하게 재정규화.
        """
        try:
            if len(vector) == self._dim:
                return l2_normalize(vector)
        except (TypeError, OverflowError):  # ``null``이거나 원소를 수로 쓸 수 없다.
            pass
        return [0.0] * self._dim
