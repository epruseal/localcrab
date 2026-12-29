"""Pack ownership/visibility registry (#146, execution 3 of #143).

Backs the ``packs`` table (DDL in ``opencrab/stores/sql_store.py``, added
in #144 for #146 to build on without a DDL migration). This module is the
SINGLE AUTHORITY for "does this pack exist, who owns it, is it visible to
`principal`" -- ``graph.list_packs()`` (a ``GROUP BY`` over
``graph_nodes.properties->>'pack_id'``) is only ever an auxiliary
node-count source now (#143 acceptance criteria: "graph.list_packs()
를 팩 목록의 권위로 쓰는 호출부가 0건").

Function signatures mirror ``opencrab/auth.py``'s: every function takes
``sql`` (a ``SQLStore``) as its first argument and issues its own
short-lived connection/transaction -- no ORM session to thread through
call sites, same as every other ``opencrab.auth`` function.

**``status == 'ready'`` is NOT proof an anchor exists (#170).**
Several operations set ``ready``.
An import can finish without an anchor. A pack that the server creates
starts with a graph anchor node. The server registers a pack directly
with ``ensure_default_pack`` (the default pack) or by
``opencrab packs register``. These registrations need no anchor.
No code anywhere may treat ``status == 'ready'`` as "this
pack's anchor node is in the graph".
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple

from opencrab.common.timefmt import utc_seconds
from opencrab.observability.error_origin import with_log_reason
from opencrab.pack.fork_remap import NODE_ID_COLUMN_LIMIT
from opencrab.stores._pg_data_dir import pack_write

if TYPE_CHECKING:
    from opencrab.auth import Principal

logger = logging.getLogger(__name__)

VISIBILITIES = ("private", "public-read", "public-fork")

PACK_ID_RE = re.compile(r"^[A-Za-z0-9가-힣][A-Za-z0-9가-힣._-]*$")

# Registry lifecycle states (#170). ``ready`` is the
# absorbing state: nothing transitions out of it, and nothing transitions
# back into ``creating``. See ``begin_pack_creation``/``mark_pack_ready``/
# ``mark_pack_partial``/``promote_partial_pack`` for the three transitions
# that exist.
PACK_STATUS_CREATING = "creating"
PACK_STATUS_PARTIAL = "partial"
PACK_STATUS_READY = "ready"
PACK_STATUSES = (PACK_STATUS_CREATING, PACK_STATUS_PARTIAL, PACK_STATUS_READY)

_SELECT_COLS = (
    "pack_id, owner_id, visibility, title, description, forked_from, "
    "is_default, status, created_at, updated_at, ingested_at"
)


def anchor_node_id(pack_id: str) -> str:
    """The graph anchor node id convention for ``pack_id``'s existence.

    팩의 존재 기준이 되는 graph 앵커 노드의 id 규약. ``pack_create`` 와 회수
    작업이 같은 것을 보게 하려고 여기에 둔다.
    """
    return f"dataset:{pack_id}"


# pack_id 길이 예산 (#180, fork.py 의 기존 파생을 그대로 옮긴 것 -- 이 모듈이
# 이미 `anchor_node_id` 를 소유하므로 앵커 접두사 길이의 자연스러운 소유자다).
# 그래프 앵커 노드 id(`anchor_node_id(pack_id)`)가 노드 id 의 상한
# `NODE_ID_COLUMN_LIMIT` 안에 들어야 하고, `_negotiate_pack_id` 의 랜덤 충돌 접미사
# (`-` + 8자리 16진수)까지 감안한, 단순 `len<=256` 보다 더 정확한 상한이다.
PACK_ID_COLUMN_LIMIT = NODE_ID_COLUMN_LIMIT
_PACK_ID_COLLISION_SUFFIX_LEN = 9  # "-" + 8자리 16진수, _negotiate_pack_id 재시도 접미사와 동일
_ANCHOR_PREFIX_LEN = len(anchor_node_id(""))
PACK_ID_BUDGET = PACK_ID_COLUMN_LIMIT - _PACK_ID_COLLISION_SUFFIX_LEN - _ANCHOR_PREFIX_LEN


def validate_pack_id_format(
    pack_id: str, *, max_len: int, over_length_noun: str = "limit"
) -> str | None:
    """새 팩의 pack_id 형식/길이 판정 (#180). None=유효, str=거부 사유.

    호출자는 반드시 이 함수를 어떤 레지스트리 조회(get_pack/begin_pack_creation)
    보다도 먼저 호출한다 -- 형식 판정이 순수 문자열 연산이라 존재 여부를 조회하지
    않고 끝나므로, 거부 응답이 "이 pack_id 를 이미 누가 쓰고 있는지" 를 드러내지
    않는다. 문자 집합(``PACK_ID_RE``)은 영문자, 숫자, 완성형 한글 음절과 '.', '_',
    '-' 이고 첫 글자는 문장 부호가 아니다 -- '/' 를 비롯한 모든 경로 세그먼트 위험
    문자를 원천 배제한다(#149의 REST pack_id 경로변수 후속). 조합형(NFD) 한글은 바꾸지
    않고 거부한다. 바꾸면 요청과 다른 팩이 된다(#1442).

    거부 사유에 받은 pack_id 를 싣지 않는다.

    ``over_length_noun`` 은 길이 초과 메시지의 마지막 단어만 바꾼다 -- 호출자별로
    이미 고정된 문구(예: fork.py 의 "...character budget")를 보존하기 위함이며,
    검증 로직 자체는 호출자와 무관하게 동일하다.
    """
    if not PACK_ID_RE.fullmatch(pack_id) or ".." in pack_id:
        return (
            f"invalid pack_id of {len(pack_id)} characters (expected ASCII letters, digits, "
            "composed (NFC) Hangul syllables, '.', '_', '-' only, starting with a letter, "
            "digit or syllable, without '..')"
        )
    if len(pack_id) > max_len:
        return f"pack_id exceeds the {max_len}-character {over_length_noun}"
    return None


# #148: default-pack id prefix; ``new_default_pack_id`` adds 16 random hex
# digits -- never `default-{user_id}` (that string-convention
# design was rejected: it exposes user_id, couples the pack_id format to the
# user_id format, and can't stop a second process from racing to the same id).
_DEFAULT_PACK_ID_PREFIX = "default-"

# One owner's default-pack lookup, shared by ``find_default_pack`` and
# ``_ensure_default_pack_on``. Both read the same statement, so the check and the
# writer use one query.
_SELECT_DEFAULT_PACK = (
    "SELECT pack_id FROM packs WHERE owner_id = :oid AND is_default = :is_default"
)

# On a pack_id collision, create_pack retries this many random-suffixed
# candidates before giving up (see create_pack).
_MAX_RANDOM_ATTEMPTS = 8


class PackDeletionPendingError(RuntimeError):
    """A pending delete record holds this pack_id. ``_insert_pack`` raises it.

    ``_claim_pack_id`` changes it into "the id is taken", so a creation call
    does not show that a deletion exists (#776, #143 invariant 7).
    """


class PackNotFoundError(LookupError):
    """No such pack -- OR a private pack ``principal`` does not own.

    Those two cases are folded into ONE exception on purpose (#143
    invariant 7, "존재 누출 금지"): a private pack's existence must not be
    observable to anyone but its owner, so "doesn't exist" and "exists but
    you can't see it" have to look identical to every caller.
    """


class PackForbiddenError(PermissionError):
    """Pack exists and is visible to ``principal`` (it's public), but
    ``principal`` isn't its owner. Never raised for a private pack owned
    by someone else -- that's ``PackNotFoundError`` instead (see its
    docstring). Safe to distinguish from "not found" here because the
    pack's existence is already observable (e.g. via ``content_pack_list``)
    to anyone, not just the owner.
    """


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "pack_id": row[0],
        "owner_id": row[1],
        "visibility": row[2],
        "title": row[3],
        "description": row[4],
        "forked_from": row[5],
        # SQLite stores this as 0/1 (INTEGER, no native BOOLEAN type), PG as
        # a real boolean -- normalize both to bool so callers never branch
        # on backend.
        "is_default": bool(row[6]),
        "status": row[7],
        "created_at": str(row[8]) if row[8] is not None else None,
        "updated_at": str(row[9]) if row[9] is not None else None,
        "ingested_at": str(row[10]) if row[10] is not None else None,
    }


def registry_title(row: dict[str, Any]) -> str:
    """The title that the registry row holds, or ``""`` when it holds none (#1119).

    A title equal to the pack id says nothing that the id does not. It counts as no title, so
    the readers go on to the manifest and to the anchor node.
    """
    title = str(row.get("title") or "").strip()
    return "" if title == row["pack_id"] else title


IMPORT_PREFIX = ":import:"


def is_import_tag(value: str | None) -> bool:
    """불러오기 예약 표식만 구별한다. 같은 접두사의 옛 팩 이름도 있다."""
    return bool(value and re.fullmatch(IMPORT_PREFIX + "[0-9a-f]{32}", value))


def fork_source(row: Mapping[str, Any]) -> str | None:
    """The source pack of a fork. The mark of an open import is not one."""
    value = row.get("forked_from")
    # 불러오기는 ready로 바꿀 때 표식을 지운다. 완료 뒤 남은 값은 옛 팩의 실제 이름이다.
    if row.get("status") == PACK_STATUS_READY:
        return value
    return None if is_import_tag(value) else value


def origin_fields(row: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Return the owner flag and the three times that every pack list shows (#504).

    The owner of a fork also gets ``forked_from``, the pack id of the source (#1171). It is only
    the name: the source can be deleted or private now. Another reader does not get it.

    ``ingested_at`` is the last write that put content in. ``updated_at`` is the last change of
    any kind: content in, content out, status, visibility, title or description. The id of the owner is not here,
    because a list also shows public packs of other users.
    """
    is_owner = row["owner_id"] == user_id
    return {
        "is_owner": is_owner,
        "created_at": utc_seconds(row["created_at"]),
        "ingested_at": utc_seconds(row["ingested_at"]),
        "updated_at": utc_seconds(row["updated_at"]),
        **({"forked_from": row["forked_from"]} if is_owner and fork_source(row) else {}),
    }


def _pack_write_statement(sqlite: bool, ingested: bool, same: Iterable[str]) -> str:
    columns = ("updated_at", "ingested_at") if ingested else ("updated_at",)
    if sqlite:
        sets = ", ".join(f"{c} = datetime('now')" for c in columns)
        stale = " OR ".join(f"{c} IS NOT datetime('now')" for c in columns)
    else:
        # now() is the start of the transaction. A transaction that started earlier can get
        # the row later, so the value must not go back.
        sets = ", ".join(f"{c} = GREATEST({c}, now())" for c in columns)
        stale = " OR ".join(
            f"COALESCE(date_trunc('second', {c}) < date_trunc('second', now()), TRUE)" for c in columns
        )
    where = f"pack_id = :pid AND ({stale})"
    for column in same:
        cast = column == "created_at" and not sqlite
        where += f" AND {column} = " + (f"CAST(:{column} AS timestamptz)" if cast else f":{column}")
    return f"UPDATE packs SET {sets} WHERE {where}"


def in_open_unit(sql: Any) -> bool:
    """Does an open unit of work take the next write of this SQL store?"""
    shared, uow = getattr(sql, "shared_file", None), getattr(sql, "_pg_uow", None)
    return bool((shared is not None and shared.in_unit_of_work) or (uow is not None and uow.active))


def record_pack_write(
    sql: Any, pack_id: str, *, ingested: bool, row: dict[str, Any] | None = None,
    fork: tuple[str, str] | None = None, conn: Any = None,
) -> None:
    """Record that content of ``pack_id`` changed (#504). Call it after the store writes succeed.

    ``ingested`` is True for a write that put content in and False for a delete. A second write
    in the same second changes no row.

    - ``conn``: the sqlite3 connection of an open write transaction, for a caller without a SQL store.
    - In an open unit of work the change joins that transaction, and an error propagates.
    - Without a unit, the content is already stored. An error is then only a log line. ``row`` is the
      registry row that authorized the write: if the pack was deleted and made again in between, the
      ``created_at`` differs and the new pack is not changed.
    - ``fork``: the owner and the source pack of an open fork reservation. ``pack.fork`` knows them
      without a read. Only a ``creating`` row of the same fork is changed.
    """
    same: dict[str, Any] = {}
    if row is not None and row["created_at"] is not None:
        same["created_at"] = row["created_at"]
    if fork is not None:
        same.update(owner_id=fork[0], forked_from=fork[1], status=PACK_STATUS_CREATING)
    params = {"pid": pack_id, **same}
    shared = getattr(sql, "shared_file", None)
    if conn is None and shared is not None and shared.in_unit_of_work:
        conn = shared.connection()
    if conn is not None:
        conn.execute(_pack_write_statement(True, ingested, same), params)
        return

    from sqlalchemy import text

    uow = getattr(sql, "_pg_uow", None)
    if uow is not None and uow.active:
        with uow.connection(write=True) as pg_conn:
            pg_conn.execute(text(_pack_write_statement(False, ingested, same)), params)
        return
    try:
        from opencrab.execution._sql import is_sqlite, write_connection

        # PostgreSQL: the content write passed the same check of the data directory (#947).
        with write_connection(sql) if is_sqlite(sql) else pack_write(sql._engine) as own_conn:
            own_conn.execute(text(_pack_write_statement(is_sqlite(sql), ingested, same)), params)
    except Exception as exc:  # noqa: BLE001 -- the content write already succeeded
        logger.warning("pack write time was not recorded: %s", type(exc).__name__)


def get_pack(sql: Any, pack_id: str) -> dict[str, Any] | None:
    """Raw registry lookup by pack_id, UNSCOPED by visibility -- this is
    not access control. Callers that need principal-aware access decide
    with ``assert_writable`` / ``readable_pack_ids`` / ``list_packs_for``
    instead of gating on this return value directly.
    """
    from sqlalchemy import text

    query = f"SELECT {_SELECT_COLS} FROM packs WHERE pack_id = :pid"  # noqa: S608
    shared = getattr(sql, "_shared", None)
    if shared is not None and shared.in_unit_of_work:
        row = shared.connection().execute(query, {"pid": pack_id}).fetchone()
    else:
        uow = getattr(sql, "_pg_uow", None)
        cm = uow.connection() if uow is not None else sql._engine.connect()
        with cm as conn:
            row = conn.execute(text(query), {"pid": pack_id}).fetchone()
    return _row_to_dict(row) if row else None


def _is_pack_id_conflict(exc: Any) -> bool:
    """True only for the pack_id PK/UNIQUE violation ``_insert_pack``'s
    slug-collision retry is meant to swallow. Every other ``IntegrityError``
    (FK, CHECK, NOT NULL, or a form we don't recognise) must be re-raised --
    blindly treating every ``IntegrityError`` as "slug taken" is the bug
    this classifies away from (a FK violation, say, would otherwise be
    silently reported as a collision and retried forever).

    Reads ``exc.orig`` (the driver-native exception DBAPI wraps), not the
    outer SQLAlchemy exception -- the identifying attributes below only
    exist on the driver object.

    - SQLite: ``orig.sqlite_errorname`` is ``SQLITE_CONSTRAINT_PRIMARYKEY``
      or ``SQLITE_CONSTRAINT_UNIQUE`` AND the message names
      ``packs.pack_id`` (so a UNIQUE violation on some other column/table
      isn't misclassified as a pack_id collision).
    - PostgreSQL: ``orig.pgcode == "23505"`` (unique_violation).
    """
    orig = getattr(exc, "orig", None)
    sqlite_errorname = getattr(orig, "sqlite_errorname", None)
    if sqlite_errorname is not None:
        return sqlite_errorname in (
            "SQLITE_CONSTRAINT_PRIMARYKEY",
            "SQLITE_CONSTRAINT_UNIQUE",
        ) and "packs.pack_id" in str(orig)
    pgcode = getattr(orig, "pgcode", None)
    if pgcode is not None:
        return pgcode == "23505"
    return False


def _insert_pack(
    sql: Any,
    pack_id: str,
    owner_id: str,
    title: str | None,
    description: str | None,
    forked_from: str | None,
    *,
    conn: Any = None,
    status: str = PACK_STATUS_READY,
    incarnation: str | None = None,
) -> bool:
    """Attempt one INSERT. True on success, False if pack_id is already
    taken (PK violation). A plain SELECT-then-INSERT would race two
    concurrent ``pack_create`` calls onto the same slug; letting the PK's
    UNIQUE constraint be the single point of truth avoids that TOCTOU
    window entirely.

    Only a pack_id collision (see ``_is_pack_id_conflict``) is swallowed
    into ``False`` -- any other ``IntegrityError`` (FK, CHECK, ...) is
    re-raised rather than misreported as "slug taken".

    ``conn`` (#148): when given, the INSERT runs on that connection instead
    of opening its own ``sql._engine.begin()`` transaction -- lets
    ``ensure_default_pack`` compose this into a caller-supplied transaction
    (e.g. ``create_user``'s single users+packs transaction) instead of
    committing on its own.

    ``status`` (#170) is always named explicitly in the INSERT, never left
    to the column's ``DEFAULT 'ready'``. The default has to stay
    fail-open-shaped for the reverse-migration case (#151: an old source row
    with no ``status`` column resolves to the target's default), which means
    every *production* INSERT must say what it means instead of leaning on
    that default -- see ``tests/test_packs_lifecycle_registry.py``'s INSERT
    contract test.

    ``incarnation`` (#844) is the incarnation the new row gets in a single
    SQLite store with pack incarnations. The caller then knows its own row
    without a second read. Other stores ignore it.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    stmt = text(
        "INSERT INTO packs (pack_id, owner_id, visibility, title, description, "
        "forked_from, status) "
        "VALUES (:pid, :oid, 'private', :title, :desc, :forked, :status)"
    )
    params = {
        "pid": pack_id,
        "oid": owner_id,
        "title": title,
        "desc": description,
        "forked": forked_from,
        "status": status,
    }
    shared = getattr(sql, "shared_file", None)
    if shared is not None:
        marker = shared.connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is not None:
            if conn is not None:
                raise RuntimeError("single SQLite pack creation requires a shared transaction")
            import sqlite3

            from opencrab.stores.sql_store import shared_write_unit

            try:
                with shared_write_unit(sql) as shared_conn:
                    pending = shared_conn.execute(
                        "SELECT 1 FROM pack_delete_operations WHERE pack_id=? AND state='pending'",
                        (pack_id,),
                    ).fetchone()
                    if pending:
                        raise PackDeletionPendingError("pack deletion is pending")
                    if incarnation is None:
                        shared_conn.execute(str(stmt), params)
                    else:
                        shared_conn.execute(
                            "INSERT INTO packs (pack_id, owner_id, visibility, title, description, "
                            "forked_from, status, incarnation) "
                            "VALUES (:pid, :oid, 'private', :title, :desc, :forked, :status, :inc)",
                            {**params, "inc": incarnation},
                        )
                return True
            except sqlite3.IntegrityError as exc:
                if getattr(exc, "sqlite_errorname", None) in (
                    "SQLITE_CONSTRAINT_PRIMARYKEY", "SQLITE_CONSTRAINT_UNIQUE",
                ) and "packs.pack_id" in str(exc):
                    return False
                raise
    try:
        if conn is not None:
            conn.execute(stmt, params)
        else:
            with pack_write(sql._engine) as owned_conn:
                owned_conn.execute(stmt, params)
        return True
    except IntegrityError as exc:
        if _is_pack_id_conflict(exc):
            return False
        raise


_LOADER_RECORD = "the version loader record"


class ContentStores(NamedTuple):
    """The stores that hold pack content under a ``pack_id`` tag. ``vec`` is
    None in a context without a vector store, as in ``OntologyBuilder``."""

    graph: Any
    docs: Any
    vec: Any


def leftover_content(sql: Any, stores: ContentStores, pack_id: str) -> str | None:
    """The first place that still holds rows of ``pack_id``, or None (#920).

    The one list of places that a creation and a fork check before an id gets
    a new owner. Every table that holds a pack tag without a foreign key to the
    registry must be here. The order puts the cheap reads first: a free id can
    read both document tables whole. A read that fails raises.
    """
    if _loader_build_recorded(sql, pack_id):
        return _LOADER_RECORD
    for name, store in (("the graph", stores.graph), ("a vector table", stores.vec),
                        ("the document store", stores.docs)):
        if store is not None and store.has_pack_rows(pack_id):
            return name
    return None


def _loader_build_recorded(sql: Any, pack_id: str) -> bool:
    """Does ``version_loader_builds`` have a build of this id?

    The next owner's loader could be refused by it as stale. An installation
    without versions does not have the table.
    """
    shared = getattr(sql, "shared_file", None)
    query = "SELECT 1 FROM version_loader_builds WHERE pack_id = :pid"
    if shared is not None:
        conn = shared.connection()
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='version_loader_builds'"
        ).fetchone() is not None and conn.execute(query, {"pid": pack_id}).fetchone() is not None
    if sql._is_sqlite:
        return False
    from sqlalchemy import text

    with sql._pg_connection() as conn:
        return conn.execute(
            text("SELECT to_regclass('version_loader_builds')")
        ).scalar_one() is not None and conn.execute(text(query), {"pid": pack_id}).first() is not None


def _negotiate_pack_id(
    sql: Any,
    owner_id: str,
    pack_id: str,
    title: str | None,
    description: str | None,
    forked_from: str | None,
    *,
    status: str,
    incarnation: str | None = None,
    stores: ContentStores | None = None,
) -> str:
    """Shared slug-collision retry for ``create_pack``/``begin_pack_creation``
    (#170) -- both need EXACTLY the same negotiation (see ``create_pack``'s
    docstring for why the retry suffix is random, not sequential), and two
    copies of that loop would be free to drift from each other. The only
    thing that differs between the two callers is the ``status`` the row is
    inserted with.

    An INSERT that raises is reconciled in ``_claim_pack_id`` rather than
    propagated -- see the ``except`` there for why an unknown outcome must not
    be read as "no row".
    """
    for candidate in _pack_id_candidates(pack_id):
        if _claim_pack_id(
            sql, candidate, owner_id, title, description, forked_from, status=status,
            incarnation=incarnation, stores=stores,
        ):
            return candidate
    raise RuntimeError(f"could not allocate a unique pack_id for {pack_id!r}")


def _claim_pack_id(
    sql: Any,
    candidate: str,
    owner_id: str,
    title: str | None,
    description: str | None,
    forked_from: str | None,
    *,
    status: str,
    was_absent: bool | None = None,
    incarnation: str | None = None,
    stores: ContentStores | None = None,
) -> bool:
    """One INSERT attempt for ``candidate``, with the unknown-outcome
    reconciliation. True when the row landed as this owner's, False when the
    id is taken. Shared by ``_negotiate_pack_id`` (one call per
    candidate) and ``reserve_exact_pack_id`` (one call, no suffix).

    ``was_absent`` lets a caller that already read the registry pass that
    reading in. ``None`` reads it here.

    A taken id is not only an id with a registry row (#776). A pending delete
    record holds an id. Content with the id as its tag holds it too, when the
    caller gives ``stores`` (``leftover_content``, #920): without a registry
    row, nobody knows its owner, so a new owner must not get it. A read that
    fails raises before the INSERT, because it does not prove a free id.
    """
    if was_absent is None:
        # Evidence gathered BEFORE the attempt, because afterwards it cannot
        # be. If the INSERT's outcome is lost, the only way to tell "my row
        # landed" from "a row was already sitting here" is to know the id was
        # free a moment ago -- owner and status alone cannot: a row this same
        # owner left behind earlier, in this same status, matches both. See
        # the except below for what adopting one would cost.
        #
        # This is a read-then-write pair, and what keeps it from racing is the
        # same thing that keeps `pack_create`'s identity probe from racing:
        # every `writes=True` MCP handler runs inside `dispatch_tool`'s
        # exclusive `_write_lock()`, so a second creation cannot slip a commit
        # between this read and the insert below. `pack_create` carries that
        # flag, and both halves -- the flag and the lock actually being held
        # around the handler -- are pinned in tests/test_pack_identity_guard.py.
        # The residual is the same one that guard documents and does not
        # solve: a file lock does not span hosts, so a multi-host deployment
        # against one registry can still interleave here. Closing THAT would
        # need per-attempt evidence the row itself carries (a creation token
        # column), which is a schema change, not a tightening of this check.
        #
        # With ``stores``, a registry read that fails raises. The rules below
        # need to know if the row is there.
        was_absent = _row_absent(sql, candidate) if stores is None else get_pack(sql, candidate) is None
    # The content read comes last. For a free id it can read whole tables, so
    # an id that a row or a delete record holds must not reach it: the longer
    # answer would tell the two apart (#776).
    if stores is not None and not was_absent:
        return False
    where = _id_holder(sql, candidate, stores)
    if where == _DELETE_RECORD:
        if was_absent:
            logger.warning(
                "pack_id %r has no registry row but a pending delete record holds it; the "
                "creation treats it as taken.", candidate,
            )
        return False
    if where == _LOADER_RECORD:
        logger.warning(
            "pack_id %r has no registry row but the version loader record has it; the creation treats it as "
            "taken. The plan of 'opencrab packs register PACK_ID' tells if content is left to keep. If not, use "
            "another id, or 'opencrab packs delete PACK_ID --unregistered' on a single SQLite file.", candidate,
        )
        return False
    if where is not None:
        logger.warning(
            "pack_id %r has no registry row but %s has rows with this tag; the creation treats it as "
            "taken. 'opencrab packs register PACK_ID' keeps the rows as a pack of the local user. "
            "'opencrab packs delete PACK_ID --unregistered' deletes them from a single SQLite file.",
            candidate, where,
        )
        return False
    try:
        landed = _insert_pack(
            sql, candidate, owner_id, title, description, forked_from, status=status,
            incarnation=incarnation,
        )
    except PackDeletionPendingError:
        # A delete record came after the read above. The check is before the
        # INSERT, so no row can have landed.
        return False
    except Exception:
        # An INSERT that raises means the OUTCOME is unknown, not that no
        # row exists: a commit can succeed and its acknowledgement still
        # fail. Propagating blind would strand a committed row under an id
        # NOBODY holds -- on a collision `_negotiate_pack_id` chose a random
        # suffix the caller never sees, and while the row is `creating` it
        # is absent from that owner's every listing, so nothing could
        # reach it again.
        #
        # So re-read -- but only trust the answer where the id was free
        # beforehand. Without that, a row the same owner had already left
        # at this id in this same status would answer "ours" and be
        # adopted, and the cost is not a wrong id in a message: the caller
        # would go on to write this creation's anchor and content into
        # that OLD pack, which keeps its old title and description, when
        # it should have negotiated a suffixed slug and got a pack of its
        # own.
        if was_absent and _row_is_ours(sql, candidate, owner_id, status):
            return True
        raise
    return landed


def reserve_exact_pack_id(
    sql: Any,
    owner_id: str,
    pack_id: str,
    title: str | None = None,
    description: str | None = None,
    *,
    stores: ContentStores,
) -> bool:
    """Reserve exactly ``pack_id`` for ``owner_id`` in status ``creating``.

    This function never negotiates a suffix. It returns True when the row
    landed as this owner's. It returns False when the id is occupied: by a
    registry row, by a pending delete record, or by content in ``stores`` that
    carries the id as its tag (#776, #920).

    The function reads the registry before the INSERT. If a row is present,
    or if the read fails, the function returns False and does not try the
    INSERT. Thus a caller can give the same response for an occupied id and
    for an id of another owner. The same ``_write_lock()`` that guards
    ``_claim_pack_id`` keeps this read and the INSERT together.
    """
    if not _row_absent(sql, pack_id):
        return False
    return _claim_pack_id(
        sql,
        pack_id,
        owner_id,
        title,
        description,
        None,
        status=PACK_STATUS_CREATING,
        was_absent=True,
        stores=stores,
    )


_DELETE_RECORD = "a pending delete record"

# The suffixes that one write request already drew (#331). None outside of a request.
_drawn_suffixes: ContextVar[list[str] | None] = ContextVar("drawn_pack_id_suffixes", default=None)


@contextmanager
def same_pack_id_candidates() -> Iterator[None]:
    """All negotiations in this block try the same candidates in the same order (#331).

    A write request embeds the content of a new pack before it takes the lock, and the
    pack id is part of that text. So the reservation must try the id that
    ``free_pack_id`` found.
    """
    token = _drawn_suffixes.set([])
    try:
        yield
    finally:
        _drawn_suffixes.reset(token)


def _pack_id_candidates(pack_id: str) -> Iterator[str]:
    """The requested slug, then random-suffixed retries (see ``create_pack``
    for why the suffix is random rather than sequential)."""
    yield pack_id
    drawn = _drawn_suffixes.get()
    if drawn is None:
        drawn = []
    for number in range(_MAX_RANDOM_ATTEMPTS):
        if number == len(drawn):
            drawn.append(secrets.token_hex(4))
        yield f"{pack_id}-{drawn[number]}"


def free_pack_id(
    sql: Any, pack_id: str, stores: ContentStores | None, *, exact: bool = False
) -> str | None:
    """The id that a reservation of ``pack_id`` would get now (#331). Write nothing.

    ``exact`` is the rule of ``reserve_exact_pack_id``: the requested id or None. The
    answer is a prediction. The reservation makes the same checks again under the lock.
    """
    for candidate in [pack_id] if exact else _pack_id_candidates(pack_id):
        if get_pack(sql, candidate) is None and _id_holder(sql, candidate, stores) is None:
            return candidate
    return None


def _id_holder(sql: Any, candidate: str, stores: ContentStores | None) -> str | None:
    """What holds an id without a registry row, or None."""
    if _deletion_pending(sql, candidate):
        return _DELETE_RECORD
    return leftover_content(sql, stores, candidate) if stores is not None else None


def _deletion_pending(sql: Any, pack_id: str) -> bool:
    """Does a pending delete record hold this id? A single SQLite store keeps
    the record in a table, the other layouts in a journal file."""
    shared = getattr(sql, "shared_file", None)
    if shared is None:
        return _delete_journal_exists(pack_id)
    conn = shared.connection()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
    ).fetchone() is None:
        return False
    return conn.execute(
        "SELECT 1 FROM pack_delete_operations WHERE pack_id=? AND state='pending'", (pack_id,)
    ).fetchone() is not None


def _delete_journal_exists(pack_id: str, data_dir: str | None = None) -> bool:
    """Did ``delete_pack`` start on this pack and not end (#434)?

    The five-file stores keep this record in a file, and
    ``delete_pack(resume=True)`` later deletes all rows of the pack. A single
    SQLite store uses ``_deletion_pending``. Any read error except "no such
    file" propagates.
    """
    from opencrab.locking import write_lock_data_dir
    from opencrab.pack.delete_journal import journal_path

    try:
        journal_path(data_dir or write_lock_data_dir(), pack_id).lstat()
    except FileNotFoundError:
        return False
    return True


def _row_absent(sql: Any, pack_id: str) -> bool:
    """Was this id free just now? ``False`` when a row is there OR when the
    lookup itself failed -- an unreadable registry is not evidence of absence,
    and this value's only job is to license a later claim.
    """
    try:
        return get_pack(sql, pack_id) is None
    except Exception:  # noqa: BLE001 -- no evidence is not evidence of absence
        return False


def _row_is_ours(sql: Any, pack_id: str, owner_id: str, status: str) -> bool:
    """Did the INSERT whose answer we lost actually land as ours?

    Ownership AND status must both match. A row under this id belonging to
    someone else, or carrying a different status, is not the one this call was
    making, and returning it would hand the caller a pack they do not own. A
    re-read that itself fails answers ``False``: still unknown, so the original
    exception stands.
    """
    try:
        row = get_pack(sql, pack_id)
    except Exception:  # noqa: BLE001 -- unknown stays unknown
        return False
    return bool(row and row["owner_id"] == owner_id and row["status"] == status)


def create_pack(
    sql: Any,
    owner_id: str,
    pack_id: str,
    title: str | None = None,
    description: str | None = None,
    forked_from: str | None = None,
) -> str:
    """Insert a new pack registry row owned by ``owner_id``, immediately
    ``ready``. Returns the pack_id actually assigned -- which may differ
    from the requested ``pack_id``.

    For registering an ALREADY-COMPLETE pack that has no lifecycle to run
    (for example, the default pack): there is no anchor to
    wait for, so the row is ``ready`` from the moment it exists. A pack
    that needs to run the ``creating`` -> ``ready``/``partial`` lifecycle
    (anything with a graph anchor to land first) uses ``begin_pack_creation``
    instead.

    When ``pack_id`` is already taken (by anyone, including another user),
    this quietly appends a random 8-hex-char suffix and retries rather than
    erroring (#143 invariant 7: an error naming "already exists" would tell
    the caller someone else already holds that exact slug -- see
    ``pack_create`` in ``opencrab/mcp/tools/pack.py`` for the caller side of
    this contract, and pack_id format is never changed, only suffixed). A
    sequential ``-2``, ``-3``, ... suffix would leak a second bit beyond
    "a collision happened" -- how many others are already using this
    exact slug -- so every retry after the first collision draws an
    independent random suffix instead. Gives up after
    ``_MAX_RANDOM_ATTEMPTS`` tries (collisions across 8 independent
    32-bit-space draws is not a real-world flood, only a stuck RNG or a
    saturated keyspace) and raises ``RuntimeError`` rather than looping
    forever -- no row is left behind by a failed call.
    """
    return _negotiate_pack_id(
        sql, owner_id, pack_id, title, description, forked_from, status=PACK_STATUS_READY
    )


def begin_pack_creation(
    sql: Any,
    owner_id: str,
    pack_id: str,
    title: str | None = None,
    description: str | None = None,
    forked_from: str | None = None,
    *,
    incarnation: str | None = None,
    stores: ContentStores | None = None,
) -> str:
    """Reserve a pack_id in ``status='creating'`` -- the start of the
    two-phase creation lifecycle (#170): the slug is
    claimed here, before the caller has written the pack's graph anchor and
    its first content (#939).
    Until that load ends and the row is promoted (``mark_pack_ready``) or
    the attempt is given up on (``mark_pack_partial``), the row is invisible
    to every read path (``readable_pack_ids``/``list_packs_for`` filter on
    ``status = 'ready'``). It is also unwritable by default --
    ``write_gate.authorize``'s default ``allowed_statuses`` excludes
    ``creating`` -- with three opt-in exceptions: the pack's own anchor
    write; for a row this function reserved ON BEHALF OF A FORK
    (``forked_from`` set, see ``pack.fork``), that fork's bulk content
    copy through ``write_gate.authorize_fork_copy``; and for every other
    row, the creation's first content load through
    ``write_gate.authorize_create_load`` (#939).

    Same slug negotiation as ``create_pack`` (see its docstring) -- this is
    the ``status='creating'`` sibling of that call, for a pack whose
    completeness isn't known yet.

    ``incarnation`` (#844): in a single SQLite store with pack incarnations,
    the row gets this value in the same transaction as the INSERT. A fork
    names it on every later change, so it never acts on a row that another
    actor made under the same pack_id.

    ``stores`` (#776, #920): the negotiation also skips an id that content
    still carries as its tag. Without it, only the registry decides, and the
    caller must call ``leftover_content`` itself. ``pack.fork`` does that in
    its step 11.
    """
    return _negotiate_pack_id(
        sql, owner_id, pack_id, title, description, forked_from, status=PACK_STATUS_CREATING,
        incarnation=incarnation, stores=stores,
    )


def continues_creations(sql: Any) -> bool:
    """Can a new request continue an unfinished creation in this registry (#939)?

    True only for SQLite. Its registry is in the data directory of the write
    lock, so under that lock no other creation is running. A PostgreSQL
    registry accepts writes from one data directory (#947), but a copy of that
    directory has the same identifier and its own lock. To continue there
    could publish a pack that another live creation still fills.
    """
    return bool(getattr(sql, "_is_sqlite", False))


def find_interrupted_creation(
    sql: Any,
    owner_id: str,
    pack_id: str,
    *,
    same_load: Callable[[str], bool],
    title: str | None = None,
    description: str | None = None,
) -> dict[str, Any] | None:
    """``owner_id``'s ``creating`` row that a new creation request continues, or None (#939).

    A process that ends during the content load leaves such a row. No read
    path shows it, and its nodes keep their global ids. Without this function,
    a retry would make a second pack and get an identity conflict for each
    node that the first attempt stored.

    Without ``title``, only the row under exactly ``pack_id`` matches
    (``pack_ingest`` with ``create_if_missing``). With ``title``, the row must
    also have this title and ``description``, and its id can be ``pack_id``
    with the collision suffix of ``_pack_id_candidates`` (``pack_create``).
    The row under exactly ``pack_id`` comes first, then the oldest one.

    ``same_load(pack_id)`` tells if all content that the pack holds is also in
    the new request. The registry does not record what the first request sent,
    so the title and the id alone cannot tell a retry from a different
    creation. A pack with other content is never continued: the new request
    would publish an incomplete pack.

    A row of a fork, a ``partial`` row, and a row whose deletion started and
    did not end never match. A check that fails gives None: the caller then
    reserves an id, and that step reports the failure.

    The caller must hold the deployment write lock before it acts on the answer.
    Under that lock, a ``creating`` row belongs to an attempt that ended: every
    creation runs in one ``dispatch_tool`` call that holds the same lock. A plan
    (#331) asks without the lock and only embeds; the tool asks again. Where that does not
    hold, the result is always None (``continues_creations``).
    """
    if not continues_creations(sql):
        return None
    suffixed = re.compile(re.escape(pack_id) + r"-[0-9a-f]{8}")
    try:
        rows = [
            row for row in list_incomplete_packs(sql)
            if row["status"] == PACK_STATUS_CREATING
            and row["owner_id"] == owner_id
            and not row.get("forked_from")
            and (
                row["pack_id"] == pack_id
                if title is None
                else (row["title"] or "", row["description"] or "") == (title, description or "")
                and (row["pack_id"] == pack_id or suffixed.fullmatch(row["pack_id"]))
            )
        ]
        rows.sort(key=lambda r: (r["pack_id"] != pack_id, str(r["created_at"]), r["pack_id"]))
        for row in rows:
            if (
                not _deletion_pending(sql, row["pack_id"])
                and not _delete_journal_exists(row["pack_id"])
                and same_load(row["pack_id"])
            ):
                return row
    except Exception:  # noqa: BLE001 -- see docstring
        logger.warning("could not check the unfinished packs of a creation request", exc_info=True)
        return None
    if rows:
        logger.warning(
            "%d unfinished pack(s) have the requested id, but this request does not continue them: "
            "their deletion started, or they hold other content", len(rows),
        )
    return None


def _ensure_default_pack_shared(sql: Any, owner_id: str, conn: Any) -> str:
    import sqlite3

    row = conn.execute(
        "SELECT pack_id, incarnation FROM packs WHERE owner_id=? AND is_default=1", (owner_id,)
    ).fetchone()
    if row is not None:
        if not row[1]:
            raise RuntimeError("pack incarnation is missing")
        sql.shared_file.validate_pack_writes({row[0]: row[1]})
        return row[0]
    for _ in range(_MAX_RANDOM_ATTEMPTS):
        candidate = new_default_pack_id()
        if conn.execute(
            "SELECT 1 FROM pack_delete_operations WHERE pack_id=? AND state='pending'", (candidate,)
        ).fetchone():
            raise RuntimeError("pack deletion is pending")
        try:
            conn.execute(
                "INSERT INTO packs (pack_id, owner_id, visibility, title, is_default, status) "
                "VALUES (?, ?, 'private', 'Default pack', 1, 'ready')", (candidate, owner_id),
            )
        except sqlite3.IntegrityError as exc:
            if getattr(exc, "sqlite_errorname", None) in (
                "SQLITE_CONSTRAINT_PRIMARYKEY", "SQLITE_CONSTRAINT_UNIQUE",
            ) and "packs.pack_id" in str(exc):
                continue
            raise
        return candidate
    reason = "could not allocate a unique default pack_id"
    raise with_log_reason(RuntimeError(f"{reason} for owner {owner_id!r}"), reason)


def ensure_default_pack(sql: Any, owner_id: str, *, conn: Any = None) -> str:
    """Return ``owner_id``'s default pack (``is_default=TRUE/1``), creating
    it on first call. Idempotent: every subsequent call for the same
    ``owner_id`` returns the same pack_id without inserting anything.

    This is the ONLY way a pack gets ``is_default=TRUE`` -- the id is never
    a string convention like ``default-{user_id}`` (rejected design: leaks
    user_id, couples the pack_id format to the user_id format, and can't
    stop two processes from racing to the same id). Instead the id is a
    random ``default-{16 hex}`` slug (see ``new_default_pack_id``), and
    uniqueness-per-owner is enforced by
    ``idx_packs_one_default`` (the partial unique index migrated in
    ``sql_store.py``), not by anything in this function.

    Registered ``status='ready'`` immediately (#170): the default pack has
    no anchor-node lifecycle to run -- it is not a pack a caller "finishes
    creating", it is the account's always-there pack -- so ``ready`` here
    means only "visible and writable", not "this pack's anchor landed in
    the graph" (see module docstring).

    ``conn`` (#148): when given (e.g. by ``opencrab.auth.create_user``, which
    must create the user row and its default pack in ONE transaction because
    ``packs.owner_id`` FK-references ``users.user_id``), this runs on that
    connection and does not open or commit its own transaction -- the caller
    owns the commit/rollback. When omitted, this opens its own
    ``sql._engine.begin()`` transaction.
    """
    shared = getattr(sql, "shared_file", None)
    if shared is not None:
        marker = shared.connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is not None:
            if conn is not None:
                if not shared.in_unit_of_work or conn is not shared.connection():
                    raise RuntimeError("single SQLite default pack requires a shared transaction")
                with shared.unit_of_work() as shared_conn:
                    return _ensure_default_pack_shared(sql, owner_id, shared_conn)
            from opencrab.stores.sql_store import shared_write_unit

            with shared_write_unit(sql) as shared_conn:
                return _ensure_default_pack_shared(sql, owner_id, shared_conn)
    if conn is not None:
        return _ensure_default_pack_on(sql, owner_id, conn)
    with sql._engine.begin() as owned_conn:
        return _ensure_default_pack_on(sql, owner_id, owned_conn)


def new_default_pack_id() -> str:
    """A fresh random default-pack id (``default-`` + 16 hex digits)."""
    return f"{_DEFAULT_PACK_ID_PREFIX}{secrets.token_hex(8)}"


def find_default_pack(sql: Any, owner_id: str) -> str | None:
    """``owner_id``'s default pack_id, or ``None`` when it has none yet.

    This function runs the same SELECT as ``ensure_default_pack`` and never
    inserts.
    ``None`` means that the owner had no default pack at the time of the read.
    """
    from sqlalchemy import text

    with sql._engine.connect() as conn:
        row = conn.execute(
            text(_SELECT_DEFAULT_PACK), {"oid": owner_id, "is_default": True}
        ).fetchone()
    return row[0] if row is not None else None


def _ensure_default_pack_on(sql: Any, owner_id: str, conn: Any) -> str:
    """``ensure_default_pack``'s body, given an already-open ``conn``."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    select_existing = text(_SELECT_DEFAULT_PACK)
    # A Python bool binds correctly on both drivers here: pysqlite treats
    # bool as an int subclass (True -> 1) against the INTEGER column, and
    # psycopg binds it to a real boolean -- no per-dialect branch needed for
    # this parameterized comparison (unlike the INSERT/ON CONFLICT text
    # below, which is NOT parameterized because its literal spelling must
    # match the partial index's predicate character-for-character).
    row = conn.execute(select_existing, {"oid": owner_id, "is_default": True}).fetchone()
    if row is not None:
        return row[0]

    # Measured (#148 round-5 verification): "ON CONFLICT (owner_id) WHERE
    # is_default" (the shorthand PostgreSQL/SQLite upsert examples usually
    # show) fails with "ON CONFLICT clause does not match any PRIMARY KEY or
    # UNIQUE constraint" -- only the fully-spelled `= 1` / `= TRUE` predicate,
    # matching idx_packs_one_default's own DDL text, is accepted as the
    # arbiter. Keep these two predicates in sync if either ever changes.
    if sql._is_sqlite:
        insert_default = text(
            "INSERT INTO packs (pack_id, owner_id, visibility, title, is_default, status) "
            "VALUES (:pid, :oid, 'private', :title, 1, 'ready') "
            "ON CONFLICT (owner_id) WHERE is_default = 1 DO NOTHING"
        )
    else:
        insert_default = text(
            "INSERT INTO packs (pack_id, owner_id, visibility, title, is_default, status) "
            "VALUES (:pid, :oid, 'private', :title, TRUE, 'ready') "
            "ON CONFLICT (owner_id) WHERE is_default = TRUE DO NOTHING"
        )

    for _ in range(_MAX_RANDOM_ATTEMPTS):
        candidate = new_default_pack_id()
        try:
            # Measured (#148 round-5 verification): a pack_id PK collision on
            # this INSERT surfaces as an IntegrityError, NOT rowcount 0 --
            # the targeted ON CONFLICT arbiter above is idx_packs_one_default
            # (owner_id), so it only absorbs an owner_id conflict; a pack_id
            # collision (this random candidate happening to match some
            # unrelated existing pack) isn't that arbiter's conflict to
            # swallow. Without begin_nested()'s SAVEPOINT, that IntegrityError
            # would abort the WHOLE outer transaction on PostgreSQL (not just
            # this statement), taking down anything else conn is doing (e.g.
            # create_user's users INSERT).
            with conn.begin_nested():
                result = conn.execute(
                    insert_default, {"pid": candidate, "oid": owner_id, "title": "Default pack"}
                )
        except IntegrityError as exc:
            if _is_pack_id_conflict(exc):
                continue
            raise
        if result.rowcount > 0:
            return candidate
        # rowcount 0: the ON CONFLICT DO NOTHING fired, meaning another
        # process/thread already holds owner_id's default pack -- go read it.
        row = conn.execute(select_existing, {"oid": owner_id, "is_default": True}).fetchone()
        assert row is not None  # the DO NOTHING branch means one must exist
        return row[0]
    reason = "could not allocate a unique default pack_id"
    raise with_log_reason(RuntimeError(f"{reason} for owner {owner_id!r}"), reason)


def resolve_write_pack(
    sql: Any,
    principal: Principal,
    requested: str | None,
    *,
    admit: Callable[[str], None] | None = None,
) -> str:
    """The pack_id a write should target: ``requested`` if the caller named
    one, else ``principal``'s default pack.

    Authorization is NOT this function's job -- a caller-supplied
    ``requested`` is returned as-is, and it's on the caller to run it through
    ``assert_writable`` (this keeps ``resolve_write_pack`` usable in read
    paths too, where "may I write here" doesn't apply). This exists so no
    write path can leave ``pack_id`` unset: every write lands in a pack, one
    way or another (see module docstring / #143 "팩 없는 쓰기 경로를 남기지
    않는다").

    ``admit`` (#661) is the caller's read-only check of the write it is about
    to make. This function INSERTS the registry row of a default pack that
    does not exist yet, so a write that fails afterwards leaves that row.
    When the caller has no default pack, ``admit`` runs first with a random id
    of the shape the new pack will get (no client value can equal it). If
    ``admit`` raises, the function creates nothing. The function does not call
    ``admit`` when the caller passes ``requested`` or when the default pack
    exists, because neither case creates a row. ``admit`` must not write.
    """
    if requested:
        return requested
    if admit is not None and find_default_pack(sql, principal.user_id) is None:
        admit(new_default_pack_id())
    return ensure_default_pack(sql, principal.user_id)


def _guarded_pack_change(
    sql: Any, pack_id: str, statement: str, params: dict[str, Any], *, incarnation: str | None = None,
) -> bool | None:
    """Run one registry change in a single SQLite unit after the pack incarnation check.

    Returns None outside the supported single SQLite schema; the caller then uses its own engine path.
    With incarnation, a row of a different incarnation is not changed and the result is False. A
    fork pins the incarnation of its reservation so it never changes a pack recreated under the same name
    (#844).
    """
    shared = getattr(sql, "shared_file", None)
    if shared is None:
        return None
    conn = shared.connection()
    marker = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
    ).fetchone()
    if marker is None:
        return None
    from opencrab.stores.sql_store import shared_write_unit

    with shared_write_unit(sql) as conn:
        row = conn.execute("SELECT incarnation FROM packs WHERE pack_id = ?", (pack_id,)).fetchone()
        if row is None:
            return False
        if not row[0]:
            raise RuntimeError("pack incarnation is missing")
        if incarnation is not None and row[0] != incarnation:
            return False
        shared.validate_pack_writes({pack_id: row[0]})
        return conn.execute(statement, params).rowcount > 0


def delete_pack_row(
    sql: Any,
    pack_id: str,
    owner_id: str,
    *,
    only_status: tuple[str, ...] | None = None,
    incarnation: str | None = None,
) -> bool:
    """Delete ONE row from the ``packs`` registry table -- ``pack_id`` AND
    ``owner_id`` must both match (an owner can only ever remove their own
    row; this is not a general admin delete). Returns True iff a row was
    actually removed.

    Registry row only -- does NOT touch any graph/doc/sql/vector content
    tagged with this pack_id. It is the compensating delete of a
    ``creating`` row that the same call reserved, BEFORE that call writes
    any content (#170). ``pack_create`` and
    ``pack_ingest(create_if_missing=True)`` use it for an anchor identity
    conflict. ``pack_fork`` uses it when a check before its first write
    rejects the fork. There, "no content exists" is
    proven by control flow, not by a probe. After the first writer call,
    a pack whose anchor cannot be confirmed is demoted with
    ``mark_pack_partial`` instead -- never deleted. (Failures past a
    CONFIRMED anchor -- an optional store rejecting it, or per-item ingest
    errors -- do not keep the row from ``ready`` and are reported only in the
    tool response; see ``pack_create``'s docstring for that distinction.)
    ``opencrab.pack.load.delete_pack`` is the separate operator function
    that removes the content too.

    ``only_status`` (#170): when given, the DELETE only matches rows whose
    ``status`` is in this set -- ``AND status IN (...)``. Callers that
    delete the ``creating`` row they themselves just reserved pass
    ``('creating',)`` so a state change that raced in underneath them
    (e.g. an operator's ``--promote``) is never clobbered by a stale
    compensating delete. Omitted (``None``) keeps the old status-blind
    behaviour.
    """
    from sqlalchemy import text

    where = "pack_id = :pid AND owner_id = :oid"
    params: dict[str, Any] = {"pid": pack_id, "oid": owner_id}
    if only_status is not None:
        placeholders = ", ".join(f":st{i}" for i in range(len(only_status)))
        where += f" AND status IN ({placeholders})"
        for i, st in enumerate(only_status):
            params[f"st{i}"] = st

    guarded = _guarded_pack_change(
        sql, pack_id, f"DELETE FROM packs WHERE {where}", params, incarnation=incarnation,
    )
    if guarded is not None:
        return guarded
    with pack_write(sql._engine) as conn:
        result = conn.execute(
            text(f"DELETE FROM packs WHERE {where}"),  # noqa: S608 -- where is a fixed shape, values are bound
            params,
        )
        return result.rowcount > 0


def set_pack_texts(sql: Any, principal: Principal, pack_id: str, changes: dict[str, str]) -> None:
    """Change ``title``, ``description`` or both of one ready pack that ``principal`` owns (#1119).

    ``pack.register.set_title`` holds ``write.lock``. ``ingested_at`` stays, because no content changed.
    """
    from sqlalchemy import text

    from opencrab.execution._sql import is_sqlite, now_expr, write_connection

    sets = ", ".join(f"{column} = :{column}" for column in ("title", "description") if column in changes)
    statement = (
        f"UPDATE packs SET {sets}, updated_at = {now_expr(sql)} "  # noqa: S608
        "WHERE pack_id = :pid AND owner_id = :oid AND status = 'ready'"
    )
    with write_connection(sql) if is_sqlite(sql) else pack_write(sql._engine) as conn:
        changed = conn.execute(text(statement), {**changes, "pid": pack_id, "oid": principal.user_id})
        if changed.rowcount != 1:
            raise PackNotFoundError(pack_id)


def mark_pack_ready(sql: Any, pack_id: str, owner_id: str, *, incarnation: str | None = None) -> bool:
    """``creating`` -> ``ready``. Returns True iff a row actually
    transitioned.

    The WHERE clause pins the FROM state (``status = 'creating'``) as well
    as the TO state -- not just ``pack_id``/``owner_id`` -- so this can never
    silently re-promote a row a concurrent ``mark_pack_partial`` (or an
    operator's manual demotion) already moved out of ``creating``. That is
    enforced by the predicate, not by caller discipline: a caller that races
    this against another transition gets ``False``, not a corrupted state.
    """
    from sqlalchemy import text

    from opencrab.execution._sql import now_expr

    statement = (
        f"UPDATE packs SET status = 'ready', updated_at = {now_expr(sql)} "
        "WHERE pack_id = :pid AND owner_id = :oid AND status = 'creating'"
    )
    guarded = _guarded_pack_change(
        sql, pack_id, statement, {"pid": pack_id, "oid": owner_id}, incarnation=incarnation,
    )
    if guarded is not None:
        return guarded
    with pack_write(sql._engine) as conn:
        result = conn.execute(
            text(statement),
            {"pid": pack_id, "oid": owner_id},
        )
        return result.rowcount > 0


def mark_pack_partial(sql: Any, pack_id: str, owner_id: str, *, incarnation: str | None = None) -> bool:
    """``creating`` -> ``partial``. Returns True iff a row actually
    transitioned.

    Same reasoning as ``mark_pack_ready``: the WHERE clause requires
    ``status = 'creating'`` so an already-``ready`` row can never be
    demoted by this call -- a stale/late compensating call landing after
    the pack already finished successfully is a no-op, not a regression.
    """
    from sqlalchemy import text

    from opencrab.execution._sql import now_expr

    statement = (
        f"UPDATE packs SET status = 'partial', updated_at = {now_expr(sql)} "
        "WHERE pack_id = :pid AND owner_id = :oid AND status = 'creating'"
    )
    guarded = _guarded_pack_change(
        sql, pack_id, statement, {"pid": pack_id, "oid": owner_id}, incarnation=incarnation,
    )
    if guarded is not None:
        return guarded
    with pack_write(sql._engine) as conn:
        result = conn.execute(
            text(statement),
            {"pid": pack_id, "oid": owner_id},
        )
        return result.rowcount > 0


# #201 §4-F fix 2: the reason string `promote_partial_pack` raises for a
# forked `partial` row, and (fix 3) the SAME string `repair_incomplete_packs`
# plans its `--promote` rejection with -- one constant so the two call sites
# (an operator calling this function directly, and the dry-run/apply planner
# in lifecycle.py) can never drift apart and print two different reasons for
# the same refusal.
FORKED_PARTIAL_PROMOTE_REFUSAL = (
    "forked partial rows cannot be promoted; use delete_pack + re-fork"
)


def promote_partial_pack(sql: Any, pack_id: str, owner_id: str) -> bool:
    """``partial`` -> ``ready``. Returns True iff a row actually
    transitioned.

    Operator-explicit-action only (the ``packs repair-registry --promote``
    CLI path) -- the CALLER must confirm the graph anchor positively exists
    for this pack before calling this. This function only performs the
    status flip; it does not (and cannot, from here) verify the anchor.
    The anchor does not prove that the content is complete: ``pack_create``
    writes it before the content (#939). The operator accepts that when they
    name the pack, and the owner can then send the missing items again with
    ``pack_ingest``. A fork has no such second step, so it is refused below.

    Same WHERE-pins-the-FROM-state reasoning as the other two transitions:
    ``status = 'partial'`` means a ``creating`` row can never be
    accidentally promoted by this call -- only a row someone already gave
    up on.

    **A forked partial row is refused outright, by raising ``ValueError``
    (#201 §4-F fix 2).** ``pack_fork`` reserves its destination as
    ``creating``, lands the graph anchor FIRST, and only then copies
    content -- so the anchor-probe evidence a caller is expected to have
    confirmed before calling this function is vacuous for a fork: an
    INCOMPLETE fork copy has a present anchor exactly as often as a
    complete one does. There is no positive completeness check available
    from here either -- that would mean re-running the fork's own H4
    post-copy verification, which needs the source pack_id and the
    id-remap salt, and neither survives outside the ``pack_fork`` call that
    generated them. So this never guesses; it refuses.

    This is a hard ``ValueError``, not a quiet ``False``, on purpose: the
    WHERE clause below could instead be narrowed to
    ``AND (forked_from IS NULL)`` and the effect on THIS function's return
    value would look the same (no row transitions). But
    ``repair_incomplete_packs``'s own fallback path already has a generic
    reason for "no row transitioned" ("--promote requires a partial row
    owned by the same owner"), which says nothing about ``forked_from`` and
    would mislead an operator staring at a promotion that silently no-opped.
    Raising with an explicit, named reason -- reused verbatim by
    ``repair_incomplete_packs``'s own ``--promote`` planning branch via
    :data:`FORKED_PARTIAL_PROMOTE_REFUSAL` -- means every caller either gets
    the real reason or never reaches this function in the first place.

    Recovery for a failed fork is NOT promotion: an operator removes the
    stranded content with ops ``delete_pack`` and the caller re-forks. See
    ``repair_incomplete_packs``'s docstring for that procedure's exact
    limits. 다섯 파일과 PG에서는 삭제 뒤 등록부 행이 남아 같은 이름을 차지한다.
    지원 단일 SQLite의 원자 삭제는 등록부와 세대도 함께 끝낸다.
    The age threshold must exceed the expected duration of a healthy fork.
    """
    row = get_pack(sql, pack_id)
    if (
        row is not None
        and row["owner_id"] == owner_id
        and row["status"] == PACK_STATUS_PARTIAL
        and row.get("forked_from")
    ):
        raise ValueError(FORKED_PARTIAL_PROMOTE_REFUSAL)

    from sqlalchemy import text

    from opencrab.execution._sql import now_expr

    statement = (
        f"UPDATE packs SET status = 'ready', updated_at = {now_expr(sql)} "
        "WHERE pack_id = :pid AND owner_id = :oid AND status = 'partial'"
    )
    guarded = _guarded_pack_change(sql, pack_id, statement, {"pid": pack_id, "oid": owner_id})
    if guarded is not None:
        return guarded
    with pack_write(sql._engine) as conn:
        result = conn.execute(
            text(statement),
            {"pid": pack_id, "oid": owner_id},
        )
        return result.rowcount > 0


def list_incomplete_packs(sql: Any) -> list[dict[str, Any]]:
    """Every registry row whose ``status`` is not ``ready`` -- the
    ``packs repair-registry`` CLI's candidate set. Unscoped by owner (this
    is an operator tool, not a principal-facing read path) and expected to
    be structurally tiny: a healthy deployment never accumulates more than
    a handful of ``creating``/``partial`` rows at once.
    """
    from sqlalchemy import text

    with sql._engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT {_SELECT_COLS} FROM packs WHERE status <> 'ready'")  # noqa: S608
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


READABLE_PACK = "status = 'ready' AND (owner_id = :uid OR visibility != 'private')"


def readable_pack_ids(sql: Any, principal: Principal) -> set[str]:
    """``{status = 'ready'} ∩ ({owner_id = principal} ∪ {visibility != 'private'})``
    (#143 invariant 3, narrowed by #170). Always a concrete set -- there is
    no way to call this and get back "everything, unfiltered"; that state
    must be unrepresentable.

    The parentheses around the owner/visibility disjunction are load-bearing,
    not stylistic: SQL's ``AND`` binds tighter than ``OR``, so
    ``status = 'ready' AND owner_id = :uid OR visibility != 'private'``
    (no parens) would parse as
    ``(status = 'ready' AND owner_id = :uid) OR (visibility != 'private')``
    -- every public pack leaking through regardless of its status, a
    fail-open hole in exactly the row class (``creating``/``partial``) this
    filter exists to hide.
    """
    from sqlalchemy import text

    with sql._engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT pack_id FROM packs "
                f"WHERE {READABLE_PACK}"
            ),
            {"uid": principal.user_id},
        ).fetchall()
    return {r[0] for r in rows}


def list_packs_for(sql: Any, principal: Principal) -> list[dict[str, Any]]:
    """Full registry rows readable by ``principal`` -- same predicate as
    ``readable_pack_ids``, kept as one query instead of N ``get_pack``
    round-trips.

    See ``readable_pack_ids`` for why the parentheses around the
    owner/visibility disjunction are load-bearing (operator precedence,
    not style).
    """
    from sqlalchemy import text

    with sql._engine.connect() as conn:
        rows = conn.execute(
            text(
                f"SELECT {_SELECT_COLS} FROM packs "  # noqa: S608
                f"WHERE {READABLE_PACK}"
            ),
            {"uid": principal.user_id},
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def assert_writable(
    sql: Any,
    principal: Principal,
    pack_id: str,
    *,
    allowed_statuses: tuple[str, ...] = (PACK_STATUS_READY,),
    snapshot: Any = None,
) -> dict[str, Any]:
    """Raise unless ``principal`` owns ``pack_id`` AND its ``status`` is one
    of ``allowed_statuses``. Returns the pack row on success (saves the
    caller a second ``get_pack`` call).

    The status check runs FIRST -- immediately after the ``pack is None``
    check, before the owner/visibility branches -- and on failure raises
    ``PackNotFoundError`` regardless of ownership (#170). An
    incomplete pack (``creating``/``partial``) must be unobservable, full
    stop: if it instead raised ``PackForbiddenError`` for a non-owner it
    would confirm the pack's existence to someone who has no business
    knowing a slug is in use (#143 invariant 7, "존재 누출 금지" -- the same
    invariant that already folds "no such row" and "someone else's private
    row" into one exception below).

    ``allowed_statuses`` is a set, not a boolean flag, because the paths
    that need anything other than the default are narrow and few. Three use
    ``('creating',)``: the pack's own anchor write (see
    ``OntologyBuilder.add_node``'s ``pack_anchor`` parameter), a fork's
    bulk content copy (see ``write_gate.authorize_fork_copy``, which
    additionally requires the row to carry ``forked_from``, so it reaches
    only rows a fork reserved), and the first content load of a creation
    (see ``write_gate.authorize_create_load``, for every other row). Keep
    that list in step with ``write_gate.authorize``'s own docstring; they
    describe the same openings and must not drift apart. A boolean
    "allow incomplete too" would also open the door for ``partial``, which
    must stay closed to every writer including the owner. The one exception
    is deletion: ``write_gate.authorize_delete`` admits the OWNER of a
    ``creating``/``partial`` pack so the operator can reclaim its residue (#434);
    a non-owner still gets ``PackNotFoundError`` for any incomplete pack.

    - No such row, OR its status is not in ``allowed_statuses``, OR it is a
      private row owned by someone else -> ``PackNotFoundError``. All three
      must be indistinguishable to the caller (#143 invariant 7).
    - A ``ready``-eligible visible (public-read/public-fork) row owned by
      someone else -> ``PackForbiddenError``. Safe to distinguish from "not
      found" because the pack's existence is already observable to anyone
      (it shows up in ``content_pack_list``, which only ever lists ``ready``
      rows).
    - Owned by ``principal`` (any visibility) and status-eligible -> returns
      the row.
    """
    if snapshot is None:
        pack = get_pack(sql, pack_id)
    else:
        # SQLite 판본 조회는 인가와 판본 상태를 같은 스냅숏에서 읽는다.
        row = snapshot.execute(f"SELECT {_SELECT_COLS} FROM main.packs WHERE pack_id = ?",  # noqa: S608
                               (pack_id,)).fetchone()
        pack = _row_to_dict(row) if row else None
    if pack is None:
        raise PackNotFoundError(pack_id)
    if pack["status"] not in allowed_statuses:
        raise PackNotFoundError(pack_id)
    if pack["owner_id"] == principal.user_id:
        return pack
    if pack["visibility"] == "private":
        raise PackNotFoundError(pack_id)
    raise PackForbiddenError(pack_id)


def set_visibility(sql: Any, principal: Principal, pack_id: str, visibility: str) -> dict[str, Any]:
    """Owner-only. Returns the updated row.

    Raises ``ValueError`` for an unrecognised ``visibility`` -- checked
    BEFORE the ownership lookup so a typo'd value fails the same way
    regardless of who is calling (no existence/ownership signal leaks
    through a validation-order side channel).
    """
    if visibility not in VISIBILITIES:
        raise ValueError(f"invalid visibility {visibility!r}; must be one of {VISIBILITIES}")
    assert_writable(sql, principal, pack_id)
    shared = getattr(sql, "shared_file", None)
    if shared is not None:
        marker = shared.connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is not None:
            from opencrab.stores.sql_store import shared_write_unit

            with shared_write_unit(sql) as conn:
                assert_writable(sql, principal, pack_id)
                row = conn.execute("SELECT incarnation FROM packs WHERE pack_id=?", (pack_id,)).fetchone()
                if row is None or not row[0]:
                    raise RuntimeError("pack incarnation is missing")
                shared.validate_pack_writes({pack_id: row[0]})
                conn.execute(
                    "UPDATE packs SET visibility=?, updated_at=datetime('now') WHERE pack_id=?",
                    (visibility, pack_id),
                )
                pack = get_pack(sql, pack_id)
                assert pack is not None
                return pack

    from sqlalchemy import text

    from opencrab.execution._sql import now_expr

    with pack_write(sql._engine) as conn:
        conn.execute(
            text(
                f"UPDATE packs SET visibility = :vis, updated_at = {now_expr(sql)} "
                "WHERE pack_id = :pid"
            ),
            {"vis": visibility, "pid": pack_id},
        )
    pack = get_pack(sql, pack_id)
    assert pack is not None  # just wrote it inside this same function
    return pack


def same_pack_source(docs: Any, source_id: str, pack_name: str) -> bool:
    """Return whether `source_id` names this pack's authoritative source."""
    return same_pack_source_record(docs, source_id, pack_name) is not None


def same_pack_source_record(docs: Any, source_id: str, pack_name: str) -> dict[str, Any] | None:
    """Return this pack's authoritative source, if present.

    This mirrors `_doc_owner_pred`: a non-empty string `pack_id` is the
    owner. Only missing/null/false/numeric-zero/empty-string scalar values
    use the string `source` fallback. Unknown source shapes stop the caller
    instead of permitting a node vector overwrite.
    """
    getter = getattr(docs, "get_source", None)
    if not callable(getter):
        raise RuntimeError("doc store cannot read a source for vector collision protection")
    record = getter(source_id)
    if record is None:
        return None
    if not isinstance(record, dict) or record.get("property_decode_error"):
        raise RuntimeError("doc source is malformed for vector collision protection")
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        raise RuntimeError("doc source metadata is malformed for vector collision protection")
    return record if source_owner(metadata) == pack_name else None


def source_owner(metadata: Mapping[str, Any]) -> str | None:
    """해석된 청크 원본 메타데이터의 소유 팩. 소유 팩이 없으면 `None`.

    `pack_id` 가 비어 있지 않은 문자열이면 그 값이다. `pack_id` 가 없거나 `null`, `false`,
    `""`, 숫자 0 이면 문자열 `source` 다. 그 밖의 값에는 소유 팩이 없다. 단일 모드 원본
    가드(`_require_owner`)와 `_doc_owner_pred` 의 스칼라 판정이 쓰는 규칙이다.
    """
    pack_id = metadata.get("pack_id")
    if isinstance(pack_id, str) and pack_id:
        return pack_id
    absent = pack_id is None or pack_id is False or pack_id == "" or (
        isinstance(pack_id, (int, float)) and not isinstance(pack_id, bool) and pack_id == 0)
    source = metadata.get("source")
    return source if absent and isinstance(source, str) else None
