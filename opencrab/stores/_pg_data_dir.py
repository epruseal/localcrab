"""한 PostgreSQL의 팩에 쓰는 데이터 디렉터리를 하나로 제한한다(#947).

팩 쓰기는 데이터 디렉터리의 ``write.lock``으로 서로를 배제한다. 판본 미설치 PostgreSQL의 멈춘 삭제 저널도 그
디렉터리에 있다. 데이터 디렉터리가 다른 두 프로세스가 한 PostgreSQL에 쓰면 두 장치가 모두 빠진다. 그래서 처음 쓴
디렉터리를 데이터베이스에 기록하고, 다른 디렉터리의 쓰기를 거부한다.

식별자는 디렉터리의 ``data-dir-id`` 파일과 표 ``write_data_dir``의 한 행이다. 둘 다 임의의 값이고 경로나 호스트
이름을 담지 않는다. 표는 첫 쓰기가 만든다. 읽기만 하는 프로세스는 아무것도 만들지 않는다.

대조하는 자리는 저장소의 쓰기 연결이다. 팩 내용이나 등록 행을 바꾸는 트랜잭션은 :func:`pack_write`로 연다.
사용자, 토큰, 감사 기록, 과금과 기본 팩의 등록 행은 ``write.lock``으로 배제하지 않으므로 대상이 아니다.

표는 쓰는 행이 있는 스키마마다 둔다. 등록부와 벡터 표는 검색 경로의 첫 스키마에 있고, 그래프와 문서 저장소는
스키마를 직접 정한다. 첫 스키마만 보면 검색 경로가 다른 두 접속이 같은 그래프 표를 쓰면서 서로를 모른다.

한계: 디렉터리를 복사하면 식별자도 복사된다. 두 사본이 한 데이터베이스에 함께 쓰는 것은 알아내지 못한다.
"""

from __future__ import annotations

import contextlib
import os
import uuid
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from opencrab.locking import write_lock_data_dir
from opencrab.observability.error_origin import OperatorActionError

ID_FILE = "data-dir-id"
TABLE = "write_data_dir"

_UNDEFINED_TABLE = "42P01"
_LOCK = "SELECT pg_advisory_xact_lock(80480, 947)"

# 엔진마다 저장소 스키마별로, 주인이 있음을 확인한 스키마들. 식별자는 기억하지 않는다. 기억하면 데이터베이스의 주인을
# 바꾼 뒤에도 옛 디렉터리의 서버가 계속 쓴다.
_prepared: weakref.WeakKeyDictionary[Any, dict[str | None, tuple[str, ...]]] = weakref.WeakKeyDictionary()


class DataDirMismatchError(OperatorActionError):
    """이 데이터 디렉터리는 데이터베이스에 쓰는 디렉터리로 기록되어 있지 않다."""

    def __init__(self) -> None:
        super().__init__(
            "this data directory may not write packs to this PostgreSQL database: the database is "
            "bound to another data directory, or the data-dir-id file here is missing, damaged or "
            "not readable. "
            "Writers with different directories do not see each other's write.lock or stopped pack "
            "deletions. Set LOCAL_DATA_DIR to the bound directory, or stop every process that uses "
            "it and run 'opencrab claim-data-dir' to bind this one",
            log_reason="Check LOCAL_DATA_DIR and data-dir-id before you use opencrab claim-data-dir.",
        )


class DataDirFileError(OperatorActionError):
    """디렉터리의 식별자 파일을 만들지 못했다. 원래 오류의 문장에는 경로가 있으므로 형 이름만 싣는다."""

    def __init__(self, cause: OSError) -> None:
        super().__init__(
            f"the data-dir-id file could not be written in the data directory ({type(cause).__name__}). "
            "Make sure that LOCAL_DATA_DIR is a directory that this user can write, and that "
            "data-dir-id is not a directory",
            log_reason="Cannot write data-dir-id. Check LOCAL_DATA_DIR permissions.",
        )


def read_id(data_dir: str | os.PathLike[str]) -> str | None:
    """디렉터리의 식별자. 파일이 없거나, 읽을 수 없거나, 내용이 식별자가 아니면 ``None``이다."""
    try:
        raw = Path(data_dir, ID_FILE).read_text(encoding="ascii").strip()
        return raw if uuid.UUID(raw).hex == raw else None
    except (OSError, ValueError):
        return None


def _write_id(data_dir: str | os.PathLike[str], *, replace: bool) -> None:
    """새 식별자를 완성된 파일로 공개한다. ``replace``가 거짓이면 이미 있는 파일을 그대로 둔다.

    파일의 권한은 umask를 따른다. 디렉터리를 함께 쓰는 다른 사용자의 프로세스도 이 파일을 읽어야 한다.
    """
    temporary = Path(data_dir, f".{ID_FILE}.{uuid.uuid4().hex}")
    try:
        try:
            with open(temporary, "x", encoding="ascii") as handle:
                handle.write(uuid.uuid4().hex + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if replace:
                os.replace(temporary, Path(data_dir, ID_FILE))
            else:
                with contextlib.suppress(FileExistsError):
                    os.link(temporary, Path(data_dir, ID_FILE))
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise DataDirFileError(exc) from None


def _text(statement: str) -> Any:
    from sqlalchemy import text

    return text(statement)


def _table(schema: str) -> str:
    return '"' + schema.replace('"', '""') + f'".{TABLE}'


def _schemas(conn: Any, schema: str | None) -> tuple[str, ...]:
    """쓰는 행이 있는 스키마들. 접속의 첫 스키마와 저장소가 정한 스키마다."""
    current = conn.execute(_text("SELECT current_schema()")).scalar()
    return tuple(dict.fromkeys(name for name in (current, schema) if name is not None))


def recorded_id(conn: Any, schema: str) -> str | None:
    """스키마에 기록된 식별자. 표나 행이 없으면 ``None``이다. 아무것도 만들지 않는다."""
    if conn.execute(_text("SELECT to_regclass(:name)"), {"name": _table(schema)}).scalar() is None:
        return None
    return conn.execute(_text(f"SELECT data_dir_id FROM {_table(schema)}")).scalar()  # noqa: S608 - quoted name


def _record(conn: Any, schema: str, own: str) -> None:
    conn.execute(_text(
        f"CREATE TABLE IF NOT EXISTS {_table(schema)} ("
        "only_row BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_row), "
        "data_dir_id TEXT NOT NULL, "
        "claimed_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
    conn.execute(_text(
        f"INSERT INTO {_table(schema)} (data_dir_id) VALUES (:id) "  # noqa: S608 - quoted name
        "ON CONFLICT (only_row) DO UPDATE SET data_dir_id = EXCLUDED.data_dir_id, claimed_at = now()"), {"id": own})


@contextlib.contextmanager
def _locked(engine: Any) -> Iterator[Any]:
    """기록을 바꾸는 프로세스를 한 줄로 세운 트랜잭션.

    격리 수준을 정하지 않으면, 기본값이 더 높은 데이터베이스에서 잠금을 기다린 쪽이 앞선 기록을 보지 못한다.
    """
    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute(_text(_LOCK))
        yield conn


def _prepare(engine: Any, schema: str | None = None) -> tuple[str, ...]:
    """엔진의 첫 쓰기 전에, 주인이 없는 스키마를 이 디렉터리에 묶는다. 대조할 스키마들을 돌려준다.

    호출자의 트랜잭션과 별개로 확정한다. 호출자가 되돌려도 기록은 남는다. 한 스키마라도 다른 디렉터리에 묶여
    있으면 아무것도 만들지 않고 거부한다.
    """
    known = _prepared.setdefault(engine, {})
    if schema in known:
        return known[schema]
    with _locked(engine) as conn:
        names = _schemas(conn, schema)
        recorded = {name: recorded_id(conn, name) for name in names}
        owners = {value for value in recorded.values() if value is not None}
        data_dir = write_lock_data_dir()
        if not owners:
            _write_id(data_dir, replace=False)
        own = read_id(data_dir)
        if own is None or owners - {own}:
            raise DataDirMismatchError
        for name in names:
            if recorded[name] is None:
                _record(conn, name, own)
    known[schema] = names
    return names


def _compare(conn: Any, names: tuple[str, ...]) -> None:
    from sqlalchemy.exc import ProgrammingError

    own = read_id(write_lock_data_dir())
    try:
        recorded = [conn.execute(_text(f"SELECT data_dir_id FROM {_table(name)}")).scalar()  # noqa: S608
                    for name in names]
    except ProgrammingError as exc:
        if getattr(exc.orig, "pgcode", None) != _UNDEFINED_TABLE:
            raise
        recorded = [None]
    if None in recorded:
        # 이 프로세스가 도는 동안 데이터베이스가 바뀌었다. 다음 쓰기가 주인을 다시 확인한다.
        _prepared.pop(conn.engine, None)
    if own is None or any(value != own for value in recorded):
        raise DataDirMismatchError


def check_data_dir(*stores: Any) -> None:
    """저장소들이 쓸 PostgreSQL마다 팩을 바꾸지 않고 미리 대조한다. 다른 저장소는 지나친다.

    행마다 오류를 세는 적재기와 저널을 먼저 쓰는 삭제가 시작할 때 부른다.
    """
    targets = {(id(store._engine), getattr(store, "_schema", None)): store._engine for store in stores
               if _is_postgres(getattr(store, "_engine", None))}
    for (_, schema), engine in targets.items():
        names = _prepare(engine, schema)
        with engine.connect() as conn:
            _compare(conn, names)


def _is_postgres(engine: Any) -> bool:
    return getattr(getattr(engine, "dialect", None), "name", None) == "postgresql"


@contextlib.contextmanager
def pack_write(engine: Any, *, schema: str | None = None, isolation: str | None = None) -> Iterator[Any]:
    """팩 내용이나 등록 행을 바꾸는 트랜잭션을 연다. PostgreSQL이면 먼저 데이터 디렉터리를 대조한다.

    ``schema``는 저장소가 표 이름에 직접 적는 스키마다. ``isolation``은 트랜잭션의 첫 문장으로 정할 격리 수준이다.
    대조가 문장을 하나 쓰므로 호출자는 나중에 정할 수 없다.
    """
    names = _prepare(engine, schema) if _is_postgres(engine) else None
    with engine.begin() as conn:
        if isolation is not None:
            conn.exec_driver_sql(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
        if _is_postgres(engine):
            _compare(conn, names)
        yield conn


def binding(engine: Any, data_dir: str | os.PathLike[str], schema: str | None = None) -> dict[str, Any]:
    """기록된 주인과 이 디렉터리의 관계를 읽기만 하고 답한다. 식별자 값은 싣지 않는다."""
    own = read_id(data_dir)
    with engine.connect() as conn:
        owners = {recorded_id(conn, name) for name in _schemas(conn, schema)} - {None}
    if not owners:
        state = "unbound"
    else:
        state = "this" if owners == {own} else "other"
    return {"bound_to": state, "data_dir_id_file": own is not None}


def claim(engine: Any, data_dir: str | os.PathLike[str], schema: str | None = None) -> None:
    """데이터베이스를 이 디렉터리에 묶는다. 이전 디렉터리의 다음 쓰기는 거부된다."""
    if read_id(data_dir) is None:
        _write_id(data_dir, replace=True)
    own = read_id(data_dir)
    if own is None:
        raise DataDirMismatchError
    with _locked(engine) as conn:
        for name in _schemas(conn, schema):
            _record(conn, name, own)
