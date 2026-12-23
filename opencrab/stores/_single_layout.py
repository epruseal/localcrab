"""데이터 폴더가 단일 SQLite root인지 가리고, 새 root의 파일을 끊겨도 되는 순서로 놓는다(#973).

만들 때는 ``ledger.json``을 처음, ``single.db``를 마지막에 옮긴다. 그래서 옮기는 도중의 폴더에는 늘 대장이 있고
DB가 없다. 그런 폴더는 이 판도 이전 판도 열지 않는다. 다시 실행한 명령은 이 상태 하나만 보고, 적어 둔 목록의
남은 것을 마저 옮긴다. 첫 파일을 옮기기 전에 끊겼으면 임시 폴더를 버리고 처음부터 한다.

놓는 함수들은 호출자가 ``bootstrap.lock``을 쥐고 있다고 본다.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

LAYOUT_LOCK = "bootstrap.lock"
LEDGER = "ledger.json"
SINGLE = "single.db"
BILLING = "billing.db"
STAGING = "single-root.new"
_MOVES = "moves.json"
_OWNER = "made-by-localcrab"  # 이 표식이 있는 임시 폴더만 지운다.
_LOCKS = ("bootstrap.lock", "write.lock", "billing.db.lock")
_LIFETIME_LOCK = "single.db.lifetime.lock"
# 옮기는 순서다. 대장이 처음이고 DB가 마지막이다.
NEW_ROOT_FILES = (LEDGER, "manifest.json", "marker.json", _LIFETIME_LOCK, BILLING, SINGLE)

_SIDECARS = ("-wal", "-shm", "-journal")
# 임시 폴더에 있을 수 있는 이름의 전부다.
_STAGED = frozenset({
    _OWNER, _MOVES, f"{_MOVES}.tmp", *NEW_ROOT_FILES,
    *(f"{name}{suffix}" for name in (SINGLE, BILLING) for suffix in _SIDECARS),
})

_FIVE_FILE_STORES = ("graph.db", "doc_store.db", "opencrab.db")
_JOURNALS = "delete-pack-journals"
_DATA_NAMES = frozenset(
    f"{name}{suffix}" for name in (*_FIVE_FILE_STORES, "vectors.db", *NEW_ROOT_FILES) for suffix in ("", *_SIDECARS)
)


class LayoutError(RuntimeError):
    """폴더의 상태가 새 root를 놓는 규칙과 맞지 않는다."""


class StartedError(LayoutError):
    """첫 파일을 놓은 뒤에 실패했다."""


def detected_single_file(folder: str) -> str:
    """``folder``가 인가된 단일 root이면 ``single.db``의 실제 경로를, 아니면 빈 글을 돌려준다. 읽기만 한다.

    결속은 저장소를 여는 쪽이 검증한다. 다섯 파일의 이름이 함께 있거나, 옮기다 끊겼거나, 대장을 읽지 못하면 고르지 않는다. 그러면
    ``reject_single_root``가 그 폴더를 거부한다.
    """
    root = os.path.realpath(folder)
    path = os.path.join(root, SINGLE)
    if not os.path.lexists(path) or any(os.path.lexists(os.path.join(root, name)) for name in _FIVE_FILE_STORES):
        return ""
    if stopped_midway(root):
        return ""
    from opencrab.stores._single_file import decode_binding_json, read_binding_file

    try:
        folder_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            ledger = decode_binding_json(read_binding_file(folder_fd, LEDGER))
        finally:
            os.close(folder_fd)
    except (OSError, ValueError, RuntimeError):
        return ""
    return path if ledger.get("state") == "authorized" else ""


def stopped_midway(folder: str | os.PathLike[str]) -> bool:
    """첫 파일을 옮긴 뒤 마지막 파일을 다 옮기지 못한 폴더이면 참이다. 다 옮기고 목록만 남은 폴더는 온전하다."""
    def there(*parts: str) -> bool:
        return os.path.lexists(os.path.join(folder, *parts))

    return there(LEDGER) and there(STAGING, _MOVES) and (there(STAGING, SINGLE) or not there(SINGLE))


def refusal_advice(folder: str) -> str:
    """단일 root의 표식이 있는데 고를 수 없는 폴더에서 할 일을 한 문장으로 준다."""
    if stopped_midway(folder):
        return "A command that makes this folder stopped before its end. Run the same command again."
    mixed = [name for name in _FIVE_FILE_STORES if os.path.lexists(os.path.join(folder, name))]
    if mixed:
        return f"{' and '.join(mixed)} must not be in the folder of a single database. Find what wrote it, then move it away."
    if not os.path.lexists(os.path.join(folder, SINGLE)):
        return "ledger.json is there but single.db is missing. Restore it from a backup (docs/live-backup.md)."
    return ""


def other_names(root: Path, known: tuple[str, ...] = ()) -> list[str]:
    """``root``와 임시 폴더에서 이 모듈의 것이 아닌 이름을 찾는다. 하나라도 있으면 새 폴더가 아니다.

    잠금 파일, ``known``, 임시 폴더의 정해진 파일만 이 모듈의 것이다. 이름이 같아도 일반 파일이 아니면 아니다.
    """
    if not os.path.lexists(root):
        return []
    return [name for name in _strangers(root, {*_LOCKS, *known}) if name != STAGING] + _strangers_in_staging(root)


def data_names(root: Path, vector_file: str = "") -> list[str]:
    """``root``에 있는 이 제품의 데이터 이름을 찾는다. ``vector_file``은 ``VECTOR_DB_FILE``의 값이다.

    권한이 없어 볼 수 없는 이름은 있는 것으로 센다.
    """
    def there(name: str) -> bool:
        try:
            return bool(os.listdir(root / name)) if name == _JOURNALS else bool(os.lstat(root / name))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True

    custom = {f"{vector_file}{suffix}" for suffix in ("", *_SIDECARS)} if vector_file else set()
    return sorted(name for name in _DATA_NAMES | custom | {_JOURNALS} if there(name))


def has_separate_files(names: list[str]) -> bool:
    """``data_names``의 결과에 다섯 파일의 그래프, 문서, SQL 저장소가 하나라도 있으면 참이다."""
    return any(name in _FIVE_FILE_STORES for name in names)


def intruders(root: Path, command: str, known: tuple[str, ...] = ()) -> list[str]:
    """``command``가 만드는 root에 있으면 안 되는 이름. ``init``의 폴더에는 이 제품의 것이 아닌 파일이 함께 있어도 된다."""
    found = other_names(root, known)
    if command != "init":
        return found
    ours = {*data_names(root), *_LOCKS}
    return [name for name in found if name in ours or name.split("/")[0] == STAGING]


def made_meanwhile(settings: Any) -> bool:
    """검사하는 동안 다른 프로세스가 ``settings``의 폴더에 root를 만들었거나 만드는 중이면 참이다."""
    if stopped_midway(settings.local_data_dir):  # 끝난 root는 아래에서 보이도록 먼저 본다.
        return True
    settings.detect_single_file()
    return settings.single_file_detected


def _strangers(folder: Path, known: set[str] | frozenset[str]) -> list[str]:
    def regular(name: str) -> bool:
        try:
            info = os.lstat(folder / name)
            return stat.S_ISREG(info.st_mode) and (info.st_nlink == 1 or name not in _LOCKS)  # 잠금은 링크를 거부한다.
        except FileNotFoundError:  # 새 root를 연 프로세스가 곁파일을 지웠다.
            return True

    return sorted(name for name in os.listdir(folder) if name not in known or not regular(name))


def _strangers_in_staging(root: Path) -> list[str]:
    staging = root / STAGING
    if not os.path.lexists(staging):
        return []
    if staging.is_symlink() or not staging.is_dir():
        return [STAGING]
    if not os.listdir(staging):
        return []  # 표식을 쓰기 전에 끊긴 것이다.
    if not os.path.lexists(staging / _OWNER):
        return [STAGING]
    return [f"{STAGING}/{name}" for name in _strangers(staging, _STAGED)]


def discard_staging(root: Path) -> None:
    """이 모듈이 만든 임시 폴더를 지운다. 목록을 처음, 표식을 마지막에 지워 끊겨도 다시 지울 수 있다."""
    staging = root / STAGING
    foreign = _strangers_in_staging(root)
    if foreign:
        raise LayoutError(f"{', '.join(foreign)} was not made by this command. Move it away, then run the command again.")
    if os.path.lexists(staging):
        for path in sorted(staging.iterdir(), key=lambda item: (item.name == _OWNER, item.name != _MOVES)):
            os.unlink(path)
        staging.rmdir()


def _fsync(path: Path, flags: int = os.O_RDONLY) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_new(path: Path, data: bytes) -> None:
    """새 파일을 만들어 쓰고 동기화한다. 이미 있으면 실패한다."""
    with open(path, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def fresh_staging(root: Path) -> Path:
    """앞에서 끊긴 임시 폴더를 버리고 새로 만든다. 첫 파일을 옮긴 뒤에는 부르지 않는다."""
    if stopped_midway(root):
        raise LayoutError(refusal_advice(str(root)))
    discard_staging(root)
    staging = root / STAGING
    staging.mkdir(mode=0o700)
    write_new(staging / _OWNER, b"")
    return staging


@contextmanager
def staged(root: Path) -> Iterator[Path]:
    """새 임시 폴더를 준다. 첫 파일을 놓기 전에 실패하면 치운다."""
    staging = fresh_staging(root)
    try:
        yield staging
    except StartedError:
        raise
    except Exception:
        with suppress(OSError, LayoutError):
            discard_staging(root)
        raise


def table_counts(path: Path) -> dict[str, int]:
    """가상 표를 뺀 일반 표의 행 수(그림자 표는 일반 표로 센다). 읽기 전용 immutable로 연다."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND sql NOT LIKE 'CREATE VIRTUAL%' ORDER BY name"
        )]
        return {name: conn.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in names}


def _bind_database(path: Path, identity: dict[str, str]) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM single_file_metadata")
        conn.execute(
            "INSERT INTO single_file_metadata (root, database_path, db_uuid, generation) VALUES (?, ?, ?, ?)",
            tuple(identity[key] for key in ("root", "database", "db_uuid", "generation")),
        )
        conn.execute("COMMIT")
        busy, frames, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy or frames != done:
            raise LayoutError("the new database keeps frames in its WAL")
    left = [suffix for suffix in _SIDECARS if os.path.lexists(f"{path}{suffix}")]
    if left:
        raise LayoutError(f"the new database keeps a side file: {', '.join(left)}")
    _fsync(path, os.O_RDWR)


def seal(root: Path, staging: Path, *, source: str) -> None:
    """임시 폴더의 두 DB에 새 식별자를 주고 대장, manifest, 표식을 쓴다. ``root``는 링크를 푼 경로다."""
    identity = {
        "root": str(root), "database": str(root / SINGLE),
        "db_uuid": secrets.token_hex(16), "generation": secrets.token_hex(16),
    }
    _bind_database(staging / SINGLE, identity)
    billing = staging / BILLING
    _fsync(billing, os.O_RDWR)

    def encoded(payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    manifest = encoded({
        "version": 1, **identity, "source": source, "tables": table_counts(staging / SINGLE),
        "billing": {"size": billing.stat().st_size, "sha256": _sha256(billing)},
    })
    digest = hashlib.sha256(manifest).hexdigest()
    write_new(staging / "manifest.json", manifest)
    write_new(staging / "marker.json", encoded(
        {"db_uuid": identity["db_uuid"], "generation": identity["generation"], "manifest_digest": digest}))
    write_new(staging / LEDGER, encoded({"state": "authorized", **identity, "manifest_digest": digest}))
    write_new(staging / _LIFETIME_LOCK, b"")
    for name in NEW_ROOT_FILES:
        (staging / name).chmod(0o600)


def place(root: Path, command: str) -> None:
    """임시 폴더의 파일과 그 sha256을 목록에 적은 뒤 차례로 옮긴다."""
    staging = root / STAGING
    draft = staging / f"{_MOVES}.tmp"
    files = {name: _sha256(staging / name) for name in NEW_ROOT_FILES}
    write_new(draft, json.dumps({"command": command, "files": files}).encode())
    os.rename(draft, staging / _MOVES)
    _fsync(staging)
    _fsync(root)
    _move_all(root, command)


def _move_all(root: Path, command: str) -> None:
    staging, started = root / STAGING, False
    try:
        for name in NEW_ROOT_FILES:
            old, new = staging / name, root / name
            if not os.path.lexists(old):
                if not os.path.lexists(new):
                    raise LayoutError(f"{name} is missing")
                continue
            # 링크를 걸고 옛 이름을 지운다. rename과 달리 그 사이에 생긴 파일을 덮어쓰지 않는다.
            try:
                os.link(old, new)
            except FileExistsError:
                if not os.path.samestat(os.lstat(old), os.lstat(new)):
                    raise LayoutError(f"another process made {name} in {root}") from None
            started = True
            _fsync(root)
            os.unlink(old)
            _fsync(staging)
        # 잠금을 지키지 않는 프로세스가 마지막 확인 뒤에 만든 파일을 찾는다. 새 root를 이미 연 프로세스의 곁파일은 괜찮다.
        sidecars = (f"{name}{suffix}" for name in (SINGLE, BILLING) for suffix in _SIDECARS)
        found = intruders(root, command, (*NEW_ROOT_FILES, *sidecars))
        if found:
            raise LayoutError(f"another process made {', '.join(found)} in {root}")
    except Exception as exc:
        if started:
            raise StartedError(str(exc)) from exc
        raise
    with suppress(OSError, LayoutError):  # 남아도 root는 온전하다.
        discard_staging(root)


def check_stopped(root: Path) -> str:
    """끊긴 폴더가 목록에 적은 그대로인지 보고 그 명령의 이름을 돌려준다. 읽기만 한다."""
    foreign = _strangers_in_staging(root)
    record = {} if foreign else json.loads((root / STAGING / _MOVES).read_bytes())
    if not isinstance(record, dict):
        raise LayoutError("the list of files to move is invalid")
    command, files = str(record.get("command")), record.get("files")
    found = foreign or intruders(root, command, NEW_ROOT_FILES)
    if found:
        raise LayoutError(f"{', '.join(found)} must not be in a folder that a command is making")
    if not isinstance(files, dict) or set(files) != set(NEW_ROOT_FILES):
        raise LayoutError("the list of files to move is invalid")
    for name in NEW_ROOT_FILES:
        places = [path for path in (root / STAGING / name, root / name) if os.path.lexists(path)]
        stats = [os.lstat(path) for path in places]
        # 두 곳에 있으면 링크를 걸고 끊긴 같은 파일이어야 한다.
        same = places and all(stat.S_ISREG(info.st_mode) and os.path.samestat(info, stats[0]) for info in stats)
        if not same or stats[0].st_nlink != len(places) or _sha256(places[0]) != files[name]:
            raise LayoutError(f"{name} is missing or is not the file that the stopped command made")
    return command


def unfinished(root: Path) -> bool:
    """다시 실행한 명령이 마저 할 폴더이면 참이다. 다 옮긴 root는 그 뒤로 바뀌지 않았을 때만 그렇다."""
    if stopped_midway(root) or not all(os.path.lexists(path) for path in (root / LEDGER, root / STAGING / _MOVES)):
        return stopped_midway(root)
    try:
        check_stopped(root)
    except (OSError, ValueError, LayoutError):
        return False
    return True


def finish_stopped(root: Path) -> str:
    """끊긴 옮기기를 마저 하고 그 명령의 이름을 돌려준다."""
    try:
        command = check_stopped(root)
        _move_all(root, command)
    except (OSError, ValueError) as exc:
        raise LayoutError(f"the stopped command could not be finished: {exc}") from exc
    return command
