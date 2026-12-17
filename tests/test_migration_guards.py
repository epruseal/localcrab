"""
#144/#151 fail-closed guard tests for scripts/migrate_sqlite_to_pg.py (forward,
SQLite -> PostgreSQL) and scripts/migrate_to_local.py (reverse, PostgreSQL ->
SQLite).

Background: a previous implementer added users/api_tokens/packs to the
forward script's copy logic, but that broke migrate_sql for any pre-#144
database (OperationalError: no such table: users, raised while computing
counts BEFORE the dry-run branch -- so none of the five pre-existing tables
migrated either). That copy logic was reverted to origin/main byte-for-byte.
The real risk it was trying to fix is real too: a migration that completes
without copying users/api_tokens/packs silently drops every user and every
issued token while still reporting success, and --verify would not catch it
(it only re-checks tables already in migrate_sql's own count map). A
fail-closed guard was added instead: detect SQLStore-owned tables the
migration does not cover before any work happens and require an explicit
--allow-unmigrated opt-in.

#151 replaced the original guard's implementation. The hard-coded
``_AUTH_TABLES`` tuple (duplicated in both scripts) and the helpers that read
it (``fwd._auth_tables_present``, ``rev._filter_auth_tables``) are gone.
The guard is now a single derived function shared by both scripts,
``_migration_tables.unmigrated_tables(source_tables)`` = (tables SQLStore
actually creates) ∩ (tables present in the source) − (tables the migration
copies). #151 also migrates users/api_tokens/packs, so for the *current*
schema that set is always empty -- the guard exists for the next table
SQLStore grows that neither script learns about. The tests in
TestUnmigratedTablesGuard exercise that derived function directly by
injecting both sides of the set arithmetic (via monkeypatching
``sqlstore_owned_tables`` and passing a source table list), which is why
they no longer need a live SQLite fixture file for the decision logic
itself; they replace the old TestForwardTableEnumeration/
TestReverseAuthTableFilter classes, which tested the two hard-coded
duplicates of the same idea separately.

No live PostgreSQL is available in this environment. Tests that would need
one either stay inside code paths that don't require a live connection
(dry-run; --sql-db counting, which runs identically regardless of dry-run),
or hit a fast local connection-refused (127.0.0.1 unassigned port) to prove
the run gets past the counts stage without live PostgreSQL.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import _migration_tables as mt  # noqa: E402
import migrate_sqlite_to_pg as fwd  # noqa: E402


@pytest.mark.parametrize("opener", [fwd._sqlite_conn, fwd._vec_sqlite_conn])
def test_forward_reader_refuses_unmanaged_single_database(tmp_path, opener):
    path = tmp_path / "unified.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE pack_delete_operations (operation_id TEXT PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="shared"):
        opener(str(path))


def test_reverse_writer_refuses_unmanaged_single_database(tmp_path):
    import logging

    import migrate_to_local as rev

    path = tmp_path / "unified.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE pack_delete_operations (operation_id TEXT PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="shared"):
        rev.migrate_sql("postgresql://invalid/db", str(path), logging.getLogger(__name__))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("pack_delete_operations",)]


# ---------------------------------------------------------------------------
# Fixtures: throwaway SQLite files under tmp_path only -- never touches any
# real data dir.
# ---------------------------------------------------------------------------

# Exact origin/main SQLite DDL (opencrab/stores/sql_store.py::_TABLES_SQL_SQLITE)
# for the five pre-#144 tables.
_PRE144_DDL = """
CREATE TABLE IF NOT EXISTS ontology_nodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    space       TEXT NOT NULL,
    node_type   TEXT NOT NULL,
    node_id     TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (space, node_id)
);
CREATE TABLE IF NOT EXISTS ontology_edges (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_space  TEXT NOT NULL,
    from_id     TEXT NOT NULL,
    relation    TEXT NOT NULL,
    to_space    TEXT NOT NULL,
    to_id       TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (from_space, from_id, relation, to_space, to_id)
);
CREATE TABLE IF NOT EXISTS impact_records (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id     TEXT NOT NULL,
    change_type TEXT NOT NULL,
    impact_json TEXT NOT NULL,
    analyzed_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS lever_simulations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    lever_id     TEXT NOT NULL,
    direction    TEXT NOT NULL,
    magnitude    REAL NOT NULL,
    results      TEXT NOT NULL,
    simulated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS rebac_policies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id   TEXT NOT NULL,
    permission   TEXT NOT NULL,
    resource_id  TEXT NOT NULL,
    granted      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT DEFAULT (datetime('now')),
    UNIQUE (subject_id, permission, resource_id)
);
"""

# HEAD's opencrab/stores/sql_store.py SQLite DDL for the three #144 auth
# tables, appended on top of _PRE144_DDL to build a post-#144 fixture.
_AUTH_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    is_local     INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1)),
    disabled     INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    created_at   TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS api_tokens (
    token_id     TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users (user_id),
    token_hash   TEXT NOT NULL UNIQUE,
    name         TEXT,
    created_at   TEXT DEFAULT (datetime('now')),
    last_used_at TEXT,
    revoked_at   TEXT
);
CREATE TABLE IF NOT EXISTS packs (
    pack_id      TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL REFERENCES users (user_id),
    visibility   TEXT NOT NULL DEFAULT 'private',
    title        TEXT,
    description  TEXT,
    forked_from  TEXT,
    created_at   TEXT DEFAULT (datetime('now')),
    updated_at   TEXT DEFAULT (datetime('now'))
);
"""


def _make_db(path: Path, ddl: str) -> str:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(ddl)
        conn.commit()
    finally:
        conn.close()
    return str(path)


@pytest.fixture
def pre144_db(tmp_path: Path) -> str:
    """Five pre-#144 tables only -- the schema that broke under the reverted
    (buggy) copy logic."""
    return _make_db(tmp_path / "pre144.db", _PRE144_DDL)


@pytest.fixture
def post144_db(tmp_path: Path) -> str:
    """Five base tables plus users/api_tokens/packs. Before #151 this schema
    tripped the fail-closed guard; #151 migrates all eight, so this is now
    the schema that must migrate cleanly with no flag required (see
    TestForwardMainGuard's post144_db_* tests below)."""
    return _make_db(tmp_path / "post144.db", _PRE144_DDL + _AUTH_TABLES_DDL)


# ---------------------------------------------------------------------------
# Forward script (migrate_sqlite_to_pg.py) -- pure table-name enumeration
# helper. Unrelated to the auth-table guard; kept unchanged from before #151.
# ---------------------------------------------------------------------------


class TestSqliteTableNames:
    def test_sqlite_sequence_is_excluded(self, tmp_path: Path) -> None:
        """AUTOINCREMENT columns make SQLite create an internal sqlite_sequence
        table; it must never show up in table enumeration."""
        db = tmp_path / "seq.db"
        _make_db(db, _PRE144_DDL)  # ontology_nodes uses AUTOINCREMENT
        conn = sqlite3.connect(str(db))
        try:
            has_seq = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
            ).fetchone()
        finally:
            conn.close()
        assert has_seq is not None, "test fixture didn't actually create sqlite_sequence"
        names = fwd._sqlite_table_names(str(db))
        assert "sqlite_sequence" not in names
        assert not any(n.startswith("sqlite_") for n in names)


# ---------------------------------------------------------------------------
# #151: the derived fail-closed guard, tested as a pure function. Replaces
# TestForwardTableEnumeration (which tested fwd._auth_tables_present) and
# TestReverseAuthTableFilter (which tested rev._filter_auth_tables) -- both
# hard-coded duplicates of the same set arithmetic that unmigrated_tables now
# does once, for both scripts.
# ---------------------------------------------------------------------------


class TestUnmigratedTablesGuard:
    """``mt.unmigrated_tables(source_tables)`` = owned ∩ source − migrated.

    ``sqlstore_owned_tables()`` is monkeypatched to inject the "owned" side
    without spinning up a real in-memory SQLStore, and ``MIGRATED_TABLES`` is
    monkeypatched where a test needs to simulate a table SQLStore owns that
    the migration does not (yet) cover -- for the *current* schema that set
    is always empty, so exercising the guard's actual firing behaviour
    requires overriding it, same as test_guard_fires_for_unknown_sqlstore_table
    below does end-to-end.
    """

    def test_empty_when_source_has_no_owned_tables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pre-#144-shaped source: nothing SQLStore owns is missing from
        coverage -- the direct replacement for the old
        test_pre144_db_has_no_auth_tables."""
        monkeypatch.setattr(mt, "sqlstore_owned_tables", lambda: frozenset({"ontology_nodes"}))
        assert mt.unmigrated_tables(["ontology_nodes"]) == []

    def test_owned_table_present_but_not_migrated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replaces test_some_auth_tables_present: a table SQLStore owns and
        that is present in the source, but that no spec covers, is reported."""
        monkeypatch.setattr(
            mt, "sqlstore_owned_tables", lambda: frozenset({"ontology_nodes", "users"})
        )
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset({"ontology_nodes"}))
        assert mt.unmigrated_tables(["ontology_nodes", "users"]) == ["users"]

    def test_multiple_unmigrated_tables_sorted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replaces test_all_auth_tables_present_sorted: the result is
        alphabetically sorted, not source or owned-set order."""
        monkeypatch.setattr(
            mt, "sqlstore_owned_tables", lambda: frozenset({"users", "api_tokens", "packs"})
        )
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset())
        assert mt.unmigrated_tables(["packs", "users", "api_tokens", "rebac_policies"]) == [
            "api_tokens",
            "packs",
            "users",
        ]

    def test_owned_table_absent_from_source_not_flagged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A table SQLStore owns that simply doesn't exist in *this* source
        (never created, e.g. a fresh install) must not be reported -- only
        tables actually present and left uncovered trip the guard."""
        monkeypatch.setattr(
            mt, "sqlstore_owned_tables", lambda: frozenset({"ontology_nodes", "users"})
        )
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset({"ontology_nodes"}))
        assert mt.unmigrated_tables(["ontology_nodes"]) == []

    def test_non_sqlstore_table_in_source_not_flagged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """opencrab.db is not SQLStore-exclusive (node_aliases,
        approval_queue, workflow_runs, action_log all share the file); a
        table like that being present in the source must not false-positive
        just because it's an unrecognised name."""
        monkeypatch.setattr(mt, "sqlstore_owned_tables", lambda: frozenset({"users"}))
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset())
        assert mt.unmigrated_tables(["users", "node_aliases"]) == ["users"]

    def test_accepts_a_set_not_just_a_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replaces test_accepts_a_set_not_just_a_list: both call sites pass
        different container types (a list of dict keys vs. a set built from
        information_schema rows) -- the signature must accept either."""
        monkeypatch.setattr(mt, "sqlstore_owned_tables", lambda: frozenset({"users"}))
        monkeypatch.setattr(mt, "MIGRATED_TABLES", frozenset())
        assert mt.unmigrated_tables({"users"}) == ["users"]


# ---------------------------------------------------------------------------
# Forward script -- end to end via main() (no live PostgreSQL needed: either
# the guard fires before any engine is created, or -- for the missing-file
# and post144 cases below -- migrate_sql never touches the engine at all).
# ---------------------------------------------------------------------------


class TestForwardMainGuard:
    def test_pre144_dry_run_no_crash_five_tables_counted(
        self, pre144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """This is the exact bug that was reported: counts = {t: _count(src, t)
        for t in tables} used to include users/api_tokens/packs and raised
        OperationalError: no such table: users on a pre-#144 db, before any
        table (including the five real ones) got counted. Reverted copy logic
        must count all five and reach the dry-run PASS with no auth tables to
        report. Unchanged by #151: this is the regression pin for "a database
        predating these tables migrates cleanly"."""
        monkeypatch.setattr(
            sys, "argv", ["migrate_sqlite_to_pg.py", "--sql-db", pre144_db, "--only", "sql", "--dry-run"]
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "no such table" not in out.lower()
        for t in ("ontology_nodes", "ontology_edges", "impact_records", "lever_simulations", "rebac_policies"):
            assert t in out
        assert "RESULT: PASS (dry-run, no writes)" in out
        assert "excluded" not in out

    def test_pre144_non_dry_run_reaches_past_counts_stage(
        self, pre144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """Same source, through the non-dry-run branch. No live PostgreSQL is
        available, so --pg-url points at an unassigned local port for a fast,
        hermetic connection-refused.

        #151 moved the target-only credential guard ahead of every store, so
        an unreachable target now fails there rather than inside migrate_sql --
        earlier than before, and deliberately so, since a guard that cannot run
        must not let the stores be written. What this pins either way is that a
        source predating users/api_tokens/packs never dies on "no such table"."""
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "migrate_sqlite_to_pg.py",
                "--sql-db",
                pre144_db,
                "--only",
                "sql",
                "--pg-url",
                "postgresql://baduser@127.0.0.1:1/nodb",
            ],
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 1  # the PG connection, not a missing source table
        assert "no such table" not in out.lower()
        assert "guard could not run" in out

    def test_missing_sql_db_file_is_not_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """A source file that does not exist is not an error. Replaces the old
        unit test against the now-removed fwd._auth_tables_present helper
        (which returned [] for a missing path); the equivalent behaviour is
        now that main() itself exits 0 -- migrate_sql short-circuits before
        touching SQLStore or PostgreSQL when os.path.exists(db_path) is
        False, so this needs no --dry-run and no live PostgreSQL."""
        missing = str(tmp_path / "does_not_exist.db")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "migrate_sqlite_to_pg.py",
                "--sql-db",
                missing,
                "--only",
                "sql",
                "--pg-url",
                "postgresql://baduser@127.0.0.1:1/nodb",
            ],
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "source not found, skipping" in out

    def test_post144_db_migrates_without_flag(
        self, post144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """INVERTED from pre-#151 (was test_post144_db_aborts_without_flag,
        rc==2, "excluded" in output): #151 actually migrates
        users/api_tokens/packs, so a source containing them now needs no
        --allow-unmigrated at all and exits 0 with the three tables appearing
        in the counts."""
        monkeypatch.setattr(
            sys, "argv", ["migrate_sqlite_to_pg.py", "--sql-db", post144_db, "--only", "sql", "--dry-run"]
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        for t in ("users", "api_tokens", "packs"):
            assert t in out
        assert "excluded" not in out

    def test_post144_db_migrates_in_dry_run_too(
        self, post144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """INVERTED from pre-#151 (was test_post144_db_aborts_in_dry_run_too,
        which asserted "RESULT: PASS" was NOT printed). The guard used to fire
        in --dry-run precisely because a dry run reporting success while
        omitting credentials is the same trap as a real run doing it; now
        that #151 covers the tables for real, --dry-run must reach
        RESULT: PASS the same as a source with no auth tables at all."""
        monkeypatch.setattr(
            sys, "argv", ["migrate_sqlite_to_pg.py", "--sql-db", post144_db, "--only", "sql", "--dry-run"]
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: PASS" in out

    def test_post144_db_allow_unmigrated_flag_is_now_a_noop(
        self, post144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """INVERTED from pre-#151 (was test_post144_db_proceeds_with_allow_unmigrated,
        which required the flag to reach rc==0 and asserted "excluded" was
        printed). The flag/plumbing is preserved (#151 design section 1-2),
        but for the current schema there is nothing left for it to exclude:
        passing it changes nothing about the outcome."""
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "migrate_sqlite_to_pg.py",
                "--sql-db",
                post144_db,
                "--only",
                "sql",
                "--dry-run",
                "--allow-unmigrated",
            ],
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: PASS" in out
        for t in ("users", "api_tokens", "packs"):
            assert t in out
        assert "excluded" not in out.lower()

    def test_guard_fires_for_unknown_sqlstore_table(
        self, post144_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """Proves the guard mechanism is still alive for its actual purpose.
        Since the current schema alone can never trip it (all eight tables
        SQLStore owns are migrated), this monkeypatches a hypothetical ninth
        table into sqlstore_owned_tables, creates that table in the source
        fixture, and checks the guard both blocks without --allow-unmigrated
        and proceeds with it -- exactly the #144 behaviour this guard exists
        to preserve for the next table SQLStore grows. Without a test like
        this the derived guard would be untested dead code."""
        conn = sqlite3.connect(post144_db)
        try:
            conn.execute("CREATE TABLE mystery_table (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        real_owned = mt.sqlstore_owned_tables
        monkeypatch.setattr(mt, "sqlstore_owned_tables", lambda: real_owned() | {"mystery_table"})

        monkeypatch.setattr(
            sys,
            "argv",
            ["migrate_sqlite_to_pg.py", "--sql-db", post144_db, "--only", "sql", "--dry-run"],
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 2
        assert "mystery_table" in out

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "migrate_sqlite_to_pg.py",
                "--sql-db",
                post144_db,
                "--only",
                "sql",
                "--dry-run",
                "--allow-unmigrated",
            ],
        )
        rc = fwd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "mystery_table" in out
        assert "excluded" in out.lower()


# ---------------------------------------------------------------------------
# #516 G4: the SQLite source is read in one snapshot, and the helper state is
# decided by the shared strict integrity boundary.
# ---------------------------------------------------------------------------


def _doc_source_db(
    path: Path, *, helper_state: object | None, with_helper_table: bool, null_row: bool = False
) -> str:
    """A WAL source database with one source row and, if asked, its helper row."""
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        conn.executescript(
            "CREATE TABLE doc_nodes (space TEXT, node_id TEXT, node_type TEXT, properties TEXT, updated_at TEXT);"
            "CREATE TABLE doc_sources (source_id TEXT PRIMARY KEY, text TEXT, metadata TEXT, ingested_at TEXT);"
            "CREATE TABLE audit_log (event_id TEXT, event_type TEXT, subject_id TEXT, details TEXT, timestamp TEXT);"
        )
        conn.execute(
            "INSERT INTO doc_sources VALUES ('source', 'old body', '{\"pack_id\": \"pack\"}', '2026-01-01T00:00:00+00:00')"
        )
        if with_helper_table:
            conn.execute("CREATE TABLE doc_source_integrity (source_id TEXT PRIMARY KEY, source_integrity TEXT)")
            if helper_state is not None:
                conn.execute("INSERT INTO doc_source_integrity VALUES ('source', ?)", (helper_state,))
            elif null_row:
                conn.execute("INSERT INTO doc_source_integrity VALUES ('source', NULL)")
        conn.commit()
    finally:
        conn.close()
    return str(path)


class _RecordingResult:
    def fetchall(self):
        # 이 대역의 이관 대상에는 판본 표가 없다.
        return []

    def fetchone(self):
        return (0,)


class _RecordingConn:
    def __init__(self, log: list[tuple[str, object]]) -> None:
        self._log = log

    def execute(self, statement, params=None):
        self._log.append((str(statement), params))
        return _RecordingResult()


class _RecordingEngine:
    """The PostgreSQL target is replaced by a recorder; the source is a real SQLite file."""

    from sqlalchemy.dialects.postgresql import dialect as _dialect

    dialect = _dialect()

    def connect(self):
        return self.begin()

    def __init__(self) -> None:
        self.log: list[tuple[str, object]] = []

    def begin(self):
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            yield _RecordingConn(self.log)

        return _ctx()


class _FakePgDocStore:
    available = True

    def __init__(self, engine, schema="public") -> None:  # noqa: ARG002
        pass

    def close(self) -> None:
        pass


@pytest.mark.parametrize("case", ["table-presence", "helper-row"])
def test_wal_source_helper_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The real migrate_doc opens one read snapshot with BEGIN and its first read.
    A second connection in another thread changes the source and the helper table
    and commits after the presence check and before the source read. The copy must
    show the state of the first read.

    The order is taken from the statement trace of the migration connection and
    from the writer thread, not from sleeps."""
    import threading

    from opencrab.stores._source_integrity import complete_integrity, strict_utf8_digest

    old_state = json.dumps(complete_integrity(strict_utf8_digest("old body")))
    with_table = case == "helper-row"
    db = _doc_source_db(
        tmp_path / "wal.db", helper_state=old_state if with_table else None, with_helper_table=with_table
    )

    monkeypatch.setattr("opencrab.stores.pg_doc_store.PgDocStore", _FakePgDocStore)
    order: list[str] = []
    lock = threading.Lock()
    start_writer = threading.Event()
    writer_done = threading.Event()
    errors: list[BaseException] = []
    connections: list[int] = []

    def mark(label: str) -> None:
        with lock:
            order.append(label)

    def writer() -> None:
        try:
            assert start_writer.wait(5)
            conn = sqlite3.connect(db, timeout=5)
            connections.append(id(conn))
            try:
                if not with_table:
                    conn.execute("CREATE TABLE doc_source_integrity (source_id TEXT PRIMARY KEY, source_integrity TEXT)")
                conn.execute("DELETE FROM doc_source_integrity")
                conn.execute(
                    "INSERT INTO doc_source_integrity VALUES ('source', ?)",
                    (json.dumps({"version": 1, "state": "unknown"}),),
                )
                conn.execute("UPDATE doc_sources SET text='new body' WHERE source_id='source'")
                conn.commit()
                mark("B:commit")
            finally:
                conn.close()
        except BaseException as exc:  # pragma: no cover - reported by the assertion below
            errors.append(exc)
        finally:
            writer_done.set()

    real_conn_factory = fwd._sqlite_conn
    source_connection_ids: list[int] = []

    def traced_conn(path: str):
        conn = real_conn_factory(path)
        if path != db:
            return conn
        source_connection_ids.append(id(conn))
        state = {"read_seen": False}

        def trace(sql: str) -> None:
            text = " ".join(sql.split())
            if text == "BEGIN":
                mark("A:begin")
            elif "FROM sqlite_master" in text and "doc_source_integrity" in text:
                mark("A:presence")
            elif "FROM doc_sources" in text and "doc_nodes" not in text and "count(*)" not in text:
                if not state["read_seen"]:
                    state["read_seen"] = True
                    # The statement has not read a row yet. Let the other
                    # connection commit, then let this read run.
                    start_writer.set()
                    assert writer_done.wait(5)
                    mark("A:source-read")

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(fwd, "_sqlite_conn", traced_conn)
    thread = threading.Thread(target=writer)
    thread.start()
    engine = _RecordingEngine()
    try:
        fwd.migrate_doc(db, engine, "public", batch=10, limit=None, dry_run=False)
    finally:
        start_writer.set()
        thread.join(5)
    assert not thread.is_alive() and errors == []

    assert order == ["A:begin", "A:presence", "B:commit", "A:source-read"], order
    assert connections and connections[0] not in source_connection_ids, "the writer must use its own connection"

    source_inserts = [
        params for statement, params in engine.log
        if "INTO \"public\".doc_sources (" in statement and params
    ]
    assert len(source_inserts) == 1 and len(source_inserts[0]) == 1
    assert source_inserts[0][0]["text"] == "old body", "the copy must come from the first read"
    helper_inserts = [
        params for statement, params in engine.log
        if "INTO \"public\".doc_source_integrity" in statement and "INSERT" in statement and params
    ]
    if with_table:
        assert len(helper_inserts) == 1
        assert json.loads(helper_inserts[0][0]["source_integrity"]) == json.loads(old_state)
    else:
        assert helper_inserts == [], "a helper table that appeared later must not be read"


def _canonical_helper_cases():
    from opencrab.stores._source_integrity import complete_integrity, strict_utf8_digest

    digest = strict_utf8_digest("body")
    complete = complete_integrity(digest)
    unknown = {"version": 1, "state": "unknown"}
    return {
        "duplicate-key": (
            '{"version": 1, "state": "unknown", "state": "complete", "text_digest": "' + digest + '"}',
            unknown,
        ),
        "float-version": (
            '{"version": 1.0, "state": "complete", "text_digest": "' + digest + '"}',
            unknown,
        ),
        "wrong-keyset": ('{"version": 1, "state": "complete"}', unknown),
        "wrong-digest": (
            json.dumps({"version": 1, "state": "complete", "text_digest": "0" * 64}),
            unknown,
        ),
        "json-null": ("null", unknown),
        "not-json": ("not json at all", unknown),
        "unknown": (json.dumps(unknown), unknown),
        "valid-complete": (json.dumps(complete), complete),
    }


@pytest.mark.parametrize("case", list(_canonical_helper_cases()))
def test_migration_helper_state_is_decided_by_the_strict_decoder(case: str) -> None:
    """The helper JSON that migrate_doc writes is the canonical state of the shared
    decoder. A malformed or ambiguous state becomes unknown, never complete."""
    raw, expected = _canonical_helper_cases()[case]

    written = fwd._migration_helper_state("body", raw)

    assert json.loads(written) == expected


@pytest.mark.parametrize(
    "case", ["sql-null", "table-present-row-absent", "table-absent", "valid-complete"]
)
def test_migrate_doc_helper_row_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The real migrate_doc separates a SQL NULL helper value, a present helper table
    without this source's row, an absent helper table and a valid complete row.
    The recording engine keeps each target statement and its parameters."""
    from opencrab.stores._source_integrity import complete_integrity, strict_utf8_digest

    complete_state = json.dumps(complete_integrity(strict_utf8_digest("old body")))
    options = {
        "sql-null": dict(helper_state=None, with_helper_table=True, null_row=True),
        "table-present-row-absent": dict(helper_state=None, with_helper_table=True),
        "table-absent": dict(helper_state=None, with_helper_table=False),
        "valid-complete": dict(helper_state=complete_state, with_helper_table=True),
    }[case]
    db = _doc_source_db(tmp_path / "matrix.db", **options)
    monkeypatch.setattr("opencrab.stores.pg_doc_store.PgDocStore", _FakePgDocStore)
    engine = _RecordingEngine()

    fwd.migrate_doc(db, engine, "public", batch=10, limit=None, dry_run=False)

    deletes = [
        params for statement, params in engine.log
        if 'DELETE FROM "public".doc_source_integrity' in statement
    ]
    inserts = [
        params for statement, params in engine.log
        if 'INTO "public".doc_source_integrity' in statement and "INSERT" in statement and params
    ]
    assert deletes == [[{"source_id": "source"}]], "the target helper row is removed for every copied source"
    if case == "valid-complete":
        assert len(inserts) == 1 and len(inserts[0]) == 1
        assert json.loads(inserts[0][0]["source_integrity"]) == json.loads(complete_state)
    elif case == "sql-null":
        assert len(inserts) == 1 and len(inserts[0]) == 1
        assert json.loads(inserts[0][0]["source_integrity"]) == {"version": 1, "state": "unknown"}
    else:
        assert inserts == [], "a source without a helper row writes no helper row"


@pytest.mark.skipif(
    not os.environ.get("OPENCRAB_PG_TEST_URL"),
    reason="OPENCRAB_PG_TEST_URL not set - needs a real PostgreSQL target (implemented-unrun)",
)
@pytest.mark.parametrize("case", [*_canonical_helper_cases(), "absence", "null-helper", "row-absent"])
def test_malformed_helper_jsonb_retry(tmp_path: Path, case: str) -> None:
    """A real PostgreSQL target that already holds a complete state is corrected by
    migrate_doc, and a second run gives the same canonical state."""
    import uuid

    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_doc_store import PgDocStore

    if case == "absence":
        raw, expected, table, null_row = None, None, False, False
    elif case == "null-helper":
        raw, expected, table, null_row = None, {"version": 1, "state": "unknown"}, True, True
    elif case == "row-absent":
        raw, expected, table, null_row = None, None, True, False
    else:
        raw, expected = _canonical_helper_cases()[case]
        table, null_row = True, False
    schema = f"t{uuid.uuid4().hex[:12]}_mig"
    db = _doc_source_db(tmp_path / "source.db", helper_state=raw, with_helper_table=table, null_row=null_row)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE doc_sources SET text='body' WHERE source_id='source'")
    engine = create_engine(os.environ["OPENCRAB_PG_TEST_URL"])
    try:
        target = PgDocStore(engine, schema=schema)
        target.upsert_source("source", "body", {"pack_id": "pack"})
        assert target.read_source_state_exact("source").complete is True

        def helper_row():
            """Return (row exists, decoded value): a missing row, a SQL NULL and a JSON null differ."""
            with engine.connect() as conn:
                row = conn.execute(
                    text(f'SELECT source_integrity FROM "{schema}".doc_source_integrity WHERE source_id=\'source\'')
                ).fetchone()
            if row is None:
                return False, None
            value = row[0]
            return True, (json.loads(value) if isinstance(value, str) else value)

        for _attempt in range(2):
            fwd.migrate_doc(db, engine, schema, batch=10, limit=None, dry_run=False)
            if case in ("absence", "row-absent"):
                assert helper_row() == (False, None), "the target helper row must be gone"
            elif case == "null-helper":
                assert helper_row() == (True, {"version": 1, "state": "unknown"})
            else:
                assert helper_row() == (True, expected)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
