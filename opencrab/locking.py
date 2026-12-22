"""Cross-process locks for writes to a local data directory."""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from datetime import UTC, datetime
from time import monotonic, sleep
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl


logger = logging.getLogger(__name__)

_process_locks: dict[str, threading.RLock] = {}
_process_locks_guard = threading.Lock()
_held = threading.local()
_lifetime_handles_lock = threading.Lock()
_lifetime_handles: dict[BinaryIO, tuple[str, int, bool]] = {}


def lock_data_dir() -> str:
    """Return and create the data directory used by the shared locks."""
    data_dir = os.environ.get("LOCAL_DATA_DIR")
    if data_dir:
        from opencrab.config import expand_user_path

        # #67: os.environ.get() 직독 분기는 Settings 의 field_validator 를 거치지
        # 않으므로, "~"/"~user" 를 여기서 직접 펼치지 않으면 os.makedirs 가 CWD
        # 밑에 문자 그대로 "~" 디렉터리를 만든다. get_settings() 를 우회하는
        # 기존 계약(테스트의 monkeypatch 즉시 반영, lru_cache stale 회피)은
        # 그대로 유지한다 — get_settings() 는 호출하지 않는다.
        data_dir = expand_user_path(data_dir)

        # #67 PR 리뷰 지적: 펼친 값을 환경변수에 되쓰지 않으면,
        # opencrab.pack.live_data.require_live_data() 는 여전히 원시(물결 붙은)
        # 문자열을 그대로 검사한다(그 함수는 "값을 어떤 방식으로도 변형하지
        # 않는다"는 동결 불변식이 있어 손대지 못한다). 구버전 버그가 CWD 밑에
        # 남긴 문자 그대로의 "~/..." 디렉터리가 있으면, 가드는 그 스테일
        # 디렉터리를 보고 통과하지만 실제 쓰기는 여기서 만든 HOME 하위 디렉터리로
        # 간다 — 가드와 실제 쓰기 대상이 갈라진다. lock_data_dir() 은 모든 MCP
        # 쓰기 도구에서 require_live_data() 보다 먼저 실행되는 유일한 공유
        # 지점이므로(_write_lock() 이 write_lock(_lock_data_dir()) 형태로
        # 인자를 먼저 평가), 여기서 환경변수를 펼친 값으로 되써 두면 이후 모든
        # 원시 직독 지점이 같은 경로를 보게 된다.
        os.environ["LOCAL_DATA_DIR"] = data_dir
    else:
        from opencrab.config import get_settings

        data_dir = get_settings().local_data_dir
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def write_lock_data_dir() -> str:
    """The data directory whose ``write.lock`` this thread holds, else ``lock_data_dir()`` (#947).

    Some callers name the directory of the lock. The directory that a write is checked
    against must be the one whose lock excludes the other writers.
    """
    for path in reversed(getattr(_held, "locks", {})):
        if os.path.basename(path) == "write.lock":
            return os.path.dirname(path)
    return lock_data_dir()


def chroma_lock_wait_timeout() -> float:
    """Seconds to wait for chroma.lock before giving up with a clear error.

    One derivation for every waiter (#140), so a future change cannot move one
    site and leave another behind. It exceeds CHROMA_LOCK_TIMEOUT because a
    peer blocked on chroma.lock while holding write.lock takes that long to
    withdraw; waiting less would mistake a normal hand-off for a stuck peer.

    Factored out as a function so tests can shorten the bound without feeding
    the product an abnormal setting.
    """
    from opencrab.config import get_settings

    return get_settings().chroma_lock_timeout + 60.0


def default_lock_wait_timeout() -> float:
    """Seconds to wait for a named file lock when the caller omits ``timeout``.

    One derivation for every ``file_lock``/``acquire_file_lock`` caller that
    does not choose its own bound (#69) -- write.lock among them, but also
    the per-store ``<name>.db.lock`` files. Before this, an omitted timeout
    meant ``fcntl.flock(LOCK_EX)`` with no bound at all, so one slow or
    crashed holder could stall every other acquirer of that lock forever.

    Validated the same way an explicit timeout is (see ``_resolve_timeout``)
    so a poisoned ``WRITE_LOCK_TIMEOUT`` (NaN, inf, negative) cannot recreate
    the unbounded wait through the *default* path instead of an explicit one
    (#291, found reviewing this same defect class).
    """
    from opencrab.config import get_settings

    value = get_settings().write_lock_timeout
    if not math.isfinite(value) or value < 0:
        raise ValueError(
            f"WRITE_LOCK_TIMEOUT must be a finite, non-negative number of seconds, got {value!r}"
        )
    return value


def _resolve_timeout(timeout: float | None) -> float:
    """Fill in the default wait bound, or validate a caller-supplied one (#69, #291).

    ``None`` no longer means "wait forever" -- it means "use
    ``default_lock_wait_timeout()``". ``file_lock`` and ``acquire_file_lock``
    are the only two places a raw ``timeout`` argument becomes a lock
    acquisition, so resolving it here is the one place that covers every
    caller, including ones that bypass ``write_lock()`` and call
    ``file_lock`` directly.

    NaN and +inf are rejected even when the caller supplies them: both defeat
    the ``remaining <= 0`` deadline check the same way an absent timeout
    does, just as a value instead of an omission (#291). A negative value
    could satisfy that check immediately, but that would hide a caller bug
    behind lock behaviour indistinguishable from "no wait", so it is
    rejected too rather than silently treated as zero.
    """
    if timeout is None:
        return default_lock_wait_timeout()
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError(
            f"lock timeout must be a finite, non-negative number of seconds, got {timeout!r}"
        )
    return timeout


#: Upper bound on how much of write.lock this reads back (#352 review).
#: A real holder record is a few hundred bytes of JSON. A file past this size
#: is corrupt, foreign, or from a mixed-version deployment -- not a record
#: this code can trust -- so it is treated as unreadable rather than fully
#: read into memory. Without this bound, an oversized write.lock would make
#: a best-effort diagnostic read allocate unbounded memory or run long,
#: right when it must stay cheap: this call happens only after the caller
#: already gave up waiting on the lock.
_MAX_HOLDER_RECORD_BYTES = 65536


def _read_holder_record(lock_path: str) -> dict[str, object] | None:
    """Best-effort read of the diagnostic holder record left at *lock_path*.

    Reads WITHOUT taking the lock. By the time this is called, the caller has
    already given up waiting -- waiting on the lock again here would revive
    the very wait this function exists to explain. Because it reads without
    the lock, it can observe another process's write from ``_record_holder()``
    mid-flight (a torn write). That is treated exactly like corrupt JSON
    below: this function's contract is to absorb every kind of failure, not
    to distinguish between them.

    Reads at most ``_MAX_HOLDER_RECORD_BYTES`` bytes. A file that has more
    left unread past that bound is treated as unreadable, the same as
    corrupt JSON -- see ``_MAX_HOLDER_RECORD_BYTES`` for why.

    Returns ``None`` if the file is missing, empty, unreadable, oversized,
    not valid JSON, or parses to something other than a JSON object. A
    diagnostic read must never replace a lock-wait timeout with a new
    exception. All of these failure paths log (at ``debug``, since a
    record-not-found state is often just "no exclusive holder yet", not an
    anomaly) but guard the logging call itself the same way
    ``safe_tool_error()`` does (``opencrab/mcp/tools/_registry.py``), so a
    failure in logging cannot propagate either.

    By the time this runs, the caller has already given up waiting, so
    *lock_path* is no longer protected by anything the way an in-progress
    acquisition is -- the same substituted-path precondition the write-side
    symlink and hard-link defenses on ``_open_lock`` above answer for
    (#352 review, PR #384 round 5). Left as a plain ``open()``, a lock path
    swapped for a FIFO would block this read until a writer opens the other
    end, turning a best-effort diagnostic into an unbounded hang right where
    its own contract promises the opposite. ``O_NONBLOCK`` (regular files
    are unaffected by it) plus the ``S_ISREG`` check below close that off;
    the ``O_NOFOLLOW``/``islink`` guard mirrors ``_open_lock``'s symlink
    defense for the same reason.
    """
    try:
        if not _HAS_O_NOFOLLOW and os.path.islink(lock_path):
            raise OSError(errno.ELOOP, "lock path is a symlink", lock_path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(lock_path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EPERM, "lock path is not a regular file", lock_path)
            data = os.read(fd, _MAX_HOLDER_RECORD_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > _MAX_HOLDER_RECORD_BYTES:
            try:
                logger.debug(
                    "lock holder record at %s exceeds %d bytes; treating as unreadable",
                    lock_path,
                    _MAX_HOLDER_RECORD_BYTES,
                )
            except Exception:  # noqa: BLE001 - a logging failure must not block either
                pass
            return None
        record = json.loads(data)
    except Exception as exc:  # noqa: BLE001 - diagnostic only, must not replace the timeout
        try:
            logger.debug("failed to read lock holder record from %s: %s", lock_path, exc)
        except Exception:  # noqa: BLE001 - a logging failure must not block either
            pass
        return None
    if not isinstance(record, dict):
        try:
            logger.debug("lock holder record at %s is not a JSON object: %r", lock_path, record)
        except Exception:  # noqa: BLE001 - a logging failure must not block either
            pass
        return None
    return record


def write_lock_busy_message(lock_path: str, timeout: float) -> str:
    """Operator-facing text for a write.lock acquisition that timed out.

    Appends pid/start time/purpose when a readable holder record exists
    (#352). The record is diagnostic: it may be absent, stale, or from a
    process that has since exited. That does not change the fact this
    message reports: the acquisition timed out.
    """
    base = (
        f"timed out after {timeout}s waiting for {lock_path}. Another process "
        "holds write.lock while writing to the local stores. Wait for it to "
        "finish, or stop it if it is stuck, then run this again."
    )
    record = _read_holder_record(lock_path)
    if record is None:
        return base + " Holder: unknown (no readable record)."
    parts = []
    pid = record.get("pid")
    started_at = record.get("started_at")
    purpose = record.get("purpose")
    if isinstance(pid, int):
        parts.append(f"pid={pid}")
    if isinstance(started_at, str):
        parts.append(f"started_at={started_at}")
    if isinstance(purpose, str):
        parts.append(f"purpose={purpose}")
    if not parts:
        return base + " Holder: unknown (record present but unrecognized)."
    return base + " Holder: " + ", ".join(parts) + "."


def chroma_lock_busy_message(lock_path: str, timeout: float) -> str:
    """Operator-facing text for a chroma.lock wait that timed out.

    Deliberately does NOT name the kind of holder. An exclusive claim is
    blocked both by a server holding the lock SHARED and by another migration
    or loader holding it EXCLUSIVE, and the lock API cannot tell them apart.
    Asserting the first would send an operator to the wrong place in the
    second.
    """
    return (
        f"timed out after {timeout}s waiting for {lock_path}. Another process "
        "holds chroma.lock: either a server or command has the local chroma "
        "store open (shared), or another migration or pack load holds it "
        "exclusively. Stop that process, then run this again."
    )


@contextmanager
def chroma_lock_held(
    data_dir: str, *, shared: bool, timeout: float | None = None
) -> Iterator[None]:
    """Hold chroma.lock for a block, converting an acquisition timeout.

    The conversion covers ONLY the acquisition. A timeout raised by anything
    inside the block -- write.lock, say -- keeps its own message, because
    telling an operator to stop the chroma holder would send them to the wrong
    process.
    """
    if timeout is None:
        timeout = chroma_lock_wait_timeout()
    path = _lock_path("chroma.lock", data_dir)
    # ExitStack rather than __enter__/__exit__ by hand. It does NOT make
    # acquisition and cleanup registration atomic -- enter_context() calls
    # __enter__ and only then pushes the exit callback, so the same
    # interrupt window survives one level down. Nothing in Python closes it.
    # What this buys is that the release is arranged by the stdlib on every
    # reachable path, including BaseException and generator finalisation,
    # instead of by three hand-written branches that must each stay correct.
    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock("chroma.lock", data_dir, shared=shared, timeout=timeout)
            )
        except TimeoutError as exc:
            raise TimeoutError(chroma_lock_busy_message(path, timeout)) from exc
        yield


def close_quietly(obj: object, what: str, *, log: object = None, reraise: bool = False) -> None:
    """Close ``obj`` if it has a ``close``, without pinning it in this frame.

    Exists so callers never write ``close = getattr(obj, "close", None)``
    themselves (#140). A bound method keeps its object alive, so that local
    holds the object for as long as its frame does -- and on an exception the
    traceback holds the frame. A resource meant to die before a lock is
    released then outlives it. Here the reference dies with this frame instead,
    and the ``finally`` clears both names even when the exception is re-raised,
    so this helper's own frame never becomes the new anchor.

    ``reraise`` selects the caller's error contract, which is not uniform:
    the migration scripts swallow a failing close and carry on, while
    ``ChromaStore.close`` propagates it (a caller asked for the close and is
    entitled to learn it failed). ``log`` takes a logger; without one the
    message goes to this module's logger.
    """
    if obj is None:
        return
    close = getattr(obj, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - the policy is the caller's
        if reraise:
            raise
        (log or logger).warning("%s close failed: %s", what, exc)
    finally:
        close = None
        obj = None


# --- chroma.lock process-wide ownership on Windows (#140) -------------------
#
# POSIX needs none of this: LOCK_SH is a real shared lock, so several
# ChromaStore instances in one process hold it side by side and each releases
# its own handle. Windows has no reader/writer lock, so `_acquire` emulates a
# shared request as an EXCLUSIVE byte-range lock -- and a second local
# ChromaStore for the same path then waits on the first one in its OWN process
# until it times out. The combined REST + MCP app hits exactly that: REST
# startup builds one vector store, and the first store-using /mcp call lazily
# builds another.
#
# So on Windows the lock is taken ONCE per persist path per process and kept
# until the process exits. No refcount: nothing counts down, so no failure path
# can forget to, which is the trap issue #140 calls strictly worse than the
# defect it would fix.
#
# NOT VERIFIED ON WINDOWS. There is no Windows runner here, so the registry
# algorithm below is tested by injecting the platform decision, and the msvcrt
# behaviour itself is not exercised.
_chroma_registry: dict[str, BinaryIO] = {}
_chroma_registry_guard = threading.Lock()
_chroma_init_locks: dict[str, threading.RLock] = {}


@contextmanager
def chroma_init_guard(lock_path: str, *, windows: bool | None = None) -> Iterator[None]:
    """Serialise chroma client initialisation per path (Windows only).

    Covers acquisition AND the client init that follows, not just acquisition.
    Guarding only the acquisition leaves this interleaving: A registers, A is
    still initialising, B sees the registration and initialises with no lock at
    all, B succeeds, A then fails and retracts -- leaving B's live client
    unprotected. Holding the guard until A has succeeded or failed means B
    always reads a settled result.

    Re-entrant because the failure path releases under the same guard.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        yield
        return
    # Normalise the key the same way the registry does. Without this, two
    # aliases of one directory share a registry entry but get DIFFERENT guards,
    # which reopens the very interleaving this guard exists to close.
    key = os.path.realpath(os.path.abspath(lock_path))
    with _chroma_registry_guard:
        guard = _chroma_init_locks.setdefault(key, threading.RLock())
    with guard:
        yield


def acquire_chroma_lock(
    filename: str,
    data_dir: str,
    *,
    timeout: float | None = None,
    windows: bool | None = None,
) -> tuple[BinaryIO | None, bool]:
    """Acquire the shared chroma lock. Returns ``(handle, owns_registration)``.

    POSIX returns a fresh handle every time and ``False``: ownership is
    per instance and there is no registry.

    Windows registers the first handle for a path and returns ``True`` to that
    caller only. Later callers get ``(None, False)`` -- they neither hold nor
    may retract anything. That ownership flag matters: without it a LATER
    instance whose init fails would tear down the registration the FIRST one is
    still relying on.
    """
    if windows is None:
        windows = os.name == "nt"
    path = _lock_path(filename, data_dir)
    if not windows:
        return acquire_file_lock(filename, data_dir, shared=True, timeout=timeout), False
    with _chroma_registry_guard:
        if path in _chroma_registry:
            return None, False
    handle = acquire_file_lock(filename, data_dir, shared=True, timeout=timeout)
    with _chroma_registry_guard:
        existing = _chroma_registry.get(path)
        if existing is not None:
            release_file_lock(handle)
            return None, False
        _chroma_registry[path] = handle
    return handle, True


def release_chroma_lock(
    handle: BinaryIO | None,
    filename: str,
    data_dir: str,
    *,
    owns_registration: bool = False,
    initialisation_failed: bool = False,
    windows: bool | None = None,
) -> None:
    """Release a handle from :func:`acquire_chroma_lock`.

    POSIX releases every time -- the handle's lifetime is the instance's.

    Windows keeps a SUCCESSFUL registration for the life of the process and
    retracts it only when the owner's initialisation failed. If a plain
    ``close()`` retracted it, then A registering, B skipping and A closing
    first would strip the exclusion out from under a still-live B. The cost is
    that a Windows process holds the lock until it exits, so running the
    offline loader there means stopping the server -- which is that workflow's
    documented procedure anyway.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        if handle is not None:
            release_file_lock(handle)
        return
    if not (owns_registration and initialisation_failed):
        return
    path = _lock_path(filename, data_dir)
    with _chroma_registry_guard:
        registered = _chroma_registry.get(path)
        if registered is not handle:
            return
        del _chroma_registry[path]
    release_file_lock(handle)


def chroma_lock_dir(local_path: str) -> str:
    """Return the directory holding ``chroma.lock`` for a local chroma persist path.

    Every owner of a local chroma ``PersistentClient`` must agree on one lock
    file or the exclusion does not hold -- which is exactly the defect issue
    #140 exists to fix, so the derivation lives here rather than being
    reassembled at each call site.

    The convention it encodes: the factory
    (``opencrab/stores/factory.py:make_vector_store``) and both migration
    scripts build the persist path as ``<local_data_dir>/chroma``, so the
    parent of the persist path IS the data directory that already holds
    ``write.lock``. The offline batch loader takes its exclusive lock on that
    same ``<local_data_dir>/chroma.lock``.

    Only ``abspath`` is applied, deliberately. ``_lock_path`` below already
    resolves the finished lock-file path with ``realpath``, which unifies two
    processes reaching one data directory through different symlink aliases.
    Resolving the persist path itself instead would BREAK the agreement when
    ``<local_data_dir>/chroma`` is a symlink pointing elsewhere: the store
    would lock beside the link target while the migrations lock in
    ``local_data_dir``. Measured both ways; see tests for the pinned cases.
    """
    return os.path.dirname(os.path.abspath(local_path))


def _lock_path(filename: str, data_dir: str | None) -> str:
    # Only the DIRECTORY is resolved with realpath, not the final `filename`
    # component (#352 review, PR #384). Resolving the directory unifies two
    # processes that reach one data directory through different symlink
    # aliases -- see test_file_lock_creates_explicit_dir_and_normalizes_symlinks.
    # Resolving the filename component too would instead follow a symlink
    # planted AT the lock path itself (e.g. "write.lock" -> some unrelated
    # file the service account can write) to whatever it points at. Locking
    # that target was already possible before #352 and was harmless because
    # nothing wrote through it; #352 added a diagnostic holder record that
    # `_open_lock`/`_record_holder` now write into the opened handle, which
    # turns that old symlink alias into a write-and-truncate primitive on an
    # attacker-chosen file. Keeping the filename component literal, plus the
    # `O_NOFOLLOW` open below, closes that off at the one place every lock
    # acquisition (write.lock, chroma.lock, any `file_lock`/
    # `acquire_file_lock` caller) passes through.
    directory = os.path.realpath(os.path.abspath(data_dir or lock_data_dir()))
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, filename)


def _process_lock(path: str) -> threading.RLock:
    with _process_locks_guard:
        return _process_locks.setdefault(path, threading.RLock())


#: O_NOFOLLOW rejects opening *path* if its final component is a symlink,
#: atomically -- no separate lstat-then-open check that a symlink swap could
#: race (#352 review, PR #384). Not defined on Windows. An earlier version of
#: this comment argued Windows carries no equivalent risk because creating a
#: reparse point needs privilege; PR #384 review round 4 corrected that --
#: Developer Mode (or an account with the relevant privilege) lets an
#: unprivileged process create one, so the symlink attack `_lock_path`'s
#: docstring above describes still applies there. ``_open_lock`` below adds
#: an ``os.path.islink`` pre-check for that platform: not atomic, so a
#: symlink swap between the check and the open can still win the race, but
#: it is the best available without a win32 ``CreateFile`` call that opens
#: with ``FILE_FLAG_OPEN_REPARSE_POINT`` -- upgrade path if this ever gets a
#: Windows test runner to verify it against.
_HAS_O_NOFOLLOW = hasattr(os, "O_NOFOLLOW")
_OPEN_LOCK_FLAGS = os.O_RDWR | (os.O_NOFOLLOW if _HAS_O_NOFOLLOW else 0)


def _open_lock(path: str) -> BinaryIO:
    if not _HAS_O_NOFOLLOW and os.path.islink(path):
        raise OSError(errno.ELOOP, "lock path is a symlink", path)
    try:
        fd = os.open(path, _OPEN_LOCK_FLAGS)
    except FileNotFoundError:
        # O_CREAT without O_TRUNC keeps concurrent first-open calls from
        # clobbering the lock file before either process acquires it.
        fd = os.open(path, _OPEN_LOCK_FLAGS | os.O_CREAT, 0o666)
    try:
        # A hard link is a second name for the same inode, so O_NOFOLLOW
        # does not catch it (it never involves a symlink): opening
        # "write.lock" this way still opens the SAME data as the file
        # sharing that inode. #352's _record_holder() then writes and
        # truncates through it. Requiring nlink == 1 rejects that alias
        # (#352 review, PR #384 round 4), and requiring a regular file
        # rejects handing a FIFO, device, or other special file to the raw
        # lseek/write/ftruncate calls in _record_holder().
        st = os.fstat(fd)
        if st.st_nlink != 1 or not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EPERM, "lock path is not a dedicated regular file", path)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r+b")


def _record_holder(fh: BinaryIO) -> None:
    """Write a diagnostic holder record into the just-acquired exclusive lock file *fh*.

    Best-effort (#352). Any failure of this function is swallowed and logged,
    because a failure writing this diagnostic record must not fail the
    acquisition it is meant to describe.

    Call this ONLY for an exclusive (non-shared) acquisition, and ONLY right
    after ``fcntl.flock`` succeeds. The caller at this point IS the actual
    flock holder, so the record's ownership claim needs no separate proof
    (such as checking whether a recorded pid is still alive).

    Not cleared on release. The next exclusive holder simply overwrites it.
    Clearing it on release would reopen a window where "no holder" and "record
    not read yet" are indistinguishable, and closing that window would need
    wrapping the clear itself in a lock -- which returns to the same kind of
    atomicity problem the old sidecar file had.

    Uses ``os.lseek``/``os.write``/``os.ftruncate`` on the raw fd instead of
    ``fh.write()``/``fh.truncate()``/``fh.flush()``. ``fh`` is a buffered
    ``r+b`` file object (see ``_open_lock``): if ``fh.write()`` succeeds but a
    later ``fh.truncate()`` or ``fh.flush()`` fails (for example, disk full),
    the ``try/except`` below would swallow that exception, but dirty data
    stays in Python's internal buffer. That data then resurfaces as the SAME
    exception later, uncaught, when ``file_lock()``'s cleanup calls
    ``fh.close()`` -- corrupting an otherwise clean exit from an
    already-finished protected block. The raw fd calls bypass that buffer
    entirely, so a failure there cannot leave dirty state behind in ``fh``.
    ``os.pwrite`` is not available on Windows, so this uses the portable
    ``lseek`` + ``write`` pair instead; nothing downstream of this call reads
    the fd's position, so moving it is harmless on either platform.
    """
    try:
        record: dict[str, object] = {
            "pid": os.getpid(),
            "started_at": datetime.now(UTC).isoformat(),
        }
        purpose = getattr(_held, "pending_purpose", None)
        if purpose:
            record["purpose"] = purpose
        data = json.dumps(record).encode("utf-8")
        fd = fh.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
    except Exception as exc:  # noqa: BLE001 - diagnostic only, must not block acquisition
        try:
            logger.warning("failed to write lock holder record: %s", exc)
        except Exception:  # noqa: BLE001 - a logging failure must not block acquisition either
            pass


class WriteLockWaitCancelledError(TimeoutError):
    """The server is stopping, so a write gave up its wait for write.lock (#932).

    The write has not started. The caller can send it again. The class is a
    ``TimeoutError`` so that every handler of a busy lock still catches it.
    """


# #932: a server that stops sets this flag. It is a plain attribute because a
# signal handler sets it, and a ``threading.Event`` takes a lock in ``set()``.
_write_lock_waits_cancelled = False
_WAIT_CANCELLED = (
    "the server is stopping: this write gave up its wait for write.lock before it "
    "started. Send it again when the server is back."
)


def cancel_write_lock_waits(cancelled: bool = True) -> None:
    """Make every wait for write.lock in this process end at once (#932).

    A holder of write.lock can wait for this process to end, for example a
    deployment script. A write that waits for the lock then keeps the server
    alive until the service manager kills it. The flag stops only a wait for a
    BUSY write.lock, and only on a thread that holds no other named lock. Such a
    thread has written nothing. A free lock is still acquired. ``False`` clears
    the flag for the next server in the same process.
    """
    global _write_lock_waits_cancelled
    _write_lock_waits_cancelled = cancelled


def _acquire(
    fh: BinaryIO, *, shared: bool, timeout: float | None, cancellable: bool = False
) -> None:
    # Only exclusive acquisitions write a holder record. chroma.lock is held
    # SHARED by several readers at once (#140); recording on a shared
    # acquisition would let the last reader to enter overwrite an earlier
    # reader's record with a value that does not mean "holder" at all, since
    # there is no single holder to name.
    if os.name != "nt":
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if timeout is None:
            fcntl.flock(fh, operation)
            if not shared:
                _record_holder(fh)
            return

        deadline = monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, operation | fcntl.LOCK_NB)
                if not shared:
                    _record_holder(fh)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if cancellable and _write_lock_waits_cancelled:
                    raise WriteLockWaitCancelledError(_WAIT_CANCELLED) from exc
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for file lock") from exc
                sleep(min(0.1, remaining))

    # msvcrt has no reader/writer lock.  A shared request is therefore an
    # exclusive lock on Windows; callers must use a timeout so a second MCP
    # process gets a clear startup error instead of hanging forever.
    fh.seek(0, os.SEEK_END)
    if fh.tell() == 0:
        fh.write(b"\0")
        fh.flush()
    fh.seek(0)
    deadline = None if timeout is None else monotonic() + timeout
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            if not shared:
                _record_holder(fh)
            return
        except OSError as exc:
            if cancellable and _write_lock_waits_cancelled:
                raise WriteLockWaitCancelledError(_WAIT_CANCELLED) from exc
            if deadline is None:
                sleep(0.1)
                continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for Windows file lock") from exc
            # Same clamp as the POSIX branch: a flat sleep(0.1) would make a
            # timeout smaller than the poll interval overshoot by up to 100ms.
            sleep(min(0.1, remaining))


def _release(fh: BinaryIO) -> None:
    if os.name == "nt":
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def file_lock(
    filename: str,
    data_dir: str | None = None,
    *,
    shared: bool = False,
    timeout: float | None = None,
) -> Iterator[None]:
    """Hold a cross-process lock until the enclosed operation completes.

    The lock is re-entrant within a thread, so low-level writers and their
    endpoint/script callers can share one ownership boundary safely.

    ``timeout`` is resolved through ``_resolve_timeout`` before either the
    in-process ``threading.RLock`` or the OS-level flock is touched (#69),
    so an omitted timeout bounds BOTH waits instead of leaving one of them
    unbounded.
    """
    timeout = _resolve_timeout(timeout)
    path = _lock_path(filename, data_dir)
    process_lock = _process_lock(path)
    deadline = monotonic() + max(timeout, 0)
    if not process_lock.acquire(timeout=max(0, deadline - monotonic())):
        raise TimeoutError("timed out waiting for in-process file lock")
    try:
        held = getattr(_held, "locks", None)
        if held is None:
            held = _held.locks = {}
        current = held.get(path)
        if current is not None:
            if current[2] and not shared:
                raise RuntimeError("shared lock upgrade is not allowed")
            held[path] = (current[0] + 1, current[1], current[2])
            try:
                yield
            finally:
                depth, fh, held_shared = held[path]
                if depth == 1:
                    del held[path]
                else:
                    held[path] = (depth - 1, fh, held_shared)
            return

        # Three failure boundaries, deliberately separate: a failed open
        # must not close a handle that does not exist, a failed acquire
        # must close the handle but NOT unlock a region it never owned,
        # and a successful acquire must always unlock and close. Every one
        # of them still releases ``process_lock`` via the outer finally.
        fh = _open_lock(path)
        try:
            _acquire(
                fh, shared=shared, timeout=max(0, deadline - monotonic()),
                cancellable=filename == "write.lock" and not held,
            )
        except BaseException:
            fh.close()
            raise
        held[path] = (1, fh, shared)
        try:
            yield
        finally:
            held.pop(path, None)
            try:
                _release(fh)
            finally:
                fh.close()
    finally:
        process_lock.release()


def assert_lifetime_lock_order() -> None:
    """쓰기 또는 삭제 잠금보다 수명 잠금을 먼저 잡도록 확인한다."""
    for path in getattr(_held, "locks", {}):
        name = os.path.basename(path)
        if name == "write.lock" or (name.startswith("delete-pack-") and name.endswith(".lock")):
            raise RuntimeError("lifetime lock order violated")


def acquire_file_lock(
    filename: str,
    data_dir: str | None = None,
    *,
    shared: bool = False,
    timeout: float | None = None,
) -> BinaryIO:
    """Acquire a lock and return its open handle for lifetime-scoped use.

    ``timeout`` is resolved through ``_resolve_timeout`` (#69): an omitted
    timeout now bounds the wait instead of blocking on ``fcntl.flock``
    forever.
    """
    timeout = _resolve_timeout(timeout)
    path = _lock_path(filename, data_dir)
    lifetime = filename.endswith(".lifetime.lock")
    if lifetime and not shared:
        with _lifetime_handles_lock:
            if any(held_path == path and thread_id == threading.get_ident()
                   for held_path, thread_id, shared_lock in _lifetime_handles.values()
                   if shared_lock):
                raise RuntimeError("shared lifetime lock upgrade is not allowed")
    fh = _open_lock(path)
    try:
        _acquire(fh, shared=shared, timeout=timeout)
        if lifetime:
            with _lifetime_handles_lock:
                _lifetime_handles[fh] = (path, threading.get_ident(), shared)
    except BaseException:
        fh.close()
        raise
    return fh


def assert_exclusive_lifetime_lock(fh: BinaryIO, path: str) -> None:
    """현재 스레드가 요청한 독점 수명 잠금의 소유자인지 확인한다."""
    with _lifetime_handles_lock:
        if _lifetime_handles.get(fh) != (path, threading.get_ident(), False):
            raise RuntimeError("exclusive lifetime lock is not held")


def release_file_lock(fh: BinaryIO) -> None:
    """Release and close a handle returned by :func:`acquire_file_lock`."""
    try:
        _release(fh)
    finally:
        with _lifetime_handles_lock:
            _lifetime_handles.pop(fh, None)
        fh.close()


@contextmanager
def write_lock(
    data_dir: str | None = None, *, timeout: float | None = None, purpose: str | None = None
) -> Iterator[None]:
    """Serialise writes that share the local stores.

    An omitted ``timeout`` gets ``default_lock_wait_timeout()`` from
    ``file_lock`` (#69) -- it used to mean an unbounded wait. A caller that
    already computed its own bound (the backup module, a migration composing
    it with a chroma.lock wait) passes it explicitly and keeps that value.

    The ``TimeoutError`` -> :func:`write_lock_busy_message` conversion below
    covers ONLY the acquisition, the same restriction ``chroma_lock_held``
    documents for chroma.lock: a ``TimeoutError`` raised by the protected
    block itself must keep its own message, or an unrelated failure would be
    misreported as "another process holds write.lock".

    ``purpose`` (#352) is carried only into the diagnostic holder record.
    ``file_lock``'s signature is frozen (three other call sites depend on its
    exact shape), so it cannot be passed through that. Instead it travels
    through the thread-local ``_held.pending_purpose`` down to ``_acquire``.
    That value is set right before the ``file_lock()`` call and cleared the
    moment that call returns -- on success OR on ``TimeoutError`` -- rather
    than after the whole protected block (past ``yield``): leaving it set
    that long would let it leak into an unrelated lock (a per-store
    ``write_lock()``, say) acquired later on the same thread inside this
    block.
    """
    path = _lock_path("write.lock", data_dir or lock_data_dir())
    held = getattr(_held, "locks", {})
    if path not in held:
        from opencrab.stores._single_file import sqlite_unit_active

        if sqlite_unit_active():
            raise RuntimeError("write lock cannot enter an active SQLite unit of work")
        for held_path in held:
            name = os.path.basename(held_path)
            if name == "billing.db.lock" or (name.startswith("delete-pack-") and name.endswith(".lock")):
                raise RuntimeError("write lock order violated")
    with ExitStack() as stack:
        _held.pending_purpose = purpose
        try:
            stack.enter_context(file_lock("write.lock", data_dir, timeout=timeout))
        except WriteLockWaitCancelledError:
            raise  # not a timeout: keep its own message
        except TimeoutError as exc:
            resolved = timeout if timeout is not None else default_lock_wait_timeout()
            raise TimeoutError(write_lock_busy_message(path, resolved)) from exc
        finally:
            _held.pending_purpose = None
        yield


class StoreBootstrapLockTimeoutError(TimeoutError):
    """A SQLite store timed out while it waited for its bootstrap lock (#578).

    This class is a subclass of ``TimeoutError``, so existing handlers of
    ``TimeoutError`` still catch it. The message is the ``write_lock`` message.
    It names the lock file and, when the record is readable, the holder.

    A store uses this class to tell a busy lock from other failures. A busy
    lock must propagate. If the store hides it, the MCP context keeps an
    unavailable store and nothing retries it.
    """


@contextmanager
def store_bootstrap_lock(lock: AbstractContextManager[object]) -> Iterator[None]:
    """Hold *lock* for the schema bootstrap of a store and name a timeout (#578).

    The argument is the context manager that a store builds with
    ``write_lock`` or ``write_lock_for_store``. This function converts only the
    acquisition timeout. A ``TimeoutError`` from the protected block keeps its
    type and its message. Any other failure of the acquisition propagates
    without change.
    """
    with ExitStack() as stack:
        try:
            stack.enter_context(lock)
        except TimeoutError as exc:
            raise StoreBootstrapLockTimeoutError(str(exc)) from exc
        yield
