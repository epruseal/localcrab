"""지운 백엔드의 데이터만 남은 폴더로 빈 저장소를 시작하는 일을 막는다(#773).

설정 검사는 지운 백엔드를 고르는 값을 거부한다. 그 안내를 보고 값만 바꾸면 데이터 폴더의 옛 파일을
아무도 읽지 않고, 서비스는 0건인 정상 저장소로 보인다. 여기서는 옛 파일이 있고 새 저장소가 비어
있는 상태만 가린다. 새 저장소에 행이 하나라도 있으면 통과하므로 일부만 옮긴 상태는 가리지 못한다.
건수 대조는 ``docs/migrations.md`` 8절의 절차가 맡는다.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from opencrab.config import Settings

logger = logging.getLogger(__name__)


class UnmigratedDataError(RuntimeError):
    """데이터 폴더에 지운 백엔드의 데이터가 있고 그 자리를 이은 저장소는 비어 있다."""


def _refusal(what: str, store: str, section: int) -> UnmigratedDataError:
    return UnmigratedDataError(
        f"LOCAL_DATA_DIR holds {what}, which this version cannot read, and the {store} store is empty. "
        f"Read docs/migrations.md section {section} before you start the service. "
        "To start with an empty store, rename the old file or directory first."
    )


def _kuzu_refusal() -> UnmigratedDataError:
    return _refusal("a Kuzu graph (graph.kuzu)", "graph", 8)


def _chroma_refusal() -> UnmigratedDataError:
    return _refusal("Chroma vectors (chroma/)", "vector", 6)


def _chroma_holds_vectors(directory: str) -> bool:
    """로컬 Chroma 폴더에 벡터가 있는지 본다. 읽을 수 없으면 있다고 본다.

    Chroma는 폴더를 여는 것만으로 빈 카탈로그를 만들므로 폴더의 존재로는 가릴 수 없다. ``embeddings``는
    컬렉션마다의 레코드 표이고 추가와 삭제가 바로 반영된다(chromadb 1.5.9 실측).
    """
    catalog = Path(directory, "chroma.sqlite3")
    if not os.path.lexists(catalog):
        return False
    try:
        conn = sqlite3.connect(f"{catalog.absolute().as_uri()}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT 1 FROM embeddings LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return True


def _has_kuzu_graph(settings: Settings) -> bool:
    # Kuzu 데이터는 드라이버 없이 읽을 수 없으므로 존재만 본다. 판에 따라 파일이거나 폴더다.
    return os.path.lexists(os.path.join(settings.local_data_dir, "graph.kuzu"))


def _has_chroma_vectors(settings: Settings) -> bool:
    return _chroma_holds_vectors(os.path.join(settings.local_data_dir, "chroma"))


def legacy_data_present(settings: Settings) -> bool:
    """데이터 폴더에 지운 백엔드의 데이터가 있는지 옛 파일만 보고 답한다."""
    return _has_kuzu_graph(settings) or _has_chroma_vectors(settings)


def _known_empty(path: str, table: str) -> bool:
    """SQLite 파일이 없거나 ``table``에 행이 없으면 참이다. 파일을 만들거나 고치지 않는다.

    읽지 못한 파일은 비었다고 하지 않는다. 저장소를 여는 쪽이 그 오류를 낸다.
    """
    if not os.path.lexists(path):
        return True
    # 쓰는 프로세스가 없으면 -wal이 없다. 그때 immutable로 열어야 읽기만 해도 생기는 -shm이 남지 않는다.
    mode = "mode=ro" if os.path.lexists(path + "-wal") else "immutable=1"
    try:
        conn = sqlite3.connect(f"{Path(path).absolute().as_uri()}?{mode}", uri=True)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is None:
                return True
            return conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def refuse_empty_store_files(settings: Settings) -> None:
    """옛 데이터의 자리를 이을 SQLite 파일이 없거나 비었으면 거부한다. 저장소를 열기 전에 부른다.

    저장소를 여는 것만으로 쓰기 잠금 파일과 빈 표가 생기므로 파일을 읽기만 해서 먼저 가린다.
    """
    def path(name: str) -> str:
        return settings.single_sqlite_file or os.path.join(settings.local_data_dir, name)

    if _has_kuzu_graph(settings) and settings.is_local and _known_empty(path("graph.db"), "graph_nodes"):
        raise _kuzu_refusal()
    if _has_chroma_vectors(settings) and settings.vector_backend_resolved == "sqlite-vec":
        # vec0 가상 표는 확장이 있어야 읽는다. 벡터마다 한 행인 그림자 표는 그냥 읽힌다.
        if _known_empty(path(settings.vector_db_file), f"{settings.vector_collection}_rowids"):
            raise _chroma_refusal()


def refuse_unmigrated_data(settings: Settings, graph: Any, open_vectors: Callable[[Settings], Any]) -> None:
    """옛 데이터가 있고 새 저장소가 비었으면 ``UnmigratedDataError``를 올린다.

    연결하지 못한 저장소는 0건이 아니라 모르는 상태이므로 비었다고 판정하지 않는다. 건수를 읽다가 난
    연결 오류는 그대로 올린다. 옛 데이터가 있는 폴더에서는 확인하지 못한 채 시작하지 않는다. 벡터
    저장소는 옛 Chroma 벡터가 있을 때만 ``open_vectors``로 잠깐 열어 센다.
    """
    if _has_kuzu_graph(settings) and graph.available and graph.count_nodes() == 0:
        raise _kuzu_refusal()
    if _has_chroma_vectors(settings):
        vectors = open_vectors(settings)
        try:
            empty = vectors.available and vectors.count() == 0
        finally:
            vectors.close()
        if empty:
            raise _chroma_refusal()


def warn_unread_json_documents(settings: Settings, docs: Any) -> None:
    """``docs/``의 옛 JSON 문서를 서비스가 읽지 않는다고 알린다.

    서비스는 이 파일들을 전부터 읽지 않았다. 지금 뜨는 배포를 멈추지 않으려고 거부하지 않는다.
    """
    for name in ("nodes.json", "sources.json"):
        path = os.path.join(settings.local_data_dir, "docs", name)
        # 빈 모음은 "{}"다. 그보다 크면 행이 있다.
        if os.path.isfile(path) and os.path.getsize(path) > 2:
            if docs.available and not docs.list_nodes(limit=1) and not docs.list_sources(limit=1):
                logger.warning(
                    "LOCAL_DATA_DIR/docs holds JSON documents that the service does not read, and the document "
                    "store is empty. Read docs/migrations.md section 8."
                )
            return
