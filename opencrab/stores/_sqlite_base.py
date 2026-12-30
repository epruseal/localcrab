"""
Shared thread-local SQLite connection scaffolding.

EXTRACTED VERBATIM (byte-near-identical across all three call sites, diffed
before extraction) FROM:
    - opencrab/stores/local_graph_store.py   (~112-175: __init__ conn-state,
      _new_conn, _conn property, close)
    - opencrab/stores/local_sql_doc_store.py (~98-216: same members)
    - opencrab/stores/sqlite_vec_store.py    (~200-323: same members, plus
      sqlite-vec extension loading and `PRAGMA busy_timeout=5000`)

THREAD SAFETY: each thread gets its own sqlite3 connection (threading.local) —
    sharing one connection across threads corrupts even reads. WAL mode lets
    those per-thread connections read concurrently while a threading.Lock
    (``self._lock``, owned by the mixin's state but serialising writes at the
    call site, not inside this module) serialises writers so only one
    connection writes the file at a time (avoids SQLITE_BUSY). Reads take no
    lock.

INTER-COPY DIFFERENCE: sqlite_vec_store.py's ``_new_conn()`` additionally
    enables extension loading, loads the ``sqlite_vec`` extension, and sets
    ``PRAGMA busy_timeout=5000`` (cross-process writer tolerance for its vec0
    table) — local_graph_store.py / local_sql_doc_store.py do neither. This
    is captured by the ``_configure_connection()`` hook below, which
    ``SqliteVecStore`` overrides; the hook runs AFTER the WAL/synchronous
    pragmas (the original ran the extension load BEFORE them) — this reorder
    is behaviorally inert since extension loading and journal-mode/sync
    pragmas are independent SQLite session settings.

``_require_available()`` mirrors the PG stores' existing pattern (see e.g.
    ``pg_graph_store.PGGraphStore._require_available``): message convention
    is ``"<ClassName> is not available."``, using ``type(self).__name__`` so
    each adopter gets its own class name without overriding the method.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
import re
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from opencrab.stores._sql_dialect import IndexSpec, SchemaSpec

logger = logging.getLogger(__name__)

# #691: 부트스트랩 문장의 앞머리. 이름은 따옴표 없는 식별자만 받는다(다른 형태는 판정하지 않고 거짓이다).
_BOOTSTRAP_HEAD = re.compile(
    r"\s*CREATE\s+(UNIQUE\s+)?(INDEX|TABLE|VIRTUAL\s+TABLE|TRIGGER)\s+IF\s+NOT\s+EXISTS\s+"
    r"([A-Za-z_][A-Za-z_0-9]*)(?![A-Za-z_0-9.])"
)


def fixed_path(path: str) -> str:
    """작업 디렉터리가 바뀌어도 같은 파일을 가리키는 경로(#851).

    ``os.path.abspath``는 ``..``를 글자로 접는다. SQLite는 심볼릭 링크를 먼저 풀므로, 접은 경로는 다른
    파일을 가리킬 수 있다. 그래서 작업 디렉터리만 앞에 붙인다.
    """
    return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)


def ddl_is_noop(conn: sqlite3.Connection, statements: Iterable[str]) -> bool:
    """모든 ``CREATE ... IF NOT EXISTS`` 문장이 ``conn``의 main 스키마에서 아무것도 하지 않는지 판정한다(#691).

    각 문장의 이름(ASCII 대소문자 무시)과 종류가 같은 객체가 main에 있어야 한다. 색인, 트리거, 가상 표는
    ``sqlite_master.sql`` 원문이 ``CREATE [UNIQUE] <종류> `` 뒤에 이름부터의 문장 원문을 그대로 붙인
    문자열과 정확히 같아야 한다. 지금 문장들에서는 이것이 SQLite가 저장하는 형태다(SQLite 3.46.1 실측).
    저장 형태가 이와 다른 문장(예: 끝 공백을 SQLite가 다르게 남기는 트리거)은 거짓이 되어 잠금 경로로
    간다. 토큰 정규화는 하지 않는다. 일반 표는 이름과 종류만 본다. 게시와 ALTER가 표 원문을 정당하게 바꾸기
    때문이다. 필요한 열은 저장소별 판정이 따로 본다. 형태가 다르거나 없거나 어긋나면 거짓이다.
    """
    from opencrab.stores._single_file import ascii_identifier

    objects: dict[str, list[tuple[str, str | None]]] = {}
    for kind, name, sql in conn.execute("SELECT type, name, sql FROM main.sqlite_master"):
        objects.setdefault(ascii_identifier(name), []).append((kind, sql))
    for statement in statements:
        match = _BOOTSTRAP_HEAD.match(statement)
        if match is None:
            return False
        unique, keyword, name = match.groups()
        keyword = " ".join(keyword.split())
        if unique and keyword != "INDEX":
            return False
        kind = "table" if keyword.endswith("TABLE") else keyword.lower()
        found = [sql for found_kind, sql in objects.get(ascii_identifier(name), []) if found_kind == kind]
        if len(found) != 1:
            return False
        if keyword == "TABLE":
            continue
        stored = "CREATE " + ("UNIQUE " if unique else "") + keyword + " " + statement[match.start(3):]
        if found[0] != stored:
            return False
    return True


def sort_file_dir_writable() -> bool:
    """SQLite가 색인 정렬 파일을 둘 폴더가 있는가(#822). 순서는 ``os_unix.c``의 ``unixTempFileDir``다."""
    if os.name != "posix":
        return True
    candidates = (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp", ".")
    return any(path and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK) for path in candidates)


def _same_index_names(conn: sqlite3.Connection, index: IndexSpec) -> list[str]:
    """``index``와 정의가 같은 저장소의 색인 이름. 이름은 보지 않는다."""
    from opencrab.stores._single_file import _schema_tokens
    from opencrab.stores._sql_dialect import SQLITE

    # ``create index 이름`` 뒤의 토큰을 견준다. ``UNIQUE``가 있으면 자리가 밀려 다르고, 문자열 안의 JSON 경로는
    # 글자 그대로 견준다.
    wanted = _schema_tokens(SQLITE.render_index(index))
    stored = [(name, _schema_tokens(sql)) for name, sql in conn.execute(
        "SELECT name, sql FROM main.sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name")]
    return [name for name, held in stored if held[3:] == wanted[3:]]


def optional_index_names(conn: sqlite3.Connection, indexes: Iterable[IndexSpec]) -> dict[str, list[str]]:
    """``indexes`` 가운데 있는 것의 (정한 이름, 저장소의 이름들). 손으로 만든 색인은 이름이 달라도 정의로 찾는다(#975).

    정한 이름을 다른 정의가 쓰고 있으면 거부한다. 만드는 문장은 ``IF NOT EXISTS``라서 아무것도 만들지 않고
    끝나고, 지우는 문장은 남의 색인을 지운다.
    """
    from opencrab.stores._single_file import ascii_identifier

    names = [row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type='index'")]
    found = {}
    for index in indexes:
        same = _same_index_names(conn, index)
        if any(ascii_identifier(name) == index.name and name not in same for name in names):
            raise RuntimeError(f"another table or definition has an index named {index.name}")
        if same:
            found[index.name] = same
    return found


class ConnList(list):
    """The open connections of one file, and the live holders of the threads that opened them (#1450)."""

    def __init__(self) -> None:
        super().__init__()
        self.holders: weakref.WeakSet[_ThreadConn] = weakref.WeakSet()


class _ThreadConn:
    """The thread-local holder of one file connection. The connection closes when its thread ends (#814, #1450)."""

    __slots__ = ("conn", "__weakref__")

    def __init__(self, conn: Any, lock: Any, conns: ConnList, reads: list[Any] | None = None) -> None:
        self.conn = conn
        with lock:
            conns.holders.add(self)
        # The finalizer does not refer to the store or to this holder: it would keep them alive.
        # At the end of the process it does nothing. A daemon thread can still read on the
        # connection, and a close under a running statement can crash the process (#959).
        weakref.finalize(self, self.release, conn, lock, conns, reads).atexit = False

    @staticmethod
    def release(conn: Any, lock: Any, conns: list[Any], reads: list[Any] | None = None) -> None:
        """Close the connection unless the store already took it. The close rolls back an open transaction.

        The garbage collector can call this on any thread, also on one that holds ``lock``. So
        ``lock`` is reentrant. No other thread uses ``conn``: its own thread ended or gave it up.
        """
        with lock:
            if reads is not None and conn in reads:
                reads.remove(conn)
            if conn not in conns:
                return
            conns.remove(conn)  # First, so that a collection during the close does not close it again.
            try:
                conn.close()
            except BaseException as exc:  # noqa: BLE001 - the store closes it again
                conns.append(conn)
                logger.debug("SQLite connection release failed: %s", type(exc).__name__)
                if not isinstance(exc, Exception):
                    raise


class _SqliteConnMixin:
    """Thread-local sqlite3 connection scaffolding shared by the SQLite-backed
    stores. Subclasses call ``_init_conn_state(db_path)`` once from
    ``__init__`` before any ``_conn`` access, and may override
    ``_configure_connection()`` to run extra per-connection setup.
    """

    _db_path: str
    _private_db: bool = False
    # False이면 여는 것만으로 파일에 쓰지 않는다. 미리보기가 쓴다(#1455). ``_init_conn_state`` 앞에서 정한다.
    _create: bool = True
    _local: threading.local
    _conns_lock: Any
    _all_conns: ConnList
    _lock: threading.Lock
    _shared: Any = None  # #671: 공유 파일 객체(기본 없음)
    _read_connection: sqlite3.Connection | None = None
    # #671: 보호 검사가 판정하지 못한 파일의 거부 기록. 있으면 `_new_conn`이 파일을 열지 않고 거부한다.
    _open_refusal: BaseException | None = None

    # 이슈 #94: SQLite 의 자동 체크포인트(PASSIVE)는 임계를 넘긴 커밋마다 다시
    # 시도되지만, 성공해도 WAL 파일을 0으로 되감지(TRUNCATE) 않는다 — 프레임
    # 위치만 재사용할 뿐 파일 크기는 유지된다. 이 저장소 어디에도 명시적
    # wal_checkpoint 호출이 없어, 장기 실행 프로세스는 WAL 이 한 번 임계를
    # 넘기면 프로세스가 살아있는 한(정확히는 마지막 커넥션이 닫힐 때까지)
    # 절대 줄어들지 않는다. 4MiB 는 SQLite 기본 페이지 크기(4096B) 기준
    # `wal_autocheckpoint` 기본값 1000페이지의 근사치다 — WAL 헤더/프레임
    # 오버헤드 때문에 정확한 페이지 수 일치는 아니며, 그 근방에서 보수적으로
    # (약간 이르게) 발동하는 근사치로 의도했다. 인스턴스 속성으로 오버라이드
    # 가능하도록 클래스 상수로 둔다(테스트에서 monkeypatch).
    _WAL_CHECKPOINT_THRESHOLD_BYTES: int = 4 * 1024 * 1024

    @property
    def shared_file(self) -> Any:
        """이 저장소가 연결과 쓰기 락을 나눠 쓰는 ``SharedSqliteFile`` (없으면 ``None``).

        #671 시제품: 기본은 ``None``이며 그때 이 믹스인은 종전과 같다.
        """
        return self._shared

    def _init_conn_state(self, db_path: str, shared: Any = None) -> None:
        """스레드-로컬 커넥션 + 쓰기 직렬화 락 초기화. __init__에서 1회 호출.

        ``shared``(``opencrab.stores._single_file.SharedSqliteFile``)가 있으면 스레드별 연결과
        쓰기 락과 연결 목록을 그 객체의 것으로 바꿔 같은 파일을 쓰는 저장소들이 나눠 쓴다.
        """
        if shared is None:
            from opencrab.stores._single_file import unmanaged_open_refusal

            # 단일 파일로 확정한 거부는 올린다. 판정 불가는 기록만 하고 `_init_db`의 비가용 경로가 받게 한다.
            self._open_refusal = unmanaged_open_refusal(db_path)
        # #851: 이름 없는 DB는 연결마다 따로 생긴다. 이런 DB는 두 번째 연결로 읽을 수 없다.
        self._private_db = shared is None and db_path in ("", ":memory:")
        # #851: 연결은 필요할 때 연다. 작업 디렉터리가 바뀐 뒤의 연결도 같은 파일을 열도록 경로를 고정한다.
        self._db_path = db_path if self._private_db else fixed_path(db_path)
        self._shared = shared
        # 쓰기 직렬화 락: 스레드별 커넥션이 같은 WAL 파일에 동시에 쓰면 SQLITE_BUSY가
        # 나므로, 프로세스 내에서는 한 번에 한 writer만 쓰도록 직렬화한다.
        self._lock = threading.Lock() if shared is None else shared.lock
        # 스레드-로컬 커넥션: 단일 sqlite3 커넥션을 여러 스레드가 공유하면 읽기조차
        # "API misuse"로 깨진다. 스레드마다 자기 커넥션을 쓰면 WAL이 reader/writer를
        # 격리해 읽기는 락 없이 동시 진행된다.
        self._local = threading.local() if shared is None else shared.local
        # Transaction ownership is per worker thread.  Keeping this beside
        # the thread-local connection prevents one writer from making every
        # concurrent writer look like a nested transaction.
        self._graph_tx_state = threading.local()
        self._conns_lock = threading.RLock() if shared is None else shared.conns_lock
        self._all_conns = ConnList() if shared is None else shared.all_conns
        if shared is not None:
            overridden = type(self)._configure_connection is not _SqliteConnMixin._configure_connection
            shared.acquire(self, self._configure_connection if overridden else None)

    def _configure_empty_file(self, conn: sqlite3.Connection) -> None:
        """Hook for a store whose own file needs a setting that only an empty file takes. It runs before
        the WAL pragma, because that pragma writes the first page. No-op by default."""

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """Hook for subclasses needing extra per-connection setup (e.g.
        SqliteVecStore's extension load + busy_timeout). No-op by default.

        Override it with a ``staticmethod``. A shared file registers one function once. A bound
        method is another function for each store, and the file refuses a new one while any
        connection has a transaction. The second group of stores of a process then fails (#1245)."""

    def _new_conn(self) -> sqlite3.Connection:
        """이 스레드 전용 커넥션을 생성한다.

        WAL: reader-writer를 격리해 쓰기 중에도 읽기를 허용. synchronous=NORMAL은
        WAL 체크포인트 시에만 fsync해 처리량을 높인다(단일 머신/NVMe에서 수용 가능).
        WAL은 DB 파일에 영속 설정되며 그 결과로 <db>-wal/<db>-shm가 함께 생긴다.
        백업 경로는 온라인 백업 API로 WAL을 통과해 읽으므로 이 사이드카 파일들을
        백업에 함께 복사해서는 안 된다. 자세한 내용은 opencrab/stores/backup.py 참고.
        """
        if self._open_refusal is not None:
            # 보호 검사가 판정하지 못한 파일은 열지 않는다. 올릴 때마다 새 예외를 만든다(스레드 간 traceback 공유 방지).
            raise RuntimeError("unmanaged single-file check refused the open") from self._open_refusal
        if self._shared is not None:
            # 공유 파일: 연결 생성과 모든 저장소의 설정 훅 적용을 공유 객체가 맡는다.
            return self._shared.new_conn()
        from opencrab.stores._single_file import reject_root_of

        # 잠금을 기다리는 동안 이 폴더가 단일 파일이 되었을 수 있다(#973). 그 폴더에 새 파일을 만들지 않는다.
        if not self._private_db:
            reject_root_of(self._db_path)
        if self._create or self._private_db:
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
        else:  # 살펴본 뒤에 없어진 파일을 다시 만들지 않는다.
            conn = sqlite3.connect(f"{Path(self._db_path).as_uri()}?mode=rw", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if self._create:  # 둘 다 파일의 머리를 바꿀 수 있다.
            self._configure_empty_file(conn)
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._configure_connection(conn)
        with self._conns_lock:
            self._all_conns.append(conn)
        return conn

    @staticmethod
    def _stand_in_tables(conn: sqlite3.Connection, schema: SchemaSpec) -> None:
        """파일에 없는 표를 이 연결만 보는 빈 임시 표로 대신한다. 파일에는 쓰지 않는다(#1455)."""
        from opencrab.stores._sql_dialect import SQLITE, SchemaSpec

        have = {row[0].lower() for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'")}
        for table in schema.tables:
            if table.name not in have:
                [ddl] = SQLITE.render_ddl(SchemaSpec((table,), ()))
                conn.execute(ddl.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))

    def read_view(self, snapshot: sqlite3.Connection) -> Self:
        """읽기 트랜잭션 안에서만 쓰는 조회용 사본이다. 원래 저장소의 연결은 바꾸지 않는다."""
        view = copy.copy(self)
        view._read_connection = snapshot
        return view

    @property
    def _conn(self) -> sqlite3.Connection | None:
        """현재 스레드의 커넥션(없으면 생성). 기존 메서드들이 self._conn.X 형태로
        그대로 쓰도록 property로 노출한다."""
        if self._read_connection is not None:
            return self._read_connection
        if self._shared is not None:
            return self._shared.connection()
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._new_conn()
            if not self._private_db:
                self._local.holder = _ThreadConn(conn, self._conns_lock, self._all_conns)
            self._local.conn = conn
        return conn

    @contextlib.contextmanager
    def _tx(self, *, immediate: bool = False, exclusive: bool = False) -> Iterator[sqlite3.Connection]:
        """쓰기 트랜잭션 경계. 쓰기 락을 쥔 채 커넥션을 내주고, with 블록이 예외 없이
        끝나면 commit, 예외가 나면 rollback 후 재던진다.

        WHY: 파이썬 sqlite3는 DML 앞에 암묵적으로 BEGIN을 걸어, 커밋 전 예외가 나면
        트랜잭션이 열린 채로 스레드 커넥션에 남는다(SQLAlchemy engine.begin()과 달리
        자동 롤백이 없다). 그 상태로 놔두면 같은 스레드의 다음 무관한 쓰기가 호출하는
        commit()에 앞서 실패한 배치의 부분 실행분까지 묻어 들어간다. 배치 쓰기 헬퍼는
        모두 이 컨텍스트 매니저를 거쳐야 그 틈이 막힌다.

        ``BaseException``까지 잡는다(``Exception``이 아니라): KeyboardInterrupt나
        SystemExit이 배치 도중 끼어들어도 항상 재던지므로(swallow하지 않음) 관찰
        가능한 동작은 그대로이고, 그 경로에서도 rollback이 실행되도록 보장만 넓힌다
        — "예외를 삼킨다"는 없이 불변식만 강화하는 변경이라 폭넓은 예외 포착의
        일반적 위험(에러 은폐)이 적용되지 않는다.

        rollback() 자체가 실패할 가능성(디스크 오류 등)은 ``_abort_tx``가 맡는다: 원래 예외를
        그대로 재던지고, 되돌리지 못한 커넥션은 버린다. 남겨 두면 다음 쓰기가 실패한 쓰기까지
        커밋하고, 쥐고 있는 쓰기 잠금이 다른 커넥션을 막는다(#1066).

        commit 성공 뒤, 위 try/except BaseException 블록을 완전히 벗어난 자리에서
        ``_checkpoint_if_wal_large()`` 를 호출한다(이슈 #94). 그 자리를 고른 이유는
        구조적이다: 블록 안에 두면 체크포인트 보조 로직이 던지는 어떤 예외든
        ``except BaseException`` 이 가로채 이미 성공한 commit 에 대해 잘못된
        rollback 을 시도하고, 호출자에게는 쓰기 자체가 실패한 것처럼 보인다.

        ``immediate``나 ``exclusive``는 연결이 이미 트랜잭션 안이면 거부한다. 그 트랜잭션은 호출자의 것이므로
        되돌리지 않는다(#1066).
        """
        shared = self._shared
        if shared is not None and not shared.in_unit_of_work:
            marker = shared.connection().execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                raise RuntimeError("single SQLite write requires a guarded unit of work")
        if shared is not None and shared.in_unit_of_work:
            marker = shared.connection().execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None and not getattr(shared._uow, "validated_packs", {}):
                shared.mark_rollback_only()
                raise RuntimeError("single SQLite write requires a validated pack")
            # #671: ``unit_of_work()`` 안이면 이미 쓰기 락과 BEGIN IMMEDIATE를 쥐고 있다.
            # 합류 구간(SAVEPOINT)으로 감싸 안쪽 실패만 되돌리고, commit과 체크포인트는 바깥 구간이 맡는다.
            if immediate and exclusive:
                raise ValueError("immediate and exclusive transactions are mutually exclusive")
            if exclusive:
                raise RuntimeError("an exclusive transaction cannot join a unit of work")
            with shared.joined_tx() as joined_conn:
                yield joined_conn
            return
        with self._lock:
            conn = self._conn
            if immediate and exclusive:
                raise ValueError("immediate and exclusive transactions are mutually exclusive")
            if (immediate or exclusive) and conn.in_transaction:
                raise RuntimeError("nested transaction is not allowed: this connection has a transaction that has not ended")
            try:
                if immediate:
                    conn.execute("BEGIN IMMEDIATE")
                elif exclusive:
                    conn.execute("BEGIN EXCLUSIVE")
                yield conn
                conn.commit()
            except BaseException:
                self._abort_tx(conn)
                raise
            self._checkpoint_if_wal_large(conn)

    @contextlib.contextmanager
    def _own_tx(self, conn: Any, begin: str = "BEGIN") -> Iterator[None]:
        """Run the block in a transaction that this method opens and always ends (#832).

        An interrupt (progress handler) can stop ``BEGIN`` after it opened the transaction and
        can stop ``COMMIT`` before it ended it. So both are inside the guard, and an error rolls
        back. The first error goes to the caller. A transaction that the caller already holds
        makes ``BEGIN`` fail and is left alone.
        """
        outer = conn.in_transaction
        try:
            conn.execute(begin)
            yield
            conn.commit()
        except BaseException:
            if not outer:
                self._abort_tx(conn)
            raise

    def _abort_tx(self, conn: Any) -> None:
        """Roll back. Drop the connection when that fails, so nothing later joins the transaction."""
        for _ in range(2):  # An interrupt can stop the first rollback.
            try:
                conn.rollback()
            except BaseException as exc:  # noqa: BLE001 -- the caller raises the first error
                logger.warning("%s: rollback failed: %s", type(self).__name__, type(exc).__name__)
            try:
                if not conn.in_transaction:
                    return  # An interrupted rollback can also end the transaction.
            except sqlite3.ProgrammingError:
                return  # ``close`` closed the connection. A closed store must not open a new one.
        if self._private_db:
            return  # The data exists only on this connection.
        self._drop_stuck_conn(conn)

    def end_read(self, conn: Any) -> None:
        """End a read transaction that the caller opened on the thread connection of this store.

        The rows that it read stay valid when the first ROLLBACK fails, so an ordinary error does not
        reach the caller. But a connection must not stay in the transaction: the next reads of the
        thread would see the old state, and the WAL could not shrink (#1452).
        """
        try:
            conn.rollback()
        except BaseException as exc:
            logger.warning("%s: end of a read failed: %s", type(self).__name__, type(exc).__name__)
            self._abort_tx(conn)
            if not isinstance(exc, Exception):
                raise

    def _drop_stuck_conn(self, conn: Any) -> None:
        """Hook: forget a connection of this store that keeps its transaction open."""
        self._discard_conn(conn)

    def _exec(self, conn: sqlite3.Connection, sql: str) -> sqlite3.Cursor:
        """``conn.execute(sql)`` 의 얇은 위임.

        체크포인트 보조 로직(``_checkpoint_if_wal_large``/``_restore_busy_timeout``)
        만 이 메서드를 거친다. ``sqlite3.Connection`` 은 C 로 구현된 불변
        타입이라 인스턴스·클래스 양쪽 모두 속성 재대입이 막혀 있어(런타임에
        따라 다르며, CPython 3.13 기준 클래스 속성도 재대입 불가) 테스트가
        실행 실패나 busy/인터럽트를 직접 주입할 자리가 없다. 이 메서드는
        일반 커밋 경로(``_tx()`` 본문)에는 쓰지 않는다 — 그쪽은 이 문제와
        무관하다.
        """
        return conn.execute(sql)

    def _checkpoint_if_wal_large(self, conn: sqlite3.Connection) -> None:
        """WAL 사이드카가 임계를 넘겼으면 명시적 TRUNCATE 체크포인트를 시도한다
        (이슈 #94, WAL 체크포인트 정책 부재).

        호출 위치가 중요하다: ``_tx()`` 의 ``try/except BaseException`` 블록을
        완전히 벗어난 뒤(즉 commit 이 이미 성공한 뒤)에만 불린다. 이 함수 안에서
        나는 어떤 예외든 그 블록 밖에 있으므로 ``except BaseException`` 의
        rollback 분기를 절대 타지 않는다 — 이미 확정된 커밋이 체크포인트발
        예외로 실패인 것처럼 보이는 오탐을 구조적으로 없앤다.

        매 커밋마다 무조건 불리지만 비용은 낮다: 임계 미만이면 `os.stat` 1회로
        끝난다(카운터 방식이 필요했던 이유인 "매 커밋마다 무거운 PRAGMA 를
        물지 않기"를 이 사전 검사가 대신한다).
        """
        try:
            wal_size = os.path.getsize(f"{self._db_path}-wal")
        except Exception as exc:
            # WAL 사이드카가 아직 없는 초기 상태(OSError)를 포함해, 이 조회
            # 단계에서 나는 어떤 Exception 도 방금 성공한 커밋을 실패로
            # 보이게 해서는 안 된다(받아들임 기준 4) — 조용히 반환한다.
            logger.debug(
                "%s._checkpoint_if_wal_large: WAL size probe failed, skipping: %s",
                type(self).__name__,
                "wal_size_probe_failed" if self._shared is not None and self._shared.safe_log_active else exc,
            )
            return
        if wal_size < self._WAL_CHECKPOINT_THRESHOLD_BYTES:
            return

        try:
            old_timeout = self._exec(conn, "PRAGMA busy_timeout").fetchone()[0]
            # 열린 리더가 있으면 체크포인트 호출 자체가 이 커넥션의 busy_timeout
            # 만큼(기본 5000ms) 멈춘다 — 그동안 낮춰 즉시 busy 여부만 받는다.
            self._exec(conn, "PRAGMA busy_timeout=0")
        except Exception as exc:
            logger.debug(
                "%s._checkpoint_if_wal_large: busy_timeout probe failed, skipping: %s",
                type(self).__name__,
                "busy_timeout_probe_failed" if self._shared is not None and self._shared.safe_log_active else exc,
            )
            return

        try:
            row = self._exec(conn, "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row and row[0]:
                # busy=1: 다른 커넥션이 실제 열린 스냅샷을 쥐고 있다 — WAL 의
                # 근본 제약이지 이 정책의 결함이 아니다. 다음 커밋에서 재시도.
                logger.debug(
                    "%s._checkpoint_if_wal_large: checkpoint busy, will retry on next commit",
                    type(self).__name__,
                )
        except Exception as exc:
            # 체크포인트는 성능 최적화이지 쓰기 계약의 일부가 아니다 — 어떤
            # 실행 실패도 커밋의 성공 여부에 영향을 주지 않는다.
            logger.debug(
                "%s._checkpoint_if_wal_large: checkpoint execution failed: %s",
                type(self).__name__,
                "checkpoint_execution_failed" if self._shared is not None and self._shared.safe_log_active else exc,
            )
        finally:
            self._restore_busy_timeout(conn, old_timeout)

    def _restore_busy_timeout(self, conn: sqlite3.Connection, old_timeout: int) -> None:
        """체크포인트 시도 동안 낮춘 busy_timeout 을 원래 값으로 되돌린다.

        ``except BaseException`` 으로 감싼다(``Exception`` 이 아니라): 복원
        PRAGMA 자체가 실패하면(예: 몽키패치, 극히 드문 이상) 그 커넥션의
        busy_timeout 이 0인 채로 남아 이후 이 스레드의 일반 쓰기가 동시성
        재시도 여유(교차 프로세스 쓰기 포함, SqliteVecStore 의 계약)를 조용히
        잃는다 — "다음 쓰기에서 정상 오류로 드러난다"는 전제는 성립하지
        않는다(복원 실패가 커넥션 손상을 보장하지 않으므로). 그래서 예외
        종류와 무관하게 먼저 커넥션을 폐기·재생성 대상으로 만든 뒤, 삼켜도
        되는 ``Exception`` 이면 경고만 남기고 반환하고, 인터럽트 계열의
        순수 ``BaseException`` 이면 정리를 마친 뒤 그대로 재던진다(삼키지
        않는다는 ``_tx()`` 의 기존 불변식과 같은 원칙).
        """
        try:
            self._exec(conn, f"PRAGMA busy_timeout={int(old_timeout)}")
        except BaseException as exc:
            self._discard_conn(conn)
            if isinstance(exc, Exception):
                logger.warning(
                    "%s._restore_busy_timeout: restore failed, discarded connection: %s",
                    type(self).__name__,
                    "busy_timeout_restore_failed" if self._shared is not None and self._shared.safe_log_active else exc,
                )
                return
            raise

    def _discard_conn(self, conn: sqlite3.Connection, *, strict: bool = False) -> None:
        """연결을 닫고 저장소 연결 목록에서 뺀다.

        ``strict``이면 닫기 실패를 전달하고 목록을 보존한다. 기본 모드도 공유 연결의 닫기가
        실패하면 마지막 소유자의 종료 재시도를 위해 목록을 보존한다.

        대상이 현재 스레드 연결이면 포인터를 비운다. 다음 ``self._conn`` 접근은 새 연결을
        만들고 ``_configure_connection()`` 설정을 적용한다. 전용 표지 연결의 폐기는 스레드
        연결을 바꾸지 않는다. 닫기와 ``_all_conns`` 변경은 ``_new_conn()``과 ``close()``가
        쓰는 ``_conns_lock``으로 보호한다.
        """
        with self._conns_lock:
            if getattr(self._local, "conn", None) is conn:
                self._local.conn = None
            try:
                conn.close()
            except Exception as exc:
                if strict:
                    raise
                logger.debug(
                    "%s._discard_conn: close error: %s", type(self).__name__,
                    "connection_close_failed" if self._shared is not None and self._shared.safe_log_active else exc,
                )
                if self._shared is not None:
                    return
            if conn in self._all_conns:
                self._all_conns.remove(conn)

    def close(self) -> None:
        if self._read_connection is not None:
            return  # 읽기 사본은 연결과 저장소의 자원을 소유하지 않는다.
        if self._shared is not None:
            # 연결은 같은 파일을 쓰는 다른 저장소와 나눠 쓴다. 마지막 저장소가 닫을 때만 닫힌다.
            self._shared.release(self)
            return
        with self._conns_lock:
            while self._all_conns:  # The garbage collector can take one out during a close (#1450).
                conn = self._all_conns.pop(0)
                try:
                    conn.close()
                except Exception as exc:
                    logger.debug("%s.close: connection close error: %s", type(self).__name__, exc)
                except BaseException:
                    self._all_conns.append(conn)  # The next ``close`` closes it.
                    raise

    @contextlib.contextmanager
    def _bootstrap_lock(self) -> Iterator[None]:
        """스키마 부트스트랩(DDL)을 이 스토어 파일이 있는 디렉터리의
        write.lock 으로 감싼다(issue #141 항목 2).

        스토어 생성자는 Settings 객체가 아니라 파일 경로(``self._db_path``)만
        알므로, 잠금 디렉터리도 프로세스 기본 데이터 디렉터리가 아니라 그
        파일 자신의 부모 디렉터리에서 구한다 — 마이그레이션 스크립트와
        테스트는 흔히 프로세스 기본과 다른 데이터 디렉터리를 대상으로 돈다.
        ``write_lock`` 은 스레드·경로 기준으로 재진입 가능하므로(``opencrab
        .locking.file_lock``), 이미 같은 디렉터리의 write.lock 을 쥔 진입점
        (``ingest``/``extract`` 등) 안에서 스토어가 생성돼도 추가 대기 없이
        곧바로 진행된다.
        """
        from opencrab.locking import store_bootstrap_lock, write_lock

        data_dir = os.path.dirname(os.path.abspath(self._db_path))
        # #578: a busy write.lock raises StoreBootstrapLockTimeoutError. Each
        # store's _init_db raises it again instead of degrading.
        with store_bootstrap_lock(write_lock(data_dir)):
            yield

    def _set_optional_indexes(
        self, indexes: Sequence[IndexSpec], present: bool, check: Callable[[sqlite3.Connection], None],
        selective: Sequence[IndexSpec] = (),
    ) -> list[str]:
        """선택 색인을 만들거나 지우고, 만들거나 지운 색인의 이름을 모두 낸다(#1033, #975).

        지울 때는 이름이 달라도 정의가 같은 색인을 모두 지운다.
        ``write.lock``과 트랜잭션 하나에서 한다. 끊기거나 하나라도 실패하면 앞 상태로 돌아간다. 팩 하나의
        쓰기가 아니므로 단일 SQLite에서는 ``_tx()`` 대신 작업 단위를 직접 연다. 이 DDL은 FTS 색인을 건드리지
        않으므로 유효했던 rowid 보호의 인증(#918)을 이어 적는다. ``check``는 잠금 안에서 스키마를 본다.

        ``selective``의 색인은 다시 만든 통계에서 값 하나의 행 수를 10으로 적는다. SQLite가 통계 없는 색인에
        쓰는 값이다. ``ANALYZE``는 평균만 적는다. 팩이나 사용자가 적은 저장소에서는 평균이 커서 SQLite가
        표를 훑는다. 행이 없는 팩을 물어도 그렇다. 같은 값의 항목은 ``rowid`` 순서라서 행이 많아도 색인으로
        읽는 편이 훑는 것보다 크게 느리지 않다. 다른 연결은 스키마가 바뀐 것을 보고 이 통계를 읽는다. 이 연결은
        ``ANALYZE``의 평균을 계속 쓰므로 호출자는 저장소를 닫는다.
        """
        from opencrab.stores import _fts_rowid_guard as rowid_guard
        from opencrab.stores._node_bm25_sqlite import FTS as NODE_FTS
        from opencrab.stores._source_fts_sqlite import FTS as SOURCE_FTS
        from opencrab.stores._sql_dialect import SQLITE

        transaction = self._tx(immediate=True) if self._shared is None else self._shared.unit_of_work()
        with self._bootstrap_lock(), transaction as conn:
            check(conn)
            found = optional_index_names(conn, indexes)
            names: list[str] = []
            changed = [index for index in indexes if (index.name in found) != present]
            if not changed:
                return []
            if present and not sort_file_dir_writable():
                raise RuntimeError("no writable temporary directory for the index sort")
            with rowid_guard.kept_over_ddl(conn, (SOURCE_FTS, NODE_FTS)):
                for index in changed:
                    if not present:
                        for name in found[index.name]:
                            quoted = name.replace('"', '""')
                            conn.execute(f'DROP INDEX main."{quoted}"')
                        names += found[index.name]
                        continue
                    try:
                        conn.execute(SQLITE.render_index(index))
                    except sqlite3.OperationalError as exc:
                        if str(exc) != "malformed JSON":
                            raise
                        raise RuntimeError(f"{index.table} has a row that is not JSON; no index was built") from exc
                    names.append(index.name)
                if present:
                    # 다른 색인에만 통계가 있거나 그 통계가 새 색인의 것보다 묵었으면 SQLite가 새 색인을 고르지
                    # 않을 수 있다. 병합 도구는 원본의 통계를 옮긴다. 그래서 표의 통계를 한 시점에서 다시 만든다.
                    for table in dict.fromkeys(index.table for index in changed):
                        if self._table_has_statistics(conn, table):
                            conn.execute(f"ANALYZE main.{table}")
                            for index in selective:
                                if index.table == table:
                                    conn.executemany(
                                        "UPDATE main.sqlite_stat1 SET stat = CAST(stat AS INTEGER) || ' 10' WHERE idx = ?",
                                        [(name,) for name in _same_index_names(conn, index)])
        return names

    @staticmethod
    def _table_has_statistics(conn: sqlite3.Connection, table: str) -> bool:
        """``table``에 ``ANALYZE``의 통계가 있는가."""
        return conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='sqlite_stat1'"
        ).fetchone() is not None and conn.execute(
            "SELECT 1 FROM main.sqlite_stat1 WHERE tbl=?", (table,)
        ).fetchone() is not None

    def _current_schema_state(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        """``conn``의 상태에서 잠금 경로가 스키마를 바꾸지 않고 끝나면 그 경로가 정할 속성 값을 돌려준다.

        아니면 ``None``이다(#691). 기본은 늘 ``None``이고 저장소가 자기 판정으로 바꾼다.
        """
        return None

    def _lock_free_bootstrap(self) -> bool:
        """결속을 검증한 공유 파일의 스키마가 최신이면 write.lock 없이 생성을 끝낸다(#691).

        참이면 ``read_snapshot``이 판정 연결에서 낸 속성 값을 적용했고 호출자는 잠금 경로를 건너뛴다.
        공유 파일이 없거나 판정이 ``None``이면 거짓이고 호출자는 잠금 경로로 간다.
        """
        if self._shared is None:
            return False
        state = self._shared.read_snapshot(self._current_schema_state)
        if state is None:
            return False
        for name, value in state.items():
            setattr(self, name, value)
        return True

    def _require_available(self) -> None:
        if not getattr(self, "_available", False):
            raise RuntimeError(f"{type(self).__name__} is not available.")
