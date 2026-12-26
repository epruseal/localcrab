"""#1253: 다른 프로세스가 원문을 많이 바꾸면 서버가 뒤에서 행 지도를 다시 만든다.

앞부분은 저장소가 "다음 질의가 지도를 처음부터 만드는가"를 바르게 답하는지 본다. 가운데는 만드는 때를 지어낸
시계로 본다. 뒷부분은 앱의 lifespan과 실제 서버에서 질의, 정지와 겹치는 일을 본다. 시간을 재는 시험은 없다.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from opencrab.auth import issue_token
from opencrab.config import get_settings
from opencrab.mcp import http_app as http_mod
from opencrab.mcp import tools as tools_mod
from opencrab.stores import _source_change_log as changes
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores.factory import make_sql_store
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_factory_single_file import (  # noqa: F401 -- fixture
    _authorized_and_pointed,
    _close_all,
    _fresh_single_registry,
    _make_four,
    _single_env,
)
from tests.test_issue932_http_shutdown import (  # noqa: F401 -- fixtures
    _CLOSED,
    _five_files,
    embedding,
    serve,
)
from tests.test_issue955_fts_row_map import (
    _counts,
    _fill,
    _fts_only_write,
    _fts_only_write_and_a_source_write,
    _outrun,
    _raw,
    _rewrite_history,
    _shorter_history,
    _triggers_off_and_on,
)
from tests.test_issue955_source_change_log import single  # noqa: F401 -- fixture
from tests.test_issue959_warm_start import (  # noqa: F401 -- fixtures
    _FINISHED,
    _WAIT,
    _serve_once,
    _until,
    app_scope,
    builds,
)

_AGAIN = "MCP warm start: sources up to date in"


# ---------------------------------------------------------------------------
# 저장소의 답
# ---------------------------------------------------------------------------


@pytest.fixture
def path(tmp_path):
    return tmp_path / "docs.db"


@pytest.fixture
def docs(path):
    with contextlib.closing(LocalSQLDocStore(str(path))) as store:
        _fill(store, 20)
        store.keyword_search("alpha", pack_ids=["p"])
        assert _counts(store) == (1, 0)
        yield store


def _other_process_writes(path, n: int, pack: str = "p") -> None:
    code = ("import sys\nfrom opencrab.stores.local_sql_doc_store import LocalSQLDocStore\n"
            "store = LocalSQLDocStore(sys.argv[1])\nfor i in range(int(sys.argv[2])):\n"
            "    store.upsert_source(f'late{i}', f'alpha late{i}', {'pack_id': sys.argv[3]})\nstore.close()\n")
    subprocess.run([sys.executable, "-c", code, str(path), str(n), pack], check=True, timeout=_WAIT * 4)


@pytest.mark.parametrize("change, builds_all", [
    (lambda path: None, False),
    (lambda path: _other_process_writes(path, 3), False),
    (lambda path: _other_process_writes(path, frank.REPAIR_FLOOR), False),
    (lambda path: _other_process_writes(path, frank.REPAIR_FLOOR + 1), True),
    (_rewrite_history, True), (_shorter_history, True), (_outrun, True), (_triggers_off_and_on, True),
    (_fts_only_write, True),
], ids=["same", "few", "most", "many", "rewritten", "shorter", "outrun", "triggers", "fts only"])
def test_the_store_says_what_the_next_search_does(docs, path, change, builds_all):
    change(path)
    assert (docs.row_map_behind() is not None) == builds_all
    before = _counts(docs)[0]
    docs.keyword_search("alpha", pack_ids=["p"])
    assert (_counts(docs)[0] > before) == builds_all
    assert docs.row_map_behind() is None


def test_a_repair_that_fails_is_not_foreseen(docs, path):
    """한계. FTS 표만 고친 쓰기가 원문 쓰기와 섞이면 질의가 고쳐 본 뒤에야 처음부터 만든다."""
    _fts_only_write_and_a_source_write(path)
    assert docs.row_map_behind() is None
    docs.keyword_search("alpha", pack_ids=["p"])
    assert _counts(docs) == (2, 0)


def test_the_answer_moves_only_with_the_sources(docs, path):
    _other_process_writes(path, frank.REPAIR_FLOOR + 1)
    seen = docs.row_map_behind()
    assert seen is not None and docs.row_map_behind() == seen
    with _raw(path) as conn:
        conn.execute("CREATE TABLE elsewhere(x)")
        conn.execute("DROP TABLE elsewhere")
    docs.upsert_node_doc("resource", "Document", "n", {"title": "alpha"})
    schema_moved = docs.row_map_behind()
    docs.upsert_node_doc("resource", "Document", "n", {"title": "beta"})
    assert docs.row_map_behind() == schema_moved
    _fill(docs, 1)
    assert docs.row_map_behind() != schema_moved


def test_a_look_leaves_the_caches_and_no_transaction(docs, path):
    cache = docs._fts_scope_cache
    _other_process_writes(path, frank.REPAIR_FLOOR + 1)
    known, token = cache._map, cache._token
    entries, phrases, counts = dict(cache._entries), dict(cache._phrases), dict(cache.counts)
    assert entries and phrases
    assert docs.row_map_behind() is not None
    assert (cache._map, cache._token) == (known, token)
    assert (dict(cache._entries), dict(cache._phrases), cache.counts) == (entries, phrases, counts)
    assert not docs._conn.in_transaction and not docs._fts_read_conn().in_transaction


def test_a_look_and_a_build_hold_no_snapshot_afterwards(docs, path, monkeypatch):
    """쉬는 동안 WAL 체크포인트와 다른 연결의 쓰기가 지나간다. 실패한 확인과 구축 뒤에도 같다."""
    docs._conn.commit()
    done, go = threading.Event(), threading.Event()

    def pausing_thread():
        docs.row_map_behind()
        docs.warm()
        for module, name in ((frank, "build_position"), (frank, "_all_rows")):
            with monkeypatch.context() as patched:
                real = getattr(module, name)

                def broken(conn, *args, real=real):
                    real(conn, *args)
                    raise sqlite3.OperationalError("disk I/O error")

                patched.setattr(module, name, broken)
                docs._fts_scope_cache.clear()
                with pytest.raises(sqlite3.OperationalError):
                    (docs.row_map_behind if name == "build_position" else docs.warm)()
        done.set()
        go.wait(_WAIT)

    thread = threading.Thread(target=pausing_thread)
    thread.start()
    try:
        assert done.wait(_WAIT)
        with _raw(path) as conn:
            conn.execute("UPDATE doc_sources SET ingested_at = '2'")
            conn.commit()
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        go.set()
        thread.join(_WAIT)


def test_a_later_search_of_an_older_snapshot_does_not_replace_the_new_map(docs, path, monkeypatch):
    """뒤 작업이 먼저 시작했지만 스냅숏은 나중에 잡았다. 그 사이에 시작한 질의는 옛 스냅숏을 오래 쥔다."""
    monkeypatch.setattr(frank, "REPAIR_FLOOR", 5)
    opener, totals = docs._fts_cache_opener, frank._whole_totals
    warm_began, warm_go, query_pinned, query_go = (threading.Event() for _ in range(4))

    def open_later(conn):
        found = opener(conn)
        if threading.current_thread() is warm:
            warm_began.set()
            assert warm_go.wait(_WAIT)
        return found

    def hold(conn, **kw):
        found = totals(conn, **kw)
        if threading.current_thread() is query:
            query_pinned.set()
            assert query_go.wait(_WAIT)
        return found

    monkeypatch.setattr(docs, "_fts_cache_opener", open_later)
    monkeypatch.setattr(frank, "_whole_totals", hold)
    hits = []
    warm = threading.Thread(target=docs.warm)
    query = threading.Thread(target=lambda: hits.append(docs.keyword_search("alpha", pack_ids=["p"], limit=500)))
    _fill(docs, 1)  # 질의의 스냅숏도 첫 지도와 다르다.
    warm.start()
    assert warm_began.wait(_WAIT)
    query.start()
    assert query_pinned.wait(_WAIT)
    _other_process_writes(path, 20)
    warm_go.set()
    warm.join(_WAIT)
    built = docs._fts_scope_cache._map
    query_go.set()
    query.join(_WAIT)
    assert len(hits[0]) == 20  # 늦은 질의는 자기 스냅숏의 답을 낸다.
    assert docs._fts_scope_cache._map is built
    assert docs.row_map_behind() is None
    before = _counts(docs)
    assert len(docs.keyword_search("alpha", pack_ids=["p"], limit=500)) == 40
    assert _counts(docs) == before


def test_a_store_without_a_map_or_a_log(docs, path, monkeypatch):
    docs._fts_scope_cache.clear()
    assert docs.row_map_behind() is not None  # 지도가 없으면 다음 질의가 처음부터 만든다.
    docs._conn.execute("BEGIN")
    assert docs.row_map_behind() is None
    docs._conn.rollback()
    docs._fts_ok = False
    assert docs.row_map_behind() is None
    docs._fts_ok = True
    with _raw(path) as conn:  # 기록이 없으면 커밋마다 지도가 무효가 된다. 뒤에서 만들지 않는다.
        conn.execute(f"DROP TABLE {changes.TABLE}")
        for name in changes.TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    assert docs.row_map_behind() is None
    monkeypatch.setenv("OPENCRAB_BM25_CACHE", "0")
    with contextlib.closing(LocalSQLDocStore(str(path))) as uncached:
        assert uncached.row_map_behind() is None


def test_a_closed_store_and_a_replaced_file_are_left_alone(docs, path):
    docs._fts_scope_cache.clear()
    kept = path.with_name("old.db")
    path.rename(kept)
    path.write_bytes(kept.read_bytes())
    assert docs.row_map_behind() is None
    docs.close()
    assert docs.row_map_behind() is None


def test_a_single_file_store_answers_the_same(single, monkeypatch):  # noqa: F811
    built, settings = single
    stores = _make_four(settings)
    docs = stores[1]
    try:
        assert docs.row_map_behind() is not None
        assert docs.warm() is True
        assert docs.row_map_behind() is None
        monkeypatch.setattr(frank, "REPAIR_FLOOR", 2)
        with _raw(built.root / "single.db") as conn:
            for _ in range(3):
                conn.execute("UPDATE doc_sources SET metadata = metadata")
        assert docs.row_map_behind() is not None
        assert not docs._conn.in_transaction
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# 만드는 때
# ---------------------------------------------------------------------------


def _build_times(positions, check=http_mod.WARM_CHECK_SECONDS) -> list[tuple[float, str]]:
    """``positions``를 확인마다 하나씩 준다. 만들면 그 위치는 뒤처지지 않은 것이 된다."""
    times, built, made = http_mod._BuildTimes(), object(), []
    for i, position in enumerate(positions):
        now = 1000.0 + i * check
        why = times.due(None if position == built else position, now)
        if why:
            made.append((now, why))
            built = position
    return made


def test_a_rest_builds_once():
    assert [why for _now, why in _build_times([None, None, 1, 2, 3, 3, 3, 3, None])] == ["quiet"]


def test_no_change_and_small_changes_build_nothing():
    assert _build_times([None] * 50) == []
    # 질의가 먼저 만들거나 고치면 앞의 확인은 잊는다.
    assert _build_times([1, None] * 50) == []


def test_writes_without_a_rest_build_once_in_the_longest_time():
    made = _build_times(range(200))
    assert {why for _now, why in made} == {"busy"} and len(made) > 5
    times = [1000.0] + [now for now, _why in made]
    assert min(b - a for a, b in zip(times, times[1:], strict=False)) >= http_mod.WARM_BUSY_SECONDS


def test_writes_with_short_rests_build_after_two_looks_at_most_once():
    made = _build_times([i // 2 for i in range(200)])
    assert {why for _now, why in made} == {"quiet"}
    assert min(b[0] - a[0] for a, b in zip(made, made[1:], strict=False)) >= 2 * http_mod.WARM_CHECK_SECONDS


# ---------------------------------------------------------------------------
# 스레드
# ---------------------------------------------------------------------------


@pytest.fixture
def quick(monkeypatch):
    """확인 사이에 거의 쉬지 않는다."""
    monkeypatch.setattr(http_mod, "WARM_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(http_mod, "random", SimpleNamespace(uniform=lambda low, high: 1.0))


class _Cancel:
    """정한 횟수만 쉬게 하고 끝내는 취소 표시."""

    def __init__(self, looks: int) -> None:
        self.pauses, self._looks = [], looks

    def wait(self, seconds: float) -> bool:
        self.pauses.append(seconds)
        return len(self.pauses) > self._looks



def _follow(cancel, stopped=lambda: False) -> None:
    http_mod._follow_sources(cancel.wait, stopped)


def _fake_docs(monkeypatch, behind, warm=lambda: True):
    monkeypatch.setattr(tools_mod, "_context", {"docs": SimpleNamespace(row_map_behind=behind, warm=warm)})


def test_the_pause_has_its_least_length_and_a_random_part(monkeypatch):
    _fake_docs(monkeypatch, lambda: None)
    cancel = _Cancel(40)
    _follow(cancel)
    least = http_mod.WARM_CHECK_SECONDS
    assert all(least <= pause <= 1.5 * least for pause in cancel.pauses) and len(set(cancel.pauses)) > 1


@pytest.mark.parametrize("broken", ["look", "build"])
def test_a_failure_is_logged_and_tried_again_later(monkeypatch, caplog, quick, broken):
    calls = []

    def fail_first(name, result):
        def run():
            calls.append(name)
            if name == broken and calls.count(name) == 1:
                raise RuntimeError("driver text with a value")
            return result
        return run

    _fake_docs(monkeypatch, fail_first("look", 7), fail_first("build", True))
    cancel = _Cancel(6)
    with caplog.at_level(logging.INFO):
        _follow(cancel)
    assert calls.count("build") >= 2
    assert cancel.pauses.count(http_mod.WARM_BUSY_SECONDS) == 1
    assert "MCP warm start: sources failed: RuntimeError" in caplog.text and "driver text" not in caplog.text
    assert _AGAIN in caplog.text and not http_mod._running


def test_stores_that_did_not_open_are_tried_again(monkeypatch, quick, caplog):
    """시작의 데우기가 잠금 때문에 물러났고 도구 호출도 없다. 뒤에 다시 열고 두 캐시를 만든다."""
    calls, opened = [], {
        "docs": SimpleNamespace(row_map_behind=lambda: None, warm=lambda: calls.append("sources")),
        "vector": SimpleNamespace(warm=lambda: calls.append("vectors"))}
    monkeypatch.setattr(tools_mod, "_context", {})

    def open_stores(*, early):
        calls.append(early)
        if len(calls) < 3:
            raise TimeoutError("a lock file path")
        monkeypatch.setattr(tools_mod, "_context", opened)
        return opened

    monkeypatch.setattr(tools_mod, "_get_context", open_stores)
    cancel = _Cancel(6)
    with caplog.at_level(logging.INFO):
        _follow(cancel)
    assert calls == [True, True, True, "sources", "vectors"]
    assert cancel.pauses.count(http_mod.WARM_BUSY_SECONDS) == 2 and not http_mod._running
    assert "a lock file path" not in caplog.text


def test_a_warm_that_has_nothing_to_do_is_not_logged(monkeypatch, quick, caplog):
    _fake_docs(monkeypatch, lambda: 7, lambda: False)
    with caplog.at_level(logging.INFO):
        _follow(_Cancel(4))
    assert _AGAIN not in caplog.text


def test_the_postgresql_store_has_no_row_map():
    from opencrab.stores.pg_doc_store import PgDocStore

    assert not hasattr(PgDocStore, "row_map_behind") and not hasattr(PgDocStore, "warm")


@pytest.mark.parametrize("mode", ["sources in PostgreSQL", "vectors in PostgreSQL"])
def test_only_the_sqlite_side_of_a_mixed_deployment_is_warmed(app_scope, monkeypatch, quick, mode):  # noqa: F811
    seen = []
    here = SimpleNamespace(warm=lambda: seen.append("warm"), row_map_behind=lambda: seen.append("look"))
    pg_docs = mode.startswith("sources")
    monkeypatch.setenv("STORAGE_MODE", "pg" if pg_docs else "sqlite")
    monkeypatch.setenv("VECTOR_BACKEND", "sqlite-vec" if pg_docs else "pgvector")
    get_settings.cache_clear()
    ctx = {"docs": SimpleNamespace(), "vector": here} if pg_docs else {"docs": here, "vector": SimpleNamespace()}
    monkeypatch.setattr(tools_mod, "_context", ctx)
    monkeypatch.setattr(tools_mod, "_get_context", lambda *, early: ctx)
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: None)
    if pg_docs:
        _serve_once(app_scope, lambda: _until(lambda: seen and not _warm_threads(), "the end of the thread"))
        assert seen == ["warm"]
    else:
        _serve_once(app_scope, lambda: _until(lambda: seen.count("look") > 2, "some looks"))
        assert seen.count("warm") == 1
    _until(lambda: not _warm_threads(), "the end of the thread")


def test_a_postgresql_source_store_is_opened_early_only_once(app_scope, monkeypatch, quick):  # noqa: F811
    """시작의 열기가 실패해도 되풀이하지 않는다. 되풀이하면 PostgreSQL 저장소의 초기화도 되풀이된다."""
    calls = []

    def refused(*, early):
        calls.append(early)
        raise TimeoutError

    monkeypatch.setenv("STORAGE_MODE", "pg")
    monkeypatch.setenv("VECTOR_BACKEND", "sqlite-vec")
    get_settings.cache_clear()
    monkeypatch.setattr(tools_mod, "_get_context", refused)
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: None)
    monkeypatch.setattr(http_mod, "WARM_BUSY_SECONDS", 0.01)
    _serve_once(app_scope, lambda: _until(lambda: calls and not _warm_threads(), "the end of the thread"))
    assert calls == [True]


def test_no_look_starts_after_the_stop(monkeypatch, quick):
    """깨어난 뒤 표에 오르기 전에 정지가 시작됐다. 그때부터 저장소가 닫힐 수 있다."""
    _fake_docs(monkeypatch, lambda: pytest.fail("a look at a closing store"))
    cancel = _Cancel(5)
    _follow(cancel, lambda: True)
    assert len(cancel.pauses) == 1 and not http_mod._running


def test_the_next_app_does_not_free_the_thread_of_the_last_one(app_scope, monkeypatch, quick):  # noqa: F811
    """확인하는 도중에 앱이 끝나고 다음 앱이 정지 표시를 지운다. 앞 스레드는 만들지 않고 끝난다."""
    entered, release, closes, built = threading.Event(), threading.Event(), [], []

    def look():
        entered.set()
        assert release.wait(_WAIT)
        return 7

    docs = SimpleNamespace(row_map_behind=look, warm=lambda: None)
    ctx = {"docs": docs, "vector": SimpleNamespace()}
    monkeypatch.setattr(tools_mod, "_context", ctx)
    monkeypatch.setattr(tools_mod, "_get_context", lambda *, early: ctx)
    monkeypatch.setattr(tools_mod, "close_context", lambda timeout: closes.append(1))
    monkeypatch.setattr(http_mod._BuildTimes, "due", lambda self, position, now: "quiet")
    try:
        _serve_once(app_scope, lambda: entered.wait(_WAIT))
        assert entered.is_set() and closes == []  # 읽는 동안에는 저장소를 닫지 않는다.
        docs.warm = lambda: built.append(1)
        monkeypatch.setenv("OPENCRAB_WARM_START", "0")
        get_settings.cache_clear()
        _serve_once(app_scope, lambda: (release.set(), _until(lambda: not _warm_threads(), "the end of the thread")))
    finally:
        release.set()
    assert closes == [1] and built == [] and not http_mod._running


def test_a_look_and_a_build_keep_the_stores_open(monkeypatch, quick):
    seen = []

    def running(result):
        return lambda: (seen.append([label for label, _since in http_mod._running.values()]), result)[1]

    _fake_docs(monkeypatch, running(7), running(True))
    _follow(_Cancel(2))
    assert seen == [["warm start"]] * 3 and not http_mod._running


# ---------------------------------------------------------------------------
# 앱과 다른 프로세스
# ---------------------------------------------------------------------------


_NODE = {"space": "concept", "node_type": "Entity", "node_id": "n", "properties": {"name": "n", "entity_type": "other"}}


def _raw_writes(path, n: int, pack: str) -> None:
    """단일 파일에 다른 프로세스가 원문과 색인을 한 트랜잭션으로 쓴다."""
    code = ("import json, sqlite3, sys\nconn = sqlite3.connect(sys.argv[1], timeout=60)\n"
            "for i in range(int(sys.argv[2])):\n    sid, text = f'late{i}', f'alpha late{i}'\n"
            "    conn.execute(\"INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, ?, ?, '1')\", "
            "(sid, text, json.dumps({'pack_id': sys.argv[3]})))\n"
            "    conn.execute('INSERT INTO doc_sources_fts(source_id, text) VALUES (?, ?)', (sid, text))\n"
            "conn.commit()\n")
    subprocess.run([sys.executable, "-c", code, str(path), str(n), pack], check=True, timeout=_WAIT * 4)


@pytest.fixture(params=["five", "single"])
def app(request, tmp_path, monkeypatch, embedding, quick, _fresh_single_registry):  # noqa: F811
    """실제 앱. 읽을 수 있는 팩에 원문 하나가 있고, ``ask``한 질의 한 번이 지도를 만들었다."""
    if request.param == "five":
        data, secret = _five_files(tmp_path)
        pack, file, write = "p1253", data / "doc_store.db", _other_process_writes
        for name, value in {"LOCAL_DATA_DIR": str(data), "STORAGE_MODE": "sqlite", "EMBED_DIM": str(embedding.dim),
                            "EMBEDDING_BACKEND": "openai", "VECTOR_BACKEND": "sqlite-vec",
                            "OPENAI_API_BASE": f"http://127.0.0.1:{embedding.server_port}/v1"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    else:
        built = _authorized_and_pointed(tmp_path, monkeypatch)
        data, pack, file, write = built.root, built.pack_id, built.root / "single.db", _raw_writes
        with contextlib.closing(sqlite3.connect(data / "billing.db")) as conn:  # 지어낸 표에는 tenant_id가 없다.
            conn.execute("DROP TABLE billing_events")
        _single_env(monkeypatch, data)
        with contextlib.closing(make_sql_store(get_settings())) as sql:
            secret = issue_token(sql, built.owner)[1]
        monkeypatch.setenv("VECTOR_ANN", "")
    monkeypatch.setattr(tools_mod, "_context", {})
    monkeypatch.setattr(frank, "REPAIR_FLOOR", 5)

    @contextlib.contextmanager
    def start(warm: str, *, ask: bool = True):
        monkeypatch.setenv("OPENCRAB_WARM_START", warm)
        get_settings.cache_clear()
        with TestClient(http_mod.create_app(), base_url="http://127.0.0.1") as client:
            def call(name, **arguments):
                answer = client.post("/mcp", headers={"authorization": f"Bearer {secret}"}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}})
                result = answer.json()["result"]
                assert answer.status_code == 200 and "isError" not in result, result
                return json.loads(result["content"][0]["text"])

            made = SimpleNamespace(call=call, data=data, file=file, pack=pack, docs=None,
                                   load=lambda n: write(file, n, pack))
            if ask:
                if request.param == "five":
                    call("pack_create", title=pack, pack_id=pack, nodes=[_NODE])
                    call("pack_ingest", pack_id=pack, text="alpha first", source_id="first", text_as_node=False)
                call("ontology_query", question="alpha first")
                made.docs = tools_mod._context["docs"]
                assert _counts(made.docs)[0] >= 1
            yield made

    yield start
    http_mod._stopping = False
    get_settings.cache_clear()


def _sources(answer) -> str:
    return json.dumps(answer["results"], sort_keys=True, ensure_ascii=False)


def _warm_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "mcp-warm"]


def test_the_first_query_after_a_load_builds_no_row_map(app, builds):  # noqa: F811
    with app("1") as server:
        assert _warm_threads()
        server.load(20)
        _until(lambda: server.docs.row_map_behind() is None, "the row map of the new sources")
        # ``builds``는 캐시를 거치지 않는 구축도 센다.
        # 적재 도중에 만들었으면 남은 몇 행은 질의가 고친다. 처음부터 만들지는 않는다.
        before = _counts(server.docs)[0], builds.count
        got = server.call("ontology_query", question="alpha late7")
        assert (_counts(server.docs)[0], builds.count) == before
        assert "alpha late7" in _sources(got)
        server.docs._fts_scope_cache.clear()
        assert _sources(server.call("ontology_query", question="alpha late7")) == _sources(got)
    _until(lambda: not _warm_threads(), "the end of the thread")


def test_without_the_warm_start_the_query_builds_it(app, builds):  # noqa: F811
    """대조군. 끄면 뒤 작업이 없고 질의가 지도를 만든다."""
    with app("0") as server:
        assert not _warm_threads()
        server.load(20)
        before = _counts(server.docs)[0], builds.count
        assert "alpha late7" in _sources(server.call("ontology_query", question="alpha late7"))
        assert (_counts(server.docs)[0], builds.count) == (before[0] + 1, before[1] + 1)


def test_a_load_that_kept_the_stores_closed_at_the_start(app, builds, monkeypatch, caplog):  # noqa: F811
    """적재기가 잠금을 쥔 채 서버가 뜨면 데우기가 물러난다. 적재가 끝난 뒤의 첫 질의도 지도를 만들지 않는다."""
    with app("0"):
        pass
    monkeypatch.setattr(http_mod, "WARM_BUSY_SECONDS", 0.05)
    real, busy = tools_mod._get_context, threading.Event()
    busy.set()

    def get(*, early=False):  # 단일 파일은 잠금 없이 열리므로 두 배치에서 같은 실패를 낸다.
        if early and busy.is_set():
            raise TimeoutError
        return real(early=early)

    monkeypatch.setattr(tools_mod, "_get_context", get)
    with caplog.at_level(logging.INFO), app("1", ask=False) as server:
        _until(lambda: caplog.text.count("open=failed:") > 1, "the second try")
        assert tools_mod._context == {}
        server.load(20)
        busy.clear()
        _until(lambda: _FINISHED in caplog.text and "sources=ok:" in caplog.text, "the warm start")
        _until(lambda: tools_mod._context["docs"].row_map_behind() is None, "the row map")
        before = builds.count
        assert "alpha late7" in _sources(server.call("ontology_query", question="alpha late7"))
        assert builds.count == before


@pytest.mark.parametrize("app", ["five"], indirect=True)
def test_a_busy_write_lock_at_the_start_is_tried_again(app, monkeypatch, caplog):
    """같은 일을 실제 잠금으로 본다. 다섯 파일 배치만 저장소를 열 때 잠금을 얻는다."""
    with app("0") as server:
        lock = server.data / "write.lock"
    monkeypatch.setattr(http_mod, "WARM_BUSY_SECONDS", 0.05)
    monkeypatch.setattr(tools_mod, "EARLY_LOCK_WAIT_SECONDS", 0.05)
    real = http_mod._start_warm
    with lock.open("rb") as holder:
        # 기동 검사도 잠금을 얻으므로 그 뒤에 쥔다.
        monkeypatch.setattr(http_mod, "_start_warm", lambda: (fcntl.flock(holder, fcntl.LOCK_EX), real())[1])
        with caplog.at_level(logging.INFO), app("1", ask=False):
            _until(lambda: caplog.text.count("open=failed:") > 1, "the second try")
            assert tools_mod._context == {}
            fcntl.flock(holder, fcntl.LOCK_UN)
            _until(lambda: "open=ok:" in caplog.text and "sources=ok:" in caplog.text, "the warm start")


def test_a_query_during_the_build_gives_the_same_answer(app, builds, monkeypatch):  # noqa: F811
    totals, pinned = frank._whole_totals, threading.Event()

    def whole(conn, **kw):
        found = totals(conn, **kw)
        if builds.hold and threading.current_thread().name != "mcp-warm":
            pinned.set()
        return found

    monkeypatch.setattr(frank, "_whole_totals", whole)
    with app("1") as server:
        builds.hold = True
        server.load(20)
        assert builds.entered.wait(_WAIT)  # 질의가 없으므로 만드는 쪽은 뒤 스레드다.
        with _raw(server.file) as conn:
            conn.execute("UPDATE doc_sources SET text = 'alpha late7 during' WHERE source_id = 'late3'")
            conn.execute("UPDATE doc_sources_fts SET text = 'alpha late7 during' WHERE source_id = 'late3'")
        found = []
        query = threading.Thread(target=lambda: found.append(server.call("ontology_query", question="alpha late7")))
        query.start()
        assert pinned.wait(_WAIT)  # 질의의 스냅숏이 잡혔고 지도는 아직 없다.
        assert not found
        builds.release.set()
        query.join(_WAIT)
        builds.hold = False
        server.docs._fts_scope_cache.clear()
        want = server.call("ontology_query", question="alpha late7")
        assert "alpha late7 during" in _sources(want)
        assert [_sources(answer) for answer in found] == [_sources(want)]


@pytest.mark.parametrize("building", [False, True], ids=["pause", "build"])
def test_a_stop_closes_the_stores_under_a_pause_and_not_under_a_build(
    app, builds, caplog, monkeypatch, building,  # noqa: F811
):
    with caplog.at_level(logging.INFO), app("1") as server:
        if building:
            builds.hold = True
            server.load(20)
            assert builds.entered.wait(_WAIT)
        else:
            pausing = threading.Event()
            monkeypatch.setattr(http_mod, "random", SimpleNamespace(
                uniform=lambda low, high: (pausing.set(), 1e6)[1]))  # 스레드는 이 뒤로 길게 쉰다.
            assert pausing.wait(_WAIT)
    text = caplog.text
    assert (_CLOSED in text) != building
    assert ("still running after the graceful timeout: warm start (" in text) == building
    assert (server.docs._bm25_token() is not None) == building
    builds.release.set()
    _until(lambda: not _warm_threads(), "the end of the thread")
    assert not http_mod._running
    tools_mod.close_context(_WAIT)


# ---------------------------------------------------------------------------
# 실제 서버
# ---------------------------------------------------------------------------


_QUICK_SERVER = """
import sys, threading
from opencrab.mcp import http_app
from opencrab.stores import _source_fts_rank as frank
http_app.WARM_CHECK_SECONDS = 0.05
real = frank._all_rows

def all_rows(*args):
    print("row map built by", threading.current_thread().name, flush=True)
    return real(*args)

frank._all_rows = all_rows
from opencrab.cli import main
main(sys.argv[1:])
"""


def test_the_real_server_follows_another_process_and_closes(serve):  # noqa: F811
    server = serve(entry=("-c", _QUICK_SERVER), OPENCRAB_WARM_START="1")

    def call(name, **arguments):
        status, answer = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": name, "arguments": arguments}})
        assert status == 200 and "isError" not in answer["result"], answer
        return answer["result"]["content"][0]["text"]

    call("pack_create", title="p1253", pack_id="p1253", nodes=[_NODE])
    call("ontology_query", question="alpha")
    before = server.text().count(_AGAIN)
    _other_process_writes(server.data / "doc_store.db", frank.REPAIR_FLOOR + 20, "p1253")
    server.until(lambda: server.text().count(_AGAIN) > before, "the build after the load")
    built = [line for line in server.text().splitlines() if line.startswith("row map built by")]
    assert built[-1] == "row map built by mcp-warm"
    assert "alpha late70" in call("ontology_query", question="alpha late70")
    others = [line for line in server.text().splitlines()
              if line.startswith("row map built by") and not line.endswith("mcp-warm")]
    assert others == [line for line in built if not line.endswith("mcp-warm")]
    server.stop()
    assert _CLOSED in server.text()
