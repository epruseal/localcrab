"""새 설치의 단일 SQLite root를 만든다(#973). ``opencrab init``과 플러그인의 첫 시작이 쓴다.

빈 다섯 파일을 임시 폴더에 만들고 전환 도구(``single_merge``)로 합친다. 표, 색인, 트리거를 만드는 코드가 하나라서
새 설치와 전환한 설치의 구조가 갈라지지 않는다. 벡터 표는 만들지 않는다. ``init`` 뒤에 ``EMBED_DIM``을 고칠 수 있어야
한다. 대신 "아직 없다"는 표식을 두어 나중의 유실과 구별한다(``_source_tables``).

호출자가 데이터 폴더의 ``bootstrap.lock``을 쥔다.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from opencrab.stores import _single_layout as layout
from opencrab.stores._source_tables import VECTOR_TABLE_PENDING

if TYPE_CHECKING:
    from opencrab.config import Settings

COMMAND = "init"
_SOURCES = ["graph.db", "doc_store.db", "opencrab.db"]


def starts_as_one_file(settings: Settings) -> bool:
    """이 설정과 폴더의 새 설치를 단일 파일로 시작하면 참이다. 아니면 다섯 파일로 시작한다.

    단일 파일을 쓸 수 없는 플랫폼과 벡터 저장소, SQLite URL이 끊기는 경로, 이 제품의 데이터가 이미 있는 폴더가
    거짓이다. 그 밖의 파일은 함께 있어도 된다.
    """
    if settings.storage_mode != "sqlite" or settings.single_sqlite_file or settings.vector_backend_resolved != "sqlite-vec":
        return False
    root = os.path.realpath(settings.local_data_dir)
    return (
        hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and "?" not in root
        and not layout.data_names(Path(root), settings.vector_db_file)
    )


def create_root(settings: Settings, *, issue_token: bool) -> tuple[str, str | None]:
    """빈 단일 root와 로컬 사용자를 만들고 (사용자 id, 토큰)을 돌려준다. 쥔 설정도 새 root를 보게 한다."""
    root = Path(os.path.realpath(settings.local_data_dir))
    with tempfile.TemporaryDirectory(prefix="localcrab-") as folder:
        merged = Path(folder, layout.SINGLE)
        source = Path(folder, "five")
        source.mkdir()
        user = _empty_stores(settings.at_folder(source), issue_token)
        _merge(source, merged)
        with layout.staged(root) as staging:
            shutil.copyfile(merged, staging / layout.SINGLE)
            shutil.copyfile(source / layout.BILLING, staging / layout.BILLING)
            layout.seal(root, staging, source=COMMAND)
            layout.place(root, COMMAND)
    settings.detect_single_file()
    return user


def _empty_stores(settings: Settings, issue_token: bool) -> tuple[str, str | None]:
    from opencrab.auth import bootstrap_local_user
    from opencrab.billing.hooks import BillingHooks
    from opencrab.stores.factory import (
        make_billing_sql_store,
        make_doc_store,
        make_graph_store,
        make_sql_store,
    )

    stores = []
    try:
        for make in (make_sql_store, make_graph_store, make_doc_store):
            stores.append(make(settings))
        stores.append(make_billing_sql_store(settings, stores[0]))
        if not all(store.available for store in stores) or not BillingHooks(stores[-1]).tables_ready:
            raise layout.LayoutError("the empty stores of the new folder could not be made")
        return bootstrap_local_user(stores[0], issue_token=issue_token)
    finally:
        for store in reversed(stores):
            store.close()


def _merge(source: Path, merged: Path) -> None:
    from opencrab.stores.single_merge import finalize, merge, plan

    checked = plan(source, _SOURCES, immutable=False)
    if checked["collisions"]:
        raise layout.LayoutError("the empty stores of the new folder have the same name twice")
    report = merge(source, merged, _SOURCES, checked, immutable=False, cache_kib=2048, min_free_gib=0, log=lambda _line: None)
    with closing(sqlite3.connect(report["partial"])) as conn:
        conn.execute(f"CREATE TABLE {VECTOR_TABLE_PENDING} (note TEXT)")
        conn.commit()
    finalize(Path(report["partial"]), merged)
