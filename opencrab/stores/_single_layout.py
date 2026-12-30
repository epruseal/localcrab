"""데이터 폴더가 단일 SQLite root인지 가리고, 새 root의 파일을 끊겨도 되는 순서로 놓는다(#973).

만들 때는 ``ledger.json``을 처음, ``single.db``를 마지막에 옮긴다. 그래서 옮기는 도중의 폴더에는 늘 대장이 있고
DB가 없다. 그런 폴더는 이 판도 이전 판도 열지 않는다. 다시 실행한 명령은 이 상태 하나만 보고, 적어 둔 목록의
남은 것을 마저 옮긴다. 첫 파일을 옮기기 전에 끊겼으면 임시 폴더를 버리고 처음부터 한다.

가져오기는 같은 목록에 옛 파일을 보존 폴더로 옮기는 줄을 대장 바로 뒤에 넣는다. 되돌리기는 거꾸로 ``single.db``를
처음, 대장을 마지막에 치운다. 그래서 두 명령도 도중에는 대장만 있고 DB가 없다.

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

from opencrab.stores._single_file import (
    UnreadableFolderError,
    decode_binding_json,
    entry_stat,
    read_binding_file,
)

LAYOUT_LOCK = "bootstrap.lock"
LEDGER = "ledger.json"
SINGLE = "single.db"
BILLING = "billing.db"
STAGING = "single-root.new"
IMPORT = "import"
UNDO = "undo"
KEPT = "five-files.before-import"  # 가져오기가 옛 파일을 옮겨 두는 폴더
_MOVES = "moves.json"
_OWNER = "made-by-localcrab"  # 이 표식이 있는 임시 폴더만 지운다.
_LOCKS = ("bootstrap.lock", "write.lock", "billing.db.lock")
_LIFETIME_LOCK = "single.db.lifetime.lock"
# 옮기는 순서다. 대장이 처음이고 DB가 마지막이다.
NEW_ROOT_FILES = (LEDGER, "manifest.json", "marker.json", _LIFETIME_LOCK, BILLING, SINGLE)

_SIDECARS = ("-wal", "-shm", "-journal")
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")  # 되돌릴 내용이 있는 롤백 저널의 첫 여덟 바이트
# 임시 폴더에 있을 수 있는 이름의 전부다.
_STAGED = frozenset({
    _OWNER, _MOVES, f"{_MOVES}.tmp", *NEW_ROOT_FILES,
    *(f"{name}{suffix}" for name in (SINGLE, BILLING) for suffix in _SIDECARS),
})

_AGAIN = {IMPORT: "opencrab storage import --apply", UNDO: "opencrab storage import --undo --apply"}
_FIVE_FILE_STORES = ("graph.db", "doc_store.db", "opencrab.db")
_JOURNALS = "delete-pack-journals"
_DATA_NAMES = frozenset(
    f"{name}{suffix}" for name in (*_FIVE_FILE_STORES, "vectors.db", *NEW_ROOT_FILES) for suffix in ("", *_SIDECARS)
)


class LayoutError(RuntimeError):
    """폴더의 상태가 새 root를 놓는 규칙과 맞지 않는다."""


class StartedError(LayoutError):
    """첫 파일을 놓은 뒤에 실패했다."""


def platform_supports_single_file() -> bool:
    """이 OS에서 단일 파일의 결속을 확인할 수 있으면 참이다."""
    return hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")


def entry_exists(path: str | os.PathLike[str]) -> bool:
    """이름이 있으면 참이다. 링크를 따라가지 않는다. 알 수 없으면 ``UnreadableFolderError``다."""
    return entry_stat(path) is not None


def detected_single_file(folder: str) -> str:
    """``folder``가 인가된 단일 root이면 ``single.db``의 실제 경로를, 아니면 빈 글을 돌려준다. 읽기만 한다.

    결속은 저장소를 여는 쪽이 검증한다. 다섯 파일의 이름이 함께 있거나, 옮기다 끊겼거나, 이름이나 대장을 읽지 못하면 고르지 않는다.
    그러면 ``reject_single_root``가 그 폴더를 거부한다.
    """
    root = os.path.realpath(folder)
    path = os.path.join(root, SINGLE)
    try:
        if not entry_exists(path) or any(entry_exists(os.path.join(root, name)) for name in _FIVE_FILE_STORES):
            return ""
        if stopped_midway(root):
            return ""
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
    root = Path(folder)
    if not entry_exists(root / LEDGER):
        return False
    single = entry_stat(root / SINGLE)
    if single is None or single.st_nlink > 1:  # 되돌리기가 single.db의 링크를 걸고 끊겼으면 링크가 둘이다.
        return entry_exists(root / STAGING / _MOVES)
    # 대장과 DB가 제자리에 있다. 남은 임시 폴더를 볼 수 없어도 온전한 root를 막지 않는다. 결속은 여는 쪽이 검증한다.
    return all(os.path.lexists(root / STAGING / name) for name in (_MOVES, SINGLE))


def _stopped_command(folder: str | os.PathLike[str]) -> str:
    """목록에 적힌 명령의 이름. 읽지 못하면 빈 글이다."""
    with suppress(OSError, ValueError, AttributeError):
        return str(json.loads(Path(folder, STAGING, _MOVES).read_bytes()).get("command"))
    return ""


def stopped_undo(folder: str | os.PathLike[str]) -> str:
    """되돌리기가 끊긴 폴더이면 할 일을 한 문장으로, 아니면 빈 글을 준다."""
    return f"Run '{_AGAIN[UNDO]}' again." if _stopped_command(folder) == UNDO else ""


def refusal_advice(folder: str) -> str:
    """단일 root의 표식이 있는데 고를 수 없는 폴더에서 할 일을 한 문장으로 준다. 호출자는 이미 거부하기로 했다."""
    try:
        if stopped_midway(folder):
            command = _AGAIN.get(_stopped_command(folder))
            return f"A command that makes this folder stopped before its end. Run the same command again{f': {command}' if command else ''}."
        mixed = [name for name in _FIVE_FILE_STORES if entry_exists(os.path.join(folder, name))]
        if mixed:
            return f"{' and '.join(mixed)} must not be in the folder of a single database. Find what wrote it, then move it away."
        if not entry_exists(os.path.join(folder, SINGLE)):
            return "ledger.json is there but single.db is missing. Restore it from a backup (docs/live-backup.md)."
    except UnreadableFolderError as exc:
        return str(exc)
    return ""


def other_names(root: Path, known: tuple[str, ...] = ()) -> list[str]:
    """``root``와 임시 폴더에서 이 모듈의 것이 아닌 이름을 찾는다. 하나라도 있으면 새 폴더가 아니다.

    잠금 파일, ``known``, 임시 폴더의 정해진 파일만 이 모듈의 것이다. 이름이 같아도 일반 파일이 아니면 아니다.
    """
    if not entry_exists(root):
        return []
    return [name for name in _strangers(root, {*_LOCKS, *known}) if name != STAGING] + _strangers_in_staging(root)


def data_names(root: Path, vector_file: str = "") -> list[str]:
    """``root``에 있는 이 제품의 데이터 이름을 찾는다. ``vector_file``은 ``VECTOR_DB_FILE``의 값이다.

    권한이 없어 볼 수 없는 이름은 있는 것으로 센다.
    """
    def there(name: str) -> bool:
        try:
            return bool(os.listdir(root / name)) if name in (_JOURNALS, KEPT) else bool(os.lstat(root / name))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True

    custom = {f"{vector_file}{suffix}" for suffix in ("", *_SIDECARS)} if vector_file else set()
    return sorted(name for name in _DATA_NAMES | custom | {_JOURNALS, KEPT} if there(name))


def has_separate_files(names: list[str]) -> bool:
    """``data_names``의 결과에 다섯 파일의 그래프, 문서, SQL 저장소가 하나라도 있으면 참이다."""
    return any(name in _FIVE_FILE_STORES for name in names)


def intruders(root: Path, command: str, known: tuple[str, ...] = ()) -> list[str]:
    """``command``가 만드는 root에 있으면 안 되는 이름. 복원의 폴더는 비어 있어야 한다.

    다른 명령의 폴더에는 이 제품의 것이 아닌 파일이 함께 있어도 된다. 가져오기와 되돌리기에는 보존 폴더도 있다.
    """
    found = other_names(root, known)
    if command == "restore":
        return found
    ours = {*data_names(root), *_LOCKS} - ({KEPT} if command in (IMPORT, UNDO) else set())
    return [name for name in found if name in ours or name.split("/")[0] == STAGING]


def side_files(*names: str) -> set[str]:
    """DB 이름마다 그 이름과 SQLite가 옆에 두는 파일의 이름."""
    return {f"{name}{suffix}" for name in names for suffix in ("", *_SIDECARS)}


def unmerged_side(path: Path) -> str:
    """본체에 없는 변경이 있는 곁파일의 접미사. 없으면 빈 글이다. 다 쓴 저널은 남아도 머리가 지워져 있다."""
    for suffix in ("-wal", "-journal"):
        with suppress(FileNotFoundError), open(f"{path}{suffix}", "rb") as handle:
            head = handle.read(len(_JOURNAL_MAGIC))
            if head and (suffix == "-wal" or head == _JOURNAL_MAGIC):
                return suffix
    return ""


def refuse_unmerged(root: Path, name: str) -> None:
    """되돌리기는 보존한 DB의 본체만 옮긴다. 곁파일에만 있는 변경은 보존 폴더에 남아 사라진다(#1456)."""
    suffix = unmerged_side(root / name)
    if suffix:
        raise LayoutError(f"{name}{suffix} has changes that are not in {name}. Merge them with: sqlite3 {name} 'PRAGMA quick_check'")


def refuse_lost_billing(root: Path) -> None:
    """제자리에 두는 과금 파일이 사라졌으면 알린다. 그대로 끝내면 다음에 여는 쪽이 빈 파일로 대신한다(#1478)."""
    if not entry_exists(root / BILLING):
        raise LayoutError(f"{BILLING} is missing. Restore it from a backup (docs/live-backup.md)")


def refuse_intruders(root: Path, command: str, known: set[str]) -> None:
    """첫 파일을 옮기기 전에, 옮긴 뒤의 검사가 거부할 이름을 알린다. 남은 ``single.db-wal``은 새 DB에 섞인다."""
    found = intruders(root, command, tuple(known))
    if found:
        raise LayoutError(f"{', '.join(found)} is not a file that this command can use. Move it out of the folder")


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
    if not entry_exists(staging):
        return []
    if staging.is_symlink() or not staging.is_dir():
        return [STAGING]
    if not os.listdir(staging):
        return []  # 표식을 쓰기 전에 끊긴 것이다.
    if not entry_exists(staging / _OWNER):
        return [STAGING]
    return [f"{STAGING}/{name}" for name in _strangers(staging, _STAGED)]


def discard_staging(root: Path) -> None:
    """이 모듈이 만든 임시 폴더를 지운다. 목록을 처음, 표식을 마지막에 지워 끊겨도 다시 지울 수 있다."""
    staging = root / STAGING
    foreign = _strangers_in_staging(root)
    if foreign:
        raise LayoutError(f"{', '.join(foreign)} was not made by this command. Move it away, then run the command again.")
    if entry_exists(staging):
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
        with suppress(OSError, LayoutError, UnreadableFolderError):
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
    left = [suffix for suffix in _SIDECARS if entry_exists(f"{path}{suffix}")]
    if left:
        raise LayoutError(f"the new database keeps a side file: {', '.join(left)}")
    _fsync(path, os.O_RDWR)


def seal(root: Path, staging: Path, *, source: str, moved: list[str] | None = None) -> None:
    """임시 폴더의 DB에 새 식별자를 주고 대장, manifest, 표식을 쓴다. ``root``는 링크를 푼 경로다.

    가져오기는 ``billing.db``를 제자리에 두고, 보존 폴더로 옮길 파일 ``moved``를 manifest에 적어 되돌리기가 읽게 한다.
    """
    identity = {
        "root": str(root), "database": str(root / SINGLE),
        "db_uuid": secrets.token_hex(16), "generation": secrets.token_hex(16),
    }
    _bind_database(staging / SINGLE, identity)
    billing = next(folder / BILLING for folder in (staging, root) if entry_exists(folder / BILLING))
    _fsync(billing, os.O_RDWR)

    def encoded(payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    manifest = encoded({
        "version": 1, **identity, "source": source, "tables": table_counts(staging / SINGLE),
        "billing": {"size": billing.stat().st_size, "sha256": _sha256(billing)},
        **({} if moved is None else {"moved": moved}),
    })
    digest = hashlib.sha256(manifest).hexdigest()
    write_new(staging / "manifest.json", manifest)
    write_new(staging / "marker.json", encoded(
        {"db_uuid": identity["db_uuid"], "generation": identity["generation"], "manifest_digest": digest}))
    write_new(staging / LEDGER, encoded({"state": "authorized", **identity, "manifest_digest": digest}))
    write_new(staging / _LIFETIME_LOCK, b"")
    for name in NEW_ROOT_FILES:
        if entry_exists(staging / name):
            (staging / name).chmod(0o600)


def new_root_moves(staging: Path) -> list[tuple[str, str]]:
    """임시 폴더의 새 파일을 옮기는 순서. ``billing.db``는 만들었을 때만 있다."""
    return [(f"{STAGING}/{name}", name) for name in NEW_ROOT_FILES if name != BILLING or entry_exists(staging / name)]


def _identity(path: Path) -> list[int]:
    info = os.lstat(path)
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def place(root: Path, command: str, moves: list[tuple[str, str]] | None = None) -> None:
    """옮길 파일을 목록에 적은 뒤 차례로 옮긴다. ``moves``는 ``root``를 기준으로 한 (지금 경로, 새 경로)다.

    새로 만든 파일은 sha256을 적는다. 이미 쓰던 파일은 번호, 크기, 수정 시각을 적는다. 내용을 읽으려고 열었다 닫으면
    이 프로세스가 그 DB에 쥔 SQLite 잠금이 풀린다.
    """
    staging = root / STAGING
    draft = staging / f"{_MOVES}.tmp"
    listed = [
        {"from": old, "to": new, **({"sha256": _sha256(root / old)} if old.startswith(f"{STAGING}/") else {"file": _identity(root / old)})}
        for old, new in moves or new_root_moves(staging)
    ]
    write_new(draft, json.dumps({"command": command, "moves": listed}).encode())
    os.rename(draft, staging / _MOVES)
    _fsync(staging)
    _fsync(root)
    _move_all(root, command, listed)


def _make_folder(root: Path, folder: Path) -> None:
    if folder != root and not folder.is_dir():
        _make_folder(root, folder.parent)
        folder.mkdir(mode=0o700)
        _fsync(folder.parent)


def drop_kept_folder(root: Path) -> None:
    """비어 있는 보존 폴더를 지운다. 파일이 남아 있으면 그대로 둔다."""
    for folder, _folders, _files in os.walk(root / KEPT, topdown=False):
        with suppress(OSError):
            os.rmdir(folder)


def _move_all(root: Path, command: str, moves: list[dict[str, Any]]) -> None:
    started = False
    try:
        for move in moves:
            name, old, new = move["to"], root / move["from"], root / move["to"]
            if not entry_exists(old):
                if not entry_exists(new):
                    raise LayoutError(f"{name} is missing")
                continue
            _make_folder(root, new.parent)
            # 링크를 걸고 옛 이름을 지운다. rename과 달리 그 사이에 생긴 파일을 덮어쓰지 않는다.
            try:
                os.link(old, new)
            except FileExistsError:
                # 링크를 걸고 끊긴 파일은 링크가 둘이다. 하나이면 폴더 링크를 거쳐 만난 마지막 파일이다(#1468).
                if not os.path.samestat(os.lstat(old), os.lstat(new)) or os.lstat(old).st_nlink < 2:
                    raise LayoutError(f"another process made {name} in {root}") from None
            started = True
            _fsync(new.parent)
            os.unlink(old)
            _fsync(old.parent)
        # 잠금을 지키지 않는 프로세스가 마지막 확인 뒤에 만든 파일을 찾는다. 새 폴더를 이미 연 프로세스의 곁파일은 괜찮다.
        placed = {BILLING, *(move["to"].split("/")[0] for move in moves)}
        found = intruders(root, command, (*placed, *(f"{name}{suffix}" for name in placed for suffix in _SIDECARS)))
        if found:
            raise LayoutError(f"another process made {', '.join(found)} in {root}")
    except Exception as exc:
        if started:
            raise StartedError(str(exc)) from exc
        raise
    if command == UNDO:
        drop_kept_folder(root)
    with suppress(OSError, LayoutError, UnreadableFolderError):  # 남아도 root는 온전하다.
        discard_staging(root)


def check_stopped(root: Path) -> str:
    """끊긴 폴더가 목록에 적은 그대로인지 보고 그 명령의 이름을 돌려준다. 읽기만 한다."""
    return _checked_list(root)[0]


def _checked_list(root: Path) -> tuple[str, list[dict[str, Any]]]:
    foreign = _strangers_in_staging(root)
    record = {} if foreign else json.loads((root / STAGING / _MOVES).read_bytes())
    if not isinstance(record, dict):
        raise LayoutError("the list of files to move is invalid")
    command, moves = str(record.get("command")), record.get("moves")
    if not foreign and not _valid_moves(command, moves):
        raise LayoutError("the list of files to move is invalid")
    ends = {path.split("/")[0] for move in moves or () for path in (move["from"], move["to"])} - {STAGING}
    # 제자리에 둔 billing.db의 곁파일에는 커밋한 사용량이 있을 수 있다. 새로 놓는 billing.db에는 곁파일이 없어야 한다(#1456).
    stays = BILLING not in ends and entry_exists(root / BILLING)
    found = foreign or sorted({
        *intruders(root, command, (*NEW_ROOT_FILES, *ends, *(side_files(BILLING) if stays else ()))),
        *_sides_in_the_way(root, moves),
    })
    if found:
        raise LayoutError(f"{', '.join(found)} must not be in a folder that a command is making")
    if BILLING not in ends:
        refuse_lost_billing(root)
    for move in moves:
        name = move["to"]
        if command == UNDO and entry_exists(root / move["from"]):
            refuse_unmerged(root, move["from"])
        places = [path for path in (root / move["from"], root / name) if entry_exists(path)]
        stats = [os.lstat(path) for path in places]
        # 두 곳에 있으면 링크를 걸고 끊긴 같은 파일이어야 한다.
        same = places and all(stat.S_ISREG(info.st_mode) and os.path.samestat(info, stats[0]) for info in stats)
        if same and stats[0].st_nlink == len(places):
            same = _sha256(places[0]) == move["sha256"] if "sha256" in move else _identity(places[0]) == move["file"]
        if not same or stats[0].st_nlink != len(places):
            raise LayoutError(f"{name} is missing or is not the file that the stopped command made")
    return command, moves


def _sides_in_the_way(root: Path, moves: list[dict[str, Any]]) -> list[str]:
    """다섯 파일의 DB를 옮길 때 섞일 곁파일. 목록에 적힌 이름으로 본다. 벡터 파일은 이름을 바꿔 쓸 수 있다(#1478).

    보존 폴더에 이미 놓인 DB의 곁파일은 보지 않는다. 그 DB를 연 프로세스의 것일 수 있고, 되돌릴 때 본다.
    """
    kept, places = f"{KEPT}/", set()
    for move in moves:
        old, new = move["from"], move["to"]
        if old.startswith(kept) or new.startswith(kept):
            places |= {path for path in (old, new) if not path.startswith(kept)}
        if new.startswith(kept) and not entry_exists(root / new):
            places.add(new)
    return [side for side in side_files(*places) - places if entry_exists(root / side)]


def _valid_moves(command: str, moves: Any) -> bool:
    """목록의 경로가 모두 폴더 안이고, 대장과 DB가 정해진 자리에 있으면 참이다."""
    try:
        pairs = [(move["from"], move["to"]) for move in moves]
        if any(os.path.isabs(path) or ".." in path.split("/") for pair in pairs for path in pair):
            return False
        if command == UNDO:
            return (pairs[0][0], pairs[-1][0]) == (SINGLE, LEDGER)
        names = {new for _old, new in pairs}
        return (pairs[0][1], pairs[-1][1]) == (LEDGER, SINGLE) and names >= {*NEW_ROOT_FILES} - {BILLING}
    except (AttributeError, IndexError, KeyError, TypeError):
        return False


def unfinished(root: Path) -> bool:
    """다시 실행한 명령이 마저 할 폴더이면 참이다. 다 옮긴 폴더는 그 뒤로 바뀌지 않았을 때만 그렇다.

    첫 파일을 옮기기 전에 끊긴 폴더는 서비스가 다시 쓰고 있을 수 있다. 잠금을 새로 얻고 처음부터 한다.
    """
    if stopped_midway(root):
        return True
    try:
        if not entry_exists(root / STAGING / _MOVES):
            return False
        command = check_stopped(root)
    except (OSError, ValueError, LayoutError, UnreadableFolderError):
        return False
    # 도중이 아니면 첫 파일의 앞이거나 마지막 파일의 뒤다. 다 옮겼으면 되돌리기는 대장이 없고 나머지는 있다.
    return entry_exists(root / LEDGER) != (command == UNDO)


def finish_stopped(root: Path) -> str:
    """끊긴 옮기기를 마저 하고 그 명령의 이름을 돌려준다."""
    try:
        command, moves = _checked_list(root)
        _move_all(root, command, moves)
    except (OSError, ValueError) as exc:
        raise LayoutError(f"the stopped command could not be finished: {exc}") from exc
    return command
