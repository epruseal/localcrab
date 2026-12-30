"""CLI console output does not carry PostgreSQL error text (#897).

A broad ``except`` in ``opencrab/cli.py`` writes the exception to the console. Timer and pipeline runs keep
that output in the operations log. A PostgreSQL error carries row values (``DETAIL``), input values and
``LINE`` excerpts in its text. Each broad site uses ``db_errors.log_safe_text`` (#892). The output keeps
the type names and the SQLSTATE.

Each test drives one broad site through ``CliRunner`` and makes a collaborator raise the error. The value
is a random string per test. A control turns the redaction off and shows that the same site prints the
value, so the test walks the path that leaks. The real PostgreSQL cases need ``OPENCRAB_PG_TEST_URL``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2
import psycopg2.errors
import pytest
from _vec_helpers import build_vector_store
from click.testing import CliRunner, Result
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from opencrab import cli
from opencrab.cli import main
from opencrab.observability import db_errors
from tests._version_pg_env import PG_URL, admin_engine

pg_only = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


def _secret() -> str:
    return f"v897{uuid.uuid4().hex}"


def _flat(output: str) -> str:
    """Rich wraps long lines. Remove all white space so that a wrapped value still matches."""
    return "".join(output.split())


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Injected:
    exc: BaseException
    secret: str
    markers: tuple[str, ...]


def _synthetic() -> Injected:
    """The shape of a type conversion error that SQLAlchemy wraps. The value is in the first line and
    in the ``LINE`` excerpt. ``diag`` is empty because no server made it."""
    secret = _secret()
    orig = psycopg2.errors.InvalidTextRepresentation(
        f'invalid input syntax for type integer: "{secret}"\nLINE 1: SELECT CAST(\'{secret}\' AS integer)\n'
    )
    try:
        raise orig
    except psycopg2.Error as caught:
        try:
            raise sa_exc.DataError("SELECT CAST(%(v)s AS integer)", None, caught) from caught
        except sa_exc.DataError as wrapped:
            return Injected(wrapped, secret, ("DataError", "InvalidTextRepresentation"))


def _real_errors() -> dict[str, Injected]:
    """Errors that the test PostgreSQL server returns. A temporary table keeps the server unchanged."""
    engine = admin_engine()
    out: dict[str, Injected] = {}
    try:
        unique = _secret()
        with engine.connect() as conn:
            conn.execute(text("CREATE TEMP TABLE t897 (k text CONSTRAINT t897_k_key UNIQUE)"))
            conn.execute(text("INSERT INTO t897 VALUES (:v)"), {"v": unique})
            try:
                conn.execute(text("INSERT INTO t897 VALUES (:v)"), {"v": unique})
            except sa_exc.IntegrityError as caught:
                out["unique"] = Injected(caught, unique, ("UniqueViolation[23505]",))
            conn.rollback()
        cast = _secret()
        with engine.connect() as conn:
            try:
                conn.execute(text("SELECT CAST(:v AS integer)"), {"v": cast})
            except sa_exc.DataError as caught:
                out["cast"] = Injected(caught, cast, ("InvalidTextRepresentation[22P02]",))
    finally:
        engine.dispose()
    assert set(out) == {"unique", "cast"}, "the test server did not fail the statements"
    return out


@pytest.fixture(scope="module")
def real_errors() -> dict[str, Injected]:
    return _real_errors()


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch, src_dir):
    """A local deployment in a temporary folder with a bootstrapped local user and a mock vector store.

    The vector store patch keeps ``ingest`` away from the real embedding chain (as in ``tests/test_cli.py``).
    """
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    from opencrab.auth import bootstrap_local_user
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_sql_store

    get_settings.cache_clear()
    sql = make_sql_store(get_settings())
    bootstrap_local_user(sql)
    sql.close()
    store = build_vector_store("sqlite-vec", tmp_path, dim=32)
    with patch("opencrab.stores.factory.make_vector_store", return_value=store):
        yield SimpleNamespace(data=tmp_path, src=src_dir, monkeypatch=monkeypatch)
    get_settings.cache_clear()


def _extraction(source_id: str):
    from opencrab.ontology.extractor import ExtractedEdge, ExtractedNode, ExtractionResult

    return ExtractionResult(
        source_id=source_id,
        nodes=[
            ExtractedNode(space="subject", node_type="Agent", node_id="a897", properties={"name": "A"}),
            ExtractedNode(space="resource", node_type="Project", node_id="p897", properties={"name": "P"}),
        ],
        edges=[
            ExtractedEdge(from_space="subject", from_id="a897", relation="owns", to_space="resource",
                          to_id="p897", properties={}),
        ],
        errors=[],
    )


def _extract(env: Any, extract_effect: Any = None) -> Result:
    (env.src / "doc.md").write_text("A owns P.")
    extractor = MagicMock()
    extractor.extract_from_file.side_effect = extract_effect or (lambda path: _extraction(str(path)))
    with patch("opencrab.ontology.extractor.LLMExtractor", return_value=extractor):
        return CliRunner().invoke(main, ["extract", str(env.src), "--api-key", "test-key"])


# ---------------------------------------------------------------------------
# Broad sites. Each driver makes one site receive ``exc`` and returns the CLI result.
# ---------------------------------------------------------------------------


def _ingest_audit(env: Any, exc: BaseException) -> Result:
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    real = LocalSQLDocStore.log_event

    def log_event(self, event_type, *args, **kwargs):
        if event_type == "ingest":
            raise exc
        return real(self, event_type, *args, **kwargs)

    (env.src / "doc.txt").write_text("plain content")
    env.monkeypatch.setattr(LocalSQLDocStore, "log_event", log_event)
    result = CliRunner().invoke(main, ["ingest", str(env.src), "-e", ".txt"])
    assert "audit record failed" in result.output, result.output
    return result


def _ingest_file(env: Any, exc: BaseException) -> Result:
    (env.src / "doc.txt").write_text("plain content")
    with patch("opencrab.pack.source_writer.write_source", side_effect=exc):
        result = CliRunner().invoke(main, ["ingest", str(env.src), "-e", ".txt"])
    assert "FAIL" in result.output, result.output
    return result


def _extract_node(env: Any, exc: BaseException) -> Result:
    with patch("opencrab.ontology.builder.OntologyBuilder.add_node", side_effect=exc):
        result = _extract(env)
    assert "node a897:" in result.output, result.output
    return result


def _extract_edge(env: Any, exc: BaseException) -> Result:
    with patch("opencrab.ontology.builder.OntologyBuilder.add_edge", side_effect=exc):
        result = _extract(env)
    assert "edge a897→p897:" in result.output, result.output
    return result


def _extract_file(env: Any, exc: BaseException) -> Result:
    result = _extract(env, extract_effect=exc)
    assert "FAIL:" in result.output, result.output
    return result


def _repair_anchors_builder(env: Any, exc: BaseException) -> Result:
    graph = MagicMock(available=True)
    env.monkeypatch.setattr(cli, "_make_stores", lambda *a, **k: SimpleNamespace(sql=MagicMock(available=True)))
    env.monkeypatch.setattr(cli, "_optional_store", lambda cfg, kind, **_: graph if kind == "graph" else None)
    with patch("opencrab.ontology.builder.OntologyBuilder", side_effect=exc), \
            patch("opencrab.pack.lifecycle.repair_missing_anchors", return_value={}):
        result = CliRunner().invoke(main, ["packs", "repair-anchors"])
    assert "Could not build builder" in result.output, result.output
    return result


def _repair_anchors_write(env: Any, exc: BaseException) -> Result:
    """``ensure_anchor`` turns a failed anchor write into a ``reason`` string. The command prints it as JSON."""
    with patch("opencrab.ontology.builder.OntologyBuilder.add_node", side_effect=exc):
        result = CliRunner().invoke(main, ["packs", "repair-anchors", "--apply"])
    assert "anchor write raised" in result.output, result.output
    return result


def _bm25_backfill(env: Any, exc: BaseException) -> Result:
    docs = MagicMock()
    docs.node_bm25_backfill_step.side_effect = exc
    env.monkeypatch.setattr(cli, "_node_index_doc_store", lambda: docs)
    result = CliRunner().invoke(main, ["packs", "bm25-index", "backfill"])
    assert result.exit_code == 1 and '"error"' in result.output, result.output
    return result


def _bm25_verify(env: Any, exc: BaseException) -> Result:
    """``bm25-index``의 다섯 명령이 함께 쓰는 오류 출력(#942)."""
    docs = MagicMock()
    docs.node_bm25_verify.side_effect = exc
    env.monkeypatch.setattr(cli, "_node_index_doc_store", lambda: docs)
    result = CliRunner().invoke(main, ["packs", "bm25-index", "verify"])
    assert result.exit_code == 1 and '"error"' in result.output, result.output
    return result


def _user_add(env: Any, exc: BaseException) -> Result:
    env.monkeypatch.setattr(cli, "_require_sql", lambda: MagicMock(available=True))
    with patch("opencrab.auth.create_user", side_effect=exc):
        result = CliRunner().invoke(main, ["user", "add", "someone"])
    assert result.exit_code == 1 and "Could not create user" in result.output, result.output
    return result


def _user_disable(env: Any, exc: BaseException) -> Result:
    env.monkeypatch.setattr(cli, "_require_sql", lambda: MagicMock(available=True))
    with patch("opencrab.auth.disable_user", side_effect=exc):
        result = CliRunner().invoke(main, ["user", "disable", "user_x"])
    assert result.exit_code == 1 and "Could not disable user" in result.output, result.output
    return result


SITES: dict[str, Callable[[Any, BaseException], Result]] = {
    "ingest-audit": _ingest_audit,
    "ingest-file": _ingest_file,
    "extract-node": _extract_node,
    "extract-edge": _extract_edge,
    "extract-file": _extract_file,
    "repair-anchors-builder": _repair_anchors_builder,
    "repair-anchors-write": _repair_anchors_write,
    "bm25-backfill": _bm25_backfill,
    "bm25-verify": _bm25_verify,
    "user-add": _user_add,
    "user-disable": _user_disable,
}

site_param = pytest.mark.parametrize("site", list(SITES))


def _assert_redacted(result: Result, injected: Injected) -> None:
    flat = _flat(result.output)
    assert injected.secret not in flat, result.output
    assert "DETAIL" not in result.output and "LINE1" not in flat, result.output
    for marker in injected.markers:
        assert _flat(marker) in flat, result.output


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@site_param
def test_synthetic_postgres_error_is_redacted(env, site):
    injected = _synthetic()
    _assert_redacted(SITES[site](env, injected.exc), injected)


@site_param
def test_control_without_redaction_shows_value(env, site):
    """The same site prints the value when ``log_safe_text`` is plain ``str``."""
    injected = _synthetic()
    env.monkeypatch.setattr(db_errors, "log_safe_text", str)
    result = SITES[site](env, injected.exc)
    assert injected.secret in _flat(result.output), result.output


JSON_SITES = {"repair-anchors-write", "bm25-backfill", "bm25-verify"}


@site_param
def test_non_postgres_error_text_is_unchanged(env, site):
    """An error without a PostgreSQL link keeps its text exactly.

    Rich does not read the brackets as markup or ``:fire:`` as an emoji code. A trailing backslash stays
    one backslash (``rich.markup.escape`` doubles it when no tag follows). The JSON sites show the text
    with JSON escapes.
    """
    message = f"guidance {_secret()} [x] [/y] :fire: tail\\"
    result = SITES[site](env, RuntimeError(message))
    expected = json.dumps(message)[1:-1] if site in JSON_SITES else message
    flat = _flat(result.output)
    assert _flat(expected) in flat, result.output
    if site not in JSON_SITES:
        assert "tail\\\\" not in flat, result.output


@pg_only
@pytest.mark.parametrize("kind", ["unique", "cast"])
@site_param
def test_real_postgres_error_is_redacted(env, real_errors, site, kind):
    injected = real_errors[kind]
    assert injected.secret in str(injected.exc)  # the raw text carries the value
    _assert_redacted(SITES[site](env, injected.exc), injected)


def test_console_error_text_is_plain_text():
    text = cli._console_error_text(RuntimeError("[bold]x[/bold] :fire: \\"), "red")
    assert text.plain == "[bold]x[/bold] :fire: \\"
    assert text.style == "red" and not text.spans


def test_console_error_text_uses_identifiers_for_postgres_errors():
    injected = _synthetic()
    assert cli._console_error_text(injected.exc).plain == "DataError <- InvalidTextRepresentation"
