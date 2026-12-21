"""PostgreSQL URL driver normalization.

SQLAlchemy 2.1 changed the default DBAPI for a bare ``postgresql://`` URL
from psycopg2 to psycopg (v3). This project installs only
``psycopg2-binary`` and never ``psycopg``, so an unnormalized URL makes
``create_engine()`` raise ``ModuleNotFoundError: No module named 'psycopg'``
on any environment that resolves SQLAlchemy 2.1.x, regardless of whether a
PostgreSQL server is even reachable.

``normalize_pg_url`` closes this gap at every ``create_engine()`` call site
in this project (see ``docs/gate-recipes.md`` for the full call-site list).

#713: parse failures raise ``UnparseableDatabaseURLError`` without the URL text,
and ``connect_psycopg2`` raises ``DatabaseConnectError`` without the DSN text.
``normalize_pg_url`` also refuses a psycopg2 URL whose nested ``dsn=`` value
libpq cannot parse, before an engine exists (see ``_check_libpq_conninfo``).
Both keep passwords out of messages, tracebacks and exception chains.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class UnparseableDatabaseURLError(ArgumentError, ValueError):
    """The database URL could not be parsed. The message never contains the URL (#713).

    ``make_url`` puts parts of its input into its error message. A URL without a
    host reads the password as the port, and ``int()`` then quotes the password.
    This class keeps both old catch types: ``ArgumentError`` and ``ValueError``.
    """


def _parse(url: str) -> Any:
    """Parse ``url`` with ``make_url``. A failure raises an error without the input text.

    A string that cannot be encoded as UTF-8 (a surrogate escape from bytes
    that are not UTF-8) is refused too: the driver would fail later with a
    ``UnicodeEncodeError`` whose repr quotes the string.

    The new error is raised outside the ``except`` block, so it has no
    ``__context__`` that a traceback could print.
    """
    try:
        url.encode("utf-8")
        return make_url(url)
    except Exception:  # noqa: BLE001 -- every parse failure can quote the input
        pass
    raise UnparseableDatabaseURLError("database URL could not be parsed (value withheld)")


def _check_libpq_conninfo(parsed: Any) -> None:
    """Refuse a psycopg2 URL whose nested ``dsn=`` value libpq cannot parse.

    The psycopg2 dialect passes the URL query to ``psycopg2.connect``. libpq
    parses a ``dsn=`` value as a connection string. A bad percent-encoding in
    it makes libpq quote the bad token, password included, in its error.
    SQLAlchemy keeps that text in the exception it raises at the first
    connection. Any site that prints ``str(exc)`` then shows the password.

    This check lets psycopg2 parse the value before an engine exists. A failure
    raises an error without the input text. Other query keys are left to the
    connection: libpq does not parse their values as a connection string, and
    its error for an unknown key names the key only.
    """
    dsn = parsed.query.get("dsn")
    if dsn is None:
        return
    try:
        import psycopg2.extensions
    except ImportError:  # pragma: no cover - psycopg2 is a base dependency
        return
    try:
        for value in dsn if isinstance(dsn, tuple) else (dsn,):
            psycopg2.extensions.parse_dsn(value)
        return
    except Exception:  # noqa: BLE001 -- libpq quotes the token it cannot parse
        pass
    raise UnparseableDatabaseURLError("database URL could not be parsed (value withheld)")


def normalize_pg_url(url: str) -> str:
    """Return ``url`` with an explicit psycopg2 driver for bare PostgreSQL URLs.

    A URL that already names a driver (``postgresql+psycopg2://``,
    ``postgresql+asyncpg://``, ...) or that targets a non-PostgreSQL
    dialect (``sqlite://``, ...) is returned unchanged, as the original
    string object, so it stays byte-identical.

    A bare ``postgresql://`` or ``postgres://`` URL is rewritten to
    ``postgresql+psycopg2://``. The rewritten string preserves the
    password, multi-host authority, and query-string carrier keys, but is
    not guaranteed to be byte-identical to a hand-written equivalent:
    ``sqlalchemy.engine.URL.render_as_string()`` may reorder query keys
    and re-encode values during that rewrite.
    """
    parsed = _parse(url)
    if parsed.drivername == "postgresql+psycopg2":
        _check_libpq_conninfo(parsed)
    if parsed.drivername not in ("postgresql", "postgres"):
        return url
    _check_libpq_conninfo(parsed.set(drivername="postgresql+psycopg2"))
    try:
        return parsed.set(drivername="postgresql+psycopg2").render_as_string(
            hide_password=False
        )
    except Exception:  # noqa: BLE001 -- the error text can quote the password
        pass
    raise UnparseableDatabaseURLError("database URL could not be rewritten (value withheld)")


def application_name() -> str:
    """새 코드의 PostgreSQL 접속 이름(#811 6.3절). 판본 설치의 세션 검사가 이 이름으로 옛 코드를 가른다."""
    from opencrab import __version__

    return f"opencrab/{__version__}"


def pg_connect_args(url: str) -> dict[str, str]:
    """PostgreSQL URL이면 접속 이름을 담은 ``create_engine`` ``connect_args``. 그 밖은 빈 사전이다.

    ``connect_args``는 URL 질의의 같은 키보다 우선한다. 그래서 DSN에 다른 이름을 적어도 이 이름이 된다.
    """
    if not _parse(url).drivername.startswith(("postgresql", "postgres")):
        return {}
    return {"application_name": application_name()}


class DatabaseConnectError(RuntimeError):
    """A direct psycopg2 connection failed. The message never contains the DSN (#713)."""


def connect_psycopg2(url: str, **kwargs: Any) -> Any:
    """``psycopg2.connect(url)`` whose failure names the error class and SQLSTATE only.

    libpq quotes parts of the DSN in its errors. A bad percent-encoding in a
    ``?dsn=`` value, for example, puts the text after it, password included,
    into the message. The new error is raised outside the ``except`` block,
    so the original error is not kept as ``__context__``.
    """
    import psycopg2

    try:
        return psycopg2.connect(url, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- UnicodeEncodeError and others can quote the DSN too
        failure = " ".join(part for part in (type(exc).__name__, getattr(exc, "pgcode", None)) if part)
    raise DatabaseConnectError(f"PostgreSQL connection failed: {failure} (message withheld)")
