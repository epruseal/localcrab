"""
SQLAlchemy relational store adapter (PostgreSQL / SQLite).

Manages structured ontology metadata: impact records, ReBAC policy
assignments, lever simulations, and configuration tables.
Falls back to SQLite for development if Postgres is unavailable.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import Any

from opencrab.observability.url_text import redacted_url
from opencrab.stores._pg_data_dir import pack_write

logger = logging.getLogger(__name__)


def enable_sqlite_fk(engine: Any) -> None:
    """Make *engine* turn on ``PRAGMA foreign_keys=ON`` for every new SQLite
    DBAPI connection it opens (#181).

    SQLite defaults foreign-key enforcement to OFF per connection -- it is
    not a database-level setting, so declaring ``REFERENCES`` in DDL (see
    ``_TABLES_SQL_SQLITE`` below: ``api_tokens.user_id``, ``packs.owner_id``)
    does nothing on its own unless something sets this pragma on every
    connection the pool hands out. ``SQLStore._connect()`` calls this on its
    own engine.
    """
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fk(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.execute("PRAGMA foreign_keys=ON")


def write_lock_for_store(
    sql_store: Any, *, own_file: bool = False
) -> contextlib.AbstractContextManager[None]:
    """``write_lock()`` scoped to *sql_store*'s on-disk SQLite file (issue #141).

    ``SQLStore._connect()`` and ``opencrab.execution._sql.ensure_tables()``
    both run schema-bootstrap DDL against a SQLAlchemy engine — before this
    fix, neither held ``write.lock``, so a migration script or a second
    process racing the same ``opencrab.db`` file could hit CREATE TABLE
    mid-flight. Both call through this one helper so they get the same
    protection from a single choke point.

    A no-op (``contextlib.nullcontext()``) for a PostgreSQL backend (a
    separate live service with its own concurrency control, out of
    write.lock's local-file scope) or an in-memory SQLite database (no file
    another process could race). Uses ``sqlalchemy.engine.url.make_url``
    rather than manual string-slicing so it also handles
    ``sqlite+pysqlite://``, a query string, or a relative path correctly —
    not just the exact ``sqlite:///<dir>/opencrab.db`` shape
    ``Settings.sqlite_url`` happens to produce today.

    ``own_file=True`` locks a name derived from *sql_store*'s own db
    filename (e.g. ``billing.db.lock``) instead of the shared
    ``write.lock`` (issue #141, codex PR review on #323). ``billing.db``
    sits in the same ``local_data_dir`` as ``opencrab.db`` (see
    ``make_billing_sql_store``), so a directory-scoped ``write.lock`` would
    make ``BillingHooks``' schema bootstrap wait behind ordinary ontology
    writes — precisely the whole-file-lock contention issue #105 split
    ``billing.db`` out to avoid. A file-named lock still serialises two
    processes racing the same billing.db CREATE TABLE, without coupling to
    write.lock's holders.

    Requires a genuine ``str`` for ``sql_store._url`` and for the parsed
    database path (issue #329). A test double that only fakes
    ``_is_sqlite`` (e.g. a bare ``unittest.mock.MagicMock``) auto-vivifies
    every other attribute it is asked for, including ``_url``. Python's
    ``os.fspath()`` gives ``MagicMock`` a default ``__fspath__`` that
    stringifies into a path-shaped string such as
    ``MagicMock/billing._url.database/<id>``, so without this guard
    ``os.path.abspath()`` below turns that into a real absolute path and
    ``write_lock()``/``file_lock()`` create a stray directory (and a lock
    file inside it) under the current working directory. A real
    ``SQLStore`` always stores a plain ``str`` in ``_url`` and
    ``sqlalchemy.engine.make_url().database`` is always ``str | None``, so
    this guard changes nothing for real stores.
    """
    if not getattr(sql_store, "_is_sqlite", False):
        return contextlib.nullcontext()
    url = getattr(sql_store, "_url", None)
    if not isinstance(url, str):
        return contextlib.nullcontext()
    from sqlalchemy.engine import make_url

    db_path = make_url(url).database
    if not isinstance(db_path, str) or not db_path or db_path == ":memory:":
        return contextlib.nullcontext()
    directory = os.path.dirname(os.path.abspath(db_path))
    if own_file:
        from opencrab.locking import file_lock
        from opencrab.stores._single_file import sqlite_unit_active

        if sqlite_unit_active():
            raise RuntimeError("billing lock cannot enter an active SQLite unit of work")
        return file_lock(f"{os.path.basename(db_path)}.lock", directory)
    from opencrab.locking import write_lock

    return write_lock(directory)


@contextlib.contextmanager
def shared_write_unit(sql_store: Any, *, outcome: dict | None = None, safe_log: bool = False):
    """독립 쓰기는 write.lock 뒤 공유 트랜잭션을 연다."""
    shared = sql_store.shared_file
    lock = contextlib.nullcontext() if shared.in_unit_of_work else write_lock_for_store(sql_store)
    entered_lock = False
    unit_error = None
    try:
        with lock:
            entered_lock = True
            try:
                with shared.unit_of_work(outcome=outcome, safe_log=safe_log) as conn:
                    yield conn
            except BaseException as exc:
                unit_error = exc
                if outcome is not None:
                    outcome["unit_error"] = exc
                raise
    except BaseException as exc:
        if outcome is not None and entered_lock and exc is not unit_error:
            outcome["cleanup_error"] = exc
        raise


# ---------------------------------------------------------------------------
# SQLAlchemy table declarations (metadata-only, not using ORM declarative)
# ---------------------------------------------------------------------------

_TABLES_SQL = [
    # Ontology nodes registry (lightweight, structural)
    """
    CREATE TABLE IF NOT EXISTS ontology_nodes (
        id          SERIAL PRIMARY KEY,
        space       VARCHAR(64)  NOT NULL,
        node_type   VARCHAR(64)  NOT NULL,
        node_id     VARCHAR(256) NOT NULL,
        created_at  TIMESTAMPTZ  DEFAULT NOW(),
        updated_at  TIMESTAMPTZ  DEFAULT NOW(),
        UNIQUE (space, node_id)
    )
    """,
    # Ontology edges registry
    """
    CREATE TABLE IF NOT EXISTS ontology_edges (
        id          SERIAL PRIMARY KEY,
        from_space  VARCHAR(64)  NOT NULL,
        from_id     VARCHAR(256) NOT NULL,
        relation    VARCHAR(64)  NOT NULL,
        to_space    VARCHAR(64)  NOT NULL,
        to_id       VARCHAR(256) NOT NULL,
        created_at  TIMESTAMPTZ  DEFAULT NOW(),
        UNIQUE (from_space, from_id, relation, to_space, to_id)
    )
    """,
    # Impact analysis records
    """
    CREATE TABLE IF NOT EXISTS impact_records (
        id          SERIAL PRIMARY KEY,
        node_id     VARCHAR(256) NOT NULL,
        change_type VARCHAR(64)  NOT NULL,
        impact_json TEXT         NOT NULL,
        analyzed_at TIMESTAMPTZ  DEFAULT NOW()
    )
    """,
    # Lever simulation records
    """
    CREATE TABLE IF NOT EXISTS lever_simulations (
        id          SERIAL PRIMARY KEY,
        lever_id    VARCHAR(256) NOT NULL,
        direction   VARCHAR(32)  NOT NULL,
        magnitude   FLOAT        NOT NULL,
        results     TEXT         NOT NULL,
        simulated_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    # ReBAC policy table
    """
    CREATE TABLE IF NOT EXISTS rebac_policies (
        id           SERIAL PRIMARY KEY,
        subject_id   VARCHAR(256) NOT NULL,
        permission   VARCHAR(64)  NOT NULL,
        resource_id  VARCHAR(256) NOT NULL,
        granted      BOOLEAN      NOT NULL DEFAULT TRUE,
        created_at   TIMESTAMPTZ  DEFAULT NOW(),
        UNIQUE (subject_id, permission, resource_id)
    )
    """,
    # Users (#144: verified-principal registry -- see opencrab/auth.py)
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id      VARCHAR(64)  PRIMARY KEY,
        display_name VARCHAR(256) NOT NULL,
        is_local     BOOLEAN      NOT NULL DEFAULT FALSE,
        disabled     BOOLEAN      NOT NULL DEFAULT FALSE,
        created_at   TIMESTAMPTZ  DEFAULT NOW()
    )
    """,
    # At most one is_local=TRUE user -- stdio/CLI needs exactly one to bind to.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_single_local
    ON users (is_local) WHERE is_local = TRUE
    """,
    # API tokens. token_hash is the sha256 hex of the presented secret --
    # the plaintext is never persisted (see #144 acceptance criteria).
    """
    CREATE TABLE IF NOT EXISTS api_tokens (
        token_id     VARCHAR(64)  PRIMARY KEY,
        user_id      VARCHAR(64)  NOT NULL REFERENCES users (user_id),
        token_hash   VARCHAR(64)  NOT NULL UNIQUE,
        name         VARCHAR(256),
        created_at   TIMESTAMPTZ  DEFAULT NOW(),
        last_used_at TIMESTAMPTZ,
        revoked_at   TIMESTAMPTZ
    )
    """,
    # Pack ownership/visibility registry (#143 sec. "설계의 축"). Created here
    # so #146 can start without a DDL migration; not read/written by anything
    # yet in this PR.
    """
    CREATE TABLE IF NOT EXISTS packs (
        pack_id      VARCHAR(256) PRIMARY KEY,
        owner_id     VARCHAR(64)  NOT NULL REFERENCES users (user_id),
        visibility   VARCHAR(32)  NOT NULL DEFAULT 'private',
        title        VARCHAR(512),
        description  TEXT,
        forked_from  VARCHAR(256),
        is_default   BOOLEAN      NOT NULL DEFAULT FALSE,
        status       VARCHAR(32)  NOT NULL DEFAULT 'ready'
                     CHECK (status IN ('creating', 'partial', 'ready')),
        created_at   TIMESTAMPTZ  DEFAULT NOW(),
        updated_at   TIMESTAMPTZ  DEFAULT NOW(),
        ingested_at  TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_packs_owner ON packs (owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_packs_visibility ON packs (visibility)",
]

# SQLite-compatible equivalents (no SERIAL, no TIMESTAMPTZ)
_TABLES_SQL_SQLITE = [
    """
    CREATE TABLE IF NOT EXISTS ontology_nodes (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        space       TEXT NOT NULL,
        node_type   TEXT NOT NULL,
        node_id     TEXT NOT NULL,
        created_at  TEXT DEFAULT (datetime('now')),
        updated_at  TEXT DEFAULT (datetime('now')),
        UNIQUE (space, node_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ontology_edges (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        from_space  TEXT NOT NULL,
        from_id     TEXT NOT NULL,
        relation    TEXT NOT NULL,
        to_space    TEXT NOT NULL,
        to_id       TEXT NOT NULL,
        created_at  TEXT DEFAULT (datetime('now')),
        UNIQUE (from_space, from_id, relation, to_space, to_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS impact_records (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id     TEXT NOT NULL,
        change_type TEXT NOT NULL,
        impact_json TEXT NOT NULL,
        analyzed_at TEXT DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lever_simulations (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        lever_id     TEXT NOT NULL,
        direction    TEXT NOT NULL,
        magnitude    REAL NOT NULL,
        results      TEXT NOT NULL,
        simulated_at TEXT DEFAULT (datetime('now'))
    )
    """,
    # granted gets the same value-domain CHECK as users/packs below (#152).
    # Only a table created by this DDL has it: CREATE TABLE IF NOT EXISTS
    # leaves a pre-#152 table untouched, and SQLite has no ADD CONSTRAINT.
    # The read path is fail-closed for that case (see _decode_granted);
    # the table-rebuild migration for existing databases is a follow-up.
    """
    CREATE TABLE IF NOT EXISTS rebac_policies (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        subject_id   TEXT NOT NULL,
        permission   TEXT NOT NULL,
        resource_id  TEXT NOT NULL,
        granted      INTEGER NOT NULL DEFAULT 1 CHECK (granted IN (0, 1)),
        created_at   TEXT DEFAULT (datetime('now')),
        UNIQUE (subject_id, permission, resource_id)
    )
    """,
    # Users (#144: verified-principal registry -- see opencrab/auth.py).
    # is_local/disabled get an explicit value-domain CHECK on SQLite --
    # PostgreSQL's BOOLEAN columns already constrain the domain by type, but
    # SQLite has no BOOLEAN type (it's just an INTEGER convention), so
    # nothing before this stopped e.g. is_local=2 from being written.
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id      TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        is_local     INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1)),
        disabled     INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
        created_at   TEXT DEFAULT (datetime('now'))
    )
    """,
    # At most one is_local=1 user -- stdio/CLI needs exactly one to bind to.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_single_local
    ON users (is_local) WHERE is_local = 1
    """,
    # API tokens. token_hash is the sha256 hex of the presented secret --
    # the plaintext is never persisted (see #144 acceptance criteria).
    """
    CREATE TABLE IF NOT EXISTS api_tokens (
        token_id     TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL REFERENCES users (user_id),
        token_hash   TEXT NOT NULL UNIQUE,
        name         TEXT,
        created_at   TEXT DEFAULT (datetime('now')),
        last_used_at TEXT,
        revoked_at   TEXT
    )
    """,
    # Pack ownership/visibility registry (#143 sec. "설계의 축"). Created here
    # so #146 can start without a DDL migration; not read/written by anything
    # yet in this PR.
    """
    CREATE TABLE IF NOT EXISTS packs (
        pack_id      TEXT PRIMARY KEY,
        owner_id     TEXT NOT NULL REFERENCES users (user_id),
        visibility   TEXT NOT NULL DEFAULT 'private',
        title        TEXT,
        description  TEXT,
        forked_from  TEXT,
        is_default   INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
        status       TEXT NOT NULL DEFAULT 'ready'
                     CHECK (status IN ('creating', 'partial', 'ready')),
        created_at   TEXT DEFAULT (datetime('now')),
        updated_at   TEXT DEFAULT (datetime('now')),
        ingested_at  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_packs_owner ON packs (owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_packs_visibility ON packs (visibility)",
]

# The two indexes that the packs migrations build after their ALTER. #691 compares
# the stored definitions with these exact statements.
_PACKS_ONE_DEFAULT_INDEX_SQLITE = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_packs_one_default "
    "ON packs (owner_id) WHERE is_default = 1"
)
_PACKS_STATUS_INDEX = "CREATE INDEX IF NOT EXISTS idx_packs_status ON packs (status)"


# ---------------------------------------------------------------------------
# rebac_policies.granted value domain (#152)
# ---------------------------------------------------------------------------
#
# PostgreSQL stores `granted` as BOOLEAN, so the type constrains the domain.
# SQLite has no BOOLEAN: the column is INTEGER, and a pre-#152 table has no
# CHECK, so a row can hold 2, -1, 1.5 or 'yes'. The old read path used
# bool(), which turned every such value into a grant (fail-open). One
# predicate below decides validity for the write path, the read path and the
# diagnostic, so the three layers cannot drift apart.


def _is_valid_granted(value: Any) -> bool:
    """True only for ``bool`` or an exact ``int`` 0/1.

    ``bool`` is checked first because it subclasses ``int``. The second branch
    uses ``type(value) is int`` on purpose: ``1.0 == 1`` and ``Decimal(1) == 1``
    are true, so an equality test would let a REAL or a Decimal through.
    """
    if isinstance(value, bool):
        return True
    return type(value) is int and value in (0, 1)


def _coerce_granted_input(value: Any) -> bool:
    """Normalize a ``set_policy`` argument to ``bool`` or raise ``ValueError``.

    Rejecting here, before SQLAlchemy binds the value, gives SQLite and
    PostgreSQL the same behaviour: PostgreSQL already refused a non-boolean at
    the database (with a driver error), SQLite silently stored it.
    """
    if not _is_valid_granted(value):
        raise ValueError(
            "rebac_policies.granted must be True, False, 0 or 1; "
            f"got {type(value).__name__}"
        )
    return bool(value)


def _decode_granted(
    raw: Any, *, subject_id: str, permission: str, resource_id: str
) -> bool:
    """Interpret a stored ``granted`` value, fail-closed.

    A valid value maps to its ``bool``. Anything else is treated as an explicit
    DENY and logged. It is ``False`` rather than ``None`` because
    ``ReBACEngine.check`` reads ``None`` as "no policy" and falls through to the
    graph traversal, which may grant. A corrupted row must not widen access.
    The warning names the row so an operator can find it; see
    ``SQLStore.list_invalid_policies`` for the rows that were never looked up.
    """
    if _is_valid_granted(raw):
        return bool(raw)
    logger.warning(
        "rebac_policies.granted holds a non-boolean value (%s) for "
        "subject=%s permission=%s resource=%s; treating as DENY (#152)",
        type(raw).__name__,
        subject_id,
        permission,
        resource_id,
    )
    return False


class SQLStore:
    """SQLAlchemy adapter supporting PostgreSQL and SQLite."""

    def __init__(
        self,
        url: str,
        *,
        create_tables: bool = True,
        shared: Any = None,
        engine: Any = None,
        pg_uow: Any = None,
        allow_single_root: bool = False,
    ) -> None:
        if pg_uow is not None and pg_uow.active:
            raise RuntimeError("PG store cannot initialize inside a shared unit")
        if engine is not None:
            from sqlalchemy.engine import make_url

            from opencrab.stores._pg_url import normalize_pg_url

            if engine.url != make_url(normalize_pg_url(url)):
                raise ValueError("SQLStore engine URL differs from store URL")
        if pg_uow is not None and (engine is None or pg_uow.engine is not engine or shared is not None):
            raise ValueError("PostgreSQL unit of work uses a different engine")
        self._pg_uow = pg_uow
        self._url = url
        self._provided_engine = engine
        self._owns_engine = engine is None
        self._shared = shared
        self._shared_registered = False
        self._engine: Any = None
        self._available = False
        self._is_sqlite = url.startswith("sqlite")
        # #671: 보호 검사가 판정하지 못한 파일의 거부 기록. 있으면 `_connect`가 파일을 열지 않고 비가용이 된다.
        self._open_refusal: BaseException | None = None
        self._refusal_db_path: str | None = None
        if self._is_sqlite and shared is None:
            from sqlalchemy.engine import make_url

            from opencrab.stores._single_file import (
                reject_unmanaged_single_file,
                unmanaged_open_refusal,
            )

            db_path = make_url(url).database
            if db_path:
                if allow_single_root:
                    # 단일 모드 billing은 엄격하게 거부한다(예외를 그대로 올린다).
                    reject_unmanaged_single_file(db_path, allow_single_root=True)
                else:
                    self._open_refusal = unmanaged_open_refusal(db_path)
                    self._refusal_db_path = db_path
        # issue #105 (verifier follow-up): billing.db is meant to hold only
        # billing_events (BillingHooks._ensure_tables() creates that table
        # itself), but SQLStore._connect() unconditionally created the full
        # ontology_nodes/ontology_edges/impact_records/lever_simulations/
        # rebac_policies schema on every connect -- harmless, but it
        # contradicted "billing-only file" and would have cost a future
        # reader (operator or migration script) time figuring out why empty
        # tables were sitting in billing.db. make_billing_sql_store passes
        # create_tables=False; every other caller keeps the default (True).
        self._create_tables_on_connect = create_tables
        if shared is not None:
            if shared.in_unit_of_work:
                raise RuntimeError("SQLStore cannot initialize inside a shared transaction")
            from sqlalchemy.engine import make_url

            db_path = make_url(url).database
            if not self._is_sqlite or db_path is None or os.path.abspath(db_path) != shared.db_path:
                raise ValueError("shared SQLite path does not match SQLStore URL")
            self._shared_registered = True
            try:
                shared.acquire(self, self._configure_shared_connection)
            except BaseException:
                self._shared_registered = False
                shared.release(self)
                raise
        try:
            self._connect()
        except BaseException as exc:
            # 잠금 시간 초과는 _connect가 이미 닫고 올렸으므로 다시 닫지 않는다(#578).
            from opencrab.locking import StoreBootstrapLockTimeoutError

            if not isinstance(exc, StoreBootstrapLockTimeoutError):
                self.close()
            raise

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    @staticmethod
    def _configure_shared_connection(conn: Any) -> None:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("failed to enable SQLite foreign keys")

    def _connect(self) -> None:
        from opencrab.locking import StoreBootstrapLockTimeoutError, store_bootstrap_lock

        try:
            from sqlalchemy import create_engine, text  # type: ignore[import]

            from opencrab.stores._pg_url import normalize_pg_url

            connect_args: dict[str, Any] = {}
            if self._is_sqlite:
                connect_args["check_same_thread"] = False
                # issue #105: SQLAlchemy 2.0's pysqlite dialect only forwards
                # a `timeout` (the DBAPI busy-wait, in seconds, before a
                # locked table raises "database is locked") when it appears
                # in the URL query string -- config.py's sqlite_url has no
                # query, so without this the value in effect was silently
                # the sqlite3 default (5.0s; measured 5.01s on this
                # machine). Pinning it here makes that a decision instead of
                # an accident. Left at the sqlite3 default rather than
                # raised: this is the engine used by every SQLStore caller
                # (not just billing), so a bigger value would make ANY
                # contended statement here block longer. Billing doesn't
                # need a bigger value anyway: billing_events lives in its
                # own SQLite file (billing.db, sqlite mode) so it never
                # contends with a long writer transaction on THIS engine's
                # file in the first place -- see
                # opencrab.stores.factory.make_billing_sql_store.
                connect_args["timeout"] = 5.0
            else:
                from opencrab.stores._pg_url import pg_connect_args

                connect_args.update(pg_connect_args(self._url))

            # hide_parameters(#888): PostgreSQL과 SQLite 모두 예외 문장과 로그에 바인드 매개변수를 싣지 않는다.
            self._engine = self._provided_engine if self._provided_engine is not None else create_engine(
                normalize_pg_url(self._url), connect_args=connect_args, hide_parameters=True
            )
            self._text = text

            if self._is_sqlite:
                enable_sqlite_fk(self._engine)

            if self._open_refusal is not None:
                # 판정하지 못한 파일은 열지 않는다. 엔진은 남긴다(REST 인증이 `_engine`을 직접 쓴다). 이 엔진의
                # 새 연결마다 검사를 다시 해서 `_engine`을 쓰는 모든 호출자가 표식 있는 파일을 열지 못하게 한다.
                if self._provided_engine is None:
                    self._register_refusal_recheck()
                raise RuntimeError("unmanaged single-file check refused the open") from self._open_refusal

            engine_has_temp = False
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                if self._shared is not None and self._is_sqlite:
                    # #691: 잠금 경로는 이 엔진의 연결로 판정한다. 그 연결에 temp 객체가 있으면 판정 연결과
                    # 결과가 다를 수 있으므로 잠금 경로로 간다.
                    engine_has_temp = conn.execute(
                        text("SELECT 1 FROM temp.sqlite_master LIMIT 1")
                    ).first() is not None

            self._available = True
            logger.info("SQL store connected (%s)", redacted_url(self._url))  # #713: no password
            # #691: 결속을 검증한 단일 파일의 스키마가 최신이면 write.lock과 _create_tables()를 건너뛴다.
            if self._create_tables_on_connect and (
                self._shared is None
                or engine_has_temp
                or self._shared.read_snapshot(self._current_schema_state) is None
            ):
                # issue #141 항목 2: 부트스트랩 DDL을 write.lock 으로 감싼다
                # (SQLite 전용, PG/in-memory 는 write_lock_for_store 가 no-op).
                with store_bootstrap_lock(write_lock_for_store(self)):
                    self._create_tables()
        except StoreBootstrapLockTimeoutError:
            # #578: propagate a busy write.lock instead of degrading (see
            # LocalGraphStore._init_db). The engine and the connection it
            # probed with already exist, so release them before raising.
            self.close()
            raise
        except Exception as exc:
            logger.warning("SQL store unavailable (reason=connect_failed, exception=%s)", type(exc).__name__)
            self._available = False

    @staticmethod
    def _current_schema_state(conn: Any) -> dict[str, Any] | None:
        """#691: ``_create_tables()``가 아무것도 바꾸지 않는 SQLite 상태면 빈 dict를, 아니면 None을 돌려준다.

        정적 DDL과 packs 이주의 두 색인이 아무것도 하지 않고, 세 ALTER가 건너뛰는 열이 모두 있어야 한다.
        """
        from opencrab.stores._sqlite_base import ddl_is_noop

        if not ddl_is_noop(conn, [*_TABLES_SQL_SQLITE, _PACKS_ONE_DEFAULT_INDEX_SQLITE, _PACKS_STATUS_INDEX]):
            return None
        columns = {row[1] for row in conn.execute("PRAGMA main.table_info(packs)")}
        if not {"is_default", "status", "ingested_at"} <= columns:
            return None
        return {}

    def _register_refusal_recheck(self) -> None:
        """거부를 기록한 엔진이 새 DBAPI 연결을 만들기 전에 보호 검사를 다시 부른다(#671).

        표식이 있으면 RuntimeError가 나가 파일을 열지 않는다. 판정 불가이면 sqlite 오류가 나가고, 표식이 없으면
        연결한다. 풀에 이미 있는 연결의 체크아웃에는 걸리지 않는다. 검사는 모듈 속성으로 부른다.
        """
        from sqlalchemy import event

        # 엔진 생성 때의 절대 경로로 고정해, 뒤의 chdir이 있어도 검사 대상이 엔진이 여는 파일과 같게 한다.
        db_path = os.path.abspath(self._refusal_db_path) if self._refusal_db_path else None

        def _recheck(dialect: Any, conn_rec: Any, cargs: Any, cparams: Any) -> None:
            from opencrab.stores import _single_file

            _single_file.reject_unmanaged_single_file(db_path)
            return None

        event.listen(self._engine, "do_connect", _recheck)

    def close(self) -> None:
        """Dispose the underlying SQLAlchemy engine's connection pool.

        issue #141 항목 5: ``scripts/migrate_pack_ownership.py`` 는 ``sql``
        을 (graph/docs/vector 와 달리) 어떤 종료 경로에서도 닫지 않았다.
        ``opencrab.locking.close_quietly`` 는 대상에 ``close`` 가 없으면
        그냥 지나치므로(no-op), 그 finally 블록이 실제로 무엇을 닫으려면
        ``SQLStore`` 자신에 ``close`` 가 있어야 한다 -- 이 메서드가 그
        빠진 반쪽이다. SQLite 로컬 파일이면 커넥션 풀이 열어 둔 파일
        핸들을 반환하고, PostgreSQL 이면 풀의 소켓 연결을 반환한다.
        """
        try:
            if self._engine is not None and self._owns_engine:
                self._engine.dispose()
        finally:
            if self._shared_registered:
                self._shared.release(self)
                self._shared_registered = False
            self._available = False

    def _create_tables(self) -> None:
        """Create all tables if they do not exist."""
        from sqlalchemy import text

        tables = _TABLES_SQL_SQLITE if self._is_sqlite else _TABLES_SQL
        with self._engine.begin() as conn:
            for ddl in tables:
                conn.execute(text(ddl))
        logger.debug("SQL tables ensured.")
        self._migrate_packs_is_default()
        self._migrate_packs_status()
        self._migrate_packs_ingested_at()

    def _migrate_packs_is_default(self) -> None:
        """Additive migration for pre-#148 ``packs`` tables that predate the
        ``is_default`` column (the CREATE TABLE above only fires for a
        brand-new table -- IF NOT EXISTS is a no-op against an existing
        one). Runs after the static DDL loop so a from-scratch DB (which
        already has the column) is a cheap no-op here.

        The partial unique index (at most one is_default=TRUE/1 row per
        owner_id) is built here too, not in the static DDL lists: on an
        existing DB the ALTER below runs first in this same call, but if
        the index were a static DDL statement it would run BEFORE any
        ALTER on a first _create_tables() pass across an old DB, and
        "CREATE ... WHERE is_default = ..." against a table that doesn't
        yet have that column raises "no such column".
        """
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        with self._engine.begin() as conn:
            if self._is_sqlite:
                cols = {row[1] for row in conn.execute(text("PRAGMA table_info(packs)"))}
            else:
                cols = {
                    row[0]
                    for row in conn.execute(
                        text(
                            # Scoped to the active schema, like the table
                            # introspection later in this module. Unscoped, a
                            # `packs.is_default` visible in ANOTHER schema
                            # makes this skip the ALTER while the unqualified
                            # CREATE INDEX below still targets the active
                            # schema's legacy table -- which then fails and
                            # takes the whole SQL store down.
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'packs' "
                            "AND table_schema = current_schema()"
                        )
                    )
                }
            if "is_default" not in cols:
                # SQLite has no `ADD COLUMN IF NOT EXISTS` (measured: "near
                # "EXISTS": syntax error") so the existence check above is
                # the only guard -- and it's a TOCTOU: two processes racing
                # to open the same DB can both see the column missing and
                # both ALTER. The try/except absorbs the loser's "duplicate
                # column" error as success rather than crashing it.
                # The ALTER runs inside a SAVEPOINT. On PostgreSQL, catching
                # the loser's error is not enough: the failed statement leaves
                # the whole transaction aborted, so the CREATE INDEX below
                # would raise InFailedSqlTransaction and this replica's SQL
                # store would be marked unavailable. Rolling back to the
                # savepoint restores a usable transaction. SQLite does not need
                # this but tolerates it, so there is one code path.
                try:
                    with conn.begin_nested():
                        if self._is_sqlite:
                            conn.execute(
                                text(
                                    "ALTER TABLE packs ADD COLUMN is_default INTEGER "
                                    "NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1))"
                                )
                            )
                        else:
                            conn.execute(
                                text(
                                    "ALTER TABLE packs ADD COLUMN is_default BOOLEAN "
                                    "NOT NULL DEFAULT FALSE"
                                )
                            )
                except DBAPIError as exc:
                    message = str(getattr(exc, "orig", exc)).lower()
                    if "duplicate column" not in message and "already exists" not in message:
                        logger.error("packs.is_default migration failed: %s", exc)
                        raise

            # The ON CONFLICT target in ownership.ensure_default_pack must
            # name this index's predicate LITERALLY (measured: an
            # "ON CONFLICT (owner_id) WHERE is_default" shorthand fails
            # with "does not match any PRIMARY KEY or UNIQUE constraint";
            # only the fully-written `= 1` / `= TRUE` form matches) -- keep
            # the two in sync if this predicate ever changes.
            if self._is_sqlite:
                conn.execute(text(_PACKS_ONE_DEFAULT_INDEX_SQLITE))
            else:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_packs_one_default "
                        "ON packs (owner_id) WHERE is_default = TRUE"
                    )
                )

    def _migrate_packs_status(self) -> None:
        """Additive migration for pre-#170 ``packs`` tables that predate the
        ``status`` column, run right after :meth:`_migrate_packs_is_default`
        for the same reason that one runs after the static DDL loop: a
        from-scratch DB already has the column (the CREATE TABLE above
        covers it) so this is a cheap no-op there, and only an existing DB
        needs the ALTER.

        Shape mirrors ``_migrate_packs_is_default`` exactly and for the same
        reasons -- see that method's docstring for the TOCTOU-absorbing
        try/except around the ALTER and for why it runs inside a
        ``conn.begin_nested()`` SAVEPOINT (on PostgreSQL a failed statement
        aborts the whole transaction; rolling back to the savepoint leaves a
        usable one for the CREATE INDEX that follows). The index is built
        here rather than in the static DDL lists for the same reason
        ``idx_packs_one_default`` is: on an existing DB the ALTER above runs
        first in this same call, but a static "CREATE INDEX ... (status)"
        statement would run BEFORE any ALTER on a first pass across an old
        DB and raise "no such column".

        ``DEFAULT 'ready'`` (not ``'creating'``) for two reasons. First, this
        migration must land every *existing* row as ``ready`` (nothing about
        an already-registered pack is "in progress"), and SQLite cannot
        ``ADD COLUMN`` a ``NOT NULL`` column without a default in the first
        place -- so the column default does both jobs by itself, no UPDATE
        pass needed. Second, and the reason it stays ``'ready'`` rather than
        anything else that also satisfies the first requirement: the forward
        migration (old SQLite -> new PostgreSQL,
        ``scripts/_migration_tables.py::resolve_columns``) drops a column
        from the copy list when the *source* table doesn't have it and lets
        the *target* column's default fill it in instead. A pre-#170 source
        has no ``status`` column at all, so every pack copied from it would
        land with whatever this default is. If that default were
        ``'creating'``, every pack that ever went through a forward
        migration would land invisible, and nothing would bring it back:
        ``opencrab packs repair-registry`` demotes a ``creating`` row to
        ``partial``, which is exactly the state that requires a human to
        decide. ``'ready'`` is the correct
        reading instead: a migrated pre-#170 row never had a lifecycle state
        to lose, so it keeps behaving as it did before #170.

        That fail-open default is safe only because production INSERTs into
        ``packs`` are required to name ``status`` explicitly rather than
        rely on this default -- ``_insert_pack``/``_ensure_default_pack_on``
        in ``opencrab/pack/ownership.py`` do this; this default exists for
        the migration path only.

        ROLLING THIS BACK. The column is additive, so reverting the code
        leaves an older build reading this DB without complaint (every
        SELECT names its columns). What an older build does NOT do is
        honour ``status``: it has no such filter, so any ``creating`` or
        ``partial`` row becomes visible and writable again the moment it
        starts. Counting those rows is not enough on its own either -- a
        ``pack_create`` landing between the count and the restart makes a
        fresh one. The procedure is:

        1. stop or drain pack writes,
        2. with the graph store reachable, run
           ``opencrab packs repair-registry --apply`` (with the graph down
           it can only skip, and its ``--promote`` refusals then mean
           "could not check" rather than "no anchor"),
        3. re-run ``SELECT count(*) FROM packs WHERE status <> 'ready'``
           while writes are still stopped,
        4. at zero, start the older build and check once more,
        5. above zero, classify what is left from step 2's report rather
           than treating it as one kind of leftover.

        Step 2 does not touch ``partial`` rows at all -- it only resolves
        ``creating`` ones -- so the remainder is a mix, and each part needs
        a different move:

        - a ``partial`` row whose graph probe says ``present``: examine its
          content, then promote it with ``--promote <pack_id> --apply``. It
          has a real anchor, but a creation that ended early leaves the same
          state (#939).
        - a ``partial`` row whose graph probe says ``absent``: this is the
          only leftover confirmed to have no anchor, and the only one a
          human should resolve directly in SQL.
        - a row whose graph probe says ``unknown``: NOT known to be
          anchorless. Deleting it can orphan an anchor that a later probe
          would have found, which is the state #147's startup check
          refuses. Restore the graph store and go back to step 2.
        - a ``creating`` row skipped for age: ``too recent`` clears by
          lowering ``--older-than`` and re-running step 2 (with writes
          stopped, no new ones appear). ``unknown age`` does not -- it
          means ``updated_at`` is absent, unparseable, or in the future, so
          the age gate never applies; inspect that column and decide by
          hand.

        Then return to step 3.

        A build that has ``status`` but is older than #939 filters it. Its
        repair pass makes a ``creating`` row with an anchor ``ready``. For
        that build, no ``creating`` row may remain: see
        "끊긴 팩 생성" in ``docs/pack-contract-layer.md``.
        """
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        with self._engine.begin() as conn:
            if self._is_sqlite:
                cols = {row[1] for row in conn.execute(text("PRAGMA table_info(packs)"))}
            else:
                cols = {
                    row[0]
                    for row in conn.execute(
                        text(
                            # Scoped to the active schema for the same reason
                            # as the is_default migration's equivalent query
                            # above: unscoped, a packs.status visible in
                            # ANOTHER schema makes this skip the ALTER while
                            # the unqualified CREATE INDEX below still
                            # targets the active schema's legacy table.
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'packs' "
                            "AND table_schema = current_schema()"
                        )
                    )
                }
            if "status" not in cols:
                # Same TOCTOU/SAVEPOINT rationale as the is_default ALTER
                # above: two processes can race to open the same DB and both
                # see the column missing, so the loser's "duplicate column"
                # is absorbed rather than crashing it, and the SAVEPOINT
                # keeps PostgreSQL's transaction usable afterwards either way.
                try:
                    with conn.begin_nested():
                        if self._is_sqlite:
                            conn.execute(
                                text(
                                    "ALTER TABLE packs ADD COLUMN status TEXT "
                                    "NOT NULL DEFAULT 'ready' "
                                    "CHECK (status IN ('creating', 'partial', 'ready'))"
                                )
                            )
                        else:
                            conn.execute(
                                text(
                                    "ALTER TABLE packs ADD COLUMN status VARCHAR(32) "
                                    "NOT NULL DEFAULT 'ready' "
                                    "CHECK (status IN ('creating', 'partial', 'ready'))"
                                )
                            )
                except DBAPIError as exc:
                    message = str(getattr(exc, "orig", exc)).lower()
                    if "duplicate column" not in message and "already exists" not in message:
                        logger.error("packs.status migration failed: %s", exc)
                        raise

            conn.execute(text(_PACKS_STATUS_INDEX))

    def _migrate_packs_ingested_at(self) -> None:
        """Add ``packs.ingested_at`` to a table that predates it (#504).

        The value of an existing row stays NULL: the time of its last content write is
        not known. The next content write sets it. See :meth:`_migrate_packs_status` for
        the schema scope, the race and the savepoint. To go back to an older build, drop
        the column first (``docs/migrations.md``): the loader and the version writer of
        that build refuse a ``packs`` table with a column they do not know.
        """
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        with self._engine.begin() as conn:
            if self._is_sqlite:
                cols = {row[1] for row in conn.execute(text("PRAGMA table_info(packs)"))}
            else:
                cols = set(conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'packs' AND table_schema = current_schema()"
                )).scalars())
            if "ingested_at" in cols:
                return
            kind = "TEXT" if self._is_sqlite else "TIMESTAMPTZ"
            try:
                with conn.begin_nested():
                    conn.execute(text(f"ALTER TABLE packs ADD COLUMN ingested_at {kind}"))
            except DBAPIError as exc:
                message = str(getattr(exc, "orig", exc)).lower()
                if "duplicate column" not in message and "already exists" not in message:
                    logger.error("packs.ingested_at migration failed: %s", exc)
                    raise

    @contextlib.contextmanager
    def _pg_connection(self, *, write: bool = False):
        uow = getattr(self, "_pg_uow", None)
        cm = uow.connection(write=write) if uow is not None else (
            pack_write(self._engine) if write else self._engine.connect()
        )
        with cm as conn:
            yield conn

    @property
    def shared_file(self) -> Any:
        return self._shared

    @property
    def available(self) -> bool:
        return self._available

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError("SQL store is not available.")

    def ping(self) -> bool:
        """Return True if the database is reachable."""
        try:
            from sqlalchemy import text

            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Node registry
    # ------------------------------------------------------------------

    def _require_guarded_registry_write(self) -> None:
        if self._shared is None:
            return
        conn = self._shared.connection()
        marker = conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is None:
            return
        if not self._shared.in_unit_of_work:
            raise RuntimeError("single SQLite registry write requires a guarded unit")
        if not getattr(self._shared._uow, "validated_packs", {}):
            self._shared.mark_rollback_only()
            raise RuntimeError("single SQLite registry write requires a validated pack")

    def register_node(self, space: str, node_type: str, node_id: str) -> None:
        """Insert or update a node registry entry.

        Re-registering an existing ``(space, node_id)`` updates the existing
        row rather than deleting and reinserting it: the row keeps its ``id``
        and ``created_at``, and only ``node_type`` and ``updated_at`` change.
        The SQLite branch used to emit SQLite's REPLACE conflict-resolution
        form, which is a DELETE-then-INSERT — it reallocated the AUTOINCREMENT
        ``id`` and re-evaluated the ``created_at`` DEFAULT, so "first seen at"
        silently became "last seen at", while the PG branch preserved both.
        One ``ON CONFLICT (...) DO UPDATE`` now serves both dialects, which is
        the same contract ``_sql_dialect.py``'s "ROWID STABILITY" note already
        fixed for the graph/doc stores (issue #81).

        The shared contract is exactly those two columns. On SQLite the
        rewrite additionally keeps the row's rowid (``id`` is the rowid alias
        here), which is what that note is about; PostgreSQL gives no such
        guarantee — an UPDATE writes a new tuple version under MVCC — and
        nothing here asks it to.

        That contract is pinned two ways in
        ``tests/test_sql_store_upsert_parity.py``: the SQL both methods
        actually execute is captured and checked, and this file's source is
        searched for the literal two-word spelling of SQLite's conflict-
        resolution clause (the one named in that same note). The pin greps for
        those two words adjacent, which is why the prose above never puts them
        side by side.

        Only the "current time" fragment still comes from the dialect
        (``datetime('now')`` vs ``NOW()``); the statement itself is shared.
        ``updated_at`` is written explicitly rather than left to the DDL
        DEFAULT so the INSERT path keeps the PG branch's exact previous
        meaning even on a schema whose column has no DEFAULT.

        Assumes the target table carries the ``UNIQUE (space, node_id)``
        constraint this store's own DDL creates (present since the first
        commit). A hand-rolled schema without it has never supported this
        method's upsert semantics — with no constraint to conflict on, the old
        statement silently appended a duplicate row on every call instead of
        updating; ``ON CONFLICT`` reports the schema mismatch instead.
        """
        self._require_available()

        from sqlalchemy import text

        from opencrab.stores._sql_dialect import POSTGRES, SQLITE

        now = (SQLITE if self._is_sqlite else POSTGRES).now_expr()
        sql = text(
            "INSERT INTO ontology_nodes (space, node_type, node_id, updated_at) "
            f"VALUES (:space, :node_type, :node_id, {now}) "
            "ON CONFLICT (space, node_id) DO UPDATE SET "
            f"node_type = EXCLUDED.node_type, updated_at = {now}"
        )

        params = {"space": space, "node_type": node_type, "node_id": node_id}
        self._require_guarded_registry_write()
        if self._shared is not None and self._shared.in_unit_of_work:
            with self._shared.joined_tx() as conn:
                marker = conn.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
                ).fetchone()
                if marker is not None:
                    from opencrab.common.graph_identity import parse_properties_object

                    requested = (self._shared.require_requested_pack() if self._shared._uow.delete_operation is None else None)
                    row = conn.execute("SELECT properties FROM main.graph_nodes WHERE node_id=?", (node_id,)).fetchone()
                    try:
                        owner = parse_properties_object(row[0]).get("pack_id") if row else None
                    except (ValueError, RecursionError):
                        owner = None
                    if not isinstance(owner, str) or (owner != requested if requested is not None else owner not in self._shared._uow.validated_packs):
                        self._shared.mark_rollback_only()
                        raise RuntimeError("registry node owner is not validated")
                conn.execute(str(sql), params)
        else:
            with self._pg_connection(write=True) as conn:
                conn.execute(sql, params)

    def register_edge(
        self, from_space: str, from_id: str, relation: str, to_space: str, to_id: str
    ) -> None:
        """Insert or ignore an edge registry entry."""
        self._require_available()

        from sqlalchemy import text

        if self._is_sqlite:
            sql = text(
                "INSERT OR IGNORE INTO ontology_edges "
                "(from_space, from_id, relation, to_space, to_id) "
                "VALUES (:fs, :fi, :rel, :ts, :ti)"
            )
        else:
            sql = text(
                "INSERT INTO ontology_edges (from_space, from_id, relation, to_space, to_id) "
                "VALUES (:fs, :fi, :rel, :ts, :ti) "
                "ON CONFLICT DO NOTHING"
            )

        params = {"fs": from_space, "fi": from_id, "rel": relation, "ts": to_space, "ti": to_id}
        self._require_guarded_registry_write()
        if self._shared is not None and self._shared.in_unit_of_work:
            with self._shared.joined_tx() as conn:
                marker = conn.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
                ).fetchone()
                if marker is not None:
                    from opencrab.common.graph_identity import parse_properties_object

                    requested = (self._shared.require_requested_pack() if self._shared._uow.delete_operation is None else None)
                    row = conn.execute(
                        "SELECT properties FROM main.graph_edges WHERE from_id=? AND relation=? AND to_id=?",
                        (from_id, relation, to_id),
                    ).fetchone()
                    try:
                        owner = parse_properties_object(row[0]).get("pack_id") if row else None
                    except (ValueError, RecursionError):
                        owner = None
                    if not isinstance(owner, str) or (owner != requested if requested is not None else owner not in self._shared._uow.validated_packs):
                        self._shared.mark_rollback_only()
                        raise RuntimeError("registry edge owner is not validated")
                conn.execute(str(sql), params)
        else:
            with self._pg_connection(write=True) as conn:
                conn.execute(sql, params)

    # ------------------------------------------------------------------
    # Impact records
    # ------------------------------------------------------------------

    def save_impact(
        self, node_id: str, change_type: str, impact: dict[str, Any]
    ) -> int:
        """Persist an impact analysis result. Returns the row id."""
        self._require_available()

        import json

        from sqlalchemy import text

        sql = text(
            "INSERT INTO impact_records (node_id, change_type, impact_json) "
            "VALUES (:node_id, :change_type, :json) "
            "RETURNING id"
        )
        if self._shared is not None:
            with shared_write_unit(self) as conn:
                cursor = conn.execute(
                    "INSERT INTO impact_records (node_id, change_type, impact_json) "
                    "VALUES (:node_id, :change_type, :json)",
                    {"node_id": node_id, "change_type": change_type, "json": json.dumps(impact)},
                )
                return int(cursor.lastrowid)
        if self._is_sqlite:
            with self._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO impact_records (node_id, change_type, impact_json) "
                        "VALUES (:node_id, :change_type, :json)"
                    ),
                    {"node_id": node_id, "change_type": change_type, "json": json.dumps(impact)},
                )
                result = conn.execute(text("SELECT last_insert_rowid()"))
                row = result.fetchone()
                return int(row[0]) if row else -1
        else:
            with self._engine.begin() as conn:
                result = conn.execute(
                    sql,
                    {"node_id": node_id, "change_type": change_type, "json": json.dumps(impact)},
                )
                row = result.fetchone()
                return int(row[0]) if row else -1

    def get_impacts(self, node_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """Retrieve recent impact records for a node.

        ``limit <= 0`` (issue #139): returns ``[]`` immediately, without
        issuing a query -- same contract as ``opencrab.stores._graph_protocol``'s
        ``export_nodes`` (issue #120), extended here even though this method
        sits outside the graph/doc surface that module enumerates (its
        docstring lists this method under COVERED explicitly for that
        reason).
        """
        self._require_available()
        if limit <= 0:
            return []

        import json

        from sqlalchemy import text

        sql = text(
            "SELECT id, node_id, change_type, impact_json, analyzed_at "
            "FROM impact_records WHERE node_id = :node_id "
            "ORDER BY analyzed_at DESC LIMIT :limit"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(sql, {"node_id": node_id, "limit": limit}).fetchall()
        return [
            {
                "id": r[0],
                "node_id": r[1],
                "change_type": r[2],
                "impact": json.loads(r[3]),
                "analyzed_at": str(r[4]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Lever simulations
    # ------------------------------------------------------------------

    def save_simulation(
        self, lever_id: str, direction: str, magnitude: float, results: dict[str, Any]
    ) -> int:
        """Persist a lever simulation result."""
        self._require_available()

        import json

        from sqlalchemy import text

        if self._shared is not None:
            with shared_write_unit(self) as conn:
                cursor = conn.execute(
                    "INSERT INTO lever_simulations (lever_id, direction, magnitude, results) "
                    "VALUES (:lever_id, :direction, :magnitude, :results)",
                    {"lever_id": lever_id, "direction": direction, "magnitude": magnitude,
                     "results": json.dumps(results)},
                )
                return int(cursor.lastrowid)
        if self._is_sqlite:
            with self._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO lever_simulations (lever_id, direction, magnitude, results) "
                        "VALUES (:lever_id, :direction, :magnitude, :results)"
                    ),
                    {
                        "lever_id": lever_id,
                        "direction": direction,
                        "magnitude": magnitude,
                        "results": json.dumps(results),
                    },
                )
                row = conn.execute(text("SELECT last_insert_rowid()")).fetchone()
                return int(row[0]) if row else -1
        else:
            sql = text(
                "INSERT INTO lever_simulations (lever_id, direction, magnitude, results) "
                "VALUES (:lever_id, :direction, :magnitude, :results) RETURNING id"
            )
            with self._engine.begin() as conn:
                row = conn.execute(
                    sql,
                    {
                        "lever_id": lever_id,
                        "direction": direction,
                        "magnitude": magnitude,
                        "results": json.dumps(results),
                    },
                ).fetchone()
                return int(row[0]) if row else -1

    # ------------------------------------------------------------------
    # ReBAC policies
    # ------------------------------------------------------------------

    def set_policy(
        self,
        subject_id: str,
        permission: str,
        resource_id: str,
        granted: bool = True,
    ) -> None:
        """Upsert a ReBAC policy row.

        Re-setting an existing ``(subject_id, permission, resource_id)``
        updates the existing row's ``granted`` rather than deleting and
        reinserting it: the row keeps its ``id`` and ``created_at``. Same fix and same reasoning as ``register_node`` above
        (issue #81) — the SQLite branch's REPLACE form destroyed both.
        ``rebac_policies`` has no ``updated_at`` column, so this statement needs
        no dialect-specific fragment at all and is shared verbatim.

        Assumes the ``UNIQUE (subject_id, permission, resource_id)`` constraint
        from this store's own DDL; see ``register_node``.

        ``granted`` must be ``True``, ``False`` or an exact ``int`` 0/1 (#152).
        Any other value raises ``ValueError`` before the statement runs, so
        nothing is written and an existing row keeps its value.
        """
        self._require_available()
        granted_value = _coerce_granted_input(granted)

        from sqlalchemy import text

        sql = text(
            "INSERT INTO rebac_policies (subject_id, permission, resource_id, granted) "
            "VALUES (:sid, :perm, :rid, :granted) "
            "ON CONFLICT (subject_id, permission, resource_id) DO UPDATE SET "
            "granted = EXCLUDED.granted"
        )
        params = {
            "sid": subject_id,
            "perm": permission,
            "rid": resource_id,
            "granted": granted_value,
        }
        if self._shared is not None:
            with shared_write_unit(self) as conn:
                conn.execute(str(sql), params)
        else:
            with self._engine.begin() as conn:
                conn.execute(sql, params)

    def check_policy(
        self, subject_id: str, permission: str, resource_id: str
    ) -> bool | None:
        """
        Look up a stored ReBAC policy.

        Returns True/False if a policy exists, None if no policy row found.
        A stored value that is not exactly 0/1 (possible in a pre-#152 SQLite
        table) is returned as ``False`` and logged, never as ``True`` or
        ``None``; see ``_decode_granted``.
        """
        self._require_available()

        from sqlalchemy import text

        sql = text(
            "SELECT granted FROM rebac_policies "
            "WHERE subject_id=:sid AND permission=:perm AND resource_id=:rid"
        )
        with self._engine.connect() as conn:
            row = conn.execute(
                sql,
                {"sid": subject_id, "perm": permission, "rid": resource_id},
            ).fetchone()
        if row is None:
            return None
        return _decode_granted(
            row[0], subject_id=subject_id, permission=permission, resource_id=resource_id
        )

    def list_policies(self, subject_id: str) -> list[dict[str, Any]]:
        """List all policies for a given subject.

        ``granted`` is decoded fail-closed like ``check_policy``: a row whose
        stored value is not exactly 0/1 is reported as ``False`` and logged.
        """
        self._require_available()

        from sqlalchemy import text

        sql = text(
            "SELECT subject_id, permission, resource_id, granted, created_at "
            "FROM rebac_policies WHERE subject_id=:sid"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(sql, {"sid": subject_id}).fetchall()
        return [
            {
                "subject_id": r[0],
                "permission": r[1],
                "resource_id": r[2],
                "granted": _decode_granted(
                    r[3], subject_id=r[0], permission=r[1], resource_id=r[2]
                ),
                "created_at": str(r[4]),
            }
            for r in rows
        ]

    def list_invalid_policies(self) -> list[dict[str, Any]]:
        """Diagnostic: rows whose ``granted`` is not exactly 0/1 (#152).

        The fail-closed read path only logs the rows it is asked about. This
        scans every row so an operator can find the ones that were never
        looked up. ``granted`` is the raw stored value and ``granted_type`` its
        Python type name; the value is not normalized.

        On PostgreSQL the column is BOOLEAN under this store's DDL, so the
        result is empty unless the schema was changed outside this store.
        Full table scan, diagnostic use only; no index helps because SQLite
        cannot express "not a boolean" in a dialect-neutral WHERE clause.
        """
        self._require_available()

        from sqlalchemy import text

        sql = text("SELECT subject_id, permission, resource_id, granted FROM rebac_policies")
        with self._engine.connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [
            {
                "subject_id": r[0],
                "permission": r[1],
                "resource_id": r[2],
                "granted": r[3],
                "granted_type": type(r[3]).__name__,
            }
            for r in rows
            if not _is_valid_granted(r[3])
        ]

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def table_counts(self) -> dict[str, int]:
        """Return row counts for tables that currently exist.

        A store opened with ``create_tables=False`` (see
        ``factory.make_billing_sql_store``), or a pre-#144 database that
        predates the users/api_tokens/packs tables, may not have all of
        the tables below -- querying one unconditionally raised "no such
        table". Pre-querying which tables actually exist and counting only
        those avoids that. Deliberately NOT per-table try/except: on
        PostgreSQL a failed statement aborts the whole transaction, so any
        count after the first failure would fail too.
        """
        if not self._available:
            return {}

        from sqlalchemy import text

        tables = [
            "ontology_nodes",
            "ontology_edges",
            "impact_records",
            "lever_simulations",
            "rebac_policies",
            "users",
            "api_tokens",
            "packs",
        ]
        counts: dict[str, int] = {}
        with self._engine.connect() as conn:
            if self._is_sqlite:
                existing = {
                    row[0]
                    for row in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type = 'table'")
                    )
                }
            else:
                existing = {
                    row[0]
                    for row in conn.execute(
                        text(
                            "SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = current_schema()"
                        )
                    )
                }
            for table in tables:
                if table not in existing:
                    continue
                row = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).fetchone()  # noqa: S608
                counts[table] = int(row[0]) if row else 0
        return counts
