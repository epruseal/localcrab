"""PostgreSQL 논리 쓰기의 연결과 저장점을 관리한다."""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Iterator
from typing import Any

from opencrab.stores._pg_data_dir import pack_write
from opencrab.stores._single_file import RollbackOnlyError

logger = logging.getLogger(__name__)


def common_pg_uow(*stores: Any) -> PgUnitOfWork | None:
    """모든 저장소가 동일한 명시적 PG 작업 단위를 쓰는지 확인한다."""
    units = [getattr(store, "_pg_uow", None) for store in stores]
    actual = [unit for unit in units if isinstance(unit, PgUnitOfWork)]
    if not actual:
        return None
    if any(unit is not actual[0] for unit in units):
        raise RuntimeError("stores do not share the same PostgreSQL unit of work")
    return actual[0]


def lock_graph(conn: Any, graph: Any) -> None:
    """그래프 쓰기의 전역 잠금을 트랜잭션이 끝날 때까지 잡는다."""
    from sqlalchemy import text

    conn.execute(text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
                 {"namespace": graph.GRAPH_WRITE_NAMESPACE, "key": graph.GRAPH_WRITE_KEY})


class PgUnitOfWork:
    """한 엔진에서 스레드별 외부 트랜잭션을 관리한다."""

    def __init__(self, engine: Any, *, schema: str | None = None) -> None:
        """``schema``는 묶을 그래프와 문서 저장소의 스키마다. 데이터 디렉터리의 대조가 쓴다(#947)."""
        self.engine, self.schema = engine, schema
        self._state = threading.local()

    @property
    def active(self) -> bool:
        return getattr(self._state, "connection", None) is not None

    def mark_rollback_only(self) -> None:
        if not self.active:
            raise RuntimeError("PostgreSQL unit of work is not active")
        self._state.rollback_only = True

    def lock_pack(self, pack_id: str, *, graph: Any = None) -> None:
        """팩 내용 쓰기의 잠금을 정한 순서로 잡는다(#504).

        순서는 그래프 쓰기 잠금, 팩 행, 나머지 행이다. 쓰기의 끝에서 팩 행의 시각을 바꾸므로 팩 행을 다른
        행보다 먼저 잡는다. ``graph``는 그래프에 쓰거나 그래프의 소유를 확인하고 쓰는(#1345) 단위만 준다. 주지
        않은 단위는 그 뒤로 그래프 잠금을 기다리지 않는다.
        """
        from sqlalchemy import text

        if not self.active:
            raise RuntimeError("PostgreSQL unit of work is not active")
        conn = self._state.connection
        if graph is not None:
            lock_graph(conn, graph)
        conn.execute(text("SELECT 1 FROM packs WHERE pack_id = :pid FOR NO KEY UPDATE"), {"pid": pack_id})

    def after_commit(self, callback: Callable[[], None]) -> None:
        if not self.active:
            raise RuntimeError("PostgreSQL unit of work is not active")
        self._state.after_commit.append(callback)

    @contextlib.contextmanager
    def _begin(self, isolation: str | None, read_only: bool) -> Iterator[Any]:
        if not read_only:
            with pack_write(self.engine, schema=self.schema, isolation=isolation) as conn:
                yield conn
            return
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"SET TRANSACTION ISOLATION LEVEL {isolation or 'READ COMMITTED'}, READ ONLY")
            yield conn

    @contextlib.contextmanager
    def unit_of_work(self, *, outcome: dict | None = None, isolation: str | None = None,
                     read_only: bool = False) -> Iterator[Any]:
        """바깥 트랜잭션을 연다. 이미 열려 있으면 그 연결을 쓰고 나머지 인자는 보지 않는다.

        쓰는 단위는 데이터 디렉터리를 한 번 대조한다(#947). ``read_only``는 아무것도 바꾸지 않는 미리보기이고
        대조하지 않는다. ``isolation``은 첫 문장으로 정할 격리 수준이다.
        """
        if self.active:
            try:
                yield self._state.connection
            except BaseException:
                self.mark_rollback_only()
                raise
            return
        body_error = None
        try:
            with self._begin(isolation, read_only) as conn:
                self._state.connection = conn
                self._state.rollback_only = False
                self._state.after_commit = []
                try:
                    yield conn
                    if self._state.rollback_only:
                        raise RollbackOnlyError("PostgreSQL unit of work is rollback-only")
                    callbacks = self._state.after_commit
                except BaseException as exc:
                    body_error = exc
                    raise
                finally:
                    del self._state.connection
                    del self._state.rollback_only
                    del self._state.after_commit
        except BaseException as exc:
            if outcome is not None and body_error is not None and exc is body_error:
                outcome["state"] = "rolled_back"
            raise
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("PgUnitOfWork: post-commit callback failed")

    @contextlib.contextmanager
    def connection(self, *, write: bool = False) -> Iterator[Any]:
        if self.active:
            conn = self._state.connection
            if write:
                try:
                    nested = conn.begin_nested()
                except BaseException:
                    self.mark_rollback_only()
                    raise
                try:
                    yield conn
                except BaseException:
                    try:
                        nested.rollback()
                    except BaseException:
                        self.mark_rollback_only()
                        raise
                    raise
                try:
                    nested.commit()
                except BaseException:
                    self.mark_rollback_only()
                    raise
            else:
                yield conn
        else:
            manager = pack_write(self.engine, schema=self.schema) if write else self.engine.connect()
            with manager as conn:
                yield conn
