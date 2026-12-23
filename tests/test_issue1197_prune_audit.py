"""옛 감사 행의 정리 명령 (#1197).

- 노드와 엣지마다 남은 행만 시각으로 골라 지운다. 질의와 사용량의 기록은 남는다.
- 기본은 읽기 전용이다. ``--apply``는 묶음마다 커밋하고 그 사이에 쓰기 잠금을 놓는다.
- 끊기면 커밋한 묶음까지 지워지고, 다시 부르면 남은 행부터 지운다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner

from opencrab.locking import file_lock
from opencrab.pack import audit_prune
from opencrab.stores._sql_doc_base import DOCUMENT_INDEXES, PRUNABLE_AUDIT_EVENTS
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_pg_env import PG_URL
from tests.test_issue1033_incoming_edge_index import root as root  # noqa: PLC0414  (고정물이다)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

BEFORE = datetime(2001, 6, 1, tzinfo=UTC)
PAUSE = audit_prune.PAUSE  # 고정물이 0으로 바꾸기 전의 값
KEPT = ("query", "api_meter", "ingest", "pack_load_start", "pack_load_end")


class _Store:
    """명령이 환경 변수로 찾는 저장소 하나. 다른 시험의 행과 섞이지 않게 2001년의 시각만 쓴다."""

    def __init__(self, layout, folder=None):
        self.layout, self.folder = layout, folder

    @contextlib.contextmanager
    def docs(self):
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_doc_store

        store = make_doc_store(get_settings())
        try:
            yield store
        finally:
            store.close()

    def seed(self, old=7):
        """종류마다 옛 행 ``old``개(시각이 셋씩 같다), 기준 시각의 행 하나와 그 뒤의 행 하나."""
        with self.docs() as store:
            for event in (*PRUNABLE_AUDIT_EVENTS, *KEPT):
                for n in range(old):
                    store.log_event(event, "u1", {"n": n}, BEFORE - timedelta(days=30 - n // 3))
                store.log_event(event, "u1", {"n": "at"}, BEFORE)
                store.log_event(event, "u1", {"n": "after"}, BEFORE + timedelta(microseconds=1))

    def rows(self):
        with self.docs() as store:
            return sorted((row["event_type"], str(row["details"]["n"])) for row in store.get_audit_log(limit=100_000)
                          if str(row["timestamp"]).startswith("2001"))

    def usage(self):
        with self.docs() as store:
            return [store.count_audit_events("u1", event) for event in KEPT]

    def run(self, *args, code=0, before=BEFORE.isoformat()):
        from opencrab.cli import main

        result = CliRunner().invoke(main, ["packs", "prune-audit", "--before", before, *args])
        assert result.exit_code == code, result.output
        return json.loads(result.stdout.strip().splitlines()[-1]) if code < 2 else result.output


@pytest.fixture(params=["five", "single", pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="no PG"))])
def store(request, tmp_path, monkeypatch):
    from opencrab.config import get_settings

    monkeypatch.setattr(audit_prune, "PAUSE", 0)
    if request.param == "single":
        folder = request.getfixturevalue("root").root
    else:
        folder = tmp_path / "data"
        folder.mkdir()
        monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
        monkeypatch.setenv("LOCAL_DATA_DIR", str(folder))
        monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
        monkeypatch.delenv("STORAGE_MODE", raising=False)
        if request.param == "pg":
            monkeypatch.setenv("STORAGE_MODE", "pg")
            monkeypatch.setenv("POSTGRES_URL", PG_URL)
        else:
            LocalSQLDocStore(str(folder / "doc_store.db")).close()
    get_settings.cache_clear()
    try:
        yield _Store(request.param, folder)
    finally:
        if request.param == "pg":
            _pg("DELETE FROM public.audit_log WHERE timestamp < '2002-01-01'")
        get_settings.cache_clear()


def _pg(sql):
    from sqlalchemy import create_engine, text

    engine = create_engine(PG_URL)
    try:
        with engine.begin() as conn:
            got = conn.execute(text(sql))
            return got.fetchall() if got.returns_rows else None
    finally:
        engine.dispose()


def test_the_plan_counts_and_changes_nothing(store):
    store.seed()
    before = store.rows()
    got = store.run()
    assert (got["mode"], got["rows"], got["before"]) == ("plan", 14, BEFORE.isoformat())
    assert list(got["events"]) == ["node_upsert", "edge_upsert"]
    for event in got["events"].values():
        assert (event["rows"], event["oldest"][:10], event["newest"][:10]) == (7, "2001-05-02", "2001-05-04")
        assert 7 * 200 < event["approx_bytes"] < 7 * 400
    assert got["approx_bytes"] == sum(event["approx_bytes"] for event in got["events"].values())
    assert "백업" in got["notes"][0] and "VACUUM" in got["notes"][1]
    assert store.rows() == before


@pytest.mark.parametrize("batch", [1, 3, 7, 14, 1000])
def test_apply_deletes_only_the_old_rows_of_the_two_events(store, monkeypatch, batch):
    monkeypatch.setattr(audit_prune, "BATCH", batch)
    store.seed()
    before, usage = store.rows(), store.usage()
    got = store.run("--apply")
    assert (got["mode"], got["deleted"]) == ("apply", 14) and got["notes"] == list(audit_prune.NOTES)
    assert store.rows() == [row for row in before if row[0] in KEPT or row[1] in ("at", "after")]
    assert store.usage() == usage == [9] * len(KEPT)
    assert store.run()["rows"] == store.run("--apply")["deleted"] == 0


@pytest.mark.parametrize("error", [RuntimeError("injected"), KeyboardInterrupt()])
def test_a_stopped_run_keeps_its_batches_and_the_next_one_goes_on(store, monkeypatch, error):
    monkeypatch.setattr(audit_prune, "BATCH", 4)
    store.seed()
    with store.docs() as docs:
        kind = type(docs)
    real, calls = kind.delete_audit_rows, []

    def stop(self, ids):
        calls.append(len(ids))
        if len(calls) == 3:
            raise error
        return real(self, ids)

    monkeypatch.setattr(kind, "delete_audit_rows", stop)
    got = store.run("--apply", code=1)
    assert got["deleted"] == 8 and got["error"] in ("injected", "KeyboardInterrupt") and "다시" in got["next"]
    monkeypatch.setattr(kind, "delete_audit_rows", real)
    assert store.run()["rows"] == 6
    assert store.run("--apply")["deleted"] == 6


def test_a_batch_that_fails_is_rolled_back(store, monkeypatch):
    """지운 뒤 커밋 앞에서 실패하면 그 묶음은 그대로다."""
    if store.layout == "pg":
        pytest.skip("SQLite의 두 쓰기 단위를 본다")
    store.seed()
    before = store.rows()
    with store.docs() as docs:
        conn = docs._conn
        conn.execute("CREATE TRIGGER stop_it AFTER DELETE ON audit_log WHEN old.event_type = 'edge_upsert' "
                     "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
    assert store.run("--apply", code=1)["deleted"] == 0
    assert store.rows() == before


def test_the_store_does_not_delete_another_event(store):
    store.seed()
    with store.docs() as docs:
        rows = [row for row in docs.get_audit_log(limit=100_000) if str(row["timestamp"]).startswith("2001")]
        assert docs.delete_audit_rows([row["event_id"] for row in rows if row["event_type"] in KEPT]) == 0
        assert docs.delete_audit_rows([]) == 0
    assert len(store.rows()) == len(rows)


@pytest.mark.parametrize("store", ["five", "single"], indirect=True)
def test_other_writers_get_the_lock_between_the_batches(store, monkeypatch):
    monkeypatch.setattr(audit_prune, "BATCH", 5)
    monkeypatch.setattr(audit_prune, "PAUSE", 0.15)
    store.seed()
    free, paused = [], []

    def lock_is_free():
        def other():
            try:
                with file_lock("write.lock", str(store.folder), timeout=0.1):
                    free.append(True)
            except TimeoutError:
                free.append(False)

        thread = threading.Thread(target=other)
        thread.start()
        thread.join(30)
        return free.pop()

    real_delete, real_read = LocalSQLDocStore._audit_delete, LocalSQLDocStore.prunable_audit_rows
    held = []

    def deleting(self, ids):  # 잠금과 트랜잭션 안에서 불린다.
        held.append(not lock_is_free())
        return real_delete(self, ids)

    def reading(self, *args):
        held.append(lock_is_free())
        return real_read(self, *args)

    def pausing(seconds):
        paused.append((seconds, lock_is_free()))

    monkeypatch.setattr(LocalSQLDocStore, "_audit_delete", deleting)
    monkeypatch.setattr(LocalSQLDocStore, "prunable_audit_rows", reading)
    monkeypatch.setattr(audit_prune.time, "sleep", pausing)
    assert store.run("--apply")["deleted"] == 14
    assert held == [True] * 6 and [row for row in paused if row[0] == 0.15] == [(0.15, True)] * 2
    assert PAUSE > 0.1  # 기다리는 쓰기는 0.1초마다 다시 시도한다.


@pytest.mark.parametrize("store", ["five", "single"], indirect=True)
def test_a_busy_lock_ends_the_command(store, monkeypatch):
    from opencrab.config import get_settings

    store.seed()
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.2")
    get_settings.cache_clear()
    before = store.rows()
    with _Holder(str(store.folder)) as holder:
        assert store.run()["rows"] == 14  # 계획은 기다리지 않는다.
        got = store.run("--apply", code=1)
        assert got["deleted"] == 0 and got["error"]
        assert holder.alive()
    assert store.rows() == before


@pytest.mark.parametrize("store", ["five", "single"], indirect=True)
def test_a_batch_reads_by_time_without_a_sort(store):
    seen = []
    with store.docs() as docs:
        real = docs._fetch_all
        docs._fetch_all = lambda sql, params: seen.append((sql, params)) or real(sql, params)
        assert docs.prunable_audit_rows(BEFORE, None, 5) == []
        docs.prunable_audit_rows(BEFORE, "2001", 5)
        for analyze in (False, True):
            if analyze:
                store.seed(300)
                docs._conn.execute("ANALYZE")
            for sql, params in seen:
                plan = [row[-1] for row in docs._conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
                assert len(plan) == 1 and "USING INDEX idx_audit_ts (" in plan[0], plan


@pytest.mark.parametrize("subject_index", [False, True])
def test_the_size_is_near_the_pages_that_become_empty(tmp_path, monkeypatch, subject_index):
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setattr(audit_prune, "PAUSE", 0)
    get_settings.cache_clear()
    path = tmp_path / "doc_store.db"
    store = LocalSQLDocStore(str(path))
    if not subject_index:
        store.set_document_indexes([index.name for index in DOCUMENT_INDEXES], False)
    store.close()
    import uuid

    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executemany("INSERT INTO audit_log VALUES (?, 'node_upsert', ?, ?, ?)", [
            (str(uuid.uuid4()), str(uuid.UUID(int=7)), json.dumps({"space": "concept", "node_id": f"node-{n}"}),
             (BEFORE - timedelta(seconds=20_000 - n, microseconds=1)).isoformat()) for n in range(20_000)])
        conn.commit()
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        empty = conn.execute("PRAGMA freelist_count").fetchone()[0]
        whole = path.stat().st_size
        try:
            told = audit_prune.plan(get_settings(), BEFORE)["approx_bytes"]
            assert list(audit_prune.prune(get_settings(), BEFORE)) == [1000 * n for n in range(1, 21)]
        finally:
            get_settings.cache_clear()
        freed = (conn.execute("PRAGMA freelist_count").fetchone()[0] - empty) * size
    assert 0.9 < told / freed < 1.1, (told, freed)
    assert path.stat().st_size >= whole  # 파일은 줄지 않는다.


@pytest.mark.parametrize("before", ["2999-01-01", "어제", "2001-13-01", ""])
def test_a_time_that_is_not_past_is_refused(store, before):
    store.seed()
    rows = store.rows()
    assert "--before" in store.run("--apply", code=2, before=before)
    assert store.rows() == rows


def test_a_time_without_a_zone_is_utc():
    now = datetime(2001, 6, 1, 0, 0, tzinfo=UTC)
    assert audit_prune.parse_before("2001-06-01", now) == audit_prune.parse_before("2001-06-01T09:00:00+09:00", now) == now
    with pytest.raises(ValueError):
        audit_prune.parse_before("2001-06-01T00:00:01", now)


@pytest.mark.parametrize("apply", [(), ("--apply",)])
def test_a_missing_store_or_table_is_refused(tmp_path, monkeypatch, apply):
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    get_settings.cache_clear()
    path = tmp_path / "data" / "doc_store.db"
    store = _Store("five", tmp_path / "data")
    try:
        assert store.run(*apply, code=1)["error"] == "store_not_found"
        assert not path.exists()
        path.parent.mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE other (x)")
        assert json.loads(store.run(*apply, code=2))["error"] == "unsupported_layout"
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [("other",)]
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("store", [pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="no PG"))],
                         indirect=True)
def test_the_plan_does_not_create_the_postgresql_table(store):
    _pg("DROP TABLE IF EXISTS public.audit_log")
    try:
        assert json.loads(store.run(code=2))["error"] == "unsupported_layout"
        assert _pg("SELECT to_regclass('public.audit_log')") == [(None,)]
    finally:
        with store.docs():
            pass
