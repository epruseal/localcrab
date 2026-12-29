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


def _kure_versions(name: str) -> list[float]:
    return [float(a or b) for a, b in _KURE_VERSION.findall(name, name.index("kure"))] if "kure" in name else []


# 허깅페이스 캐시의 폴더(``models--조직--이름/snapshots/판의 해시``)에서 모델의 이름이 아닌 부분
_CACHE_PARTS = re.compile(r"models--(?:[^/\\]*--)?([^/\\]+)(?:[/\\]snapshots[/\\][0-9a-f]+(?![^/\\]))?")
_MODEL_FILES = (".gguf", ".safetensors", ".onnx", ".bin")  # 이름을 폴더에만 적는 모델 파일


def _nearest_versions(model: str) -> tuple[str, list[float]]:
    """견줄 경로와, 판이 적힌 이름 가운데 끝에서 가장 가까운 것의 판들. 이름은 경로의 한 마디다."""
    path = _CACHE_PARTS.sub(r"\1", model.casefold().rstrip("/\\"))
    return path, next(filter(None, map(_kure_versions, reversed(re.split(r"[/\\]", path)))), [])


def kure_version(model: str) -> float | None:
    """설정한 모델의 이름이 가리키는 KURE의 판. KURE가 아니거나 서로 다른 판이 함께 적혀 있으면 ``None``이다.

    ``kure`` 바로 뒤의 번호와 그 뒤의 ``v``가 붙은 번호이고, 없으면 1이다. 서버마다 이름이 다르다
    (``text-embedding-kure-v1``, ``nlpai-lab/KURE-v1``, ``kure``, ``KURE-3``). 마지막 이름에 판이 없으면 판이 적힌 가장 가까운
    폴더를 따른다(``KURE-v1/model.gguf``). 판이 없는 폴더(``kure-lab``)는 조직의 이름일 수 있다(#1439). 마지막 이름이 모델
    파일도 ``kure``도 아니면 판이 있는 폴더(``kure-v1-lab/bge-m3``)도 조직의 이름이다(#1476).
    1이면 ``told_kure_version``도 1이다. 다르면 받아들인 원격의 답에 KURE-v1의 폴백이 섞인다.
    """
    path, found = _nearest_versions(model)
    if "kure" not in re.split(r"[/\\]", path)[-1] and not (found and path.endswith(_MODEL_FILES)):
        return None
    found = found or _kure_versions(path) or [1.0]  # 판만 적은 폴더(``kure/v3/kure-q8_0.gguf``)
    return found[0] if len(set(found)) == 1 else None


def told_kure_version(model: str) -> float | None:
    """두 이름을 견줄 때의 판(#1233). ``kure_version``과 달리 모르는 판이 없다. 판이 여럿이면 처음 것이고, 판만 적은 폴더
    (``kure/v3``)와 판이 없는 폴더도 읽는다. 다른 판의 답을 놓치면 벡터가 섞인다."""
    path, found = _nearest_versions(model)
    found = found or _kure_versions(path)
    return found[0] if found else 1.0 if "kure" in path else None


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
