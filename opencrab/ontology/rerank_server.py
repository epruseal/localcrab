"""The client of a cross-encoder server that ranks query results again (#663).

``POST {base}/rerank`` with the question and the texts. The request has the texts under both
names in use: ``texts`` (Text Embeddings Inference) and ``documents`` (vLLM, Infinity, llama.cpp).
The answer is a list of ``{index, score}`` or ``{"results": [{index, relevance_score}]}``.

The request holds the question and the texts only, no pack name and no id. The log holds neither
of them, nor the address or the answer of the server (#593).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import httpx

# The import also installs the filter that keeps addresses out of the "httpx" log (#593).
from opencrab.stores import openai_embedding as _openai_embedding  # noqa: F401

logger = logging.getLogger(__name__)

# A slow or closed server must not add its timeout to each query. A 4xx answer comes at once and
# can be about one question only, such as a too long one, so it starts no pause.
PAUSE_SECONDS = 60.0


class RerankFailedError(Exception):
    """The server gave no scores for this question, or it is in its pause."""


def _scores_in_order(answer: Any, count: int) -> list[float]:
    """The score of each text in the order of the request. ``ValueError`` when one is missing or no number.

    A status of 200 proves nothing: a server can answer so to an address that it does not know.
    """
    rows = answer.get("results") if isinstance(answer, dict) else answer
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("another number of scores than texts")
    scores: dict[int, float] = {}
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        score = row.get("relevance_score", row.get("score")) if isinstance(row, dict) else None
        if type(index) is not int or type(score) not in (int, float) or not math.isfinite(score):
            raise ValueError("a row without an index and a finite score")
        scores[index] = float(score)
    if set(scores) != set(range(count)):
        raise ValueError("indexes that do not match the texts")
    return [scores[index] for index in range(count)]


def _sendable(text: str) -> str:
    """``text`` without lone surrogates, which UTF-8 cannot write."""
    return text.encode("utf-8", "replace").decode("utf-8")


class RerankServer:
    """``timeout`` bounds each wait of a request: the connection, the sending and each read."""

    def __init__(self, api_base: str, *, model: str = "", api_key: str = "", timeout: float = 3.0) -> None:
        self._url = f"{api_base.rstrip('/')}/rerank"
        self._model = model
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._timeout = timeout
        self._paused_until = -math.inf

    def scores(self, question: str, texts: list[str]) -> list[float]:
        """One score for each text. ``RerankFailedError`` on every failure and in the pause after one."""
        if time.monotonic() < self._paused_until:
            raise RerankFailedError
        texts = [_sendable(text) for text in texts]
        body: dict[str, Any] = {"query": _sendable(question), "documents": texts, "texts": texts, "truncate": True}
        if self._model:
            body["model"] = self._model
        try:
            response = httpx.post(self._url, json=body, headers=self._headers, timeout=self._timeout)
            response.raise_for_status()
            return _scores_in_order(response.json(), len(texts))
        except Exception as exc:  # noqa: BLE001 -- each failure has the same answer: the order without the model
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
            pauses = not 400 <= status < 500
            if pauses:
                self._paused_until = time.monotonic() + PAUSE_SECONDS
            logger.warning(
                "The rerank server gave no scores (%s%s).%s", type(exc).__name__, f" {status}" if status else "",
                f" No request goes to it for {PAUSE_SECONDS:.0f} s." if pauses else "",
            )
            raise RerankFailedError from None
