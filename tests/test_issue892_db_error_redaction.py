"""PostgreSQL 오류 문장이 운영 기록과 서버 로그에 값을 남기지 않는다(#892).

#888의 ``hide_parameters=True``는 SQLAlchemy의 매개변수 자리만 숨긴다. 서버가 오류 문장에 싣는 값(제약 위반의
``DETAIL``, 형 변환 오류의 입력값, ``LINE`` 발췌)은 남는다. 이 파일은 두 경로를 고정한다.

- 경로 1: ``opencrab`` import가 설치한 정제기(``opencrab/observability/db_errors.py``). 기록 factory, 잡히지
  않은 예외의 hook, ASGI lifespan 기동 경계를 본다.
- 경로 2: ``docker-compose.yml``의 PostgreSQL 기동 인자. 일회용 컨테이너 시험은 docker가 필요하므로
  ``OPENCRAB_PG_SERVER_LOG_PROBE=1``로 켠다.

값은 시험마다 만든 무작위 문자열이다. 시험은 그 문자열이 응답과 기록에 있는지만 본다. 각 갈래에는 정제를 끈
대조군을 두어 시험이 실제로 새는 경로를 밟는지 확인한다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import psycopg2
import psycopg2.errors
import pytest
import yaml
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from opencrab.observability import db_errors
from tests._version_pg_env import PG_URL, admin_engine, scoped_url
from tests.test_issue888_engine_hide_parameters import Secrets, _fork, _pg_stack, _seed

ROOT = Path(__file__).resolve().parent.parent
pg_only = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
FMT = logging.Formatter("%(levelname)s %(name)s %(message)s")


def _secret(tag: str = "v") -> str:
    return f"{tag}892{uuid.uuid4().hex}"


def _text(records: list[logging.LogRecord]) -> str:
    """운영 처리기가 쓸 서식 그대로. 메시지와 추적 문장을 모두 담는다."""
    return "\n".join(FMT.format(r) for r in records)


def _pg_error(secret: str) -> sa_exc.DataError:
    """서버가 돌려준 형 변환 오류와 같은 모양의 예외. 첫 줄과 ``LINE`` 발췌에 값이 있다."""
    orig = psycopg2.errors.InvalidTextRepresentation(
        f'invalid input syntax for type integer: "{secret}"\n'
        f"LINE 1: SELECT CAST('{secret}' AS integer)\n"
    )
    try:
        raise orig
    except psycopg2.Error as caught:
        try:
            raise sa_exc.DataError("SELECT CAST(%(v)s AS integer)", None, caught) from caught
        except sa_exc.DataError as wrapped:
            return wrapped


def _raw_record(logger: str, msg: str, args: tuple[Any, ...], exc: BaseException | None) -> logging.LogRecord:
    """factory를 거치지 않은 기록. 대조군에 쓴다."""
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    return logging.LogRecord(logger, logging.ERROR, __file__, 1, msg, args, exc_info)


@pytest.fixture
def records():
    """루트 logger의 모든 기록을 모은다. factory가 만든 기록 그대로다."""
    got: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            got.append(record)

    handler = _Keep(level=logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield got
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


# ---------------------------------------------------------------------------
# 경로 1: 기록 factory
# ---------------------------------------------------------------------------


def test_package_import_installs_redaction():
    """새 인터프리터에서 확인한다. pytest는 시험마다 스레드와 unraisable hook을 잠시 바꾼다."""
    code = (
        "import logging, sys, threading\n"
        "import opencrab\n"
        "from opencrab.observability import db_errors as d\n"
        "hooks = (logging.getLogRecordFactory(), sys.excepthook, threading.excepthook, sys.unraisablehook)\n"
        "print([bool(getattr(h, d._MARK, False)) for h in hooks])\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[True, True, True, True]"


def test_exc_info_and_args_are_redacted(records):
    secret = _secret()
    exc = _pg_error(secret)
    log = logging.getLogger("opencrab.t892")
    try:
        raise exc
    except sa_exc.DataError as caught:
        log.error("handler failed: %s", caught, exc_info=True)
    log.warning("bare: %s", exc)
    log.error(exc)
    log.error("mapping %(e)s", {"e": exc})
    out = _text(records)
    assert secret not in out
    assert "LINE 1" not in out
    # 형 이름과 호출 위치는 남는다.
    assert "DataError <- InvalidTextRepresentation" in out
    assert "psycopg2.errors.InvalidTextRepresentation" in out
    assert "test_issue892_db_error_redaction.py" in out and "test_exc_info_and_args_are_redacted" in out
    assert records[0].exc_info is None and records[0].exc_text


def test_unredacted_record_control_shows_value():
    """검출력 대조군: factory를 거치지 않은 같은 기록은 값과 ``LINE`` 발췌를 싣는다."""
    secret = _secret()
    exc = _pg_error(secret)
    out = FMT.format(_raw_record("opencrab.t892", "handler failed: %s", (exc,), exc))
    assert out.count(secret) >= 2 and "LINE 1" in out


def test_wrapped_and_suppressed_context_are_redacted(records):
    """감싼 예외가 원래 문장을 옮겨 담아도, ``from None``으로 숨겨도 문장이 빠진다."""
    secret = _secret()
    log = logging.getLogger("opencrab.t892")
    for suppress in (False, True):
        try:
            try:
                raise _pg_error(secret)
            except sa_exc.DataError as inner:
                if suppress:
                    raise ValueError(f"write failed: {inner}") from None
                raise ValueError(f"write failed: {inner}")  # noqa: B904 - implicit context is the case under test
        except ValueError as outer:
            log.exception("wrapped")
            log.warning("arg: %s", outer)
    out = _text(records)
    assert secret not in out
    assert "ValueError <- DataError <- InvalidTextRepresentation" in out


def test_exception_group_through_mcp_handler(records):
    """예외 묶음 안의 PostgreSQL 오류도 빠진다. MCP 공통 처리기(``safe_tool_error``)를 지난다."""
    from opencrab.mcp.tools._registry import safe_tool_error

    secret = _secret()
    other = _secret("plain")
    inner_group = ExceptionGroup("inner", [_pg_error(secret), RuntimeError(other)])
    try:
        raise ExceptionGroup("outer", [inner_group, KeyError("k")])
    except ExceptionGroup as group:
        reply = safe_tool_error("ontology_query", group)
    out = _text(records)
    assert reply == "ontology_query failed (ExceptionGroup)"
    assert secret not in out and other not in out
    assert "InvalidTextRepresentation" in out and "sub-exception" in out


def test_non_postgres_exceptions_are_untouched(records):
    """psycopg2 오류가 없는 기록은 그대로다. SQLite 오류 문장은 진단에 필요하다."""
    import sqlite3

    plain = _secret("plain")
    log = logging.getLogger("opencrab.t892")
    try:
        raise RuntimeError(plain)
    except RuntimeError as caught:
        log.error("plain: %s", caught, exc_info=True)
    log.warning("sqlite: %s", sqlite3.OperationalError("no such table: t892"))
    assert records[0].exc_info is not None
    out = _text(records)
    assert out.count(plain) >= 2
    assert "no such table: t892" in out


def test_redaction_failure_fails_closed(records, monkeypatch):
    def broken(exc: BaseException) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(db_errors, "redacted_traceback", broken)
    secret = _secret()
    try:
        raise _pg_error(secret)
    except sa_exc.DataError:
        logging.getLogger("opencrab.t892").exception("failed: %s", "x")
    out = _text(records)
    assert secret not in out
    assert db_errors.REDACTION_FAILED in out


def test_install_is_idempotent_and_wraps_previous_factory(monkeypatch):
    seen: list[str] = []
    base = logging.getLogRecordFactory()

    def custom(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = base(*args, **kwargs)
        seen.append(record.name)
        return record

    monkeypatch.setattr(logging, "_logRecordFactory", custom)
    db_errors.install()
    wrapped = logging.getLogRecordFactory()
    db_errors.install()
    assert logging.getLogRecordFactory() is wrapped and wrapped is not custom
    secret = _secret()
    record = wrapped("opencrab.t892", logging.ERROR, __file__, 1, "x %s", (_pg_error(secret),), None)
    assert seen == ["opencrab.t892"]
    assert secret not in record.getMessage()


def test_load_safe_str_redacts_postgres_errors():
    """미리 문자열로 만드는 자리(``pack/load.py``)는 같은 규칙을 쓴다. 일반 예외는 그대로다."""
    from opencrab.pack import load

    secret = _secret()
    assert secret not in load._safe_str(_pg_error(secret))
    assert load._safe_str(RuntimeError(secret)) == secret


def test_script_safe_error_text_uses_product_rule():
    import importlib

    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mt = importlib.import_module("_migration_tables")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    secret = _secret()
    exc = _pg_error(secret)
    assert mt.safe_error_text(exc, table="packs") == db_errors.safe_error_text(exc) + " table=packs"
    assert secret not in mt.safe_error_text(exc)


# ---------------------------------------------------------------------------
# 경로 1: 잡히지 않은 예외의 hook
# ---------------------------------------------------------------------------

_RAISE = (
    "import sys, threading\n"
    "import psycopg2.errors\n"
    "from sqlalchemy import exc\n"
    "{imp}"
    "s = sys.argv[1]\n"
    "def boom():\n"
    "    orig = psycopg2.errors.CheckViolation('violates check constraint\\nDETAIL:  Failing row contains (' + s + ').')\n"
    "    raise exc.IntegrityError('INSERT INTO t VALUES (%(v)s)', None, orig) from orig\n"
    "t = threading.Thread(target=boom, name='t892')\n"
    "t.start(); t.join()\n"
    "boom()\n"
)


@pytest.mark.parametrize("imported", [True, False], ids=["redacted", "control"])
def test_uncaught_exception_hooks(imported):
    """스레드와 주 스레드의 잡히지 않은 예외. 대조군은 opencrab을 import하지 않아 값이 나온다."""
    secret = _secret()
    code = _RAISE.format(imp="import opencrab\n" if imported else "")
    proc = subprocess.run([sys.executable, "-c", code, secret], capture_output=True, text=True, timeout=120,
                          cwd=ROOT)
    assert proc.returncode != 0
    if imported:
        assert secret not in proc.stderr
        assert "Exception in thread t892" in proc.stderr
        assert proc.stderr.count("psycopg2.errors.CheckViolation") == 2
    else:
        assert proc.stderr.count(secret) >= 2


# ---------------------------------------------------------------------------
# 경로 1: ASGI lifespan 기동 경계(Uvicorn이 문자열로 기록한다)
# ---------------------------------------------------------------------------


def _uvicorn_startup(app: Any, records: list[logging.LogRecord]) -> tuple[bool, str]:
    from uvicorn.config import Config
    from uvicorn.lifespan.on import LifespanOn

    config = Config(app=app, lifespan="on", log_config=None)
    config.load()
    lifespan = LifespanOn(config)
    asyncio.run(lifespan.startup())
    return lifespan.startup_failed, _text(records)


def _null_reraise(logger: logging.Logger, message: str) -> contextlib.AbstractContextManager[None]:
    return contextlib.nullcontext()


@pytest.mark.parametrize("control", [False, True], ids=["redacted", "control"])
def test_mcp_http_lifespan_startup_failure(records, monkeypatch, control):
    from fastapi import FastAPI

    from opencrab.mcp import http_app
    from opencrab.stores import factory

    secret = _secret()

    def failing_store(cfg: Any) -> Any:
        raise _pg_error(secret)

    monkeypatch.setattr(factory, "make_sql_store", failing_store)
    if control:
        monkeypatch.setattr(db_errors, "reraise_redacted", _null_reraise)
    failed, out = _uvicorn_startup(FastAPI(lifespan=http_app._startup_registry_check), records)
    assert failed
    if control:
        assert secret in out
    else:
        assert secret not in out
        assert "RedactedDatabaseError: DataError <- InvalidTextRepresentation" in out


@pytest.mark.parametrize("control", [False, True], ids=["redacted", "control"])
def test_rest_api_lifespan_startup_failure(records, monkeypatch, control):
    from fastapi import FastAPI

    import apps.api.main as api

    secret = _secret()

    def failing_context() -> Any:
        raise _pg_error(secret)

    monkeypatch.setattr(api, "_build_context", failing_context)
    if control:
        monkeypatch.setattr(db_errors, "reraise_redacted", _null_reraise)
    failed, out = _uvicorn_startup(FastAPI(lifespan=api.lifespan), records)
    assert failed
    if control:
        assert secret in out
    else:
        assert secret not in out
        assert "RedactedDatabaseError: DataError <- InvalidTextRepresentation" in out


# ---------------------------------------------------------------------------
# 경로 1: 실제 PostgreSQL 서버의 오류
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _pg_schema():
    from opencrab.stores import factory

    schema = f"t892_{uuid.uuid4().hex[:10]}"
    admin = admin_engine()
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = scoped_url(schema)
    engine = factory._get_pg_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()
        factory._get_pg_engine.cache_clear()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _log_caught(engine: Any, sql: str, params: dict[str, Any]) -> BaseException:
    """제품 엔진으로 실패하는 문장을 실행하고 포괄 처리기 두 형태로 기록한다."""
    log = logging.getLogger("opencrab.t892")
    try:
        with engine.begin() as conn:
            conn.execute(text(sql), params)
    except sa_exc.DBAPIError as caught:
        log.error("catch-all: %s", caught, exc_info=True)
        log.warning("warning arg: %s", caught)
        return caught
    raise AssertionError("statement did not fail")


@pg_only
@pytest.mark.parametrize("pg_type", ["integer", "uuid", "jsonb"])
def test_pg_type_conversion_error_is_redacted(records, pg_type):
    secret = _secret()
    with _pg_schema() as engine:
        assert engine.hide_parameters is True
        caught = _log_caught(engine, f"SELECT CAST(:v AS {pg_type})", {"v": secret})
    # 대조군: 같은 예외를 factory 없이 서식하면 값이 나온다(#888의 엔진 설정으로는 막히지 않는다).
    raw = FMT.format(_raw_record("opencrab.t892", "catch-all: %s", (caught,), caught))
    assert secret in raw and "LINE 1" in raw
    out = _text(records)
    assert secret not in out and "LINE 1" not in out
    assert "[22P02]" in out


@pg_only
def test_pg_unique_violation_detail_is_redacted(records):
    secret = _secret()
    with _pg_schema() as engine:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE t892 (k text CONSTRAINT t892_k_key UNIQUE)"))
            conn.execute(text("INSERT INTO t892 VALUES (:v)"), {"v": secret})
        caught = _log_caught(engine, "INSERT INTO t892 VALUES (:v)", {"v": secret})
    raw = FMT.format(_raw_record("opencrab.t892", "catch-all: %s", (caught,), caught))
    assert f"=({secret})" in raw
    out = _text(records)
    assert secret not in out and "DETAIL" not in out
    assert "UniqueViolation [23505] constraint=t892_k_key pg_table=t892" in out


def _add_check(stack: dict[str, Any]) -> None:
    with stack["engine"].begin() as conn:
        conn.execute(text("ALTER TABLE doc_sources ADD CONSTRAINT t892_chk CHECK (source_id IS NULL) NOT VALID"))


@pg_only
@pytest.mark.parametrize("control", [False, True], ids=["redacted", "control"])
def test_pg_fork_check_violation_reproduction(caplog, monkeypatch, control):
    """이슈 재현: ``doc_sources``의 ``CHECK`` 위반으로 일반 fork가 ``partial``이 된다.

    대조군은 정제기를 끈다. 같은 처리기의 기록에 ``Failing row contains``와 원문이 실린다.
    """
    if control:
        monkeypatch.setattr(db_errors, "redact_record", lambda record: None)
    secrets = Secrets()
    with _pg_stack(hide=True) as stack:
        pack = _seed(stack["sql"], stack["graph"], stack["docs"], stack["vec"], None, stack["user"], secrets)
        _add_check(stack)
        out, log, warned = _fork(stack, pack, secrets, caplog)
    assert out.get("status") == "partial", out
    assert secrets.found_in(repr(out)) == []
    assert "upsert_source failed" in warned
    if control:
        assert "Failing row contains" in warned and "text" in secrets.found_in(warned)
        return
    assert "Failing row contains" not in log
    assert secrets.found_in(log) == []
    assert "CheckViolation [23514] constraint=t892_chk pg_table=doc_sources" in warned
    assert "source_writer.py" in warned


# ---------------------------------------------------------------------------
# 경로 2: PostgreSQL 서버 로그
# ---------------------------------------------------------------------------

EXPECTED_SERVER_ARGS = {
    "log_min_messages": "log",
    "log_min_error_statement": "panic",
    "log_error_verbosity": "terse",
}


def _compose_pg_command() -> list[str]:
    data = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    return list(data["services"]["postgres"]["command"])


def _settings(command: list[str]) -> dict[str, str]:
    assert command[0] == "postgres"
    pairs = command[1:]
    assert len(pairs) % 2 == 0 and all(flag == "-c" for flag in pairs[0::2]), command
    return dict(item.split("=", 1) for item in pairs[1::2])


def test_compose_postgres_server_log_settings():
    assert _settings(_compose_pg_command()) == EXPECTED_SERVER_ARGS


IMAGE = "pgvector/pgvector:pg16"
probe_only = pytest.mark.skipif(
    os.environ.get("OPENCRAB_PG_SERVER_LOG_PROBE") != "1" or shutil.which("docker") is None,
    reason="server log probe needs docker and OPENCRAB_PG_SERVER_LOG_PROBE=1",
)


def _docker(*args: str, timeout: float = 120) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=True)
    return proc.stdout + proc.stderr


def _server_log(command: list[str], secrets: dict[str, str]) -> str:
    """일회용 컨테이너를 띄워 실패 문장 셋을 실행하고 서버 로그를 돌려준다. 컨테이너는 지운다."""
    name = f"t892-{uuid.uuid4().hex[:10]}"
    password = uuid.uuid4().hex
    _docker("run", "-d", "--rm", "--name", name, "-e", f"POSTGRES_PASSWORD={password}",
            "-p", "127.0.0.1::5432", IMAGE, *command)
    try:
        port = _docker("port", name, "5432/tcp").strip().splitlines()[0].rsplit(":", 1)[1]
        deadline = time.monotonic() + 90
        while True:
            try:
                conn = psycopg2.connect(host="127.0.0.1", port=port, user="postgres", password=password,
                                        dbname="postgres", connect_timeout=3)
                break
            except psycopg2.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE t892 (id int, body text CONSTRAINT t892_chk CHECK (body IS NULL))")
            for sql, params in (
                ("INSERT INTO t892 VALUES (1, %s)", (secrets["row"],)),
                ("SELECT CAST(%s AS integer)", (secrets["cast"],)),
            ):
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(sql, params)
            detail = secrets["detail"]
            cur.execute(f"DO $$BEGIN RAISE LOG 't892 fixed line' USING DETAIL = '{detail}'; END$$")
        conn.close()
        time.sleep(1)
        return _docker("logs", name)
    finally:
        with contextlib.suppress(Exception):
            _docker("rm", "-f", name)


@probe_only
def test_pg_server_log_probe():
    """compose 설정, ``log_min_messages``만 기본값, 세 값 모두 기본값을 차례로 대조한다."""
    compose = _compose_pg_command()
    assert _settings(compose) == EXPECTED_SERVER_ARGS
    without_min_messages = ["postgres", "-c", "log_min_error_statement=panic", "-c", "log_error_verbosity=terse"]
    results = {}
    for label, command in (("compose", compose), ("errors_logged", without_min_messages),
                           ("defaults", ["postgres"])):
        secrets = {k: _secret(k) for k in ("row", "cast", "detail")}
        results[label] = (_server_log(command, secrets), secrets)

    log, s = results["compose"]
    assert "t892 fixed line" in log
    assert [k for k, v in s.items() if v in log] == []
    assert "STATEMENT:" not in log and "DETAIL:" not in log

    # ERROR를 쓰면 형 변환 오류의 첫 줄은 값을 담는다. terse와 panic이 DETAIL과 STATEMENT를 막는다.
    log, s = results["errors_logged"]
    assert s["cast"] in log and s["row"] not in log and s["detail"] not in log
    assert "STATEMENT:" not in log and "DETAIL:" not in log

    # 대조군: 기본값에서는 세 값이 모두 서버 로그에 남는다.
    log, s = results["defaults"]
    assert all(v in log for v in s.values())
    assert "STATEMENT:" in log and "Failing row contains" in log
