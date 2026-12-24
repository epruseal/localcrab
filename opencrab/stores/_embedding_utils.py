"""Shared helpers for embedding store backends."""

from __future__ import annotations

import math
import re


class EmbeddingAnswerError(RuntimeError):
    """임베딩은 돌아왔지만 설정한 모델의 것이 아니다(#1233).

    문장에는 모델의 이름과 차원만 담는다. 주소를 담지 않으므로 기록에 그대로 적는다(#593).
    """


class LocalModelUnavailableError(RuntimeError):
    """로컬 대체 모델을 쓸 수 없다: 설치되지 않았거나, 내려받지 못했거나, 설정한 모델과 다르다(#1241)."""


def kure_version(model: str) -> float | None:
    """모델의 이름이 가리키는 KURE의 판. ``kure`` 뒤의 첫 ``v`` 번호이고, 번호가 없으면 1, KURE가 아니면 ``None``이다.

    서버마다 이름이 다르다(``text-embedding-kure-v1``, ``nlpai-lab/KURE-v1``, ``kure``).
    """
    _, kure, rest = model.casefold().partition("kure")
    if not kure:
        return None
    found = re.search(r"v(\d+(?:\.\d+)?)", rest)
    return float(found.group(1)) if found else 1.0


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
