"""연결 문자열을 비밀번호 없이 출력한다(#713).

출력, 기록, 예외 문장에 데이터베이스 URL을 실을 때 쓴다. 진단에 필요한 방식, 사용자, 호스트, 포트, DB 이름은
남기고 비밀번호와 질의 문자열은 싣지 않는다.

해석은 SQLAlchemy ``make_url``을 쓴다. 이 저장소의 PostgreSQL 엔진이 같은 해석으로 연결하기 때문이다. 해석기가
비밀번호 일부를 다른 칸으로 읽는 입력은 전체를 가린다(fail closed).

- 인코딩하지 않은 ``@``가 둘 이상이면 비밀번호의 ``@`` 뒤가 호스트로 읽힌다(``u:pa@ss@h`` -> 호스트 ``ss@h``).
- ``@``가 하나인데 사용자 칸이 해석되지 않으면 ``@`` 앞의 글자가 호스트나 DB 이름으로 읽힌다
  (``us/er:pw@h/db`` -> DB 이름 ``er:pw@h/db``).
- ``@`` 앞에 ``?``가 있으면 질의 문자열이 사용자 칸으로 읽힌다(``h?password=A@B`` -> 사용자 ``h?password=A``).
- 해석이 실패하면 예외 문장이 입력의 일부를 담는다(호스트를 빠뜨린 ``u:<비밀번호>/db``는 비밀번호를 포트로 읽어
  ``int()`` 오류 문장에 싣는다). 그래서 해석 실패는 고정 문구만 낸다.

연결 실패의 예외 문장은 이 모듈이 다루지 않는다. 드라이버가 DSN의 일부(``?dsn=`` 값, 다른 칸으로 읽힌 비밀번호)를
문장에 옮길 수 있고 그 형식을 다 알 수 없다. 그래서 그 문장은 ``db_errors.safe_error_text``(형 이름과 SQLSTATE 같은
식별자)로 바꾸고, 어느 대상인지는 ``redacted_url``로 따로 보인다.

한계: 호스트를 빠뜨리고 비밀번호가 숫자뿐인 입력(``u:1234/db``)은 정상 URL과 구별되지 않는다. 그 숫자는 포트로
보인다.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

__all__ = ["HIDDEN_URL", "redacted_url"]

HIDDEN_URL = "[redacted: unparseable URL]"
_MASK = "***"


def _parse(url: object) -> Any:
    """비밀번호를 다른 칸으로 읽을 위험이 없을 때만 ``make_url`` 결과를 낸다. 아니면 ``None``이다."""
    if not isinstance(url, str) or not url.strip():
        return None
    at_count = url.count("@")
    if at_count > 1 or (at_count == 1 and "?" in url.split("@", 1)[0]):
        return None
    try:
        from sqlalchemy.engine import make_url

        parsed = make_url(url)
    except Exception:  # noqa: BLE001 -- 어떤 해석 실패든 입력을 싣지 않는다
        return None
    if at_count == 1 and parsed.username is None:
        return None
    return parsed


def redacted_url(url: object) -> str:
    """출력용 URL. 비밀번호는 ``***``이고 질의 문자열은 있었다는 표시만 남는다. 해석하지 못하면 고정 문구다."""
    parsed = _parse(url)
    if parsed is None:
        return HIDDEN_URL
    text = f"{parsed.drivername}://"
    if parsed.username is not None:
        text += quote(parsed.username, safe="")
        if parsed.password is not None:
            text += f":{_MASK}"
        text += "@"
    if parsed.host:
        text += f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    if parsed.port is not None:
        text += f":{parsed.port}"
    if parsed.database is not None:
        text += f"/{parsed.database}"
    if parsed.query:
        text += "?[query hidden]"
    return text
