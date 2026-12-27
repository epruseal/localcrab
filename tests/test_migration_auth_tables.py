"""#151: users/api_tokens/packs migrate in both directions.

#144 added those three tables to SQLStore but left them out of both migration
scripts, guarding the gap with a fail-closed ``--allow-unmigrated`` flag because
no PostgreSQL was available to verify a migration against. One exists now, so
this file both pins the copy itself and pins the properties that made the copy
risky enough to defer: a corrupted value must not be coerced, an outdated column
set must not produce a partial copy, and a token hash must never reach operator
output.

Tests needing PostgreSQL skip without ``OPENCRAB_PG_TEST_URL`` and otherwise run
inside a per-test schema they create and drop, so they never see (or disturb)
anything else in the shared test database.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg2
import pytest

SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import _migration_tables as mt  # noqa: E402
import migrate_sqlite_to_pg as fwd  # noqa: E402

AUTH_TABLES = ("users", "api_tokens", "packs")

# A value that must never appear in operator output. Distinctive enough that a
# substring search cannot collide with anything else the scripts print.
SECRET_HASH = hashlib.sha256(b"issue-151-never-print-me").hexdigest()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _sqlite_source(path: str, *, tables: tuple[str, ...] | None = None) -> None:
    """Build a source opencrab.db through SQLStore itself, so the schema under
    test is the real one rather than a copy that can drift from it."""
    from opencrab.stores.sql_store import SQLStore

    store = SQLStore(url=f"sqlite:///{path}")
    assert store.available
    store._engine.dispose()
    if tables is not None:
        with sqlite3.connect(path) as conn:
            for spec in mt.SQL_TABLE_SPECS:
                if spec.name not in tables:
                    conn.execute(f"DROP TABLE IF EXISTS {spec.name}")


def _seed_auth_rows(path: str) -> None:
    """Populate the three tables with a matrix chosen to break sloppy copies.

    Every nullable column appears both NULL and non-NULL, an empty string sits
    next to a NULL so the two cannot be confused, timestamps differ per column
    so a transposed copy shows up, and the microsecond value is six digits --
    SQLite renders three-digit subsecond text that a round trip would widen.
    """
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO users (user_id, display_name, is_local, disabled, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                ("u-local", "Local User", 1, 0, "2026-01-02 03:04:05"),
                ("u-remote", "Remote User", 0, 0, "2026-01-02 03:04:06"),
                ("u-empty", "", 0, 0, "2026-01-02 03:04:07.123456"),
                ("u-disabled", "Disabled User", 0, 1, "2026-01-02 03:04:08"),
            ],
        )
        conn.executemany(
            "INSERT INTO api_tokens "
            "(token_id, user_id, token_hash, name, created_at, last_used_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("t-bare", "u-local", "hash-bare", None, "2026-02-01 00:00:01", None, None),
                (
                    "t-full",
                    "u-remote",
                    "hash-full",
                    "named token",
                    "2026-02-01 00:00:02",
                    "2026-02-02 11:22:33.654321",
                    "2026-02-03 22:33:44",
                ),
                ("t-partial", "u-remote", "hash-partial", "", "2026-02-01 00:00:03", None,
                 "2026-02-04 05:06:07"),
            ],
        )
        conn.executemany(
            "INSERT INTO packs (pack_id, owner_id, visibility, title, description, "
            "forked_from, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("p-bare", "u-local", "private", None, None, None,
                 "2026-03-01 00:00:01", "2026-03-01 00:00:02"),
                ("p-full", "u-remote", "public", "Titled", "Described", "p-bare",
                 "2026-03-02 00:00:03", "2026-03-02 00:00:04.999999"),
                ("p-empty", "u-remote", "private", "", "", None,
                 "2026-03-03 00:00:05", "2026-03-03 00:00:06"),
            ],
        )


def _dump(path: str, table: str, columns: list[str]) -> set[tuple]:
    """Rows as tuples over an explicit column list -- ``SELECT *`` would hide a
    column-order mistake behind a matching set."""
    with sqlite3.connect(path) as conn:
        return set(conn.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall())


def _cols(spec: mt.SqlTableSpec) -> list[str]:
    return sorted(spec.required_columns)


@pytest.fixture
def pg_schema_dsn() -> Any:
    """A DSN pinned to a throwaway schema via ``search_path``.

    The skip is decided before the schema is created: skipping after would leave
    it behind in the shared database, and ``DROP`` runs from ``finally`` so a
    failing test does not either.
    """
    dsn = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not dsn:
        pytest.skip("OPENCRAB_PG_TEST_URL 미설정 - PG 이관 테스트 스킵")

    from sqlalchemy import create_engine, text

    schema = f"t{uuid.uuid4().hex[:12]}_o151"
    admin = create_engine(dsn)
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception:  # noqa: BLE001
        admin.dispose()
        pytest.skip(f"PG 테스트 DB 접속 불가: {dsn.rsplit('@', 1)[-1]}")
    sep = "&" if "?" in dsn else "?"
    try:
        yield f"{dsn}{sep}options=-csearch_path%3D{schema}"
    finally:
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _pg_rows(dsn: str, table: str, columns: list[str]) -> set[tuple]:
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    try:
        with engine.connect() as conn:
            return set(conn.execute(text(f"SELECT {', '.join(columns)} FROM {table}")).fetchall())
    finally:
        engine.dispose()


def _pg_count(dsn: str, table: str) -> int:
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    try:
        with engine.connect() as conn:
            return int(conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())
    finally:
        engine.dispose()


def _sqlite_artifacts(path: str | Path) -> dict[str, dict[str, Any]]:
    """Capture only SQLite file bytes and hashes, without opening SQLite."""
    db_path = Path(path)
    candidates = (
        db_path,
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
        Path(f"{path}-journal"),
    )
    artifacts: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            payload = candidate.read_bytes()
            artifacts[candidate.name] = {
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        except FileNotFoundError:
            # A SQLite sidecar may disappear between is_file() and read_bytes().
            continue
    return artifacts


def _assert_sqlite_artifacts_unchanged(
    path: str | Path,
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    *,
    label: str,
) -> None:
    main_name = Path(path).name
    assert main_name in before, f"{label}: main SQLite DB was absent before the run"
    assert main_name in after, f"{label}: main SQLite DB disappeared after the run"
    assert before[main_name] == after[main_name], (
        f"{label}: main SQLite DB bytes/SHA changed: "
        f"before={before[main_name]!r} after={after[main_name]!r}"
    )

    common_sidecars = (set(before) & set(after)) - {main_name}
    changed_sidecars = {
        name: {"before": before[name], "after": after[name]}
        for name in sorted(common_sidecars)
        if before[name] != after[name]
    }
    created = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    if created or removed:
        print(
            f"# [{label}] SQLite sidecar raw evidence: "
            f"created={created!r} removed={removed!r} "
            "cause=sidecar-set-lifecycle (not a source-write verdict)"
        )
    assert not changed_sidecars, (
        f"{label}: common SQLite sidecar bytes/SHA changed: {changed_sidecars!r}"
    )


def _pg_schema_snapshot(dsn: str) -> dict[str, Any]:
    """Read the target schema catalog and the seeded auth sentinel only."""
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    try:
        with engine.connect() as conn:
            relations = tuple(
                (row[0], row[1])
                for row in conn.execute(text(
                    "SELECT c.relname, c.relkind "
                    "FROM pg_class AS c "
                    "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() "
                    "ORDER BY c.relkind, c.relname"
                ))
            )
            relation_names = {name for name, _kind in relations}
            users = None
            if "users" in relation_names:
                users = tuple(
                    tuple(row)
                    for row in conn.execute(text(
                        "SELECT user_id, display_name, is_local, disabled, created_at "
                        "FROM users ORDER BY user_id"
                    ))
                )
            return {"relations": relations, "users": users}
    finally:
        engine.dispose()


def _assert_pg_schema_unchanged(
    before: dict[str, Any], after: dict[str, Any], *, label: str
) -> None:
    assert after == before, f"{label}: target catalog/users snapshot changed"
    relation_names = {name for name, _kind in after["relations"]}
    assert relation_names.isdisjoint(
        {"api_tokens", "packs", "doc_nodes", "doc_sources", "audit_log"}
    )


def _run_forward(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["migrate_sqlite_to_pg.py", *argv])
    return fwd.main()


# ---------------------------------------------------------------------------
# Single source of truth
# ---------------------------------------------------------------------------


class TestTableSpecs:
    def test_specs_match_sqlstore_tables(self) -> None:
        """The drift detector. The three lists this issue merged went stale
        silently; measuring SQLStore's real tables means the next table added
        there fails here instead of being dropped by a migration."""
        assert mt.MIGRATED_TABLES == mt.sqlstore_owned_tables()

    def test_drift_reference_is_measured_not_restated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Guards the guard: if `sqlstore_owned_tables` ever came from the spec
        list, the comparison above would be true by construction and would never
        detect anything. Emptying the spec list must not change what it reports.
        """
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset())
        monkeypatch.setattr(mt, "SQL_TABLE_SPECS", ())
        assert "users" in mt.sqlstore_owned_tables()

    def test_users_is_copied_before_its_dependents(self) -> None:
        """api_tokens.user_id and packs.owner_id reference users, and
        PostgreSQL enforces that even though SQLite does not."""
        order = [s.name for s in mt.SQL_TABLE_SPECS]
        assert order.index("users") < order.index("api_tokens")
        assert order.index("users") < order.index("packs")

    def test_token_hash_is_never_a_natural_key(self) -> None:
        """safe_error_text prints ``key=``, so a conflict_key must not be a
        secret."""
        for spec in mt.SQL_TABLE_SPECS:
            assert "token_hash" not in (spec.conflict_key or ())

    def test_no_hardcoded_table_lists_remain(self) -> None:
        """Pins the removal itself: the point of #151 is that these lists exist
        once, so a reintroduced literal is a regression even if tests pass."""
        source = (SCRIPTS_DIR / "migrate_sqlite_to_pg.py").read_text(encoding="utf-8")
        assert "_AUTH_TABLES" not in source
        assert '"lever_simulations", "rebac_policies"' not in source
        assert "'lever_simulations', 'rebac_policies'" not in source


# ---------------------------------------------------------------------------
# Column validation
# ---------------------------------------------------------------------------


class TestColumnResolution:
    def test_stale_source_column_set_is_rejected(self) -> None:
        """A packs table predating #146 has no owner_id. Copying what overlaps
        would look like success while dropping ownership."""
        spec = mt.SPEC_BY_NAME["packs"]
        stale = [c for c in sorted(spec.required_columns) if c != "owner_id"]
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.resolve_columns(spec, stale, sorted(spec.required_columns))
        assert "owner_id" in str(excinfo.value)
        assert "packs" in str(excinfo.value)

    def test_stale_target_column_set_is_rejected(self) -> None:
        spec = mt.SPEC_BY_NAME["packs"]
        stale = [c for c in sorted(spec.required_columns) if c != "visibility"]
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.resolve_columns(spec, sorted(spec.required_columns), stale)
        assert "visibility" in str(excinfo.value)

    def test_source_only_column_is_rejected(self) -> None:
        """Asymmetric on purpose: this direction loses data."""
        spec = mt.SPEC_BY_NAME["users"]
        src = [*sorted(spec.required_columns), "extra_col"]
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.resolve_columns(spec, src, sorted(spec.required_columns))
        assert "extra_col" in str(excinfo.value)

    def test_target_only_column_is_allowed(self) -> None:
        """The other direction is filled by the target's default -- an older
        SQLite migrating into a newer PostgreSQL must keep working."""
        spec = mt.SPEC_BY_NAME["users"]
        src = sorted(spec.required_columns)
        cols = mt.resolve_columns(spec, src, [*src, "added_later"])
        assert "added_later" not in cols
        assert set(cols) == spec.required_columns

    def test_surrogate_id_is_never_copied(self) -> None:
        """An explicit id does not advance a PostgreSQL SERIAL, so the first
        application write after the migration would collide."""
        spec = mt.SPEC_BY_NAME["ontology_nodes"]
        cols = mt.resolve_columns(
            spec, ["id", *sorted(spec.required_columns)], ["id", *sorted(spec.required_columns)]
        )
        assert "id" not in cols

    def test_copy_column_order_follows_the_source(self) -> None:
        spec = mt.SPEC_BY_NAME["users"]
        src = ["created_at", "user_id", "disabled", "display_name", "is_local"]
        assert mt.resolve_columns(spec, src, sorted(spec.required_columns)) == src


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------


class TestValueConversion:
    @pytest.mark.parametrize("bad", [2, -1, 7])
    def test_corrupt_boolean_is_refused_not_coerced(self, bad: int) -> None:
        """A SQLite rebac_policies table created before #152 has no CHECK on
        granted, so a real database can hold this today; the previous bool()
        call turned it into True."""
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.to_pg_bool(bad, table="rebac_policies", column="granted", key="s,p,r")
        assert str(bad) in str(excinfo.value)

    def test_boolean_error_does_not_echo_a_long_value(self) -> None:
        """SQLite is dynamically typed, so a 'boolean' column can hold a
        secret-length string; only int/bool are safe to print back."""
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.to_pg_bool(SECRET_HASH, table="users", column="is_local", key="u-1")
        assert SECRET_HASH not in str(excinfo.value)
        assert SECRET_HASH[:16] not in str(excinfo.value)
        assert "str" in str(excinfo.value)

    @pytest.mark.parametrize("good", [0, 1, True, False, None])
    def test_valid_booleans_pass(self, good: Any) -> None:
        out = mt.to_pg_bool(good, table="users", column="is_local", key="u-1")
        assert out is None if good is None else isinstance(out, bool)

    @pytest.mark.parametrize(
        "text_value",
        ["2026-08-18 12:34:56", "2026-08-18 12:34:56.123456", "2026-08-18 12:34:56+00:00", None],
    )
    def test_accepted_timestamp_text(self, text_value: Any) -> None:
        """The ``+00:00`` spelling is what the reverse script wrote before this
        change, so rejecting it would strand existing local databases."""
        mt.check_sqlite_timestamp(text_value, table="users", column="created_at", key="u-1")

    def test_unparseable_timestamp_is_refused_before_the_write(self) -> None:
        with pytest.raises(mt.MigrationError) as excinfo:
            mt.check_sqlite_timestamp(
                SECRET_HASH, table="api_tokens", column="last_used_at", key="t-1"
            )
        assert SECRET_HASH not in str(excinfo.value)
        assert "last_used_at" in str(excinfo.value)

# ---------------------------------------------------------------------------
# Operator-facing error text
# ---------------------------------------------------------------------------


class _StubDiag:
    """psycopg2's diag, with every free-text field poisoned.

    Three narrower redaction rules shipped and leaked in review: suppressing
    bind parameters still let ``DETAIL: Key (token_hash)=(...)`` through,
    dropping DETAIL/HINT/CONTEXT still let the ``LINE 1: ...`` context line
    through, and keeping the first line still leaked because a syntax error
    quotes the offending literal inside it. Emitting any of these fields is the
    shape every one of those bugs had.
    """

    sqlstate = "23505"
    constraint_name = "api_tokens_token_hash_key"
    table_name = "api_tokens"
    column_name = "token_hash"
    message_primary = f'duplicate key value violates unique constraint "{SECRET_HASH}"'
    message_detail = f"Key (token_hash)=({SECRET_HASH}) already exists."
    message_hint = SECRET_HASH
    context = SECRET_HASH


class _StubOrigError(psycopg2.Error):
    diag = _StubDiag()


class _StubWrapperError(Exception):
    def __init__(self) -> None:
        super().__init__(f"wrapped: {SECRET_HASH}")
        self.orig = _StubOrigError(f"orig: {SECRET_HASH}")


class TestSafeErrorText:
    def test_stub_diag_output_is_exactly_the_identifiers(self) -> None:
        """Exact equality, not just absence of the secret: an implementation
        that appends one more diag field passes an absence check on a synthetic
        exception (whose free-text fields are empty in real life) and only
        leaks on a class of error the test suite does not provoke."""
        assert mt.safe_error_text(_StubWrapperError(), table="api_tokens", key="t-full") == (
            "_StubOrigError [23505] constraint=api_tokens_token_hash_key "
            "pg_table=api_tokens pg_column=token_hash table=api_tokens key=t-full"
        )

    @pytest.mark.parametrize(
        "exc",
        [
            _StubWrapperError(),
            RuntimeError(f"DETAIL:  Key (token_hash)=({SECRET_HASH}) already exists."),
            RuntimeError(f'syntax error at or near "{SECRET_HASH}"'),
            RuntimeError(f"line one\nDETAIL:  Failing row contains ({SECRET_HASH},\nmore)"),
            RuntimeError(f"LINE 1: ...VALUES ('{SECRET_HASH}')\n                  ^"),
            RuntimeError(f"Not a boolean value: '{SECRET_HASH}'"),
            RuntimeError(f"Could not decode to UTF-8 column 'x' with text '{SECRET_HASH}'"),
            RuntimeError(""),
            ValueError(),
        ],
    )
    def test_no_driver_text_ever_survives(self, exc: Exception) -> None:
        out = mt.safe_error_text(exc, table="api_tokens", key="t-full")
        assert SECRET_HASH not in out
        assert SECRET_HASH[:16] not in out
        assert type(exc).__name__ in out or "_StubOrigError" in out

    @pytest.mark.parametrize(
        ("sqlstate", "column"),
        [("23502", "user_id"), ("23503", "user_id"), ("22007", None), ("42804", "is_local")],
    )
    def test_other_sqlstates_emit_identifiers_only(
        self, sqlstate: str, column: str | None
    ) -> None:
        """23505 alone is not enough coverage: an implementation that adds a
        free-text diag field only for one other sqlstate would pass a
        23505-only suite while leaking. A not-null violation is the worst case
        -- its DETAIL is the entire failing row."""

        class _Diag(_StubDiag):
            pass

        _Diag.sqlstate = sqlstate
        _Diag.column_name = column
        _Diag.constraint_name = None

        class _OrigError(_StubOrigError):
            diag = _Diag()

        class _WrappedError(Exception):
            orig = _OrigError()

        out = mt.safe_error_text(_WrappedError(), table="api_tokens", key="t-full")
        assert SECRET_HASH not in out
        assert SECRET_HASH[:16] not in out
        assert sqlstate in out

    def test_migration_error_passes_through(self) -> None:
        """Provenance, not content: this class's message is contractually built
        from identifiers, and swallowing it would leave the operator with a bare
        exception name for every schema and corruption failure."""
        err = mt.MigrationError("source table packs: required column(s) ['owner_id'] missing")
        assert mt.safe_error_text(err) == str(err)

    def test_known_constraint_gets_remedy_text(self) -> None:
        """The sanitizer can surface a constraint name but cannot invent the fix
        for it, so the guidance is a static mapping. An upsert on user_id cannot
        absorb a partial-index conflict, so this is the one failure an operator
        cannot diagnose from the constraint name alone."""

        class _Diag(_StubDiag):
            constraint_name = "idx_users_single_local"

        class _OrigError(_StubOrigError):
            diag = _Diag()

        class _WrappedError(Exception):
            orig = _OrigError()

        out = mt.safe_error_text(_WrappedError(), table="users")
        assert mt.CONSTRAINT_REMEDIES["idx_users_single_local"] in out
        assert SECRET_HASH not in out

    def test_unknown_constraint_gets_no_remedy(self) -> None:
        assert mt.CONSTRAINT_REMEDIES["idx_users_single_local"] not in mt.safe_error_text(
            _StubWrapperError()
        )


# ---------------------------------------------------------------------------
# Forward: absent tables (no PostgreSQL needed)
# ---------------------------------------------------------------------------


class TestForwardAbsentTables:
    def test_pre144_source_dry_run_reports_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """The counts used to be taken over a fixed list before the dry-run
        branch, so a database predating these tables died on 'no such table'."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db, tables=tuple(s.name for s in mt.SQL_TABLE_SPECS if s.name not in AUTH_TABLES))

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--dry-run")
        out = capsys.readouterr().out
        assert rc == 0
        assert "no such table" not in out.lower()
        for table in AUTH_TABLES:
            assert table in out

    def test_full_source_needs_no_allow_unmigrated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """The #144 guard existed because these three were not copied. They are
        now, so it must not fire for them."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--dry-run")
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: PASS" in out
        assert "excluded" not in out.lower()


# ---------------------------------------------------------------------------
# Forward: real PostgreSQL
# ---------------------------------------------------------------------------


def _sqlite_timestamp(value: Any) -> Any:
    """Spell a PostgreSQL datetime the way SQLite's ``datetime('now')`` does, in UTC."""
    if not isinstance(value, datetime):
        return value
    value = value.astimezone(UTC) if value.tzinfo is not None else value
    return value.strftime("%Y-%m-%d %H:%M:%S.%f" if value.microsecond else "%Y-%m-%d %H:%M:%S")


class TestForwardAgainstPostgres:
    def test_auth_rows_are_copied_verbatim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)

        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn, "--verify"
        )
        assert rc == 0
        for table in AUTH_TABLES:
            cols = _cols(mt.SPEC_BY_NAME[table])
            source = _dump(db, table, cols)
            target = {
                tuple(_sqlite_timestamp(v) for v in row)
                for row in _pg_rows(pg_schema_dsn, table, cols)
            }
            # is_local/disabled/granted come back as bool from PostgreSQL.
            target = {tuple(int(v) if isinstance(v, bool) else v for v in row) for row in target}
            assert target == source, table

    def test_corrupt_boolean_aborts_before_any_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        """The corruption sits in the last table copied, with rows in every
        earlier one: without a scan that precedes the first write, the auth
        tables would already be committed when it is found.

        The current SQLite DDL has a CHECK on ``granted`` (#152), so the table
        is rebuilt without it -- the shape of a database created before that
        CHECK, which is the only place such a row can exist."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE rebac_policies")
            conn.execute(
                "CREATE TABLE rebac_policies ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "subject_id TEXT NOT NULL, permission TEXT NOT NULL, "
                "resource_id TEXT NOT NULL, granted INTEGER NOT NULL DEFAULT 1, "
                "created_at TEXT DEFAULT (datetime('now')), "
                "UNIQUE (subject_id, permission, resource_id))"
            )
            conn.execute(
                "INSERT INTO rebac_policies (subject_id, permission, resource_id, granted, "
                "created_at) VALUES ('s', 'p', 'r', 2, '2026-04-01 00:00:00')"
            )

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        assert rc != 0
        for spec in mt.SQL_TABLE_SPECS:
            assert _pg_count(pg_schema_dsn, spec.name) == 0, spec.name

    def test_corrupt_boolean_detection_is_not_hardcoded_to_granted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        """users.is_local carries the same risk, and deriving the boolean set
        from the PostgreSQL catalogue is what makes both cases covered. The
        current SQLite DDL has a CHECK, so the fixture is built without it --
        which is exactly the shape of a database created before that CHECK."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE users")
            conn.execute(
                "CREATE TABLE users (user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
                "is_local INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0, "
                "created_at TEXT)"
            )
            conn.execute(
                "INSERT INTO users VALUES ('u-bad', 'Bad', 2, 0, '2026-01-01 00:00:00')"
            )

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        assert rc != 0
        assert _pg_count(pg_schema_dsn, "users") == 0

    def test_corrupt_timestamp_aborts_before_any_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """PostgreSQL's own complaint about unparseable timestamp text quotes
        the cell in its primary message, mid-run."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE token_id = 't-bare'",
                         (SECRET_HASH,))

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        out = capsys.readouterr().out
        assert rc != 0
        assert SECRET_HASH not in out
        assert _pg_count(pg_schema_dsn, "api_tokens") == 0

    def test_token_hash_is_absent_from_failure_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """PostgreSQL reports a unique violation with
        ``DETAIL: Key (token_hash)=(...)``, which survives parameter hiding."""
        from sqlalchemy import create_engine, text

        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE api_tokens SET token_hash = ? WHERE token_id = 't-bare'",
                         (SECRET_HASH,))

        # Occupy the hash under a different token_id, so ON CONFLICT (token_id)
        # cannot absorb it and the unique index on token_hash is what fails.
        engine = create_engine(pg_schema_dsn)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE users (user_id VARCHAR(64) PRIMARY KEY, "
                "display_name VARCHAR(256) NOT NULL, is_local BOOLEAN NOT NULL DEFAULT FALSE, "
                "disabled BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ)"
            ))
            conn.execute(text(
                "CREATE TABLE api_tokens (token_id VARCHAR(64) PRIMARY KEY, "
                "user_id VARCHAR(64) NOT NULL REFERENCES users (user_id), "
                "token_hash VARCHAR(64) NOT NULL UNIQUE, name VARCHAR(256), "
                "created_at TIMESTAMPTZ, last_used_at TIMESTAMPTZ, revoked_at TIMESTAMPTZ)"
            ))
            conn.execute(text(
                "INSERT INTO users (user_id, display_name) VALUES ('u-squatter', 'Squatter')"
            ))
            conn.execute(text(
                "INSERT INTO api_tokens (token_id, user_id, token_hash) "
                "VALUES ('t-squatter', 'u-squatter', :h)"
            ), {"h": SECRET_HASH})
        engine.dispose()

        # The squatter rows are target-only by construction; the guard would
        # stop the run before the unique violation this test exists to provoke.
        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn,
            "--allow-target-only-auth",
        )
        captured = capsys.readouterr()
        assert rc != 0
        for stream in (captured.out, captured.err):
            assert SECRET_HASH not in stream
            assert SECRET_HASH[:16] not in stream
        assert "migration failed" in captured.out

    def test_pre144_source_migrates_and_verifies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """The real-execution counterpart of the dry-run case: absent must stay
        out of the copy stage and out of --verify's comparison, not only out of
        the count print."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db, tables=tuple(s.name for s in mt.SQL_TABLE_SPECS if s.name not in AUTH_TABLES))
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO ontology_nodes (space, node_type, node_id) VALUES ('s', 'T', 'n1')"
            )

        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn, "--verify"
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: PASS" in out
        assert "MISMATCH" not in out
        assert _pg_count(pg_schema_dsn, "ontology_nodes") == 1

    def test_verify_marks_absent_tables_skip_not_mismatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """--verify assumed every source count was an integer. Mapping absent to
        0 instead of skipping it would still pass a run where the target is also
        empty, so the target is given a row first: only a real skip survives it.
        """
        from sqlalchemy import create_engine, text

        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db, tables=tuple(s.name for s in mt.SQL_TABLE_SPECS if s.name not in AUTH_TABLES))

        engine = create_engine(pg_schema_dsn)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE users (user_id VARCHAR(64) PRIMARY KEY, "
                "display_name VARCHAR(256) NOT NULL, is_local BOOLEAN NOT NULL DEFAULT FALSE, "
                "disabled BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ)"
            ))
            conn.execute(text(
                "INSERT INTO users (user_id, display_name) VALUES ('u-preexisting', 'Kept')"
            ))
        engine.dispose()

        # The source has no users table at all, so u-preexisting is by
        # definition a credential it cannot vouch for -- opted out here because
        # this test is about absent-table verification, not that guard.
        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn,
            "--allow-target-only-auth", "--verify",
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: PASS" in out
        assert "MISMATCH" not in out
        assert "[SKIP]" in out
        # An absent source table over a non-empty target is not a migration
        # failure, but it is not something to pass over in silence either.
        assert "target already has" in out
        assert _pg_count(pg_schema_dsn, "users") == 1

    def test_source_file_is_not_modified(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        """The forward script's documented contract is that it only ever reads
        the source, which is why it has no --backup-to flag."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        before = hashlib.sha256(Path(db).read_bytes()).hexdigest()

        assert _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn
        ) == 0
        assert hashlib.sha256(Path(db).read_bytes()).hexdigest() == before


# ---------------------------------------------------------------------------
# Reverse: real row preservation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Review findings on PR #203
# ---------------------------------------------------------------------------


class TestIndependentlyInitialisedTarget:
    """A target that already holds its own rows is the case where equal row
    counts stop meaning equal rows -- and for these tables an unnoticed
    substitution means the wrong credentials survive."""

    def test_forward_does_not_skip_a_same_sized_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        """One source user, one different target user: the count matched, so the
        copy was skipped entirely and --verify agreed."""
        from sqlalchemy import create_engine, text

        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO users (user_id, display_name, is_local, disabled, created_at) "
                "VALUES ('u-source', 'From Source', 0, 0, '2026-01-01 00:00:00')"
            )

        engine = create_engine(pg_schema_dsn)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE users (user_id VARCHAR(64) PRIMARY KEY, "
                "display_name VARCHAR(256) NOT NULL, is_local BOOLEAN NOT NULL DEFAULT FALSE, "
                "disabled BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ)"
            ))
            # is_local=0 deliberately: two local users would collide on
            # idx_users_single_local and fail this test for the wrong reason.
            conn.execute(text(
                "INSERT INTO users (user_id, display_name) VALUES ('u-target', 'Already Here')"
            ))
        engine.dispose()

        # --allow-target-only-auth because u-target is a credential the source
        # does not have; this test is about the skip, so that guard is opted out
        # of deliberately and its own behaviour is pinned separately below.
        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn,
            "--allow-target-only-auth", "--verify",
        )
        assert rc == 0
        assert _pg_rows(pg_schema_dsn, "users", ["user_id"]) == {("u-source",), ("u-target",)}

class TestTargetOnlyCredentials:
    """A credential the source does not have survives the migration untouched,
    and the key comparison cannot see it -- every source key did arrive. The
    run then reports success while `verify_token` keeps accepting a token the
    source never knew about."""

    @staticmethod
    def _seed_pg_users(dsn: str, rows: list[tuple[str, bool]]) -> None:
        from sqlalchemy import create_engine, text

        engine = create_engine(dsn)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE users (user_id VARCHAR(64) PRIMARY KEY, "
                "display_name VARCHAR(256) NOT NULL, is_local BOOLEAN NOT NULL DEFAULT FALSE, "
                "disabled BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ)"
            ))
            for user_id, is_local in rows:
                conn.execute(
                    text("INSERT INTO users (user_id, display_name, is_local) "
                         "VALUES (:u, :d, :l)"),
                    {"u": user_id, "d": user_id, "l": is_local},
                )
        engine.dispose()

    def test_forward_aborts_and_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        self._seed_pg_users(pg_schema_dsn, [("u-stranger", False)])

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        out = capsys.readouterr().out
        assert rc == 2, "same class as the #144 guard: refused before doing any work"
        assert "u-stranger" in out
        # Refused before anything ran, so the target still holds only its own
        # row and the tables the migration would have created do not exist.
        assert _pg_rows(pg_schema_dsn, "users", ["user_id"]) == {("u-stranger",)}
        from sqlalchemy import create_engine, inspect

        engine = create_engine(pg_schema_dsn)
        try:
            assert not inspect(engine).has_table("api_tokens")
        finally:
            engine.dispose()

    def test_forward_refuses_before_any_store_is_written(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """Target-only credentials stop SQL before its downstream migration."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        source_before = _sqlite_artifacts(db)
        self._seed_pg_users(pg_schema_dsn, [("u-stranger", False)])
        target_before = _pg_schema_snapshot(pg_schema_dsn)
        sql_calls: list[tuple[Any, ...]] = []

        def _poison_sql(
            db_path: str,
            engine: Any,
            pg_url: str,
            batch: int,
            limit: int | None,
            dry_run: bool,
            allow_target_only_auth: bool = False,
        ) -> dict[str, int | None]:
            sql_calls.append((db_path, engine, pg_url, batch, limit, dry_run, allow_target_only_auth))
            raise AssertionError("migrate_sql must not run")

        monkeypatch.setattr(fwd, "migrate_sql", _poison_sql)

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        out = capsys.readouterr().out
        assert rc == 2
        assert "u-stranger" in out
        assert sql_calls == []
        _assert_sqlite_artifacts_unchanged(
            db, source_before, _sqlite_artifacts(db), label="target-only SQL guard"
        )
        _assert_pg_schema_unchanged(
            target_before, _pg_schema_snapshot(pg_schema_dsn), label="target-only SQL guard"
        )

    def test_forward_flag_allows_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        self._seed_pg_users(pg_schema_dsn, [("u-stranger", False)])

        rc = _run_forward(
            monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn,
            "--allow-target-only-auth",
        )
        assert rc == 0
        assert ("u-stranger",) in _pg_rows(pg_schema_dsn, "users", ["user_id"])

    def test_forward_does_not_exempt_a_local_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_schema_dsn: str
    ) -> None:
        """The reverse direction exempts the local identity because the target
        is this installation's own database. A PostgreSQL target is not, and an
        `is_local` user planted there would authenticate as a local principal --
        the sharpest version of the very thing being refused."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        self._seed_pg_users(pg_schema_dsn, [("u-planted-local", True)])

        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        assert rc == 2

    def test_forward_guard_failure_stops_before_any_store(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """An auth probe error stops all downstream stores before any write."""
        db = str(tmp_path / "opencrab.db")
        _sqlite_source(db)
        _seed_auth_rows(db)
        source_before = _sqlite_artifacts(db)
        self._seed_pg_users(pg_schema_dsn, [("u-stranger", False)])
        target_before = _pg_schema_snapshot(pg_schema_dsn)
        auth_calls: list[tuple[Any, ...]] = []
        sql_calls: list[tuple[Any, ...]] = []

        def _poison_auth(engine: Any, sql_db_path: str) -> None:
            auth_calls.append((engine, sql_db_path))
            raise RuntimeError("catalogue unreadable")

        def _poison_sql(
            db_path: str,
            engine: Any,
            pg_url: str,
            batch: int,
            limit: int | None,
            dry_run: bool,
            allow_target_only_auth: bool = False,
        ) -> dict[str, int | None]:
            sql_calls.append((db_path, engine, pg_url, batch, limit, dry_run, allow_target_only_auth))
            raise AssertionError("migrate_sql must not run")

        monkeypatch.setattr(fwd, "check_target_only_auth", _poison_auth)
        monkeypatch.setattr(fwd, "migrate_sql", _poison_sql)
        rc = _run_forward(monkeypatch, "--sql-db", db, "--only", "sql", "--pg-url", pg_schema_dsn)
        out = capsys.readouterr().out
        assert rc == 1
        assert "credential guard could not run" in out
        assert len(auth_calls) == 1
        assert sql_calls == []
        _assert_sqlite_artifacts_unchanged(
            db, source_before, _sqlite_artifacts(db), label="probe-error SQL guard"
        )
        _assert_pg_schema_unchanged(
            target_before, _pg_schema_snapshot(pg_schema_dsn), label="probe-error SQL guard"
        )

    @pytest.mark.parametrize("guard_case", ("target-only", "probe-error"))
    def test_forward_doc_and_sql_guard_stops_before_any_store(
        self,
        guard_case: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pg_schema_dsn: str,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """Both selected stores remain untouched when the shared guard stops."""
        sql_db = str(tmp_path / "opencrab.db")
        _sqlite_source(sql_db)
        _seed_auth_rows(sql_db)
        doc_db = str(tmp_path / "doc_store.db")
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        docs = LocalSQLDocStore(doc_db)
        assert docs.available
        docs.upsert_node_doc("subject", "Person", "doc-1", {"name": "source"})
        docs.upsert_source("src-1", "source text", {"node_id": "doc-1"})
        docs.log_event("issue80-fixture", "doc-1", {"source": "fixture"})
        docs.close()
        sql_before = _sqlite_artifacts(sql_db)
        doc_before = _sqlite_artifacts(doc_db)
        self._seed_pg_users(pg_schema_dsn, [("u-stranger", False)])
        target_before = _pg_schema_snapshot(pg_schema_dsn)
        doc_calls: list[tuple[Any, ...]] = []
        sql_calls: list[tuple[Any, ...]] = []

        def _poison_doc(
            db_path: str,
            engine: Any,
            schema: str,
            batch: int,
            limit: int | None,
            dry_run: bool,
        ) -> dict[str, int]:
            doc_calls.append((db_path, engine, schema, batch, limit, dry_run))
            raise AssertionError("migrate_doc must not run")

        def _poison_sql(
            db_path: str,
            engine: Any,
            pg_url: str,
            batch: int,
            limit: int | None,
            dry_run: bool,
            allow_target_only_auth: bool = False,
        ) -> dict[str, int | None]:
            sql_calls.append((db_path, engine, pg_url, batch, limit, dry_run, allow_target_only_auth))
            raise AssertionError("migrate_sql must not run")

        monkeypatch.setattr(fwd, "migrate_doc", _poison_doc)
        monkeypatch.setattr(fwd, "migrate_sql", _poison_sql)
        auth_calls: list[tuple[Any, ...]] = []
        if guard_case == "probe-error":
            def _poison_auth(engine: Any, sql_db_path: str) -> None:
                auth_calls.append((engine, sql_db_path))
                raise RuntimeError("catalogue unreadable")

            monkeypatch.setattr(fwd, "check_target_only_auth", _poison_auth)

        schema = pg_schema_dsn.rsplit("%3D", 1)[1]
        rc = _run_forward(
            monkeypatch,
            "--doc-db", doc_db,
            "--sql-db", sql_db,
            "--only", "doc,sql",
            "--pg-url", pg_schema_dsn,
            "--pg-schema", schema,
        )
        out = capsys.readouterr().out
        expected_rc = 2 if guard_case == "target-only" else 1
        assert rc == expected_rc
        if guard_case == "target-only":
            assert "u-stranger" in out
        else:
            assert "credential guard could not run" in out
            assert len(auth_calls) == 1
        assert doc_calls == []
        assert sql_calls == []
        _assert_sqlite_artifacts_unchanged(
            sql_db, sql_before, _sqlite_artifacts(sql_db), label=f"{guard_case} SQL source"
        )
        _assert_sqlite_artifacts_unchanged(
            doc_db, doc_before, _sqlite_artifacts(doc_db), label=f"{guard_case} doc source"
        )
        _assert_pg_schema_unchanged(
            target_before, _pg_schema_snapshot(pg_schema_dsn), label=f"{guard_case} target"
        )
