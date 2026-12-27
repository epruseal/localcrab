"""운영 기록에 예외의 형과 진단 정보만 남긴다(#892, #909).

PostgreSQL 서버는 오류 문장에 값을 싣는다. 제약 위반의 ``DETAIL``은 행 값과 키 값을 담는다. 형 변환 오류의 첫
줄은 입력값을 담는다. ``LINE 1:`` 발췌도 값을 보인다. psycopg2는 매개변수를 클라이언트에서 문장에 넣어 보내므로
엔진의 ``hide_parameters=True``(#888)로는 이 값을 막지 못한다.

문장을 읽고 안전한 부분만 고르는 방식은 쓰지 않는다. ``scripts/_migration_tables.py``의 선례가 세 번 새었다.
진단 식별자와 별도 사유를 남긴다. 연쇄 전체가 이 패키지에서 직접 올린 RuntimeError 계열이면 문장도 남긴다.

:func:`install`은 ``opencrab`` 패키지 import 때 한 번 돈다. ``logging``의 기록 factory를 감싼다. 모든 logger에 아래 규칙을 적용한다.

- ``exc_info``: 정제한 추적(:func:`redacted_traceback`)을 ``exc_text``에 넣고 ``exc_info``를 비운다.
- ``msg``와 ``args``에 든 예외 객체: 연쇄 요약(:func:`redacted_chain_text`)으로 바꾼다.

잡히지 않은 예외의 세 hook과 CLI용 :func:`log_safe_text`는 :func:`needs_redaction`의 조건을 유지한다.

미리 문자열로 바꾼 예외는 알아보지 못한다. 기록에 넣을 요약은 :func:`redacted_chain_text`로 만든다.
``extra``는 factory 호출 뒤에 붙으므로 예외 객체를 ``extra``로 넘기지 않는다.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import sqlite3
import sys
import threading
import traceback
from collections.abc import Iterator, Mapping
from itertools import chain
from typing import Any

from opencrab.observability.error_origin import OperatorActionError, raised_in_package

try:  # psycopg2는 기본 의존성이다. 없는 설치에서는 정제할 PostgreSQL 오류도 없다.
    import psycopg2

    _PG_ERRORS: tuple[type[BaseException], ...] = (psycopg2.Error,)
except ImportError:  # pragma: no cover - psycopg2 is a base dependency
    _PG_ERRORS = ()

__all__ = [
    "REDACTION_FAILED",
    "RedactedDatabaseError",
    "install",
    "log_safe_text",
    "needs_redaction",
    "pg_diag",
    "redact_record",
    "redacted_chain_text",
    "redacted_error",
    "redacted_traceback",
    "reraise_redacted",
    "safe_error_text",
]

# 연쇄를 따라가는 고리 수의 상한. 넘으면 PostgreSQL 오류가 없어도 정제 대상으로 본다(fail closed). 큰 예외
# 묶음(하위 예외가 수십 개)은 정제 대상이 되지 않도록 넉넉히 둔다.
_MAX_CHAIN = 256
# 정제 중 내부 오류가 나면 기록의 메시지를 이 고정 문구로 바꾼다.
REDACTION_FAILED = "log record redacted: database error redaction failed"
_MARK = "_opencrab_db_error_redaction"
_install_lock = threading.Lock()

_DIAG_FIELDS = (
    ("", "sqlstate"),
    ("constraint=", "constraint_name"),
    ("pg_table=", "table_name"),
    ("pg_column=", "column_name"),
)


def _diag_parts(diag: Any) -> list[str]:
    parts: list[str] = []
    if diag is None:
        return parts
    for label, attr in _DIAG_FIELDS:
        value = getattr(diag, attr, None)
        if value:
            parts.append(f"[{value}]" if not label else f"{label}{value}")
    return parts


def pg_diag(exc: BaseException) -> Any:
    """``exc``나 그 ``orig``(SQLAlchemy가 감싼 드라이버 예외)의 psycopg2 ``diag``. 없으면 ``None``."""
    orig = getattr(exc, "orig", None) or exc
    return getattr(orig, "diag", None) if isinstance(orig, _PG_ERRORS) else None


def safe_error_text(exc: BaseException) -> str:
    """식별자만으로 예외를 적는다. 드라이버와 서버의 문장은 싣지 않는다.

    SQLAlchemy가 감싼 예외는 ``orig``(드라이버 예외)의 형 이름을 쓴다. psycopg2 ``diag``가 있으면 SQLSTATE,
    제약, 표, 열 이름을 더한다. 예: ``CheckViolation [23514] constraint=c pg_table=t``. SQLite 오류는 종류의
    상수 이름을 더한다(#1261). 예: ``OperationalError [SQLITE_BUSY]``.

    예외를 올리지 않는다. 속성 읽기가 실패하면 ``exc``의 형 이름만 돌려준다. 실패 처리 경로의 기록 인자를
    만드는 함수이므로, 이 함수의 오류가 원래 실패 처리(영수증 반환, 예외 변환)를 바꾸면 안 된다(#906).
    """
    try:
        orig = getattr(exc, "orig", None) or exc
        kind = getattr(orig, "sqlite_errorname", None) if isinstance(orig, sqlite3.Error) else None
        parts = [f"[{kind}]"] if kind else []
        if isinstance(orig, _PG_ERRORS):
            parts = _diag_parts(getattr(orig, "diag", None))
        return " ".join([type(orig).__name__, *parts])
    except Exception:  # noqa: BLE001 - a log argument must not change the failure path
        return type(exc).__name__


def _links(exc: BaseException) -> tuple[list[BaseException], bool]:
    """연쇄의 고리 목록과 상한 초과 여부. ``orig``, ``__cause__``, ``__context__``, 예외 묶음의 하위 예외를 따른다.

    바깥 예외가 처음이고 원인이 뒤에 온다. ``from None``으로 숨긴 ``__context__``도 따른다. 숨긴 고리의 문장을
    감싼 예외가 옮겨 담았을 수 있기 때문이다.
    """
    seen: set[int] = set()
    links: list[BaseException] = []
    stack: list[Iterator[BaseException]] = [iter((exc,))]
    while stack:
        link = next(stack[-1], None)
        if link is None:
            stack.pop()
            continue
        if id(link) in seen:
            continue
        if len(links) >= _MAX_CHAIN:
            return links, True
        seen.add(id(link))
        links.append(link)
        nexts = (getattr(link, "orig", None), link.__cause__, link.__context__)
        subs = link.exceptions if isinstance(link, BaseExceptionGroup) else ()
        stack.append(n for n in chain(nexts, subs) if isinstance(n, BaseException))
    return links, False


def needs_redaction(exc: BaseException) -> bool:
    """연쇄에 psycopg2 오류가 있으면 참이다. 연쇄가 상한을 넘어도 참이다(fail closed)."""
    links, truncated = _links(exc)
    return truncated or any(isinstance(link, _PG_ERRORS) for link in links)


def _link_name(exc: BaseException) -> str:
    cls = type(exc)
    module = cls.__module__
    name = cls.__qualname__
    return name if module in ("builtins", "__main__") else f"{module}.{name}"


def _package_failure(exc: BaseException) -> bool:
    cls = type(exc)
    return (
        isinstance(exc, RuntimeError)
        and not isinstance(exc, (ValueError, TypeError, LookupError))
        and (cls is RuntimeError or cls.__module__.split(".")[0] == "opencrab")
        and raised_in_package(exc)
    )


def _withheld(exc: BaseException) -> bool:
    """문장에서 뺀 글이 있는가. 있으면 이 예외를 감싼 문장이 그 글을 옮겨 담았을 수 있다."""
    reason = getattr(exc, "log_reason", None)
    if reason is None:
        return False
    try:
        return reason != str(exc)
    except Exception:  # noqa: BLE001 - 읽지 못한 문장은 뺀 것으로 본다.
        return True


def _own_diag_parts(exc: BaseException, show_text: bool) -> list[str]:
    """명시한 사유를 먼저 쓴다. 외부 오류를 감싼 문장은 쓰지 않는다."""
    reason = exc.action() if isinstance(exc, OperatorActionError) else getattr(exc, "log_reason", None)
    if reason is None and show_text:
        with contextlib.suppress(Exception):
            reason = str(exc)
    if isinstance(reason, str):
        text = " ".join(reason.split())
        if len(text) > 2000:
            text = text[:2000] + "..."
        return [text] if text else []
    if isinstance(exc, sqlite3.Error):
        kind = getattr(exc, "sqlite_errorname", None)
        return [f"[{kind}]"] if kind else []
    if isinstance(exc, OSError):
        if type(exc).__module__ == "builtins":
            code = errno.errorcode.get(exc.errno)
            return [f"[{code}]"] if code else []
        if type(exc).__module__ == "ssl":
            name = getattr(exc, "reason", None)
            if isinstance(name, str) and name.isascii() and name.isidentifier() and name.isupper():
                return [f"[{name}]"]
        return []
    if not isinstance(exc, _PG_ERRORS):
        return []
    return _diag_parts(getattr(exc, "diag", None))


def _chain_summary(exc: BaseException) -> tuple[str, dict[int, list[str]], bool]:
    links, truncated = _links(exc)
    show_text = not truncated and all(_package_failure(link) and not _withheld(link) for link in links)
    parts = {id(link): _own_diag_parts(link, show_text) for link in links}
    names = [" ".join([type(link).__name__, *parts[id(link)]]) for link in links]
    if truncated:
        names.append("...")
    return " <- ".join(names), parts, truncated


def redacted_chain_text(exc: BaseException) -> str:
    """연쇄 요약 한 줄. 바깥 예외부터 원인 순서로 형 이름과 진단 정보를 ``<-``로 잇는다.

    예: ``VersionWriteError <- IntegrityError <- CheckViolation [23514] constraint=c pg_table=t``.

    예외를 올리지 않는다. 연쇄 읽기가 실패하면(``orig`` 속성이 예외를 올리는 경우 등) ``exc``의 형 이름만
    돌려준다. 이유는 :func:`safe_error_text`와 같다(#906).
    """
    try:
        return _chain_summary(exc)[0]
    except Exception:  # noqa: BLE001 - a log argument must not change the failure path
        return type(exc).__name__


def redacted_traceback(exc: BaseException, *, _summaries: dict[int, str] | None = None) -> str:
    """정제한 추적. 표준 추적과 같은 순서로 프레임과 고리마다 형 이름과 진단 정보를 쓴다.

    프레임에는 경로의 마지막 두 부분, 줄 번호와 함수 이름을 쓴다. 반복 프레임은 접는다.
    소스 줄, 지역 변수와 ``__notes__``는 쓰지 않는다. 예외 묶음은 하위 예외를 차례로 적는다. 고리 수가 상한을 넘으면 잘렸다는 줄을 쓰고 멈춘다.
    """
    summary, parts, truncated = _chain_summary(exc)
    if _summaries is not None:
        _summaries[id(exc)] = summary
    out: list[str] = []
    seen: set[int] = set()

    def walk(link: BaseException) -> None:
        if id(link) in seen or id(link) not in parts:
            return
        seen.add(id(link))
        if link.__cause__ is not None:
            walk(link.__cause__)
            out.append("\nThe above exception was the direct cause of the following exception:\n\n")
        elif link.__context__ is not None and not link.__suppress_context__:
            walk(link.__context__)
            out.append("\nDuring handling of the above exception, another exception occurred:\n\n")
        if link.__traceback__ is not None:
            out.append("Traceback (most recent call last):\n")
            frames = []
            for frame, line in traceback.walk_tb(link.__traceback__):
                code = frame.f_code
                parent, name = os.path.split(code.co_filename)
                short = os.path.join(os.path.basename(parent), name)
                frames.append(traceback.FrameSummary(short, line, code.co_name, line=""))
            out.extend(traceback.format_list(frames))
        out.append(" ".join([_link_name(link), *parts[id(link)]]) + "\n")
        subs = link.exceptions if isinstance(link, BaseExceptionGroup) else ()
        for index, sub in enumerate(subs, start=1):
            if id(sub) not in parts:
                break
            if id(sub) in seen:
                continue
            out.append(f"+---------------- sub-exception {index} ----------------\n")
            walk(sub)

    walk(exc)
    if truncated:
        out.append("<exception chain truncated>\n")
    # 표준 추적은 ``orig``와 ``from None``으로 숨긴 고리를 적지 않는다. 그 고리의 SQLSTATE와 제약 이름도
    # 진단에 필요하므로 연쇄 요약을 마지막 줄로 더한다.
    out.append(f"Redacted exception chain: {summary}\n")
    return "".join(out).rstrip("\n")


def redacted_text_or_none(exc: BaseException) -> str | None:
    """정제 대상이면 연쇄 요약을, 아니면 ``None``을 돌려준다. 판정이나 요약이 실패하면 고정 문구다."""
    try:
        if not needs_redaction(exc):
            return None
        return redacted_chain_text(exc)
    except Exception:  # noqa: BLE001 - fail closed
        return REDACTION_FAILED


def log_safe_text(exc: BaseException) -> str:
    """CLI와 결과에 넣을 예외 문자열을 만드는 함수다. 정제 대상이면 연쇄 요약, 아니면 ``str(exc)``다.

    ``str(exc)``가 실패하면 형 이름을 쓴다. 운영 기록에 넣을 때는 ``redacted_chain_text``를 쓴다.
    """
    redacted = redacted_text_or_none(exc)
    if redacted is not None:
        return redacted
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - a log argument must not raise
        text = None
    return text if type(text) is str else f"<{type(exc).__name__} (str failed)>"


def _redact_value(value: Any, summaries: dict[int, str]) -> Any:
    if not isinstance(value, BaseException):
        return value
    if id(value) not in summaries:
        summaries[id(value)] = redacted_chain_text(value)
    return summaries[id(value)]


def redact_record(record: logging.LogRecord) -> None:
    """기록 하나를 제자리에서 정제한다. 정제 대상이 없으면 아무것도 바꾸지 않는다.

    내부 오류가 나면 메시지를 :data:`REDACTION_FAILED`로 바꾸고 인자와 예외 정보를 비운다.
    """
    try:
        # exc_info와 서식 인자에 같은 예외를 넘겨도 연쇄마다 한 번만 판정한다.
        summaries: dict[int, str] = {}
        exc_info = record.exc_info
        if isinstance(exc_info, tuple) and len(exc_info) == 3 and isinstance(exc_info[1], BaseException):
            record.exc_text = redacted_traceback(exc_info[1], _summaries=summaries)
            record.exc_info = None
        record.msg = _redact_value(record.msg, summaries)
        args = record.args
        if isinstance(args, tuple):
            if any(isinstance(a, BaseException) for a in args):
                record.args = tuple(_redact_value(a, summaries) for a in args)
        elif isinstance(args, Mapping):
            if any(isinstance(v, BaseException) for v in args.values()):
                record.args = {k: _redact_value(v, summaries) for k, v in args.items()}
    except Exception:  # noqa: BLE001 - fail closed; logging must not raise here
        record.msg = REDACTION_FAILED
        record.args = ()
        record.exc_info = None
        record.exc_text = None


class RedactedDatabaseError(Exception):
    """문장을 뺀 PostgreSQL 오류. 메시지는 :func:`redacted_chain_text`의 연쇄 요약이다.

    예외를 프레임워크가 문자열로 바꿔 기록하는 경계(ASGI lifespan 등)에서 원래 예외 대신 올린다.
    """


def redacted_error(exc: BaseException) -> RedactedDatabaseError | None:
    """정제 대상이면 대신 올릴 예외를, 아니면 ``None``을 돌려준다.

    호출자는 ``raise safe from None``으로 올린다. 그래야 표준 추적이 원래 연쇄를 출력하지 않는다.
    """
    redacted = redacted_text_or_none(exc)
    return None if redacted is None else RedactedDatabaseError(redacted)


@contextlib.contextmanager
def reraise_redacted(logger: logging.Logger, message: str) -> Iterator[None]:
    """블록의 예외가 정제 대상이면 정제한 추적을 ``logger``에 남기고 :class:`RedactedDatabaseError`를 올린다.

    프레임워크가 예외를 문자열로 바꿔 기록하는 경계에 쓴다. 예: Starlette는 lifespan 기동 예외를
    ``traceback.format_exc()``로 만들어 넘기고 Uvicorn은 그 문자열을 기록한다. 정제 대상이 아닌 예외는 그대로
    올린다.

    정제 판정이나 기록이 실패해도 원래 예외를 다시 올리지 않는다. 고정 문구의 예외를 올린다(fail closed).
    """
    try:
        yield
    except Exception as exc:
        redacted = redacted_text_or_none(exc)
        if redacted is None:
            raise
        with contextlib.suppress(Exception):
            logger.error(message, exc_info=exc)
        raise RedactedDatabaseError(redacted) from None


def _write_stderr(text: str) -> None:
    stream = sys.stderr
    if stream is not None:
        stream.write(text + "\n")


def _wrap_excepthook(previous: Any) -> Any:
    def hook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        try:
            redact = isinstance(exc_value, BaseException) and needs_redaction(exc_value)
            if redact:
                _write_stderr(redacted_traceback(exc_value))
                return
        except Exception:  # noqa: BLE001 - fail closed
            _write_stderr(REDACTION_FAILED)
            return
        previous(exc_type, exc_value, exc_tb)

    return hook


def _wrap_threading_excepthook(previous: Any) -> Any:
    def hook(args: Any) -> None:
        try:
            exc_value = args.exc_value
            # 기본 hook은 스레드의 SystemExit를 조용히 무시한다. 그 동작을 그대로 둔다.
            redact = (
                isinstance(exc_value, BaseException)
                and not isinstance(exc_value, SystemExit)
                and needs_redaction(exc_value)
            )
            if redact:
                name = getattr(args.thread, "name", None) or "unknown"
                _write_stderr(f"Exception in thread {name}:\n{redacted_traceback(exc_value)}")
                return
        except Exception:  # noqa: BLE001 - fail closed
            _write_stderr(REDACTION_FAILED)
            return
        previous(args)

    return hook


def _wrap_unraisablehook(previous: Any) -> Any:
    def hook(unraisable: Any) -> None:
        try:
            exc_value = unraisable.exc_value
            redact = isinstance(exc_value, BaseException) and needs_redaction(exc_value)
            if redact:
                _write_stderr(f"Exception ignored:\n{redacted_traceback(exc_value)}")
                return
        except Exception:  # noqa: BLE001 - fail closed
            _write_stderr(REDACTION_FAILED)
            return
        previous(unraisable)

    return hook


def install() -> None:
    """기록 factory와 세 예외 hook을 감싼다. 이미 감쌌으면 그 자리는 그대로 둔다(멱등).

    - ``logging``의 기록 factory: :func:`redact_record`를 건다.
    - ``sys.excepthook``, ``threading.excepthook``, ``sys.unraisablehook``: 잡히지 않은 예외가 정제 대상이면
      :func:`redacted_traceback`을 stderr에 쓴다. 아니면 감싼 hook을 그대로 부른다.
    """
    with _install_lock:
        current = logging.getLogRecordFactory()
        if not getattr(current, _MARK, False):

            def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
                record = current(*args, **kwargs)
                redact_record(record)
                return record

            setattr(factory, _MARK, True)
            logging.setLogRecordFactory(factory)
        for owner, attr, wrap in (
            (sys, "excepthook", _wrap_excepthook),
            (threading, "excepthook", _wrap_threading_excepthook),
            (sys, "unraisablehook", _wrap_unraisablehook),
        ):
            previous = getattr(owner, attr)
            if not getattr(previous, _MARK, False):
                hook = wrap(previous)
                setattr(hook, _MARK, True)
                setattr(owner, attr, hook)
