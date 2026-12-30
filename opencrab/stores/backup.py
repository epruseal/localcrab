"""Consistent, complete backup of the local store directory.

WHY THIS MODULE EXISTS (issues #128 and #123)
---------------------------------------------
An earlier migration script copied live SQLite files with ``shutil.copy2``. That is not a snapshot:

* ``SQLStore`` and friends do not enable WAL (#105), so they use a rollback
  journal. When a writer dies mid-transaction its dirty pages have already
  spilled into the ``.db`` file and a *hot* ``<db>-journal`` is left beside
  it. Copying the ``.db`` alone keeps those uncommitted pages and throws away
  the information needed to roll them back. The copy looks fine and is not.
* ``<db>-shm`` is a transient shared-memory index that must be rebuilt.
  Copying it alongside proved nothing and made the result look safer than it
  was.

``sqlite3.Connection.backup()`` fixes both: it opens the source read-write so
SQLite recovers a hot journal first, reads through the WAL, and produces a
destination that opens standalone with no sidecar files. If another connection
writes mid-copy, SQLite restarts the copy rather than emitting a torn page.

WHAT THIS DOES NOT GUARANTEE
----------------------------
The SQLite backup API guarantees per-file transactional consistency only. ``.backup()`` says nothing about two
different files agreeing on a point in time. The cross-process ``write.lock``
held while the files are captured narrows that window for every writer that
honours it, but not every writer does -- in the five-file layout a query
event in ``billing.db`` is deliberately written outside it (#105), and the
ownership map has known holes (#141). Single mode also holds
``billing.db.lock`` while it captures (#718). Say exactly this and no more,
in the output and in the docs.

LIVE BACKUP (#510)
------------------
The service keeps running during a backup. ``write.lock`` is held while the
files are CAPTURED. For WAL-mode SQLite files that is only the time to pin a
snapshot, not the time to copy. Files that cannot be pinned are copied inside
the window, so for them the hold time grows with their size (see below).
"The lock block" below means the ``with write_lock(...)`` block of
``backup_data_dir``; ``lock.held_seconds`` in the manifest is the length of that
block. If the caller already holds ``write.lock`` in the same thread (a
re-entrant call, as ``scripts/backfill_space.py`` makes), the OS lock stays held
until that caller releases it, which can be after this function returns, so
``held_seconds`` is then shorter than the real hold time.

1. With ``write.lock`` held, every WAL-mode SQLite source gets a read
   transaction (``BEGIN`` plus one read) that stays open. A WAL reader sees one
   fixed snapshot for as long as the transaction lives, and writers keep
   committing beside it. Files that are not in WAL mode (a rollback journal
   would let a held read transaction block that file's writers) and the
   directory and opaque targets are copied inside this window.
2. The lock block ends. Each pinned snapshot is copied with the online backup
   API on the connection that holds the transaction, so the copy is a single
   snapshot that concurrent writers cannot restart. The connection is closed
   as soon as its copy ends. The copy is flushed to disk every
   ``_COPY_FLUSH_BYTES`` while it is written. In a measurement with a store of
   about a gigabyte, flushing once at the end of each file made the service's
   reads and writes pause together for about a second; flushing in steps
   removed the pause. The cause is probably the single large fsync; that was
   not confirmed directly.
3. Every inventory SQLite copy is verified with ``integrity_check`` after the
   lock block ends. A directory copy is not verified, except that its
   top-level ``chroma.sqlite3`` is checked inside the lock block when it is a
   regular file (a link is skipped). ``MANIFEST.json`` records sizes and
   sha256, how each inventory SQLite target was captured, and how long the
   lock block lasted. ``verify_backup_set()`` re-checks a set
   later without writing to it. Its checks are limited: see its docstring.

While a snapshot connection is open the WAL file of that database grows,
because a checkpoint cannot pass the snapshot. After the close a checkpoint can
pass that point again, when the service next attempts one. The disk check in ``backup_data_dir`` keeps room for that.

TARGET LIST (#123)
------------------
``vectors.db`` was missing from the backup entirely: the list was hardcoded in
the migration script AND in ``docs/ARCHITECTURE.md``, and both went stale when
``SqliteVecStore`` replaced chroma as the default vector store. Losing it costs
a full re-embed. ``local_data_dir_inventory()`` is now the single canonical
list; the docs point at it instead of repeating it.

The inventory is FIXED, not derived from the active backend. Backend-conditional
targets look tidier and are wrong here: a directory can still hold the files of
a backend that is not configured now, ``--local-data-dir`` may differ from ``Settings.local_data_dir``,
and ``get_settings()`` is ``lru_cache``d -- filtering on settings would drop
targets that are about to be destroyed. Settings may only ADD a target (a
renamed ``VECTOR_DB_FILE``), never remove one.

PUBLISH PROTOCOL
----------------
Everything is staged in ``<dest>/.backup-staging.{set_id}/``, verified, fsynced,
then published with ONE ``os.rename`` to ``<dest>/backup.{set_id}/``. A set is
therefore either completely there or not there at all, whatever moment a crash
lands on. Per-item publishing cannot offer that: a crash between two renames
leaves a half-set under names that claim success.

The fsync steps are not optional. A directory rename is atomic in the namespace
only; without flushing the data first, a power loss can leave the set present
but its files empty.

ACCESS MODE
-----------
Every artifact in the set carries the access mode of its source: SQLite copies
get the source file's mode (``backup_sqlite``), directory and opaque copies
keep it through ``copy2``/``copytree``, every directory this module creates
inside the set gets the mode of its counterpart under the data directory
(``0700`` when there is none, as for the parked ``external-vector/``), and
the set directory gets the data directory's mode at publication. While the
set is being written, the staging directory, every new directory and each
SQLite copy are readable by the owner only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import secrets
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from opencrab.observability.error_origin import with_log_reason

__all__ = [
    "MANIFEST_NAME",
    "BackupDurabilityError",
    "BackupEntry",
    "BackupError",
    "BackupOutcome",
    "BackupTarget",
    "backup_data_dir",
    "backup_sqlite",
    "local_data_dir_inventory",
    "verify_backup_set",
    "verify_sqlite",
]

logger = logging.getLogger(__name__)

Kind = Literal["sqlite", "directory", "opaque", "excluded"]
Status = Literal["verified", "unverified", "skipped", "excluded"]

#: Wait this long for the cross-process write.lock, and for a contended
#: SQLite source, before giving up. Overridable so an operator with a very
#: large store can raise it rather than patch the code.
DEFAULT_LOCK_TIMEOUT = 60.0
_TIMEOUT_ENV = "OPENCRAB_BACKUP_LOCK_TIMEOUT"

_SET_PREFIX = "backup."
_STAGING_PREFIX = ".backup-staging."
_EXTERNAL_DIR = "external-vector"

#: The set's own description: file sizes, sha256, how each inventory SQLite
#: target was captured, and how long this function's write.lock block lasted (#510).
MANIFEST_NAME = "MANIFEST.json"
_MANIFEST_FORMAT = 1
#: Key of a ``files`` entry: the bytes with the ``sha256`` beside it passed
#: ``integrity_check`` when the set was made (#1115). Older versions ignore it.
_CHECK_MARK = "integrity_check"

#: Upper bound of the busy wait, in seconds, when the backup opens a source for
#: a snapshot. The backup waits while it holds write.lock, so the bound is short
#: on purpose. The caller's lock budget lowers it further
#: (``min(this, lock_timeout)``).
_SNAPSHOT_OPEN_TIMEOUT = 5.0

#: The copy of a pinned snapshot gets ``max(lock_timeout, bytes / this)``
#: seconds. A pinned copy never waits on SQLITE_BUSY. The budget grows with
#: the snapshot size and bounds a copy that stops making progress; it does not
#: promise that a slow copy that keeps progressing finishes in time. The
#: deadline is checked between steps and cannot interrupt a single step.
_MIN_COPY_BYTES_PER_SECOND = 1 << 20

#: A pinned copy is flushed to disk every this many bytes while it is written.
#: In one measurement, flushing a whole large copy once at the end coincided with
#: the service's reads and writes pausing for about a second; flushing in steps
#: removed the pause. The single fsync is the likely cause; that was not confirmed.
_COPY_FLUSH_BYTES = 32 << 20

#: Free space that must remain on the destination volume (and on the data
#: volume, while a snapshot connection lets its WAL grow) after the estimated
#: copy. A backup must not fill the disk under a running service.
_FREE_SPACE_RESERVE = 1 << 30

_UNLOCKED_WRITER_LABELS = frozenset({"billing.db"})

#: Lock file of the billing.db event writers in single mode (#718); the order is write.lock first.
_BILLING_LOCK = "billing.db.lock"

_DATA_DIR_MISMATCH = "data-dir이 설정의 단일 root와 다르다"


class BackupError(RuntimeError):
    """The backup did not produce a set that can be trusted."""


class BackupDurabilityError(BackupError):
    """The set was published but could not be flushed to stable storage.

    Distinct from every other failure because the set IS already visible: the
    rename happened. Withdrawing it would destroy a backup that is probably
    fine, so it stays and the caller is told the durability is unknown.
    """

    def __init__(self, message: str, set_dir: Path) -> None:
        super().__init__(message)
        self.set_dir = set_dir
        self.log_reason = "The backup set was published but the destination directory could not be flushed."


class _CallbackError(Exception):
    """Carrier for an exception raised by a CALLER-supplied callback.

    ``on_event`` (and the private ``_on_step``) run inside the error boundary
    that turns this module's own failures into ``BackupError``. A callback's
    failure is not a backup failure -- the CLI's ``print`` raising
    ``BrokenPipeError`` after the set was published must not be reported as
    "the backup failed" -- so it is carried past the boundary and re-raised
    unchanged there. ``_on_step`` belongs to ``backup_sqlite``, which re-raises its failure
    unchanged. When ``backup_data_dir`` made that call, its own boundary then turns a
    ``sqlite3.Error`` or an ``OSError`` other than ``TimeoutError`` into ``BackupError``.
    """

    def __init__(self, exc: Exception) -> None:
        super().__init__(str(exc))
        self.exc = exc


def _guard_callback(fn: Callable[..., None]) -> Callable[..., None]:
    def guarded(*args: Any, **kwargs: Any) -> None:
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # not BaseException: KeyboardInterrupt stays itself
            raise _CallbackError(exc) from exc

    return guarded


@dataclass(frozen=True)
class BackupTarget:
    """One artifact that can live under the local data directory.

    ``location`` is USUALLY relative to the data directory but may be
    absolute: ``VECTOR_DB_FILE`` accepts an absolute path and
    ``factory.make_vector_store`` passes it straight through, so the type
    cannot promise otherwise.
    """

    label: str
    location: str
    kind: Kind
    reason: str


@dataclass
class BackupEntry:
    label: str
    status: Status
    source: Path | None = None
    destination: Path | None = None
    note: str = ""
    #: ``wal_snapshot`` | ``copied_under_lock`` for SQLite entries, else "".
    capture: str = ""
    journal_mode: str = ""


@dataclass
class BackupOutcome:
    set_dir: Path
    entries: list[BackupEntry] = field(default_factory=list)
    leftover_stagings: list[Path] = field(default_factory=list)
    #: The content of ``MANIFEST.json`` as written into the set (#510).
    manifest: dict[str, Any] = field(default_factory=dict)

    @property
    def copied(self) -> dict[str, str]:
        """``{source path: destination path}`` for artifacts actually copied."""
        return {
            str(e.source): str(e.destination)
            for e in self.entries
            if e.source is not None and e.destination is not None
        }

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entries:
            out[e.status] = out.get(e.status, 0) + 1
        return out


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------

_FIXED_INVENTORY: tuple[BackupTarget, ...] = (
    BackupTarget("opencrab.db", "opencrab.db", "sqlite", "SQLStore (config.sqlite_url)"),
    BackupTarget("graph.db", "graph.db", "sqlite", "LocalGraphStore"),
    BackupTarget("doc_store.db", "doc_store.db", "sqlite", "LocalSQLDocStore"),
    BackupTarget("billing.db", "billing.db", "sqlite", "billing_events, split out by #105"),
    BackupTarget(
        "vectors.db",
        "vectors.db",
        "sqlite",
        "SqliteVecStore default vector file -- omitted before #123",
    ),
    BackupTarget("chroma", "chroma", "directory", "ChromaStore PersistentClient directory"),
    BackupTarget("docs", "docs", "directory", "JSON document files of releases before 2.0.0"),
    BackupTarget("delete-pack-journals", "delete-pack-journals", "directory", "팩 삭제 저널"),
    BackupTarget(
        "graph.kuzu",
        "graph.kuzu",
        "opaque",
        "Kuzu graph of releases before 2.0.0 -- not SQLite, so copied byte-wise "
        "without a consistency guarantee",
    ),
    BackupTarget(
        "packs",
        "packs",
        "excluded",
        "externally provisioned pack staging content: nothing in this repo writes it and the "
        "migration does not overwrite it. Preserve it separately.",
    ),
)


def local_data_dir_inventory(settings: Any | None = None, *, data_dir: str | None = None) -> list[BackupTarget]:
    """Every artifact known to live under LOCAL_DATA_DIR, and what to do with it.

    This is the canonical list. ``docs/ARCHITECTURE.md`` points here instead
    of repeating it -- the duplicated hardcoded lists are what let
    ``vectors.db`` fall out of the backup (#123).

    ``settings`` may only ADD a target. See the module docstring for why
    filtering on the active backend is wrong. Without ``settings``, ``data_dir``
    names the folder whose layout the configured settings must follow (#973).
    """
    targets = list(_FIXED_INVENTORY)
    known = {t.location for t in targets}

    if settings is None:
        try:
            from opencrab.config import get_settings

            settings = get_settings()
            if data_dir is not None:
                settings = settings.at_folder(data_dir)
        except Exception as exc:
            # Fail closed. Falling back to the fixed list here would drop a
            # renamed VECTOR_DB_FILE and still report a complete backup --
            # which is exactly the harm #123 describes. This module already
            # refuses to fall back to a raw copy when the online backup
            # fails, for the same reason: never present an incomplete backup
            # as a finished one.
            raise BackupError(
                f"cannot read the configuration to determine the backup targets ({exc}). "
                "Refusing to continue: the configured vector database filename is unknown, "
                "so a renamed VECTOR_DB_FILE would be silently left out of the backup. "
                "Fix the configuration, or call this API with an explicit settings object."
            ) from exc

    vector_file = getattr(settings, "vector_db_file", None)
    if isinstance(vector_file, str) and vector_file and vector_file not in known:
        targets.append(
            BackupTarget(
                vector_file,
                vector_file,
                "sqlite",
                "VECTOR_DB_FILE names a vector store file other than the default",
            )
        )
        known.add(vector_file)
    single_file = getattr(settings, "single_sqlite_file", None)
    if isinstance(single_file, str) and single_file and single_file not in known:
        targets.append(BackupTarget(single_file, single_file, "sqlite", "단일 SQLite 저장소"))
    return targets


# ---------------------------------------------------------------------------
# SQLite copy and verification
# ---------------------------------------------------------------------------


def _rw_uri(path: Path) -> str:
    """A ``file:`` URI opening an EXISTING database read-write.

    ``mode=rw`` rather than a bare path: ``sqlite3.connect(path)`` CREATES an
    empty database when the file is gone, which would report an empty backup
    as a success. Read-write rather than ``mode=ro``: recovering a hot
    rollback journal requires write access, and ``mode=ro`` fails with
    SQLITE_READONLY_ROLLBACK in exactly the situation a backup matters most.

    Built with ``as_uri()``, not string concatenation -- a path containing
    ``?``, ``#`` or ``%`` would otherwise resolve to a different file or fail.
    """
    return path.resolve().as_uri() + "?mode=rw"


def backup_sqlite(
    src: Path,
    dst: Path,
    *,
    deadline: float,
    pages: int = 64,
    src_conn: sqlite3.Connection | None = None,
    flush_every: int = 0,
    _on_step: Callable[[int, int, int], None] | None = None,
) -> None:
    """Copy ``src`` to ``dst`` with SQLite's online backup API.

    ``src_conn`` (#510) is an already-open source connection that the CALLER
    owns and keeps open. It is used as is and never closed here. When it holds
    an open read transaction on a WAL database, the copy reads that one fixed
    snapshot from the first page to the last, so writers that keep committing
    cannot restart it. ``src`` must still be the path of the database ``src_conn``
    is open on. It names the source in messages, and its access mode is copied to
    the destination.

    ``deadline`` is an absolute ``time.monotonic()`` value. It is enforced
    from the progress callback, which is the only place it CAN be enforced:
    CPython's ``Connection.backup()`` retries ``SQLITE_BUSY``/``SQLITE_LOCKED``
    forever, and the connection's own busy timeout does not bound that outer
    loop. CPython does call ``progress`` on every iteration including the busy
    ones and propagates an exception raised there, so a deadline check in the
    callback is what actually stops an unbounded wait.

    ``sleep=0`` is passed and the waiting is done inside the callback instead:
    the built-in sleep happens AFTER the callback returns, so leaving it at
    the default would overshoot the deadline by up to one sleep interval. The
    source connection is opened with ``timeout=0`` for the same reason -- see
    there. A single ``backup_step()`` or filesystem write still cannot be
    interrupted, so the real bound is "deadline plus one step", and both
    settings exist to keep that step short.

    ``_on_step`` is a private test observer, not API. The deadline is checked
    before it runs so a test cannot mask a timeout.

    Access mode: the destination is created exclusively as ``0600`` BEFORE
    SQLite opens it, and receives the source file's mode once the copy is
    complete. Left to ``sqlite3.connect()`` a new file gets SQLite's default
    ``0644`` minus umask, so a ``0600`` source came out world-readable in a
    set written to a shared directory -- a regression from the ``copy2`` path
    this replaced, which preserved the mode. During the copy the file (and
    the transient ``-journal`` SQLite derives from it) is readable by the
    owner only.

    A failed call removes the destination that it created, so the same call can be repeated
    (#293). A destination that was already there is refused and stays, and so does a file that
    replaced the copy during the call. SQLite owns the names ``<dst>-journal`` and ``<dst>-wal``:
    keep no other file there.
    """
    if not math.isfinite(deadline):
        # A NaN or infinite deadline can never expire; refuse it before the
        # destination exists rather than wait forever on a busy source.
        raise ValueError(f"deadline must be finite, got {deadline!r}")
    on_step = _guard_callback(_on_step) if _on_step is not None else None
    # ONE error boundary for the whole copy. Everything below -- the
    # exclusive create, opening the source (which fails with
    # OperationalError when the path is a directory or not writable), the
    # copy itself and the final copymode -- reports as BackupError. The
    # deadline (TimeoutError) and the observer's own exception pass through.
    created: os.stat_result | None = None
    done = False
    try:
        fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = os.fstat(fd)
        os.close(fd)
        # timeout=0 so a contended source returns SQLITE_BUSY to us
        # IMMEDIATELY. The default 5s busy timeout would be spent inside a
        # single sqlite3_backup_step(), and the progress callback -- the only
        # place the deadline can be enforced -- runs between steps, so a 0.2s
        # deadline measured 5.06s. With timeout=0 the same case measures
        # 0.20s. The waiting is done by the callback below, which is
        # deadline-aware.
        owns_src = src_conn is None
        if src_conn is None:
            src_conn = sqlite3.connect(_rw_uri(src), uri=True, timeout=0)
        try:
            dst_conn = sqlite3.connect(str(dst))
            flush_fd = -1
            try:
                flush_pages = 0
                if flush_every > 0:
                    # Paced flush: SQLite would otherwise fsync the whole copy in
                    # one commit at the end. In one measurement on a large copy,
                    # that coincided with the service's commits pausing for
                    # about a second; the single fsync is the likely cause, not
                    # confirmed. The caller owns the final fsync of the finished
                    # file.
                    dst_conn.execute("PRAGMA synchronous=OFF")
                    page_size = int(src_conn.execute("PRAGMA page_size").fetchone()[0])
                    flush_pages = max(1, flush_every // page_size)
                    flush_fd = os.open(str(dst), os.O_RDONLY)
                flushed_at = 0

                def progress(status: int, remaining: int, total: int) -> None:
                    nonlocal flushed_at
                    remaining_budget = deadline - time.monotonic()
                    if remaining_budget <= 0:
                        raise TimeoutError(
                            f"backup of {src} exceeded its deadline with {remaining} page(s) left"
                        )
                    if on_step is not None:
                        on_step(status, remaining, total)
                    if flush_pages and total - remaining - flushed_at >= flush_pages:
                        flushed_at = total - remaining
                        os.fsync(flush_fd)
                    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        # Compute the remaining budget ONCE and only sleep on
                        # a positive value: recomputing here could go negative
                        # between the two reads and make sleep() raise
                        # ValueError.
                        time.sleep(min(0.05, remaining_budget))

                src_conn.backup(dst_conn, pages=pages, progress=progress, sleep=0)
            finally:
                # The connection goes first: closing a file drops the locks of each connection to it (#1219).
                dst_conn.close()
                if flush_fd >= 0:
                    os.close(flush_fd)
        finally:
            if owns_src:
                src_conn.close()
        # Same access as the source, no wider and no narrower: an operator
        # whose backups are read by another account configured that on the
        # source.
        shutil.copymode(src, dst)
        done = True
    except _CallbackError as cf:
        raise cf.exc
    except TimeoutError:
        raise
    except FileExistsError as exc:
        raise BackupError(
            f"backup destination already exists, refusing to overwrite: {dst}"
        ) from exc
    except (sqlite3.Error, OSError) as exc:
        # No copy2 fallback. This also covers corruption, locking and I/O
        # errors, and a raw byte copy reported as a backup is precisely the
        # "believed to have a backup" harm #128 is about.
        raise BackupError(
            f"{src} could not be copied with SQLite's online backup API ({exc}). "
            "It may be corrupt or locked by another writer; refusing to report a raw copy as a backup."
        ) from exc
    finally:
        if created and not done:
            with suppress(OSError):  # the failure of the copy is the one to report
                if os.path.samestat(created, os.lstat(dst)):
                    os.unlink(dst)


def verify_sqlite(path: Path) -> None:
    """Reopen a backup and require ``PRAGMA integrity_check`` to say ``ok``.

    "Backed up" is not a claim worth making until the copy has been opened.

    Opened through a ``mode=rw`` URI for the same reason the source is (see
    ``_rw_uri``): ``sqlite3.connect(path)`` CREATES an empty database when the
    file is absent, and an empty database passes ``integrity_check``. That
    would let a missing backup verify successfully, which is the exact shape
    of failure this whole module exists to prevent.
    """
    if not path.is_file():
        raise BackupError(f"backup {path} does not exist, so it cannot be verified")
    try:
        conn = sqlite3.connect(_rw_uri(path), uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        # sqlite3.Error, not DatabaseError: InterfaceError is outside it, and
        # _rw_uri's resolve() can raise OSError. "Verified" must never be
        # answered with a foreign exception type.
        raise BackupError(f"backup {path} does not open as a SQLite database: {exc}") from exc
    if not result or result[0] != "ok":
        reason = f"backup {path} failed integrity_check"
        raise with_log_reason(BackupError(f"{reason}: {result}"), reason)


# ---------------------------------------------------------------------------
# Snapshot pins (#510)
# ---------------------------------------------------------------------------


@dataclass
class _Snapshot:
    """A source connection holding an open read transaction on a WAL database."""

    connection: sqlite3.Connection
    journal_mode: str
    copy_bytes: int


@dataclass
class _Job:
    """One SQLite target whose verification, and for a pinned WAL file its copy, runs after
    this function's lock block ends."""

    entry: BackupEntry
    source: Path
    destination: Path
    snapshot: _Snapshot | None  # None: already copied under the lock, only verification is left


class _SnapshotPins:
    """Owner of every snapshot connection this run opened.

    A connection joins the list the moment it exists, before any statement
    runs on it, and leaves it only after ``close()`` succeeded. A connection
    whose close failed therefore stays owned and is tried again by
    ``close_all``. A held read transaction keeps a WAL database from being
    checkpointed past the snapshot, so an unclosed connection is a real cost
    to the running service, not a cosmetic leak.
    """

    def __init__(self, open_timeout: float = _SNAPSHOT_OPEN_TIMEOUT) -> None:
        # Busy wait of each open. The backup waits while it holds write.lock,
        # and the caller caps the wait at its own lock budget.
        self._open_timeout = open_timeout
        self._open: list[sqlite3.Connection] = []

    def open_snapshot(self, source: Path) -> tuple[str, _Snapshot | None]:
        """Open ``source``; pin a read snapshot when it is a WAL database.

        Returns ``(journal_mode, snapshot)``. ``snapshot`` is None when the
        database is not in WAL mode: a held read transaction on a rollback
        journal database would block its writers after write.lock is gone, so
        such a file must be copied while the lock is still held.
        """
        try:
            conn = sqlite3.connect(
                _rw_uri(source),
                uri=True,
                timeout=self._open_timeout,
                isolation_level=None,
            )
        except (sqlite3.Error, OSError) as exc:
            raise self._unusable(source, exc) from exc
        self._open.append(conn)
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "wal":
                self.close_checked(conn)
                return mode, None
            conn.execute("BEGIN")
            # Any read statement starts the read transaction; BEGIN alone is lazy.
            conn.execute("SELECT count(*) FROM sqlite_master").fetchall()
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        except (sqlite3.Error, OSError) as exc:
            raise self._unusable(source, exc) from exc
        return mode, _Snapshot(conn, mode, page_count * page_size)

    @staticmethod
    def _unusable(source: Path, exc: BaseException) -> BackupError:
        # Same wording contract as backup_sqlite: no raw-copy fallback.
        return BackupError(
            f"{source} could not be opened for a snapshot ({exc}). "
            "It may be corrupt or locked by another writer; refusing to report a raw copy as a backup."
        )

    def release(self, conn: sqlite3.Connection) -> bool:
        """End the transaction and close ``conn``. True when the close succeeded.

        A failing rollback does not skip the close, and the connection leaves
        the owner list only after the close succeeded.
        """
        try:
            # A connection that never began a transaction (a non-WAL source
            # closed right after its journal-mode probe) has nothing to roll back.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except Exception as exc:  # noqa: BLE001 - the close below ends the transaction anyway
            logger.warning("snapshot rollback failed, closing anyway: %s", exc)
        try:
            conn.close()
        except Exception as exc:  # noqa: BLE001 - reported through the return value
            logger.warning("snapshot connection close failed: %s", exc)
            return False
        if conn in self._open:
            self._open.remove(conn)
        return True

    def close_checked(self, conn: sqlite3.Connection) -> None:
        """``release`` with one retry; a connection that stays open aborts the run."""
        if self.release(conn) or self.release(conn):
            return
        raise BackupError(
            "a snapshot connection could not be closed; refusing to publish a backup "
            "while it still holds a read transaction on the live database"
        )

    def close_all(self) -> int:
        """Try once more to close everything still owned. Never raises.

        Returns the number of connections that are still open. The caller is
        already handling an exception and this must not replace it.
        """
        for conn in list(self._open):
            self.release(conn)
        if self._open:
            logger.error("%d snapshot connection(s) could not be closed", len(self._open))
        return len(self._open)


def _data_folder(data_dir: str | Path) -> Path:
    """The one folder that the copy and the lock both use. A path that can mean two folders is refused (#702)."""
    from opencrab.config import resolve_data_folder

    try:
        return Path(resolve_data_folder(data_dir))
    except ValueError as exc:
        raise BackupError(str(exc)) from exc


def _tree_bytes(path: Path) -> int:
    """Sum of regular file sizes under ``path``; links are not followed."""
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            f = Path(dirpath) / name
            if not f.is_symlink():
                try:
                    total += f.stat().st_size
                except OSError:
                    continue
    return total


def _present(source: Path) -> bool:
    """Whether a target exists. One that is there but cannot be examined is an error (#294).

    ``Path.exists()`` says False for a link to itself and for a link whose target is gone, at the
    name or in a folder above it. The set would then be published without that store.
    """
    try:
        source.stat()
    except OSError as exc:
        gone = isinstance(exc, (FileNotFoundError, NotADirectoryError))
        if gone and not any(path.is_symlink() and not path.exists() for path in (source, *source.parents)):
            return False
        reason = f"backup target {source} exists but cannot be examined"
        raise with_log_reason(BackupError(f"{reason} ({exc})"), reason) from exc
    return True


def _estimate_bytes(targets: Iterable[BackupTarget], data_dir: Path) -> int:
    """Rough bytes the set will take: main file plus ``-wal`` for SQLite, tree size otherwise.

    An estimate only. The copy budget of a pinned snapshot uses the page
    count of the snapshot itself.
    """
    total = 0
    for target in targets:
        if target.kind == "excluded":
            continue
        source = _source_for(target, data_dir)
        if not _present(source):
            continue
        if target.kind == "sqlite":
            # SQLite puts the -wal beside the resolved database, not beside a link to it.
            resolved = source.resolve()
            total += resolved.stat().st_size
            wal = Path(str(resolved) + "-wal")
            if wal.is_file():
                total += wal.stat().st_size
        else:
            total += _tree_bytes(source)
    return total


def _require_free_space(
    dest: Path, data_dir: Path, needed: int, source_dirs: Iterable[Path] = ()
) -> None:
    """Refuse before writing anything when the volumes cannot take the copy.

    ``source_dirs`` are the directories of the SQLite sources. Planning does not
    know the journal mode yet, so a rollback-journal source is checked too. The
    WAL of a pinned source grows on its own volume while the snapshot is open.
    """
    reserve = _FREE_SPACE_RESERVE
    dest_free = shutil.disk_usage(dest).free
    if dest_free < needed + reserve:
        raise BackupError(
            f"not enough free space on the destination volume: the backup needs about "
            f"{needed} bytes plus a {reserve} byte reserve, {dest_free} bytes are free"
        )
    dest_dev = os.stat(dest).st_dev
    checked = {dest_dev}
    # While a snapshot connection is open the WAL files grow on the volume of
    # their source: the data volume, and any other volume a source lives on.
    for label, directory in [("data", data_dir), *(("source", d) for d in source_dirs)]:
        dev = os.stat(directory).st_dev
        if dev in checked:
            continue
        checked.add(dev)
        free = shutil.disk_usage(directory).free
        if free < reserve:
            raise BackupError(
                f"not enough free space on the {label} volume: {free} bytes are free, "
                f"{reserve} bytes are kept in reserve for WAL growth during the backup"
            )


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _raise(error: OSError) -> None:
    """``os.walk`` skips a directory that it cannot list. With this handler it raises the error (#1453)."""
    raise error


def _manifest_files(root: Path, checked: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Every file under ``root`` except the manifest. Links are recorded, not followed.

    ``checked`` maps a path to the sha256 taken BEFORE its ``integrity_check`` passed. The entry
    gets that sha256 and the mark ``integrity_check: ok`` (#1115).
    """
    checked = checked or {}
    files: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise, followlinks=False):
        here = Path(dirpath)
        for d in list(dirnames):
            if (here / d).is_symlink():
                files[(here / d).relative_to(root).as_posix()] = {"symlink": True}
                dirnames.remove(d)
        for name in filenames:
            f = here / name
            rel = f.relative_to(root).as_posix()
            if rel == MANIFEST_NAME:
                continue
            if f.is_symlink():
                files[rel] = {"symlink": True}
            elif rel in checked:
                files[rel] = {"size": f.stat().st_size, "sha256": checked[rel], _CHECK_MARK: "ok"}
            else:
                files[rel] = {"size": f.stat().st_size, "sha256": _hash_file(f)}
    return dict(sorted(files.items()))


def _names_under(root: Path, folder: Path) -> set[str]:
    """Every file under ``folder``, relative to ``root``. A folder that cannot be listed is an error (#1478)."""
    try:
        return {
            Path(here, name).relative_to(root).as_posix()
            for here, _dirs, names in os.walk(folder, onerror=_raise) for name in names
        }
    except OSError as exc:
        raise BackupError(f"the files of the backup set cannot be listed: {exc}") from exc


def _unlisted_copies(entries: list[Any], files: dict[str, Any]) -> list[str]:
    """Name each copied database that ``files`` does not list as a regular file (#1453)."""
    found = []
    for entry in entries:
        if isinstance(entry, dict) and "capture" in entry:
            meta = files.get(str(entry.get("path")))
            if not isinstance(meta, dict) or meta.get("symlink"):
                found.append(f"{entry.get('path')}: a copied database is not in the file list")
    return found


def _manifest_label(label: str) -> str:
    """A label safe to publish: an absolute VECTOR_DB_FILE shrinks to its file name."""
    return Path(label).name if os.path.isabs(label) else label


def _write_manifest(
    staging: Path,
    outcome: BackupOutcome,
    *,
    set_id: str,
    lock_info: dict[str, Any],
    recovery: dict[str, Any] | None = None,
    checked: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for e in outcome.entries:
        item: dict[str, Any] = {"label": _manifest_label(e.label), "status": e.status}
        if e.destination is not None:
            item["path"] = e.destination.relative_to(staging).as_posix()
        if e.capture:
            item["capture"] = e.capture
            item["journal_mode"] = e.journal_mode
            item["mcp_write_tools_hold_write_lock"] = e.label not in _UNLOCKED_WRITER_LABELS
        entries.append(item)
    manifest: dict[str, Any] = {
        "format": _MANIFEST_FORMAT,
        "set_id": set_id,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "lock": lock_info,
        "entries": entries,
        "files": _manifest_files(staging, checked),
    }
    unlisted = _unlisted_copies(entries, manifest["files"])
    if unlisted:
        raise BackupError("; ".join(unlisted))
    if recovery is not None:
        manifest["single_db_recovery"] = recovery
    fd = os.open(str(staging / MANIFEST_NAME), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=False)
        fh.write("\n")
    return manifest


def _readonly_integrity(path: Path) -> None:
    """``integrity_check`` through an immutable read-only open: the file is not touched."""
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"{path.name} does not open as a SQLite database: {exc}") from exc
    if not result or result[0] != "ok":
        reason = f"{path.name} failed integrity_check"
        raise with_log_reason(BackupError(f"{reason}: {result}"), reason)


def _stat_mark(path: Path) -> tuple[int, ...]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _verify_single_db_recovery(
    root: Path, manifest: dict[str, Any], intact: set[str], check: Callable[[str], None]
) -> None:
    """Check the recovery block. ``check`` runs the one ``integrity_check`` of a file."""
    recovery = manifest.get("single_db_recovery")
    if not isinstance(recovery, dict):
        raise BackupError("single SQLite recovery manifest is malformed")
    backup_id = recovery.get("backup_id")
    database = recovery.get("database")
    billing = recovery.get("billing")
    journals = recovery.get("journals")
    expected = recovery.get("operations")
    if (
        not isinstance(backup_id, str) or len(backup_id) != 32
        or any(ch not in "0123456789abcdef" for ch in backup_id)
        or not isinstance(database, str) or database not in intact
        or not isinstance(billing, str) or billing not in intact or database == billing
        or not isinstance(journals, dict) or not isinstance(expected, list)
    ):
        raise BackupError("single SQLite recovery manifest is malformed or incomplete")
    if any(not isinstance(path, str) or path not in intact for path in journals.values()):
        raise BackupError("single SQLite recovery journal is missing")
    for rel in (database, billing, *journals.values()):
        cursor = root
        for component in Path(rel).parts:
            cursor = cursor / component
            if cursor.is_symlink():
                raise BackupError("single SQLite recovery path contains a symlink")
    for rel in (database, billing):
        check(rel)
    try:
        conn = sqlite3.connect((root / database).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            rows = conn.execute(
                "SELECT operation_id, pack_id, incarnation, state, result_json, evidence_json "
                "FROM pack_delete_operations ORDER BY operation_id"
            ).fetchall()
            pack_rows = conn.execute("SELECT pack_id, incarnation FROM packs").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError("single SQLite recovery operation table cannot be read") from exc
    operations = [list(row) for row in rows]
    if operations != expected:
        raise BackupError("single SQLite recovery operation list differs from database")
    if any(not isinstance(row[1], str) or not row[1] for row in rows):
        raise BackupError("single SQLite recovery operation has invalid pack identity")
    if not set(journals).issubset({row[1] for row in rows}):
        raise BackupError("single SQLite recovery journal list differs from operations")
    from opencrab.pack import delete_journal

    journal_dir = root / "delete-pack-journals"
    journals_there = _present(journal_dir)
    if journals_there and (journal_dir.is_symlink() or not journal_dir.is_dir()):
        raise BackupError("single SQLite recovery journal directory is invalid")
    actual_journals = _names_under(root, journal_dir) if journals_there else set()
    if actual_journals != set(journals.values()):
        raise BackupError("single SQLite recovery journal files differ from manifest")
    from opencrab.pack.load import (
        _verify_atomic_delete_evidence,
        _verify_single_file_delete_evidence,
    )

    atomic_ids = set()
    by_id = {}
    for operation_id, pack_id, incarnation, state, result_json, evidence_json in rows:
        try:
            if operation_id in by_id:
                raise ValueError("duplicate operation")
            result = json.loads(result_json) if result_json is not None else None
            if state == "committed":
                evidence = json.loads(evidence_json)
                if isinstance(evidence, dict) and evidence.get("mode") == "atomic":
                    _verify_atomic_delete_evidence(evidence_json, operation_id, incarnation, result, pack_id)
                    atomic_ids.add(operation_id)
                else:
                    _verify_single_file_delete_evidence(evidence_json, operation_id, incarnation, result)
            elif state != "pending" or result is not None or evidence_json is not None:
                raise ValueError("invalid pending operation")
            by_id[operation_id] = (pack_id, incarnation, state, result)
        except (delete_journal.DeletePackJournalConflict, ValueError, TypeError) as exc:
            raise BackupError("single SQLite recovery operation is invalid") from exc
    packs = dict(pack_rows)
    if len(packs) != len(pack_rows):
        raise BackupError("single SQLite recovery pack identity is duplicated")
    matched = set()
    for pack_id, path in journals.items():
        expected_path = delete_journal.journal_path(root, pack_id).relative_to(root).as_posix()
        if path != expected_path:
            raise BackupError("single SQLite recovery journal path differs from pack identity")
        try:
            journal = delete_journal.load_journal(root, pack_id, schema=2)
        except delete_journal.DeletePackJournalCorrupt as exc:
            raise BackupError("single SQLite recovery journal is invalid") from exc
        if journal is None:
            raise BackupError("single SQLite recovery journal is missing")
        operation_id = journal["operation_id"]
        if packs.get(pack_id) != journal["incarnation"]:
            raise BackupError("single SQLite recovery pack incarnation differs from journal")
        if by_id.get(operation_id) != (pack_id, journal["incarnation"], journal["state"], journal["result"]):
            raise BackupError("single SQLite recovery journal differs from operation")
        matched.add(operation_id)
    if atomic_ids:
        if journals or atomic_ids != set(by_id):
            raise BackupError("single SQLite recovery mixes atomic and unresolved operations")
        conn = sqlite3.connect((root / database).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            _atomic_backup_operations(conn)
        finally:
            conn.close()
    elif set(by_id) != matched:
        raise BackupError("single SQLite recovery operation has no verified journal")


def verify_backup_set(set_dir: str | Path, *, trust_recorded_check: bool = False) -> dict[str, Any]:
    """Check a published set against its ``MANIFEST.json``. Writes nothing.

    Checks that every listed file exists, that links are still links, that
    sizes and sha256 match, and that every SQLite entry that declares a
    ``capture`` is in ``files`` and passes ``integrity_check`` (opened immutable and read-only). A
    file that is in the set but not in the manifest is reported as ``unlisted``
    and is not a failure (except in a single-file set): other tools add their own state beside a set. Raises
    ``BackupError`` naming every mismatch. A file is integrity-checked at most once.
    A file whose stat values change between its hash and the end of this call is a failure.

    ``trust_recorded_check`` skips ``integrity_check`` for a file whose sha256 matches and whose
    manifest entry says that these bytes passed it when the set was made (#1115). It is for a set
    that was just made. The result names those files in ``sqlite_integrity_recorded``. A set
    without the mark is checked as before.

    Limits: a copy that changed to other sound content before the backup hashed it passes.
    A change that leaves every stat value as it was is found only if a later read sees it.
    The manifest is trusted for its own structure. An entry whose ``capture`` is
    missing is not integrity-checked (except the two databases of a single-file set).
    A directory inside the set replaced by a link is not detected (a set root
    that is a link is refused). A file without a ``capture`` that is removed from both
    the set and ``files`` goes unnoticed. The
    check finds damage and loss of the files the manifest lists; it is not
    meant to resist someone who edits the manifest.
    """
    root = Path(set_dir)
    if root.is_symlink() or not root.is_dir():
        raise BackupError(f"backup set directory does not exist: {root}")
    manifest_path = root / MANIFEST_NAME
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate manifest field")
            result[key] = value
        return result

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"), object_pairs_hook=unique_pairs)
    except FileNotFoundError as exc:
        raise BackupError(f"{MANIFEST_NAME} is missing from {root.name}") from exc
    except (OSError, ValueError) as exc:
        raise BackupError(f"{MANIFEST_NAME} in {root.name} cannot be read: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != _MANIFEST_FORMAT:
        reason = f"{MANIFEST_NAME} in {root.name} has an unsupported format"
        found = manifest.get("format") if isinstance(manifest, dict) else type(manifest).__name__
        raise with_log_reason(BackupError(f"{reason}: {found}"), reason)
    files = manifest.get("files")
    entries = manifest.get("entries")
    if not isinstance(files, dict) or not isinstance(entries, list):
        raise BackupError(f"{MANIFEST_NAME} in {root.name} is malformed")

    problems = _unlisted_copies(entries, files)
    intact: set[str] = set()
    marks: dict[str, tuple[int, ...]] = {}
    for rel, meta in files.items():
        parts = Path(rel).parts
        if os.path.isabs(rel) or ".." in parts or not isinstance(meta, dict):
            problems.append(f"{rel}: unsafe or malformed manifest entry")
            continue
        path = root / rel
        if meta.get("symlink"):
            if not path.is_symlink():
                problems.append(f"{rel}: expected a symbolic link")
            continue
        if path.is_symlink() or not path.is_file():
            problems.append(f"{rel}: missing or not a regular file")
            continue
        marks[rel] = _stat_mark(path)
        if path.stat().st_size != meta.get("size"):
            problems.append(f"{rel}: size differs from the manifest")
            continue
        if _hash_file(path) != meta.get("sha256"):
            problems.append(f"{rel}: sha256 differs from the manifest")
            continue
        intact.add(rel)

    checked: list[str] = []
    recorded: list[str] = []

    def check(rel: str) -> None:
        if rel in checked or rel in recorded:
            return
        if trust_recorded_check and files[rel].get(_CHECK_MARK) == "ok":
            recorded.append(rel)
            return
        _readonly_integrity(root / rel)
        checked.append(rel)

    # The recovery block checks its two files itself, as the last step that reads them whole.
    recovery = manifest.get("single_db_recovery")
    later = [recovery.get("database"), recovery.get("billing")] if isinstance(recovery, dict) else []
    for e in entries:
        if not isinstance(e, dict) or "capture" not in e or "path" not in e:
            continue
        rel = e["path"]
        if rel not in intact or rel in later:
            continue  # already reported above, or checked below
        try:
            check(rel)
        except BackupError as exc:
            problems.append(str(exc))

    unlisted = sorted(rel for rel in _names_under(root, root) - files.keys() if Path(rel).name != MANIFEST_NAME)
    if problems:
        reason = f"backup set {root.name} failed verification"
        raise with_log_reason(BackupError(f"{reason}: " + "; ".join(problems)), f"{reason} ({len(problems)} problems)")
    if "single_db_recovery" in manifest:
        _verify_single_db_recovery(root, manifest, intact, check)
        if unlisted:
            raise BackupError("single SQLite recovery set has unlisted files")
    else:
        for rel in intact:
            path = root / rel
            try:
                with path.open("rb") as fh:
                    header = fh.read(16)
                if header != b"SQLite format 3\x00":
                    continue
                conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
                try:
                    marker = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
                    ).fetchone()
                finally:
                    conn.close()
            except (OSError, sqlite3.Error) as exc:
                raise BackupError("backup SQLite recovery marker cannot be read") from exc
            if marker is not None:
                raise BackupError("single SQLite recovery manifest is missing")
    try:
        changed = [rel for rel in sorted(intact) if _stat_mark(root / rel) != marks[rel]]
    except OSError as exc:
        reason = f"backup set {root.name} changed during the verification"
        raise with_log_reason(BackupError(f"{reason}: {exc}"), reason) from exc
    if changed:
        raise BackupError(f"backup set {root.name} changed during the verification: {', '.join(changed)}")
    return {
        "set": root.name,
        "files_verified": len(intact),
        "sqlite_integrity_checked": checked,
        "sqlite_integrity_recorded": recorded,
        "unlisted": unlisted,
    }


# ---------------------------------------------------------------------------
# Durability
# ---------------------------------------------------------------------------


def _fsync_path(path: Path) -> None:
    """Flush one file or directory to stable storage.

    Directories are opened with ``O_RDONLY``; that is how a rename is made
    durable on POSIX. Never called on a symlink -- following one would reach
    outside the backup set.
    """
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _directory_fsync_supported(directory: Path) -> bool:
    """Whether this FILESYSTEM lets us fsync a directory handle.

    Checked BEFORE anything is written. Skipping the flush and returning
    success anyway is not an option: the caller would believe it holds a
    durable backup when it does not.

    Deliberately calls os.fsync directly rather than going through
    ``_fsync_path``: this probes the platform, and routing it through the
    same helper the real flush uses would let a stubbed helper turn a genuine
    flush failure into a pre-flight refusal, hiding which of the two broke.
    """
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def _fsync_tree(root: Path) -> None:
    """fsync every regular file, then every directory, bottom-up.

    Symlinks are skipped rather than followed: the set preserves links as
    links, and opening a link's target would flush something outside the set.
    """
    dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise, followlinks=False):
        here = Path(dirpath)
        dirs.append(here)
        for name in filenames:
            f = here / name
            if f.is_symlink():
                continue
            _fsync_path(f)
        # Keep os.walk from descending into symlinked directories.
        dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        _fsync_path(d)


def _publish(staging: Path, final: Path) -> Path:
    """Make the whole set visible with one atomic rename."""
    os.rename(str(staging), str(final))
    return final


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


def _new_set_id() -> str:
    """A set identifier that will not collide.

    The timestamp alone collides between back-to-back runs and with a crashed
    run's leftovers, and the gap between "the destination does not exist" and
    ``os.rename`` is a race POSIX rename does not close for an empty target
    directory. The random suffix closes it in practice.
    """
    return f"{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.{secrets.token_hex(3)}"


def _require_contained(path: Path, root: Path) -> None:
    """Refuse a path that is a symlink or resolves outside ``root``.

    Keeps the #212 containment invariant: a dangling symlink makes
    ``exists()`` false while ``sqlite3.connect()`` still follows it.

    Resolving also catches an escaping ANCESTOR directory, but ONLY when
    ``root`` is supplied independently of ``path``. Deriving the root from
    the path being checked -- ``_require_contained(p, p.parent)`` -- makes
    this function a tautology, because an ancestor symlink moves both sides
    equally; it would then catch nothing but a symlinked leaf. Always pass a
    root that is fixed by the caller, as ``_run_targets`` does with the
    staging directory.
    """
    if path.is_symlink():
        raise BackupError(f"backup path is a symlink, refusing to use it: {path}")
    resolved = path.resolve()
    root_resolved = root.resolve()
    if not (resolved == root_resolved or resolved.is_relative_to(root_resolved)):
        raise BackupError(
            f"backup path escapes its destination: {path} -> {resolved} is outside {root}"
        )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _resolve_timeout(explicit: float | None) -> float:
    """The lock wait and the copy budget of non-WAL SQLite files, in seconds: finite and not negative.

    Checked here, at the input boundary, because nothing downstream can
    cope with anything else: a NaN deadline makes ``remaining_budget <= 0``
    false forever, so a busy source would be retried without end -- the
    exact contention this budget exists to bound -- and ``inf`` does the
    same. An unparsable value is refused rather than replaced by the
    default: silently running with a budget the operator did not set is
    the same class of failure as silently dropping a configured target.

    The same number is also the copy budget of a non-WAL SQLite file that
    ``_run_targets`` copies inside the lock block, so ``0`` is accepted
    ("do not wait for the lock") and then such a copy reports ``TimeoutError``
    from its first progress callback, after the first backup step has run. That
    is the documented deadline behaviour, not a boundary rejection. A pinned WAL
    file gets ``max(timeout, snapshot_bytes / 1 MiB/s)`` and a directory copy
    has no budget.
    """
    if explicit is not None:
        origin, candidate = "lock_timeout", explicit
    else:
        raw = os.environ.get(_TIMEOUT_ENV)
        if not raw:
            return DEFAULT_LOCK_TIMEOUT
        origin, candidate = _TIMEOUT_ENV, raw
    try:
        value = float(candidate)
    except (TypeError, ValueError) as exc:
        raise BackupError(
            f"{origin} must be a number of seconds, got {candidate!r}"
        ) from exc
    if not math.isfinite(value) or value < 0:
        reason = f"{origin} must be a finite, non-negative number of seconds"
        raise with_log_reason(BackupError(f"{reason}, got {candidate!r}"), reason)
    return value


def _source_for(target: BackupTarget, data_dir: Path) -> Path:
    location = Path(target.location)
    if location.is_absolute():
        return location
    return data_dir / location


def _destination_for(target: BackupTarget, source: Path, data_dir: Path, staging: Path) -> Path:
    """Where ``source`` lands inside the staging set.

    Keyed on the target's CONFIGURED location, not on where the source
    resolves. A target whose location is an ordinary relative name has a
    natural slot in the set and keeps it even when the data directory holds a
    symlink there: an operator who moved ``docs/`` to another volume still
    wants it restored to ``docs/``, and parking it elsewhere would quietly
    change where a restore puts it.

    Only a location with no natural slot -- an absolute ``VECTOR_DB_FILE``, or
    one reached through ``..`` -- is parked in a subdirectory. It is parked
    rather than renamed with a prefix because a prefix can push an
    already-long basename past NAME_MAX, and a bare basename could collide
    with a core file's destination.
    """
    location = Path(target.location)
    if location.is_absolute() or ".." in location.parts:
        return staging / _EXTERNAL_DIR / source.name
    return staging / location


def _make_parents(parent: Path, staging: Path, data_dir: Path, target: BackupTarget) -> None:
    """Create the missing directories between ``staging`` and ``parent``.

    Each one is created ``0700`` and then given the mode of the directory it
    corresponds to under the data directory, so a ``0700`` parent guarding a
    ``0644`` database stays ``0700`` in the set. ``Path.mkdir(parents=True)``
    used the process umask instead and turned that parent into ``0755``.
    The parked ``external-vector/`` directory has no source counterpart and
    stays ``0700``. Directories that already exist -- another target's
    ``copytree`` output, whose modes ``copystat`` already preserved -- are
    left alone.
    """
    location = Path(target.location)
    has_source_tree = not (location.is_absolute() or ".." in location.parts)
    relative = parent.relative_to(staging)
    current = staging
    for part in relative.parts:
        current = current / part
        if current.is_dir():
            continue
        os.mkdir(current, 0o700)
        if has_source_tree:
            counterpart = data_dir / current.relative_to(staging)
            if counterpart.is_dir():
                shutil.copymode(counterpart, current)


def _leftover_stagings(dest_dir: Path) -> list[Path]:
    if not dest_dir.is_dir():
        return []
    return sorted(p for p in dest_dir.iterdir() if p.name.startswith(_STAGING_PREFIX))


def backup_data_dir(
    data_dir: str | Path,
    dest_dir: str | Path | None = None,
    *,
    settings: Any | None = None,
    lock_timeout: float | None = None,
    on_event: Callable[[str], None] | None = None,
    exclude: Iterable[str] = (),
) -> BackupOutcome:
    """Back up every present store artifact under ``data_dir`` as one set.

    This function owns the cross-process ``write.lock`` so that no entry
    point -- the migration script, the CLI, a direct caller -- can bypass it.
    The lock is re-entrant within a thread, so an outer holder is fine.

    Two phases (#510). While ``write.lock`` is held the function captures:
    directory and opaque targets and SQLite files that are not in WAL mode are
    copied, and every WAL SQLite file gets a pinned read snapshot. The lock
    block then ends and the pinned snapshots are copied, verified and described
    in ``MANIFEST.json``. The writers that honour ``write.lock`` wait only for
    the first phase. This holds unless the caller already holds ``write.lock`` in
    the same thread (a re-entrant call, as ``scripts/backfill_space.py`` makes):
    then the OS lock stays held until that caller releases it, which can be after
    this function returns, and ``lock.held_seconds`` is only the length of this
    function's own block.

    ``exclude`` lists inventory labels to skip. A target that exists is
    recorded as ``excluded``; a target that is absent anyway is recorded as
    ``skipped``. Excluding a label skips that inventory target only: content
    that another target's copy contains stays (a ``VECTOR_DB_FILE`` inside
    ``chroma/`` is copied with ``chroma/``). An unknown label is refused before
    anything is written.

    Per-file transactional consistency holds for every SQLite target. Alignment
    across files depends on every writer honouring ``write.lock``; see the
    module docstring.

    Trust boundary: ``dest_dir`` is the location the CALLER chose and is not
    containment-checked (a symlinked ancestor is a normal backup-volume
    layout). The one refusal: a single SQLite root (a directory that holds
    ``ledger.json`` or ``single.db``) is rejected with ``BackupError`` as the
    data directory and as the destination. Everything written INSIDE the set
    is contained against the staging directory this run exclusively created.

    One artifact can outlive a failure: if the publishing ``os.rename``
    itself fails, the fsynced staging directory stays. That is deliberate --
    its ``.backup-staging.`` name cannot be mistaken for a finished backup,
    its contents are intact and worth diagnosing, and the next run reports it
    rather than deleting someone else's data.
    """
    from opencrab.locking import write_lock
    from opencrab.stores._single_file import reject_single_root

    data_dir = _data_folder(data_dir)
    # The implicit destination is the data directory's REAL path: a data
    # root that is itself a symlink is a normal layout, and the symlink
    # refusal below is for a destination the operator pointed at explicitly.
    # Refusing the implicit one blocked every backup on such a layout,
    # including the migration script, which never passes a destination.
    dest = Path(dest_dir) if dest_dir is not None else data_dir.resolve()
    say = on_event or (lambda _msg: None)
    timeout = _resolve_timeout(lock_timeout)

    say = _guard_callback(say)
    # Bound BEFORE the boundary: the handler describes the failure in terms
    # of these, and a failure can happen before the set is even named.
    final: Path | None = None
    published: Path | None = None
    # ONE error boundary from here to the end. This module's own failures
    # (sqlite3, os, shutil, pathlib) become BackupError; BackupError and
    # TimeoutError pass through unchanged; a caller-supplied callback's
    # failure is re-raised as itself. Preconditions, not converted: the
    # caller's path and settings objects behave like plain ones (__fspath__,
    # attribute access), and the package is installed intact.
    try:
        if not data_dir.is_dir():
            raise BackupError(f"data directory does not exist: {data_dir}")

        if settings is None:
            try:
                from opencrab.config import get_settings

                settings = get_settings().at_folder(data_dir)
            except Exception as exc:
                raise BackupError(f"cannot read backup configuration, including vector settings ({exc})") from exc
        targets = local_data_dir_inventory(settings)
        if getattr(settings, "single_sqlite_file", ""):
            raise BackupError("단일 SQLite 백업은 저널과 복구 세대 검증이 준비되지 않았다")
        # SINGLE_SQLITE_FILE 없이 단일 root를 받았으면 write.lock과 staging을 만들기 전에 거부한다(B11).
        try:
            reject_single_root(str(data_dir))
        except RuntimeError as exc:
            raise BackupError(str(exc)) from exc
        wanted = set(exclude)
        unknown = wanted - {t.label for t in targets}
        if unknown:
            labels = f"valid labels: {sorted(t.label for t in targets)}"
            raise with_log_reason(
                BackupError(f"unknown --exclude label(s) {sorted(unknown)}; {labels}"), f"unknown --exclude label(s). {labels}"
            )
        targets = [
            replace(t, kind="excluded", reason="excluded by the operator (--exclude)")
            if t.label in wanted
            else t
            for t in targets
        ]

        # A destination inside a directory-kind source would put staging in a tree
        # this run is about to copy, and copytree would recurse into its own output.
        dest_resolved = dest.resolve() if dest.exists() else dest.parent.resolve() / dest.name
        for t in targets:
            if t.kind not in ("directory", "opaque"):
                continue
            src = _source_for(t, data_dir)
            if not src.is_dir():
                continue
            src_resolved = src.resolve()
            if dest_resolved == src_resolved or dest_resolved.is_relative_to(src_resolved):
                raise BackupError(
                    f"destination {dest} is inside the directory source {src}; "
                    "the backup would copy its own staging directory"
                )

        if dest.is_symlink():
            raise BackupError(f"destination is a symlink, refusing to use it: {dest}")
        if not dest.is_dir():
            raise BackupError(f"destination directory does not exist: {dest}")
        # 목적지가 단일 root이어도 백업 세트가 root에 생긴다. 이 앞의 점검은 읽기만 한다(B11).
        try:
            reject_single_root(str(dest))
        except RuntimeError as exc:
            raise BackupError(str(exc)) from exc
        # The destination is NOT containment-checked beyond the symlink refusal
        # above. It is the location the operator chose, and reaching it through a
        # symlinked ancestor (a backup volume mounted that way) is a normal
        # layout, not an attack. Containment is enforced where it means
        # something: INSIDE the set, against the staging root this run created.

        if not _directory_fsync_supported(dest):
            raise BackupError(
                f"cannot fsync a directory under {dest} on this filesystem, so a published "
                "backup set could not be made durable. Refusing to write a backup this "
                "module cannot stand behind."
            )

        _require_free_space(
            dest,
            data_dir,
            _estimate_bytes(targets, data_dir),
            [
                _source_for(t, data_dir).resolve().parent
                for t in targets
                if t.kind == "sqlite" and _source_for(t, data_dir).exists()
            ],
        )

        leftovers = _leftover_stagings(dest)
        for p in leftovers:
            # Another run's staging: interrupted, kept after a failed publish,
            # left by a failed cleanup, or still in use. The name cannot tell.
            # Reported, never deleted: it is not this run's to remove, and
            # destroying someone else's partial backup is worse than leaving a
            # directory behind.
            say(
                "! staging directory left by an earlier run or in use by another backup; "
                f"make sure none is using it, then remove it manually: {p}"
            )

        set_id = _new_set_id()
        staging = dest / f"{_STAGING_PREFIX}{set_id}"
        final = dest / f"{_SET_PREFIX}{set_id}"

        if final.exists() or final.is_symlink():
            raise BackupError(f"backup set already exists, refusing to overwrite: {final}")

        pins = _SnapshotPins(min(_SNAPSHOT_OPEN_TIMEOUT, timeout))
        jobs: list[_Job] = []
        staging_owned = False
        wait_started = time.monotonic()
        try:
            with write_lock(str(data_dir), timeout=timeout):
                acquired = time.monotonic()
                acquired_at = datetime.now(UTC)
                # 잠금을 기다리는 동안 폴더가 단일 파일이 되었을 수 있다(#973).
                try:
                    reject_single_root(str(data_dir))
                except RuntimeError as exc:
                    raise BackupError(str(exc)) from exc
                # Exclusive create. Not makedirs(exist_ok=True): a pre-planted
                # directory or symlink here would be written through, and every
                # temporary artifact below relies on this directory being ours.
                # Owner-only while the set is being written; it takes the data
                # directory's own mode right before publication, so the set is
                # exactly as reachable as the data it snapshots.
                os.mkdir(staging, 0o700)
                staging_owned = True
                outcome = _run_targets(
                    targets, data_dir, staging, final, say, timeout, pins=pins, jobs=jobs
                )
            released = time.monotonic()
            released_at = datetime.now(UTC)
            lock_info = {
                "wait_seconds": round(acquired - wait_started, 3),
                "held_seconds": round(released - acquired, 3),
                "acquired_at": acquired_at.isoformat(timespec="milliseconds"),
                "released_at": released_at.isoformat(timespec="milliseconds"),
            }
            _finish_jobs(jobs, pins, staging, say, timeout)
            outcome.manifest = _write_manifest(
                staging, outcome, set_id=set_id, lock_info=lock_info
            )
            shutil.copymode(data_dir, staging)
            _fsync_tree(staging)
        except BaseException:
            # One cleanup scope for the lock block AND the phase after it, so a
            # failure anywhere -- including the lock release itself -- closes
            # every snapshot connection and removes only a staging directory
            # this run created. _publish below stays outside it: a failed
            # rename keeps the intact staging for diagnosis.
            pins.close_all()
            if staging_owned:
                shutil.rmtree(staging, ignore_errors=True)
            raise

        _publish(staging, final)
        published = final

        # Rewrite the recorded destinations from staging to the published set.
        for entry in outcome.entries:
            if entry.destination is not None:
                entry.destination = final / entry.destination.relative_to(staging)
        outcome.set_dir = final
        outcome.leftover_stagings = leftovers

        try:
            _fsync_path(dest)
        except OSError as exc:
            # The rename already happened, so the set IS visible. Removing it
            # would throw away a backup that is very probably intact; the honest
            # outcome is "published, durability unknown" and a failing exit.
            raise BackupDurabilityError(
                f"backup set {final} was published but the destination directory could not be "
                f"flushed ({exc}); its durability across a power loss is unknown",
                final,
            ) from exc

        counts = outcome.counts()
        say(
            "backup set "
            f"{final.name}: "
            + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        )
        say(
            f"write.lock block: waited {lock_info['wait_seconds']}s, held {lock_info['held_seconds']}s "
            "(a caller that already holds write.lock keeps it past this block). "
            "SQLite targets were captured inside that window; each file is transactionally "
            "consistent. Alignment across files covers only writers that honour write.lock "
            "(billing.db and some scripts do not, see issue #141)."
        )
    except _CallbackError as cf:
        raise cf.exc
    except (BackupError, TimeoutError):
        raise
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(_describe_failure(data_dir, final, published, exc)) from exc
    return outcome


_SINGLE_TARGETS: tuple[BackupTarget, ...] = (
    BackupTarget("single.db", "single.db", "sqlite", "단일 SQLite 저장소"),
    BackupTarget("billing.db", "billing.db", "sqlite", "billing_events, 단일 root 안의 별도 파일"),
)

_DELETE_TRACE_MESSAGE = "삭제 저널 단위(B5)가 준비되지 않은 상태에서 삭제 흔적이 있다"


def _atomic_backup_operations(conn) -> list[list[Any]]:
    """원자 완료 이력과 세대 종료를 백업 경계에서 검증한다."""
    from opencrab.pack.load import _verify_atomic_delete_evidence

    rows = conn.execute(
        "SELECT operation_id,pack_id,incarnation,state,result_json,evidence_json FROM pack_delete_operations ORDER BY operation_id"
    ).fetchall()
    full = {row[0]: row for row in conn.execute(
        "SELECT operation_id,pack_id,incarnation,predecessor FROM pack_delete_operations"
    )}
    if conn.execute("SELECT 1 FROM pack_delete_active LIMIT 1").fetchone():
        raise BackupError(f"{_DELETE_TRACE_MESSAGE}: active deletion remains")
    ended = set()
    for operation_id, pack_id, incarnation, state, result_json, evidence_json in rows:
        try:
            if state != "committed":
                raise ValueError("pending deletion")
            result = json.loads(result_json)
            _verify_atomic_delete_evidence(evidence_json, operation_id, incarnation, result, pack_id)
            identity = (pack_id, incarnation)
            if identity in ended or full[operation_id][3] is not None:
                raise ValueError("atomic generation has a predecessor or successor")
            ended.add(identity)
            if conn.execute("SELECT 1 FROM packs WHERE incarnation=?", (incarnation,)).fetchone():
                raise ValueError("atomic generation remains registered")
        except Exception as exc:
            raise BackupError(f"{_DELETE_TRACE_MESSAGE}: deletion is not a verified atomic completion") from exc
    return [list(row) for row in rows]


def _require_no_delete_journals(data_dir: Path) -> None:
    journals = data_dir / "delete-pack-journals"
    if _present(journals) and (journals.is_symlink() or not journals.is_dir() or any(journals.iterdir())):
        raise BackupError(f"{_DELETE_TRACE_MESSAGE}: delete-pack-journals가 비어 있지 않다")


def _require_no_delete_traces(data_dir: Path, staged_single: Path) -> list[list[Any]]:
    """포착한 DB에서는 검증한 원자 완료 이력만 허용한다."""
    _require_no_delete_journals(data_dir)
    conn = sqlite3.connect(staged_single.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return _atomic_backup_operations(conn)
    finally:
        conn.close()


def backup_single_root(
    data_dir: str | Path,
    dest_dir: str | Path | None,
    *,
    settings: Any | None = None,
    lock_timeout: float | None = None,
    on_event: Callable[[str], None] | None = None,
) -> BackupOutcome:
    """단일 SQLite root의 롤백 지점 세트를 만든다(#671 B6).

    세트에는 single.db, billing.db, MANIFEST.json만 담는다. 매니페스트에 single_db_recovery 블록을
    쓰고 게시 전에 verify_backup_set으로 검증한다. 순서는 hold_single_file(결속과 공유 수명 잠금),
    write.lock, 스냅샷 고정이다. 체크포인트를 명령하지 않는다. 백업 연결이 마지막 연결이면 닫을 때 SQLite가
    체크포인트한다. 목적지는 root 밖 디렉터리여야 한다.
    정지 상태는 강제하지 않는다(#718). write.lock을 얻은 뒤 billing.db.lock을 얻고 두 파일을 포착한 다음 함께 푼다.
    서비스가 도는 중에 만든 세트는 두 파일을 같은 커밋 시점으로 담는다. 범위는 두 잠금을 지키는 쓰기와 롤백 저널 모드의 billing.db다.
    lock_timeout은 두 잠금의 얻기에 각각 쓴다.

    원본 표가 없어진 DB는 hold_single_file이 거부한다(#954). 잠금을 기다리는 동안 없어질 수 있으므로 포착한
    사본도 게시 전에 확인한다. 거부하지 않으면 자동 백업이 손상된 세트로 보존 한도를 채워 온전한 세트를 밀어낸다.
    """
    from opencrab.locking import file_lock, write_lock
    from opencrab.stores._single_file import reject_single_root_under
    from opencrab.stores.factory import hold_single_file

    data_dir = _data_folder(data_dir)
    say = _guard_callback(on_event or (lambda _msg: None))
    timeout = _resolve_timeout(lock_timeout)
    final: Path | None = None
    published: Path | None = None
    try:
        if settings is None:
            try:
                from opencrab.config import get_settings

                settings = get_settings().at_folder(data_dir)
            except Exception as exc:
                raise BackupError(f"cannot read backup configuration ({exc})") from exc
        single_file = getattr(settings, "single_sqlite_file", "")
        if not single_file:
            raise BackupError("단일 SQLite 설정(SINGLE_SQLITE_FILE)이 없다")
        if not data_dir.is_dir():
            raise BackupError(f"data directory does not exist: {data_dir}")
        if os.path.realpath(data_dir) != os.path.dirname(os.path.realpath(single_file)):
            raise BackupError(f"{_DATA_DIR_MISMATCH}: {data_dir}")
        if dest_dir is None:
            raise BackupError("단일 모드 백업은 root 밖 목적지(--to)가 필요하다")
        dest = Path(dest_dir)
        if dest.is_symlink():
            raise BackupError(f"destination is a symlink, refusing to use it: {dest}")
        if not dest.is_dir():
            raise BackupError(f"destination directory does not exist: {dest}")
        reject_single_root_under(dest)
        if not _directory_fsync_supported(dest):
            raise BackupError(f"cannot fsync a directory under {dest}, so a published set could not be made durable")
        if not (data_dir / "billing.db").is_file():
            raise BackupError(f"billing.db가 root에 없다: {data_dir}")
        targets = list(_SINGLE_TARGETS)
        _require_free_space(dest, data_dir, _estimate_bytes(targets, data_dir), [data_dir])

        with hold_single_file(settings) as shared:
            leftovers = _leftover_stagings(dest)
            for p in leftovers:
                say(
                    "! staging directory left by an earlier run or in use by another backup; "
                    f"make sure none is using it, then remove it manually: {p}"
                )
            set_id = _new_set_id()
            staging = dest / f"{_STAGING_PREFIX}{set_id}"
            final = dest / f"{_SET_PREFIX}{set_id}"
            if final.exists() or final.is_symlink():
                raise BackupError(f"backup set already exists, refusing to overwrite: {final}")
            pins = _SnapshotPins(min(_SNAPSHOT_OPEN_TIMEOUT, timeout))
            jobs: list[_Job] = []
            staging_owned = False
            wait_started = time.monotonic()
            try:
                with ExitStack() as locks:
                    locks.enter_context(write_lock(str(data_dir), timeout=timeout))
                    acquired = time.monotonic()
                    acquired_at = datetime.now(UTC)
                    # #718: billing.db is a rollback-journal file whose event writers (queries) do not
                    # take write.lock. Hold its own lock, inside write.lock, until both captures are done.
                    try:
                        locks.enter_context(file_lock(_BILLING_LOCK, str(data_dir), timeout=timeout))
                    except TimeoutError as exc:
                        raise TimeoutError(
                            f"timed out after {timeout}s waiting for {_BILLING_LOCK} in {data_dir} "
                            f"(waited {time.monotonic() - acquired:.1f}s while holding write.lock). "
                            "Wait for the lock to become available, then run this again."
                        ) from exc
                    billing_acquired = time.monotonic()
                    os.mkdir(staging, 0o700)
                    staging_owned = True
                    outcome = _run_targets(targets, data_dir, staging, final, say, timeout,
                                           pins=pins, jobs=jobs, single_delete_guard=True)
                released = time.monotonic()
                lock_info = {
                    "wait_seconds": round(acquired - wait_started, 3),
                    "billing_lock_wait_seconds": round(billing_acquired - acquired, 3),
                    "held_seconds": round(released - acquired, 3),
                    "acquired_at": acquired_at.isoformat(timespec="milliseconds"),
                    "released_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                }
                checked: dict[str, str] = {}

                def check_once(copy: Path) -> None:
                    # #1115: the only integrity_check of this copy. ``immutable`` reads the database
                    # file alone, so the check sees the bytes that the sha256 before it covers.
                    # The same stat values before both and after both tie the two together.
                    mark = _stat_mark(copy)
                    checked[copy.name] = _hash_file(copy)
                    _readonly_integrity(copy)
                    if _stat_mark(copy) != mark:
                        raise BackupError(f"{copy.name} changed during its check")

                _finish_jobs(jobs, pins, staging, say, timeout, verify=check_once)
                conn = sqlite3.connect((staging / "single.db").resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
                try:
                    shared.require_source_tables(conn)
                    operations = _atomic_backup_operations(conn)
                finally:
                    conn.close()
                recovery = {
                    "backup_id": secrets.token_hex(16),
                    "database": "single.db",
                    "billing": "billing.db",
                    "journals": {},
                    "operations": operations,
                }
                outcome.manifest = _write_manifest(
                    staging, outcome, set_id=set_id, lock_info=lock_info, recovery=recovery, checked=checked
                )
                verify_backup_set(staging, trust_recorded_check=True)
                shutil.copymode(data_dir, staging)
                _fsync_tree(staging)
                extra = {path.name for path in staging.iterdir()} - {*checked, MANIFEST_NAME}
                if extra:
                    # A -wal, -shm or -journal file changes what SQLite reads from the checked file.
                    raise BackupError(f"unexpected files beside the copies: {', '.join(sorted(extra))}")
            except BaseException:
                pins.close_all()
                if staging_owned:
                    shutil.rmtree(staging, ignore_errors=True)
                raise
            _publish(staging, final)
            published = final
            for entry in outcome.entries:
                if entry.destination is not None:
                    entry.destination = final / entry.destination.relative_to(staging)
            outcome.set_dir = final
            outcome.leftover_stagings = leftovers
            try:
                _fsync_path(dest)
            except OSError as exc:
                raise BackupDurabilityError(
                    f"backup set {final} was published but the destination directory could not be "
                    f"flushed ({exc}); its durability across a power loss is unknown",
                    final,
                ) from exc
        sizes = ", ".join(f"{e.label}={e.destination.stat().st_size}" for e in outcome.entries if e.destination)
        say(f"backup set {final.name}: {sizes}; single_db_recovery 블록을 기록하고 verify_backup_set을 통과했다")
        say(
            "write.lock과 billing.db.lock을 쥔 채 포착했다. 두 잠금을 지키는 쓰기에 대해 두 파일은 같은 커밋 시점이다"
            "(롤백 저널 모드 billing.db 기준). 복원 전 서비스 정지 확인은 운영 절차의 몫이다."
        )
    except _CallbackError as cf:
        raise cf.exc
    except (BackupError, TimeoutError):
        raise
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, (sqlite3.Error, OSError)):
            raise BackupError(_describe_failure(data_dir, final, published, exc)) from exc
        raise BackupError(str(exc)) from exc
    return outcome


def _describe_failure(
    data_dir: Path, final: Path | None, published: Path | None, exc: BaseException
) -> str:
    """Say what is known about the set after a failure, by looking, not assuming.

    A failed ``os.rename`` does not prove nothing was published: on a network
    filesystem the server can apply the rename and the client still receive
    an error. So the set directory is probed here instead of trusting the
    ``published`` flag alone.
    """
    if published is not None:
        return f"backup set {published} was published, but a later step failed ({exc})"
    if final is None:
        # Failed before the set was even named: nothing can exist.
        return f"backup of {data_dir} failed and no set was published ({exc})"
    state = _set_state(final)
    if state == "unknown":
        return (
            f"backup of {data_dir} failed ({exc}); whether a set was published "
            "could not be determined"
        )
    if state == "present":
        return (
            f"the publishing rename of {final} reported an error ({exc}) but the set "
            "directory exists; its state is unknown, treat it as unverified"
        )
    return f"backup of {data_dir} failed and no set was published ({exc})"


def _set_state(final: Path) -> Literal["present", "absent", "unknown"]:
    """Whether the set directory exists, without hiding a failed lookup.

    A True/False lookup such as ``Path.is_dir()`` folds "missing" and,
    depending on the Python version, some lookup errors into False, and
    could turn a permission problem on the destination into "no set was
    published". ``stat`` makes the three cases explicit: only
    FileNotFoundError means absent, any other OSError means unknown.
    """
    try:
        final.stat()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    return "present"


def _run_targets(
    targets: Iterable[BackupTarget],
    data_dir: Path,
    staging: Path,
    final: Path,
    say: Callable[[str], None],
    timeout: float,
    *,
    pins: _SnapshotPins,
    jobs: list[_Job],
    single_delete_guard: bool = False,
) -> BackupOutcome:
    """Capture every target while write.lock is held (#510).

    Directory and opaque targets, and SQLite files that are not in WAL mode,
    are copied here. A WAL SQLite file is only pinned (a read snapshot is
    opened) and queued in ``jobs``; its bytes are copied after this function's
    lock block ends. Every inventory SQLite copy is verified later, from ``jobs``.
    A directory copy checks its top-level ``chroma.sqlite3`` inside the lock block,
    when that is a regular file.
    """
    outcome = BackupOutcome(set_dir=final)
    # Keyed on (resolved source, destination), NOT the source alone. Deduping
    # by source discarded an aliased target's own slot: with
    # VECTOR_DB_FILE=alias.db symlinked to graph.db the set held only
    # graph.db, so restoring into an empty directory left no alias.db and the
    # vector store could not reopen -- while the backup reported success.
    # Two destinations do not collide, so there is nothing to dedupe.
    seen_sources: dict[tuple[Path, Path], Path] = {}

    for target in targets:
        source = _source_for(target, data_dir)

        if target.kind == "excluded":
            if source.exists():
                outcome.entries.append(
                    BackupEntry(target.label, "excluded", source=source, note=target.reason)
                )
                say(f"  excluded  {target.label} -- {target.reason}")
            else:
                outcome.entries.append(BackupEntry(target.label, "skipped", note="not present"))
            continue

        if not _present(source):
            outcome.entries.append(BackupEntry(target.label, "skipped", note="not present"))
            continue

        resolved = source.resolve()
        destination = _destination_for(target, source, data_dir, staging)
        if (resolved, destination) in seen_sources:
            # The same file AND the same slot, e.g. VECTOR_DB_FILE naming a
            # core file outright. Copying again would collide on the
            # destination and add nothing.
            outcome.entries.append(
                BackupEntry(
                    target.label,
                    "skipped",
                    note=f"same file and same slot as an earlier target, already backed up to "
                    f"{seen_sources[(resolved, destination)].name}",
                )
            )
            continue

        _require_contained(destination.parent, staging)
        _make_parents(destination.parent, staging, data_dir, target)
        if destination.exists() or destination.is_symlink():
            # Reachable for a pathological configuration: a relative
            # VECTOR_DB_FILE pointing INSIDE a directory store (say
            # "chroma/vectors.db") lands where that store's copytree already
            # wrote. Name the configuration rather than leaving the operator
            # with a bare path collision.
            raise BackupError(
                f"backup target already exists in the set: {destination}. "
                f"Target {target.label!r} resolves to a path another target already "
                f"wrote; check whether it is configured inside another store's directory."
            )

        if target.kind == "sqlite":
            guard = single_delete_guard and target.location == "single.db"
            from opencrab.pack import delete_journal

            with delete_journal.journal_lock(data_dir, timeout=timeout) if guard else nullcontext():
                if guard:
                    _require_no_delete_journals(data_dir)
                journal_mode, snapshot = pins.open_snapshot(source)
                if guard and snapshot is not None:
                    _atomic_backup_operations(snapshot.connection)
                if snapshot is None:
                    backup_sqlite(source, destination, deadline=time.monotonic() + timeout)
                    if guard:
                        _require_no_delete_traces(data_dir, destination)
                    capture = "copied_under_lock"
                    note = "online .backup() under write.lock + integrity_check"
                else:
                    capture = "wal_snapshot"
                    note = "online .backup() from a pinned WAL snapshot + integrity_check"
            entry = BackupEntry(
                target.label,
                "verified",
                source=source,
                destination=destination,
                note=note,
                capture=capture,
                journal_mode=journal_mode,
            )
            jobs.append(_Job(entry, source, destination, snapshot))
            seen_sources[(resolved, destination)] = destination
            outcome.entries.append(entry)
            continue

        status: Status
        if target.kind == "directory":
            if target.location == "delete-pack-journals":
                # 삭제 저널의 저장(임시 파일과 교체)과 완료 정리(unlink)는 저널 잠금 아래에서
                # 일어난다. 같은 잠금 아래에서 복사해야 열거와 복사 사이에 파일이 바뀌지 않는다(#682).
                from opencrab.pack import delete_journal

                with delete_journal.journal_lock(data_dir, timeout=timeout):
                    _copy_directory(source, destination)
            else:
                _copy_directory(source, destination)
            status = "unverified"
            note = _directory_note(target, destination, source)
        else:  # opaque
            if source.is_dir():
                _copy_directory(source, destination)
            else:
                shutil.copy2(source, destination)
            status = "unverified"
            note = (
                "byte-wise copy: not a SQLite database, so this is not a consistent snapshot"
            )

        seen_sources[(resolved, destination)] = destination
        outcome.entries.append(
            BackupEntry(target.label, status, source=source, destination=destination, note=note)
        )
        say(f"  {status:10} {target.label} -> {destination.relative_to(staging)}  ({note})")

    return outcome


def _finish_jobs(
    jobs: list[_Job],
    pins: _SnapshotPins,
    staging: Path,
    say: Callable[[str], None],
    timeout: float,
    *,
    verify: Callable[[Path], None] | None = None,
) -> None:
    """Copy the pinned snapshots, then verify the inventory SQLite copies in ``jobs``.
    Runs after this function's lock block has ended; a lock the caller holds itself stays held.

    Each snapshot connection is closed as soon as its copy ends, so the WAL of
    that database can be checkpointed again while the others are still being
    copied.

    ``verify`` replaces ``verify_sqlite`` as the check of one copy.
    """
    for job in jobs:
        snapshot = job.snapshot
        if snapshot is None:
            continue
        budget = max(timeout, snapshot.copy_bytes / _MIN_COPY_BYTES_PER_SECOND)
        backup_sqlite(
            job.source,
            job.destination,
            deadline=time.monotonic() + budget,
            src_conn=snapshot.connection,
            flush_every=_COPY_FLUSH_BYTES,
        )
        pins.close_checked(snapshot.connection)
    for job in jobs:
        (verify or verify_sqlite)(job.destination)
        say(
            f"  {job.entry.status:10} {job.entry.label} -> "
            f"{job.destination.relative_to(staging)}  ({job.entry.note})"
        )


def _copy_directory(source: Path, destination: Path) -> None:
    """Copy a directory store, preserving symlinks instead of following them.

    ``copytree``'s default follows links, which would pull content from
    outside the data directory into the backup. Preserving the link is the
    faithful snapshot; the link's TARGET content is not backed up, which the
    docs say out loud. The same rule applies to the catalog check below: a
    linked ``chroma.sqlite3`` is preserved and not verified, so nothing
    outside the set is read or written.

    A copied chroma catalog that FAILS ``integrity_check`` aborts the whole
    backup. "Could not fully verify" and "known to be bad" are different
    facts: a passing catalog still proves nothing about the HNSW index and
    segment files, which is why the entry stays ``unverified``, but a failing
    one is positive evidence that the copy is unusable. Publishing that as a
    success let the migration overwrite the live store next, leaving the
    operator holding a backup already known to be broken.
    """
    shutil.copytree(source, destination, symlinks=True)
    catalog = destination / "chroma.sqlite3"
    # A catalog that is itself a preserved link is NOT verified: ``is_file()``
    # follows links, and ``verify_sqlite`` opens its target read-write, so
    # the check would read (and, with a hot journal, WRITE) something outside
    # the set -- and abort the backup when the target is missing or not
    # SQLite, contradicting "preserve internal links, never follow them".
    if catalog.is_symlink():
        return
    if catalog.is_file():
        try:
            verify_sqlite(catalog)
        except BackupError as exc:
            raise BackupError(
                f"the copied chroma catalog at {catalog} is not usable ({exc}). "
                "Refusing to publish a backup whose vector catalog is already known bad."
            ) from exc


def _directory_note(target: BackupTarget, destination: Path, source: Path) -> str:
    """Describe the copy. Verification already happened in ``_copy_directory``.

    Kept description-only on purpose: when this function both verified and
    described, a failed catalog check turned into a warning inside a string
    and the backup was published anyway.
    """
    note = (
        "directory copy: consistent only if nothing wrote to it during the run "
        "(this version never writes to it; stop any older version that does)"
    )
    inner = destination / "chroma.sqlite3"
    if inner.is_symlink():
        note += (
            "; its chroma.sqlite3 is a preserved symlink and was NOT verified "
            "(the link target was not followed or verified)"
        )
    elif inner.is_file():
        # Reaching here means it already passed; a failure aborted the run.
        note += "; its chroma.sqlite3 passes integrity_check, which does not prove the "
        note += "HNSW index and segment files agree with it"
    else:
        note += "; it holds no chroma.sqlite3 catalog to check"
    if source.is_symlink():
        # Links found INSIDE a directory store are preserved as links, but the
        # store's own top-level link is followed: an operator who relocated
        # the store to another volume wants its contents, and a backup holding
        # only a link would be useless. Announce the asymmetry rather than
        # leaving it for someone to discover during a restore.
        note += (
            f"; NOTE this target is itself a symlink and was followed to "
            f"{source.resolve()} (links found inside it are preserved as links)"
        )
    return note


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _single_mode_settings(data_dir: str | None = None) -> Any | None:
    """단일 SQLite 설정이면 그 settings를, 아니거나 읽지 못하면 None을 돌려준다.

    ``data_dir``을 주면 그 폴더의 배치를 본다. 설정의 폴더와 배치가 다를 수 있다(#973).
    """
    try:
        from opencrab.config import get_settings

        settings = get_settings()
        if data_dir is not None:
            settings = settings.at_folder(data_dir)
    except Exception:
        return None
    return settings if getattr(settings, "single_sqlite_file", "") else None


def _main(argv: list[str] | None = None) -> int:
    from opencrab.config import expand_user_path

    parser = argparse.ArgumentParser(
        prog="python -m opencrab.stores.backup",
        description=(
            "Back up the local store directory as one set while the services keep running. "
            "SQLite files are copied with the online backup API and each copy must pass "
            "PRAGMA integrity_check; directories are copied as they are. See the "
            "module docstring and docs/live-backup.md for exactly what is and is not "
            "guaranteed."
        ),
    )
    parser.add_argument(
        "--data-dir", type=expand_user_path,
        default=None,
        help="directory to back up (default: LOCAL_DATA_DIR from settings)",
    )
    parser.add_argument(
        "--to", type=expand_user_path,
        default=None,
        help=(
            "where to create the backup set (default: alongside the data in five-file mode; "
            "required outside the root in single mode). "
            "This is taken as the location you chose: it is not containment-checked, "
            "so a symlinked ancestor is followed. A single SQLite root is refused."
        ),
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print the canonical target inventory and exit without writing anything",
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "how long to wait for write.lock (and, in single mode, billing.db.lock) before giving up "
            f"(default: ${_TIMEOUT_ENV} or {DEFAULT_LOCK_TIMEOUT:g})"
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="LABEL",
        help=(
            "skip one inventory target by its label (see --list); repeatable. The set "
            "records an existing target as excluded and an absent one as skipped. The set "
            "holds no separate copy of it; content inside another target's copy stays."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "print one JSON object (the set's manifest plus set_dir) on stdout; "
            "progress messages go to stderr"
        ),
    )
    parser.add_argument(
        "--verify", type=expand_user_path,
        default=None,
        metavar="SET_DIR",
        help=(
            "check a published backup set against its MANIFEST.json instead of making "
            "one: the listed files exist with the recorded size and sha256, and the store "
            "databases copied with the online backup API pass integrity_check. Links are only "
            "checked to be links. SQLite files inside a copied directory (chroma/, docs/) get no "
            "integrity_check. The manifest itself is trusted. Writes nothing."
        ),
    )
    parser.add_argument(
        "--trust-recorded-check",
        action="store_true",
        help=(
            "with --verify: do not repeat integrity_check for a file whose sha256 matches and "
            "whose manifest entry says it passed when the set was made. For a set that was just "
            "made; leave it out to look for damage in an older set."
        ),
    )
    args = parser.parse_args(argv)

    settings = None

    if args.trust_recorded_check and args.verify is None:
        print("ERROR: --trust-recorded-check needs --verify", file=sys.stderr)
        return 1
    if args.verify is not None:
        try:
            report = verify_backup_set(args.verify, trust_recorded_check=args.trust_recorded_check)
        except BackupError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(report))
        else:
            print(
                f"OK {report['set']}: {report['files_verified']} file(s) match the manifest, "
                f"{len(report['sqlite_integrity_checked'])} SQLite file(s) pass integrity_check"
            )
            for rel in report["sqlite_integrity_recorded"]:
                print(f"  integrity_check not repeated (passed when the set was made): {rel}")
            for rel in report["unlisted"]:
                print(f"  unlisted (not in the manifest, not checked): {rel}")
        return 0

    if args.list:
        # Handled BEFORE resolving the data directory: listing the targets
        # does not need one, and resolving it would call get_settings()
        # outside the error handling below, so a malformed configuration
        # printed a traceback instead of the reason. local_data_dir_inventory
        # raises BackupError for that case on its own.
        try:
            if _single_mode_settings(args.data_dir) is not None:
                targets = list(_SINGLE_TARGETS)
            else:
                targets = local_data_dir_inventory(settings, data_dir=args.data_dir)
        except BackupError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        for t in targets:
            print(f"{t.kind:10} {t.label:24} {t.reason}")
        return 0

    data_dir = args.data_dir
    if data_dir is None:
        try:
            from opencrab.config import get_settings

            settings = get_settings()
        except Exception as exc:
            print(
                f"ERROR: cannot read the configuration to locate the data directory ({exc}). "
                "Pass --data-dir explicitly, or fix the configuration.",
                file=sys.stderr,
            )
            return 1
        data_dir = settings.local_data_dir

    # With --json, stdout carries only the final object; progress goes to stderr.
    progress_stream = sys.stderr if args.json else None

    single_settings = settings if getattr(settings, "single_sqlite_file", "") else _single_mode_settings(args.data_dir)
    if single_settings is not None and args.exclude:
        print("ERROR: 단일 모드 백업은 --exclude를 지원하지 않는다", file=sys.stderr)
        return 1

    try:
        # flush=True so a closed stdout fails HERE, inside the callback, not
        # silently at interpreter exit with a bare exit code.
        if single_settings is not None:
            outcome = backup_single_root(
                data_dir,
                args.to,
                settings=single_settings,
                lock_timeout=args.lock_timeout,
                on_event=lambda m: print(m, file=progress_stream, flush=True),
            )
        else:
            outcome = backup_data_dir(
                data_dir,
                args.to,
                settings=settings,
                lock_timeout=args.lock_timeout,
                exclude=args.exclude,
                on_event=lambda m: print(m, file=progress_stream, flush=True),
            )
        if args.json:
            print(json.dumps({"set_dir": str(outcome.set_dir), **outcome.manifest}), flush=True)
    except BackupDurabilityError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (BackupError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        # NOT from the backup: backup_data_dir converts its own OS failures
        # to BackupError. This is the print callback above (a closed stdout
        # raises BrokenPipeError), which the boundary re-raises unchanged.
        # The set may already be published; say so rather than guess.
        _detach_stdout()
        print(
            f"ERROR: output failed ({exc}); the backup may have run to completion, "
            "check the destination for a published set",
            file=sys.stderr,
        )
        return 1
    # skipped/unverified/excluded are the declared contract, not failures:
    # the summary names them and the run succeeds.
    try:
        # sys.stdout is None when fd 1 was closed outright (``>&-``); print()
        # was a no-op all along and there is nothing to flush.
        if sys.stdout is not None:
            sys.stdout.flush()
    except OSError as exc:
        _detach_stdout()
        print(f"ERROR: output failed after the backup ran ({exc})", file=sys.stderr)
        return 1
    return 0


def _detach_stdout() -> None:
    """Point stdout at /dev/null after a write failure.

    A BrokenPipeError leaves unflushed data in the buffer; the interpreter
    flushes again at exit, fails again, and turns the exit code into 120.
    Replacing the descriptor (the Python docs' recipe) makes that final
    flush succeed so the exit code we return is the one the user sees.
    """
    if sys.stdout is None:
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except OSError:
        pass


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess in tests
    raise SystemExit(_main())
