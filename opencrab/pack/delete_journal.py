"""`delete_pack` 재개 저널 — 크래시로 남은 부분 삭제 상태를 식별한다(#327).

다섯 파일과 PG 경로의 `delete_pack`은 graph, doc, vector를 따로 커밋한다.
지원 단일 SQLite의 공개 삭제는 DB 안에서 원자 완료하므로 이 외부 저널을 만들지 않는다. 중간에 죽으면 일부 축만 지워진 채 남는데, 이 모듈이 그 상태를
기록하고 다음 실행이 읽어 판단하게 한다.

**계약은 명시-확인 전용이다(리드 재정, opencrab-dump #61 rename 저널과 동형의 원자적
교체 방식).** 자동 재개는 없다.

  1. 재실행이 기존 저널을 보면 **기본은 탐지·보고뿐**이다 — 스토어를 건드리지
     않고 `DeletePackJournalPending` 을 던진다(`opencrab.pack.load.delete_pack` 이
     축 상태·라이브 카운트·창 경고를 담아 던진다, 이 모듈은 예외 타입만 정의한다).
  2. 운영자가 그 보고를 보고 `resume=True` 를 명시해야만 완주한다.
  3. `resume=True` 라도 팩 동일성 부정 신호(저널 생성 시점 대비 `created_at`
     불일치)가 있으면 `DeletePackJournalConflict` 로 거부한다.
     일치는 증명이 아니므로 통과 증거로 쓰지 않고, 불일치만 확실한 부정 신호로
     차단에 쓴다(SQLite `datetime('now')` 초 단위 충돌 실측, 5라운드 codex).
     레지스트리 행이 사라진 팩은 그 앞의 소유권 게이트가 `PackNotFoundError` 로
     먼저 거부한다(#434).
  4. 저널이 찢어져 파싱할 수 없으면 "없음"으로 접지 않고 `DeletePackJournalCorrupt`
     를 던진다 — 소유 증거가 있는데 없는 것처럼 굴면 다른 실행이 같은 팩에 겹쳐
     쓴다.
  5. 한 호출이 정상 종료하면서 모든 축을 `done` 으로 두면 `delete_pack` 이 반환 전에
     `clear_journal` 로 저널을 지운다(#682). 그래서 같은 팩의 다음 삭제는 저널 없이
     시작한다. 진입에서 읽은 저널은 축 상태와 관계없이 1~3을 따른다.

축 값의 재실행 여부는 **`done` 플래그로만** 판정한다(`count`/`clean` 이 채워져
있어도 그것을 "이미 실행됨"의 근거로 쓰지 않는다) — 정상 종료해도 개별 노드 실패를
삼키고 진행하는 축이 있어(그래프·doc 삭제 루프) `count>0` 인 채로 일부만 지워질 수
있기 때문이다.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

JOURNAL_SCHEMA = 1

# 다섯 파일과 PG `delete_pack` 의 축 이름 정본(schema 1). 완료 판정과 저널 초기화가 함께 쓴다.
JOURNAL_AXES = ("node_twin_loop", "doc_node_extra_and_sources", "graph_nodes", "vectors")


class DeletePackJournalCorrupt(Exception):  # noqa: N818 - public domain exception name
    """저널 파일이 있는데 읽을 수 없다(파싱 실패 또는 스키마 불일치).

    "없음"으로 접으면 소유 증거가 사라진 채 재개가 열린다 — opencrab-dump #61
    rename 저널의 `load_journal` 계약과 동형.
    """


class DeletePackJournalPending(Exception):  # noqa: N818 - public domain exception name
    """저널이 있고 `resume` 플래그가 없다 — 탐지·보고만 하고 무쓰기로 멈춘다."""


class DeletePackJournalConflict(Exception):  # noqa: N818 - public domain exception name
    """`resume=True` 인데 팩 동일성 부정 신호가 있어 거부한다(행 소멸/created_at 불일치)."""


def _slug(pack_name: str) -> str:
    """팩 이름을 파일 시스템에 안전한 고정 길이 토큰으로 만든다.

    팩 이름은 유니코드·구분자를 포함할 수 있어 파일명으로 직접 쓰면 경로 구분자
    충돌·길이 제한을 만난다. 해시라 이름이 달라도 충돌 확률은 무시할 수준이고,
    잠금 파일명과 저널 파일명이 같은 `_slug` 를 공유해 항상 짝을 이룬다.
    """
    return hashlib.sha256(pack_name.encode("utf-8")).hexdigest()[:32]


def lock_filename(pack_name: str) -> str:
    """`delete_pack` 실행 전체를 감싸는 `opencrab.locking.file_lock` 파일명.

    팩마다 갈라야 서로 다른 팩의 `delete_pack` 이 불필요하게 직렬화되지 않는다.
    """
    return f"delete-pack-{_slug(pack_name)}.lock"


def journal_path(data_dir: str | os.PathLike[str], pack_name: str) -> Path:
    return Path(data_dir) / "delete-pack-journals" / f"{_slug(pack_name)}.json"


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate journal field")
        result[key] = value
    return result


def load_journal(
    data_dir: str | os.PathLike[str], pack_name: str, *, schema: int = JOURNAL_SCHEMA,
) -> dict[str, Any] | None:
    """저널이 없으면 `None`, 있는데 못 읽으면 `DeletePackJournalCorrupt`."""
    path = journal_path(data_dir, pack_name)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise DeletePackJournalCorrupt(f"삭제 저널 경로가 유효하지 않다({path})") from None
        return None
    except (OSError, ValueError) as exc:
        raise DeletePackJournalCorrupt(
            f"삭제 저널을 읽을 수 없다({path}): {exc}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema") != schema:
        raise DeletePackJournalCorrupt(
            f"삭제 저널 스키마가 다르다({path}): {payload!r}"
        )
    if schema == 2:
        keys = {"schema", "pack_id", "operation_id", "incarnation", "state", "result"}
        state = payload.get("state")
        result = payload.get("result")
        valid_result = (
            result is None if state == "pending" else
            isinstance(result, list) and len(result) == 3
            and all(type(count) is int and count >= 0 for count in result)
        )
        if (
            set(payload) != keys
            or payload.get("pack_id") != pack_name
            or not isinstance(payload.get("operation_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", payload["operation_id"])
            or not isinstance(payload.get("incarnation"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", payload["incarnation"])
            or state not in ("pending", "committed")
            or not valid_result
        ):
            raise DeletePackJournalCorrupt(f"삭제 저널 내용이 유효하지 않다({path})")
    return payload


def journal_lock(data_dir: str | os.PathLike[str], *, timeout: float | None = None):
    """저널 변경과 백업 포착을 같은 root에서 직렬화한다."""
    from opencrab.locking import file_lock

    return file_lock("delete-journals.lock", str(Path(data_dir).resolve()), timeout=timeout)


def save_journal(data_dir: str | os.PathLike[str], pack_name: str, payload: dict[str, Any], *, timeout: float | None = None) -> None:
    """저널 잠금 안에서 임시 파일을 원자적으로 교체한다."""
    with journal_lock(data_dir, timeout=timeout):
        _save_journal(data_dir, pack_name, payload)


def _save_journal(data_dir: str | os.PathLike[str], pack_name: str, payload: dict[str, Any]) -> None:
    """임시파일 + fsync + `os.replace` 로 원자적 교체(opencrab-dump #61 rename 저널과 동형).

    쓰기 도중 죽어도(예: `os.replace` 직전) 기존 저널 파일은 그대로 남는다 —
    이전 값을 읽는 재실행이 "반쯤 쓰인" 내용을 절대 보지 않는다.
    """
    path = journal_path(data_dir, pack_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + f".tmp-{os.getpid()}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)  # replace 성공 뒤엔 이미 없어 무해한 no-op
    if os.name == "nt":
        # Windows 는 디렉터리를 os.open() 으로 열 수 없다(PermissionError) —
        # 이 시점에 파일 내용은 위 os.fsync(fh.fileno())로 이미 디스크에
        # 내려갔고 os.replace() 도 끝났으므로 저널 자체는 안전하다. 다만
        # "교체됐다"는 디렉터리 메타데이터 자체의 durability(크래시 시 되돌아가지
        # 않는다는 보장)는 POSIX 전용 계약이라 Windows 에서는 이 단계를
        # 건너뛴다 — 그만큼 durability 보장은 약해진다(#327 재리뷰 P1,
        # id 3948310372). Windows 는 지원 대상이 아니다(#322). CI 도 Windows 에서
        # 돌지 않으므로 이 분기는 종단 검증된 적이 없다.
        return
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def is_complete(journal: Any) -> bool:
    """schema 1 저널의 모든 축이 정확히 `done=True` 이면 참이다.

    축이 빠졌거나 `done` 이 `True` 가 아니거나 모양이 다르면 거짓이다(보수적 판정).
    `schema` 도 정확히 정수 1이어야 한다. `True` 와 `1.0` 은 `== 1` 이지만 완료로 보지 않는다.
    진입한 저널을 끝난 삭제로 접는 데 쓰지 않는다. 재개 도중 죽은 저널도 모든 축이
    참일 수 있기 때문이다(#682). 한 호출이 정상 종료한 뒤의 정리 판정에만 쓴다.
    """
    if not isinstance(journal, dict):
        return False
    schema = journal.get("schema")
    if type(schema) is not int or schema != JOURNAL_SCHEMA:
        return False
    axes = journal.get("axes")
    if not isinstance(axes, dict):
        return False
    return all(
        isinstance(axes.get(name), dict) and axes[name].get("done") is True
        for name in JOURNAL_AXES
    )


def clear_journal(
    data_dir: str | os.PathLike[str], pack_name: str, *, timeout: float | None = None,
) -> None:
    """완료된 삭제의 저널을 저널 잠금 아래에서 지운다.

    `delete_pack` 은 한 호출이 정상 종료하면서 모든 축을 `done` 으로 둔 때만 부른다(#682).
    `unlink` 한 번이라 중간 상태가 없다. 지우기 전에 죽으면 완료 저널이 남고, 다음
    호출은 그것을 다른 저널과 같이 보고한다. 운영자의 `resume=True` 가 정리한다.
    """
    with journal_lock(data_dir, timeout=timeout):
        journal_path(data_dir, pack_name).unlink(missing_ok=True)
