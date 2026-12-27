"""다섯 파일로 쓰던 데이터 폴더를 그 자리에서 단일 파일로 바꾸고 되돌린다(#973). ``opencrab storage import``가 쓴다.

가져오기는 원본 DB마다 SQLite의 독점 잠금을 쥔 채 백업 API로 복사하고, 사본을 합쳐 새 root를 만든 뒤 옛 파일을 보존 폴더로
옮긴다. 잠금은 옮기기가 끝날 때까지 쥔다. 그래서 복사한 뒤의 쓰기가 옛 파일에 남지 않는다. 이 프로세스가 원본을 따로 열었다
닫으면 그 잠금이 풀린다. 잠근 뒤에는 원본을 이름과 상태로만 본다.

``billing.db``는 두 배치가 같은 이름과 구조로 쓰므로 제자리에 둔다. 되돌리기는 단일 파일을 따로 치우고 옛 파일을 제자리로
옮긴다. 가져온 뒤에 쓴 내용은 치운 폴더에만 남는다.

첫 파일을 옮기기 전의 실패는 ``LayoutError``이고 폴더는 그대로다. 그 뒤의 실패는 ``StartedError``이며 같은 명령을 다시 실행한다.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from opencrab.locking import acquire_file_lock, file_lock, release_file_lock, write_lock
from opencrab.stores import _single_layout as layout
from opencrab.stores.single_create import (
    OLD_GRAPH,
    SOURCES,
    has_links,
    merge_files,
    separate_stores,
)

if TYPE_CHECKING:
    from opencrab.config import Settings

logger = logging.getLogger(__name__)

_VECTORS = "vectors.db"
_LOCK_WAIT = 5.0
_COPY_LIMIT = 24 * 3600.0
_SPARE = 64 * 1024 * 1024
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")  # 되돌릴 내용이 있는 롤백 저널의 첫 여덟 바이트


@dataclass(frozen=True)
class Source:
    """원본 DB 하나. ``kept``는 데이터 폴더 안의 상대 경로이고, 폴더 밖의 벡터 파일은 비어 있다."""

    name: str
    path: Path
    kept: str
    size: int


def _root(settings: Settings) -> Path:
    return Path(os.path.realpath(settings.local_data_dir))


@contextmanager
def _one_error() -> Iterator[None]:
    """설정, 파일, DB의 오류를 ``LayoutError`` 하나로 알린다."""
    from opencrab.stores.backup import BackupError

    try:
        yield
    except layout.LayoutError:
        raise
    except (OSError, RuntimeError, ValueError, sqlite3.Error, SQLAlchemyError, BackupError) as exc:
        raise layout.LayoutError(str(exc)) from exc


def _refuse_settings(settings: Settings) -> Path:
    if settings.storage_mode != "sqlite" or settings.vector_backend_resolved != "sqlite-vec":
        raise layout.LayoutError("one file needs STORAGE_MODE=sqlite and VECTOR_BACKEND=sqlite-vec")
    if settings.single_sqlite_file and not settings.single_file_detected:
        raise layout.LayoutError("SINGLE_SQLITE_FILE is set. Remove it. The product finds the single database in LOCAL_DATA_DIR")
    root = _root(settings)
    if not layout.platform_supports_single_file():
        raise layout.LayoutError("one file is not available on this platform")
    return root


def _refuse_stopped(root: Path) -> None:
    if layout.stopped_midway(root):
        raise layout.LayoutError(layout.refusal_advice(str(root)))


def _regular(path: Path) -> os.stat_result:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise layout.LayoutError(f"{path.name} must be a regular file with one link")
    return info


def _movable(path: Path, root: Path) -> None:
    if _regular(path).st_dev != os.stat(root).st_dev:
        raise layout.LayoutError(f"{path} is on another file system than the folder. Move the file into the folder first")


def _sources(settings: Settings, root: Path) -> list[Source]:
    def source(name: str, path: Path) -> Source:
        inside = path.is_relative_to(root)
        size = (_regular(path) if inside else os.stat(path)).st_size
        with suppress(FileNotFoundError):
            size += os.stat(f"{path}-wal").st_size
        return Source(name, path, str(path.relative_to(root)) if inside else "", size)

    found = [source(name, root / name) for name in SOURCES if os.path.lexists(root / name)]
    given = root / settings.vector_db_file
    vectors = Path(os.path.realpath(given.parent), given.name)
    if os.path.lexists(vectors):
        if vectors.is_relative_to(root):
            _movable(vectors, root)  # 폴더 안의 링크는 옮긴 뒤에 남는다.
        vectors = _vector_path(settings)
        if vectors == root / layout.BILLING:
            raise layout.LayoutError("VECTOR_DB_FILE is billing.db, and that file stays in the folder")
        if not any(os.path.samefile(vectors, item.path) for item in found):
            found.append(source(_VECTORS, vectors))
    return found


def check_import(settings: Settings) -> list[Source]:
    """가져올 수 있는 폴더인지 보고 원본을 돌려준다. 파일을 만들지 않는다."""
    from opencrab.stores._legacy_data import _connect_read_only
    from opencrab.stores.factory import refuse_unready_folder
    from opencrab.stores.local_graph_store import LocalGraphStore

    with _one_error():
        root = _refuse_settings(settings)
        _refuse_stopped(root)
        if settings.single_sqlite_file:
            raise layout.LayoutError("this folder already uses one file")
        refuse_unready_folder(settings)
        journals = root / "delete-pack-journals"
        if os.path.lexists(journals) and (journals.is_symlink() or not journals.is_dir() or os.listdir(journals)):
            raise layout.LayoutError(
                "delete-pack-journals is not empty. Run the pack deletion that stopped again. Move the journals of completed "
                "deletions away"
            )
        kept = root / layout.KEPT
        if os.path.lexists(kept) and (kept.is_symlink() or not kept.is_dir() or any(files for _at, _folders, files in os.walk(kept))):
            raise layout.LayoutError(f"{layout.KEPT} is there from an earlier import. Move it away")
        sources = _sources(settings, root)
        layout.refuse_intruders(root, layout.IMPORT, layout.side_files(layout.BILLING, *(item.kept for item in sources if item.kept)))
        for item in sources:
            if item.name != "graph.db":
                continue
            with closing(_connect_read_only(item.path)) as conn:
                # 빈 DB의 표는 적용할 때 사본에 만든다.
                if LocalGraphStore._classify_schema(conn) not in ("fresh", "target"):
                    raise layout.LayoutError(OLD_GRAPH)
        need = 2 * sum(item.size for item in sources) + _SPARE
        free = shutil.disk_usage(root).free
        if free < need:
            raise layout.LayoutError(f"the copy and the new database need {need} bytes, and the file system has {free} bytes free")
        return sources


@contextmanager
def _held(paths: list[Path]) -> Iterator[dict[Path, sqlite3.Connection]]:
    """DB마다 독점 잠금을 쥔 연결 하나를 연다. WAL의 DB는 다른 프로세스가 열고만 있어도 얻지 못한다."""
    from opencrab.stores._single_file import sqlite_busy_or_locked

    held: dict[Path, sqlite3.Connection] = {}
    try:
        for path in paths:
            held[path] = conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=1, isolation_level=None)
            try:
                conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                if not sqlite_busy_or_locked(exc):
                    raise
                raise layout.LayoutError(
                    f"{path.name} is open in another process. Stop every service and command that uses this folder, then try again"
                ) from exc
        yield held
    finally:
        for conn in held.values():
            conn.close()


def _fold(path: Path, conn: sqlite3.Connection) -> None:
    """WAL을 본체에 모두 반영하고 곁파일을 지운다. 파일을 옮기면 곁파일은 옛 자리에 남기 때문이다."""
    busy, frames, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    wal, journal = Path(f"{path}-wal"), Path(f"{path}-journal")
    left = wal.stat().st_size if os.path.lexists(wal) else 0
    if os.path.lexists(journal):  # 독점 잠금을 쥔 연결은 다 쓴 저널을 지우지 않고 머리만 지운다.
        with open(journal, "rb") as handle:
            left = left or handle.read(len(_JOURNAL_MAGIC)) == _JOURNAL_MAGIC
    if busy or frames != done or left:
        raise layout.LayoutError(f"{path.name} keeps changes outside its main file")
    for side in (wal, journal, Path(f"{path}-shm")):  # 이 연결은 -shm을 쓰지 않는다. 남은 것은 끊긴 프로세스의 것이다.
        side.unlink(missing_ok=True)


def _no_embedding(_texts: list[str]) -> list[list[float]]:
    raise RuntimeError("the import does not embed text")


def _check_vectors(settings: Settings, copy: Path) -> bool:
    """사본의 벡터 표가 설정과 맞는지 본다. vec0 표가 하나도 없으면 거짓이다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore, _is_vec0

    with closing(sqlite3.connect(copy)) as conn:
        if not any(_is_vec0(row[0]) for row in conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table'")):
            return False
    with closing(SqliteVecStore(
        str(copy), _no_embedding, settings.embed_dim, settings.vector_collection, guard_existing_table=True,
    )) as store:
        if not store.available:
            raise layout.LayoutError("the vector table could not be opened")
    return True


def _build(settings: Settings, held: dict[Path, sqlite3.Connection], sources: list[Source], work: Path) -> Path:
    """원본을 복사해 단일 DB 하나를 만들고 그 경로를 돌려준다. 원본은 바꾸지 않는다."""
    from opencrab.stores.backup import backup_sqlite

    copies = work / "five"
    copies.mkdir()
    for item in sources:
        backup_sqlite(item.path, copies / item.name, deadline=time.monotonic() + _COPY_LIMIT, src_conn=held[item.path])
    with separate_stores(settings.at_folder(copies)):
        pass  # init만 한 폴더에 없는 파일과, 이전 판의 DB에 없는 표와 열을 만든다.
    # 벡터가 문서 DB에 있는 설정도 있다. 그래서 어느 사본이든 vec0 표가 있으면 본다.
    vector_copy = next((item.name for item in sources if item.path == _vector_path(settings)), None)
    vectors = vector_copy is not None and _check_vectors(settings, copies / vector_copy)
    files = [*SOURCES, *(item.name for item in sources if item.name == _VECTORS)]
    merged = work / layout.SINGLE
    merge_files(copies, merged, files, vectors=vectors, cache_kib=65536)
    return merged


def _vector_path(settings: Settings) -> Path:
    return Path(os.path.realpath(_root(settings) / settings.vector_db_file))


def missing_vectors(settings: Settings) -> str:
    """설정이 가리키는 벡터 DB가 없으면 그 경로를, 있으면 빈 글을 준다."""
    path = _vector_path(settings)
    return "" if path.exists() else str(path)


def _drop_caches(root: Path, names: list[str]) -> None:
    """옮긴 DB의 옛 이름 옆에 남은 벡터 색인 파일을 지운다. 다시 만들 수 있는 파일이다."""
    for name in names:
        for path in glob.glob(f"{glob.escape(str(root / name))}.*.anncache"):
            with suppress(OSError):
                os.unlink(path)


@dataclass
class _Run:
    run_id: str
    started: float
    mode: str

    def event(self, phase: str, error: BaseException | None = None) -> None:
        with suppress(Exception):
            record = {"schema": 1, "event": "storage_import", "run_id": self.run_id, "mode": self.mode,
                      "phase": phase, "elapsed": round(time.monotonic() - self.started, 3)}
            if error is not None:
                record["error_type"] = type(error).__name__
            logger.info(json.dumps(record))


@contextmanager
def _run(mode: str) -> Iterator[_Run]:
    run = _Run(uuid.uuid4().hex, time.monotonic(), mode)
    run.event("start")
    try:
        yield run
    except BaseException as exc:
        run.event("failed" if isinstance(exc, Exception) else "cancelled", exc)
        raise
    run.event("completed")


def _import(settings: Settings, root: Path, run: _Run) -> None:
    sources = check_import(settings)  # 잠금을 기다리는 동안 바뀌었을 수 있다.
    layout.discard_staging(root)
    layout.drop_kept_folder(root)
    with tempfile.TemporaryDirectory(prefix="single-root.work-", dir=root) as folder:
        work = Path(folder)
        if not has_links(work):
            raise layout.LayoutError("the file system of the folder has no hard links")
        with _held([item.path for item in sources]) as held:
            merged = _build(settings, held, sources, work)
            run.event("copy")
            moved = [item.kept for item in sources if item.kept]
            with layout.staged(root) as staging:
                os.rename(merged, staging / layout.SINGLE)
                if not os.path.lexists(root / layout.BILLING):
                    os.rename(work / "five" / layout.BILLING, staging / layout.BILLING)
                layout.seal(root, staging, source=layout.IMPORT, moved=moved)
                for item in sources:
                    if item.kept:
                        _fold(item.path, held[item.path])
                ledger, *rest = layout.new_root_moves(staging)
                layout.place(root, layout.IMPORT, [ledger, *((name, f"{layout.KEPT}/{name}") for name in moved), *rest])
                run.event("place")
    _drop_caches(root, moved)


def import_folder(settings: Settings) -> str:
    """가져오기를 하거나, 끊긴 가져오기를 마저 한다. 마친 명령의 이름을 돌려준다."""
    with _run(layout.IMPORT) as run:
        done = _place_import(settings, run)
        _open_once(settings)
        run.event("check")
        return done


def _place_import(settings: Settings, run: _Run) -> str:
    with _one_error():
        root = _refuse_settings(settings)
        with file_lock(layout.LAYOUT_LOCK, str(root), timeout=_LOCK_WAIT):
            if layout.unfinished(root):
                advice = layout.stopped_undo(root)
                if advice:
                    raise layout.LayoutError(f"an undo stopped before its end. {advice}")
                run.mode = "resume"
                done = layout.finish_stopped(root)
                run.event("place")
            else:
                done = layout.IMPORT
                with write_lock(str(root), timeout=_LOCK_WAIT):
                    settings.detect_single_file()
                    _import(settings, root, run)
        settings.detect_single_file()
    return done


def _open_once(settings: Settings) -> None:
    """새 root의 결속과 원본 표를 검증한다. 옛 파일은 보존 폴더에 있다."""
    from opencrab.stores.factory import hold_single_file

    try:
        with hold_single_file(settings) as shared:
            if shared is None:
                raise RuntimeError(layout.refusal_advice(settings.local_data_dir) or "the folder is not a single root")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        raise layout.StartedError(f"the new database does not open: {exc}") from exc


def check_undo(settings: Settings) -> list[str]:
    """되돌릴 수 있는 폴더인지 보고 옛 파일의 이름을 돌려준다. 하나라도 없으면 거부한다. 읽기만 한다."""
    with _one_error():
        root = _refuse_settings(settings)
        _refuse_stopped(root)
        if not settings.single_sqlite_file:
            advice = layout.refusal_advice(str(root)) if os.path.lexists(root / layout.LEDGER) else ""
            raise layout.LayoutError(advice or "this folder does not use one file")
        moved = json.loads((root / "manifest.json").read_bytes()).get("moved")
        if not isinstance(moved, list) or not moved:
            raise layout.LayoutError("this database was not made by 'opencrab storage import'")
        for name in moved:
            try:
                _regular(root / layout.KEPT / name)
            except FileNotFoundError:
                raise layout.LayoutError(f"{layout.KEPT}/{name} is missing. Nothing was changed") from None
            for side in layout.side_files(name):  # 남은 -wal은 되돌린 DB에 섞인다.
                if os.path.lexists(root / side):
                    raise layout.LayoutError(f"{side} is in the folder. Move it away")
        layout.refuse_intruders(root, layout.UNDO, {*layout.NEW_ROOT_FILES, *layout.side_files(layout.SINGLE, layout.BILLING)})
        return moved


def _undo(settings: Settings, root: Path, run: _Run) -> None:
    moved = check_undo(settings)
    aside = f"single-root.undone-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    single = root / layout.SINGLE
    with _held([single]) as held, layout.staged(root):
        _fold(single, held[single])
        database, *others = [name for name in reversed(layout.NEW_ROOT_FILES) if name != layout.BILLING]  # 끝이 대장이다.
        ledger = others.pop()
        layout.place(root, layout.UNDO, [
            *((name, f"{aside}/{name}") for name in (database, *others)),
            *((f"{layout.KEPT}/{name}", name) for name in moved),
            (ledger, f"{aside}/{ledger}"),
        ])
        run.event("place")
    _drop_caches(root, [layout.SINGLE])


def undo_import(settings: Settings) -> None:
    """옛 파일을 제자리로 되돌리거나, 끊긴 되돌리기를 마저 한다."""
    with _run(layout.UNDO) as run, _one_error():
        root = _refuse_settings(settings)
        with file_lock(layout.LAYOUT_LOCK, str(root), timeout=_LOCK_WAIT):
            if layout.unfinished(root) and layout.stopped_undo(root):
                run.mode = "resume"
                layout.finish_stopped(root)
                run.event("place")
            else:
                settings.detect_single_file()
                check_undo(settings)  # 아래의 잠금은 없는 파일을 만든다.
                try:
                    lifetime = acquire_file_lock(f"{layout.SINGLE}.lifetime.lock", str(root), timeout=0)
                except TimeoutError as exc:
                    raise layout.LayoutError(
                        "single.db is open in another process. Stop every service and command that uses this folder, then try again"
                    ) from exc
                try:
                    with write_lock(str(root), timeout=_LOCK_WAIT):
                        _undo(settings, root, run)
                finally:
                    release_file_lock(lifetime)
        settings.detect_single_file()
