"""옛 감사 행의 정리 명령 (#1197).

- 노드와 엣지마다 남은 행만 시각으로 골라 지운다. 질의와 사용량의 기록은 남는다.
- 기본은 읽기 전용이다. ``--apply``는 묶음마다 커밋하고 그 사이에 쓰기 잠금을 놓는다.
- 끊기면 커밋한 묶음까지 지워지고, 다시 부르면 남은 행부터 지운다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner

from opencrab.locking import file_lock
from opencrab.pack import audit_prune
from opencrab.stores._sql_doc_base import DOCUMENT_INDEXES
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._cli_run_log import BROKEN, events_for, run_cli
from tests._version_pg_env import PG_URL
from tests.test_issue1033_incoming_edge_index import root as root  # noqa: PLC0414  (고정물이다)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

BEFORE = datetime(2001, 6, 1, tzinfo=UTC)
PAUSE = audit_prune.PAUSE  # 고정물이 0으로 바꾸기 전의 값
KEPT = ("query", "api_meter", "ingest", "pack_load_start", "pack_load_end", "pack_load_blocked")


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
            for event in (*audit_prune.EVENTS, *KEPT):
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
        return json.loads(result.stdout) if code < 2 else result.stdout or result.stderr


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
    assert "run_id" not in got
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
    assert store.run()["rows"] == 0
    again = store.run("--apply")
    assert again["deleted"] == 0
    assert got["run_id"] and again["run_id"] and got["run_id"] != again["run_id"]


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("error", [RuntimeError("injected"), KeyboardInterrupt()])
def test_a_stopped_run_keeps_its_batches_and_the_next_one_goes_on(store, monkeypatch, error, committed):
    monkeypatch.setattr(audit_prune, "BATCH", 4)
    store.seed()
    real, calls = audit_prune._AuditTable.delete_rows, []

    def stop(self, before, ids):
        calls.append(len(ids))
        if len(calls) < 3:
            return real(self, before, ids)
        if committed:
            real(self, before, ids)
        raise error

    monkeypatch.setattr(audit_prune._AuditTable, "delete_rows", stop)
    got = store.run("--apply", code=1)
    assert got["deleted"] == 8 and got["error"] in ("injected", "KeyboardInterrupt")
    assert "다시" in got["next"] and "빠졌을 수" in got["next"]  # 커밋 뒤에 끊긴 묶음은 수에 없다.
    monkeypatch.setattr(audit_prune._AuditTable, "delete_rows", real)
    left = 2 if committed else 6
    assert store.run()["rows"] == left
    resumed = store.run("--apply")
    assert resumed["deleted"] == left and resumed["run_id"] != got["run_id"]


def _sql(store, *statements):
    """저장소에 직접 실행하고 마지막 문장의 행을 낸다."""
    if store.layout == "pg":
        return [_pg(sql) for sql in statements][-1]
    path = store.folder / ("single.db" if store.layout == "single" else "doc_store.db")
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        return [conn.execute(sql).fetchall() for sql in statements][-1]


def test_a_table_with_a_trigger_is_refused(store):
    """트리거는 지우는 행에 딸려 다른 행을 지우거나 삭제를 막을 수 있다. 제품은 만들지 않는다."""
    store.seed()
    before = store.rows()
    if store.layout == "pg":
        make = ("CREATE FUNCTION public.t1197() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'",
                "CREATE TRIGGER t1197 BEFORE DELETE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.t1197()")
        drop = ("DROP FUNCTION public.t1197() CASCADE",)
    else:
        make = ("CREATE TRIGGER t1197 AFTER DELETE ON audit_log BEGIN DELETE FROM audit_log WHERE event_type = 'query'; END",)
        drop = ("DROP TRIGGER t1197",)
    _sql(store, *make)
    try:
        for args in ((), ("--apply",)):
            assert store.run(*args, code=1)["error"] == "unexpected_trigger"
    finally:
        _sql(store, *drop)
    assert store.rows() == before


def test_only_the_rows_that_still_match_are_deleted(store):
    """고른 뒤 다른 종류이거나 기준 뒤의 행이 된 키는 지우지 않는다."""
    from opencrab.config import get_settings

    store.seed()
    before = store.rows()
    with store.docs() as docs:
        rows = [row for row in docs.get_audit_log(limit=100_000) if str(row["timestamp"]).startswith("2001")]
    ids = [row["event_id"] for row in rows if row["event_type"] in KEPT or row["details"]["n"] in ("at", "after")]
    with audit_prune._open(get_settings(), "rw") as table:
        assert table.delete_rows(BEFORE, ids) == table.delete_rows(BEFORE, []) == 0
    assert store.rows() == before


@pytest.mark.parametrize("store", ["five", "single"], indirect=True)
def test_a_time_in_another_form_is_left_alone(store):
    """SQLite는 시각을 글자로 견준다. 다른 도구가 넣은 표기는 기준보다 늦어도 앞서 보일 수 있다."""
    with store.docs() as docs:
        docs.log_event("node_upsert", "u1", {"n": "whole second"}, BEFORE - timedelta(seconds=1))
        docs.log_event("node_upsert", "u1", {"n": "fraction"}, BEFORE - timedelta(microseconds=1))
    odd = ("2001-05-31T23:00:00-03:00", "2001-05-31T19:00:00-05:00", "2001-05-31 23:00:00+00:00", "2001-05-31T23:00:00Z",
           "2001-05-31T23:00:00", "2001-06-01")
    _sql(store, *(f"INSERT INTO audit_log VALUES ('odd{n}', 'node_upsert', 'u1', '{{\"n\": \"odd\"}}', '{at}')"
                  for n, at in enumerate(odd)))
    assert store.run()["rows"] == store.run("--apply")["deleted"] == 2
    assert store.rows() == [("node_upsert", "odd")] * len(odd)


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

    real_lock, real_read, seen = audit_prune.write_lock, audit_prune._AuditTable.oldest, []

    @contextlib.contextmanager
    def watched(*args, **kwargs):
        with real_lock(*args, **kwargs):
            yield  # 지우는 문장이 끝난 뒤다.
            seen.append(("delete", lock_is_free()))

    def reading(self, *args):
        seen.append(("read", lock_is_free()))
        return real_read(self, *args)

    monkeypatch.setattr(audit_prune, "write_lock", watched)
    monkeypatch.setattr(audit_prune._AuditTable, "oldest", reading)
    monkeypatch.setattr(audit_prune.time, "sleep", lambda seconds: paused.append((seconds, lock_is_free())))
    assert store.run("--apply")["deleted"] == 14
    assert seen == [("read", True), ("delete", False)] * 3
    assert [row for row in paused if row[0] == 0.15] == [(0.15, True)] * 2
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
    from opencrab.config import get_settings

    for analyze in (False, True):
        if analyze:
            store.seed(300)
            _sql(store, "ANALYZE")
        with audit_prune._open(get_settings(), "ro") as table:
            plans = []
            explain = dataclasses.replace(table, read=lambda sql, params, read=table.read: plans.append(
                [row[-1] for row in read(f"EXPLAIN QUERY PLAN {sql}", params)]) or [])
            explain.oldest(BEFORE, None)
            explain.oldest(BEFORE, "2001")
        assert len(plans) == 2
        for plan in plans:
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


@pytest.mark.parametrize("apply", [(), ("--apply",)])
def test_the_command_makes_no_table(store, apply):
    """감사 표만 있는 저장소에서 다른 표와 색인을 만들지 않는다."""
    names = ("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'"
             if store.layout == "pg" else "SELECT count(*) FROM sqlite_master")
    if store.layout == "single":
        pytest.skip("표가 없는 단일 파일은 결속 확인이 거부한다")
    drop = ("DROP TABLE IF EXISTS public.doc_nodes", "DROP TABLE IF EXISTS public.audit_log") if store.layout == "pg" else (
        "DROP TABLE doc_nodes", "DROP INDEX idx_audit_ts")
    store.seed()
    _sql(store, *drop)
    try:
        before = _sql(store, names)
        got = store.run(*apply, code=2 if store.layout == "pg" else 0)
        assert _sql(store, names) == before
        if store.layout == "pg":
            assert json.loads(got)["error"] == "unsupported_layout"
        else:
            assert got.get("deleted", got.get("rows")) == 14
    finally:
        with store.docs():
            pass


@pytest.mark.parametrize("apply", [(), ("--apply",)])
def test_a_postgresql_mode_with_a_sqlite_url_makes_no_file(tmp_path, monkeypatch, apply):
    from opencrab.config import get_settings

    path = tmp_path / "typo.db"
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "pg")
    monkeypatch.setenv("POSTGRES_URL", f"sqlite:///{path}")
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    try:
        assert json.loads(_Store("pg").run(*apply, code=2))["error"] == "unsupported_backend"
        assert not path.exists()
    finally:
        get_settings.cache_clear()


_PRUNE = ("packs", "prune-audit", "--before", BEFORE.isoformat())
_SMALL = """
from opencrab.pack import audit_prune
audit_prune.BATCH = 2
audit_prune.PAUSE = 0
"""


def _seed_prune(folder):
    with contextlib.closing(LocalSQLDocStore(str(folder / "doc_store.db"))) as store:
        for _ in range(3):
            store.log_event("node_upsert", "private-pack", {"question": "private-body"}, BEFORE - timedelta(days=1))


@pytest.mark.parametrize("error,end,deleted,batches", [
    ("", "completed", 3, 2),
    ("RuntimeError", "failed", 2, 1),
    ("KeyboardInterrupt", "cancelled", 2, 1),
])
def test_prune_run_log(tmp_path, error, end, deleted, batches):
    _seed_prune(tmp_path)
    setup = _SMALL
    if error:
        setup += f"""
original = audit_prune._AuditTable.oldest
def stop(table, before, since):
    if since is not None:
        raise {error}("private-error")
    return original(table, before, since)
audit_prune._AuditTable.oldest = stop
"""
    result = run_cli(tmp_path, *_PRUNE, "--apply", setup=setup, code=int(bool(error)))
    report = json.loads(result.stdout)
    start, last = events_for(result, "audit_prune", ["start", end])
    assert start["deleted"] == start["batches"] == 0
    assert last["deleted"] == report["deleted"] == deleted and last["batches"] == batches
    assert last["run_id"] == report["run_id"]
    assert "private-" not in result.stderr and str(tmp_path) not in result.stderr
    if error:
        assert report["error"] == "private-error"
    else:
        assert report["mode"] == "apply"


def test_prune_refusal_and_plan(tmp_path):
    plan = run_cli(tmp_path, *_PRUNE, code=1)
    assert not plan.stderr and "run_id" not in json.loads(plan.stdout)
    result = run_cli(tmp_path, *_PRUNE, "--apply", code=1)
    _, last = events_for(result, "audit_prune", ["start", "failed"])
    assert last["deleted"] == last["batches"] == 0
    assert json.loads(result.stdout) == {**json.loads(plan.stdout), "run_id": last["run_id"]}


@pytest.mark.parametrize("setup", [
    "logging.getLogger('opencrab.pack.audit_prune').info = lambda *args: 1 / 0", BROKEN,
])
def test_prune_log_error_preserves_result(tmp_path, setup):
    _seed_prune(tmp_path)
    baseline = json.loads(run_cli(tmp_path, *_PRUNE, "--apply").stdout)
    _seed_prune(tmp_path)
    result = run_cli(tmp_path, *_PRUNE, "--apply", setup=setup)
    report = json.loads(result.stdout)
    assert not result.stderr and report["deleted"] == 3
    assert report == {**baseline, "run_id": report["run_id"], "seconds": report["seconds"]}


def test_the_next_command_in_the_process_writes_to_its_own_stderr(tmp_path):
    """한 프로세스에서 명령을 두 번 불러도 앞 명령의 처리기가 남지 않는다."""
    _seed_prune(tmp_path)
    setup = f"""
from click.testing import CliRunner
first = CliRunner().invoke(main, [*{_PRUNE!r}, "--apply"])
assert first.exit_code == 0 and '"completed"' in first.stderr, first.output
"""
    result = run_cli(tmp_path, *_PRUNE, "--apply", setup=setup)
    assert json.loads(result.stdout)["deleted"] == 0
    events_for(result, "audit_prune", ["start", "completed"])
