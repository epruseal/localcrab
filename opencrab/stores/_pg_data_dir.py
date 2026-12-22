"""한 PostgreSQL의 팩에 쓰는 데이터 디렉터리를 하나로 제한한다(#947).

팩 쓰기는 데이터 디렉터리의 ``write.lock``으로 서로를 배제한다. 판본 미설치 PostgreSQL의 멈춘 삭제 저널도 그
디렉터리에 있다. 데이터 디렉터리가 다른 두 프로세스가 한 PostgreSQL에 쓰면 두 장치가 모두 빠진다. 그래서 처음 쓴
디렉터리를 데이터베이스에 기록하고, 다른 디렉터리의 쓰기를 거부한다.

식별자는 디렉터리의 ``data-dir-id`` 파일과 표 ``write_data_dir``의 한 행이다. 둘 다 임의의 값이고 경로나 호스트
이름을 담지 않는다. 표는 첫 쓰기가 만든다. 읽기만 하는 프로세스는 아무것도 만들지 않는다.

대조하는 자리는 저장소의 쓰기 연결이다. 팩 내용이나 등록 행을 바꾸는 트랜잭션은 :func:`pack_write`로 연다.
사용자, 토큰, 감사 기록, 과금과 기본 팩의 등록 행은 ``write.lock``으로 배제하지 않으므로 대상이 아니다.

한계: 디렉터리를 복사하면 식별자도 복사된다. 두 사본이 한 데이터베이스에 함께 쓰는 것은 알아내지 못한다.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import uuid
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from opencrab.locking import write_lock_data_dir
from opencrab.observability.error_origin import OperatorActionError

ID_FILE = "data-dir-id"
TABLE = "write_data_dir"

_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} ("
    "only_row BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_row), "
    "data_dir_id TEXT NOT NULL, "
    "claimed_at TIMESTAMPTZ NOT NULL DEFAULT now())"
)
_SELECT = f"SELECT data_dir_id FROM {TABLE}"  # noqa: S608 - a constant name
_UPSERT = (
    f"INSERT INTO {TABLE} (data_dir_id) VALUES (:id) "  # noqa: S608 - a constant name
    "ON CONFLICT (only_row) DO UPDATE SET data_dir_id = EXCLUDED.data_dir_id, claimed_at = now()"
)
_LOCK = "SELECT pg_advisory_xact_lock(80480, 947)"

# 표가 있고 기록된 행이 있음을 확인한 엔진. 값은 기억하지 않는다. 기억하면 데이터베이스의 주인을 바꾼 뒤에도
# 옛 디렉터리의 서버가 계속 쓴다.
_prepared: weakref.WeakSet[Any] = weakref.WeakSet()


class DataDirMismatchError(OperatorActionError):
    """이 데이터 디렉터리는 데이터베이스에 쓰는 디렉터리로 기록되어 있지 않다."""

    def __init__(self) -> None:
        super().__init__(
            "this data directory may not write packs to this PostgreSQL database: the database is "
            "bound to another data directory, or the data-dir-id file here is missing or damaged. "
            "Writers with different directories do not see each other's write.lock or stopped pack "
            "deletions. Set LOCAL_DATA_DIR to the bound directory, or stop every process that uses "
            "it and run 'opencrab claim-data-dir' to bind this one"
        )


def read_id(data_dir: str | os.PathLike[str]) -> str | None:
    """디렉터리의 식별자. 파일이 없거나 내용이 식별자가 아니면 ``None``이다."""
    try:
        raw = Path(data_dir, ID_FILE).read_text(encoding="ascii").strip()
        return raw if uuid.UUID(raw).hex == raw else None
    except (FileNotFoundError, ValueError):
        return None


def _write_id(data_dir: str | os.PathLike[str], *, replace: bool) -> None:
    """새 식별자를 완성된 파일로 공개한다. ``replace``가 거짓이면 이미 있는 파일을 그대로 둔다."""
    fd, temporary = tempfile.mkstemp(prefix=f".{ID_FILE}.", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(uuid.uuid4().hex + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, Path(data_dir, ID_FILE))
        else:
            with contextlib.suppress(FileExistsError):
                os.link(temporary, Path(data_dir, ID_FILE))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _text(statement: str) -> Any:
    from sqlalchemy import text

    return text(statement)


def recorded_id(conn: Any) -> str | None:
    """데이터베이스에 기록된 식별자. 표나 행이 없으면 ``None``이다. 아무것도 만들지 않는다.

    표는 만들 스키마에서만 찾는다. 검색 경로의 뒤쪽 스키마에는 다른 설치의 표가 있을 수 있다.
    """
    name = "quote_ident(current_schema()) || :name"
    if conn.execute(_text(f"SELECT to_regclass({name})"), {"name": f".{TABLE}"}).scalar() is None:
        return None
    return conn.execute(_text(_SELECT)).scalar()


def _prepare(engine: Any) -> None:
    """엔진의 첫 쓰기 전에, 주인이 없는 데이터베이스를 이 디렉터리에 묶는다.

    호출자의 트랜잭션과 별개로 확정한다. 호출자가 되돌려도 기록은 남는다. 잠금이 동시에 처음 쓰는 프로세스를
    한 줄로 세우므로 먼저 기록한 디렉터리만 주인이 된다.
    """
    if engine in _prepared:
        return
    with engine.begin() as conn:
        conn.execute(_text(_LOCK))
        if recorded_id(conn) is None:
            data_dir = write_lock_data_dir()
            _write_id(data_dir, replace=False)
            own = read_id(data_dir)
            if own is None:
                raise DataDirMismatchError
            conn.execute(_text(_CREATE))
            conn.execute(_text(_UPSERT), {"id": own})
    _prepared.add(engine)


def _compare(conn: Any) -> None:
    own = read_id(write_lock_data_dir())
    if own is None or conn.execute(_text(_SELECT)).scalar() != own:
        raise DataDirMismatchError


def require_data_dir(conn: Any) -> None:
    """이미 연 PostgreSQL 연결로 대조한다. 트랜잭션을 직접 관리하는 호출자가 쓴다."""
    _prepare(conn.engine)
    _compare(conn)


def check_data_dir(*stores: Any) -> None:
    """저장소들이 쓸 PostgreSQL마다 쓰기 없이 미리 대조한다. 다른 저장소는 지나친다.

    행마다 오류를 세는 적재기와 저널을 먼저 쓰는 삭제가 시작할 때 부른다.
    """
    engines = {id(engine): engine for engine in (getattr(store, "_engine", None) for store in stores)
               if _is_postgres(engine)}
    for engine in engines.values():
        _prepare(engine)
        with engine.connect() as conn:
            _compare(conn)


def _is_postgres(engine: Any) -> bool:
    return getattr(getattr(engine, "dialect", None), "name", None) == "postgresql"


@contextlib.contextmanager
def pack_write(engine: Any, *, isolation: str | None = None) -> Iterator[Any]:
    """팩 내용이나 등록 행을 바꾸는 트랜잭션을 연다. PostgreSQL이면 먼저 데이터 디렉터리를 대조한다.

    ``isolation``은 트랜잭션의 첫 문장으로 정할 격리 수준이다. 대조가 문장을 하나 쓰므로 호출자는 나중에 정할
    수 없다.
    """
    if _is_postgres(engine):
        _prepare(engine)
    with engine.begin() as conn:
        if isolation is not None:
            conn.exec_driver_sql(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
        if _is_postgres(engine):
            _compare(conn)
        yield conn


def binding(engine: Any, data_dir: str) -> dict[str, Any]:
    """기록된 주인과 이 디렉터리의 관계를 읽기만 하고 답한다. 식별자 값은 싣지 않는다."""
    own = read_id(data_dir)
    with engine.connect() as conn:
        recorded = recorded_id(conn)
    if recorded is None:
        state = "unbound"
    else:
        state = "this" if recorded == own else "other"
    return {"bound_to": state, "data_dir_id_file": own is not None}


def claim(engine: Any, data_dir: str) -> None:
    """데이터베이스를 이 디렉터리에 묶는다. 이전 디렉터리의 다음 쓰기는 거부된다."""
    if read_id(data_dir) is None:
        _write_id(data_dir, replace=True)
    with engine.begin() as conn:
        conn.execute(_text(_LOCK))
        conn.execute(_text(_CREATE))
        conn.execute(_text(_UPSERT), {"id": read_id(data_dir)})
