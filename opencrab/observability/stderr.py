"""명령의 결과를 바꾸지 않고 표준 오류에 한 줄을 쓴다."""

import os
import sys
from contextlib import suppress


def write_stderr(line: str) -> None:
    """표준 오류가 없거나 쓰지 못하면 기록을 버린다."""
    stream = sys.stderr
    if stream is None:
        return
    with suppress(Exception):
        try:
            stream.write(line + "\n")
            stream.flush()
        except OSError:
            # 종료할 때 버퍼를 다시 비우다 실패하면 파이썬이 종료 코드를 120으로 바꾼다.
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), stream.fileno())
