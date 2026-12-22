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
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from opencrab.config import Settings

logger = logging.getLogger(__name__)


class UnmigratedDataError(RuntimeError):
    """데이터 폴더에 지운 백엔드의 데이터가 있고 그 자리를 이은 저장소는 비어 있다."""


def _refusal(what: str, store: str) -> UnmigratedDataError:
    return UnmigratedDataError(
        f"LOCAL_DATA_DIR holds {what}, which this version cannot read, and the {store} store is empty. "
        "Read docs/migrations.md section 8 before you start the service. "
        "To start with an empty store, rename the old file or directory first."
    )


def legacy_data_present(settings: Settings) -> bool:
    """데이터 폴더에 지운 백엔드의 데이터가 있는지 파일만 보고 답한다."""
    # Kuzu 데이터는 드라이버 없이 읽을 수 없으므로 존재만 본다. 판에 따라 파일이거나 폴더다.
    return os.path.lexists(os.path.join(settings.local_data_dir, "graph.kuzu"))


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
    if legacy_data_present(settings) and settings.is_local:
        path = settings.single_sqlite_file or os.path.join(settings.local_data_dir, "graph.db")
        if _known_empty(path, "graph_nodes"):
            raise _refusal("a Kuzu graph (graph.kuzu)", "graph")


def refuse_unmigrated_data(settings: Settings, graph: Any) -> None:
    """옛 데이터가 있고 새 저장소가 비었으면 ``UnmigratedDataError``를 올린다.

    연결하지 못한 저장소는 0건이 아니라 모르는 상태이므로 비었다고 판정하지 않는다. 건수를 읽다가 난
    연결 오류는 그대로 올린다. 옛 데이터가 있는 폴더에서는 확인하지 못한 채 시작하지 않는다.
    """
    if legacy_data_present(settings) and graph.available and graph.count_nodes() == 0:
        raise _refusal("a Kuzu graph (graph.kuzu)", "graph")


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
