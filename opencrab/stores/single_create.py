"""새 설치의 단일 SQLite root를 만든다(#973). ``opencrab init``과 플러그인의 첫 시작이 쓴다.

빈 다섯 파일을 데이터 폴더 안의 임시 폴더에 만들고 전환 도구(``single_merge``)로 합친다. 표, 색인, 트리거를 만드는 코드가 하나라서
새 설치와 전환한 설치의 구조가 갈라지지 않는다. 벡터 표는 만들지 않는다. ``init`` 뒤에 ``EMBED_DIM``을 고칠 수 있어야
한다. 대신 "아직 없다"는 표식을 두어 나중의 유실과 구별한다(``_source_tables``).

호출자가 데이터 폴더의 ``bootstrap.lock``을 쥔다.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from opencrab.observability.error_origin import with_log_reason
from opencrab.stores import _single_layout as layout
from opencrab.stores._data_folder import MissingStoreFileError
from opencrab.stores._source_tables import VECTOR_TABLE_PENDING

if TYPE_CHECKING:
    from opencrab.config import Settings

COMMAND = "init"
SOURCES = ["graph.db", "doc_store.db", "opencrab.db"]
_NO_LINKS = {errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}


def starts_as_one_file(settings: Settings) -> bool:
    """이 설정과 폴더의 새 설치를 단일 파일로 시작하면 참이다. 아니면 다섯 파일로 시작한다.

    단일 파일을 쓸 수 없는 플랫폼과 벡터 저장소, 다섯 파일이 이미 있는 폴더가 거짓이다. 이 제품의 것이 아닌 파일은
    함께 있어도 된다. 이 제품의 다른 이름만 남은 폴더는 거부한다.
    """
    if settings.storage_mode != "sqlite" or settings.single_sqlite_file or settings.vector_backend_resolved != "sqlite-vec":
        return False
    root = os.path.realpath(settings.local_data_dir)
    if not layout.platform_supports_single_file():
        return False
    found = layout.data_names(Path(root), settings.vector_db_file)
    if found and not layout.has_separate_files(found):
        # VECTOR_DB_FILE can point outside the data folder. The message then names the setting, not the path.
        names = dict.fromkeys(
            "VECTOR_DB_FILE" if os.path.isabs(name) or ".." in Path(name).parts else name for name in found)
        raise MissingStoreFileError(
            f"{', '.join(names)} is in LOCAL_DATA_DIR, but the databases that belong to it are missing. Restore them from a "
            "backup (docs/live-backup.md). To start without that content, move the named files away first."
        )
    return not found


def create_root(settings: Settings, *, issue_token: bool) -> tuple[str, str | None] | None:
    """빈 단일 root와 로컬 사용자를 만들고 (사용자 id, 토큰)을 돌려준다. 쥔 설정도 새 root를 보게 한다.

    하드 링크가 없는 파일 시스템에서는 만들지 않고 None을 돌려준다. 호출자가 다섯 파일로 시작한다.
    """
    root = Path(os.path.realpath(settings.local_data_dir))
    try:
        found = layout.intruders(root, COMMAND)
        if found:
            raise layout.LayoutError(f"{', '.join(found)} must not be in a new folder")
        return _create(root, settings, issue_token)
    except (OSError, ValueError, sqlite3.Error, SQLAlchemyError) as exc:
        raise layout.LayoutError(f"the new folder could not be made: {exc}") from exc


def _create(root: Path, settings: Settings, issue_token: bool) -> tuple[str, str | None] | None:
    from opencrab.auth import bootstrap_local_user

    # 데이터 폴더 안에서 만든다. 경로와 파일 시스템의 조건을 한 번만 보면 된다.
    with tempfile.TemporaryDirectory(prefix="single-root.work-", dir=root) as folder:
        if not has_links(Path(folder)):
            return None
        merged = Path(folder, layout.SINGLE)
        source = Path(folder, "five")
        source.mkdir()
        with separate_stores(settings.at_folder(source)) as sql:
            user = bootstrap_local_user(sql, issue_token=issue_token)
        merge_files(source, merged, SOURCES, vectors=False)
        with layout.staged(root) as staging:
            shutil.copyfile(merged, staging / layout.SINGLE)
            shutil.copyfile(source / layout.BILLING, staging / layout.BILLING)
            layout.seal(root, staging, source=COMMAND)
            layout.place(root, COMMAND)
    settings.detect_single_file()
    return user


def has_links(folder: Path) -> bool:
    """``folder``의 파일 시스템이 하드 링크를 지원하면 참이다. 파일 둘을 남기므로 임시 폴더를 준다."""
    probe = folder / "link"
    probe.touch()
    try:
        os.link(probe, folder / "link2")
    except OSError as exc:
        if exc.errno in _NO_LINKS:
            return False
        raise
    return True


@contextmanager
def separate_stores(settings: Settings) -> Iterator[Any]:
    """그래프, 문서, SQL, 사용량 저장소를 열어 없는 파일과 표를 만들고 SQL 저장소를 준다."""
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
            raise layout.LayoutError("the stores that become the single database could not be opened")
        yield stores[0]
    finally:
        for store in reversed(stores):
            store.close()


def merge_files(source: Path, merged: Path, files: list[str], *, vectors: bool, cache_kib: int = 2048) -> None:
    """``source``의 DB들을 새 파일 ``merged`` 하나로 합치고 원본과 대조한다. ``vectors``는 vec0 표가 있다는 뜻이다."""
    from opencrab.stores.single_merge import (
        finalize,
        merge,
        plan,
        refuse_missing_source_tables,
        verify,
    )

    def quiet(_line: str) -> None:
        return None

    checked = plan(source, files, immutable=False)
    if checked["collisions"]:
        names = ", ".join(sorted({item["object"] for item in checked["collisions"]}))
        raise layout.LayoutError(f"two source databases have an object with the same name: {names}")
    refuse_missing_source_tables(checked)
    report = merge(source, merged, files, checked, immutable=False, cache_kib=cache_kib, min_free_gib=0, log=quiet)
    partial = Path(report["partial"])
    found = verify(source, partial, files, checked, report, immutable=False, cache_kib=cache_kib, log=quiet)
    if not found["ok"]:
        reason = "the merged database differs from its sources"
        raise with_log_reason(layout.LayoutError(f"{reason}: {found}"), reason)
    if not vectors:
        with closing(sqlite3.connect(partial)) as conn:
            conn.execute(f"CREATE TABLE {VECTOR_TABLE_PENDING} (note TEXT)")
            conn.commit()
    finalize(partial, merged)
