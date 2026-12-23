"""덜 갖춰진 다섯 파일 데이터 폴더를 저장소를 열기 전에 가린다(#973, #1006).

저장소를 여는 것만으로 빈 파일이 생긴다. 그러면 없어진 파일이 0건인 정상 저장소로 보이고, 사용자가 없는
서버가 뜬다. 여기서는 파일을 읽기만 해서 그 상태를 가린다. 단일 파일은 게시 대장이, PostgreSQL은 연결이 그
일을 맡으므로 대상이 아니다.

한계: ``vectors.db``가 없는 것은 거부하지 않는다. 벡터를 쓰지 않는 적재 경로가 있어서 등록부만으로는 유실과
구별할 수 없다. 비정상 종료로 ``-wal``이 남은 DB를 읽으면 SQLite가 ``-shm``을 만들 수 있다.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

from opencrab.observability.error_origin import OperatorActionError
from opencrab.stores._legacy_data import _connect_read_only, _known_empty

if TYPE_CHECKING:
    from opencrab.config import Settings

LOST_REGISTRY = (
    "opencrab.db is missing or has no user, but graph.db or doc_store.db has data. If opencrab.db was lost, "
    "restore it from a backup (docs/live-backup.md) before you run 'opencrab init'."
)


class MissingStoreFileError(OperatorActionError):
    """내용이 있던 폴더에서 저장소 파일이 없어졌다."""


class UninitialisedFolderError(RuntimeError):
    """데이터 폴더에 사용자가 없다. 문장에 폴더 경로가 있으므로 원격 응답에 싣지 않는다."""


def _separate_files(settings: Settings) -> bool:
    return settings.is_local and not settings.single_sqlite_file


def _path(settings: Settings, name: str) -> str:
    return os.path.join(settings.local_data_dir, name)


def _content_was_stored(registry: str) -> bool:
    """``opencrab.db``에 내용을 쓴 흔적이 있는지 본다.

    ``opencrab init``은 기본 팩의 행을 만든다. 그 행만으로는 새 설치와 구별할 수 없으므로 노드와 엣지의 등록이나
    주입 시각을 함께 본다. 두 열은 옛 등록부에 없을 수 있다. 읽지 못한 파일은 근거로 쓰지 않는다. SQL 저장소를
    여는 쪽이 그 오류를 낸다.
    """
    if not os.path.isfile(registry):
        return False
    try:
        with closing(_connect_read_only(registry)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {row["name"].lower() for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for table in ("ontology_nodes", "ontology_edges"):
                if table in tables and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():  # noqa: S608
                    return True
            packs = conn.execute("SELECT * FROM packs").fetchall() if "packs" in tables else []
    except sqlite3.Error:
        return False
    return any(not row.get("is_default") or row.get("ingested_at") for row in map(dict, packs))


def refuse_missing_store_files(settings: Settings) -> None:
    """내용이 있던 폴더에 ``graph.db``나 ``doc_store.db``가 없으면 거부한다.

    그래프, 문서, 벡터 저장소를 만드는 함수가 모두 부른다. 셋이 같은 두 파일을 보므로 여는 순서나
    ``VECTOR_DB_FILE``이 문서 파일을 가리키는 설정이 결과를 바꾸지 않는다.
    """
    if not _separate_files(settings):
        return
    missing = [name for name in ("graph.db", "doc_store.db") if not os.path.exists(_path(settings, name))]
    if missing and _content_was_stored(_path(settings, "opencrab.db")):
        raise MissingStoreFileError(
            f"{' and '.join(missing)} missing from LOCAL_DATA_DIR, but opencrab.db shows that this folder had content. "
            "No store was opened, so no empty file hides the loss. Restore the missing file from a backup "
            "(docs/live-backup.md). To continue without that content, create an empty file with that name first."
        )


def registry_lost(settings: Settings) -> bool:
    """사용자가 없는데 그래프나 문서에 행이 있으면 참이다."""
    return (
        _separate_files(settings)
        and _known_empty(_path(settings, "opencrab.db"), "users")
        and not all(
            _known_empty(_path(settings, name), table)
            for name, table in (("graph.db", "graph_nodes"), ("doc_store.db", "doc_nodes"), ("doc_store.db", "doc_sources"))
        )
    )


def refuse_missing_registry(settings: Settings) -> None:
    """내용이 있는 폴더에 ``opencrab.db`` 파일이 없으면 거부한다. 빈 등록부가 유실을 가리지 않게 한다."""
    if not os.path.exists(_path(settings, "opencrab.db")) and registry_lost(settings):
        raise MissingStoreFileError(LOST_REGISTRY)


def refuse_folder_without_user(settings: Settings) -> None:
    """사용자가 한 명도 없는 폴더를 거부한다. 그런 서버는 모든 요청을 인증에서 막는다(#1006).

    로컬 사용자로 한정하지 않는다. HTTP와 REST는 어느 사용자의 토큰이든 받는다.
    """
    if _separate_files(settings) and _known_empty(_path(settings, "opencrab.db"), "users"):
        lost = f"{LOST_REGISTRY} " if registry_lost(settings) else ""
        raise UninitialisedFolderError(
            f"{lost}No user exists in the data folder {settings.local_data_dir!r}. Run 'opencrab init' with the same "
            "LOCAL_DATA_DIR, or set LOCAL_DATA_DIR to the folder that you initialised."
        )
