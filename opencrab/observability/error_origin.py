"""예외를 올린 코드의 출처로 응답 문장을 고른다(#895).

응답에는 이 저장소가 호출자에게 쓴 안내만 싣는다. 드라이버, 라이브러리, 이 패키지 밖의 저장소 구현이 올린 예외의
문장은 저장된 값이나 SQL 문장을 담을 수 있다. 형(``ValueError`` 등)으로는 둘을 가를 수 없으므로 추적의 마지막
프레임 위치로 가른다.

판정: 마지막 프레임의 파일 이름이 절대 경로이고 ``opencrab`` 패키지 폴더 안이면 이 패키지가 올린 예외다. 추적이
없거나, 파일 이름이 ``<string>`` 같은 의사 이름이거나 상대 경로이거나, 판정이 실패하면 밖에서 올린 예외로 본다
(fail closed). 상대 경로와 의사 이름을 경로로 풀면 프로세스의 작업 폴더에 따라 판정이 바뀌므로 풀지 않는다.

한계: 이 패키지 코드가 저장된 값에 내장 함수(``int()`` 등)를 직접 불러 난 예외는 이 패키지가 올린 것으로 본다.
그래서 이 패키지의 예외 문장에는 저장된 값을 넣지 않는다. 다른 경로에서 컴파일한 ``.pyc``만 배포하면 모든 프레임이
밖으로 판정되어 안내 문장 대신 형 이름이 나간다. 누출은 없다.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["authored_text", "raised_in_package", "receipt_text"]

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def raised_in_package(exc: BaseException) -> bool:
    """추적의 마지막 프레임이 이 패키지 안이면 참이다. 그 밖의 모든 경우는 거짓이다."""
    try:
        tb = exc.__traceback__
        if tb is None:
            return False
        while tb.tb_next is not None:
            tb = tb.tb_next
        filename = tb.tb_frame.f_code.co_filename
        if not isinstance(filename, str) or not os.path.isabs(filename):
            return False
        return Path(filename).resolve().is_relative_to(_PACKAGE_ROOT)
    except Exception:  # noqa: BLE001 - fail closed
        return False


def authored_text(exc: BaseException) -> str | None:
    """이 패키지가 올린 예외면 그 문장을, 아니면 ``None``을 돌려준다. ``__str__``이 실패해도 ``None``이다."""
    if not raised_in_package(exc):
        return None
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - a broken __str__ must not break the response
        return None
    return text if type(text) is str else None


def receipt_text(exc: BaseException) -> str:
    """영수증과 항목 오류 목록용. 이 패키지가 올린 예외면 문장, 아니면 형 이름이다."""
    text = authored_text(exc)
    return text if text is not None else type(exc).__name__
