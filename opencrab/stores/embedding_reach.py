"""원격 임베딩이 긴 글을 끝까지 읽는지 본다(#967).

잘린 벡터를 찾는 진단(``scripts/find_truncated_vectors.py``)과 그 벡터를 다시 만드는 수리
(``packs repair-rows --rebuild-vectors``)가 같은 방법과 기준을 쓴다. 다르면 수리가 받은 원격의 벡터를 진단이 잘렸다고
할 수 있다. 서버는 글자가 아니라 토큰으로 자르므로 길이는 폴백 모델의 어휘로 센다.
"""
from __future__ import annotations

import math
import operator
import os
from collections.abc import Callable
from typing import Any

from opencrab.stores._embedding_utils import usable_vector
from opencrab.stores.llamacpp_embedding import _HF_FILENAME, _default_gguf_dir

REMOTE_LIMIT = 8192  # 원격 모델(KURE-v1)의 한도. 넘는 창은 원격도 자른다.
TAIL_CHARS = 1000  # 원격이 긴 입력을 스스로 자르는지 볼 때 창의 끝에 덧붙이는 글자 수
SAME = 0.999  # 두 벡터가 이만큼 가까우면 같은 글의 것으로 본다.


class TokenizerError(RuntimeError):
    """토큰을 셀 어휘가 없다. 문장에 경로를 넣지 않는다."""


class Tokenizer:
    """폴백 모델의 토크나이저. 어휘만 올리고 가중치는 읽지 않는다."""

    def __init__(self, model_path: str) -> None:
        if not model_path or not os.path.isfile(model_path):
            raise TokenizerError("폴백 모델 파일이 없다(LOCAL_GGUF_PATH)")
        try:
            from llama_cpp import Llama

            self._llm = Llama(model_path=model_path, vocab_only=True, n_ctx=64, n_batch=64, verbose=False)
        except Exception:
            # 라이브러리의 예외 문장은 경로를 담는다.
            raise TokenizerError("폴백 모델의 어휘를 읽지 못했다") from None

    def count(self, text: str) -> int:
        """시작과 끝 토큰을 넣은 토큰 수. 옛 폴백이 센 방법과 같다."""
        try:
            return len(self._llm.tokenize(text.encode("utf-8")))
        except Exception:
            # 라이브러리의 예외 문장은 글을 담는다.
            raise ValueError("토큰을 세지 못했다") from None


def fallback_model_path(settings: Any) -> str:
    """폴백이 쓰는 모델 파일. 없어도 내려받지 않는다."""
    return settings.local_gguf_path or os.path.join(_default_gguf_dir(), _HF_FILENAME)


def head(tokenizer: Any, text: str, most: int) -> str:
    """``most`` 토큰(시작과 끝 토큰을 넣어 센 수) 안에 드는 가장 긴 앞부분."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if tokenizer.count(text[:middle]) <= most:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def reads_to_the_end(embed: Callable[[list[str]], Any], tokenizer: Any, window: str) -> bool:
    """``embed``가 ``window``를 끝까지 읽는가. 끝에 다른 글자를 덧붙여도 벡터가 그대로면 그 앞에서 자른 것이다.

    덧붙인 글도 ``REMOTE_LIMIT`` 안에 들게 하므로, 한도에 가까운 창은 그만큼 앞부분으로 본다. 쓸 수 없는 벡터도 거짓이다.
    """
    base = head(tokenizer, window, REMOTE_LIMIT - TAIL_CHARS - 1)
    alone, longer = ([float(value) for value in vector] for vector in embed([base, f"{base} {base[:TAIL_CHARS][::-1]}"]))
    if not (usable_vector(alone) and usable_vector(longer)):
        return False
    return sum(map(operator.mul, alone, longer)) < SAME * math.hypot(*alone) * math.hypot(*longer)
