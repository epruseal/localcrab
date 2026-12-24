"""들어오는 엣지 색인 ``idx_edges_in``을 운영자가 만들고 지우는 명령의 본체(#1033).

색인이 없어도 조회의 답은 같고, 들어오는 엣지가 많은 노드의 이웃 조회가 느리다. 만드는 동안 다른 쓰기가
기다리고 끝난 뒤 다른 캐시가 한 번 무효가 되므로, 저장소를 열거나 쓰는 일로 만들지 않고 운영자가 때를
고른다. 절차는 ``docs/migrations.md``의 "들어오는 엣지 색인" 절에 있다.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from opencrab.stores._sql_graph_base import EDGE_IN_INDEX
from opencrab.versions.admin import RC_UNSUPPORTED, AdminError, bound_store


def _state(conn: sqlite3.Connection) -> dict[str, Any]:
    from opencrab.stores.local_graph_store import LocalGraphStore

    # 판정은 저장소 객체의 상태를 쓰지 않는다. 저장소를 열지 않으므로 이 읽기는 아무것도 만들지 않는다.
    state = LocalGraphStore._classify_schema(None, conn)  # type: ignore[arg-type]
    if state != "target":
        raise AdminError("unsupported_layout", "the graph schema is not current", RC_UNSUPPORTED)
    present = conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = 'graph_edges'",
        (EDGE_IN_INDEX.name,)).fetchone() is not None
    edges = conn.execute("SELECT count(*) FROM main.graph_edges").fetchone()[0]
    return {"index": EDGE_IN_INDEX.name, "present": present, "edges": edges}


def status(settings: Any) -> dict[str, Any]:
    """색인의 유무와 엣지 수."""
    return read_store(settings, "graph.db", _state)


def read_store(settings: Any, name: str, state: Callable[[sqlite3.Connection], dict[str, Any]]) -> dict[str, Any]:
    """저장소의 DB에서 ``state``를 읽는다. 다섯 파일이면 ``name``이다. 읽기 전용이고 ``write.lock``을 잡지 않는다."""
    with store_file(settings, name) as path, closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
    ) as conn:
        conn.execute("BEGIN")
        return state(conn)


@contextmanager
def store_file(settings: Any, name: str) -> Iterator[Path]:
    """로컬 저장소의 DB 파일. 다섯 파일이면 ``name``이다. 단일 파일은 결속을 확인하고 블록 동안 복원을 막는다."""
    if not settings.is_local:
        raise AdminError("unsupported_backend", "the command supports the local SQLite stores; "
                         "docs/migrations.md has the PostgreSQL statements", RC_UNSUPPORTED)
    if settings.single_sqlite_file:
        with bound_store(settings) as (path, _ident):
            yield path
        return
    from opencrab.stores._single_file import reject_single_root

    reject_single_root(settings.local_data_dir)
    path = Path(settings.local_data_dir) / name
    if not path.is_file():
        raise AdminError("store_not_found", f"{name} does not exist")
    yield path


def change(settings: Any, *, present: bool) -> dict[str, Any]:
    """색인을 만들거나 지운다. 이미 그 상태면 아무것도 바꾸지 않는다.

    ``seconds``는 잠금을 기다린 시간을 포함한다. ``edges``는 잠금을 잡기 전에 센 값이다.
    """
    from opencrab.stores.factory import make_graph_store

    before = status(settings)
    started = time.monotonic()
    changed = False
    if before["present"] != present:
        graph = make_graph_store(settings)
        try:
            changed = graph.set_incoming_edge_index(present)
        finally:
            graph.close()
    return {**before, "present": present, "changed": changed, "seconds": round(time.monotonic() - started, 2)}
