"""Shared helpers for embedding store backends."""

from __future__ import annotations

import math
import re

from opencrab.observability.error_origin import DiagnosticError


class EmbeddingAnswerError(DiagnosticError):
    """모델 이름, 차원과 조치만 담은 안내를 기록에도 쓴다(#1233)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, log_reason=message)


class LocalModelUnavailableError(DiagnosticError):
    """로컬 대체 모델을 쓸 수 없다: 설치되지 않았거나, 내려받지 못했거나, 설정한 모델과 다르다(#1241)."""


# 이름에는 판이 아닌 수도 있다: 양자화(``Q8_0``, ``8bit``), 차원(``1024``), 날짜(``v20250101``).
_KURE_VERSION = re.compile(r"kure[\W_]*(\d{1,2}(?:\.\d+)?)(?![\da-z]|\.\d)|v(\d{1,2}(?:\.\d+)?)(?!\d)")


def kure_version(model: str) -> float | None:
    """모델의 이름이 가리키는 KURE의 판. KURE가 아니거나 서로 다른 판이 함께 적혀 있으면 ``None``이다.

    ``kure`` 바로 뒤의 번호와 그 뒤의 ``v``가 붙은 번호이고, 없으면 1이다. 서버마다 이름이 다르다
    (``text-embedding-kure-v1``, ``nlpai-lab/KURE-v1``, ``kure``, ``KURE-3``). 마지막 이름에서 읽는다. 거기에 ``kure``가
    없으면 판이 적힌 가장 가까운 폴더에서 읽는다(``KURE-v1/model.gguf``). 판이 없는 폴더(``kure-lab``)는 조직의 이름일 수 있다(#1439).
    """
    def read(name: str) -> set[float]:
        return {float(a or b) for a, b in _KURE_VERSION.findall(name, name.index("kure"))} if "kure" in name else set()

    *folders, last = re.split(r"[/\\]", model.casefold().rstrip("/\\"))
    found = read(last) or ({1.0} if "kure" in last else next(filter(None, map(read, reversed(folders))), set()))
    return found.pop() if len(found) == 1 else None


def require_dim(vectors: list[list[float]], dim: int, who: str) -> list[list[float]]:
    """``vectors``의 차원이 설정과 같으면 그대로 돌려준다. 다르면 ``EmbeddingAnswerError``다."""
    for vector in vectors:
        if len(vector) != dim:
            raise EmbeddingAnswerError(
                f"{who} returned {len(vector)} dimensions, but EMBED_DIM is {dim}"
            )
    return vectors


def l2_normalize(v: list[float]) -> list[float]:
    """Return ``v`` scaled to unit L2 norm; pass through near-zero vectors."""
    norm = math.sqrt(sum(x * x for x in v))
    if norm < 1e-9:
        return v
    return [x / norm for x in v]


def usable_vector(v: list[float]) -> bool:
    """유한하고 크기가 있는 벡터인가. NaN은 어느 비교에도 들지 않는다."""
    return 1e-9 < math.hypot(*v) < 1e38
