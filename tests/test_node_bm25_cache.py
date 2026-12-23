"""#667: the in-process cache of term statistics and posting arrays of the node BM25 search.

Design: docs/issue-667-bm25-posting-cache.md (section 8 lists these tests). The pruned path
runs on small corpora only when ``FULL_SCAN_CF_MAX`` is lowered, which also lowers the cache
threshold, so each integration test lowers it.
"""

from __future__ import annotations

import logging
import os
import random
import sqlite3

import numpy as np
import pytest

from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_node_bm25_prune import (
    _QUESTIONS,
    FALLBACK,
    _full,
    _oracle,
    _oracle_per_pack,
    _search,
    _shape,
    _skewed,
    _store,
    _zipf_corpus,
)

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)


@pytest.fixture(autouse=True)
def _no_latency_warning(monkeypatch):
    """Keep wall-clock time and the caller's cache switch out of every test of this file."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    monkeypatch.delenv(cmod.SWITCH, raising=False)


@pytest.fixture
def lowered(monkeypatch):
    """Force the pruned path and let every term count as heavy. Records the stats of each select."""
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
    monkeypatch.delenv(cmod.SWITCH, raising=False)
    calls: list[dict] = []
    real = prune.select

    def select(*a, **k):
        k["stats"] = {}
        calls.append(k["stats"])
        return real(*a, **k)

    monkeypatch.setattr(prune, "select", select)
    return calls


# -- PostingCache and Session (fake tokens) ---------------------------------------------


def _arrays(n=3):
    return np.arange(n, dtype=np.int64), np.ones(n, dtype=np.int64)


def test_session_reads_back_what_it_wrote():
    cache = cmod.PostingCache()
    s = cache.open_session("t1", 1)
    assert s is not None
    assert s.stats_get("a") is None and not s.has_postings("a") and s.postings_get("a") is None
    assert cache.counts == {"stats_hits": 0, "postings_hits": 0, "scope_hits": 0, "stores": 0,
                            "scope_stores": 0}  # misses count nothing
    assert s.stats_put("a", 5, 9) is True
    assert s.postings_put("a", *_arrays()) is True
    assert s.stats_get("a") == (5, 9)
    keys, tf = s.postings_get("a")
    assert keys.tolist() == [0, 1, 2] and tf.tolist() == [1, 1, 1]
    assert s.has_postings("a")
    assert cache.counts == {"stats_hits": 1, "postings_hits": 1, "scope_hits": 0, "stores": 2,
                            "scope_stores": 0}
    with pytest.raises(ValueError):
        keys[0] = 7


def test_none_token_gives_no_session():
    assert cmod.PostingCache().open_session(None, 1) is None


def test_stored_arrays_are_read_only_and_a_view_is_copied():
    cache = cmod.PostingCache()
    s = cache.open_session("t1", 1)
    keys, tf = _arrays()
    s.postings_put("a", keys, tf)
    assert not keys.flags.writeable  # the cache took the arrays
    big = np.arange(10, dtype=np.int64)
    view = big[2:5]
    s.postings_put("b", view, view)
    big[2] = 99  # a view would follow this change
    assert s.postings_get("b")[0].tolist() == [2, 3, 4]


def test_a_newer_generation_hides_the_entries_of_an_older_session():
    cache = cmod.PostingCache()
    a = cache.open_session("t1", 1)
    a.stats_put("x", 1, 1)
    b = cache.open_session("t2", 2)
    assert b is not None
    assert b.stats_get("x") is None
    assert a.stats_put("y", 2, 2) is False  # the old session cannot write into the new generation
    assert a.postings_put("y", *_arrays()) is False
    assert b.stats_get("y") is None and not b.has_postings("y")
    assert a.stats_get("x") is None and a.stats_get("y") is None and a.postings_get("y") is None
    # The newer generation holds the same terms with other values. The old session must not
    # read them: its snapshot has another version.
    b.stats_put("x", 9, 9)
    b.postings_put("x", *_arrays(5))
    assert b.stats_get("x") == (9, 9) and b.has_postings("x")
    assert a.stats_get("x") is None and a.postings_get("x") is None and not a.has_postings("x")


def test_an_older_snapshot_cannot_replace_a_newer_generation():
    cache = cmod.PostingCache()
    new = cache.open_session("t2", 20)
    new.stats_put("x", 1, 1)
    assert cache.open_session("t1", 10) is None
    assert new.stats_get("x") == (1, 1)
    again = cache.open_session("t2", 5)  # same version: shares the generation
    assert again is not None and again.stats_get("x") == (1, 1)


def test_a_newer_snapshot_replaces_an_older_generation():
    cache = cmod.PostingCache()
    old = cache.open_session("t1", 10)
    old.stats_put("x", 1, 1)
    new = cache.open_session("t2", 20)
    assert new is not None and new.stats_get("x") is None


def test_oldest_posting_leaves_first_and_oversize_is_refused():
    keys, tf = _arrays(100)
    size = keys.nbytes + tf.nbytes
    cache = cmod.PostingCache(max_bytes=2 * size)
    s = cache.open_session("t", 1)
    s.postings_put("a", keys, tf)
    s.postings_put("b", keys, tf)
    assert s.postings_get("a") is not None  # "a" is now the newest
    s.postings_put("c", keys, tf)
    assert s.has_postings("a") and s.has_postings("c") and not s.has_postings("b")
    big = _arrays(300)
    assert s.postings_put("big", *big) is False
    assert not s.has_postings("big") and s.has_postings("a")
    # An entry of exactly ``max_bytes`` fits.
    exact = cmod.PostingCache(max_bytes=size).open_session("t", 1)
    assert exact.postings_put("x", *_arrays(100)) is True and exact.has_postings("x")


def test_a_stored_term_replaces_its_old_arrays_without_counting_them_twice():
    keys, tf = _arrays(100)
    size = keys.nbytes + tf.nbytes
    cache = cmod.PostingCache(max_bytes=2 * size)
    s = cache.open_session("t", 1)
    s.postings_put("a", keys, tf)
    s.postings_put("b", keys.copy(), tf.copy())
    s.postings_put("a", keys.copy(), tf.copy())  # same term, same size: nothing else leaves
    assert s.has_postings("a") and s.has_postings("b")


def test_stats_entries_are_capped():
    cache = cmod.PostingCache(max_stats=2)
    s = cache.open_session("t", 1)
    puts = [s.stats_put(f"t{i}", i, i) for i in range(3)]
    assert puts == [True, True, False]
    assert s.stats_get("t2") is None and s.stats_get("t0") == (0, 0)
    assert s.stats_put("t0", 7, 7) is True  # a term that is already in stays writable
    assert s.stats_get("t0") == (7, 7)


def test_scope_needs_equal_tokens_before_and_after_the_snapshot():
    cache = cmod.PostingCache()
    reads = iter(["v1", "v1"])
    scope = cmod.Scope(cache, lambda: next(reads), "v1", 5)
    assert scope.open() is not None
    assert cmod.Scope(cache, lambda: "v2", "v1", 5).open() is None   # commit between the reads
    assert cmod.Scope(cache, lambda: "v1", None, 5).open() is None   # caller held a transaction
    assert cmod.Scope(cache, lambda: None, "v1", 5).open() is None   # token source failed


# -- TokenSource ---------------------------------------------------------------------


def _file_db(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
    conn.commit()
    return conn


def test_token_changes_with_commits_of_other_connections_only(tmp_path):
    path = str(tmp_path / "t.db")
    writer = _file_db(path)
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    first = src()
    assert first is not None and src() == first
    writer.execute("INSERT INTO t VALUES (1)")
    writer.commit()
    second = src()
    assert second is not None and second != first
    assert src() == second
    conn = src._conn
    src.close()
    assert src() is None
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")  # close() closes the connection itself
    writer.close()


def test_token_is_none_after_the_file_is_replaced(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    assert src() is not None
    other = str(tmp_path / "other.db")
    _file_db(other).close()
    os.replace(other, path)
    assert src() is None
    src.close()


def test_the_source_connects_when_it_is_made(tmp_path):
    """A connection opened at the first read would adopt a file that replaced the original."""
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    calls = []

    def connect():
        calls.append(1)
        return sqlite3.connect(path)

    src = cmod.TokenSource(path, connect)
    assert calls == [1]
    src.close()


def test_a_file_replaced_before_the_first_read_gives_no_token(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    other = str(tmp_path / "other.db")
    _file_db(other).close()
    os.replace(other, path)
    assert src() is None
    src.close()


def test_a_file_replaced_while_the_source_opens_gives_no_token(tmp_path):
    """The identity is read before and after the connection opens. A change between the two
    reads means the connection may hold either file."""
    path = str(tmp_path / "t.db")
    other = str(tmp_path / "other.db")
    _file_db(path).close()
    _file_db(other).close()

    opened = []

    def connect():
        os.replace(other, path)
        opened.append(sqlite3.connect(path))
        return opened[0]

    src = cmod.TokenSource(path, connect)
    assert src() is None
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")  # the source closed the connection it refused
    src.close()


def test_a_failed_read_of_the_file_gives_no_token(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    assert src() is not None
    os.replace(path, str(tmp_path / "away.db"))  # the stat of the path fails
    assert src() is None
    src.close()


def test_a_failed_read_of_the_version_gives_no_token(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    assert src() is not None
    src._conn.close()  # the next PRAGMA raises sqlite3.ProgrammingError
    assert src() is None
    src.close()


def test_closing_a_source_survives_a_failing_connection_close(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))

    class Failing:
        def close(self):
            raise sqlite3.OperationalError("close failed")

    real, src._conn = src._conn, Failing()
    src.close()
    assert src() is None
    real.close()


@pytest.mark.parametrize("mode", ["shared", "local"])
@pytest.mark.parametrize("phase", ["close", "replacement", "stat-failure"])
def test_token_disposal_removes_connection_from_owner(tmp_path, monkeypatch, mode, phase):
    from opencrab.stores._single_file import SharedSqliteFile
    from opencrab.stores._sqlite_base import _SqliteConnMixin

    path = str(tmp_path / "token.db")
    _file_db(path).close()
    shared = SharedSqliteFile(path, checked=True) if mode == "shared" else None
    owner = _SqliteConnMixin()
    owner._init_conn_state(path, shared)
    opened = []
    real_stat = os.stat
    calls = 0

    def stat(*args, **kwargs):
        nonlocal calls
        if args[0] == path:
            calls += 1
            if calls == 2:
                if phase == "stat-failure":
                    raise OSError("stat failed")
                if phase == "replacement":
                    info = real_stat(*args, **kwargs)
                    return type("Stat", (), {"st_dev": info.st_dev, "st_ino": info.st_ino + 1})()
        return real_stat(*args, **kwargs)

    def connect():
        nonlocal calls
        opened.append(owner._new_conn())
        calls = 1
        monkeypatch.setattr(cmod.os, "stat", stat)
        return opened[-1]

    src = cmod.TokenSource(path, connect, close=lambda conn: owner._discard_conn(conn, strict=True))
    monkeypatch.setattr(cmod.os, "stat", real_stat)
    try:
        if phase == "close":
            assert src() is not None
        else:
            assert src() is None
        src.close()
        src.close()
        assert opened[0] not in owner._all_conns
        with pytest.raises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
    finally:
        owner.close()


@pytest.mark.parametrize("mode", ["shared", "local"])
@pytest.mark.parametrize("phase", ["close", "replacement"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError, RuntimeError])
def test_token_failed_disposal_preserves_retry(tmp_path, monkeypatch, caplog, mode, phase, error):
    from opencrab.stores._single_file import SharedSqliteFile
    from opencrab.stores._sqlite_base import _SqliteConnMixin

    path = str(tmp_path / "token.db")
    _file_db(path).close()
    shared = SharedSqliteFile(path, checked=True) if mode == "shared" else None
    owner = _SqliteConnMixin()
    owner._init_conn_state(path, shared)
    opened = []

    class Connection(sqlite3.Connection):
        calls = 0
        fail = True

        def close(self):
            self.calls += 1
            if self.fail:
                raise error("close failed")
            super().close()

    real_stat = os.stat
    def connect():
        conn = sqlite3.connect(path, factory=Connection)
        owner._all_conns.append(conn)
        opened.append(conn)
        if phase == "replacement":
            info = real_stat(path)
            monkeypatch.setattr(cmod.os, "stat", lambda *_a, **_k: type(
                "Stat", (), {"st_dev": info.st_dev, "st_ino": info.st_ino + 1})())
        return conn

    def action():
        src = cmod.TokenSource(path, connect, close=lambda conn: owner._discard_conn(conn, strict=True))
        if phase == "close":
            src.close()

    propagates = error is RuntimeError or (phase == "close" and error is OSError)
    try:
        with caplog.at_level(logging.DEBUG, logger="opencrab.stores._sqlite_base"):
            if propagates:
                with pytest.raises(error, match="close failed"):
                    action()
            else:
                action()
        assert not [record for record in caplog.records if record.name == "opencrab.stores._sqlite_base"]
        assert opened[0] in owner._all_conns
        assert opened[0].execute("SELECT 1").fetchone()[0] == 1
        opened[0].fail = False
    finally:
        monkeypatch.setattr(cmod.os, "stat", real_stat)
        opened[0].fail = False
        owner.close()
    assert opened[0].calls == 2
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")
    if shared is not None:
        assert shared._lifetime_lock is None
        assert shared.all_conns == []


@pytest.mark.parametrize("mode", ["shared", "local"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError, RuntimeError])
def test_store_token_close_preserves_strict_callback(tmp_path, monkeypatch, mode, error):
    from opencrab.stores._single_file import SharedSqliteFile

    path = str(tmp_path / "store.db")
    _file_db(path).close()
    shared = SharedSqliteFile(path, checked=True) if mode == "shared" else None
    other_owner = object()
    if shared is not None:
        shared.acquire(other_owner, None)
    real_connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        fail = False
        calls = 0

        def close(self):
            self.calls += 1
            if self.fail:
                self.fail = False
                raise error("token close failed")
            super().close()

    def connect(*args, **kwargs):
        return real_connect(*args, **kwargs, factory=Connection)

    monkeypatch.setattr(sqlite3, "connect", connect)
    store = LocalSQLDocStore(path, shared=shared)
    token_conn = store._bm25_token._conn
    token_conn.fail = True
    try:
        if error is sqlite3.OperationalError:
            store.close()
        else:
            with pytest.raises(error, match="token close failed"):
                store.close()
        if shared is not None:  # 다른 소유자가 있어 공유 파일은 열려 있다
            assert token_conn in store._all_conns
            assert token_conn.execute("SELECT 1").fetchone()[0] == 1
        else:  # 오류를 올려도 저장소의 연결은 같은 호출에서 모두 닫는다(#985)
            assert store._all_conns == []
    finally:
        store.close()
        if shared is not None:
            shared.release(other_owner)
    assert token_conn.calls == 2
    with pytest.raises(sqlite3.ProgrammingError):
        token_conn.execute("SELECT 1")
    assert store._all_conns == []
    if shared is not None:
        assert shared._lifetime_lock is None


def test_a_store_opens_its_token_connection_when_it_is_made(tmp_path):
    store = _store(tmp_path)
    assert store._bm25_token._conn is not None
    store.close()


def test_token_is_none_when_the_file_or_connection_fails(tmp_path):
    path = str(tmp_path / "missing.db")
    assert cmod.TokenSource(path, lambda: sqlite3.connect(path))() is None

    def boom():
        raise sqlite3.OperationalError("no")

    live = str(tmp_path / "t.db")
    _file_db(live).close()
    assert cmod.TokenSource(live, boom)() is None


def test_a_replaced_file_that_comes_back_does_not_switch_the_source_on(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    assert src() is not None
    os.replace(path, str(tmp_path / "a.db"))  # the file is gone: a different identity follows
    other = str(tmp_path / "b.db")
    _file_db(other).close()
    os.replace(other, path)
    assert src() is None
    os.replace(path, other)
    os.replace(str(tmp_path / "a.db"), path)  # the first file is back
    assert src() is None
    src.close()


def test_a_relative_path_is_fixed_at_creation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _file_db("rel.db").close()
    src = cmod.TokenSource("rel.db", lambda: sqlite3.connect(str(tmp_path / "rel.db")))
    assert src() is not None
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert src() is not None
    src.close()


def test_token_reads_are_numbered_in_read_order(tmp_path):
    path = str(tmp_path / "t.db")
    _file_db(path).close()
    src = cmod.TokenSource(path, lambda: sqlite3.connect(path))
    seqs = [src.read()[1] for _ in range(3)]
    assert seqs == sorted(seqs) and len(set(seqs)) == 3
    src.close()


# -- the cache inside the search ---------------------------------------------------------


def _twin(tmp_path, seed):
    """The same corpus in a store with the cache and in a store without it."""
    on = _store(tmp_path, "on.db")
    os.environ[cmod.SWITCH] = "0"
    try:
        off = _store(tmp_path, "off.db")
    finally:
        del os.environ[cmod.SWITCH]
    for store in (on, off):
        _zipf_corpus(store, random.Random(seed))
    assert on._bm25_cache is not None and off._bm25_cache is None
    return on, off


@pytest.mark.parametrize("seed", [1, 2])
def test_cache_on_equals_cache_off_the_full_scan_and_the_oracle(
        tmp_path, monkeypatch, lowered, caplog, seed):
    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "4000")
    on, off = _twin(tmp_path, seed)
    caplog.set_level(logging.WARNING)
    scopes = [["pa"], ["pb", "pc"], ["pa", "pb", "pc", "7"], ["missing"]]
    for q in _QUESTIONS:
        for scope in scopes:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10):
                    cold, _ = _search(on, q, scope, spaces, limit)
                    warm, _ = _search(on, q, scope, spaces, limit)
                    plain, _ = _search(off, q, scope, spaces, limit)
                    assert lowered[-1].get("cache_hits", 0) == 0
                    full, _ = _full(on, monkeypatch, q, scope, spaces, limit)
                    want = _oracle(on, q, scope, spaces, limit)
                    assert _shape(cold) == _shape(warm) == _shape(plain) == _shape(full) \
                        == _shape(want), (q, scope, spaces, limit)
            for limit in (1, 3, 50):
                per, _ = _search(on, q, scope, None, limit, per_pack=True)
                per_again, _ = _search(on, q, scope, None, limit, per_pack=True)
                per_off, _ = _search(off, q, scope, None, limit, per_pack=True)
                assert {p: _shape(h) for p, h in per.items()} == \
                    {p: _shape(h) for p, h in per_again.items()} == \
                    {p: _shape(h) for p, h in per_off.items()}, (q, scope, limit)
    assert sum(call.get("cache_hits", 0) for call in lowered) > 0
    assert FALLBACK not in caplog.text


def test_a_write_by_any_connection_starts_a_new_generation(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    other = LocalSQLDocStore(str(tmp_path / "doc.db"))
    q = "qxrare alpha beta gamma"
    first, _ = _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_stores"] > 0 and lowered[-1]["cache_hits"] == 0
    second, _ = _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0 and _shape(first) == _shape(second)
    other.upsert_node_doc("evidence", "Note", "rnew",
                          {"text": "qxrare qxrare qxrare qxrare alpha", "pack_id": "pa"})
    after, _ = _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] == 0
    assert "rnew" in [h["node_id"] for h in after]
    assert _shape(after) == _shape(_oracle(store, q, ["pa"], limit=10))
    store.upsert_node_doc("evidence", "Note", "rnew2",
                          {"text": "qxrare qxrare qxrare qxrare qxrare alpha", "pack_id": "pa"})
    again, _ = _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] == 0
    assert "rnew2" in [h["node_id"] for h in again]
    assert _shape(again) == _shape(_oracle(store, q, ["pa"], limit=10))
    other.close()


def test_a_warm_query_reads_no_vocabulary_table(tmp_path, lowered):
    """Negative control: only statements on the two fts5vocab tables are counted.

    #554: every search reads the first row of the instance table in its serving check.
    That read does not depend on the query terms, so only that exact statement is left out.
    """
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    seen: list[str] = []
    # #851: the search reads on the read connection of the thread.
    store._fts_read_conn().set_trace_callback(seen.append)
    probe = f"SELECT 1 FROM {nbm.VINST} LIMIT 1"

    def vocab_reads():
        seen.clear()
        _search(store, q, ["pa"], limit=10)
        assert sum(1 for sql in seen if sql.strip() == probe) == 1
        return sum(1 for sql in seen
                   if (nbm.VINST in sql or nbm.VROW in sql) and sql.strip() != probe)

    counts = [vocab_reads() for _ in range(4)]
    assert counts[0] > 0 and counts[-1] == 0, counts
    store.upsert_node_doc("evidence", "Note", "rnew", {"text": "qxrare alpha", "pack_id": "pa"})
    assert vocab_reads() > 0


def test_a_replaced_database_file_switches_the_cache_off(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    _search(store, q, ["pa"], limit=10)
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0
    spare = _store(tmp_path, "spare.db")
    _skewed(spare)
    spare.close()
    os.replace(tmp_path / "spare.db", tmp_path / "doc.db")
    for _ in range(2):
        _search(store, q, ["pa"], limit=10)
        assert lowered[-1]["cache_hits"] == 0 and lowered[-1]["cache_stores"] == 0


def test_closing_the_store_closes_the_token_connection(tmp_path):
    store = _store(tmp_path)
    token = store._bm25_token
    assert token() is not None
    conn = token._conn
    store.close()
    assert token() is None and token._conn is None
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")  # the connection is closed, not only dropped


def test_a_caller_transaction_bypasses_the_cache(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    _search(store, q, ["pa"], limit=10)
    conn = store._conn
    conn.execute("BEGIN")
    try:
        _search(store, q, ["pa"], limit=10)
        assert lowered[-1]["cache_hits"] == 0 and lowered[-1]["cache_stores"] == 0
    finally:
        conn.commit()
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0


class _Source:
    """A token source with scripted reads: ``read`` is the read before BEGIN."""

    def __init__(self, before, after):
        self._before, self._after, self.n = before, after, 0

    def read(self):
        self.n += 1
        return self._before, self.n

    def __call__(self):
        return self._after


def test_a_commit_between_the_two_token_reads_bypasses_the_cache(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    store._bm25_token = _Source("v1", "v2")
    for _ in range(2):
        _search(store, q, ["pa"], limit=10)
        assert lowered[-1]["cache_hits"] == 0 and lowered[-1]["cache_stores"] == 0
    store._bm25_token = _Source("v1", "v1")
    _search(store, q, ["pa"], limit=10)
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0


class _CommitAfterPost:
    """The real token source. The second read of a search (the one after the snapshot is
    pinned) runs ``write`` once before it returns."""

    def __init__(self, real, write):
        self._real, self._write, self.armed = real, write, True

    def read(self):
        return self._real.read()

    def __call__(self):
        token = self._real()
        if self.armed:
            self.armed = False
            self._write()
        return token


def test_a_commit_after_the_second_token_read_does_not_mix_versions(tmp_path, lowered):
    """The second read must come after the snapshot is pinned. A commit that follows it is not
    in the snapshot, so the result equals the oracle before that commit."""
    store = _store(tmp_path)
    _skewed(store)
    other = LocalSQLDocStore(str(tmp_path / "doc.db"))
    q = "qxrare alpha beta gamma"
    _search(store, q, ["pa"], limit=10)
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0
    want = _oracle(store, q, ["pa"], limit=10)
    real = store._bm25_token

    def write():
        other.upsert_node_doc("evidence", "Note", "rnew",
                              {"text": "qxrare qxrare qxrare qxrare alpha", "pack_id": "pa"})

    proxy = _CommitAfterPost(real, write)
    store._bm25_token = proxy
    got, _ = _search(store, q, ["pa"], limit=10)
    assert not proxy.armed
    assert _shape(got) == _shape(want)
    store._bm25_token = real
    after, _ = _search(store, q, ["pa"], limit=10)
    assert "rnew" in [h["node_id"] for h in after]
    assert _shape(after) == _shape(_oracle(store, q, ["pa"], limit=10))
    other.close()


def test_a_search_runs_without_the_cache_when_the_file_cannot_be_read(tmp_path, lowered):
    """A failed read of the file identity must not stop the search. The store keeps its own
    connection, so the search still finds the same hits."""
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    want, _ = _search(store, q, ["pa"], limit=10)
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0
    os.replace(tmp_path / "doc.db", tmp_path / "away.db")
    got, _ = _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] == 0
    assert _shape(got) == _shape(want)
    store.close()


def test_a_failed_token_read_bypasses_the_cache(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    store._bm25_token = _Source(None, None)
    for _ in range(2):
        _search(store, "qxrare alpha", ["pa"], limit=10)
        assert lowered[-1]["cache_hits"] == 0 and lowered[-1]["cache_stores"] == 0


def test_a_term_is_cached_only_above_the_full_scan_bound(tmp_path, monkeypatch, lowered):
    """``qxrare`` occurs 150 times. A term at the bound is not cached, a term above it is.
    The per-pack search always takes the pruned path, so it reads the arrays too."""
    store = _store(tmp_path)
    _skewed(store)
    cache = store._bm25_cache
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 150)
    for per_pack in (False, True, False, True):
        _search(store, "qxrare", ["pa"], limit=10, per_pack=per_pack)
    # #781: the scope values have their own counts (tests/test_bm25_scope_stats.py).
    assert {k: cache.counts[k] for k in ("stats_hits", "postings_hits", "stores")} == \
        {"stats_hits": 0, "postings_hits": 0, "stores": 0}
    assert lowered[-1]["cache_stores"] == 0 and lowered[-1]["cache_hits"] == 0
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", 149)
    _search(store, "qxrare", ["pa"], limit=10, per_pack=True)
    assert lowered[-1]["cache_stores"] > 0 and cache.counts["stores"] >= 2
    _search(store, "qxrare", ["pa"], limit=10, per_pack=True)
    assert lowered[-1]["cache_hits"] > 0 and cache.counts["stats_hits"] > 0


def test_the_switch_is_read_when_the_store_is_made(tmp_path, monkeypatch, lowered):
    monkeypatch.setenv(cmod.SWITCH, "0")
    off = _store(tmp_path, "off.db")
    monkeypatch.delenv(cmod.SWITCH)
    on = _store(tmp_path, "on.db")
    assert off._bm25_cache is None and on._bm25_cache is not None
    _skewed(off)
    for _ in range(2):
        _search(off, "qxrare alpha", ["pa"], limit=10)
        assert lowered[-1]["cache_hits"] == 0 and lowered[-1]["cache_stores"] == 0


def test_a_pruned_search_falls_back_with_a_warm_cache(tmp_path, monkeypatch, lowered, caplog):
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    want, _ = _search(store, q, ["pa"], limit=10)
    _search(store, q, ["pa"], limit=10)
    assert lowered[-1]["cache_hits"] > 0

    def broken(*a, **k):
        raise prune.PruneFallbackError("forced")

    monkeypatch.setattr(prune, "_match_docs", broken)
    caplog.set_level(logging.WARNING)
    got, _ = _search(store, q, ["pa"], limit=10)
    assert FALLBACK in caplog.text
    assert _shape(got) == _shape(want) == _shape(_oracle(store, q, ["pa"], limit=10))


def test_cached_arrays_cannot_be_changed_by_the_search(tmp_path, lowered):
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha beta gamma"
    for _ in range(2):
        _search(store, q, ["pa"], limit=10)
    gen = store._bm25_cache._gen
    assert gen.postings
    for keys, tf in gen.postings.values():
        assert not keys.flags.writeable and not tf.flags.writeable


# -- #851, #755: an open cursor on the store connection -------------------------------------


def _cursor_corpus(store, other_pack: bool) -> None:
    for i in range(40):
        store.upsert_node_doc("evidence", "Note", f"a{i:03d}",
                              {"text": "qxterm beta " * (1 + i % 3) + "gamma", "pack_id": "pa"})
    if other_pack:
        for i in range(30):
            store.upsert_node_doc("evidence", "Note", f"b{i:03d}",
                                  {"text": "qxterm delta", "pack_id": "pb"})
    assert store.node_bm25_sync_pending() == 0


def _add_node(store):
    store.upsert_node_doc("evidence", "Note", "new", {"text": "qxterm " * 5, "pack_id": "pa"})


def _change_count(store):
    store.upsert_node_doc("evidence", "Note", "a000",
                          {"text": "qxterm " * 9 + "gamma", "pack_id": "pa"})


def _drop_term(store):
    store.upsert_node_doc("evidence", "Note", "a000", {"text": "gamma " * 7, "pack_id": "pa"})


def _swap_nodes(store):
    """The number of matching nodes and of all nodes stays the same."""
    assert store.delete_node_doc("evidence", "a001")
    store.upsert_node_doc("evidence", "Note", "new", {"text": "qxterm " * 8, "pack_id": "pa"})


def _open_cursor(store):
    """A SELECT with rows left. It keeps the snapshot and leaves no open transaction."""
    cursor = store._conn.execute("SELECT node_id FROM doc_nodes")
    assert cursor.fetchone() is not None
    assert not store._conn.in_transaction
    return cursor


@pytest.mark.parametrize("cf_max", ["low", "default"])
@pytest.mark.parametrize("other_pack", [False, True], ids=["whole-index", "part-of-index"])
@pytest.mark.parametrize("write", [_add_node, _change_count, _drop_term, _swap_nodes])
def test_an_open_cursor_does_not_put_old_values_in_the_new_generation(
        tmp_path, monkeypatch, caplog, write, other_pack, cf_max):
    """An open cursor keeps an old snapshot on the store connection while another connection
    commits. The version token is already new. The search must not store values of the old
    snapshot under it: every search equals the oracle, with no fallback to the full scan, and
    the new generation still fills and answers."""
    if cf_max == "low":
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    store = _store(tmp_path)
    _cursor_corpus(store, other_pack)
    q = "qxterm beta"
    for _ in range(3):
        _search(store, q, ["pa"], limit=100)
        _search(store, q, ["pa"], limit=100, per_pack=True)
    counts = store._bm25_cache.counts
    cursor = _open_cursor(store)
    writer = LocalSQLDocStore(str(tmp_path / "doc.db"))
    write(writer)
    assert writer.node_bm25_status()["pending"] == 0
    monkeypatch.setenv(cmod.SWITCH, "0")
    plain = LocalSQLDocStore(str(tmp_path / "doc.db"))
    assert plain._bm25_cache is None
    want = _shape(_oracle(plain, q, ["pa"], limit=100))
    want_per = {p: _shape(h) for p, h in _oracle_per_pack(plain, q, ["pa"], limit=100).items()}
    assert _shape(_search(plain, q, ["pa"], limit=100)[0]) == want
    plain_per, _ = _search(plain, q, ["pa"], limit=100, per_pack=True)
    assert {p: _shape(h) for p, h in plain_per.items()} == want_per
    caplog.set_level(logging.WARNING)
    before = dict(counts)
    for step in ("during the cursor", "after the cursor", "again"):
        hits, warnings = _search(store, q, ["pa"], limit=100)
        assert _shape(hits) == want and warnings == [], step
        per, warnings = _search(store, q, ["pa"], limit=100, per_pack=True)
        assert {p: _shape(h) for p, h in per.items()} == want_per and warnings == [], step
        # The first search of the new generation already fills it, while the cursor is open.
        assert counts["scope_stores"] > before["scope_stores"], step
        cursor.close()
    assert FALLBACK not in caplog.text
    # The scope statistics are cached at every bound, the term values only above it.
    assert counts["scope_hits"] > before["scope_hits"]
    if cf_max == "low":
        for name in ("stores", "stats_hits", "postings_hits"):
            assert counts[name] > before[name], name
    writer.close()
    plain.close()
    store.close()


def test_a_pending_row_under_an_open_cursor_gives_the_pending_warning(tmp_path):
    """The drain writes on the store connection, so an old snapshot there stops it. The search
    reads the new snapshot and reports the row that is not indexed yet."""
    store = _store(tmp_path)
    _cursor_corpus(store, False)
    _search(store, "qxterm", ["pa"])
    cursor = _open_cursor(store)
    with sqlite3.connect(tmp_path / "doc.db") as raw:
        raw.execute("INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                    "VALUES ('evidence', 'late', 'Note', "
                    "'{\"text\": \"qxterm qxlate\", \"pack_id\": \"pa\"}', '2026-01-01')")
    raw.close()
    hits, warnings = _search(store, "qxlate", ["pa"])
    assert hits == [] and warnings == [nbm.PENDING_WARNING.format(n=1)]
    cursor.close()
    hits, warnings = _search(store, "qxlate", ["pa"])
    assert [h["node_id"] for h in hits] == ["late"] and warnings == []
    store.close()


def test_the_read_connection_holds_no_snapshot_after_a_node_search(tmp_path, monkeypatch):
    """The token rule holds only when the read connection starts every search with no open
    statement. A TRUNCATE checkpoint of another connection is busy while a snapshot is held.
    The test keeps each exception, because its frames keep the cursors of the search alive."""
    store = _store(tmp_path)
    _cursor_corpus(store, True)
    path = str(tmp_path / "doc.db")
    read_conn = store._fts_read_conn()

    def assert_free(step):
        assert store._fts_read_conn() is read_conn
        assert not read_conn.in_transaction, step
        other = sqlite3.connect(path)
        try:
            other.execute("UPDATE doc_nodes SET updated_at = updated_at WHERE node_id = 'a000'")
            other.commit()
            assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, step
        finally:
            other.close()
        store.node_bm25_sync_pending()

    for cf_max in (prune.FULL_SCAN_CF_MAX, -1):
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", cf_max)
        for per_pack in (False, True):
            hits, _ = _search(store, "qxterm beta", ["pa"], per_pack=per_pack)
            assert hits
            assert_free((cf_max, per_pack))
    kept = []
    for steps in range(1, 400, 7):
        read_conn.set_progress_handler(lambda: 1, steps)
        try:
            _search(store, "qxterm beta", ["pa"])
        except sqlite3.OperationalError as exc:
            kept.append(exc)
        finally:
            read_conn.set_progress_handler(None, 0)
        assert_free(steps)
    assert kept
    with store._tx() as conn:
        conn.execute(f"DELETE FROM {nbm.STATS}")
    with pytest.raises(nbm.IndexIntegrityError) as excinfo:
        store.node_bm25_search("qxterm", pack_ids=["pa"])
    assert excinfo.value.__traceback__ is not None
    assert not read_conn.in_transaction
    other = sqlite3.connect(path)
    try:
        assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        other.close()
    store.close()


def test_the_node_search_and_the_source_search_share_one_read_connection(tmp_path):
    store = _store(tmp_path)
    _cursor_corpus(store, False)
    store.upsert_source("s", "alpha", {"pack_id": "pa"})
    assert _search(store, "qxterm", ["pa"])[0]
    assert store.keyword_search("alpha", pack_ids=["pa"])
    assert len(store._fts_read_conns) == 1
    conn = store._fts_read_conns[0]
    assert conn is not store._conn
    store.close()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


@pytest.mark.parametrize("path", [":memory:", ""], ids=["memory", "temporary"])
def test_a_private_database_searches_on_its_only_connection_without_a_cache(
        tmp_path, monkeypatch, path):
    """A second connection to such a path opens another, empty database."""
    # The store puts its write.lock next to the absolute form of the path.
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    store = LocalSQLDocStore(path)
    assert store.supports_node_bm25 and store._bm25_cache is None
    for text in ("qxterm beta", "qxterm qxterm qxterm"):
        store.upsert_node_doc("evidence", "Note", "n", {"text": text, "pack_id": "pa"})
        store.upsert_source("s", text, {"pack_id": "pa"})
        for _ in range(2):
            hits, warnings = _search(store, "qxterm", ["pa"])
            assert _shape(hits) == _shape(_oracle(store, "qxterm", ["pa"])) and hits
            assert warnings == []
            per, _ = _search(store, "qxterm", ["pa"], per_pack=True)
            assert _shape(per["pa"]) == _shape(hits)
            assert [h["text"] for h in store.keyword_search("qxterm", pack_ids=["pa"])] == [text]
    assert not store._conn.in_transaction
    store.close()


def test_a_relative_path_keeps_its_file_after_a_directory_change(tmp_path, monkeypatch):
    """The read connection opens at the first search. A directory change before it must not
    lead it to another file of the same name."""
    here, there = tmp_path / "here", tmp_path / "there"
    for folder, text in ((there, "qxterm wrong"), (here, "qxterm right")):
        folder.mkdir()
        monkeypatch.chdir(folder)
        store = LocalSQLDocStore("doc.db")
        store.upsert_node_doc("evidence", "Note", "n", {"text": text, "pack_id": "pa"})
    monkeypatch.chdir(there)
    for _ in range(2):
        hits, _ = _search(store, "qxterm", ["pa"])
        assert [h["properties"]["text"] for h in hits] == ["qxterm right"]
    store.close()


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
def test_a_path_through_a_link_opens_the_file_that_sqlite_opens(tmp_path, monkeypatch, absolute):
    """SQLite resolves the link before ``..``. A path that is folded as text names another file.
    The store, its read connection and the version token must all use the file of SQLite."""
    (tmp_path / "real" / "child").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real" / "child")
    for folder, text in ((tmp_path, "qxterm folded"), (tmp_path / "real", "qxterm linked")):
        other = LocalSQLDocStore(str(folder / "doc.db"))
        other.upsert_node_doc("evidence", "Note", "n", {"text": text, "pack_id": "pa"})
        other.close()
    monkeypatch.chdir(tmp_path)
    path = os.path.join("link", "..", "doc.db")
    store = LocalSQLDocStore(os.path.join(str(tmp_path), path) if absolute else path)
    monkeypatch.chdir(tmp_path / "real")
    for _ in range(2):
        hits, warnings = _search(store, "qxterm", ["pa"])
        assert [h["properties"]["text"] for h in hits] == ["qxterm linked"] and warnings == []
    assert store._bm25_cache.counts["scope_hits"] > 0
    linked = os.stat(tmp_path / "real" / "doc.db")
    assert store._bm25_token._ident == (linked.st_dev, linked.st_ino)
    store.close()
