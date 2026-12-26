"""코드가 정한 오류 이름의 표지(#1261)."""
from __future__ import annotations


class ErrorName(str):
    """도구가 답의 ``error``에 싣는 고정 이름. 예: ``stale_source_locator``.

    ``tool_call`` 기록 줄은 이 표지가 있는 이름만 적는다. 입력, 저장된 값이나 예외의 문장으로 만들지
    않는다. 비교와 JSON에서는 보통 ``str``과 같다.
    """

    __slots__ = ()
