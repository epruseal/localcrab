"""#713: connection strings never put a password into output, logs or error messages.

Every test uses synthetic markers made in this file. ``SECRET`` is a whole
password. ``LEFT`` and ``RIGHT`` sit on the two sides of a separator inside a
password, so a check also fails when only one side leaks. Each check looks for
every marker and its percent-encoded forms in the whole output.

Control tests show that the same inputs leak through the old code paths
(``make_url`` errors, ``render_as_string``, ``split("@")``, raw driver
messages), so a pass here is not an empty check.
"""

from __future__ import annotations

import io
import logging
import os
import sqlite3
import subprocess
import sys
import traceback
import types
import uuid
from argparse import Namespace
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from opencrab.common.neo4j_driver import Neo4jDriverConfigError, make_driver
from opencrab.observability.url_text import HIDDEN_URL, redacted_url
from opencrab.stores._pg_url import (
    DatabaseConnectError,
    UnparseableDatabaseURLError,
    connect_psycopg2,
    normalize_pg_url,
    pg_connect_args,
)

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import bench_graph_backends as bench  # noqa: E402
import migrate_to_local as mig  # noqa: E402
import repair_pgvector_legacy_none_owner as repair  # noqa: E402

SECRET = "pw" + uuid.uuid4().hex  # synthetic, unique per run
LEFT = "lf" + uuid.uuid4().hex
RIGHT = "rt" + uuid.uuid4().hex
MARKERS = (SECRET, LEFT, RIGHT)
REFUSED = "127.0.0.1:1"  # no listener: a fast connection-refused


def assert_no_secret(text: str, markers: tuple[str, ...] = MARKERS) -> None:
    for marker in markers:
        for form in {marker, quote(marker, safe=""), quote_plus(marker)}:
            assert form not in text


# The four input kinds of the issue, plus parser quirks found in the design review.
WITH_PASSWORD = f"postgresql://alice:{SECRET}@{REFUSED}/nodb"
NO_PASSWORD = f"postgresql://alice@{REFUSED}/nodb"
KEY_VALUE_DSN = f"host=127.0.0.1 port=1 user=alice password={SECRET} dbname=nodb"
PASSWORD_AS_PORT = f"postgresql://alice:{SECRET}/nodb"  # host left out: make_url reads the password as the port
NOT_A_URL = f"not a url {SECRET}"
QUERY_PASSWORD = f"postgresql://alice@{REFUSED}/nodb?sslmode=disable&password={SECRET}"
UNENCODED_AT = f"postgresql://alice:{LEFT}@{RIGHT}@{REFUSED}/nodb"  # host becomes "<RIGHT>@127.0.0.1"
SLASH_IN_USER = f"postgresql://al/ice:{SECRET}@{REFUSED}/nodb"  # database becomes "ice:<secret>@..."
QUERY_BEFORE_AT = f"postgresql://127.0.0.1?password={LEFT}@{RIGHT}"  # user "127.0.0.1?password=<LEFT>"
ENCODED_PASSWORD = f"postgresql://alice:{quote(LEFT + '@/' + RIGHT, safe='')}@{REFUSED}/nodb"
BAD_PERCENT = f"postgresql://alice:{LEFT}%zz{RIGHT}@{REFUSED}/nodb"  # libpq quotes the bad token

ALL_INPUTS = {
    "with_password": WITH_PASSWORD,
    "no_password": NO_PASSWORD,
    "key_value_dsn": KEY_VALUE_DSN,
    "password_as_port": PASSWORD_AS_PORT,
    "not_a_url": NOT_A_URL,
    "query_password": QUERY_PASSWORD,
    "unencoded_at": UNENCODED_AT,
    "slash_in_user": SLASH_IN_USER,
    "query_before_at": QUERY_BEFORE_AT,
    "encoded_password": ENCODED_PASSWORD,
    "bad_percent": BAD_PERCENT,
}


# ---------------------------------------------------------------------------
# Controls: the old code paths leak these inputs.
# ---------------------------------------------------------------------------


class TestControlsLeakWithoutTheFix:
    @pytest.mark.parametrize("url", [QUERY_PASSWORD, UNENCODED_AT, SLASH_IN_USER, QUERY_BEFORE_AT])
    def test_hide_password_rendering_leaks(self, url: str) -> None:
        """The old display in repair_pgvector_legacy_none_owner.py."""
        rendered = make_url(url).render_as_string(hide_password=True)
        assert any(marker in rendered for marker in MARKERS)

    def test_make_url_error_quotes_the_password(self) -> None:
        with pytest.raises(ValueError) as caught:
            make_url(PASSWORD_AS_PORT)
        assert SECRET in str(caught.value)

    def test_split_at_sign_leaks_a_query_password(self) -> None:
        """The old SQLStore log text."""
        assert SECRET in QUERY_PASSWORD.split("@")[-1]

    def test_psycopg2_error_quotes_a_bad_percent_token(self) -> None:
        import psycopg2

        with pytest.raises(psycopg2.Error) as caught:
            psycopg2.connect(BAD_PERCENT)
        assert LEFT in str(caught.value) and RIGHT in str(caught.value)

    def test_neo4j_driver_error_quotes_the_uri(self) -> None:
        from neo4j import GraphDatabase

        with pytest.raises(Exception) as caught:
            GraphDatabase.driver(f"bolt://neo4j:{SECRET}@{REFUSED}", auth=("neo4j", "x"))
        assert SECRET in str(caught.value)


# ---------------------------------------------------------------------------
# redacted_url
# ---------------------------------------------------------------------------


class TestRedactedUrl:
    @pytest.mark.parametrize("name", sorted(ALL_INPUTS))
    def test_no_input_shows_the_password(self, name: str) -> None:
        assert_no_secret(redacted_url(ALL_INPUTS[name]))

    def test_password_url_keeps_the_diagnostic_parts(self) -> None:
        assert redacted_url(WITH_PASSWORD) == f"postgresql://alice:***@{REFUSED}/nodb"

    def test_url_without_password_is_shown_as_is(self) -> None:
        assert redacted_url(NO_PASSWORD) == NO_PASSWORD

    def test_query_string_is_hidden_but_marked(self) -> None:
        assert redacted_url(QUERY_PASSWORD) == f"postgresql://alice@{REFUSED}/nodb?[query hidden]"

    @pytest.mark.parametrize(
        "url",
        [KEY_VALUE_DSN, PASSWORD_AS_PORT, NOT_A_URL, UNENCODED_AT, SLASH_IN_USER, QUERY_BEFORE_AT, "", None, 42],
    )
    def test_unsafe_or_unparseable_input_is_fully_hidden(self, url: Any) -> None:
        assert redacted_url(url) == HIDDEN_URL

    def test_ipv6_host_and_port(self) -> None:
        assert redacted_url(f"postgresql://alice:{SECRET}@[::1]:5433/db") == "postgresql://alice:***@[::1]:5433/db"

    def test_encoded_separators_in_password_are_not_separators(self) -> None:
        assert redacted_url(ENCODED_PASSWORD) == f"postgresql://alice:***@{REFUSED}/nodb"

    @pytest.mark.parametrize(
        "url", ["sqlite:////abs/opencrab.db", "sqlite:///:memory:", "bolt://localhost:7687"]
    )
    def test_urls_without_secrets_render_unchanged(self, url: str) -> None:
        assert redacted_url(url) == url


# ---------------------------------------------------------------------------
# opencrab.stores._pg_url: parse and connect errors carry no input text
# ---------------------------------------------------------------------------


def _all_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc)) + repr(exc) + str(exc)


class TestPgUrlErrors:
    @pytest.mark.parametrize("func", [normalize_pg_url, pg_connect_args])
    @pytest.mark.parametrize("url", [PASSWORD_AS_PORT, KEY_VALUE_DSN, NOT_A_URL])
    def test_parse_error_has_no_password_in_text_or_chain(self, func: Any, url: str) -> None:
        with pytest.raises(UnparseableDatabaseURLError) as caught:
            func(url)
        exc = caught.value
        assert isinstance(exc, ArgumentError) and isinstance(exc, ValueError)
        assert exc.__cause__ is None and exc.__context__ is None
        assert_no_secret(_all_text(exc))

    def test_create_engine_site_does_not_leak(self) -> None:
        from sqlalchemy import create_engine

        with pytest.raises(UnparseableDatabaseURLError) as caught:
            create_engine(normalize_pg_url(PASSWORD_AS_PORT), hide_parameters=True)
        assert_no_secret(_all_text(caught.value))

    @pytest.mark.parametrize("url", [BAD_PERCENT, KEY_VALUE_DSN.replace("password=", "password=%zz"), WITH_PASSWORD])
    def test_connect_psycopg2_error_has_no_password(self, url: str) -> None:
        with pytest.raises(DatabaseConnectError) as caught:
            connect_psycopg2(url)
        exc = caught.value
        assert exc.__cause__ is None and exc.__context__ is None
        assert str(exc).startswith("PostgreSQL connection failed: ")
        assert_no_secret(_all_text(exc))


# ---------------------------------------------------------------------------
# opencrab.common.neo4j_driver.make_driver (all Neo4j call sites use it)
# ---------------------------------------------------------------------------


class TestNeo4jMakeDriver:
    @pytest.mark.parametrize(
        "uri",
        [
            f"bolt://neo4j:{SECRET}@{REFUSED}",
            f"neo4j://{REFUSED}/{SECRET}",
            f"bolt://{REFUSED}#{SECRET}",
            f"bolt://{REFUSED}?password={SECRET}",  # the driver refuses this and quotes it
            f"nosuchscheme://{SECRET}",
        ],
    )
    def test_refused_uri_never_reaches_the_output(self, uri: str, recwarn: pytest.WarningsRecorder) -> None:
        from neo4j import GraphDatabase

        with pytest.raises(Neo4jDriverConfigError) as caught:
            make_driver(GraphDatabase, uri, "neo4j", SECRET)
        exc = caught.value
        assert exc.__context__ is None
        assert_no_secret(_all_text(exc) + "".join(str(w.message) for w in recwarn))

    def test_plain_uri_still_builds_a_driver(self) -> None:
        from neo4j import GraphDatabase

        driver = make_driver(GraphDatabase, f"bolt://{REFUSED}", "neo4j", SECRET)
        driver.close()


# ---------------------------------------------------------------------------
# scripts/migrate_sqlite_to_pg.py, run as an operator would run it
# ---------------------------------------------------------------------------


def _run_migrate(tmp_path: Path, url: str, *extra: str) -> subprocess.CompletedProcess[str]:
    work = tmp_path / "cwd"
    work.mkdir(exist_ok=True)
    sql_db = tmp_path / "opencrab.db"
    if not sql_db.exists():
        sqlite3.connect(sql_db).close()
    env = {k: v for k, v in os.environ.items() if k not in {"POSTGRES_URL", "OPENCRAB_PG_TEST_URL"}}
    env["LOCALCRAB_ENV_FILE"] = os.devnull
    env["LOCAL_DATA_DIR"] = str(tmp_path / "data")
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "migrate_sqlite_to_pg.py"), "--sql-db", str(sql_db),
         "--only", "sql", "--pg-url", url, *extra],
        cwd=work, env=env, capture_output=True, text=True, timeout=300, check=False,
    )


class TestMigrateSqliteToPgOutput:
    @pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["apply", "dry-run"])
    @pytest.mark.parametrize(
        "name", ["with_password", "no_password", "key_value_dsn", "password_as_port", "bad_percent"]
    )
    def test_output_never_contains_the_password(self, tmp_path: Path, name: str, mode: tuple[str, ...]) -> None:
        proc = _run_migrate(tmp_path, ALL_INPUTS[name], *mode)
        assert_no_secret(proc.stdout + proc.stderr)
        header = redacted_url(ALL_INPUTS[name])
        assert f"# pg-url   : {header}" in proc.stdout
        if name in ("with_password", "no_password"):
            assert f"{REFUSED}/nodb" in header
        if mode:
            assert proc.returncode == 0, proc.stdout + proc.stderr
        elif name in ("key_value_dsn", "password_as_port"):
            assert proc.returncode == 2
            assert "! --pg-url could not be used: UnparseableDatabaseURLError" in proc.stdout
            assert "Traceback" not in proc.stderr
        else:
            # The version guard connects to the target, fails, and reports identifiers only.
            assert proc.returncode == 1
            assert "! version guard could not run: OperationalError" in proc.stdout


# ---------------------------------------------------------------------------
# scripts/repair_pgvector_legacy_none_owner.py
# ---------------------------------------------------------------------------


class TestRepairPgvectorOutput:
    @pytest.mark.parametrize("name", sorted(ALL_INPUTS))
    def test_output_never_contains_the_password(
        self, name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("LOCALCRAB_ENV_FILE", os.devnull)
        code = repair.main(["--pg-url", ALL_INPUTS[name], "--table", "vectors"])
        captured = capsys.readouterr()
        assert_no_secret(captured.out + captured.err)
        assert code != 0  # nothing listens at the target
        assert f"# pg-url : {redacted_url(ALL_INPUTS[name])}" in captured.out
        assert "! could not connect: " in captured.out

    def test_multi_host_message_hides_an_at_sign_host(self) -> None:
        engine = repair.connect(f"postgresql://u:{LEFT}@{RIGHT}@a,b/db")
        reason = repair.target_identity_reason(engine) or ""
        assert "multiple hosts ([redacted])" in reason
        assert_no_secret(reason)

    def test_multi_host_message_keeps_a_plain_host(self) -> None:
        reason = repair.target_identity_reason(repair.connect("postgresql://u:p@host-a,host-b/db")) or ""
        assert "'host-a,host-b'" in reason


# ---------------------------------------------------------------------------
# scripts/migrate_to_local.py preflight
# ---------------------------------------------------------------------------


class _EchoError(Exception):
    """A driver error that quotes its input, as some parse errors do."""


def _fake_mongo_and_chroma(monkeypatch: pytest.MonkeyPatch) -> None:
    mongo = types.ModuleType("pymongo")

    def client(uri: str, **_: Any) -> Any:
        raise _EchoError(f"bad uri {uri}")

    mongo.MongoClient = client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymongo", mongo)
    chroma = types.ModuleType("chromadb")

    def http_client(**_: Any) -> Any:
        raise _EchoError("chroma down")

    chroma.HttpClient = http_client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "chromadb", chroma)


class TestMigrateToLocalPreflight:
    @pytest.mark.parametrize("pg_name", ["with_password", "password_as_port", "key_value_dsn", "bad_percent"])
    def test_preflight_errors_never_contain_a_password(
        self, pg_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_mongo_and_chroma(monkeypatch)
        buf = io.StringIO()
        from rich.console import Console

        monkeypatch.setattr(mig, "console", Console(file=buf, width=100000, color_system=None))
        args = Namespace(
            neo4j_uri=f"bolt://neo4j:{LEFT}@{REFUSED}", neo4j_user="neo4j", neo4j_pass=RIGHT,
            mongo_uri=f"mongodb://root:{SECRET}@{REFUSED}", mongo_db="opencrab",
            chroma_host="127.0.0.1", chroma_port=1, chroma_collection="c",
            pg_url=ALL_INPUTS[pg_name], skip_sql=True, allow_unmigrated=False,
        )
        with pytest.raises(SystemExit):
            mig.preflight(args)
        out = buf.getvalue()
        assert_no_secret(out)
        assert f"Neo4j: bolt://neo4j:***@{REFUSED}: Neo4jDriverConfigError" in out
        assert f"MongoDB: mongodb://root:***@{REFUSED}: _EchoError" in out
        assert f"PostgreSQL: {redacted_url(ALL_INPUTS[pg_name])}: " in out


# ---------------------------------------------------------------------------
# scripts/bench_graph_backends.py
# ---------------------------------------------------------------------------


def test_bench_neo4j_failure_output_has_no_password(capsys: pytest.CaptureFixture[str]) -> None:
    assert bench.make_neo4j_store(f"bolt://neo4j:{LEFT}@{REFUSED}", "neo4j", RIGHT) is None
    captured = capsys.readouterr()
    assert_no_secret(captured.out + captured.err)


# ---------------------------------------------------------------------------
# Product log lines
# ---------------------------------------------------------------------------


class TestProductLogs:
    def test_sql_store_connect_log_uses_redacted_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from opencrab.stores import sql_store

        monkeypatch.setattr(sql_store, "redacted_url", lambda url: "<<redacted-by-helper>>")
        caplog.set_level(logging.INFO, logger=sql_store.__name__)
        store = sql_store.SQLStore(url=f"sqlite:///{tmp_path / 'x.db'}")
        try:
            assert "SQL store connected (<<redacted-by-helper>>)" in caplog.text
        finally:
            store.close()

    def test_neo4j_unavailable_warning_has_no_password(self, caplog: pytest.LogCaptureFixture) -> None:
        from opencrab.stores import neo4j_store

        caplog.set_level(logging.WARNING, logger=neo4j_store.__name__)
        store = neo4j_store.Neo4jStore(f"bolt://neo4j:{LEFT}@{REFUSED}", "neo4j", RIGHT)
        assert not store.available
        assert_no_secret(caplog.text)
        assert f"Neo4j unavailable (bolt://neo4j:***@{REFUSED}): Neo4jDriverConfigError" in caplog.text

    def test_mongo_unavailable_warning_has_no_password(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from opencrab.stores import mongo_store

        _fake_mongo_and_chroma(monkeypatch)
        caplog.set_level(logging.WARNING, logger=mongo_store.__name__)
        store = mongo_store.MongoStore(uri=f"mongodb://root:{SECRET}@{REFUSED}", db_name="opencrab")
        assert not store.available
        assert_no_secret(caplog.text)
        assert f"MongoDB unavailable (mongodb://root:***@{REFUSED}): _EchoError" in caplog.text
