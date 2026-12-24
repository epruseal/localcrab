"""Shared helpers for embedding store backends."""

from __future__ import annotations

import math


class EmbeddingAnswerError(RuntimeError):
    """임베딩은 돌아왔지만 설정한 모델의 것이 아니다(#1233).

    문장에는 모델의 이름과 차원만 담는다. 주소를 담지 않으므로 기록에 그대로 적는다(#593).
    """


class LocalModelUnavailableError(RuntimeError):
    """로컬 대체 모델을 쓸 수 없다: 설치되지 않았거나, 내려받지 못했거나, 설정한 모델과 다르다(#1241)."""


def require_dim(vectors: list[list[float]], dim: int, who: str) -> list[list[float]]:
    """``vectors``의 차원이 설정과 같으면 그대로 돌려준다. 다르면 ``EmbeddingAnswerError``다."""
    for vector in vectors:
        if len(vector) != dim:
            raise EmbeddingAnswerError(f"{who} returned {len(vector)} dimensions, but EMBED_DIM is {dim}")
    return vectors


def l2_normalize(v: list[float]) -> list[float]:
    """Return ``v`` scaled to unit L2 norm; pass through near-zero vectors."""
    norm = math.sqrt(sum(x * x for x in v))
    if norm < 1e-9:
        return v
    return [x / norm for x in v]
