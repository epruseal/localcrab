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
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from opencrab.locking import acquire_file_lock, file_lock, release_file_lock, write_lock
from opencrab.stores import _single_layout as layout
from opencrab.stores.single_create import (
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

    found = [source(name, root / name) for name in SOURCES if layout.entry_exists(root / name)]
    given = root / settings.vector_db_file
    vectors = Path(os.path.realpath(given.parent, strict=layout.entry_exists(given)), given.name)
    if layout.entry_exists(vectors):
        if vectors.is_relative_to(root):
            _movable(vectors, root)  # 폴더 안의 링크는 옮긴 뒤에 남는다.
        vectors = _vector_path(settings)
        if vectors == root / layout.BILLING:
            raise layout.LayoutError("VECTOR_DB_FILE is billing.db, and that file stays in the folder")
        if not any(os.path.samefile(vectors, item.path) for item in found):
            found.append(source(_VECTORS, vectors))
    return found


class RollbackNeeded(layout.LayoutError):
    """읽기 전용 연결이 되돌릴 수 없는 저널이 있다."""


@contextmanager
def _reading(path: Path, held: dict[Path, sqlite3.Connection] | None = None,
             *, action: str = "count owner packs") -> Iterator[sqlite3.Connection]:
    """잠근 파일은 다시 열지 않는다. 중첩해서 연 등록부의 오류에도 해당 파일 이름을 붙인다."""
    from opencrab.stores._legacy_data import _connect_read_only

    try:
        with nullcontext(held[path]) if held is not None else closing(_connect_read_only(path)) as conn:
            yield conn
    except sqlite3.Error as exc:
        if (held is None and isinstance(exc, sqlite3.OperationalError)
                and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK):
            raise RollbackNeeded(
                f"Cannot {action} because {path.name}-journal needs recovery. "
                f"--apply will roll back the journal and {action} before moving files."
            ) from exc
        raise layout.LayoutError(f"{path.name}: {exc}") from exc


def _check_tables(name: str, path: Path, held: dict[Path, sqlite3.Connection] | None = None) -> None:
    """저장소를 만들면 빠진 표가 빈 표로 생긴다. 그 전에 원본에서 표의 유실과 그래프 형식을 본다(#1456)."""
    from opencrab.stores._source_tables import SCHEMA_QUERY, lost_source_tables
    from opencrab.stores.single_merge import check_graph_schema

    graph = name == "graph.db"
    with _reading(path, held, action="check the graph schema" if graph else "check the source tables") as conn:
        if graph:
            check_graph_schema(conn)
        lost = lost_source_tables(conn.execute(SCHEMA_QUERY))
    if lost:
        raise layout.LayoutError(f"{name} lost source tables: {', '.join(lost)}. Restore the file from a backup (docs/live-backup.md)")


def check_import(settings: Settings, *, notices: list[str] | None = None) -> list[Source]:
    """가져올 수 있는 폴더인지 보고 원본을 돌려준다. DB는 읽기 전용으로 연다."""
    from opencrab.stores.backup import _raise
    from opencrab.stores.factory import refuse_unready_folder

    with _one_error():
        root = _refuse_settings(settings)
        _refuse_stopped(root)
        if settings.single_sqlite_file:
            raise layout.LayoutError("this folder already uses one file")
        refuse_unready_folder(settings)
        journals = root / "delete-pack-journals"
        if layout.entry_exists(journals) and (journals.is_symlink() or not journals.is_dir() or os.listdir(journals)):
            raise layout.LayoutError(
                "delete-pack-journals is not empty. Run the pack deletion that stopped again. Move the journals of completed "
                "deletions away"
            )
        kept = root / layout.KEPT
        # os.walk는 폴더 링크를 따라가지 않는다. 링크가 옮길 폴더를 가리키면 원본과 옮길 자리가 같은 파일이 된다(#1468).
        if layout.entry_exists(kept) and (
            kept.is_symlink() or not kept.is_dir()
            or any(files or any(os.path.islink(os.path.join(at, name)) for name in folders)
                   for at, folders, files in os.walk(kept, onerror=_raise))
        ):
            raise layout.LayoutError(f"{layout.KEPT} is there from an earlier import. Move it away")
        sources = _sources(settings, root)
        stay = [layout.BILLING] if layout.entry_exists(root / layout.BILLING) else []  # 새로 놓을 DB에는 남은 -wal이 섞인다.
        layout.refuse_intruders(root, layout.IMPORT, layout.side_files(*stay, *(item.kept for item in sources if item.kept)))
        for item in sources:
            try:
                _check_tables(item.name, item.path)
            except RollbackNeeded as exc:
                # 적용은 저널을 되돌린 잠근 연결로 다시 확인한다.
                if notices is not None:
                    notices.append(str(exc))
        need = 2 * sum(item.size for item in sources) + _SPARE
        free = shutil.disk_usage(root).free
        if free < need:
            raise layout.LayoutError(f"the copy and the new database need {need} bytes, and the file system has {free} bytes free")
        return sources


def _unowned_sources(conn: sqlite3.Connection, sources: list[Source], held: dict[Path, sqlite3.Connection] | None) -> int:
    """팩 색인에서 찾은 누락 후보만 본다. source가 있을 때만 등록부를 읽는다."""
    from opencrab.pack import audit

    table = audit._Table(conn, "doc_sources", "source_id", "metadata", False)
    registered: set[str] | None = None
    count = 0
    for (tag,) in conn.execute(f"SELECT {audit._source_tag(table)} FROM {table.scan} WHERE {table.unowned}"):
        if tag is not None and registered is None:
            path = next(item.path for item in sources if item.name == "opencrab.db")
            with _reading(path, held) as registry:
                registered = set()
                if registry.execute("PRAGMA main.table_info(packs)").fetchone():
                    registered = {str(row[0]) for row in registry.execute("SELECT pack_id FROM packs")}
        if audit._registered_source(tag, registered or ()) is None:
            count += 1
    return count


def owner_warning(settings: Settings, sources: list[Source], held: dict[Path, sqlite3.Connection] | None = None) -> str:
    """문서와 벡터의 소유 누락을 진단과 같은 식으로 센다. 잠근 파일은 다시 열지 않는다."""
    from opencrab.pack import audit

    counts = dict.fromkeys(("doc_nodes", "doc_sources", "vectors"), 0)
    warnings = []
    with _one_error():
        vector_path = _vector_path(settings)
        for item in sources:
            if item.name != "doc_store.db" and item.path != vector_path:
                continue
            with _reading(item.path, held) as conn:
                if item.name == "doc_store.db":
                    if conn.execute("PRAGMA main.table_info(doc_nodes)").fetchone():
                        table = audit._Table(conn, "doc_nodes", "node_id", "properties", False)
                        counts["doc_nodes"] = conn.execute(f"SELECT count(*) FROM {table.scan} WHERE {table.unowned}").fetchone()[0]
                    if conn.execute("PRAGMA main.table_info(doc_sources)").fetchone():
                        counts["doc_sources"] = _unowned_sources(conn, sources, held)
                if item.path == vector_path:
                    vectors, reason = audit._vectors(conn, settings.vector_collection)
                    if vectors is not None:
                        missing = [chunk for chunk, owner in vectors.owners.items() if owner is None]
                        if missing:
                            counts["vectors"] = conn.execute(
                                f"SELECT count(*) FROM {vectors.rowids} WHERE chunk_id IN (SELECT value FROM json_each(?))",
                                (json.dumps(missing),)).fetchone()[0]
                    elif reason == "vector_layout_unknown":
                        del counts["vectors"]
                        warnings.append("Cannot count vector owners. Check VECTOR_COLLECTION and the vector table.")
    if any(counts.values()):
        summary = ", ".join(f"{name}={count}" for name, count in counts.items())
        warnings.append(f"Rows without an owner pack: {summary}. "
                        "Check 'opencrab packs backfill-pack-id' first. It skips nodes without paths (nodes_skipped). "
                        "Use --assume-pack-id only if all skipped rows belong to one pack. "
                        "Apply the plan and reload the originals. For mixed packs, reload into an empty store instead.")
    if not warnings:
        return ""
    warnings.append("Only --apply --accept-unowned imports these rows unchanged. The single file can refuse later writes.")
    return " ".join(warnings)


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
    if busy or frames != done or layout.unmerged_side(path):
        raise layout.LayoutError(f"{path.name} keeps changes outside its main file")
    for suffix in ("-wal", "-journal", "-shm"):  # 이 연결은 -shm을 쓰지 않는다. 남은 것은 끊긴 프로세스의 것이다.
        Path(f"{path}{suffix}").unlink(missing_ok=True)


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
    path = _root(settings) / settings.vector_db_file
    # 있는 파일의 링크를 푸는 동안의 오류를 숨기면 다른 경로가 나온다. 그러면 벡터 없이 옮긴다(#1478).
    return Path(os.path.realpath(path, strict=layout.entry_exists(path)))


def missing_vectors(settings: Settings) -> str:
    """설정이 가리키는 벡터 DB가 없으면 그 경로를, 있으면 빈 글을 준다."""
    with _one_error():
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


def _import(settings: Settings, root: Path, run: _Run, accept_unowned: Callable[[str], None] | None) -> None:
    sources = check_import(settings)  # 잠금을 기다리는 동안 바뀌었을 수 있다.
    with tempfile.TemporaryDirectory(prefix="single-root.work-", dir=root) as folder:
        work = Path(folder)
        if not has_links(work):
            raise layout.LayoutError("the file system of the folder has no hard links")
        with _held([item.path for item in sources]) as held:
            for item in sources:
                _check_tables(item.name, item.path, held)
            warning = owner_warning(settings, sources, held)
            if warning:
                if accept_unowned is None:
                    raise layout.LayoutError(warning)
                accept_unowned(warning)
            layout.discard_staging(root)
            layout.drop_kept_folder(root)
            merged = _build(settings, held, sources, work)
            run.event("copy")
            moved = [item.kept for item in sources if item.kept]
            with layout.staged(root) as staging:
                os.rename(merged, staging / layout.SINGLE)
                if not layout.entry_exists(root / layout.BILLING):
                    os.rename(work / "five" / layout.BILLING, staging / layout.BILLING)
                layout.seal(root, staging, source=layout.IMPORT, moved=moved)
                for item in sources:
                    if item.kept:
                        _fold(item.path, held[item.path])
                ledger, *rest = layout.new_root_moves(staging)
                layout.place(root, layout.IMPORT, [ledger, *((name, f"{layout.KEPT}/{name}") for name in moved), *rest])
                run.event("place")
    _drop_caches(root, moved)


def import_folder(settings: Settings, *, accept_unowned: Callable[[str], None] | None = None) -> str:
    """가져오기를 하거나, 끊긴 가져오기를 마저 한다. 마친 명령의 이름을 돌려준다.

    ``accept_unowned``를 주면 소유 누락을 받아들이고 경고 문장을 이 함수에 넘긴다.
    """
    with _run(layout.IMPORT) as run:
        with _one_error():
            resumes = layout.unfinished(_root(settings))
        # 이미 보이는 까닭은 잠금 파일도 만들기 전에 거부한다. 옮기기 직전에 잠근 연결로 다시 본다.
        if not resumes:
            sources = check_import(settings)
            with suppress(RollbackNeeded):
                warning = "" if accept_unowned else owner_warning(settings, sources)
                if warning:
                    raise layout.LayoutError(warning)
        done = _place_import(settings, run, accept_unowned)
        _open_once(settings)
        run.event("check")
        return done


def _place_import(settings: Settings, run: _Run, accept_unowned: Callable[[str], None] | None) -> str:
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
                    _import(settings, root, run, accept_unowned)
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
            advice = layout.refusal_advice(str(root)) if layout.entry_exists(root / layout.LEDGER) else ""
            raise layout.LayoutError(advice or "this folder does not use one file")
        moved = json.loads((root / "manifest.json").read_bytes()).get("moved")
        if not isinstance(moved, list) or not moved:
            raise layout.LayoutError("this database was not made by 'opencrab storage import'")
        layout.refuse_lost_billing(root)
        for name in moved:
            kept = root / layout.KEPT / name
            try:
                _regular(kept)
            except FileNotFoundError:
                raise layout.LayoutError(f"{layout.KEPT}/{name} is missing. Nothing was changed") from None
            layout.refuse_unmerged(root, f"{layout.KEPT}/{name}")
            _check_tables(name, kept)
            for side in layout.side_files(name):  # 남은 -wal은 되돌린 DB에 섞인다.
                if layout.entry_exists(root / side):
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
