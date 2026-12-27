"""예외를 올린 코드의 출처로 응답 문장을 고른다(#895).

응답에는 이 저장소가 호출자에게 쓴 안내만 싣는다. 드라이버, 라이브러리, 이 패키지 밖의 저장소 구현이 올린 예외의
문장은 저장된 값이나 SQL 문장을 담을 수 있다. 형(``ValueError`` 등)으로는 둘을 가를 수 없으므로 추적의 마지막
프레임 위치로 가른다.

판정: 마지막 프레임의 파일 이름이 절대 경로이고 ``opencrab`` 패키지 폴더 안이면 이 패키지가 올린 예외다. 추적이
없거나, 파일 이름이 ``<string>`` 같은 의사 이름이거나 상대 경로이거나, 판정이 실패하면 밖에서 올린 예외로 본다
(fail closed). 상대 경로와 의사 이름을 경로로 풀면 프로세스의 작업 폴더에 따라 판정이 바뀌므로 풀지 않는다.

한계: 이 패키지 코드가 저장된 값에 내장 함수(``int()`` 등)를 직접 불러 난 예외는 이 패키지가 올린 것으로 본다.
그래서 응답에 실을 예외 문장에는 저장된 값을 넣지 않는다. 다른 경로에서 컴파일한 ``.pyc``만 배포하면 모든 프레임이
밖으로 판정되어 안내 문장 대신 형 이름이 나간다. 누출은 없다.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TypeVar

__all__ = [
    "DiagnosticError", "NotStartedError", "OperatorActionError", "authored_text", "raised_in_package", "receipt_text",
    "request_error", "type_or_action", "with_log_reason",
]

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]


_Error = TypeVar("_Error", bound=BaseException)


def with_log_reason(exc: _Error, reason: str | None = None) -> _Error:
    """형을 유지하고 운영 기록용 사유를 붙인다. 생략하면 예외 문장을 쓴다."""
    if reason is None:
        try:
            reason = str(exc)
        except Exception:  # noqa: BLE001 - 원래 실패를 가리지 않는다.
            reason = ""
    exc.log_reason = reason  # type: ignore[attr-defined]
    return exc


class DiagnosticError(RuntimeError):
    """운영 기록에 덧붙일 안전한 사유를 받는다. 생략하면 형 이름만 남긴다."""

    def __init__(self, message: str, *, log_reason: str = "") -> None:
        super().__init__(message)
        self.log_reason = log_reason


class OperatorActionError(RuntimeError):
    """원인과 운영자의 조치를 고정 문장으로 적은 예외(#947).

    문장에 외부 경로, 호스트 이름, 팩 이름, 설정값과 저장된 내용을 넣지 않는다. 데이터 폴더 안의 상대 파일 이름은 허용한다.
    운영 기록과 응답, 영수증에 이 안내를 싣는다.
    """

    def action(self) -> str:
        """문자열 변환이 실패해도 기록과 응답에 형 이름을 남긴다."""
        try:
            return str(self)
        except Exception:  # noqa: BLE001 - 실패 처리 중에 원래 오류를 가리지 않는다.
            return ""


class NotStartedError(Exception):
    """쓰기가 첫 저장 전에 끝났으므로 호출자가 그대로 다시 보내도 되는 예외(#1054).

    예외 문장에는 잠금 파일의 경로가 들 수 있다. 응답에는 형 이름과 ``ADVICE``만 싣는다.
    """

    ADVICE = "the write did not start; send it again"


def type_or_action(exc: BaseException) -> str:
    """응답과 영수증에 실을 예외 표시. 형 이름이고, 운영자가 조치할 예외면 고정 문장을 붙인다."""
    name = type(exc).__name__
    if isinstance(exc, OperatorActionError) and (action := exc.action()):
        return f"{name}: {action}"
    return name


def request_error(exc: BaseException) -> str:
    """요청 하나가 통째로 끝난 자리(MCP 도구, REST)의 예외 표시.

    ``NotStartedError``의 안내는 여기서만 붙인다. 여러 줄을 하나씩 저장하는 적재 명령에서는 앞줄이 이미 저장됐을
    수 있으므로 쓰지 않는다.
    """
    if isinstance(exc, NotStartedError):
        return f"{type(exc).__name__}: {exc.ADVICE}"
    return type_or_action(exc)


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
