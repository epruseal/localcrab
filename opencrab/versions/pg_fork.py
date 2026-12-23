"""판본 fork의 PostgreSQL 대상 세대와 묶음 쓰기(#847)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from sqlalchemy import text

from opencrab.observability.error_origin import OperatorActionError
from opencrab.pack.ownership import PackNotFoundError, _pack_id_candidates
from opencrab.pack.write_gate import authorize_fork_copy
from opencrab.stores._pg_data_dir import pack_write
from opencrab.stores._pg_uow import PgUnitOfWork
from opencrab.versions import fork, pg_write
from opencrab.versions.errors import VersionWriteError


class Reservation(PgUnitOfWork):
    """예약 INSERT가 받은 세대를 복사의 모든 쓰기 작업 단위에서 확인한다."""

    def __init__(self, stores: Any, principal: Any, slug: str, source: str, title: str | None,
                 description: str | None) -> None:
        super().__init__(stores.sql._engine, schema=stores.graph._schema)
        self.stores, self.principal = stores, principal
        with pack_write(self.engine, schema=self.schema) as conn:
            pg_write.require_layout(conn, stores)
            for candidate in _pack_id_candidates(slug):
                row = conn.execute(text(
                    'INSERT INTO packs (pack_id,owner_id,visibility,title,description,forked_from,status) '
                    "VALUES (:p,:u,'private',:t,:d,:src,'creating') ON CONFLICT (pack_id) DO NOTHING "
                    'RETURNING incarnation'), {'p': candidate, 'u': principal.user_id, 't': title,
                                               'd': description, 'src': source}).fetchone()
                if row is not None:
                    self.pack, self.generation = candidate, int(row[0])
                    break
            else:
                raise RuntimeError('could not allocate a unique pack id')
        for store in (stores.graph, stores.docs, stores.vec, stores.sql):
            store._pg_uow = self

    @contextmanager
    def unit_of_work(self, *, outcome=None):
        outer = not self.active
        with super().unit_of_work(outcome=outcome, isolation='READ COMMITTED') as conn:
            if outer:
                pg_write.require_layout(conn, self.stores)
                pg_write.lock_graph(conn, self.stores.graph)
                if pg_write.incarnation(pg_write.Statements(conn), self.pack, lock=True) != self.generation:
                    raise PackNotFoundError(self.pack)
                authorize_fork_copy(self.stores.sql, self.principal, self.pack)
            yield conn

    def group(self, col: fork.Collected, group: list[str], channel: str) -> int:
        """묶음 하나를 쓴다. DB 오류는 이름만 남긴다. 원래 예외는 매개변수에 본문을 담을 수 있다."""
        try:
            with self.unit_of_work() as conn:
                conn.exec_driver_sql('SELECT last_seq FROM record_clock WHERE id=1 FOR UPDATE').one()
                return fork._write_group(pg_write.Statements(conn), col, group, self.stores, self.principal,
                                         self.pack, channel)
        except (VersionWriteError, PackNotFoundError, OperatorActionError):
            raise
        except Exception as exc:
            name = pg_write.trigger_name(exc)
            if name is not None:
                raise VersionWriteError(name, detail='a protection rule rejected the fork write') from None
            raise VersionWriteError('version_write_failed', detail=type(exc).__name__) from None

    def row(self) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(text('SELECT owner_id,forked_from,status,incarnation FROM packs WHERE pack_id=:p'),
                               {'p': self.pack}).mappings().first()
            if row is None:
                return None
            if row['incarnation'] != self.generation:
                return {'owner_id': None, 'forked_from': None, 'status': None}
            return dict(row)

    def finish(self, status: str | None) -> bool:
        """쓰기 전 실패는 예약만 지운다. 쓰기 뒤에는 해당 세대의 상태만 바꾼다."""
        stmt = 'DELETE FROM packs' if status is None else 'UPDATE packs SET status=:status,updated_at=now()'
        with pack_write(self.engine, schema=self.schema) as conn:
            pg_write.require_layout(conn, self.stores)
            return conn.execute(text(stmt + " WHERE pack_id=:p AND owner_id=:u AND incarnation=:i AND status='creating'"),
                                {'p': self.pack, 'u': self.principal.user_id, 'i': self.generation,
                                 'status': status}).rowcount == 1
