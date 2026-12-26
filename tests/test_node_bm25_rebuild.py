"""#942: 단일 SQLite의 노드 BM25 색인을 한 트랜잭션에서 다시 만든다."""
from __future__ import annotations

import gc
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.cli import main
from opencrab.config import get_settings
from opencrab.locking import write_lock
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.move import MoveConflictError
from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.factory import make_doc_store
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._data_folder import add_empty_content_files
from tests.test_factory_single_file import _authorized_root, _single_env
from tests.test_factory_single_file import _fresh_single_registry as _fresh_single_registry  # noqa: F401
from tests.test_pack_move import _apply, _plan
from tests.test_pack_move import env as env  # noqa: F401

NODES = 400
REBUILD = ["packs", "bm25-index", "rebuild", "--yes"]


@pytest.fixture
def path(tmp_path, monkeypatch):
    """노드 문서가 있고 색인이 ``ready``인 게시된 단일 DB의 경로. 열린 저장소는 없다."""
    built = _authorized_root(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    docs = make_doc_store(get_settings())
    with docs.shared_file.unit_of_work() as conn:
        conn.executemany(
            "INSERT INTO doc_nodes(space,node_id,node_type,properties,updated_at) VALUES ('s',?,'Note',?,'t')",
            [(f"n{i:03d}", json.dumps({"pack_id": "p", "text": _text(i)})) for i in range(NODES)])
        while not nbm.is_ready(conn):
            nbm.backfill_step(conn, docs._row_to_node, 500)
        nbm.drain(conn, docs._row_to_node, 10_000)
        guard.acquire(conn, nbm.FTS, f"main.{nbm.VINST}")
    assert docs.node_bm25_verify()["ok"]
    docs.close()
    yield str(built.root / "single.db")
    get_settings.cache_clear()


def _text(index):
    return "common " + " ".join(f"w{index}x{word}" for word in range(60))


def _dump(path):
    """가상 표를 뺀 모든 표의 행과 스키마. 저장소를 거치지 않고 읽는다."""
    conn = sqlite3.connect(path)
    try:
        schema = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        state = {"schema": schema}
        for kind, name, _, sql in schema:
            if kind == "table" and not (sql or "").upper().startswith("CREATE VIRTUAL"):
                state[name] = sorted(conn.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
        return state
    finally:
        conn.close()


def _outside(state):
    """색인 밖의 상태. 색인 객체의 표와 스키마 행만 뺀다. 자동 색인은 자기 이름이 아니라 표 이름으로 가린다."""
    return {name: [row for row in rows if not row[1].startswith(nbm.PREFIX) and not row[2].startswith(nbm.PREFIX)]
            if name == "schema" else rows
            for name, rows in state.items() if not name.startswith(nbm.PREFIX)}


def _raw(path, *statements):
    conn = sqlite3.connect(path)
    try:
        for sql in statements:
            conn.execute(*sql) if isinstance(sql, tuple) else conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _run(*args):
    result = CliRunner().invoke(main, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def _node(node_id, text):
    return (node_id, json.dumps({"pack_id": "p", "text": text}))


_INSERT = "INSERT INTO doc_nodes(space,node_id,node_type,properties,updated_at) VALUES ('s',?,'Note',?,'t')"
_DAMAGE = {
    "extra_posting": [f"INSERT INTO {nbm.FTS}(rowid,tokens) VALUES (99999,'stray')"],
    "overlaid_posting": [f"INSERT INTO {nbm.FTS}(rowid,tokens) VALUES (5,'stray')"],
    "missing_posting": [f"DELETE FROM {nbm.FTS} WHERE rowid=5"],
    "missing_mapping": [f"DELETE FROM {nbm.DOCS} WHERE doc_key=5"],
    # FTS5는 앞의 것을 빈 색인으로 읽고, 뒤의 것은 읽지 못해 오류를 낸다.
    "emptied_structure": [f"UPDATE {nbm.FTS}_data SET block=x'00' WHERE id=10"],
    "broken_structure": [f"UPDATE {nbm.FTS}_data SET block=x'00000000FFFFFFFFFFFFFFFFFF' WHERE id=10"],
    "missing_structure": [f"DELETE FROM {nbm.FTS}_data"],
    "other_fts_format": [f"UPDATE {nbm.FTS}_config SET v=99 WHERE k='version'"],
    "missing_shadow_tables": [f"DROP TABLE {nbm.FTS}_{name}" for name in ("data", "idx", "docsize", "config")],
    "objects_missing": [*(f"DROP TRIGGER {name}" for name in nbm.TRIGGERS),
                        *(f"DROP TABLE {name}" for name in
                          (nbm.VINST, nbm.VROW, nbm.FTS, nbm.DOCS, nbm.STATS, nbm.PENDING, nbm.META))],
    "some_objects_missing": [f"DROP TRIGGER {nbm.TRIGGERS[1]}", f"DROP TABLE {nbm.VROW}"],
    "old_trigger": [f"DROP TRIGGER {nbm.TRIGGERS[2]}",
                    f"CREATE TRIGGER {nbm.TRIGGERS[2]} AFTER DELETE ON doc_nodes BEGIN SELECT 1; END"],
    "other_format": [f"UPDATE {nbm.META} SET value='0' WHERE key='format'"],
    "other_text_limit": [f"UPDATE {nbm.META} SET value='7' WHERE key='max_text_chars'"],
    "backfill_state": [f"UPDATE {nbm.META} SET value='backfill' WHERE key='state'"],
    "pending_keys": [(_INSERT, _node("new", "fresh words")), "DELETE FROM doc_nodes WHERE node_id='n001'",
                     ("UPDATE doc_nodes SET properties=? WHERE node_id=?", _node("n002", "changed")[::-1])],
}


@pytest.mark.parametrize("damage", _DAMAGE)
def test_cli_rebuild_repairs_the_index(path, damage):
    _raw(path, *_DAMAGE[damage])
    before = _outside(_dump(path))
    result = _run(*REBUILD)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert (report["state"], report["pending"], report["doc_count"]) == ("ready", 0, len(before["doc_nodes"]))
    assert _outside(_dump(path)) == before
    docs = make_doc_store(get_settings())
    try:
        checked = docs.node_bm25_verify()
        assert docs.supports_node_bm25 and checked["ok"] and checked["pending"] == 0
        assert checked["checked"] == len(before["doc_nodes"])
    finally:
        docs.close()


@pytest.mark.parametrize("refused", {
    "source_missing": ["DROP TABLE doc_nodes"],
    "source_changed": ["ALTER TABLE doc_nodes ADD COLUMN other TEXT"],
    "unexpected_trigger": ["CREATE TRIGGER other AFTER INSERT ON doc_nodes BEGIN SELECT 1; END"],
    "trigger_name_elsewhere": [f"DROP TRIGGER {nbm.TRIGGERS[0]}", "CREATE TABLE other(value)",
                               f"CREATE TRIGGER {nbm.TRIGGERS[0]} AFTER INSERT ON other BEGIN SELECT 1; END"],
    "cascade": [f"CREATE TABLE other(value REFERENCES {nbm.DOCS}(doc_key) ON DELETE CASCADE)",
                "INSERT INTO other VALUES (5)"],
    "other_table_with_an_index_name": [f"DROP TABLE {nbm.VROW}", f"CREATE TABLE {nbm.VROW}(business)",
                                       f"INSERT INTO {nbm.VROW} VALUES ('keep')"],
    "extended_shadow_table": [f"DROP TABLE {nbm.FTS}_data",
                              f"CREATE TABLE {nbm.FTS}_data(id INTEGER PRIMARY KEY, block BLOB, business)",
                              f"INSERT INTO {nbm.FTS}_data VALUES (99,NULL,'keep')"],
    "view_with_an_index_name": [f"DROP TABLE {nbm.STATS}", f"CREATE VIEW {nbm.STATS} AS SELECT 1 AS id"],
    "trigger_on_a_shadow_table": [f"CREATE TRIGGER other AFTER INSERT ON {nbm.FTS}_config "
                                  "BEGIN UPDATE doc_nodes SET updated_at='changed'; END"],
}.items(), ids=lambda item: item[0])
def test_cli_rebuild_refuses_before_any_change(path, refused):
    """저장소를 열기 전과 비교한다. 여는 것만으로 빠진 표를 만들지도 않는다."""
    _raw(path, *refused[1])
    before = _dump(path)
    result = _run(*REBUILD)
    assert result.exit_code == 1 and json.loads(result.stdout)["error"], result.output
    assert _dump(path) == before


@pytest.mark.parametrize("danger", ["cascade", "temporary"])
def test_rebuild_refuses_dangers_of_its_own_connection(path, danger):
    """외래 키를 켠 연결에서 색인 표를 지우면 자식 행도 지워진다. 임시 객체는 그 연결에서만 보인다."""
    if danger == "cascade":
        _raw(path, f"CREATE TABLE other(value REFERENCES {nbm.DOCS}(doc_key) ON DELETE CASCADE)",
             "INSERT INTO other VALUES (5)")
    before = _dump(path)
    docs = make_doc_store(get_settings(), create=False)
    try:
        conn = docs.shared_file.connection()
        conn.execute("PRAGMA foreign_keys=ON")
        if danger == "temporary":
            conn.execute(f"CREATE TEMP TABLE {nbm.DOCS}(value)")
        with pytest.raises(RuntimeError, match="foreign key action" if danger == "cascade" else "temporary object"):
            docs.node_bm25_rebuild()
    finally:
        docs.close()
    assert _dump(path) == before


@pytest.mark.parametrize("kind", ["temporary_table", "temporary_trigger", "attached_table"])
def test_rebuild_never_drops_an_object_outside_the_main_database(path, kind):
    """이름만 같은 임시 객체와 연결된 DB의 표는 지우지 않는다. 임시 객체는 새 색인을 가리므로 거부한다."""
    _raw(path, f"DROP TABLE {nbm.VROW}")
    before = _dump(path)
    docs = make_doc_store(get_settings(), create=False)
    try:
        conn = docs.shared_file.connection()
        for sql in {
            "temporary_table": [f"CREATE TEMP TABLE {nbm.VROW}(business)"],
            "temporary_trigger": ["CREATE TEMP TABLE other(business)",
                                  f"CREATE TEMP TRIGGER {nbm.TRIGGERS[0]} AFTER INSERT ON other BEGIN SELECT 1; END"],
            "attached_table": ["ATTACH ':memory:' AS aux", f"CREATE TABLE aux.{nbm.VROW}(business)"],
        }[kind]:
            conn.execute(sql)
        schema = "aux" if kind == "attached_table" else "temp"
        objects = conn.execute(f"SELECT name FROM {schema}.sqlite_master ORDER BY name").fetchall()
        if kind == "attached_table":
            assert docs.node_bm25_rebuild()["state"] == "ready" and docs.node_bm25_verify()["ok"]
        else:
            with pytest.raises(RuntimeError, match="temporary object"):
                docs.node_bm25_rebuild()
        assert conn.execute(f"SELECT name FROM {schema}.sqlite_master ORDER BY name").fetchall() == objects
    finally:
        docs.close()
    assert (_dump(path) == before) is (kind != "attached_table")


def test_reports_do_not_hide_a_lost_source_table(path):
    """원본 표가 없으면 진단 명령이 빈 표를 만들지 않고, 재구성은 그 뒤에도 거부한다."""
    _raw(path, "DROP TABLE doc_nodes")
    before = _dump(path)
    for command in (["status"], ["verify"], ["rebuild", "--yes"]):
        result = _run("packs", "bm25-index", *command)
        assert result.exit_code == 1, (command, result.output)
        assert _dump(path) == before, command
    assert "backup" in json.loads(result.stdout)["error"]


def test_rebuild_uses_the_text_limit_of_its_environment(path, monkeypatch):
    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "40")
    assert _run("packs", "bm25-index", "verify").exit_code == 1
    assert _run(*REBUILD).exit_code == 0
    assert dict(_dump(path)[nbm.META])["max_text_chars"] == "40"
    assert _run("packs", "bm25-index", "verify").exit_code == 0


def test_failed_rebuild_keeps_everything(path, monkeypatch):
    before = _dump(path)
    real = nbm.reindex_key

    def fail_last(conn, row_to_node, space, node_id, meta=None):
        if node_id == f"n{NODES - 1:03d}":
            raise RuntimeError("injected failure")
        return real(conn, row_to_node, space, node_id, meta)

    monkeypatch.setattr(nbm, "reindex_key", fail_last)
    result = _run(*REBUILD)
    assert result.exit_code == 1 and "injected failure" in json.loads(result.stdout)["error"]
    assert _dump(path) == before


_CHILD = """
import os, resource, signal, sys
from opencrab.cli import main
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

point, path = sys.argv[1:3]
wal = path + "-wal"

def die():
    print("WAL", os.path.getsize(wal), flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

prepare, step, status = LocalSQLDocStore._prepare_node_bm25_rebuild, nbm.backfill_step, LocalSQLDocStore.node_bm25_status

def small_cache(self, conn):
    # 커밋 전에도 페이지가 WAL로 나가게 한다.
    conn.execute("PRAGMA cache_size=%d" % (100000 if point == "temp_full" else 10))
    if point == "wal_full":
        conn.execute("PRAGMA temp_store=MEMORY")
    if point.endswith("_full"):
        resource.setrlimit(resource.RLIMIT_FSIZE, (32768, resource.RLIM_INFINITY))
    return prepare(self, conn)

def killed_step(conn, *args):
    result = step(conn, *args)
    if (point == "inside" and result["processed"]) or (point == "before_commit" and result["state"] == "ready"):
        die()
    return result

LocalSQLDocStore._prepare_node_bm25_rebuild = small_cache
nbm.backfill_step = killed_step
if point == "after_commit":
    LocalSQLDocStore.node_bm25_status = lambda self: die()
if point.endswith("_full"):
    rebuild = LocalSQLDocStore.node_bm25_rebuild
    def reported(self):
        try:
            return rebuild(self)
        except Exception:
            print("WAL", os.path.getsize(wal) if os.path.exists(wal) else 0, flush=True)
            raise
    LocalSQLDocStore.node_bm25_rebuild = reported
main(["packs", "bm25-index", "rebuild", "--yes"])
"""


def _child(point, path):
    done = subprocess.run([sys.executable, "-c", _CHILD, point, path], capture_output=True, text=True, timeout=120)
    wal = next((int(line.split()[1]) for line in done.stdout.splitlines() if line.startswith("WAL ")), None)
    assert wal is not None, (done.stdout, done.stderr[-2000:])
    return done, wal


@pytest.mark.parametrize("point", ["inside", "before_commit", "after_commit"])
def test_killed_rebuild_leaves_the_old_or_the_new_index(path, point):
    _raw(path, *_DAMAGE["extra_posting"])
    before = _dump(path)
    done, wal = _child(point, path)
    assert done.returncode == -signal.SIGKILL
    if point == "after_commit":
        assert _outside(_dump(path)) == _outside(before)
        assert _run("packs", "bm25-index", "verify").exit_code == 0
    else:
        assert wal > 0, "커밋하지 않은 쓰기가 WAL에 없으면 시험이 공허하다"
        assert _dump(path) == before
        assert _run("packs", "bm25-index", "verify").exit_code == 1


@pytest.mark.parametrize("point", ["wal_full", "temp_full"])
def test_rebuild_without_disk_space_keeps_the_old_index(path, point):
    """파일 크기 상한으로 쓰기를 실패시킨다. 어느 파일에서 실패했는지는 WAL 크기로 가린다."""
    before = _dump(path)
    done, wal = _child(point, path)
    assert done.returncode == 1 and '"error"' in done.stdout, (done.stdout, done.stderr[-2000:])
    assert (wal > 0) is (point == "wal_full")
    assert _dump(path) == before


def test_open_searches_see_the_old_index_and_then_the_new_one(path, monkeypatch):
    """재구성 전에 연 저장소가 도중에는 앞 색인으로, 커밋 뒤에는 새 색인으로 답한다."""
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 0)
    _raw(path, f"DELETE FROM {nbm.FTS} WHERE rowid=5", f"INSERT INTO {nbm.FTS}(rowid,tokens) VALUES (5,'common stray')",
         "DELETE FROM doc_nodes WHERE node_id='n000'")
    docs = make_doc_store(get_settings())
    answers = {}

    def ask(tag):
        """다른 스레드에서 묻는다. 같은 스레드는 재구성의 트랜잭션을 함께 쓴다."""
        def run():
            answers[tag] = [docs.node_bm25_search(term, pack_ids=["p"], limit=NODES) for term in ("stray", "common")]
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        return [sorted(hit["node_id"] for hit in hits) for hits, _ in answers[tag]]

    def keys():
        return dict(docs.shared_file.connection().execute(f"SELECT node_id,doc_key FROM {nbm.DOCS}").fetchall())

    try:
        ask("first")
        old, old_keys = ask("cached"), keys()
        assert len(old[0]) == 1 and len(old[1]) == NODES - 1
        assert docs._bm25_cache.counts["stores"] and docs._bm25_cache.counts["postings_hits"]
        assert docs._bm25_cache.counts["scope_hits"]
        step, during = nbm.backfill_step, []

        def watched(*args):
            result = step(*args)
            during.append(ask("during"))
            return result

        monkeypatch.setattr(nbm, "backfill_step", watched)
        docs.node_bm25_rebuild()
        assert during and all(answer == old for answer in during)
        assert ask("after") == [[], old[1]]
        assert any(old_keys[node] != key for node, key in keys().items())
    finally:
        docs.close()


_SERVICE = """
import sys
from opencrab.config import get_settings
from opencrab.stores.factory import make_doc_store

docs = make_doc_store(get_settings())
print("READY", flush=True)
for command in sys.stdin:
    if command.strip() == "write":
        try:
            with docs._bootstrap_lock(), docs.shared_file.unit_of_work() as conn:
                conn.execute("UPDATE doc_nodes SET updated_at='later' WHERE node_id='n010'")
            print("WROTE", flush=True)
        except TimeoutError:
            print("TIMEOUT", flush=True)
    else:
        hits, _ = docs.node_bm25_search("common", pack_ids=["p"], limit=1000)
        print("HITS", len(hits), flush=True)
docs.close()
"""


def test_a_running_service_reads_on_and_its_writes_wait(path, monkeypatch):
    """서비스가 떠 있어도 거부하지 않는다. 서비스의 읽기는 이어지고 쓰기는 잠금을 기다리다 시한에 실패한다."""
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.5")
    get_settings.cache_clear()
    service = subprocess.Popen([sys.executable, "-c", _SERVICE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def ask(command):
        service.stdin.write(command + "\n")
        service.stdin.flush()
        return service.stdout.readline().strip()

    try:
        assert service.stdout.readline().strip() == "READY"
        assert ask("search") == f"HITS {NODES}"
        step, during = nbm.backfill_step, []

        def watched(*args):
            result = step(*args)
            if not during:
                during.extend((ask("search"), ask("write")))
            return result

        monkeypatch.setattr(nbm, "backfill_step", watched)
        assert _run(*REBUILD).exit_code == 0
        assert during == [f"HITS {NODES}", "TIMEOUT"]
        assert ask("search") == f"HITS {NODES}" and ask("write") == "WROTE"
    finally:
        service.stdin.close()
        assert service.wait(timeout=30) == 0


@pytest.mark.parametrize("holder", ["write_lock", "sqlite"])
def test_rebuild_waits_for_a_writer_and_then_fails_without_a_change(path, monkeypatch, holder):
    """서비스가 쓰는 동안이면 시한까지 기다리고, 넘으면 아무것도 바꾸지 않고 실패한다."""
    before = _dump(path)
    child = [sys.executable, "-c", "from opencrab.cli import main; main()", *REBUILD]
    environment = {**os.environ, "WRITE_LOCK_TIMEOUT": "0.5"}
    if holder == "write_lock":
        with write_lock(os.path.dirname(path)):
            done = subprocess.run(child, capture_output=True, text=True, timeout=120, env=environment)
    else:
        writer = sqlite3.connect(path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            done = subprocess.run(child, capture_output=True, text=True, timeout=120, env=environment)
        finally:
            writer.execute("ROLLBACK")
            writer.close()
    assert done.returncode == 1, (done.stdout, done.stderr[-2000:])
    assert ("write.lock" if holder == "write_lock" else "locked") in json.loads(done.stdout)["error"]
    assert _dump(path) == before


@pytest.mark.parametrize("command", ["drop", "backfill"])
@pytest.mark.parametrize("damage", [None, "objects_missing"])
def test_single_file_refuses_drop_and_backfill_with_a_hint(path, command, damage):
    _raw(path, *_DAMAGE.get(damage, []))
    before = _dump(path)
    result = _run("packs", "bm25-index", command, *(["--yes"] if command == "drop" else []))
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and "single SQLite" in report["error"] and "rebuild --yes" in report["hint"]
    assert _dump(path) == before


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("single", [True, False], ids=["single", "five_files"])
@pytest.mark.parametrize(("args", "damage", "code"), [
    (["status"], None, 0), (["verify"], None, 0), (["verify"], "extra_posting", 1),
    (["status"], "objects_missing", 1), (["verify"], "broken_structure", 1),
    (["backfill"], None, 0), (["drop", "--yes"], None, 0)], ids=lambda value: "-".join(value) if isinstance(value, list) else None)
def test_index_commands_close_their_store(path, tmp_path, monkeypatch, single, args, damage, code):
    """색인 명령은 성공과 실패 모두 연 DB 파일을 닫는다(#978)."""
    if not single:
        if damage == "objects_missing":
            pytest.skip("다섯 파일 배치는 여는 것만으로 빠진 객체를 만든다")
        root = tmp_path / "five"
        root.mkdir()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
        monkeypatch.delenv("SINGLE_SQLITE_FILE")
        get_settings.cache_clear()
        add_empty_content_files(root)
        docs = make_doc_store(get_settings())
        docs.upsert_node_doc("s", "Note", "n", {"text": "words", "pack_id": "p"})
        path = str(root / "doc_store.db")
        docs.close()
    elif args[0] in ("backfill", "drop"):
        code = 1  # 단일 DB는 저장소를 열기 전에 거부한다.
    _raw(path, *_DAMAGE.get(damage, []))

    def opened():
        names = []
        for number in os.listdir("/proc/self/fd"):
            try:
                names.append(os.readlink(f"/proc/self/fd/{number}"))
            except FileNotFoundError:
                pass  # 목록을 읽는 동안 닫힌 번호
        return sorted(name for name in names if name.startswith(str(tmp_path)))

    gc.collect()  # 준비가 닫지 않은 연결이 명령이 도는 동안 닫히면 아래 비교가 갈린다.
    before = opened()
    for _ in range(2):
        assert _run("packs", "bm25-index", *args).exit_code == code
    assert opened() == before


@pytest.mark.parametrize(("args", "method"), [(["backfill"], "node_bm25_backfill_step"), (["drop", "--yes"], "node_bm25_drop"),
                                              (["verify"], "node_bm25_verify")])
@pytest.mark.parametrize("close_fails", [False, True])
def test_index_commands_close_after_a_failed_step(tmp_path, monkeypatch, args, method, close_fails):
    """저장소를 연 뒤 실패해도 닫는다. 닫기가 실패해도 JSON 오류와 종료 코드는 그대로다(#978)."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    add_empty_content_files(tmp_path)
    get_settings.cache_clear()
    closed, original = [], LocalSQLDocStore.close

    def fail(self, *_, **__):
        raise RuntimeError("step failed")

    def close(self):
        original(self)
        closed.append(self)
        if close_fails:
            raise RuntimeError("close failed")

    monkeypatch.setattr(LocalSQLDocStore, method, fail)
    monkeypatch.setattr(LocalSQLDocStore, "close", close)
    try:
        result = _run("packs", "bm25-index", *args)
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1 and "step failed" in json.loads(result.stdout)["error"]
    assert len(closed) == 1 and "close failed" not in result.stdout


@pytest.mark.parametrize("command", ["status", "verify"])
def test_a_disabled_index_points_to_the_rebuild(path, command):
    _raw(path, *_DAMAGE["objects_missing"])
    result = _run("packs", "bm25-index", command)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["state"] == "unsupported" and "rebuild --yes" in report["hint"]


def test_verify_of_a_broken_structure_and_a_missing_file_report_errors(path, monkeypatch):
    # 단일 DB를 만드는 도우미도 노드 하나를 넣는다. 색인이 비면 용어가 있는 문서가 모두 어긋난다.
    with_terms = sum(bool(nbm.node_terms({"node_id": row[1], "node_type": row[2], "properties": json.loads(row[3])}, None))
                     for row in _dump(path)["doc_nodes"])
    assert with_terms > NODES
    _raw(path, *_DAMAGE["emptied_structure"])
    emptied = _run("packs", "bm25-index", "verify")
    assert emptied.exit_code == 1 and json.loads(emptied.stdout)["mismatched_terms"] == with_terms
    _raw(path, *_DAMAGE["broken_structure"])
    broken = _run("packs", "bm25-index", "verify")
    assert broken.exit_code == 1 and json.loads(broken.stdout)["error"]
    monkeypatch.setenv("SINGLE_SQLITE_FILE", os.path.join(os.path.dirname(path), "absent.db"))
    get_settings.cache_clear()
    for args in (["status"], ["verify"], ["rebuild", "--yes"]):
        missing = _run("packs", "bm25-index", *args)
        assert missing.exit_code == 1 and json.loads(missing.stdout)["error"], args
    assert not os.path.exists(os.path.join(os.path.dirname(path), "absent.db"))


def test_rebuild_needs_confirmation_and_the_single_file(path, tmp_path, monkeypatch):
    before = _dump(path)
    assert _run("packs", "bm25-index", "rebuild").exit_code == 1
    assert _dump(path) == before
    other = tmp_path / "five"
    other.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(other))
    monkeypatch.delenv("SINGLE_SQLITE_FILE")
    get_settings.cache_clear()
    result = _run(*REBUILD)
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["state"] == "unsupported" and "backfill" in report["hint"]
    assert list(other.iterdir()) == []


def test_protected_writes_and_moves_work_after_a_rebuild(env):  # noqa: F811
    """손상 때문에 거부되던 이동이 성공한다. 첫 보호 쓰기가 인증을 만들고 다음 쓰기는 이어 쓴다(#918)."""
    with env.shared.unit_of_work() as conn:
        key = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='z'").fetchone()[0]
        conn.execute(f"INSERT INTO {nbm.FTS}(rowid,tokens) VALUES (?,'stray')", (key,))
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _plan(env)
    assert env.docs.node_bm25_rebuild()["state"] == "ready"
    assert guard.load(env.conn, nbm.FTS) is None
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    scans = []
    for node in ("after1", "after2"):
        seen = []
        env.conn.set_trace_callback(seen.append)
        try:
            with principal_scope(env.principal):
                builder.add_node("resource", "Document", node, {"title": node}, pack_id="alpha")
        finally:
            env.conn.set_trace_callback(None)
        scans.append(sum(1 for sql in seen if nbm.VINST in sql and "GROUP BY doc" in sql))
    assert scans == [1, 0] and guard.load(env.conn, nbm.FTS) is not None
    with env.shared.unit_of_work():
        env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=env.vec)
    assert _apply(env, _plan(env))["verified"]
    assert env.docs.node_bm25_verify()["ok"]
