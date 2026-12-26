"""토큰 확인이 401이나 503으로 끝난 까닭을 줄여 적는다(#1256, #580, #601).

MCP와 REST가 하나씩 만든다. 까닭은 코드가 정한 낱말이다. 토큰, 그 일부와 해시, 헤더의 값과 예외의 문장은
적지 않는다. 줄의 뜻은 ``docs/observability-rules.md``의 "토큰 확인의 경계"에 있다.
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time

# 같은 까닭의 줄 사이의 가장 짧은 간격(초). 401은 토큰을 모르는 클라이언트가 되풀이할 수 있어 더 길다.
UNAVAILABLE_INTERVAL = 10.0
REFUSED_INTERVAL = 60.0
# 서버가 고쳐야 하는 401이다. 나머지는 클라이언트가 고친다.
_SERVER_FAULTS = ("no_store", "lookup_failed")


def credential_fault(header: str | None, presented: str | None = None) -> str:
    """쓸 토큰이 없는 요청의 까닭. ``header``는 ``Authorization`` 헤더의 값이다.

    ``presented``는 헤더가 없을 때 쿼리로 온 빈 토큰이다. 쿼리 토큰을 켠 서버만 준다. 헤더가 있으면 헤더가 정한다.
    """
    if header is None:
        return "no_credential" if presented is None else "empty_token"
    scheme = header.partition(" ")[0].lower()
    return "empty_token" if scheme in ("", "bearer") else "bad_header"


class AuthLog:
    """까닭마다 간격에 한 줄만 적는다. 그 사이의 횟수는 다음 줄에 붙인다."""

    def __init__(self, logger: logging.Logger, surface: str) -> None:
        self._logger = logger
        self._surface = surface
        self._lock = threading.Lock()
        self.seen: dict[str, tuple[float, int]] = {}  # 까닭: 마지막 줄의 시각, 그 뒤에 줄인 횟수

    def unavailable(self, reason: str) -> None:
        self._write(logging.WARNING, UNAVAILABLE_INTERVAL, reason, "check unavailable (%s); answering 503", reason)

    def refused(self, reason: str, error: str | None = None) -> None:
        """``error``는 ``db_errors.safe_error_text``가 만든 글이다."""
        level = logging.WARNING if reason in _SERVER_FAULTS else logging.INFO
        shown = reason if error is None else f"{reason}: {error}"
        self._write(level, REFUSED_INTERVAL, reason, "refused (%s); answering 401", shown)

    def _write(self, level: int, interval: float, reason: str, text: str, shown: str) -> None:
        # 시각을 읽고 적는 일까지 잠금 하나 안에서 한다. 그래야 줄의 순서가 표의 순서다.
        with self._lock, contextlib.suppress(Exception):  # 기록의 실패는 답을 바꾸지 않는다.
            now = time.monotonic()
            last, skipped = self.seen.get(reason, (None, 0))
            if last is not None and now - last < interval:
                self.seen[reason] = (last, skipped + 1)
                return
            self.seen[reason] = (now, 0)
            more = f"; {skipped} more since the last line" if skipped else ""
            self._logger.log(level, f"%s token {text}%s", self._surface, shown, more)
