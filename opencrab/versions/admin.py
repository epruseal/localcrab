"""판본 운영 명령의 본체(#811 V1, #845, #881): 설치, 해제, 검증, ``epoch`` 갱신.

단일 SQLite 배치와 PostgreSQL 배치(``storage_mode = pg``)를 받는다. 이 모듈은 단일 SQLite 본체이고,
PostgreSQL 배치는 ``admin_pg``로 넘긴다. digest, tzdata 보고, 결과 대조는 두 방언이 함께 쓴다.

아래는 단일 SQLite 경로다.

세 명령은 저장소 factory를 거치지 않고 ``single.db``를 직접 연다. factory는 공유 수명 잠금을 잡으므로
쓰기 명령의 독점 수명 잠금과 함께 쓸 수 없다. 쓰기 명령은 복원 도구(S1)와 같은 순서로 독점 수명 잠금(대기
0)과 ``write.lock``을 잡는다(#811 6.2절 4번). 출력은 상태, 건수, digest, id뿐이고 본문과 속성 값은 내지
않는다(#811 8.4절).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import types
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.versions import schema as vschema

RC_OK = 0
RC_REFUSED = 1
RC_UNSUPPORTED = 2
_WRITE_LOCK_TIMEOUT = 5.0
# 판본 객체가 참조하는 기존 표. 하나라도 없으면 단일 파일 배치가 아니다.
_BASE_TABLES = ("single_file_metadata", "packs", "pack_delete_operations", "graph_nodes", "graph_edges",
                "doc_sources", "doc_source_integrity", "doc_nodes")
# 6.1절 표의 행 id 범위. 노드 칸과 원문 칸을 나눈다(판본 소유 행을 빼는 조건이 다르다).
_NODE_ID_COLUMNS = (("graph_nodes", "node_id"), ("graph_edges", "from_id"), ("graph_edges", "to_id"),
                    ("doc_nodes", "node_id"), ("ontology_nodes", "node_id"))
_SOURCE_ID_COLUMNS = (("doc_sources", "source_id"), ("doc_source_integrity", "source_id"))
# 6.1절 표의 메타데이터 범위. (표, 행 id 열, JSON 열, 칸 종류)
_METADATA_COLUMNS = (("doc_sources", "source_id", "metadata", "source"),
                     ("graph_nodes", "node_id", "properties", "node"),
                     ("doc_nodes", "node_id", "properties", "node"))
_OWNED_NODE = ("({c} IN (SELECT content_id FROM content_revisions) "
               "OR {c} IN (SELECT logical_id FROM logical_targets))")
# (space, node_id)가 키인 표. 판본 소유 행은 판본 노드와 같은 공간의 행 하나뿐이다. 다른 공간의 같은 id는 센다.
# 상관 부분 질의라 바깥 표의 열은 표 이름으로 한정한다(안쪽의 같은 이름 열로 풀리지 않게).
_OWNED_SPACED_NODE = ("(" + _OWNED_NODE + " AND {t}.space = "
                      "(SELECT g.space_id FROM graph_nodes g WHERE g.node_id = {c}))")
_SPACED_TABLES = ("doc_nodes", "ontology_nodes")
_OWNED_SOURCE = "{c} IN (SELECT source_id FROM content_sources)"
_DROPPED_RESPONSE_KEYS = ("epoch", "query_started_at", "next_cursor")


class AdminError(Exception):
    """명령의 거부. ``rc``는 CLI 종료 코드다. 거부는 쓰기 0이다."""

    def __init__(self, error: str, detail: str = "", rc: int = RC_REFUSED, **extra: Any) -> None:
        super().__init__(error)
        self.error = error
        self.detail = detail
        self.rc = rc
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"error": ErrorName(self.error), "detail": self.detail, **self.extra}


@contextlib.contextmanager
def readable_store() -> Iterator[None]:
    """SQLite의 오류를 거부로 바꾼다. 잠긴 파일, 깨진 파일과 옛 열 구성이 여기에 든다. 오류의 문장은 싣지 않는다."""
    try:
        yield
    except sqlite3.Error as exc:
        raise AdminError("store_unreadable", type(exc).__name__, RC_UNSUPPORTED) from exc


# ---------------------------------------------------------------------------
# 연결과 잠금
# ---------------------------------------------------------------------------


def single_db_path(settings: Any) -> Path:
    """설정이 가리키는 ``single.db``. 단일 SQLite 배치가 아니면 ``unsupported_backend``다."""
    if getattr(settings, "storage_mode", None) != "sqlite" or not getattr(settings, "single_sqlite_file", ""):
        raise AdminError("unsupported_backend", "version admin commands support the single SQLite file only",
                         RC_UNSUPPORTED)
    from opencrab.stores.factory import _single_mode_checks

    try:
        path = Path(_single_mode_checks(settings))
    except RuntimeError as exc:
        raise AdminError("unsupported_backend", str(exc), RC_UNSUPPORTED) from exc
    if not path.is_file() or path.is_symlink():
        raise AdminError("store_not_found", "single.db is not a regular file")
    return path


def _load_vec(conn: sqlite3.Connection) -> None:
    import sqlite_vec

    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def connect_read(path: Path, *, immutable: bool) -> sqlite3.Connection:
    """읽기 전용 연결. ``immutable``은 백업 세트의 파일처럼 아무도 쓰지 않는 파일에만 쓴다."""
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?{query}", uri=True, isolation_level=None)
    _load_vec(conn)
    return conn


def backup_file(file: str) -> Path:
    """불변 읽기로 열어도 되는 백업 세트의 ``single.db``."""
    path = Path(file)
    if not path.is_file():
        raise AdminError("store_not_found", "the file does not exist")
    # 불변 읽기는 곁 WAL을 보지 않는다. 확정 프레임이 남은 파일은 본 파일만 보고 다른 digest를 낸다.
    wal = Path(f"{path}-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise AdminError("file_has_wal", "the file has a non-empty -wal; verify a backup set file instead")
    return path


def _connect_write(path: Path) -> sqlite3.Connection:
    """있는 파일만 연다(``mode=rw``는 파일을 만들지 않는다)."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=rw", uri=True, isolation_level=None,
                           timeout=_WRITE_LOCK_TIMEOUT)
    conn.execute("PRAGMA foreign_keys=ON")
    _load_vec(conn)
    return conn


@contextlib.contextmanager
def bound_store(settings: Any) -> Iterator[tuple[Path, tuple[int, int]]]:
    """기존 결속 검사(``factory.hold_single_file``)를 통과한 파일과 그 (장치, inode). 블록 동안 공유 객체를 연다."""
    from opencrab.stores.factory import hold_single_file

    path = single_db_path(settings)
    with contextlib.ExitStack() as stack:
        try:
            with readable_store():  # 결속이 어긋난 것과 읽지 못한 것을 나눈다(#996).
                stack.enter_context(hold_single_file(settings))
        except (ValueError, RuntimeError, OSError) as exc:
            raise AdminError("store_binding_refused", str(exc)) from exc
        st = os.lstat(path)
        yield path, (st.st_dev, st.st_ino)


def _bound_identity(settings: Any) -> tuple[Path, tuple[int, int]]:
    with bound_store(settings) as got:
        return got


def _require_same_file(path: Path, ident: tuple[int, int]) -> None:
    """잠금을 잡은 뒤 결속 검사 때와 같은 단일 링크 일반 파일인지 다시 본다."""
    import stat

    try:
        st = os.lstat(path)
    except OSError as exc:
        raise AdminError("store_changed", "single.db changed after the binding check") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (st.st_dev, st.st_ino) != ident:
        raise AdminError("store_changed", "single.db changed after the binding check")


@contextlib.contextmanager
def maintenance_locks(path: Path, purpose: str) -> Iterator[None]:
    """독점 수명 잠금(대기 0)과 ``write.lock``. 못 잡으면 다른 프로세스가 파일을 연 것이다(6.0절)."""
    from opencrab.locking import acquire_file_lock, release_file_lock, write_lock

    root = str(path.parent)
    with contextlib.ExitStack() as stack:
        try:
            lifetime = acquire_file_lock(path.name + ".lifetime.lock", root, timeout=0)
        except (TimeoutError, OSError, RuntimeError) as exc:
            raise AdminError("store_in_use", "another process has the store open; stop the services first") from exc
        stack.callback(release_file_lock, lifetime)
        try:
            stack.enter_context(write_lock(root, timeout=_WRITE_LOCK_TIMEOUT, purpose=purpose))
        except (TimeoutError, OSError, RuntimeError) as exc:
            raise AdminError("store_in_use", "another process holds write.lock") from exc
        yield


@contextlib.contextmanager
def _maintenance(settings: Any, purpose: str,
                 refusal: Callable[[sqlite3.Connection], Any]) -> Iterator[sqlite3.Connection]:
    """결속 검사, 독점 잠금, 같은 파일 재확인, 거부 검사, 쓰기 연결의 순서다(6.2절 4번).

    거부 검사는 먼저 읽기 전용 연결에서 한다. 쓰기 연결은 닫힐 때 남은 WAL을 본 파일에 반영하므로, 거부되는
    실행은 쓰기 연결을 열지 않아 파일 바이트를 바꾸지 않는다. 독점 잠금을 쥐고 있어 검사 뒤 상태가 바뀌지
    않는다. 쓰기 트랜잭션 안에서 같은 검사를 한 번 더 한다.
    """
    path, ident = _bound_identity(settings)
    with maintenance_locks(path, purpose):
        _require_same_file(path, ident)
        ro = connect_read(path, immutable=False)
        try:
            ro.execute("BEGIN")
            refusal(ro)
        finally:
            if ro.in_transaction:
                ro.execute("ROLLBACK")
            ro.close()
        conn = _connect_write(path)
        try:
            yield conn
        finally:
            conn.close()


def _require_layout(conn: sqlite3.Connection) -> None:
    names = {str(r[0]) for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    missing = [t for t in _BASE_TABLES if t not in names]
    if missing:
        raise AdminError("unsupported_layout", "the file is not a supported single SQLite layout", RC_UNSUPPORTED)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}


def vec_tables(conn: sqlite3.Connection) -> list[str]:
    """``vec0`` 벡터 표 이름. 단일 파일에는 보통 하나다."""
    from opencrab.stores.sqlite_vec_store import _is_vec0

    return sorted(str(name) for name, sql in conn.execute(
        "SELECT name, sql FROM main.sqlite_master WHERE type='table'") if _is_vec0(sql))


def _primary_vec_table(conn: sqlite3.Connection, preferred: str | None) -> str | None:
    found = vec_tables(conn)
    if preferred is not None and preferred in found:
        return preferred
    return found[0] if len(found) == 1 else None


def _vec_metadata_column(conn: sqlite3.Connection, table: str) -> str | None:
    """벡터 메타데이터 보조 열. 벡터 저장소의 ``_ann_layout``과 같은 규칙으로 찾는다(6.1절)."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    layout = SqliteVecStore._ann_layout(types.SimpleNamespace(_table=table), conn)  # type: ignore[arg-type]
    return None if layout is None else layout[1]


# ---------------------------------------------------------------------------
# 예약 접두사(6.1절)
# ---------------------------------------------------------------------------


def _json_text(col: str, key: str) -> str:
    return f"(CASE WHEN json_valid({col}) THEN json_extract({col}, '$.{key}') END)"


def _qualified(table: str, col: str) -> str:
    """실제 표면 ``표.열``, 부분 질의(별칭 없는 FROM 절)면 열 이름만."""
    return f"{table}.{col}" if table.isidentifier() else col


def reserved_counts(conn: sqlite3.Connection, *, owned: bool) -> dict[str, Any]:
    """예약 접두사 두 범위를 센다. ``owned``면 판본 표가 소유한 행을 뺀 일반 행만 센다."""
    tables = _tables(conn)
    row_ids: dict[str, int] = {}
    row_packs: Counter[str] = Counter()

    def count(table: str, col: str, owner: str, pack_expr: str) -> None:
        where = vschema.reserved_sql(col)
        if owned:
            where += " AND NOT " + owner.format(c=_qualified(table, col), t=table)
        total = 0
        for pack, n in conn.execute(f"SELECT {pack_expr}, count(*) FROM {table} WHERE {where} GROUP BY 1"):  # noqa: S608
            row_packs["unknown" if pack is None else str(pack)] += int(n)
            total += int(n)
        row_ids[f"{table}.{col}"] = total

    vecs = vec_tables(conn)
    unchecked: list[str] = []
    for table, col in _NODE_ID_COLUMNS:
        if table in tables:
            pack = "NULL" if table == "ontology_nodes" else _json_text("properties", "pack_id")
            count(table, col, _OWNED_SPACED_NODE if table in _SPACED_TABLES else _OWNED_NODE, pack)
    for table, col in _SOURCE_ID_COLUMNS:
        if table in tables:
            pack = _json_text("metadata", "pack_id") if table == "doc_sources" else "NULL"
            count(table, col, _OWNED_SOURCE, pack)
    for vt in vecs:
        if f"{vt}_rowids" in tables:
            mcol = _vec_metadata_column(conn, vt)
            if mcol is None:
                count(f"{vt}_rowids", "id", _OWNED_SOURCE, "NULL")
            else:
                aux = f"(SELECT r.id AS id, a.{mcol} AS m FROM {vt}_rowids r LEFT JOIN {vt}_auxiliary a ON a.rowid = r.rowid)"
                count(aux, "id", _OWNED_SOURCE, _json_text("m", "pack_id"))
                row_ids[f"{vt}_rowids.id"] = row_ids.pop(f"{aux}.id")
    metadata: Counter[str] = Counter()

    def meta(table: str, id_col: str, js: str, owner: str) -> None:
        node = _json_text(js, "node_id")
        where = f"{vschema.reserved_sql(node)}"
        if owned:
            where += " AND NOT " + owner.format(c=_qualified(table, id_col), t=table)
        for pack, n in conn.execute(
            f"SELECT {_json_text(js, 'pack_id')}, count(*) FROM {table} WHERE {where} GROUP BY 1"  # noqa: S608
        ):
            metadata[str(pack)] += int(n)

    for table, id_col, js, kind in _METADATA_COLUMNS:
        if table in tables:
            owner = _OWNED_SOURCE if kind == "source" else (
                _OWNED_SPACED_NODE if table in _SPACED_TABLES else _OWNED_NODE)
            meta(table, id_col, js, owner)
    for vt in vecs:
        col = _vec_metadata_column(conn, vt)
        if col is not None:
            aux = f"(SELECT r.id AS id, a.{col} AS m FROM {vt}_rowids r LEFT JOIN {vt}_auxiliary a ON a.rowid = r.rowid)"
            meta(aux, "id", "m", _OWNED_SOURCE)
        else:
            # 메타데이터 보조 열을 찾지 못한 배치는 그 범위를 세지 못한다. 0으로 보이지 않게 이름을 낸다.
            unchecked.append(vt)
    return {"row_ids": row_ids, "row_ids_total": sum(row_ids.values()),
            "row_ids_by_pack": dict(sorted(row_packs.items())), "metadata_by_pack": dict(sorted(metadata.items())),
            "metadata_total": sum(metadata.values()), "metadata_unchecked": unchecked}


# ---------------------------------------------------------------------------
# 설치(6.2절)
# ---------------------------------------------------------------------------


def _object_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    expected = vschema.expected_objects()
    present = {str(r[0]).lower() for r in conn.execute("SELECT name FROM main.sqlite_master")} & set(expected)
    return len(expected), len(present)


def _pg(settings: Any) -> Any | None:
    """PostgreSQL 배치면 ``admin_pg`` 모듈을 돌려준다(#881)."""
    if getattr(settings, "storage_mode", None) != "pg":
        return None
    from opencrab.versions import admin_pg

    return admin_pg


def install_plan(settings: Any) -> dict[str, Any]:
    """설치 계획. 읽기 전용이다. 서비스가 도는 동안에도 볼 수 있다(6.2절 2번)."""
    if (pg := _pg(settings)) is not None:
        with pg.opened(settings) as t:
            return pg.install_plan(t)
    with bound_store(settings) as (path, _ident):
        conn = connect_read(path, immutable=False)
        try:
            conn.execute("BEGIN")
            _require_layout(conn)
            state = vschema.schema_state(conn)
            counts = reserved_counts(conn, owned=state == vschema.VersionSchemaState.INSTALLED)
            expected, present = _object_counts(conn)
            layout = _packs_layout(conn)
            columns = _columns_to_add(layout)
            loader = vschema.loader_table_state(conn)
            unsupported = layout is None
            conn.execute("COMMIT")
        finally:
            conn.close()
    blocked = []
    if unsupported:
        blocked.append("unsupported_layout")
    if state == vschema.VersionSchemaState.PARTIAL or loader == vschema.LoaderTableState.MISMATCH:
        blocked.append("unexpected_object")
    if counts["row_ids_total"]:
        blocked.append("reserved_ids_present")
    return {"mode": "plan", "layout": "single_sqlite", "schema_state": state, "objects_expected": expected,
            "objects_present": present,
            "objects_to_create": expected if state == vschema.VersionSchemaState.ABSENT else 0,
            "columns_to_add": [] if state == vschema.VersionSchemaState.PARTIAL else columns,
            "tables_to_add": _tables_to_add(state, loader),
            "reserved": counts, "blocked": blocked}


def _tables_to_add(state: str, loader: str) -> list[str]:
    """내부 설치 함수가 더할 선택 표(#848). 판본 표가 이미 있어도 더하므로 계획에 따로 보인다.

    적재 기록 표는 판본 스키마 판정(``schema_state``)의 기대 목록 밖이다. 그래서 이 표가 없는 설치 파일도
    설치됨이고, 판본 쓰기 가운데 적재기만 ``versions install --apply`` 전까지 쓰기 불가다.
    """
    if state == vschema.VersionSchemaState.PARTIAL or loader != vschema.LoaderTableState.ABSENT:
        return []
    return [vschema.LOADER_TABLE]


def _packs_layout(conn: sqlite3.Connection) -> str | None:
    """``packs``의 쓰기 배치 판정(#866). 쓰기 배치 대조(``require_write_layout``)와 같은 함수를 쓴다.

    설치는 열이 없는 배치에만 ``member_gen``을 더한다. 받지 않는 배치(None)는 설치 뒤에도 쓰기가 거부되므로
    설치도 거부한다. 정의가 다른 member_gen(이름 표기와 무관), 생성 열, 그 밖의 추가 열이 여기에 든다.
    대소문자만 다른 MEMBER_GEN INTEGER NOT NULL DEFAULT 0은 받는다.
    """
    from opencrab.stores._single_file import packs_layout

    row = conn.execute(
        "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = 'packs' COLLATE NOCASE").fetchone()
    return packs_layout(None if row is None else row[0])


def _columns_to_add(layout: str | None) -> list[str]:
    """내부 설치 함수가 기존 표에 더할 열. 판본 표가 이미 있어도 더하므로 계획에 따로 보인다."""
    from opencrab.stores._single_file import PACKS_WITHOUT_MEMBER_GEN

    return ["packs.member_gen"] if layout == PACKS_WITHOUT_MEMBER_GEN else []


def _install_refusal(conn: sqlite3.Connection) -> tuple[bool, dict[str, Any]]:
    """설치 거부 검사. (이미 설치됨, 예약 접두사 계수)를 돌려준다."""
    _require_layout(conn)
    if _packs_layout(conn) is None:
        raise AdminError("unsupported_layout", "packs differs from the supported write layout", RC_UNSUPPORTED)
    state = vschema.schema_state(conn)
    if state == vschema.VersionSchemaState.PARTIAL:
        raise AdminError("unexpected_object", "version objects exist but differ from the expected list")
    if vschema.loader_table_state(conn) == vschema.LoaderTableState.MISMATCH:
        raise AdminError("unexpected_object", "the loader build table differs from the expected definition")
    installed = state == vschema.VersionSchemaState.INSTALLED
    counts = reserved_counts(conn, owned=installed)
    if counts["row_ids_total"]:
        raise AdminError("reserved_ids_present", "rows with reserved id prefixes exist", reserved=counts)
    return installed, counts


def install_apply(settings: Any) -> dict[str, Any]:
    """설치(6.2절 4번). 예약 행 id가 0일 때만 같은 트랜잭션에서 판본 객체와 ``record_clock``을 만든다."""
    if (pg := _pg(settings)) is not None:
        with pg.opened(settings) as t:
            return pg.install_apply(t)
    with _maintenance(settings, "versions install", _install_refusal) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            installed, counts = _install_refusal(conn)
            columns = _columns_to_add(_packs_layout(conn))
            tables = _tables_to_add(vschema.schema_state(conn), vschema.loader_table_state(conn))
            # 설치된 파일에서도 부른다. 판본 표보다 늦게 생긴 배치 항목(``packs.member_gen``, #843)과
            # 적재 기록 표(#848)를 같은 명령의 재실행이 채운다.
            vschema.install(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        final = vschema.schema_state(conn)
        if final != vschema.VersionSchemaState.INSTALLED:
            raise AdminError("install_unverified", "the version schema is not complete after commit", RC_UNSUPPORTED)
        last_seq = int(conn.execute("SELECT last_seq FROM record_clock WHERE id = 1").fetchone()[0])
    if not installed:
        result = "installed"
    elif columns or tables:
        result = "completed"  # 판본 표는 있었고 빠진 열이나 표를 더했다. 쓰기가 있었으므로 already_installed가 아니다.
    else:
        result = "already_installed"
    return {"mode": "apply", "result": result, "schema_state": final, "columns_added": columns,
            "tables_added": tables, "reserved": counts, "last_seq": last_seq}


# ---------------------------------------------------------------------------
# epoch(8.1절, 8.3절)
# ---------------------------------------------------------------------------


def rotate_epoch(conn: sqlite3.Connection) -> str:
    """호출자의 쓰기 트랜잭션 안에서 ``epoch``를 새 난수로 바꾼다. 새 값을 돌려준다."""
    new = secrets.token_hex(16)
    cur = conn.execute("UPDATE record_clock SET epoch = ? WHERE id = 1", (new,))
    if cur.rowcount != 1:
        raise AdminError("epoch_not_rotated", "the record clock row was not updated", RC_UNSUPPORTED)
    return new


def _has_clock(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='record_clock'").fetchone() is not None


def uninstall_plan(settings: Any) -> dict[str, Any]:
    """해제 계획(#811 6.4절). PostgreSQL만 받는다. 단일 SQLite는 설치 전 백업 세트를 복원한다."""
    if (pg := _pg(settings)) is None:
        raise AdminError("unsupported_backend", "uninstall supports PostgreSQL; restore the pre-install backup "
                         "set for the single SQLite file", RC_UNSUPPORTED)
    with pg.opened(settings) as t:
        return pg.uninstall_plan(t)


def uninstall_apply(settings: Any) -> dict[str, Any]:
    if (pg := _pg(settings)) is None:
        raise AdminError("unsupported_backend", "uninstall supports PostgreSQL; restore the pre-install backup "
                         "set for the single SQLite file", RC_UNSUPPORTED)
    with pg.opened(settings) as t:
        return pg.uninstall_apply(t)


def rotate_plan(settings: Any) -> dict[str, Any]:
    if (pg := _pg(settings)) is not None:
        with pg.opened(settings) as t:
            return pg.rotate_plan(t)
    with bound_store(settings) as (path, _ident):
        conn = connect_read(path, immutable=False)
        try:
            conn.execute("BEGIN")
            state = vschema.schema_state(conn)
            conn.execute("COMMIT")
        finally:
            conn.close()
    return {"mode": "plan", "schema_state": state, "would_rotate": state == vschema.VersionSchemaState.INSTALLED}


def _rotate_refusal(conn: sqlite3.Connection) -> None:
    state = vschema.schema_state(conn)
    if state == vschema.VersionSchemaState.ABSENT:
        raise AdminError("not_installed", "the store has no version tables")
    if state == vschema.VersionSchemaState.PARTIAL:
        raise AdminError("unexpected_object", "version objects exist but differ from the expected list")


def rotate_apply(settings: Any) -> dict[str, Any]:
    """설치된 파일의 ``epoch``를 바꾼다. 쓰기 가능한 사본을 서비스에 붙이기 전에 쓴다(8.2절 끝 문단)."""
    if (pg := _pg(settings)) is not None:
        with pg.opened(settings) as t:
            return pg.rotate_apply(t)
    with _maintenance(settings, "versions rotate-epoch", _rotate_refusal) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _rotate_refusal(conn)
            new = rotate_epoch(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        got = conn.execute("SELECT epoch FROM record_clock WHERE id = 1").fetchone()[0]
    if got != new:
        raise AdminError("epoch_not_rotated", "the stored epoch differs from the new value", RC_UNSUPPORTED)
    return {"mode": "apply", "result": "rotated"}


def rotate_staged_copy(path: Path) -> bool:
    """복원 S2b(8.1절). 게시 전 임시 사본의 ``epoch``를 바꾸고 WAL을 본 파일에 반영한 뒤 fsync한다.

    사본에 ``record_clock``이 없으면 할 일이 없으므로 거짓을 돌려준다. 확인이 하나라도 어긋나면
    ``AdminError``를 올린다. 호출자는 사본을 게시하지 않는다.
    """
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        if not _has_clock(conn):
            return False
        conn.execute("BEGIN IMMEDIATE")
        try:
            new = rotate_epoch(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        busy, log, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy != 0 or log != done:
            raise AdminError("staged_checkpoint_incomplete", "WAL frames remain in the staged copy", RC_UNSUPPORTED)
    finally:
        conn.close()
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    left = [s for s in ("-wal", "-shm", "-journal") if os.path.lexists(f"{path}{s}")]
    if left:
        raise AdminError("staged_sidecar_left", "a sidecar file of the staged copy remains", RC_UNSUPPORTED)
    check = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        got = check.execute("SELECT epoch FROM record_clock WHERE id = 1").fetchone()
    finally:
        check.close()
    if got is None or got[0] != new:
        raise AdminError("epoch_not_rotated", "the staged copy does not hold the new epoch", RC_UNSUPPORTED)
    return True


# ---------------------------------------------------------------------------
# verify(8.4절)
# ---------------------------------------------------------------------------


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _plain(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return ["blob", bytes(value).hex()]
    if isinstance(value, datetime) and value.tzinfo is not None:
        value = value.astimezone(UTC)
    if hasattr(value, "isoformat"):
        return ["time", value.isoformat()]
    return value


class Db:
    """검증 질의의 실행기(단일 SQLite). 질의는 이름 있는 자리표시자(``:name``)다.

    PostgreSQL은 ``admin_pg.PgDb``가 같은 모양을 낸다. digest, tzdata 보고, 결과 대조가 이 모양만 쓴다.
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def cursor(self, sql: str, params: dict[str, Any] | None = None) -> tuple[list[str], Any]:
        cur = self.conn.execute(sql, params or {})
        return [d[0] for d in cur.description or ()], cur

    def rows(self, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        return [tuple(r) for r in self.cursor(sql, params)[1].fetchall()]

    def packs_columns(self) -> set[str]:
        return vschema.packs_columns(self.conn)

    def digest_columns(self, tables: list[str]) -> dict[str, str]:
        # SQLite의 JSON은 이미 텍스트다. 별도 변환이 필요 없다.
        return {}

    def vector_sql(self, table: str) -> str:
        return f"SELECT node_id, pack_id, embedding, document, metadata FROM {table} WHERE node_id = :sid"  # noqa: S608

    def json(self, value: Any) -> Any:
        return json.loads(value or "{}") if isinstance(value, str) or value is None else value


def _rows_digest(cursor: tuple[list[str], Any]) -> dict[str, Any]:
    cols, rows = cursor
    h = hashlib.sha256(_canonical(cols))
    n = 0
    for row in rows:
        h.update(b"\n" + _canonical([_plain(v) for v in row]))
        n += 1
    return {"rows": n, "sha256": h.hexdigest()}


def _scope(pack: str | None) -> tuple[str, str, str, str, dict[str, Any]]:
    """(판본 팩 조건, 논리 대상 조건, 개정본 id 질의, 개정본 원문 id 질의, 인자)."""
    pv = "v.pack_id = :pack" if pack is not None else "1 = 1"
    pt = "t.pack_id = :pack" if pack is not None else "1 = 1"
    rev = f"SELECT r.content_id FROM content_revisions r JOIN versions v ON v.version_id = r.version_id WHERE {pv}"
    src = f"SELECT cs.source_id FROM content_sources cs WHERE cs.content_id IN ({rev})"
    return pv, pt, rev, src, ({"pack": pack} if pack is not None else {})


def digest(conn: Any, vector_table: str | None, pack: str | None = None, *, db: Db | None = None) -> dict[str, Any]:
    """판본 표, 판본 구성 행, 등록부 범위 열의 표별 digest(8.4절). ``epoch``는 넣지 않는다."""
    db = db or Db(conn)
    pv, pt, rev, src, params = _scope(pack)
    tgt = f"SELECT t.logical_id FROM logical_targets t WHERE {pt}"
    vids = f"SELECT v.version_id FROM versions v WHERE {pv}"
    # 팩을 주지 않으면 판본 표는 거르지 않고 전부 넣는다. 어느 팩에도 이어지지 않는 행도 digest에 든다.
    whole = pack is None
    if whole:
        rev = "SELECT content_id FROM content_revisions"
        src = "SELECT cs.source_id FROM content_sources cs"

    def scoped(cond: str) -> str:
        return "" if whole else f"WHERE {cond}"

    queries = {
        "record_tx": "SELECT * FROM record_tx ORDER BY seq",
        "record_clock": "SELECT last_seq, last_recorded_us FROM record_clock ORDER BY id",
        "logical_targets": f"SELECT * FROM logical_targets t {scoped(pt)} ORDER BY logical_id",
        "result_units": f"SELECT * FROM result_units {scoped(f'logical_id IN ({tgt})')} ORDER BY logical_id, jurisdiction",
        "versions": f"SELECT * FROM versions v {scoped(pv)} ORDER BY version_id",
        "content_revisions": f"SELECT * FROM content_revisions {scoped(f'content_id IN ({rev})')} ORDER BY content_id",
        "content_sources": f"SELECT * FROM content_sources {scoped(f'content_id IN ({rev})')} "
                           "ORDER BY content_id, ordinal",
        "version_states": f"SELECT * FROM version_states {scoped(f'version_id IN ({vids})')} "
                          "ORDER BY version_id, recorded_from_seq",
        "state_evidence": f"SELECT * FROM state_evidence {scoped(f'version_id IN ({vids})')} "
                          "ORDER BY version_id, recorded_from_seq, purpose, ordinal",
        "graph_nodes": f"SELECT * FROM graph_nodes WHERE node_id IN ({tgt}) OR node_id IN ({rev}) ORDER BY node_id",
        "graph_edges": f"SELECT * FROM graph_edges WHERE from_id IN ({rev}) ORDER BY from_id, relation, to_id",
        "doc_sources": f"SELECT * FROM doc_sources WHERE source_id IN ({src}) ORDER BY source_id",
        "doc_source_integrity": f"SELECT * FROM doc_source_integrity WHERE source_id IN ({src}) ORDER BY source_id",
        "doc_nodes": f"SELECT * FROM doc_nodes WHERE node_id IN ({rev}) ORDER BY node_id, space",
    }
    columns = db.digest_columns(list(queries))
    tables = {}
    for name, sql in queries.items():
        if name in columns:
            sql = sql.replace("SELECT *", f"SELECT {columns[name]}", 1)
        tables[name] = _rows_digest(db.cursor(sql, params))
    if vector_table is not None:
        h = hashlib.sha256(b"node_id,pack_id,embedding,document,metadata")
        n = 0
        for (sid,) in db.rows(f"{src} ORDER BY cs.source_id", params):
            got = db.rows(db.vector_sql(vector_table), {"sid": sid})
            row = got[0] if got else None
            h.update(b"\n" + _canonical([sid, None if row is None else [_plain(v) for v in row]]))
            n += 1
        tables["vectors"] = {"rows": n, "sha256": h.hexdigest()}
    cols = db.packs_columns()
    pick = ["pack_id", "owner_id", "visibility", "status"] + [c for c in ("incarnation", "member_gen") if c in cols]
    where = "WHERE pack_id = :pack" if pack is not None else ""
    # 결과 열 이름은 선언 표기를 따르므로 소문자 별칭을 붙인다. digest는 열 이름도 담는다(#866).
    tables["packs"] = _rows_digest(db.cursor(
        f"SELECT {', '.join(f'{c} AS {c}' for c in pick)} FROM packs {where} ORDER BY pack_id", params))  # noqa: S608
    total = hashlib.sha256(_canonical({k: v["sha256"] for k, v in tables.items()})).hexdigest()
    return {"tables": tables, "sha256": total}


_STATE_COLS = ("version_id", "recorded_from_seq", "attrs", "valid_from_kind", "valid_from_us", "valid_from_hi_us",
               "valid_from_original", "valid_to_kind", "valid_to_us", "valid_to_hi_us", "valid_to_original",
               "event_kind", "event_us", "event_end_us", "event_original", "core_from_us", "core_to_us")


def _zone_args(source: Any) -> tuple[str | None, str | None]:
    """저장한 ``time_zone_source`` 하나에서 (출처 시간대, 결과 단위 시간대)를 꺼낸다."""
    unit = src = None
    if not isinstance(source, dict):
        return None, None
    parts = [source.get("lo"), source.get("hi")] if "lo" in source or "hi" in source else [source]
    for z in parts:
        if isinstance(z, dict) and z.get("kind") == "result_unit":
            unit = z.get("name")
        elif isinstance(z, dict) and z.get("kind") == "source_declaration":
            src = z.get("name")
    return src, unit


def _recompute(rec: dict[str, Any], attrs: dict[str, Any]) -> str | None:
    """지금 tzdata로 다시 계산한 값이 저장값과 다르면 사유를 낸다(8.4절, #807 모델 4.1절)."""
    from opencrab.versions import timevalue as tv
    from opencrab.versions.errors import VersionWriteError

    zones = attrs.get("time_zone_source") or {}
    try:
        if rec["event_kind"] == "value":
            src, unit = _zone_args(zones.get("event_at"))
            inst = tv.resolve(tv.parse(rec["event_original"]), source_zone=src, unit_zone=unit, need_end=True)
            return "changed" if (inst.us, inst.end_us) != (rec["event_us"], rec["event_end_us"]) else None
        if rec["valid_from_kind"] is None:
            return None
        bounds = {}
        changed = False
        for side, prefix in (("start", "valid_from"), ("end", "valid_to")):
            kind = rec[f"{prefix}_kind"]
            raw: dict[str, Any] = {"kind": kind}
            if kind == "value":
                raw["value"] = rec[f"{prefix}_original"]
                if side == "end" and attrs.get("valid_to_inclusive"):
                    raw["inclusive"] = True
            elif kind == "uncertain":
                raw.update(json.loads(rec[f"{prefix}_original"]))
            src, unit = _zone_args(zones.get(prefix))
            b = tv.boundary(raw, side=side, source_zone=src, unit_zone=unit)
            bounds[side] = b
            changed |= (b.us, b.hi_us) != (rec[f"{prefix}_us"], rec[f"{prefix}_hi_us"])
        changed |= tv.core(bounds["start"], bounds["end"]) != (rec["core_from_us"], rec["core_to_us"])
        return "changed" if changed else None
    except VersionWriteError as exc:
        return exc.error


def tzdata_report(conn: Any, pack: str | None = None, *, db: Db | None = None) -> dict[str, Any]:
    """저장 판이 지금 판과 다르고 다시 계산한 값이 달라지는 상태 목록(8.4절). 고치는 것은 시간 정정이다."""
    from opencrab.versions import timevalue as tv

    db = db or Db(conn)
    current = tv.tzdata_version()
    pv, _pt, _rev, _src, params = _scope(pack)
    stale: list[dict[str, Any]] = []
    checked = 0
    cols = ", ".join(f"s.{c}" for c in _STATE_COLS)
    for row in db.rows(f"SELECT {cols} FROM version_states s JOIN versions v ON v.version_id = s.version_id "  # noqa: S608
                       f"WHERE {pv} ORDER BY s.version_id, s.recorded_from_seq", params):
        rec = dict(zip(_STATE_COLS, row, strict=True))
        attrs = db.json(rec["attrs"])
        if attrs.get("tzdata_version") == current:
            continue
        checked += 1
        reason = _recompute(rec, attrs)
        if reason is not None:
            stale.append({"version_id": rec["version_id"], "recorded_from_seq": rec["recorded_from_seq"],
                          "stored_tzdata": attrs.get("tzdata_version"), "reason": reason})
    return {"current": current, "checked": checked, "stale_count": len(stale), "stale": stale}


class _GraphShim:
    """판본 읽기 reader가 그래프 저장소에서 쓰는 방언 도구만 갖춘 대역이다."""

    def __init__(self) -> None:
        from opencrab.stores._sql_dialect import SQLITE

        self._dialect = SQLITE

    def _scoped_node_where(self, col: str, bind_name: str, *, safe: bool = False) -> Any:
        from opencrab.stores._sql_graph_base import _SqlGraphStoreBase

        return _SqlGraphStoreBase._scoped_node_where(self, col, bind_name, safe=safe)  # type: ignore[arg-type]


_CALENDAR = (-62135596800000000, 253402300799999999)  # 0001-01-01 ~ 9999-12-31
# 유효 경계가 없는 대상(예: never_effective)도 결과를 내도록 넓은 고정 구간 하나를 더 묻는다.
_DEFAULT_WINDOW = {"*": {"from": "1000-01-01T00:00:00.000000Z", "to": "9000-01-01T00:00:00.000000Z"}}
# 대상의 개정본에서 나가는 엣지가 닿는 논리 대상. 도착이 논리 대상이면 그 id, 개정본(고정 엣지)이면 그
# 개정본의 논리 대상이다. 도착 쪽의 기록과 유효 경계에서도 엣지 행의 상태가 바뀐다.
_EDGE_ARRIVALS = (
    "SELECT DISTINCT COALESCE(t.logical_id, v2.logical_id) FROM graph_edges e "
    "JOIN content_revisions r ON r.content_id = e.from_id JOIN versions v ON v.version_id = r.version_id "
    "LEFT JOIN logical_targets t ON t.logical_id = e.to_id "
    "LEFT JOIN content_revisions r2 ON r2.content_id = e.to_id LEFT JOIN versions v2 ON v2.version_id = r2.version_id "
    "WHERE v.logical_id = :lid AND COALESCE(t.logical_id, v2.logical_id) IS NOT NULL")


def _valid_points(values: set[int]) -> list[int]:
    """유한 유효 경계의 직전, 경계, 직후(#811 8.4절). 조회할 수 없는 값(무한 경계, 달력 끝)은 뺀다.

    ``valid_at``은 그 순간부터 1마이크로초 구간이므로 달력의 마지막 순간은 물을 수 없다.
    """
    out = {p for v in values for p in (v - 1, v, v + 1)}
    return sorted(p for p in out if _CALENDAR[0] <= p < _CALENDAR[1])


def _target_bounds(db: Db, lid: str) -> tuple[set[int], set[int]]:
    """대상 하나가 닿은 기록 순번과 유효 경계."""
    seqs: set[int] = set()
    valid: set[int] = set()
    for row in db.rows(
        "SELECT s.recorded_from_seq, s.recorded_to_seq, v.first_recorded_seq, s.valid_from_us, s.valid_from_hi_us, "
        "s.valid_to_us, s.valid_to_hi_us, s.core_from_us, s.core_to_us, s.event_us, s.event_end_us "
        "FROM version_states s JOIN versions v ON v.version_id = s.version_id WHERE v.logical_id = :lid", {"lid": lid}
    ):
        seqs.update(int(x) for x in row[:3] if x is not None)
        valid.update(int(x) for x in row[3:] if x is not None)
    return seqs, valid


def _locators(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        if "source_digest" in value and "source_id" in value:
            yield value
        for v in value.values():
            yield from _locators(v)
    elif isinstance(value, list):
        for v in value:
            yield from _locators(v)


def _doc_reader(conn: sqlite3.Connection) -> Any:
    """``get_source_scoped_exact``를 같은 읽기 연결에서 부르는 읽기 전용 대역. doc 저장소 기반 클래스를 그대로 쓴다."""
    from opencrab.stores._sql_dialect import SQLITE
    from opencrab.stores._sql_doc_base import _SqlDocStoreBase

    class _ReadOnlyDocs(_SqlDocStoreBase):
        _dialect = SQLITE

        def _table(self, name: str) -> str:
            return name

        def _rows(self, sql: str, params: dict[str, Any]) -> sqlite3.Cursor:
            cur = conn.cursor()
            cur.row_factory = sqlite3.Row
            return cur.execute(sql, params)

        def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            return self._rows(sql, params).fetchall()

        def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None:
            return self._rows(sql, params).fetchone()

        def _exec_write(self, sql: str, params: dict[str, Any]) -> int:
            raise RuntimeError("read-only source reader")

        def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
            raise RuntimeError("read-only source reader")

        def _row_get(self, row: Any, name: str) -> Any:
            return row[name]

        def _require_available(self) -> None:
            return None

    return _ReadOnlyDocs()


def _range_result(docs: Any, scope: list[str], loc: dict[str, Any], offset: Any, length: Any) -> dict[str, Any]:
    """기록된 범위 하나를 그대로 읽은 결과. 본문 대신 바이트 digest를 낸다.

    ``ontology_get_source_range``와 같은 함수로 판정하지만, 그 도구와 달리 글자 중간의 끝을 옮기지 않는다(#1274).
    """
    from opencrab.stores._source_integrity import source_range_from_record

    locator = {k: loc.get(k) for k in ("version", "source_id", "pack_id", "source_digest")}
    if not all(isinstance(v, str) for v in locator.values()):
        return {"error": ErrorName("invalid_source_locator")}
    record = docs.get_source_scoped_exact(locator["source_id"], scope) if scope else None
    if offset is None or length is None:
        # 원문 전체. 끝은 원문 길이에서 잘리므로 시작 0과 아주 큰 길이 하나로 읽는다(첫 글자가 여러 바이트여도 된다).
        offset, length = 0, sys.maxsize
    got = source_range_from_record(record, locator, scope, int(offset), int(length))
    if "error" in got:
        # digest에는 오류 이름만 넣는다. 안내 글(#1148)을 넣으면 같은 자료의 digest가 판마다 달라진다.
        return {"error": got["error"]}
    text = got.pop("text")
    got["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return got


def result_digest(conn: sqlite3.Connection, user_id: str, pack: str | None = None) -> dict[str, Any]:
    """단일 SQLite의 결과 대조 digest. 본체는 ``results_digest``다."""
    from opencrab.versions import read_tx

    return results_digest(Db(conn), read_tx.SqliteReader(_GraphShim(), conn), _doc_reader(conn), user_id, pack)


def results_digest(db: Db, reader: Any, docs: Any, user_id: str, pack: str | None = None) -> dict[str, Any]:
    """같은 호출자로 시점 조회 결과 행 전체를 대조할 digest(8.4절 결과 대조, I-T14).

    논리 대상마다 그 대상과 그 개정본 엣지가 도착하는 대상의 기록 순번(앞, 그 순번, 순번 0)과 유한 유효
    경계(직전, 경계, 직후), 기본 구간 하나로 ``as_of``(``expand='content_edges'``)를 한 행씩 끝까지 읽는다.
    모든 행 경계에서 커서로 재개한다. 응답에서 ``epoch``, 질의 시작 시각, 커서 문자열을 빼고, 실제로 낸
    행의 정렬 키를 더해 페이지 순서대로 digest한다. locator마다 기록된 범위를
    읽은 결과를 넣는다(``_range_result``). 기록 좌표는 그 파일의 ``epoch``로 묻고 digest에는 넣지 않는다.
    """
    from opencrab.auth import Principal
    from opencrab.versions import read, read_args
    from opencrab.versions.coords import ReadError, iso

    principal = Principal(user_id=user_id, is_local=False, disabled=False)
    reader.available()
    reader.key_sink = []
    scope = sorted(read._pack_rows(reader, principal))
    epoch = str(db.rows("SELECT epoch FROM record_clock WHERE id = 1")[0][0])
    _pv, pt, _rev, _src, params = _scope(pack)
    h = hashlib.sha256()
    queries = pages = rows = locators = 0
    kinds: Counter[str] = Counter()
    zones: set[str] = set()
    loc_errors: Counter[str] = Counter()
    targets = [str(r[0]) for r in db.rows(
        f"SELECT t.logical_id FROM logical_targets t WHERE {pt} ORDER BY t.logical_id", params)]  # noqa: S608
    for lid in targets:
        seqs, valid = _target_bounds(db, lid)
        for (arrival,) in db.rows(_EDGE_ARRIVALS, {"lid": lid}):
            more_seqs, more_valid = _target_bounds(db, str(arrival))
            seqs |= more_seqs
            valid |= more_valid
        known = sorted({0} | {p for s in seqs for p in (s - 1, s) if p >= 0})
        coords_v: list[dict[str, Any]] = [{"valid_at": iso(v)} for v in _valid_points(valid)]
        coords_v.append({"valid_window": _DEFAULT_WINDOW})
        for k in known:
            for vc in coords_v:
                args: dict[str, Any] = {"mode": "as_of", "logical_ids": [lid], "known_seq": k,
                                        "expand": "content_edges", **vc}
                if pack is not None:
                    args["pack_ids"] = [pack]
                queries += 1
                h.update(b"\nQ" + _canonical(args))
                req = read_args.normalize({**args, "epoch": epoch, "limit": 1})
                while True:
                    reader.key_sink.clear()
                    try:
                        resp = read.read_with_reader(reader, req, principal)
                    except ReadError as exc:
                        resp = exc.payload()
                    pages += 1
                    body = {k2: v2 for k2, v2 in resp.items() if k2 not in _DROPPED_RESPONSE_KEYS}
                    body["row_keys"] = list(reader.key_sink)
                    h.update(b"\nP" + _canonical(body))
                    for item in resp.get("items") or []:
                        rows += 1
                        kinds[str(item.get("row"))] += 1
                        zones.update(str(item[k3]) for k3 in ("jurisdiction", "arrival_jurisdiction") if item.get(k3))
                        for loc in _locators(item):
                            locators += 1
                            ranged = _range_result(docs, scope, loc, item.get("offset_bytes"), item.get("length_bytes"))
                            h.update(b"\nL" + _canonical(ranged))
                            if "error" in ranged:
                                loc_errors[str(ranged["error"])] += 1
                    token = resp.get("next_cursor")
                    if not token:
                        break
                    req = read_args.normalize({"cursor": token, "limit": 1})
    return {"principal": user_id, "targets": len(targets), "queries": queries, "pages": pages, "rows": rows,
            "row_kinds": dict(sorted(kinds.items())), "jurisdictions": sorted(zones), "locators": locators,
            "locator_errors": dict(sorted(loc_errors.items())), "sha256": h.hexdigest()}


def _verify_conn(conn: sqlite3.Connection, *, pack: str | None, as_user: str | None,
                 vector_collection: str | None) -> dict[str, Any]:
    from opencrab.stores import _source_fts_sqlite as sfts
    from opencrab.stores._source_tables import VECTOR_TABLE_PENDING
    from opencrab.versions import verify as vverify

    _require_layout(conn)
    state = vschema.schema_state(conn)
    installed = state == vschema.VersionSchemaState.INSTALLED
    out: dict[str, Any] = {"schema_state": state, "installed": installed}
    problems: list[str] = []
    if state == vschema.VersionSchemaState.PARTIAL:
        problems.append("partial_schema")
    out["reserved"] = reserved_counts(conn, owned=installed)
    if out["reserved"]["row_ids_total"]:
        problems.append("reserved_ids_present")
    fts = sfts.report(conn)
    out["source_fts"] = {"consistent": sfts.report_consistent(fts), **fts}
    if not out["source_fts"]["consistent"]:
        problems.append("source_fts_inconsistent")
    if installed:
        vt = _primary_vec_table(conn, vector_collection)
        if vt is None and VECTOR_TABLE_PENDING not in _tables(conn):
            problems.append("vector_table_unknown")
        integrity = vverify.verify(conn, vt)
        out["integrity"] = integrity
        if any(integrity.values()):
            problems.append("integrity_violations")
        epoch, last_seq, last_us = conn.execute(
            "SELECT epoch, last_seq, last_recorded_us FROM record_clock WHERE id = 1").fetchone()
        out["record_line"] = {"epoch": epoch, "last_seq": last_seq, "last_recorded_us": last_us}
        out["digest"] = digest(conn, vt, pack)
        out["tzdata"] = tzdata_report(conn, pack)
        if pack is not None:
            out["pack_scope"] = {"pack_id": pack, "version_rows": {
                t: out["digest"]["tables"][t]["rows"] for t in vschema.TABLES
                if t not in ("record_tx", "record_clock")}}
        if as_user is not None:
            out["results"] = result_digest(conn, as_user, pack)
    out["problems"] = problems
    out["ok"] = not problems
    return out


@readable_store()
def verify_store(settings: Any, *, file: str | None = None, pack: str | None = None,
                 as_user: str | None = None,
                 export: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """읽기 전용 검증(8.4절). ``file``은 백업 세트의 ``single.db``를 불변 읽기로 연다.

    ``export``는 PostgreSQL 스냅숏 내보내기(8.2절)다. 단일 SQLite는 받지 않는다.
    """
    if (pg := _pg(settings)) is not None:
        if file is not None:
            raise AdminError("unsupported_backend", "--file reads a single SQLite backup file", RC_UNSUPPORTED)
        with pg.opened(settings) as t:
            return pg.verify(t, pack=pack, as_user=as_user, export=export)
    if export is not None:
        raise AdminError("unsupported_backend", "--export-snapshot needs PostgreSQL", RC_UNSUPPORTED)
    preferred = getattr(settings, "vector_collection", None)
    if file is not None:
        out = _verify_path(backup_file(file), immutable=True, pack=pack, as_user=as_user, preferred=preferred)
        out["source"] = "file"
        return out
    # 라이브 파일은 결속 검사를 거치고 공유 수명 잠금을 쥔 채 읽는다. 복원(독점 잠금)과 겹치지 않는다.
    with bound_store(settings) as (path, _ident):
        out = _verify_path(path, immutable=False, pack=pack, as_user=as_user, preferred=preferred)
    out["source"] = "store"
    return out


def _verify_path(path: Path, *, immutable: bool, pack: str | None, as_user: str | None,
                 preferred: str | None) -> dict[str, Any]:
    conn = connect_read(path, immutable=immutable)
    try:
        conn.execute("BEGIN")
        try:
            return _verify_conn(conn, pack=pack, as_user=as_user, vector_collection=preferred)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    finally:
        conn.close()
