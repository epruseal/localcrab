"""단일 SQLite root를 백업 세트로 되돌리거나 새 폴더에 만드는 복원 명령(#671 B6, #973).

사용법: python -m opencrab.stores.single_restore SET_DIR [--apply]

기본은 dry-run이다. 점검과 계획 줄만 출력하고 root에 아무것도 쓰지 않는다. --apply만 root를 바꾼다.
세트는 opencrab.stores.backup.backup_single_root가 만든 것이어야 한다.

적용 순서(설계 5판 8절):
  S1 독점 수명 잠금(timeout 0)과 write.lock
  S2 세트 두 파일을 root 안 임시 이름으로 복사하고 sha256을 대조한다
  S2b 임시 single.db 사본에 판본 기록선(record_clock)이 있으면 epoch를 새 값으로 바꾸고 WAL을 반영하고
      fsync한다(#811 8.1절). 확인이 어긋나면 게시하지 않고 임시 사본을 지운다(root 그대로)
  S3 live single.db에 보존 링크를 건다(이 시점부터 마지막 rename까지 nlink가 2라 factory 경유 열기가 막힌다)
  S4 곁파일 여섯(-wal, -shm, -journal)을 보존 이름으로 옮긴다
  S5 billing.db에 보존 링크를 걸고 임시 파일을 그 이름 위로 rename한다
  S6 single.db 임시 파일을 live 이름 위로 rename한다
  S7 root 디렉터리를 fsync한다
  S8 잠금 아래에서 immutable integrity_check와 표별 행 수를 세트 기준과 대조한다
  S9 잠금을 푼다
  S10 결속 검증(hold_single_file)

데이터 폴더가 새 폴더이면 root를 만든다. 세트의 두 파일을 임시 폴더에서 검증하고 새 식별자를 준 뒤
``_single_layout``의 순서로 놓는다. 끊기면 같은 명령을 다시 실행한다. S1~S10은 이미 있는 root의 순서다.

옛 파일과 곁파일은 지우지 않고 ".restore-saved-<id>" 이름으로 남긴다. 서비스 정지와 fuser 확인은 운영 절차의
몫이다. 코드는 factory 경유 열람자의 부재만 독점 수명 잠금으로 확인한다.

종료 코드: 0 전부 통과, 1 인자 오류, 사전 점검 거부와 잠금 획득 거부(root 그대로), 2 적용 중 오류(root가 바뀌었을 수
있다), 3 이전 적용의 잔재를 찾았거나 이번 적용이 임시 사본을 지우지 못했다(root의 두 파일은 그대로).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import secrets
import shutil
import sqlite3
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from opencrab.locking import acquire_file_lock, file_lock, release_file_lock, write_lock
from opencrab.stores import _single_layout as layout
from opencrab.stores.backup import MANIFEST_NAME, BackupError, _hash_file, verify_backup_set

_SINGLE = "single.db"
_BILLING = "billing.db"
_LIFETIME_LOCK = "single.db.lifetime.lock"
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
# 곁파일 대상 여섯. 순서가 S4의 이동 순서다.
_SIDECARS = tuple(f"{base}{suffix}" for base in (_SINGLE, _BILLING) for suffix in _SIDECAR_SUFFIXES)
_RESIDUE_PATTERNS = tuple(f"{base}*.restore-{kind}-*" for base in (_SINGLE, _BILLING) for kind in ("tmp", "saved"))
_WRITE_LOCK_TIMEOUT = 5.0

RC_OK = 0
RC_REFUSED = 1
RC_FAILED = 2
RC_RESIDUE = 3


class _RefusedError(Exception):
    """사전 점검이나 S1과 S2의 거부. root는 그대로다."""

    def __init__(self, message: str, rc: int = RC_REFUSED) -> None:
        super().__init__(message)
        self.rc = rc


@dataclass
class _Plan:
    root: Path
    set_dir: Path
    restore_id: str
    files: dict[str, tuple[Path, str]]  # 이름 -> (세트 안 경로, 매니페스트 sha256)
    baseline: dict[str, dict[str, int]]  # 이름 -> 세트 쪽 표별 행 수(P6)

    def tmp_path(self, name: str) -> Path:
        return self.root / f"{name}.restore-tmp-{self.restore_id}"

    def saved_path(self, name: str) -> Path:
        return self.root / f"{name}.restore-saved-{self.restore_id}"


def _print(message: str) -> None:
    print(message, flush=True)


def _immutable_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro&immutable=1"


def _integrity_problem(path: Path) -> str | None:
    """immutable integrity_check. 통과하면 None, 아니면 원인 문자열을 돌려준다(손상 쪽은 DatabaseError를 올린다)."""
    try:
        conn = sqlite3.connect(_immutable_uri(path), uri=True)
        try:
            rows = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return str(exc)
    return None if rows == ["ok"] else "; ".join(rows[:3])


def _read_manifest(set_dir: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((set_dir / MANIFEST_NAME).read_text())
    except (OSError, ValueError) as exc:
        raise _RefusedError(f"매니페스트를 읽지 못했다: {exc}") from exc
    block = manifest.get("single_db_recovery")
    if not isinstance(block, dict):
        raise _RefusedError("세트에 single_db_recovery 블록이 없다. 단일 모드 백업 세트가 아니다")
    return manifest


def _check_binding(root: Path, set_single: Path) -> None:
    """P3: 세트 single.db의 결속 메타데이터가 root의 대장과 현재 경로에 맞고 원본 표가 모두 있는지 본다(#954)."""
    from opencrab.stores._single_file import load_single_file_binding
    from opencrab.stores._source_tables import SCHEMA_QUERY, missing_source_tables

    conn = sqlite3.connect(_immutable_uri(set_single), uri=True)
    try:
        rows = conn.execute("SELECT root, database_path, db_uuid, generation FROM single_file_metadata").fetchall()
        schema = conn.execute(SCHEMA_QUERY).fetchall()
    finally:
        conn.close()
    if len(rows) != 1:
        raise _RefusedError("세트 single.db의 메타데이터 행이 하나가 아니다")
    metadata = dict(zip(("root", "database", "db_uuid", "generation"), rows[0], strict=True))
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        manifest = load_single_file_binding(
            str(root), str(root / _SINGLE), root_fd, root_fd, "ledger.json", "manifest.json", "marker.json", metadata
        )
    finally:
        os.close(root_fd)
    missing = missing_source_tables(schema, manifest)
    if missing:
        raise _RefusedError("세트 single.db에 원본 표가 없다. 표가 모두 있는 다른 세트를 쓴다: " + ", ".join(missing))


def _set_files(
    set_dir: Path, *, trust_recorded_check: bool = False
) -> tuple[dict[str, Any], dict[str, tuple[Path, str]]]:
    """세트를 검증하고 매니페스트와 두 파일의 (경로, sha256)을 돌려준다."""
    verify_backup_set(set_dir, trust_recorded_check=trust_recorded_check)
    manifest = _read_manifest(set_dir)
    block = manifest["single_db_recovery"]
    names = (block.get("database"), block.get("billing"))
    if names != (_SINGLE, _BILLING):
        raise _RefusedError(f"세트 블록의 파일 이름이 단일 모드 규약과 다르다: {names}")
    files: dict[str, tuple[Path, str]] = {}
    for name in names:
        meta = manifest.get("files", {}).get(name)
        if not isinstance(meta, dict) or not meta.get("sha256"):
            raise _RefusedError(f"매니페스트에 {name}의 sha256이 없다")
        files[name] = (set_dir / name, meta["sha256"])
    return manifest, files


def checked_set(
    root: Path, set_dir: Path, *, trust_recorded_check: bool = False
) -> tuple[dict[str, Any], dict[str, tuple[Path, str]]]:
    """``root``로 되돌릴 수 있는 온전한 세트인지 보고 매니페스트와 두 파일의 (경로, sha256)을 낸다. 쓰지 않는다."""
    manifest, files = _set_files(set_dir, trust_recorded_check=trust_recorded_check)
    _check_binding(root, files[_SINGLE][0])
    return manifest, files


def _check_space(files: dict[str, tuple[Path, str]], folder: Path) -> None:
    need = sum(path.stat().st_size for path, _ in files.values())
    free = shutil.disk_usage(folder).free
    if free < need:
        raise _RefusedError(f"root 파일시스템 여유가 모자란다: 필요 {need}바이트, 여유 {free}바이트")


def _precheck(set_dir: Path, settings: Any) -> _Plan:
    """사전 점검 전량(P1~P6). 아무것도 쓰지 않는다."""
    from opencrab.stores.factory import _single_mode_checks

    if not getattr(settings, "single_sqlite_file", ""):
        raise _RefusedError("단일 SQLite 설정(SINGLE_SQLITE_FILE)이 없다")
    root = Path(os.path.dirname(_single_mode_checks(settings)))
    for name in (_SINGLE, _BILLING):
        if not (root / name).is_file() or (root / name).is_symlink():
            raise _RefusedError(f"root에 일반 파일 {name}이 없다: {root}")

    residue = sorted(name for name in os.listdir(root) if any(fnmatch.fnmatchcase(name, p) for p in _RESIDUE_PATTERNS))
    if residue:
        raise _RefusedError(
            "이전 적용의 잔재 이름이 root에 있다. 확인해 치우거나 옮긴 뒤 다시 실행한다: " + ", ".join(residue),
            RC_RESIDUE,
        )

    _manifest, files = checked_set(root, set_dir)
    _check_space(files, root)

    baseline = {name: layout.table_counts(path) for name, (path, _) in files.items()}
    restore_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    return _Plan(root, set_dir, restore_id, files, baseline)


def _copy_file(src: Path, dst: Path) -> None:
    """src를 dst로 복사하고 fsync한다. dst는 새로 만든다(이미 있으면 실패)."""
    with open(src, "rb") as reader, open(dst, "xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def _sha_matches(path: Path, expected: str) -> bool:
    return _hash_file(path) == expected


def _stage_copies(plan: _Plan) -> None:
    """S2: 세트 두 파일을 root 안 임시 이름으로 복사하고 sha256을 대조한다. 실패하면 호출자가 임시를 지운다."""
    for name, (src, expected) in plan.files.items():
        tmp = plan.tmp_path(name)
        _copy_file(src, tmp)
        if not _sha_matches(tmp, expected):
            raise _RefusedError(f"임시 복사본의 sha256이 매니페스트와 다르다: {tmp.name}")


def _rotate_staged_epoch(plan: _Plan) -> bool:
    """S2b: 임시 single.db 사본의 epoch를 바꾼다. 판본 표가 없는 사본(설치 전 백업)은 건너뛴다."""
    from opencrab.versions.admin import rotate_staged_copy

    return rotate_staged_copy(plan.tmp_path(_SINGLE))


def _drop_staged(plan: _Plan) -> list[str]:
    """게시 전 거부에서 이 적용의 임시 사본과 그 곁파일을 지운다. 지우지 못한 이름을 돌려준다(#692)."""
    left: list[str] = []
    for name in plan.files:
        tmp = plan.tmp_path(name)
        for path in (tmp, *(Path(f"{tmp}{suffix}") for suffix in _SIDECAR_SUFFIXES)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                if os.path.lexists(path):
                    left.append(path.name)
    return left


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_replaced(root: Path, baseline: dict[str, dict[str, int]]) -> list[str]:
    """S8: live 두 파일의 immutable integrity_check와 표별 행 수를 세트 기준과 대조한다. 어긋난 항목 목록을 돌려준다."""
    problems: list[str] = []
    for name, expected in baseline.items():
        path = root / name
        reason = _integrity_problem(path)
        if reason is not None:
            problems.append(f"{name}: integrity_check 실패({reason})")
            continue
        counts = layout.table_counts(path)
        if counts != expected:
            diff = sorted(t for t in set(counts) | set(expected) if counts.get(t) != expected.get(t))
            problems.append(f"{name}: 행 수가 세트와 다르다({', '.join(diff)})")
    return problems


def _names_of_this_apply(plan: _Plan) -> list[str]:
    """이 적용 id의 보존 이름과 임시 이름. 사람이 확인해 치울 대상이다."""
    suffixes = (f".restore-saved-{plan.restore_id}", f".restore-tmp-{plan.restore_id}")
    return sorted(n for n in os.listdir(plan.root) if n.endswith(suffixes))


def _swap_files(plan: _Plan) -> None:
    """S3~S7. 순서가 곧 안전 규칙이다: single.db 보존 링크가 가장 먼저, single.db rename이 가장 나중이다."""
    root = plan.root
    suffix = f".restore-saved-{plan.restore_id}"
    os.link(root / _SINGLE, plan.saved_path(_SINGLE))  # S3
    for name in _SIDECARS:  # S4
        path = root / name
        if os.path.lexists(path):
            os.rename(path, root / (name + suffix))
    os.link(root / _BILLING, plan.saved_path(_BILLING))  # S5
    os.rename(plan.tmp_path(_BILLING), root / _BILLING)
    os.rename(plan.tmp_path(_SINGLE), root / _SINGLE)  # S6
    _fsync_dir(root)  # S7


def _replace_under_locks(plan: _Plan, say: Callable[[str], None]) -> int:
    step = "임시 복사 단계"
    try:
        _stage_copies(plan)
        step = "판본 기록선의 epoch 갱신(S2b)"
        rotated = _rotate_staged_epoch(plan)
    except BaseException as exc:
        # 중단(KeyboardInterrupt 등)에서도 임시 사본을 남기지 않는다.
        left = _drop_staged(plan)
        if isinstance(exc, Exception):
            say(f"거부: {step}에서 실패했다. 게시하지 않았다(root의 두 파일은 그대로다): {exc}")
        if left:
            say("임시 사본을 지우지 못했다. 확인해 치운 뒤 다시 실행한다: " + ", ".join(left))
        if not isinstance(exc, Exception):
            raise
        return RC_RESIDUE if left else RC_REFUSED
    if rotated:
        say("S2b: 임시 사본의 판본 기록선 epoch를 새 값으로 바꿨다")
    try:
        _swap_files(plan)
        problems = _check_replaced(plan.root, plan.baseline)  # S8
    except Exception as exc:
        say(f"오류: 교체 도중 실패했다: {exc}")
        say("중간 상태다. 이 적용의 보존 이름과 임시 이름을 사람이 확인한다: " + ", ".join(_names_of_this_apply(plan)))
        return RC_FAILED
    if problems:
        say("복원 파일이 세트와 다르다: " + "; ".join(problems))
        say("변경은 되돌리지 않았다. 이 적용의 보존 이름과 임시 이름을 보고 사람이 판단한다: " + ", ".join(_names_of_this_apply(plan)))
        return RC_FAILED
    return RC_OK


def _verify_binding(settings: Any, say: Callable[[str], None]) -> int:
    """S10: 두 잠금을 푼 뒤 결속 검증을 한다."""
    from opencrab.stores.factory import hold_single_file

    try:
        with hold_single_file(settings) as shared:
            if shared is None:  # 폴더에서 찾은 값이 비었다. 단일 root로 읽히지 않는다.
                raise RuntimeError(layout.refusal_advice(settings.local_data_dir) or "the folder is not a single root")
    except Exception as exc:
        say(f"결속 검증 실패: {exc}")
        return RC_FAILED
    return RC_OK


def _apply(plan: _Plan, settings: Any, say: Callable[[str], None]) -> int:
    root = str(plan.root)
    try:
        lifetime = acquire_file_lock(_LIFETIME_LOCK, root, timeout=0)  # S1
    except TimeoutError as exc:
        say(f"거부: 수명 잠금을 쥔 프로세스가 있다. 서비스와 임시 인스턴스를 멈춘 뒤 다시 한다: {exc}")
        return RC_REFUSED
    except (OSError, RuntimeError) as exc:
        say(f"거부: 수명 잠금을 얻지 못했다(root는 그대로다): {exc}")
        return RC_REFUSED
    try:
        try:
            with ExitStack() as stack:
                # 획득만 try로 감싼다. 본문과 해제의 오류는 root가 바뀐 뒤일 수 있어 아래 바깥 except가 rc 2로 낸다.
                try:
                    stack.enter_context(write_lock(root, timeout=_WRITE_LOCK_TIMEOUT))
                except (OSError, RuntimeError) as exc:
                    say(f"거부: write.lock을 잡지 못했다(root는 그대로다): {exc}")
                    return RC_REFUSED
                rc = _replace_under_locks(plan, say)  # S2~S8
        except (OSError, RuntimeError) as exc:
            say(
                f"오류: write.lock 구간에서 실패했다. root가 바뀌었을 수 있다. "
                f"적용 id {plan.restore_id}의 보존 이름과 임시 이름을 확인한다: {exc}"
            )
            return RC_FAILED
    finally:
        release_file_lock(lifetime)  # S9
    if rc != RC_OK:
        return rc
    rc = _verify_binding(settings, say)  # S10
    if rc == RC_OK:
        say("복원 완료: 결속 검증을 통과했다. 보존 이름은 사람이 확인한 뒤 치운다: " + ", ".join(_names_of_this_apply(plan)))
    return rc


def _makes_new_root(settings: Any) -> bool:
    """이미 있는 root가 아니라 새 root를 만드는 호출인지 본다. 끊긴 만들기도 여기에 든다."""
    single = getattr(settings, "single_sqlite_file", "")
    return not (single and os.path.lexists(single)) or layout.unfinished(Path(single).parent)


def _new_root_folder(settings: Any) -> Path:
    """새 root를 만들 폴더의 실제 경로. 단일 파일을 쓸 수 없는 설정과 플랫폼은 거부한다."""
    from opencrab.stores.factory import _single_mode_checks

    if not settings.local_data_dir.strip():
        raise _RefusedError("LOCAL_DATA_DIR이 비어 있다")
    root = os.path.realpath(settings.local_data_dir)
    if "?" in root:
        raise _RefusedError("SQLite URL이 '?'에서 끊기므로 경로에 '?'가 있는 폴더에는 만들 수 없다")
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise _RefusedError("이 플랫폼에서는 단일 SQLite 파일을 쓸 수 없다")
    wanted = settings.model_copy(update={"single_sqlite_file": settings.single_sqlite_file or os.path.join(root, _SINGLE)})
    if _single_mode_checks(wanted) != os.path.join(root, _SINGLE):
        raise _RefusedError("SINGLE_SQLITE_FILE은 LOCAL_DATA_DIR 안의 single.db여야 한다")
    return Path(root)


def _check_set_tables(set_single: Path) -> None:
    """세트에 메타데이터 한 행과 원본 표가 모두 있는지 본다. 새 식별자를 주므로 옛 대장과는 맞추지 않는다."""
    from opencrab.stores._source_tables import SCHEMA_QUERY, missing_source_tables

    conn = sqlite3.connect(_immutable_uri(set_single), uri=True)
    try:
        rows = conn.execute("SELECT count(*) FROM single_file_metadata").fetchone()[0]
        missing = missing_source_tables(conn.execute(SCHEMA_QUERY), {})
    finally:
        conn.close()
    if rows != 1:
        raise _RefusedError("세트 single.db의 메타데이터 행이 하나가 아니다")
    if missing:
        raise _RefusedError("세트 single.db에 원본 표가 없다. 표가 모두 있는 다른 세트를 쓴다: " + ", ".join(missing))


def _refuse_used_folder(root: Path) -> None:
    found = layout.other_names(root)
    if found:
        shown = ", ".join(found[:10]) + (f" 외 {len(found) - 10}개" if len(found) > 10 else "")
        raise _RefusedError(f"데이터 폴더가 비어 있지 않다: {shown}. 없는 폴더나 빈 폴더를 LOCAL_DATA_DIR로 준다")


def _build_staging(root: Path, files: dict[str, tuple[Path, str]]) -> None:
    from opencrab.versions.admin import rotate_staged_copy

    staging = layout.fresh_staging(root)
    _check_space(files, root)
    for name, (source, expected) in files.items():
        _copy_file(source, staging / name)
        if not _sha_matches(staging / name, expected):
            raise _RefusedError(f"임시 복사본의 sha256이 매니페스트와 다르다: {name}")
    baseline = {name: layout.table_counts(path) for name, (path, _) in files.items()}
    rotate_staged_copy(staging / _SINGLE)
    layout.seal(root, staging, source="restore")
    problems = _check_replaced(staging, baseline)
    if problems:
        raise _RefusedError("임시 복사본이 세트와 다르다: " + "; ".join(problems))


def _place_new_root(root: Path, files: dict[str, tuple[Path, str]]) -> None:
    """빈 폴더에 root를 만든다. 첫 파일을 놓기 전에 실패하면 임시 폴더를 치운다."""
    _refuse_used_folder(root)
    try:
        _build_staging(root, files)
        _refuse_used_folder(root)  # 복사하는 동안 다른 프로세스가 파일을 만들었을 수 있다.
        layout.place(root, "restore")
    except layout.StartedError:
        raise
    except Exception:
        with suppress(OSError, layout.LayoutError):
            layout.discard_staging(root)
        raise


def _restore_into_new_folder(set_dir: Path, settings: Any, *, apply: bool, say: Callable[[str], None]) -> int:
    """새 폴더에 root를 만든다. 첫 파일을 옮기기 전의 실패는 거부(1)이고 그 뒤는 오류(2)다."""
    root = _new_root_folder(settings)
    files: dict[str, tuple[Path, str]] = {}
    if not layout.unfinished(root):
        _refuse_used_folder(root)
        _manifest, files = _set_files(set_dir)
        _check_set_tables(files[_SINGLE][0])
        say(f"사전 점검 통과: 새 폴더={root}, 세트={set_dir.name}")
        say("계획: 임시 복사 -> 판본 epoch 갱신(판본 표가 있을 때) -> 새 식별자 -> 파일 놓기 -> 결속 검증")
    else:
        say(f"앞의 명령이 {root}에 파일을 놓다 끊겼다. 그 명령의 남은 일을 마저 한다. 준 세트는 쓰지 않는다")
        if not apply:
            layout.check_stopped(root)
    if not apply:
        say("dry-run이다. 폴더를 바꾸지 않았다. 적용하려면 --apply를 붙인다.")
        return RC_OK
    root.mkdir(parents=True, exist_ok=True)
    started = False
    try:
        with file_lock(layout.LAYOUT_LOCK, str(root), timeout=_WRITE_LOCK_TIMEOUT):
            started = layout.unfinished(root)  # 잠금을 기다리는 동안 다른 명령이 끊겼거나 끝났을 수 있다.
            if started:
                say(f"끊긴 명령을 마쳤다: {layout.finish_stopped(root)}")
            else:
                _place_new_root(root, files or _set_files(set_dir)[1])
                started = True
    except Exception as exc:
        if not started and not isinstance(exc, layout.StartedError):
            say(f"거부: 파일을 놓기 전에 실패했다: {exc}")
            return RC_REFUSED
        say(
            f"오류: 파일을 놓기 시작한 뒤에 실패했다: {exc}. 원인을 없앤 뒤 같은 명령을 다시 실행한다. "
            "그래도 되지 않으면 폴더를 비우고 세트를 다시 복원한다"
        )
        return RC_FAILED
    settings.detect_single_file()
    rc = _verify_binding(settings, say)
    if rc == RC_OK:
        say("복원 완료: 결속 검증을 통과했다")
    return rc


def restore_single(
    set_dir: str | Path,
    settings: Any,
    *,
    apply: bool = False,
    on_event: Callable[[str], None] | None = None,
) -> int:
    """백업 세트로 단일 root의 두 파일을 되돌린다. 새 폴더이면 root를 만든다. 기본은 dry-run이다. 종료 코드를 돌려준다."""
    say = on_event or _print
    try:
        if _makes_new_root(settings):
            return _restore_into_new_folder(Path(set_dir), settings, apply=apply, say=say)
        plan = _precheck(Path(set_dir), settings)
    except _RefusedError as exc:
        say(f"거부: {exc}")
        return exc.rc
    except (BackupError, RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
        say(f"거부: {exc}")
        return RC_REFUSED
    say(f"사전 점검 통과: root={plan.root.name}, 세트={plan.set_dir.name}, 적용 id={plan.restore_id}")
    say("계획: 임시 복사 -> 판본 epoch 갱신(판본 표가 있을 때) -> single.db 보존 링크 -> 곁파일 여섯 이동 -> billing.db 교체 -> single.db 교체 -> 점검 -> 결속 검증")
    if not apply:
        say("dry-run이다. root를 바꾸지 않았다. 적용하려면 --apply를 붙인다.")
        return RC_OK
    return _apply(plan, settings, say)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse의 기본값 2는 "root가 바뀌었을 수 있다"와 겹친다(#692).
        self.print_usage(sys.stderr)
        self.exit(RC_REFUSED, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    from opencrab.config import expand_user_path

    parser = _Parser(
        prog="python -m opencrab.stores.single_restore",
        description="백업 세트로 단일 SQLite root의 single.db와 billing.db를 되돌린다. 새 폴더이면 root를 만든다. 기본은 dry-run이다.",
    )
    parser.add_argument("set_dir", type=expand_user_path, help="backup_single_root가 만든 세트 디렉터리")
    parser.add_argument("--apply", action="store_true", help="root를 실제로 바꾼다(기본은 점검과 계획 출력만)")
    args = parser.parse_args(argv)
    try:
        from opencrab.config import get_settings

        settings = get_settings()
    except Exception as exc:
        print(f"ERROR: 설정을 읽지 못했다: {exc}", file=sys.stderr)
        return RC_REFUSED
    try:
        return restore_single(args.set_dir, settings, apply=args.apply)
    except Exception as exc:
        # 예상하지 못한 예외가 미처리 종료 코드 1(거부)로 읽히지 않게 한다. KeyboardInterrupt와 SystemExit은 덮지 않는다.
        message = f"ERROR: 예상하지 못한 실패다(apply={args.apply}). apply=True면 root가 바뀌었을 수 있다: {exc}"
        print(message, file=sys.stderr)
        return RC_FAILED


if __name__ == "__main__":  # pragma: no cover - 하위 프로세스 시험에서 실행한다
    raise SystemExit(main())
