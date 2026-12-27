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

from opencrab.observability.error_origin import NotStartedError, with_log_reason

if os.name == "nt":
    import msvcrt
else:
    import fcntl


logger = logging.getLogger(__name__)

LOCK_POLL_SECONDS = 0.1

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


def held_write_lock_dir() -> str | None:
    """Return the directory of the last write.lock this thread holds, if any."""
    for path in reversed(getattr(_held, "locks", {})):
        if os.path.basename(path) == "write.lock":
            return os.path.dirname(path)
    return None


def write_lock_data_dir() -> str:
    """The data directory whose ``write.lock`` this thread holds, else ``lock_data_dir()`` (#947).

    Some callers name the directory of the lock. The directory that a write is checked
    against must be the one whose lock excludes the other writers.
    """
    return held_write_lock_dir() or lock_data_dir()


@contextmanager
def short_lock_waits(seconds: float) -> Iterator[None]:
    """Bound every lock wait of this thread that names no timeout of its own (#959).

    For background work that can give up. A caller of a tool can wait for this thread, so
    this thread must not spend ``WRITE_LOCK_TIMEOUT`` on a busy lock first.
    """
    before = getattr(_held, "wait_bound", None)
    _held.wait_bound = seconds
    try:
        yield
    finally:
        _held.wait_bound = before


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
        reason = "WRITE_LOCK_TIMEOUT must be a finite, non-negative number of seconds"
        raise with_log_reason(ValueError(f"{reason}, got {value!r}"), reason)
    bound = getattr(_held, "wait_bound", None)
    return value if bound is None else min(value, bound)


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
        reason = "lock timeout must be a finite, non-negative number of seconds"
        raise with_log_reason(ValueError(f"{reason}, got {timeout!r}"), reason)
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


def _holder_text(lock_path: str) -> str:
    """Name the holder of write.lock from its record, without the lock path (#352, #909).

    The record is diagnostic: it may be absent, stale, or from a process that
    has since exited.
    """
    record = _read_holder_record(lock_path)
    if record is None:
        return "Holder: unknown (no readable record)."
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
        return "Holder: unknown (record present but unrecognized)."
    return "Holder: " + ", ".join(parts) + "."


def write_lock_busy_message(lock_path: str, timeout: float, holder: str | None = None) -> str:
    """Operator-facing text for a write.lock acquisition that timed out.

    The text ends with *holder*, or with the text of the record at *lock_path*.
    A stale record does not change the fact this message reports: the
    acquisition timed out.
    """
    return (
        f"timed out after {timeout}s waiting for {lock_path}. Another process "
        "holds write.lock while writing to the local stores. Wait for it to "
        f"finish, or stop it if it is stuck, then run this again. {holder or _holder_text(lock_path)}"
    )


def close_quietly(obj: object, what: str, *, log: object = None) -> None:
    """Close ``obj`` if it has a ``close``, without pinning it in this frame.

    Exists so callers never write ``close = getattr(obj, "close", None)``
    themselves (#140). A bound method keeps its object alive, so that local
    holds the object for as long as its frame does -- and on an exception the
    traceback holds the frame. A resource meant to die before a lock is
    released then outlives it. Here the reference dies with this frame instead.

    A failing close is logged and swallowed. ``log`` takes a logger; without one
    the message goes to this module's logger.
    """
    if obj is None:
        return
    close = getattr(obj, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001
        (log or logger).warning("%s close failed: %s", what, exc)
    finally:
        close = None
        obj = None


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
    # acquisition (write.lock, the lifetime locks, any `file_lock`/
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


class WriteLockBusyError(NotStartedError, TimeoutError):
    """The wait for write.lock ended without the lock (#1054).

    The write has not started, and the thread held no other named lock. The caller
    can send the write again. The class is a ``TimeoutError`` so that every handler
    of a busy lock still catches it. The message names the lock file, so a response
    carries only ``ADVICE``.
    """


class WriteLockWaitCancelledError(WriteLockBusyError):
    """The server is stopping, so a write gave up its wait for write.lock (#932)."""


# #932: a server that stops sets this flag. It is a plain attribute because a
# signal handler sets it, and a ``threading.Event`` takes a lock in ``set()``.
_write_lock_waits_cancelled = False
_WAIT_CANCELLED = (
    "the server is stopping: this write gave up its wait for write.lock before it "
    "started. Send it again when the server is back."
)


class LifetimeLockWaitCancelledError(TimeoutError):
    """The server is stopping, so it gave up its wait to open the single SQLite file (#943).

    Another process, for example a restore, holds the lifetime lock of the file. This
    process has not opened the file.
    """


_LIFETIME_WAIT_CANCELLED = (
    "the server is stopping: it gave up its wait for the lifetime lock before it "
    "opened the single SQLite file."
)


def cancel_write_lock_waits(cancelled: bool = True) -> None:
    """Make every wait for write.lock or a shared lifetime lock end at once (#932, #943).

    A holder of write.lock can wait for this process to end, for example a
    deployment script. A write that waits for the lock then keeps the server
    alive until the service manager kills it. A restore that holds the lifetime
    lock does the same to a server that opens the file. The flag stops only a wait
    for a BUSY lock, and only on a thread that holds no other named lock. Such a
    thread has written nothing. A free lock is still acquired. ``False`` clears
    the flag for the next server in the same process.
    """
    global _write_lock_waits_cancelled
    _write_lock_waits_cancelled = cancelled


def _acquire(
    fh: BinaryIO, *, shared: bool, timeout: float, cancelled: TimeoutError | None = None
) -> None:
    # ``cancelled`` is the error of a wait that a stopping server ends. None means that
    # nothing but the timeout ends the wait.
    # Only exclusive acquisitions write a holder record. A lifetime lock is held
    # SHARED by several readers at once (#671); recording on a shared
    # acquisition would let the last reader to enter overwrite an earlier
    # reader's record with a value that does not mean "holder" at all, since
    # there is no single holder to name.
    if os.name != "nt":
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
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
                if cancelled is not None and _write_lock_waits_cancelled:
                    raise cancelled from exc
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for file lock") from exc
                sleep(min(LOCK_POLL_SECONDS, remaining))

    # msvcrt has no reader/writer lock.  A shared request is therefore an
    # exclusive lock on Windows; callers must use a timeout so a second MCP
    # process gets a clear startup error instead of hanging forever.
    fh.seek(0, os.SEEK_END)
    if fh.tell() == 0:
        fh.write(b"\0")
        fh.flush()
    fh.seek(0)
    deadline = monotonic() + timeout
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            if not shared:
                _record_holder(fh)
            return
        except OSError as exc:
            if cancelled is not None and _write_lock_waits_cancelled:
                raise cancelled from exc
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for Windows file lock") from exc
            # Keep the last wait within the timeout, as on POSIX.
            sleep(min(LOCK_POLL_SECONDS, remaining))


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
        cancellable = filename == "write.lock" and not held
        try:
            _acquire(
                fh, shared=shared, timeout=max(0, deadline - monotonic()),
                cancelled=WriteLockWaitCancelledError(_WAIT_CANCELLED) if cancellable else None,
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
    # #943: a server opens the single file with a shared lifetime lock, at startup and at the
    # first call after it. The rule of write.lock applies: no other named lock on this thread.
    cancellable = lifetime and shared and not getattr(_held, "locks", None)
    try:
        _acquire(
            fh, shared=shared, timeout=timeout,
            cancelled=LifetimeLockWaitCancelledError(_LIFETIME_WAIT_CANCELLED) if cancellable else None,
        )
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
    already computed its own bound (the backup module) passes it explicitly and keeps that value.

    The ``TimeoutError`` -> :func:`write_lock_busy_message` conversion below
    covers ONLY the acquisition: a ``TimeoutError`` raised by the protected
    block itself must keep its own message, or an unrelated failure would be
    misreported as "another process holds write.lock".

    The converted error is a :class:`WriteLockBusyError` (#1054). A thread that
    holds another named lock gets a plain ``TimeoutError``: its operation can be
    half done, so the caller must not read the error as "nothing was written".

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
            holder = _holder_text(path)
            failure = (TimeoutError if held else WriteLockBusyError)(write_lock_busy_message(path, resolved, holder))
            # The message names the lock file. The log gets the holder without the path (#909).
            raise with_log_reason(failure, f"timed out after {resolved}s. {holder}") from exc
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
