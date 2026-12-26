"""연결 문자열을 비밀번호 없이 출력한다(#713).

출력, 기록, 예외 문장에 데이터베이스 URL을 실을 때 쓴다. 진단에 필요한 방식, 사용자, 호스트, 포트, DB 이름은
남기고 비밀번호와 질의 문자열은 싣지 않는다.

해석은 SQLAlchemy ``make_url``을 쓴다. 이 저장소의 PostgreSQL 엔진이 같은 해석으로 연결하기 때문이다. 해석기가
비밀번호 일부를 다른 칸으로 읽을 수 있는 입력은 전체를 가린다(fail closed).

- 인코딩하지 않은 ``@``가 둘 이상이면 비밀번호의 ``@`` 뒤가 호스트로 읽힌다(``u:pa@ss@h`` -> 호스트 ``ss@h``).
- ``@``가 하나인데 사용자 칸이 해석되지 않으면 ``@`` 앞의 글자가 호스트나 DB 이름으로 읽힌다
  (``us/er:pw@h/db`` -> DB 이름 ``er:pw@h/db``).
- ``@`` 앞에 ``?``가 있으면 질의 문자열이 사용자 칸으로 읽힌다(``h?password=A@B`` -> 사용자 ``h?password=A``).
- ``#``이 있으면 fragment가 호스트나 DB 이름으로 읽힌다(``h#A`` -> 호스트 ``h#A``). 데이터베이스 URL은 fragment를
  쓰지 않는다.
- 표시할 문자열에 해석된 비밀번호가 들어 있으면 가린다. 사용자 이름이나 DB 이름이 비밀번호와 같은 URL이 그 예다.
- 해석이 실패하면 예외 문장이 입력의 일부를 담는다(호스트를 빠뜨린 ``u:<비밀번호>/db``는 비밀번호를 포트로 읽어
  ``int()`` 오류 문장에 싣는다). 그래서 해석 실패는 고정 문구만 낸다.
- UTF-8로 바꿀 수 없는 문자열(UTF-8이 아닌 바이트의 surrogate escape)은 가린다.
- 여러 호스트를 쉼표로 적은 URL(``h1:5432,h2:5432``)은 해석이 실패하므로 가려진다.

연결 실패의 예외 문장은 이 모듈이 다루지 않는다. 드라이버가 DSN의 일부(``?dsn=`` 값, 다른 칸으로 읽힌 비밀번호)를
문장에 옮길 수 있고 그 형식을 다 알 수 없다. 그래서 그 문장은 ``db_errors.safe_error_text``(형 이름과 SQLSTATE 같은
식별자)로 바꾸고, 어느 대상인지는 ``redacted_url``로 따로 보인다.

한계: 호스트를 빠뜨린 입력은 정상 URL과 구별되지 않을 때가 있다. ``u:1234/db``는 비밀번호 ``1234``를 포트로,
``u:12/34/db``는 ``12``를 포트로 ``34/db``를 DB 이름으로, ``u:abc@def/db``는 ``def``를 호스트로 보인다. libpq도 같은
칸으로 읽으므로 표시는 실제 연결 대상과 같다.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

__all__ = ["HIDDEN_URL", "redacted_url"]

HIDDEN_URL = "[redacted URL]"
_MASK = "***"


def _parse(url: object) -> Any:
    """비밀번호를 다른 칸으로 읽을 위험이 없을 때만 ``make_url`` 결과를 낸다. 아니면 ``None``이다."""
    if not isinstance(url, str) or not url.strip() or "#" in url:
        return None
    try:
        url.encode("utf-8")  # a surrogate escape (bytes that are not UTF-8) cannot be shown or quoted
    except UnicodeEncodeError:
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


def _file_url_text(url: Any) -> str:
    """해석된 ``URL``은 파일 경로로 만든 SQLite 주소만 보인다(#1279).

    문자열을 해석해 얻은 그 밖의 ``URL``은 비밀번호의 일부가 이미 다른 칸에 있을 수 있어 가린다.
    """
    text = f"sqlite:///{url.database}"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return HIDDEN_URL
    return text if url == type(url).create("sqlite", database=url.database) else HIDDEN_URL


def redacted_url(url: object) -> str:
    """출력용 URL. 비밀번호는 ``***``이고 질의 문자열은 있었다는 표시만 남는다. 가려야 하면 고정 문구다."""
    from sqlalchemy.engine import URL

    if isinstance(url, URL):
        return _file_url_text(url)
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
    password = parsed.password
    if password and any(form in text for form in {password, quote(password, safe="")}):
        return HIDDEN_URL
    return text
