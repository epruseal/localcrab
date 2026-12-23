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
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from opencrab.config import Settings

LAYOUT_LOCK = "bootstrap.lock"
LEDGER = "ledger.json"
SINGLE = "single.db"
BILLING = "billing.db"
STAGING = "single-root.new"
_MOVES = "moves.json"
_LIFETIME_LOCK = "single.db.lifetime.lock"
# 옮기는 순서다. 대장이 처음이고 DB가 마지막이다.
NEW_ROOT_FILES = (LEDGER, "manifest.json", "marker.json", _LIFETIME_LOCK, BILLING, SINGLE)

_FIVE_FILE_STORES = ("graph.db", "doc_store.db", "opencrab.db")
_SIDECARS = ("-wal", "-shm", "-journal")


class LayoutError(RuntimeError):
    """폴더의 상태가 새 root를 놓는 규칙과 맞지 않는다."""


def detected_single_file(folder: str) -> str:
    """``folder``가 인가된 단일 root이면 ``single.db``의 실제 경로를, 아니면 빈 글을 돌려준다. 읽기만 한다.

    결속은 저장소를 여는 쪽이 검증한다. 다섯 파일의 이름이 함께 있거나 대장을 읽지 못하면 고르지 않는다. 그러면
    ``reject_single_root``가 그 폴더를 거부한다.
    """
    root = os.path.realpath(folder)
    path = os.path.join(root, SINGLE)
    if not os.path.lexists(path) or any(os.path.lexists(os.path.join(root, name)) for name in _FIVE_FILE_STORES):
        return ""
    try:
        ledger = json.loads(Path(root, LEDGER).read_bytes())
    except (OSError, ValueError):
        return ""
    return path if isinstance(ledger, dict) and ledger.get("state") == "authorized" else ""


def stopped_midway(folder: str | os.PathLike[str]) -> bool:
    """첫 파일을 옮긴 뒤 끝맺지 못한 폴더이면 참이다. 다 옮기고 목록만 남은 폴더도 그렇다."""
    return os.path.lexists(os.path.join(folder, LEDGER)) and os.path.lexists(os.path.join(folder, STAGING, _MOVES))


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


def traces_of_data(settings: Settings) -> list[str]:
    """데이터 폴더에서 이 제품이 만드는 이름을 찾는다. 하나라도 있으면 새 폴더가 아니다."""
    from opencrab.stores._legacy_data import legacy_data_present

    folder = settings.local_data_dir
    databases = dict.fromkeys((SINGLE, *_FIVE_FILE_STORES, BILLING, settings.vector_db_file))
    names = [LEDGER, "manifest.json", "marker.json", *(f"{name}{suffix}" for name in databases for suffix in ("", *_SIDECARS))]
    found = [name for name in names if os.path.lexists(os.path.join(folder, name))]
    journals = Path(folder, "delete-pack-journals")
    if journals.is_symlink() or (journals.is_dir() and any(journals.iterdir())):
        found.append(journals.name)
    if legacy_data_present(settings):
        found.append("data of a removed backend")
    return found


def _fsync(path: Path, flags: int = os.O_RDONLY) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path: Path, data: bytes) -> None:
    """새 파일을 만들어 쓰고 동기화한다. 이미 있으면 실패한다."""
    with open(path, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def fresh_staging(root: Path) -> Path:
    """앞에서 끊긴 임시 폴더를 버리고 새로 만든다. 첫 파일을 옮긴 뒤에는 부르지 않는다."""
    staging = root / STAGING
    if stopped_midway(root):
        raise LayoutError(refusal_advice(str(root)))
    if os.path.lexists(staging):
        shutil.rmtree(staging)
    staging.mkdir(mode=0o700)
    return staging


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
    with open(billing, "rb") as handle:
        billing_digest = hashlib.file_digest(handle, "sha256").hexdigest()

    def encoded(payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    manifest = encoded({
        "version": 1, **identity, "source": source, "tables": table_counts(staging / SINGLE),
        "billing": {"size": billing.stat().st_size, "sha256": billing_digest},
    })
    digest = hashlib.sha256(manifest).hexdigest()
    write_new(staging / "manifest.json", manifest)
    write_new(staging / "marker.json", encoded(
        {"db_uuid": identity["db_uuid"], "generation": identity["generation"], "manifest_digest": digest}))
    write_new(staging / LEDGER, encoded({"state": "authorized", **identity, "manifest_digest": digest}))
    write_new(staging / _LIFETIME_LOCK, b"")
    for name in NEW_ROOT_FILES:
        (staging / name).chmod(0o600)


def place(root: Path, command: str, moves: list[tuple[str, str]]) -> None:
    """옮길 목록을 적은 뒤 차례로 옮긴다. 경로는 ``root`` 기준이다."""
    staging = root / STAGING
    record = staging / _MOVES
    draft = staging / f"{_MOVES}.tmp"
    write_new(draft, json.dumps({"command": command, "moves": moves}).encode())
    os.rename(draft, record)
    _fsync(staging)
    _fsync(root)
    _move_all(root, moves)


def _move_all(root: Path, moves: list[tuple[str, str]]) -> None:
    for source, target in moves:
        old, new = root / source, root / target
        waiting, moved = os.path.lexists(old), os.path.lexists(new)
        if waiting == moved:
            raise LayoutError(f"{'both' if waiting else 'neither'} of {source} and {target} exist in {root}")
        if waiting:
            os.rename(old, new)
            _fsync(new.parent)
            _fsync(old.parent)
    shutil.rmtree(root / STAGING, ignore_errors=True)  # 남아도 root는 온전하다. 다음 명령이 다시 지운다.
    _fsync(root)


def finish_stopped(root: Path) -> str:
    """끊긴 옮기기를 마저 하고 그 명령의 이름을 돌려준다."""
    record = json.loads((root / STAGING / _MOVES).read_bytes())
    moves = [(str(source), str(target)) for source, target in record["moves"]]
    if any(os.path.isabs(path) or ".." in Path(path).parts for move in moves for path in move):
        raise LayoutError("the list of files to move is invalid")
    _move_all(root, moves)
    return str(record["command"])
