"""#713: connection strings never put a password into output, logs or error messages.

Every test uses synthetic markers made in this file. ``SECRET`` is a whole
password. ``LEFT`` and ``RIGHT`` sit on the two sides of a separator inside a
password, so a check also fails when only one side leaks. Each check looks for
every marker and its percent-encoded forms in the whole output.

Control tests show that the same inputs leak through the old code paths
(``make_url`` errors, ``render_as_string``, ``split("@")``, raw driver
messages), so a pass here is not an empty check.

Test ids are fixed names (``ids=``): the markers change on every run.
Inputs that a connection attempt resolves point at ``127.0.0.1`` port 1 (``PGPORT=1``
for an input without a port), so
no test depends on DNS, except ``unencoded_at`` whose host is
``<marker>@127.0.0.1`` (not a valid DNS name; the resolver fails at once).
"""

from __future__ import annotations

import io
import logging
import os
import re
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

from opencrab.common.neo4j_driver import (
    Neo4jDriverConfigError,
    display_uri,
    driver_uri,
    make_driver,
)
from opencrab.observability.url_text import HIDDEN_URL, redacted_host, redacted_url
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
import migrate_graph_identity as graph_identity  # noqa: E402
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


# The four input kinds of the issue, plus parser quirks found in the reviews.
WITH_PASSWORD = f"postgresql://alice:{SECRET}@{REFUSED}/nodb"
NO_PASSWORD = f"postgresql://alice@{REFUSED}/nodb"
KEY_VALUE_DSN = f"host=127.0.0.1 port=1 user=alice password={SECRET} dbname=nodb"
PASSWORD_AS_PORT = f"postgresql://alice:{SECRET}/nodb"  # host left out: make_url reads the password as the port
NOT_A_URL = f"not a url {SECRET}"
QUERY_PASSWORD = f"postgresql://alice@{REFUSED}/nodb?sslmode=disable&password={SECRET}"
UNENCODED_AT = f"postgresql://alice:{LEFT}@{RIGHT}@{REFUSED}/nodb"  # host becomes "<RIGHT>@127.0.0.1"
SLASH_IN_USER = f"postgresql://127.0.0.1/x:{SECRET}@{REFUSED}/nodb"  # database becomes "x:<secret>@..."; port from PGPORT
QUERY_BEFORE_AT = f"postgresql://h?password={SECRET}@{REFUSED}/nodb"  # user becomes "h?password=<secret>"
FRAGMENT = f"postgresql://alice@127.0.0.1#{SECRET}/nodb"  # host becomes "127.0.0.1#<secret>"
SAME_AS_USER = f"postgresql://{SECRET}:{SECRET}@{REFUSED}/{SECRET}"
ENCODED_PASSWORD = f"postgresql://alice:{quote(LEFT + '@/' + RIGHT, safe='')}@{REFUSED}/nodb"
BAD_PERCENT = f"postgresql://alice:{LEFT}%zz{RIGHT}@{REFUSED}/nodb"  # libpq quotes the bad token
NON_UTF8 = f"postgresql://alice:{SECRET}\udcff@{REFUSED}/nodb"  # surrogate escape of a non-UTF-8 byte
# A nested libpq DSN in the query. SQLAlchemy passes it to psycopg2 as ``dsn=``, libpq refuses the bad
# percent-encoding, and the error quotes the token, password included.
NESTED_BAD_PERCENT = f"postgresql://alice@{REFUSED}/nodb?dsn=" + quote(
    f"postgresql://alice:{LEFT}%zz{RIGHT}@{REFUSED}/nodb", safe=""
)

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
    "fragment": FRAGMENT,
    "same_as_user": SAME_AS_USER,
    "encoded_password": ENCODED_PASSWORD,
    "bad_percent": BAD_PERCENT,
    "non_utf8": NON_UTF8,
    "nested_bad_percent": NESTED_BAD_PERCENT,
}
NAMES = sorted(ALL_INPUTS)


# ---------------------------------------------------------------------------
# Controls: the old code paths leak these inputs.
# ---------------------------------------------------------------------------


class TestControlsLeakWithoutTheFix:
    @pytest.mark.parametrize(
        "name", ["query_password", "unencoded_at", "slash_in_user", "query_before_at", "fragment", "same_as_user"]
    )
    def test_hide_password_rendering_leaks(self, name: str) -> None:
        """The old display in repair_pgvector_legacy_none_owner.py."""
        rendered = make_url(ALL_INPUTS[name]).render_as_string(hide_password=True)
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

    def test_psycopg2_non_utf8_error_quotes_the_password(self) -> None:
        import psycopg2

        with pytest.raises(UnicodeEncodeError) as caught:
            psycopg2.connect(NON_UTF8)
        assert SECRET in repr(caught.value)

    def test_neo4j_driver_error_quotes_the_uri(self) -> None:
        from neo4j import GraphDatabase

        with pytest.raises(Exception) as caught:
            GraphDatabase.driver(f"bolt://neo4j:{SECRET}@{REFUSED}", auth=("neo4j", "x"))
        assert SECRET in str(caught.value)

    def test_neo4j_driver_path_warning_quotes_the_uri(self) -> None:
        from neo4j import GraphDatabase

        with pytest.warns(DeprecationWarning) as record:
            GraphDatabase.driver(f"bolt://{REFUSED}/{SECRET}", auth=("neo4j", "x")).close()
        assert any(SECRET in str(w.message) for w in record)


# ---------------------------------------------------------------------------
# redacted_url and redacted_host
# ---------------------------------------------------------------------------


class TestRedactedUrl:
    @pytest.mark.parametrize("name", NAMES)
    def test_no_input_shows_the_password(self, name: str) -> None:
        assert_no_secret(redacted_url(ALL_INPUTS[name]))

    def test_password_url_keeps_the_diagnostic_parts(self) -> None:
        assert redacted_url(WITH_PASSWORD) == f"postgresql://alice:***@{REFUSED}/nodb"

    def test_url_without_password_is_shown_as_is(self) -> None:
        assert redacted_url(NO_PASSWORD) == NO_PASSWORD

    def test_query_string_is_hidden_but_marked(self) -> None:
        assert redacted_url(QUERY_PASSWORD) == f"postgresql://alice@{REFUSED}/nodb?[query hidden]"

    @pytest.mark.parametrize(
        "name",
        ["key_value_dsn", "password_as_port", "not_a_url", "unencoded_at", "slash_in_user", "query_before_at",
         "fragment", "same_as_user", "non_utf8"],
    )
    def test_unsafe_or_unparseable_input_is_fully_hidden(self, name: str) -> None:
        assert redacted_url(ALL_INPUTS[name]) == HIDDEN_URL

    @pytest.mark.parametrize("value", ["", None, 42], ids=["empty", "none", "int"])
    def test_non_url_values_are_fully_hidden(self, value: Any) -> None:
        assert redacted_url(value) == HIDDEN_URL

    def test_default_config_url_is_hidden_because_user_equals_password(self) -> None:
        assert redacted_url("postgresql://opencrab:opencrab@localhost:5432/opencrab") == HIDDEN_URL

    def test_ipv6_host_and_port(self) -> None:
        assert redacted_url(f"postgresql://alice:{SECRET}@[::1]:5433/db") == "postgresql://alice:***@[::1]:5433/db"

    def test_encoded_separators_in_password_are_not_separators(self) -> None:
        assert redacted_url(ENCODED_PASSWORD) == f"postgresql://alice:***@{REFUSED}/nodb"

    @pytest.mark.parametrize("url", ["sqlite:////abs/opencrab.db", "sqlite:///:memory:", "bolt://localhost:7687"])
    def test_urls_without_secrets_render_unchanged(self, url: str) -> None:
        assert redacted_url(url) == url

    def test_redacted_host(self) -> None:
        assert redacted_host("chroma.local") == "chroma.local"
        assert redacted_host(f"http://u:{SECRET}@127.0.0.1") == "http://u:***@127.0.0.1"
        assert redacted_host(f"u:{SECRET}@127.0.0.1") == HIDDEN_URL
        assert redacted_host(None) == HIDDEN_URL


# ---------------------------------------------------------------------------
# opencrab.stores._pg_url: parse and connect errors carry no input text
# ---------------------------------------------------------------------------


def _all_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc)) + repr(exc) + str(exc)


class TestPgUrlErrors:
    @pytest.mark.parametrize("func", [normalize_pg_url, pg_connect_args], ids=["normalize", "connect_args"])
    @pytest.mark.parametrize("name", ["password_as_port", "key_value_dsn", "not_a_url", "non_utf8"])
    def test_parse_error_has_no_password_in_text_or_chain(self, func: Any, name: str) -> None:
        with pytest.raises(UnparseableDatabaseURLError) as caught:
            func(ALL_INPUTS[name])
        exc = caught.value
        assert isinstance(exc, ArgumentError) and isinstance(exc, ValueError)
        assert exc.__cause__ is None and exc.__context__ is None
        assert_no_secret(_all_text(exc))

    def test_create_engine_site_does_not_leak(self) -> None:
        from sqlalchemy import create_engine

        with pytest.raises(UnparseableDatabaseURLError) as caught:
            create_engine(normalize_pg_url(PASSWORD_AS_PORT), hide_parameters=True)
        assert_no_secret(_all_text(caught.value))

    @pytest.mark.parametrize("driver", ["postgresql", "postgres", "postgresql+psycopg2"])
    def test_nested_dsn_libpq_cannot_parse_is_refused_before_an_engine(self, driver: str) -> None:
        url = NESTED_BAD_PERCENT.replace("postgresql://", f"{driver}://", 1)
        with pytest.raises(UnparseableDatabaseURLError) as caught:
            normalize_pg_url(url)
        exc = caught.value
        assert exc.__cause__ is None and exc.__context__ is None
        assert_no_secret(_all_text(exc))

    @pytest.mark.parametrize(
        "url",
        [
            WITH_PASSWORD,
            f"postgresql://alice:{SECRET}@{REFUSED}/nodb?sslmode=disable&connect_timeout=5",
            "postgresql://u:p@host-a,host-b/db",
            "postgresql:///db?host=/run/postgresql",
            "postgresql://u@h/db?dsn=" + quote("host=h port=5432", safe=""),
            "postgresql://u:p@h/db?some_future_driver_option=x",
        ],
        ids=["password", "libpq-options", "multi-host", "unix-socket", "valid-nested-dsn", "unknown-key"],
    )
    def test_urls_without_a_bad_nested_dsn_still_normalize(self, url: str) -> None:
        assert normalize_pg_url(url).startswith("postgresql+psycopg2://")

    @pytest.mark.parametrize("name", ["bad_percent", "key_value_bad_percent", "with_password", "non_utf8"])
    def test_connect_psycopg2_error_has_no_password(self, name: str) -> None:
        url = KEY_VALUE_DSN.replace("password=", "password=%zz") if name == "key_value_bad_percent" else ALL_INPUTS[name]
        with pytest.raises(DatabaseConnectError) as caught:
            connect_psycopg2(url)
        exc = caught.value
        assert exc.__cause__ is None and exc.__context__ is None
        assert str(exc).startswith("PostgreSQL connection failed: ")
        assert_no_secret(_all_text(exc))


def test_probe_scripts_connect_through_the_helper() -> None:
    """Every direct psycopg2 connection in scripts/ goes through connect_psycopg2."""
    offenders = [
        str(path.relative_to(ROOT))
        for path in SCRIPTS_DIR.rglob("*.py")
        if re.search(r"\bpsycopg2\.connect\(", path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# opencrab.common.neo4j_driver (all Neo4j call sites use it)
# ---------------------------------------------------------------------------


class TestNeo4jDriver:
    @pytest.mark.parametrize(
        "uri",
        [f"bolt://neo4j:{SECRET}@{REFUSED}", f"bolt://{REFUSED}?password={SECRET}", f"nosuchscheme://{SECRET}", 42],
        ids=["userinfo", "bolt-query", "bad-scheme", "not-str"],
    )
    def test_refused_uri_never_reaches_the_output(self, uri: Any, recwarn: pytest.WarningsRecorder) -> None:
        from neo4j import GraphDatabase

        with pytest.raises(Neo4jDriverConfigError) as caught:
            make_driver(GraphDatabase, uri, "neo4j", SECRET)
        exc = caught.value
        assert exc.__context__ is None
        assert_no_secret(_all_text(exc) + "".join(str(w.message) for w in recwarn))

    @pytest.mark.parametrize(
        "suffix", [f"/{SECRET}", f"#{SECRET}", f"/{LEFT}#{RIGHT}", "", "/"], ids=["path", "fragment", "both", "bare", "root"]
    )
    def test_path_and_fragment_are_dropped_without_a_warning(
        self, suffix: str, recwarn: pytest.WarningsRecorder
    ) -> None:
        from neo4j import GraphDatabase

        uri = f"bolt://{REFUSED}{suffix}"
        assert driver_uri(uri) == f"bolt://{REFUSED}"
        assert display_uri(uri) == f"bolt://{REFUSED}"
        make_driver(GraphDatabase, uri, "neo4j", SECRET).close()
        assert_no_secret("".join(str(w.message) for w in recwarn))

    def test_routing_context_query_is_kept_but_hidden_in_output(self) -> None:
        uri = f"neo4j://{REFUSED}?policy={SECRET}"
        assert driver_uri(uri) == uri
        assert display_uri(uri) == f"neo4j://{REFUSED}?[query hidden]"

    def test_display_of_userinfo_uri_is_fixed_text(self) -> None:
        assert display_uri(f"bolt://neo4j:{SECRET}@{REFUSED}") == HIDDEN_URL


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
    @pytest.mark.parametrize("name", NAMES)
    def test_output_never_contains_the_password(
        self, name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("LOCALCRAB_ENV_FILE", os.devnull)
        monkeypatch.setenv("PGCONNECT_TIMEOUT", "5")
        monkeypatch.setenv("PGPORT", "1")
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

    def http_client(host: str = "", **_: Any) -> Any:
        raise _EchoError(f"bad host {host}")

    chroma.HttpClient = http_client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "chromadb", chroma)


class TestMigrateToLocalPreflight:
    @pytest.mark.parametrize(
        "pg_name", ["with_password", "password_as_port", "key_value_dsn", "bad_percent", "unencoded_at"]
    )
    def test_preflight_errors_never_contain_a_password(
        self, pg_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_mongo_and_chroma(monkeypatch)
        monkeypatch.setenv("PGCONNECT_TIMEOUT", "5")
        monkeypatch.setenv("PGPORT", "1")
        buf = io.StringIO()
        from rich.console import Console

        monkeypatch.setattr(mig, "console", Console(file=buf, width=100000, color_system=None))
        args = Namespace(
            neo4j_uri=f"bolt://{REFUSED}/{LEFT}", neo4j_user="neo4j", neo4j_pass=RIGHT,
            mongo_uri=f"mongodb://root:{SECRET}@{REFUSED}", mongo_db="opencrab",
            chroma_host=f"http://u:{SECRET}@127.0.0.1", chroma_port=1, chroma_collection="c",
            pg_url=ALL_INPUTS[pg_name], skip_sql=True, allow_unmigrated=False,
        )
        with pytest.raises(SystemExit):
            mig.preflight(args)
        out = buf.getvalue()
        assert_no_secret(out)
        assert f"Neo4j: bolt://{REFUSED}: " in out
        assert f"MongoDB: mongodb://root:***@{REFUSED}: _EchoError" in out
        assert "Chroma HTTP: http://u:***@127.0.0.1:1: _EchoError" in out
        assert f"PostgreSQL: {redacted_url(ALL_INPUTS[pg_name])}: " in out


# ---------------------------------------------------------------------------
# scripts/bench_graph_backends.py and scripts/migrate_graph_identity.py
# ---------------------------------------------------------------------------


class TestBenchOutput:
    def test_store_construction_error_has_no_password(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def store(uri: str, user: str, password: str, database: Any = None) -> Any:
            raise _EchoError(f"cannot open {uri} as {user}/{password}")

        monkeypatch.setattr(bench, "Neo4jStore", store)
        assert bench.make_neo4j_store(f"bolt://{REFUSED}/{LEFT}", "neo4j", RIGHT) is None
        captured = capsys.readouterr()
        assert "[경고] Neo4j 연결 실패: _EchoError" in captured.out
        assert_no_secret(captured.out + captured.err)

    @pytest.mark.parametrize("available", [False, True], ids=["unavailable", "available"])
    def test_connection_lines_show_the_display_uri(
        self, available: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        class FakeStore:
            def count_nodes(self) -> int:
                return 0

        monkeypatch.setattr(bench, "make_neo4j_store", lambda *_a: FakeStore() if available else None)
        monkeypatch.setattr(bench, "_safe_count", lambda _store: 0)
        monkeypatch.setattr(bench, "OUTPUT_DIR", tmp_path)
        bench.run_bench(
            scales=[], neo4j_uri=f"bolt://{REFUSED}/{SECRET}#{LEFT}", neo4j_user="neo4j", neo4j_pass=RIGHT,
            consistency_only=False, speed_only=False, dump_dir=tmp_path,
        )
        captured = capsys.readouterr()
        assert f"bolt://{REFUSED}" in captured.out
        assert_no_secret(captured.out + captured.err)


def test_graph_identity_dangling_report_has_no_password(capsys: pytest.CaptureFixture[str]) -> None:
    class Store:
        def count_dangling_edges(self) -> int:
            raise _EchoError(f"invalid dsn: invalid percent-encoded token: {SECRET}")

    graph_identity._report_dangling_edges(Store())
    captured = capsys.readouterr()
    assert "# dangling_edges=unavailable (_EchoError)" in captured.err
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

    @pytest.mark.parametrize(
        "uri,shown",
        [(f"bolt://neo4j:{LEFT}@{REFUSED}", HIDDEN_URL), (f"bolt://{REFUSED}/{SECRET}#{RIGHT}", f"bolt://{REFUSED}")],
        ids=["userinfo", "path-fragment"],
    )
    def test_neo4j_unavailable_warning_has_no_password(
        self, uri: str, shown: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        from opencrab.stores import neo4j_store

        caplog.set_level(logging.WARNING, logger=neo4j_store.__name__)
        store = neo4j_store.Neo4jStore(uri, "neo4j", SECRET)
        assert not store.available
        assert_no_secret(caplog.text)
        assert f"Neo4j unavailable ({shown}): " in caplog.text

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

    def test_chroma_unavailable_warning_has_no_password(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from opencrab.stores import chroma_store

        _fake_mongo_and_chroma(monkeypatch)
        caplog.set_level(logging.WARNING, logger=chroma_store.__name__)
        store = chroma_store.ChromaStore(host=f"http://u:{SECRET}@127.0.0.1", port=1, collection_name="c")
        assert not store.available
        assert_no_secret(caplog.text)
        assert "ChromaDB unavailable (http://u:***@127.0.0.1:1): _EchoError" in caplog.text


# ---------------------------------------------------------------------------
# A bad percent-encoding through the real entry points (lead ruling on finding 4)
#
# The SQLAlchemy exception object still holds the driver text. These tests show
# that no output channel carries it: stdout, stderr, log records at DEBUG and
# an uncaught traceback. The #892 hooks and safe_error_text do the work.
# ---------------------------------------------------------------------------

BAD_PERCENT_NAMES = ["bad_percent", "nested_bad_percent"]
_ENV_DROP = (
    "POSTGRES_URL", "OPENCRAB_PG_TEST_URL", "SINGLE_SQLITE_FILE", "STORAGE_MODE", "VECTOR_BACKEND",
    "EMBEDDING_BACKEND", "NEO4J_URI", "NEO4J_PASSWORD", "MONGODB_URI", "LOCAL_DATA_DIR",
)
# Root logging at DEBUG to stderr, then the script as ``__main__``.
_RUN_SCRIPT = (
    "import logging, runpy, sys; logging.basicConfig(level=logging.DEBUG, stream=sys.stderr); "
    "path = sys.argv[1]; sys.argv = sys.argv[1:]; runpy.run_path(path, run_name='__main__')"
)


def _entry_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROP}
    env["LOCALCRAB_ENV_FILE"] = os.devnull
    env["LOCAL_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(SCRIPTS_DIR), env.get("PYTHONPATH", "")) if p)
    env["COLUMNS"] = "100000"  # rich must not wrap a marker across two lines
    env["PGCONNECT_TIMEOUT"] = "5"
    env["ANONYMIZED_TELEMETRY"] = "False"  # chromadb: no outbound telemetry from a test
    env.update(extra)
    return env


def _run_entry(tmp_path: Path, argv: list[str], **extra: str) -> subprocess.CompletedProcess[str]:
    work = tmp_path / "cwd"
    work.mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, *argv], cwd=work, env=_entry_env(tmp_path, **extra),
        capture_output=True, text=True, timeout=300, check=False,
    )


def test_control_sqlalchemy_error_quotes_the_nested_password() -> None:
    """Without the URL check the first connection raises an error that carries the password."""
    from sqlalchemy import create_engine
    from sqlalchemy.exc import DBAPIError

    engine = create_engine(make_url(NESTED_BAD_PERCENT).set(drivername="postgresql+psycopg2"))
    with pytest.raises(DBAPIError) as caught:
        engine.connect()
    text = "".join(traceback.format_exception(caught.value))
    assert LEFT in str(caught.value) and RIGHT in text


class TestBadPercentThroughEntryPoints:
    @pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["apply", "dry-run"])
    @pytest.mark.parametrize("name", BAD_PERCENT_NAMES)
    def test_migrate_sqlite_to_pg(self, tmp_path: Path, name: str, mode: tuple[str, ...]) -> None:
        sql_db = tmp_path / "opencrab.db"
        sqlite3.connect(sql_db).close()
        proc = _run_entry(tmp_path, [
            "-c", _RUN_SCRIPT, str(SCRIPTS_DIR / "migrate_sqlite_to_pg.py"), "--sql-db", str(sql_db),
            "--only", "sql", "--pg-url", ALL_INPUTS[name], *mode,
        ])
        assert_no_secret(proc.stdout + proc.stderr)
        assert f"# pg-url   : {redacted_url(ALL_INPUTS[name])}" in proc.stdout
        if mode:
            assert proc.returncode == 0, proc.stdout + proc.stderr
        elif name == "bad_percent":
            assert proc.returncode == 1, proc.stdout + proc.stderr
            assert "! version guard could not run: OperationalError" in proc.stdout
        else:
            assert proc.returncode == 2, proc.stdout + proc.stderr
            assert "! --pg-url could not be used: UnparseableDatabaseURLError" in proc.stdout

    @pytest.mark.parametrize("mode", [("--skip-graph",), ("--dry-run",)], ids=["apply", "dry-run"])
    @pytest.mark.parametrize("name", BAD_PERCENT_NAMES)
    def test_migrate_to_local(self, tmp_path: Path, name: str, mode: tuple[str, ...]) -> None:
        proc = _run_entry(tmp_path, [
            "-c", _RUN_SCRIPT, str(SCRIPTS_DIR / "migrate_to_local.py"), *mode,
            "--local-data-dir", str(tmp_path / "data"), "--pg-url", ALL_INPUTS[name],
            "--neo4j-uri", f"bolt://{REFUSED}", "--mongo-uri", f"mongodb://{REFUSED}",
            "--chroma-host", "127.0.0.1", "--chroma-port", "1",
        ])
        assert_no_secret(proc.stdout + proc.stderr)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert f"PostgreSQL: {redacted_url(ALL_INPUTS[name])}: " in proc.stdout

    @pytest.mark.parametrize("name", BAD_PERCENT_NAMES)
    def test_migrate_to_local_sql_step(
        self, tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The apply path past the preflight: migrate_sql fails and main() reports it."""
        from rich.console import Console

        buf = io.StringIO()
        monkeypatch.setattr(mig, "console", Console(file=buf, width=100000, color_system=None))
        monkeypatch.setattr(mig, "preflight", lambda args: {"counts": {}, "pg_engine": None})
        monkeypatch.setattr(mig, "check_reverse_preflight", lambda *a, **k: None)
        monkeypatch.setattr(mig, "backup_local_data", lambda *a, **k: None)
        monkeypatch.setattr(sys, "argv", [
            "migrate_to_local.py", "--skip-graph", "--skip-docs", "--skip-vectors",
            "--local-data-dir", str(tmp_path / "data"), "--pg-url", ALL_INPUTS[name],
        ])
        monkeypatch.setenv("PGCONNECT_TIMEOUT", "5")
        caplog.set_level(logging.DEBUG)
        assert mig.main() == 1
        captured = capsys.readouterr()
        out = buf.getvalue()
        assert_no_secret(out + captured.out + captured.err + caplog.text)
        assert "! 마이그레이션 실패" in out

    @pytest.mark.parametrize("name", BAD_PERCENT_NAMES)
    def test_product_store_construction_and_uncaught_traceback(self, tmp_path: Path, name: str) -> None:
        """Every pg store step, the CLI print sites, then an uncaught error through the #892 hook.

        Each step prints its result or ``type(exc).__name__`` and ``str(exc)``, as the CLI sites
        that print ``{exc}`` without the #892 guard do (#897). The last call is not caught.
        """
        code = (
            "import logging, sys; logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)\n"
            "from opencrab.config import get_settings\n"
            "from opencrab.pack.read_scope import assert_registry_covers_graph\n"
            "from opencrab.stores import factory\n"
            "from opencrab.stores.pg_vector_store import PgVectorStore\n"
            "cfg = get_settings()\n"
            "def site(name, call):\n"
            "    try:\n"
            "        result = call()\n"
            "    except Exception as exc:\n"
            "        print('site', name, 'printed', type(exc).__name__, f'{exc}')\n"
            "        return None\n"
            "    print('site', name, 'returned', getattr(result, 'available', result))\n"
            "    return result\n"
            "sql = site('make_sql_store', lambda: factory.make_sql_store(cfg))\n"
            "graph = site('make_graph_store', lambda: factory.make_graph_store(cfg))\n"
            "site('make_doc_store', lambda: factory.make_doc_store(cfg))\n"
            "vec = site('pg_vector_store', lambda: PgVectorStore(factory._get_pg_engine(cfg.postgres_url),\n"
            "    embedding_function=lambda texts: [[0.0] * 4 for _ in texts], dim=4))\n"
            "site('registry', lambda: assert_registry_covers_graph(sql, graph))\n"
            "site('sql_ping', lambda: sql.ping())\n"
            "site('graph_ping', lambda: graph.ping())\n"
            "site('vec_count', lambda: vec.count())\n"
            "factory._get_pg_engine(cfg.postgres_url).connect()\n"
        )
        proc = _run_entry(tmp_path, ["-c", code], STORAGE_MODE="pg", POSTGRES_URL=ALL_INPUTS[name])
        assert_no_secret(proc.stdout + proc.stderr)
        assert proc.returncode == 1
        assert proc.stdout.count("site ") == 8, proc.stdout + proc.stderr
        assert "Traceback" in proc.stderr
        if name == "bad_percent":
            # The URL parses. The connection fails, and a print site shows the driver text.
            assert "site make_sql_store returned False" in proc.stdout
            assert "site registry printed OperationalError" in proc.stdout
            assert "connection to server" in proc.stdout
        else:
            # The nested DSN is refused before an engine exists, with no value in the text.
            refused = "printed UnparseableDatabaseURLError database URL could not be parsed (value withheld)"
            for step in ("make_sql_store", "make_graph_store", "make_doc_store"):
                assert f"site {step} {refused}" in proc.stdout
            assert f"site pg_vector_store {refused}" in proc.stdout
            assert proc.stderr.rstrip().endswith("(value withheld)"), proc.stderr

    @pytest.mark.parametrize("name", BAD_PERCENT_NAMES)
    def test_opencrab_status_cli(self, tmp_path: Path, name: str) -> None:
        code = (
            "import logging, sys; logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)\n"
            "from opencrab.cli import main\n"
            "sys.argv = ['opencrab', 'status']\n"
            "main()\n"
        )
        proc = _run_entry(
            tmp_path, ["-c", code], STORAGE_MODE="pg", POSTGRES_URL=ALL_INPUTS[name],
            VECTOR_BACKEND="pgvector", EMBEDDING_BACKEND="minilm",
        )
        assert_no_secret(proc.stdout + proc.stderr)
        if name == "bad_percent":
            assert "UNAVAILABLE" in proc.stdout, proc.stdout + proc.stderr
        else:
            # The pg factory refuses the URL, as for any unparseable POSTGRES_URL. The traceback has no value.
            assert proc.returncode != 0
            assert proc.stderr.rstrip().endswith("(value withheld)"), proc.stderr
