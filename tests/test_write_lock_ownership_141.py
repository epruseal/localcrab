"""
issue #141: write.lock 소유권 지도에 남은 구멍의 회귀. 스크립트에 있던 둘은 스크립트와 함께 지웠다(#1044).

각 테스트는 "잠금이 없으면 통과하지 않는다"는 검출력을 갖도록, 보호 대상
동작이 이미 write.lock 을 쥔 스레드가 있는 동안 진행되지 않고 대기함을
직접 관찰한다(스레드 기반 -- opencrab.locking.file_lock 의 프로세스 내
직렬화는 경로별 threading.RLock 을 모든 스레드가 공유하므로, 서브프로세스
없이도 실제 상호배제를 관찰할 수 있다).
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from opencrab.locking import file_lock


class _LockHolder:
    """다른 스레드가 write.lock 을 쥔 상태를 만들고 신호로 풀어 준다."""

    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.holding = threading.Event()
        self.release = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        with file_lock("write.lock", self.data_dir):
            self.holding.set()
            self.release.wait(timeout=5)

    def __enter__(self) -> _LockHolder:
        self.thread.start()
        assert self.holding.wait(timeout=5), "lock holder thread never acquired write.lock"
        return self

    def __exit__(self, *exc: object) -> None:
        self.release.set()
        self.thread.join(timeout=5)


def _assert_blocks_then_completes(target, *, poll: float = 0.3) -> None:
    """*target* (인자 없는 콜러블)을 별도 스레드에서 실행해, 호출 직후에는
    아직 끝나지 않았고(블록) 잠금 해제 후에는 끝남을 확인하는 공통 헬퍼."""
    done = threading.Event()
    error: list[BaseException] = []

    def runner() -> None:
        try:
            target()
        except BaseException as exc:  # noqa: BLE001 - 리레이즈해 테스트에서 보고
            error.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout=poll)
    assert not done.is_set(), "보호 대상 동작이 write.lock 을 기다리지 않고 곧바로 끝났다"
    return t, done, error


# ---------------------------------------------------------------------------
# 항목 2: 로컬 SQLite 스토어 3종의 스키마 부트스트랩
# ---------------------------------------------------------------------------


def test_local_graph_store_init_waits_for_write_lock(tmp_path: Path) -> None:
    from opencrab.stores.local_graph_store import LocalGraphStore

    data_dir = str(tmp_path)
    with _LockHolder(data_dir) as holder:
        t, done, error = _assert_blocks_then_completes(
            lambda: LocalGraphStore(db_path=str(tmp_path / "graph.db"))
        )
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_local_sql_doc_store_init_waits_for_write_lock(tmp_path: Path) -> None:
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    data_dir = str(tmp_path)
    with _LockHolder(data_dir) as holder:
        t, done, error = _assert_blocks_then_completes(
            lambda: LocalSQLDocStore(str(tmp_path / "doc_store.db"))
        )
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_local_sql_doc_store_fts5_backfill_runs_inside_write_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """회귀(양쪽 최종검증, codex + fable verifier, 2026-09-05): 락 획득
    실패를 잡으려던 리팩터가 FTS5 백필 ``_tx()`` 블록을 ``_bootstrap_lock()``
    바깥으로 함께 빼내, 항목 2 가 막으려던 프로세스 간 TOCTOU 를 그 백필
    경로에서만 되살렸다. ``n_fts == 0 and n_src > 0`` 인 백필이 실제로
    실행되는 순간 이 스레드가 write.lock 을 쥐고 있는지를
    ``opencrab.locking._held.locks`` 로 직접 관찰해 재발을 잡는다."""
    import contextlib
    import os
    import sqlite3

    import opencrab.locking as locking_mod
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    db_path = tmp_path / "doc_store.db"
    seed = LocalSQLDocStore(str(db_path))
    assert seed.available and seed.supports_keyword
    seed.upsert_source("s1", "hello world", {})

    # FTS 그림자 테이블만 비워 둔다(예: 과거 FTS5 미가용 빌드에서 넘어온
    # doc_sources 잔존 행) -- 다음 생성 시 n_fts == 0 and n_src > 0 인 백필
    # 분기를 강제로 태운다.
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM doc_sources_fts")
    conn.commit()
    conn.close()

    observed: dict[str, bool] = {}
    real_tx = LocalSQLDocStore._tx

    @contextlib.contextmanager
    def _tracking_tx(self, *a, **kw):
        with real_tx(self, *a, **kw) as tx_conn:
            data_dir = os.path.dirname(os.path.abspath(self._db_path))
            lock_path = locking_mod._lock_path("write.lock", data_dir)
            held = getattr(locking_mod._held, "locks", None)
            observed["write_lock_held_during_fts5_backfill"] = bool(held and lock_path in held)
            yield tx_conn

    monkeypatch.setattr(LocalSQLDocStore, "_tx", _tracking_tx)
    store = LocalSQLDocStore(str(db_path))
    assert store.available
    assert observed.get("write_lock_held_during_fts5_backfill") is True, (
        "FTS5 백필이 write.lock 없이 돌았다 -- 항목 2 의 TOCTOU 보호가 되돌아갔다"
    )


def test_sqlite_vec_store_init_waits_for_write_lock(tmp_path: Path) -> None:
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    data_dir = str(tmp_path)
    with _LockHolder(data_dir) as holder:
        t, done, error = _assert_blocks_then_completes(
            lambda: SqliteVecStore(
                db_path=str(tmp_path / "vectors.db"),
                embedding_function=lambda texts: [[0.0] * 8 for _ in texts],
                dim=8,
            )
        )
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_bootstrap_lock_is_reentrant_inside_held_write_lock(tmp_path: Path) -> None:
    """이미 같은 디렉터리의 write.lock 을 쥔 진입점(ingest 등) 안에서 스토어를
    생성해도 추가 대기 없이 곧바로 진행돼야 한다(재진입성)."""
    from opencrab.locking import write_lock
    from opencrab.stores.local_graph_store import LocalGraphStore

    data_dir = str(tmp_path)
    with write_lock(data_dir):
        store = LocalGraphStore(db_path=str(tmp_path / "graph.db"))
    assert store._available in (True, False)  # 데드락 없이 여기 도달하면 성공


# ---------------------------------------------------------------------------
# 항목 2 (SQLStore 어댑터) + 항목 6 (execution/_sql.py)
# ---------------------------------------------------------------------------


def test_sql_store_sqlite_create_tables_waits_for_write_lock(tmp_path: Path) -> None:
    from opencrab.stores.sql_store import SQLStore

    db_path = tmp_path / "opencrab.db"
    with _LockHolder(str(tmp_path)) as holder:
        t, done, error = _assert_blocks_then_completes(
            lambda: SQLStore(url=f"sqlite:///{db_path}")
        )
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_write_lock_for_store_is_noop_for_postgres_and_memory() -> None:
    import contextlib

    from opencrab.stores.sql_store import write_lock_for_store

    class _Fake:
        def __init__(self, url: str, is_sqlite: bool) -> None:
            self._url = url
            self._is_sqlite = is_sqlite

    pg = _Fake("postgresql://user@host/db", is_sqlite=False)
    mem = _Fake("sqlite:///:memory:", is_sqlite=True)
    assert isinstance(write_lock_for_store(pg), contextlib.nullcontext)
    assert isinstance(write_lock_for_store(mem), contextlib.nullcontext)


def test_write_lock_for_store_is_noop_for_magicmock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """issue #329: MagicMock 이 스토어인 척 통과해도 CWD 에 아무것도 쓰지
    않는다.

    unittest.mock.MagicMock 은 getattr(mock, "_is_sqlite", False) 를
    truthy 한 MagicMock 으로, mock._url 도 자동 생성된 MagicMock 으로
    돌려준다. 이전 코드는 그 MagicMock 을 make_url() 에 그대로 넘겼고,
    os.fspath() 의 기본 __fspath__ 폴백이 "MagicMock/<mock repr>/<id>"
    형태의 문자열을 만들어 os.path.abspath() 가 이를 CWD 기준 실경로로
    바꿔치기했다. own_file=False(write_lock, 공유 write.lock)와
    own_file=True(file_lock, 이슈에서 실제 관측된
    billing._url.database/<id>.lock 경로) 두 분기 모두 nullcontext 를
    돌려주고, 반환된 컨텍스트에 실제로 진입해도 MagicMock/ 디렉터리가
    생기지 않아야 한다.
    """
    import contextlib
    from unittest.mock import MagicMock

    from opencrab.stores.sql_store import write_lock_for_store

    monkeypatch.chdir(tmp_path)
    mock_store = MagicMock(name="billing")

    for own_file in (False, True):
        ctx = write_lock_for_store(mock_store, own_file=own_file)
        assert isinstance(ctx, contextlib.nullcontext)
        with ctx:
            pass

    assert list(tmp_path.iterdir()) == []


def test_write_lock_for_store_parses_sqlalchemy_url_variants(tmp_path: Path) -> None:
    """removeprefix 수동 파싱이 아니라 make_url 을 쓰므로 쿼리스트링이 붙은
    URL 도 올바른 파일 경로를 뽑아낸다(설계 검증 R1 지적 반영)."""
    from opencrab.stores.sql_store import write_lock_for_store

    class _Fake:
        def __init__(self, url: str) -> None:
            self._url = url
            self._is_sqlite = True

    db_path = tmp_path / "sub" / "opencrab.db"
    fake = _Fake(f"sqlite+pysqlite:///{db_path}?timeout=5")
    with _LockHolder(str(db_path.parent)) as holder:
        t, done, error = _assert_blocks_then_completes(lambda: write_lock_for_store(fake).__enter__())
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_ensure_tables_waits_for_write_lock(tmp_path: Path) -> None:
    from opencrab.execution._sql import ensure_tables
    from opencrab.stores.sql_store import SQLStore

    db_path = tmp_path / "opencrab.db"
    store = SQLStore(url=f"sqlite:///{db_path}")
    assert store.available
    ddl = ["CREATE TABLE IF NOT EXISTS _t141_probe (id INTEGER PRIMARY KEY)"]
    with _LockHolder(str(tmp_path)) as holder:
        t, done, error = _assert_blocks_then_completes(lambda: ensure_tables(store, ddl, ddl))
        holder.release.set()
        t.join(timeout=5)
    assert done.is_set()
    assert not error, error


def test_ensure_tables_own_file_lock_does_not_wait_for_write_lock(tmp_path: Path) -> None:
    """codex PR #323 리뷰(R3): billing.db 는 opencrab.db 와 같은 디렉터리에
    있다. own_file_lock=True(BillingHooks 경로)는 디렉터리 공유 write.lock
    이 아니라 자신의 db 파일에 스코프된 락을 써야 하므로, 그 디렉터리의
    write.lock 이 이미 잡혀 있어도 즉시 끝나야 한다(#105 의 격리 보존)."""
    from opencrab.execution._sql import ensure_tables
    from opencrab.stores.sql_store import SQLStore

    db_path = tmp_path / "billing.db"
    store = SQLStore(url=f"sqlite:///{db_path}", create_tables=False)
    assert store.available
    ddl = ["CREATE TABLE IF NOT EXISTS _t141_billing_probe (id INTEGER PRIMARY KEY)"]
    with _LockHolder(str(tmp_path)):
        done = threading.Event()
        error: list[BaseException] = []

        def runner() -> None:
            try:
                ensure_tables(store, ddl, ddl, own_file_lock=True)
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        t.join(timeout=3)
        assert done.is_set(), (
            "own_file_lock=True 가 디렉터리 공유 write.lock 을 여전히 기다렸다"
            " -- billing.db 격리가 되돌아갔다"
        )
    assert not error, error


def test_ensure_tables_own_file_lock_serializes_same_file(tmp_path: Path) -> None:
    """own_file_lock=True 가 write.lock 과 분리됐어도, 같은 db 파일을 놓고
    경합하는 두 호출은 여전히 직렬화돼야 한다(항목 6 의 원래 경합 방지 의도
    보존 -- 두 프로세스가 같은 billing.db 에 동시에 CREATE TABLE 하는 상황)."""
    from opencrab.execution._sql import ensure_tables
    from opencrab.locking import file_lock
    from opencrab.stores.sql_store import SQLStore

    db_path = tmp_path / "billing.db"
    store = SQLStore(url=f"sqlite:///{db_path}", create_tables=False)
    assert store.available
    ddl = ["CREATE TABLE IF NOT EXISTS _t141_billing_probe (id INTEGER PRIMARY KEY)"]

    holding = threading.Event()
    release = threading.Event()

    def hold_own_file_lock() -> None:
        with file_lock(f"{db_path.name}.lock", str(tmp_path)):
            holding.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_own_file_lock, daemon=True)
    holder.start()
    assert holding.wait(timeout=5), "락 보유 스레드가 파일 스코프 락을 못 잡았다"

    done = threading.Event()
    error: list[BaseException] = []

    def runner() -> None:
        try:
            ensure_tables(store, ddl, ddl, own_file_lock=True)
        except BaseException as exc:  # noqa: BLE001
            error.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout=0.3)
    assert not done.is_set(), "같은 db 파일을 놓고 경합하는데도 대기하지 않고 끝났다"
    release.set()
    t.join(timeout=5)
    holder.join(timeout=5)
    assert done.is_set()
    assert not error, error


# ---------------------------------------------------------------------------
# 항목 1: crabharness apply_promotion_package
# ---------------------------------------------------------------------------


def test_apply_promotion_package_holds_write_lock_across_live_write(tmp_path, monkeypatch) -> None:
    """스토어 생성부터 노드/엣지 쓰기까지 write.lock 안에서 돎을, 그 구간
    동안 (재진입이 아닌) 별도 스레드가 같은 디렉터리의 write.lock 을 얻을 수
    없음으로 확인한다. auth/pack 해석 등 무관한 의존은 모두 가짜로 바꿔
    이 테스트가 오직 잠금 구조만 검증하게 한다.

    apply_promotion_package 는 opencrab 컴포넌트를 함수 몸체 안에서
    ``from opencrab.X import Y`` 로 매 호출마다 새로 임포트하므로,
    ``crabharness.apply`` 모듈 자체의 속성이 아니라 각 원본 모듈(factory,
    builder, auth, config, pack.ownership)의 속성을 패치해야 실제로 적용
    된다.

    ``crabharness`` 는 opencrab 과 별개 배포 패키지다. 그 임포트 경로는
    ``tests/conftest.py`` 가 마련한다.
    """
    import json

    from crabharness.apply import apply_promotion_package

    import opencrab.auth as auth_mod
    import opencrab.config as config_mod
    import opencrab.ontology.builder as builder_mod
    import opencrab.pack.ownership as ownership_mod
    import opencrab.stores.factory as factory_mod


    package_path = tmp_path / "package.json"
    package_path.write_text(
        json.dumps({"package_id": "pkg-141", "mission_id": "m1", "run_id": "r1", "nodes": [], "edges": []}),
        encoding="utf-8",
    )

    lock_held_during_construction = threading.Event()
    checked = threading.Event()

    class _FakeSettings:
        local_data_dir = str(tmp_path)
        # B11: 적용 함수가 단일 모드 여부를 읽는다. 실제 Settings의 기본값과 같다.
        single_sqlite_file = ""
        # 잠금 획득이 대기 시간을 읽는다(#683). 실제 Settings의 기본값과 같다.
        write_lock_timeout = config_mod.Settings.model_fields["write_lock_timeout"].default

    def fake_make_graph_store(settings):
        # 별도 스레드에서 같은 디렉터리 write.lock 을 즉시(0.05s 타임아웃)
        # 얻으려 시도한다. file_lock 의 프로세스 내 직렬화는 경로별
        # threading.RLock 을 스레드 구분 없이 공유하므로, 호출 스레드(테스트
        # 대상 코드)가 이미 그 락을 쥐고 있으면 별도 스레드는 얻지 못하고
        # TimeoutError -- 안 쥐고 있으면 곧바로 성공해 버린다.
        def probe() -> None:
            try:
                with file_lock("write.lock", str(tmp_path), timeout=0.05):
                    lock_held_during_construction.clear()
            except TimeoutError:
                lock_held_during_construction.set()
            finally:
                checked.set()

        p = threading.Thread(target=probe, daemon=True)
        p.start()
        p.join(timeout=2)
        return object()

    class _FakeBuilder:
        def __init__(self, **kwargs) -> None:
            pass

    monkeypatch.setattr(config_mod, "Settings", lambda: _FakeSettings())
    monkeypatch.setattr(factory_mod, "make_graph_store", fake_make_graph_store)
    monkeypatch.setattr(factory_mod, "make_doc_store", lambda settings: object())
    monkeypatch.setattr(factory_mod, "make_sql_store", lambda settings: object())
    monkeypatch.setattr(factory_mod, "make_billing_sql_store", lambda settings, sql: object())
    monkeypatch.setattr(builder_mod, "OntologyBuilder", _FakeBuilder)
    monkeypatch.setattr(auth_mod, "current_principal", lambda: "test-principal")
    monkeypatch.setattr(ownership_mod, "resolve_write_pack", lambda sql, principal, pack_id: "pack-1")

    apply_promotion_package(str(package_path))
    assert checked.is_set(), "락 점검 프로브가 실행되지 않았다"
    assert lock_held_during_construction.is_set(), (
        "apply_promotion_package 이 스토어 생성 시점에 write.lock 을 쥐고 있지 않다"
    )
