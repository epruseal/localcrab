"""덜 갖춰진 다섯 파일 데이터 폴더를 저장소를 열기 전에 가린다(#973, #1006).

저장소를 여는 것만으로 빈 파일이 생긴다. 그러면 없어진 파일이 0건인 정상 저장소로 보이고, 사용자가 없는
서버가 뜬다. 여기서는 새 파일을 만들지 않고 그 상태를 가린다. 단일 파일은 게시 대장이, PostgreSQL은 연결이 그
일을 맡으므로 대상이 아니다.

한계: ``vectors.db``가 없는 것은 거부하지 않는다. 벡터를 쓰지 않는 적재 경로가 있어서 다른 파일만으로는 유실과
구별할 수 없다. 비정상 종료로 ``-wal``이 남은 DB를 읽으면 SQLite가 ``-shm``을 만들 수 있다.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from opencrab.observability.error_origin import DiagnosticError, OperatorActionError
from opencrab.stores._legacy_data import _connect_read_only, _known_empty

if TYPE_CHECKING:
    from opencrab.config import Settings

_REGISTRY = "opencrab.db"
# 내용이 있으면 행이 생기는 표. opencrab.db에는 팩의 주입 시각이 남고, #635 앞의 판이 쓴 노드와 엣지의 등록이 있다.
_CONTENT_TABLES = {"graph.db": ("graph_nodes",), "doc_store.db": ("doc_nodes", "doc_sources")}

LOST_REGISTRY = (
    "opencrab.db is missing or has no user, but graph.db or doc_store.db is in the same folder. If opencrab.db was "
    "lost, restore it from a backup (docs/live-backup.md) before you run 'opencrab init'."
)


class MissingStoreFileError(OperatorActionError):
    """내용이 있던 폴더에서 저장소 파일이 없어졌다."""


class UninitialisedFolderError(DiagnosticError):
    """데이터 폴더에 사용자가 없다. 문장에 폴더 경로가 있으므로 원격 응답에 싣지 않는다."""


def _separate_files(settings: Settings) -> bool:
    return settings.is_local and not settings.single_sqlite_file


def _path(settings: Settings, name: str) -> str:
    return os.path.join(settings.local_data_dir, name)


def _connect(path: str) -> sqlite3.Connection:
    """읽기 전용으로 연다. 강제 종료로 되돌릴 저널이 남은 파일은 쓰기 연결로 회복한 뒤 연다.

    읽기 전용 연결은 저널을 되돌리지 못한다. 저장소를 여는 쪽도 같은 회복을 하므로 여기서 먼저 해도 결과가 같다.
    """
    conn = _connect_read_only(path)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError as exc:
        conn.close()
        if (exc.sqlite_errorcode & 0xFF) != sqlite3.SQLITE_READONLY:
            raise
    except BaseException:
        conn.close()
        raise
    return sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=rw", uri=True)


def _content_was_stored(path: str) -> bool:
    """남은 파일 하나에 내용을 쓴 흔적이 있는지 본다. 손상된 파일은 근거로 쓰지 않는다.

    ``opencrab init``은 기본 팩의 행을 만든다. 그 행만으로는 새 설치와 구별할 수 없으므로 노드와 엣지의 등록이나
    주입 시각을 함께 본다. 두 열은 옛 등록부에 없을 수 있다. 앵커는 주입으로 세지 않는다. 기본 팩에 앵커만 있으면
    등록부에 흔적이 없다(#635). 그 앵커는 ``packs repair-anchors``가 다시 만든다.
    """
    if not os.path.isfile(path):
        return False
    try:
        with closing(_connect(path)) as conn:
            tables = {row[0].lower() for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            wanted = _CONTENT_TABLES.get(os.path.basename(path), ("ontology_nodes", "ontology_edges"))
            queries = [f"SELECT 1 FROM {table}" for table in wanted if table in tables]  # noqa: S608
            if os.path.basename(path) == _REGISTRY and "packs" in tables:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(packs)")}
                signs = [sign for column, sign in (("is_default", "is_default = 0"), ("ingested_at", "ingested_at IS NOT NULL"))
                         if column in columns]
                # is_default 열이 생기기 전의 등록부에는 기본 팩이 없다.
                queries.append(f"SELECT 1 FROM packs WHERE {' OR '.join(signs) if 'is_default' in columns else '1'}")  # noqa: S608
            return any(conn.execute(f"{query} LIMIT 1").fetchone() for query in queries)
    except sqlite3.OperationalError as exc:
        raise MissingStoreFileError(
            f"A store file is missing from LOCAL_DATA_DIR, and {os.path.basename(path)} cannot be read to see whether this "
            "folder had content. Stop the other processes that use the folder and check the file permissions, then try again.",
            log_reason="missing file, cannot check the other stores",
        ) from exc
    except sqlite3.DatabaseError:
        return False  # 저장소를 여는 쪽이 손상을 알린다.


def refuse_missing_store_files(settings: Settings, *, at_start: bool = False) -> None:
    """내용이 있던 폴더에 ``graph.db``나 ``doc_store.db``가 없으면 거부한다.

    로컬 파일을 만드는 그래프, 문서, 벡터 저장소의 생성 함수가 모두 부른다. 셋이 같은 두 파일을 보므로 여는
    순서나 ``VECTOR_DB_FILE``이 문서 파일을 가리키는 설정이 결과를 바꾸지 않는다.

    ``at_start``이면 그래프와 문서 파일도 서로의 근거로 본다. 원문만 있는 옛 기본 팩은 등록부에 흔적이 없다. 생성
    함수는 이것을 보지 않는다. 새 폴더에서 한 저장소에 쓴 뒤 다른 저장소를 처음 여는 스크립트는 정상이다.
    """
    if not _separate_files(settings):
        return
    missing = [name for name in _CONTENT_TABLES if not os.path.exists(_path(settings, name))]
    evidence = (_REGISTRY, *_CONTENT_TABLES) if at_start else (_REGISTRY,)
    if missing and any(_content_was_stored(_path(settings, name)) for name in evidence):
        raise MissingStoreFileError(
            f"{' and '.join(missing)} missing from LOCAL_DATA_DIR, but the other files show that this folder had content. "
            "No store was opened, so no empty file hides the loss. Restore the missing file from a backup "
            "(docs/live-backup.md). To continue without that content, create an empty file with that name first.",
            log_reason=f"{' and '.join(missing)} missing from LOCAL_DATA_DIR. Restore the missing file from a backup.",
        )


def refuse_missing_registry(settings: Settings) -> None:
    """``graph.db``나 ``doc_store.db``가 있는 폴더에 ``opencrab.db``가 없으면 거부한다.

    서버와 자동 생성은 등록부를 먼저 만든다. 그래서 다른 두 파일이 비어 있어도 등록부가 없는 것은 정상이 아니다.
    """
    if (
        _separate_files(settings)
        and not os.path.exists(_path(settings, _REGISTRY))
        and any(os.path.exists(_path(settings, name)) for name in _CONTENT_TABLES)
    ):
        raise MissingStoreFileError(LOST_REGISTRY, log_reason="missing opencrab.db, restore it from a backup")


def refuse_folder_without_registry(settings: Settings) -> None:
    """새 폴더에 파일을 만들기 전에 거부한다.

    등록부를 함께 열지 않는 호출은 ``graph.db``나 ``doc_store.db``만 남긴다. 그러면 다음 시작이 등록부의 유실로 본다.
    """
    if _separate_files(settings) and not os.path.exists(_path(settings, _REGISTRY)):
        raise MissingStoreFileError(
            "No database exists in LOCAL_DATA_DIR, so no store was opened. Run 'opencrab init' with the same "
            "LOCAL_DATA_DIR, or set LOCAL_DATA_DIR to the folder that you initialised.",
            log_reason="No database exists. Check LOCAL_DATA_DIR before you run 'opencrab init'.",
        )


def lost_registry_advice(settings: Settings) -> str:
    """등록부에 사용자가 없는데 다른 파일에 행이 있으면 백업을 먼저 말하는 문장을, 아니면 빈 글을 준다.

    이전 판은 없어진 등록부 자리에 빈 파일을 만들었다. 사용자가 생기기 전의 옛 설치도 같은 모습이라 거부하지는 않는다.
    """
    if (
        _separate_files(settings)
        and _known_empty(_path(settings, _REGISTRY), "users")
        and not all(_known_empty(_path(settings, name), table) for name, tables in _CONTENT_TABLES.items() for table in tables)
    ):
        return f"{LOST_REGISTRY} "
    return ""


def refuse_folder_without_user(settings: Settings) -> None:
    """사용자가 한 명도 없는 폴더를 거부한다. 그런 서버는 모든 요청을 인증에서 막는다(#1006).

    로컬 사용자로 한정하지 않는다. HTTP와 REST는 어느 사용자의 토큰이든 받는다.
    """
    if _separate_files(settings) and _known_empty(_path(settings, _REGISTRY), "users"):
        advice = lost_registry_advice(settings)
        raise UninitialisedFolderError(
            f"{advice}No user exists in the data folder {settings.local_data_dir!r}. Run "
            "'opencrab init' with the same LOCAL_DATA_DIR, or set LOCAL_DATA_DIR to the folder that you initialised.",
            log_reason=advice + "No user exists. Run 'opencrab init' with the same LOCAL_DATA_DIR.",
        )
