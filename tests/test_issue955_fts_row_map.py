"""#955: 저장이 끼어도 원문 FTS 행 지도를 전부 다시 만들지 않는다.

행 지도를 고쳐 쓴 검색이 같은 DB를 새로 연 저장소의 검색과 같은지, 그 일이 바뀐 건수에만 비례하는지,
변경 기록을 믿을 수 없을 때 전체 구축으로 돌아가는지, 기록 표를 언제 만드는지 본다.
"""

from __future__ import annotations

import contextlib
import logging
import random
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.pack.load import delete_pack
from opencrab.stores import _fts_rowid_guard as rowid_guard
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import _source_change_log as changes
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores._single_file import PackWriteRejectedError
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._document_indexes import drop_document_indexes
from tests.test_factory_single_file import (
    _close_all,
    _make_four,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _isolate_single_registry,  # noqa: F401  (autouse 고정물이다)
)
from tests.test_issue955_source_change_log import (  # noqa: F401  (single은 고정물이다)
    _guarded_source_write,
    _last,
    single,
)
from tests.test_pack_move import _apply as _apply_move
from tests.test_pack_move import _plan as _plan_move
from tests.test_pack_move import env  # noqa: F401  (고정물이다)

PACK_EXPR = SQLITE.json_truthy_text("s.metadata", "pack_id")
STORE_LOGGER = "opencrab.stores.local_sql_doc_store"
SCOPES = (["p"], ["q"], ["p", "q", "r"])
PREFIX = frank.REVISION_PREFIX


@pytest.fixture(autouse=True)
def _no_recompute(caplog):
    """마지막 방어(팩 재확인 뒤 재계산)는 결함용이다. 어느 시험도 거기에 닿지 않는다."""
    caplog.set_level("WARNING", logger=STORE_LOGGER)
    yield
    assert not [r for r in caplog.get_records("call") if "recompute" in r.getMessage()]


def _store(path) -> LocalSQLDocStore:
    store = LocalSQLDocStore(str(path))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    assert store._fts_scope_cache is not None
    return store


@pytest.fixture
def path(tmp_path):
    return tmp_path / "docs.db"


@pytest.fixture
def store(path):
    built = _store(path)
    yield built
    built.close()


def _fill(store, n: int, pack: str = "p") -> None:
    for i in range(n):
        store.upsert_source(f"{pack}{i}", f"alpha {'beta ' * (i % 4)}word{i % 7}", {"pack_id": pack})


@contextlib.contextmanager
def _raw(path):
    """제품 코드를 거치지 않는 다른 연결."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        yield conn
        conn.commit()


def _rows(rows: frank.ScopeRows) -> list[tuple]:
    """팩과 공간의 번호 순서와 무관한 행 목록."""
    return [(int(rowid), int(length), None if pack < 0 else (rows.packs[pack],), bool(revision), int(source),
             None if space < 0 else rows.spaces[space])
            for rowid, length, pack, revision, source, space in
            zip(rows.rowids, rows.lengths, rows.pack_index, rows.revision, rows.source, rows.space_index, strict=True)]


def _built(path) -> frank.ScopeRows:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return frank._all_rows(conn, PACK_EXPR)


def _shape(hits):
    return [(h["source_id"], h["score"], h["text"], h["metadata"]) for h in hits]


def _agree(store, path, note: object = "") -> None:
    """이 저장소의 검색과 행 지도가 새로 연 저장소의 것과 같다."""
    fresh = _store(path)
    try:
        for scope in SCOPES:
            for query in ("alpha", "beta word3", "ghost"):
                for spaces in (None, ["claim"], ["evidence", "none"]):
                    got, want = (s.keyword_search(query, pack_ids=scope, limit=500, spaces=spaces)
                                 for s in (store, fresh))
                    assert _shape(got) == _shape(want), (note, scope, query, spaces)
    finally:
        fresh.close()
    assert _rows(store._fts_scope_cache._map.rows) == _rows(_built(path)), note


def _counts(store) -> tuple[int, int]:
    counts = store._fts_scope_cache.counts
    return counts["builds"], counts["repairs"]


# ---------------------------------------------------------------------------
# 고친 지도와 새로 만든 지도의 대조
# ---------------------------------------------------------------------------


# 원문을 거치지 않으므로 기록에 남지 않는 쓰기. 혼자 돌면 위치의 FTS 레코드가 드러낸다. 보통 쓰기와 섞이면
# 행 수나 토큰 합이 달라질 때만 드러난다(문서의 한계). ``rebuild``는 표지를 지우므로 언제나 드러난다.
REBUILD = "INSERT INTO doc_sources_fts(doc_sources_fts) VALUES ('rebuild')"
FTS_ONLY = {"orphan", "duplicate", "orphan sweep", "optimize"}


def _mixed_writes(rng: random.Random, store, other, path):
    """제품 쓰기, 다른 저장소 객체의 쓰기, 직접 SQL을 섞은 쓰기 하나를 고른다."""
    sid = f"{rng.choice('pqr')}{rng.randrange(25)}"
    pack = rng.choice("pqr")
    text = " ".join(rng.choices(["alpha", "beta", "word3", "ghost", "plain"], k=rng.randint(1, 12)))
    space = rng.choice(["", ', "space": "claim"', ', "space": "evidence"', ', "space": 3'])
    meta = f'{{"pack_id": "{pack}"{space}}}'

    def raw(*statements):
        def run():
            with _raw(path) as conn:
                for sql, *params in statements:
                    conn.execute(sql, params)
        return run

    def undone():
        with _raw(path) as conn:
            conn.execute("DELETE FROM doc_sources_fts")
            conn.execute("DELETE FROM doc_sources")
            conn.rollback()

    def partly_undone():
        with _raw(path) as conn:
            conn.execute("UPDATE doc_sources SET metadata = ? WHERE source_id = ?", (meta, sid))
            conn.execute("SAVEPOINT inner_write")
            conn.execute("DELETE FROM doc_sources_fts")
            conn.execute("UPDATE doc_sources SET metadata = '{}'")
            conn.execute("ROLLBACK TO inner_write")
            conn.execute("RELEASE inner_write")

    fts = "INSERT INTO doc_sources_fts(source_id, text) VALUES (?, ?)"
    source = "INSERT OR REPLACE INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, ?, ?, '1')"
    orphans = ("DELETE FROM doc_sources_fts WHERE rowid IN (SELECT c.id FROM doc_sources_fts_content c "
               "WHERE NOT EXISTS (SELECT 1 FROM doc_sources s WHERE s.source_id = c.c0))",)
    return rng.choice([
        ("upsert", lambda: store.upsert_source(sid, text, {"pack_id": pack})),
        ("upsert", lambda: store.upsert_source(sid, text, {"pack_id": pack})),
        ("other upsert", lambda: other.upsert_source(sid, text, {"pack_id": pack, "space": "claim"})),
        ("delete", lambda: other.delete_sources_with_state([sid])),
        ("node", lambda: store.upsert_node_doc("resource", "Document", sid, {"title": text})),
        ("retag", raw(("UPDATE doc_sources SET metadata = ? WHERE source_id = ?", meta, sid))),
        ("retag many", raw(("UPDATE doc_sources SET metadata = ? WHERE source_id LIKE 'q1%'", meta))),
        ("no pack", raw(("UPDATE doc_sources SET metadata = '{' WHERE source_id = ?", sid))),
        ("orphan", raw((fts, sid + "-late", text))),
        ("late source", raw((source, sid + "-late", text, meta))),
        ("duplicate", raw((fts, sid, text))),
        ("source only", raw(("DELETE FROM doc_sources WHERE source_id = ?", sid))),
        ("replace", raw((source, sid, text, meta))),
        ("rename", raw(("UPDATE OR IGNORE doc_sources SET source_id = ? WHERE source_id = ?", sid + "-late", sid))),
        ("revision", raw((source, PREFIX + sid, text, meta), (fts, PREFIX + sid, text))),
        ("orphan sweep", raw(orphans)),
        ("pack delete", raw(("DELETE FROM doc_sources_fts WHERE rowid IN (SELECT id FROM doc_sources_fts_content "
                             "WHERE c0 LIKE ?)", pack + "2%"),
                            ("DELETE FROM doc_sources WHERE source_id LIKE ?", pack + "2%"))),
        ("optimize", raw(("INSERT INTO doc_sources_fts(doc_sources_fts) VALUES ('optimize')",))),
        ("rebuild", raw((REBUILD,))),
        ("rollback", undone),
        ("savepoint", partly_undone),
    ])


@pytest.mark.parametrize("seed, one_hash", [(0, False), (1, False), (2, False), (3, False), (4, True)])
def test_repaired_map_equals_a_new_one_after_mixed_writes(store, path, seed, one_hash, monkeypatch):
    if one_hash:  # 모든 원문의 해시가 겹쳐도 답은 같다.
        monkeypatch.setattr(frank, "_source_hash", lambda sid: 7)
    drop_document_indexes(store._conn)
    rng = random.Random(seed)
    for pack in "pqr":
        _fill(store, 25, pack)
    _agree(store, path)
    assert _counts(store) == (1, 0)
    other = _store(path)
    try:
        for step in range(70):
            done = []
            # 한 번에 여러 쓰기를 모으면 같은 행이 여러 번 기록된다.
            for _ in range(rng.choice((1, 1, 1, 4))):
                name, write = _mixed_writes(rng, store, other, path)
                if name in FTS_ONLY and done:
                    continue
                write()
                done.append(name)
                if name in FTS_ONLY:
                    break
            _agree(store, path, (seed, step, done))
    finally:
        other.close()
    # ``rebuild`` 뒤에는 다음 원문 저장까지 전체를 새로 만든다. 그래도 고치기를 넉넉히 지났는지 본다.
    assert _counts(store)[1] > 20


def test_unrelated_commits_reuse_the_map_and_the_scope_rows(store, path):
    _fill(store, 20)
    store.keyword_search("alpha", pack_ids=["p"])
    kept = store._fts_scope_cache._map
    hits = store._fts_scope_cache.counts["hits"]
    store.upsert_node_doc("resource", "Document", "n", {"title": "alpha"})
    with _raw(path) as conn:
        conn.execute("UPDATE doc_sources SET ingested_at = '2'")
        conn.execute("CREATE TEMP TABLE scratch(x)")
    store.keyword_search("alpha", pack_ids=["p"])
    assert store._fts_scope_cache._map is kept
    assert store._fts_scope_cache.counts["hits"] == hits + 1
    assert _counts(store) == (1, 0)


def test_packs_that_no_row_has_leave_the_map(store, path):
    """지도에 남는 팩 이름은 행이 있는 팩뿐이다. 팩을 계속 바꾸어도 지도가 커지지 않는다."""
    _fill(store, 3)
    store.upsert_source("orphan", "alpha", {"pack_id": "gone"})
    with _raw(path) as conn:
        conn.execute("DELETE FROM doc_sources WHERE source_id = 'orphan'")
    for i in range(5):
        store.upsert_source("p0", "alpha", {"pack_id": f"pack{i}"})
        assert [h["source_id"] for h in store.keyword_search("alpha", pack_ids=[f"pack{i}"])] == ["p0"]
        assert set(store._fts_scope_cache._map.rows.packs) == {b"p", f"pack{i}".encode()}
    assert _counts(store) == (1, 4)
    _agree(store, path)


def test_a_real_pack_move_repairs_the_map(env):  # noqa: F811
    with env.shared.unit_of_work():
        env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
        env.docs.upsert_source("a", "searchable source", {"pack_id": "alpha", "node_id": "a"})

    def found(pack):
        return [h["source_id"] for h in env.docs.keyword_search("searchable", pack_ids=[pack])]

    assert (found("alpha"), found("destination-long")) == (["a"], [])
    assert _apply_move(env, _plan_move(env))["verified"]
    assert (found("alpha"), found("destination-long")) == ([], ["a"])
    assert _counts(env.docs) == (1, 1)
    assert _rows(env.docs._fts_scope_cache._map.rows) == _rows(_built(env.shared.db_path))


def test_a_real_pack_delete_repairs_the_map(single):  # noqa: F811
    built, settings = single
    graph, docs, vec, sql = stores = _make_four(settings)
    try:
        _guarded_source_write(stores, built.pack_id)
        before = _counts(docs)
        with principal_scope(Principal(user_id=built.owner, is_local=True, disabled=False)):
            delete_pack(built.pack_id, graph, docs, vec, sql=sql)
        assert docs.keyword_search("needle", pack_ids=[built.pack_id]) == []
        assert _counts(docs) == (before[0], before[1] + 1)
        assert _rows(docs._fts_scope_cache._map.rows) == _rows(_built(built.root / "single.db"))
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# 비용
# ---------------------------------------------------------------------------


def _steps(store) -> int:
    """검색 한 번이 돈 SQLite 가상 기계 명령 수."""
    conn, count = store._fts_read.holder.conn, [0]
    store._fts_scope_cache._drop_entries()  # 구절도 매번 다시 읽는다(#837). 지도는 남는다.

    def tick() -> int:
        count[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        store.keyword_search("zzznone", pack_ids=["p"])
    finally:
        conn.set_progress_handler(None, 0)
    return count[0]


@pytest.mark.parametrize("analyzed", [False, True], ids=["plain", "analyzed"])
def test_sql_work_after_a_write_follows_the_changed_rows(tmp_path, analyzed):
    def measure(size: int) -> dict[str, int]:
        store = _store(tmp_path / f"{size}.db")
        writes = {
            "same": (lambda: None, (0, 0)),
            "changed 1": (lambda: _fill(store, 1), (0, 1)),
            "changed 30": (lambda: _fill(store, 30), (0, 1)),
            "unrelated": (lambda: store.upsert_node_doc("resource", "Document", "n", {"title": "t"}), (0, 0)),
            "build": (store._fts_scope_cache.clear, (1, 0)),
        }
        got = {}
        try:
            _fill(store, size)
            if analyzed:
                store._conn.execute("ANALYZE")
            store._conn.commit()
            for key, (write, expected) in writes.items():
                store.keyword_search("zzznone", pack_ids=["p"])
                before = _counts(store)
                write()
                first = _steps(store)
                # 같은 검색을 다시 돈 값은 지도 밖의 일(FTS5 세그먼트마다 도는 구절 조회)이다.
                got[key] = first - _steps(store)
                after = _counts(store)
                assert (after[0] - before[0], after[1] - before[1]) == expected, key
            return got
        finally:
            store.close()

    small, large = measure(100), measure(1000)
    # 원문이 열 배여도 전체 구축만 늘어난다. 여유 20은 색인 페이지를 넘는 차이다.
    assert large["build"] > 5 * small["build"]
    for key in ("same", "changed 1", "changed 30", "unrelated"):
        assert large[key] <= small[key] + 20, (key, small, large)
        assert large[key] < large["build"] / 2, (key, small, large)
    for got in (small, large):
        assert max(got["same"], got["unrelated"]) <= 20 < got["changed 1"] < got["changed 30"], (small, large)


def test_many_changes_build_the_map_again(store, path, monkeypatch):
    """바뀐 원문이 많으면 하나씩 찾아 고치는 것보다 전체를 읽는 것이 싸다."""
    _fill(store, 20)
    _agree(store, path)
    monkeypatch.setattr(frank, "REPAIR_FLOOR", 5)
    _fill(store, 5)
    _agree(store, path)
    assert _counts(store) == (1, 1)
    _fill(store, 6)
    _agree(store, path)
    assert _counts(store) == (2, 1)
    monkeypatch.setattr(frank, "REPAIR_SHARE", 2)
    _fill(store, 10)
    _agree(store, path)
    assert _counts(store) == (2, 2)


# ---------------------------------------------------------------------------
# 기록을 믿을 수 없는 경우
# ---------------------------------------------------------------------------


def _rewrite_history(path):
    """백업 복원처럼 같은 번호가 다른 이력에서 다시 쓰였다."""
    with _raw(path) as conn:
        last = _last(conn)
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p3'")
        conn.execute(f"DELETE FROM {changes.TABLE} WHERE seq >= ?", (last,))
        conn.executemany(f"INSERT INTO {changes.TABLE}(seq, tag) VALUES (?, random())", [(last,), (last + 1,)])


def _shorter_history(path):
    with _raw(path) as conn:
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p3'")
        conn.execute(f"DELETE FROM {changes.TABLE} WHERE seq > 5")


def _outrun(path):
    """그 사이의 변경이 기록의 한도를 넘었다."""
    with _raw(path) as conn:
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p3'")
        conn.execute(f"INSERT INTO {changes.TABLE}(seq, tag) VALUES (?, 1)", (_last(conn) + changes.KEPT,))


def _triggers_off_and_on(path):
    """트리거를 지운 사이의 쓰기는 기록되지 않는다. 같은 정의로 되살리고 새 기록이 이어져도 옛 지도를 고쳐 쓰지
    않는다."""
    with _raw(path) as conn:
        for name in changes.TRIGGERS:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p3'")
        for sql in changes.TRIGGERS.values():
            conn.execute(sql)
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p5'")


def _fts_only_write(path):
    """원문을 거치지 않고 FTS 행만 바꾼다. 행 수와 토큰 합은 그대로다."""
    with _raw(path) as conn:
        last = _last(conn)
        conn.execute("DELETE FROM doc_sources_fts WHERE rowid = 4")
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) SELECT source_id, replace(text, 'alpha', 'ghost') "
                     "FROM doc_sources WHERE source_id = 'p3'")
        assert _last(conn) == last


def _fts_only_write_and_a_source_write(path):
    """보통 쓰기가 함께 있으면 FTS5의 행 수와 토큰 합이 고친 지도와 어긋난다."""
    with _raw(path) as conn:
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('p3', 'alpha ghost')")
        conn.execute("UPDATE doc_sources SET metadata = '{\"pack_id\": \"q\"}' WHERE source_id = 'p5'")


@pytest.mark.parametrize("change", [
    _rewrite_history, _shorter_history, _outrun, _triggers_off_and_on, _fts_only_write,
    _fts_only_write_and_a_source_write])
def test_an_unusable_log_builds_the_map_again(store, path, change, monkeypatch):
    # 바뀐 건수의 한도가 아니라 기록의 검사가 가려내야 한다.
    monkeypatch.setattr(frank, "REPAIR_FLOOR", changes.KEPT * 4)
    _fill(store, 20)
    _agree(store, path)
    change(path)
    _agree(store, path)
    assert _counts(store) == (2, 0)
    # 그 뒤의 쓰기는 다시 고쳐 쓴다.
    store.upsert_source("p4", "alpha ghost", {"pack_id": "q"})
    _agree(store, path)
    assert _counts(store) == (2, 1)


def _refill(conn):
    """색인을 비우고 원문에서 다시 채운다. 행마다 rowid가 바뀐다."""
    conn.execute("DELETE FROM doc_sources_fts")
    conn.execute("INSERT INTO doc_sources_fts(source_id, text) SELECT source_id, text FROM doc_sources "
                 "ORDER BY source_id DESC")
    conn.execute(REBUILD)


def _renumber(conn):
    conn.execute("UPDATE doc_sources_fts SET rowid = 900 WHERE source_id = 'p3'")
    conn.execute(REBUILD)


@pytest.mark.parametrize("text", ["alpha word3", "!!!"], ids=["words", "no-token"])
def test_product_writes_of_the_index_alone_are_seen(store, path, text):
    """원문을 쓰지 않고 FTS 표만 고치면서 기록도 남기지 않는 제품 경로는 고아 행 정리와 빈 색인 채우기 둘이다.

    둘 다 행 수를 바꾼다. 색인 갱신(#1367)은 기록을 남기므로 ``test_issue1367_source_fts.py``가 본다.
    """
    _fill(store, 10)
    for i in range(3):
        store.upsert_source(f"q{i}", text, {"pack_id": "q"})
    with _raw(path) as conn:
        conn.execute("DELETE FROM doc_sources WHERE source_id IN ('q0', 'q1')")
    _agree(store, path)
    other = _store(path)
    try:
        assert other.prune_orphan_source_fts()["deleted"] == 2
        assert other._fts_scope_cache is not None
    finally:
        other.close()
    _agree(store, path)
    assert _counts(store) == (2, 0)
    with _raw(path) as conn:
        conn.execute("DELETE FROM doc_sources_fts")
    # ``_agree``는 저장소를 새로 열어 색인을 채우므로 빈 색인의 지도는 먼저 만든다.
    assert store.keyword_search("alpha", pack_ids=["p"]) == []
    assert _counts(store) == (3, 0)
    _agree(store, path)
    assert _counts(store) == (4, 0)
    assert len(store.keyword_search("alpha", pack_ids=["p"])) == 10


def test_both_marks_in_the_index_table_live_and_go_together(env):  # noqa: F811
    """#918의 인증과 #955의 표지는 ``%_data``의 다른 id에 있다. ``optimize``와 ``integrity-check``는 둘을 남기고
    ``rebuild``는 둘을 지운다. 다음 원문 저장이 둘을 다시 만든다."""
    docs, conn = env.docs, env.shared.connection()
    ids = {rowid_guard._MARK_ID, rowid_guard._DIRTY_ID, changes._MARK_ID}
    assert len(ids) == 3

    def write(source_id):
        with env.shared.unit_of_work():
            env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
            docs.upsert_source(source_id, "searchable", {"pack_id": "alpha"})

    def state() -> tuple[set[int], bool, bool]:
        # FTS5의 세그먼트 id는 1 << 37 이상이다.
        held = {r[0] for r in conn.execute("SELECT id FROM doc_sources_fts_data WHERE id > 10 AND id < 1 << 37")}
        with env.shared.unit_of_work():
            return held, changes.installed(conn), rowid_guard.load(conn, "doc_sources_fts") is not None

    def command(name):
        conn.execute(f"INSERT INTO doc_sources_fts(doc_sources_fts) VALUES ('{name}')")
        conn.commit()

    write("s1")
    assert state() == (ids, True, True)
    command("integrity-check")
    assert state() == (ids, True, True)
    write("s2")
    command("optimize")
    # 구조 레코드가 바뀌므로 인증은 무효지만 두 행은 남는다.
    assert state() == (ids, True, False)
    command("rebuild")
    assert state() == (set(), False, False)
    write("s3")
    assert state() == (ids, True, True)
    command("integrity-check")
    assert sorted(h["source_id"] for h in docs.keyword_search("searchable", pack_ids=["alpha"])) == ["s1", "s2", "s3"]
    assert _rows(docs._fts_scope_cache._map.rows) == _rows(_built(env.shared.db_path))


@pytest.mark.parametrize("change", [_refill, _renumber])
def test_a_rebuild_of_the_index_is_never_missed(store, path, change):
    """``rebuild``는 FTS5의 레코드를 처음 값으로 되돌린다. 그래서 그 값이 앞선 ``rebuild`` 뒤와 같을 수 있다."""
    _fill(store, 20)
    with _raw(path) as conn:
        conn.execute(REBUILD)
        assert not changes.installed(conn)
        changes.install(conn)  # FTS5의 레코드는 ``rebuild`` 직후의 값 그대로다.
    records = "SELECT id, block FROM doc_sources_fts_data WHERE id IN (1, 10) ORDER BY id"
    before = store._conn.execute(records).fetchall()
    _agree(store, path)
    with _raw(path) as conn:
        change(conn)
    assert [tuple(r) for r in store._conn.execute(records)] == [tuple(r) for r in before]
    assert not changes.installed(store._conn)
    _agree(store, path)
    # 다음 원문 저장이 기록을 다시 만들고, 그 뒤는 다시 고쳐 쓴다.
    store.upsert_source("p4", "alpha ghost", {"pack_id": "q"})
    assert changes.installed(store._conn)
    _agree(store, path)
    store.upsert_source("p5", "alpha ghost", {"pack_id": "q"})
    _agree(store, path)
    assert _counts(store) == (3, 1)


def _drop_one(conn):
    conn.execute(f"DROP TRIGGER {changes.TABLE}_au")


def _alter_one(conn):
    name = f"{changes.TABLE}_ad"
    conn.execute(f"DROP TRIGGER {name}")
    conn.execute(changes.TRIGGERS[name].replace("OLD.source_id", "NULL"))


def _foreign_trigger(conn):
    conn.execute(f"CREATE TRIGGER other AFTER INSERT ON {changes.TABLE} BEGIN "
                 f"UPDATE {changes.TABLE} SET source_id = NULL WHERE seq = NEW.seq; END")


def _other_table(conn):
    for name in changes.TRIGGERS:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute(f"DROP TABLE {changes.TABLE}")
    conn.execute(changes.TABLE_DDL.replace("source_id TEXT", "source_id BLOB"))
    for sql in changes.TRIGGERS.values():
        conn.execute(sql)


@pytest.mark.parametrize("damage", [_drop_one, _alter_one, _foreign_trigger, _other_table])
def test_other_definitions_fall_back_and_the_next_source_write_restores_them(store, path, damage):
    _fill(store, 20)
    _agree(store, path)
    with _raw(path) as conn:
        damage(conn)
    for value in ("q", "r"):
        with _raw(path) as conn:
            conn.execute("UPDATE doc_sources SET metadata = ? WHERE source_id = 'p3'", (f'{{"pack_id": "{value}"}}',))
            assert not changes.installed(conn)
        _agree(store, path)
        assert not isinstance(store._fts_scope_cache._map.token, changes.Position)
    assert _counts(store) == (3, 0)
    store.upsert_source("p4", "alpha ghost", {"pack_id": "q"})
    assert changes.installed(store._conn)
    _agree(store, path)
    store.upsert_source("p5", "alpha ghost", {"pack_id": "q"})
    _agree(store, path)
    assert _counts(store) == (4, 1)


def test_a_docsize_row_removed_after_the_map_is_cached(store, path):
    """그림자 표를 직접 고치는 SQL은 지원하지 않는다. 그 행이 맞는 구절을 처음 찾는 질의는 FTS5가 오류를 내고, 맞지 않는
    질의의 답은 그대로다. 지도를 새로 만들면 모든 질의가 오류다."""
    _fill(store, 20)
    want = _shape(store.keyword_search("word3", pack_ids=["p"]))
    with _raw(path) as conn:
        assert conn.execute("SELECT c0 FROM doc_sources_fts_content WHERE id = 3").fetchone()[0] == "p2"
        conn.execute("DELETE FROM doc_sources_fts_docsize WHERE id = 3")
    assert want and _shape(store.keyword_search("word3", pack_ids=["p"])) == want
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        store.keyword_search("word2", pack_ids=["p"])
    store._fts_scope_cache.clear()
    with pytest.raises(RuntimeError, match="docsize"):
        store.keyword_search("word3", pack_ids=["p"])


@pytest.mark.parametrize("floor", [frank.REPAIR_FLOOR, 0], ids=["repaired", "built"])
def test_an_old_snapshot_gets_its_own_rows(store, path, floor, monkeypatch):
    """느린 검색이 옛 스냅숏을 쥔 동안 다른 검색이 새 지도를 둔 경우. 느린 검색은 자기 지도로 답하고, 새 지도를
    밀어내지 않는다(#1253). 그래서 다음 검색은 만들지도 고치지도 않는다."""
    monkeypatch.setattr(frank, "REPAIR_FLOOR", floor)
    _fill(store, 20)
    store.keyword_search("alpha", pack_ids=["p"])
    cache = store._fts_scope_cache
    scope = frank.Scope(PACK_EXPR, ("p",))
    with contextlib.closing(sqlite3.connect(path)) as slow:
        slow.execute("BEGIN")
        old = changes.position(slow)
        want = _rows(frank._all_rows(slow, PACK_EXPR))
        store.upsert_source("p3", "alpha ghost", {"pack_id": "q"})
        store.keyword_search("alpha", pack_ids=["p"])
        newer = cache._map
        assert newer.token.seq > old.seq
        for _ in range(2):
            ranked = frank.rank(slow, "alpha", scope, committed=True, open_cache=lambda: cache.bind(old, 0))
            assert ranked.rowids.tolist() == frank.rank(slow, "alpha", scope, committed=True).rowids.tolist()
        assert _rows(cache.bind(old, 0).row_map(slow, PACK_EXPR, frank._whole_totals(slow, committed=True))) == want
        assert cache._map is newer
    counts = _counts(store)
    assert counts == ((1, 1) if floor else (2, 0))
    _agree(store, path)
    assert _counts(store) == counts


def test_an_early_search_with_the_newer_snapshot_puts_its_map(store, path):
    """먼저 시작했어도 스냅숏을 늦게 잡았으면 더 새 지도다. 시작한 순서만으로 버리지 않는다."""
    _fill(store, 20)
    _agree(store, path)
    cache = store._fts_scope_cache
    store.upsert_source("p3", "alpha ghost", {"pack_id": "q"})
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("BEGIN")
        now = changes.position(conn)
        cache.bind(now, 0).row_map(conn, PACK_EXPR, frank._whole_totals(conn, committed=True))
    assert cache._map.token == now
    assert _counts(store) == (1, 1)


def test_a_later_search_puts_its_map_whatever_the_position_says(store, path):
    """백업 복원처럼 기록이 작은 번호로 돌아가면 뒤에 온 검색의 지도가 자리를 얻는다. 번호만 보면 늘 버려진다."""
    _fill(store, 20)
    _agree(store, path)
    _shorter_history(path)
    before = store._fts_scope_cache._map.token.seq
    _agree(store, path)
    assert store._fts_scope_cache._map.token.seq < before
    counts = _counts(store)
    _agree(store, path)
    assert _counts(store) == counts


# ---------------------------------------------------------------------------
# 기록 표를 만드는 시점
# ---------------------------------------------------------------------------


def _drop_log(conn) -> None:
    for name in changes.TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(f"DROP TABLE IF EXISTS {changes.TABLE}")
    conn.commit()


def _schema(conn) -> tuple[bool, int]:
    return changes.installed(conn), conn.execute("PRAGMA main.schema_version").fetchone()[0]


def test_the_first_source_write_creates_the_log(store, path):
    assert store.keyword_search("alpha", pack_ids=["p"]) == []
    store.upsert_node_doc("resource", "Document", "n", {"title": "t"})
    installed, version = _schema(store._conn)
    assert not installed
    store.upsert_source("a", "alpha", {"pack_id": "p"})
    installed, created = _schema(store._conn)
    assert installed and created > version
    store.upsert_source("b", "alpha", {"pack_id": "p"})
    assert _schema(store._conn) == (True, created)
    assert not store._conn.in_transaction
    other = _store(path)
    other.upsert_source("c", "alpha", {"pack_id": "p"})
    other.close()
    assert _schema(store._conn) == (True, created)


def test_a_failed_creation_keeps_the_write(store, path, monkeypatch, caplog):
    monkeypatch.setitem(changes.TRIGGERS, "broken", "CREATE TRIGGER broken")
    store.upsert_source("a", "alpha", {"pack_id": "p"})
    names = {r[0] for r in store._conn.execute("SELECT name FROM sqlite_master")}
    assert not names & {changes.TABLE, *changes.TRIGGERS}
    warned = [r for r in caplog.records if "change log not built" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    # 이 저장소 객체는 다시 시도하지 않는다. 검색은 커밋마다 지도를 새로 만든다.
    monkeypatch.undo()
    store.upsert_source("b", "alpha ghost", {"pack_id": "q"})
    _agree(store, path)
    assert not changes.installed(store._conn)
    other = _store(path)
    other.upsert_source("c", "alpha", {"pack_id": "p"})
    other.close()
    assert changes.installed(store._conn)
    _agree(store, path)


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "setconfig"), reason="needs Python 3.12")
def test_a_defensive_connection_uses_the_log_but_cannot_create_it(store, path, caplog):
    """방어 모드는 그림자 표의 직접 쓰기를 막으므로 표지를 둘 수 없다. 제품은 방어 모드로 쓰지 않는다."""
    store._conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    store.upsert_source("a", "alpha", {"pack_id": "p"})
    assert not changes.installed(store._conn)
    assert len([r for r in caplog.records if "change log not built" in r.getMessage()]) == 1
    other = _store(path)
    other.upsert_source("b", "alpha", {"pack_id": "p"})
    other.close()
    assert changes.installed(store._conn)
    _agree(store, path)
    store.upsert_source("c", "alpha ghost", {"pack_id": "p"})
    _agree(store, path)
    assert _counts(store) == (1, 1)


@pytest.mark.parametrize("options", [[], ["-cmd", ".dbconfig defensive on"]], ids=["default", "defensive"])
def test_the_documented_removal_runs_in_the_sqlite_shell(store, path, options):
    shell = shutil.which("sqlite3")
    if shell is None:
        pytest.skip("no sqlite3 shell")
    _fill(store, 3)
    guide = (Path(__file__).resolve().parent.parent / "docs" / "migrations.md").read_text(encoding="utf-8")
    remove = "BEGIN IMMEDIATE;" + guide.partition("```sql\nBEGIN IMMEDIATE;")[2].partition("```")[0]
    done = subprocess.run([shell, *options, str(path), remove], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
    left = "SELECT count(*) FROM sqlite_master WHERE name LIKE 'doc_source_changes%'"
    assert store._conn.execute(left).fetchone()[0] == 0
    _agree(store, path)
    store.upsert_source("p1", "alpha ghost", {"pack_id": "q"})
    assert changes.installed(store._conn)
    _agree(store, path)


def test_a_creation_that_ends_the_transaction_fails_the_write(store, monkeypatch):
    def lost(conn, certified):
        conn.rollback()
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(changes, "install", lost)
    with pytest.raises(sqlite3.OperationalError):
        store.upsert_source("a", "alpha", {"pack_id": "p"})
    assert store._conn.execute("SELECT count(*) FROM doc_sources").fetchone()[0] == 0


def test_a_log_created_by_another_process_first_is_kept(store, path, monkeypatch):
    """검사와 쓰기 잠금 사이에 다른 프로세스가 만들었으면 다시 만들지 않는다."""
    _fill(store, 1)
    before = _schema(store._conn)
    real, answers = changes.installed, [False]
    monkeypatch.setattr(changes, "installed", lambda conn: answers.pop() if answers else real(conn))
    store.upsert_source("a", "alpha", {"pack_id": "p"})
    assert not answers
    assert _schema(store._conn) == before


def test_a_dropped_table_stops_source_deletes_until_the_next_source_write(store, path):
    _fill(store, 3)
    with _raw(path) as conn:
        conn.execute(f"DROP TABLE {changes.TABLE}")
        with pytest.raises(sqlite3.OperationalError, match=changes.TABLE):
            conn.execute("DELETE FROM doc_sources WHERE source_id = 'p0'")
    store.upsert_source("a", "alpha", {"pack_id": "p"})
    store.delete_sources_with_state(["p0"])
    assert changes.installed(store._conn)
    _agree(store, path)


def test_guarded_write_creates_the_log_and_a_rollback_removes_it(single, monkeypatch):  # noqa: F811
    built, settings = single
    stores = _make_four(settings)
    docs = stores[1]
    try:
        shared = docs.shared_file
        conn = shared.connection()
        # 병합 도구가 기록 표와 트리거를 단일 파일로 옮겼다. 기록이 없던 저장소로 되돌린다.
        assert changes.installed(conn)
        _drop_log(conn)
        assert not changes.installed(conn)
        with pytest.raises(LookupError), shared.unit_of_work():
            shared.validate_pack_writes({built.pack_id: shared.pack_incarnation(built.pack_id)})
            docs.upsert_source("gone", "other", {"pack_id": built.pack_id})
            assert changes.installed(conn)
            raise LookupError
        assert not changes.installed(conn)
        _guarded_source_write(stores, built.pack_id)
        created = _schema(conn)
        assert created[0]
        _guarded_source_write(stores, built.pack_id, "s956")
        assert _schema(conn) == created
        assert _counts(docs) == (1, 1)
        # 노드 색인을 다시 만들면(#942) 스키마 번호가 바뀌므로 지도를 한 번 새로 만들고, 그 뒤는 다시 고친다.
        docs.node_bm25_rebuild()
        assert changes.installed(conn)
        assert len(docs.keyword_search("needle", pack_ids=[built.pack_id])) == 2
        assert _counts(docs) == (2, 1)
        _guarded_source_write(stores, built.pack_id)
        assert _counts(docs) == (2, 2)
        # 이 트리거를 모르는 옛 코드는 쓰기를 거부하고 읽기는 잇는다.
        # 옛 코드는 다른 프로세스이므로 이 연결이 기억한 형태(#1077)를 갖지 않는다.
        monkeypatch.setattr(changes, "TRIGGERS", {})
        del shared.local.known_shape
        with pytest.raises(PackWriteRejectedError, match="unexpected trigger"):
            _guarded_source_write(stores, built.pack_id, "s957")
        assert len(docs.keyword_search("needle", pack_ids=[built.pack_id])) == 2
    finally:
        _close_all(stores)


def _without_the_log(monkeypatch, docs, write) -> None:
    """기록을 지우고, 기록을 만들지 않는 코드로 ``write``를 돌린다."""
    conn = docs.shared_file.connection()
    _drop_log(conn)
    with monkeypatch.context() as patched:
        patched.setattr(LocalSQLDocStore, "_ensure_source_change_log", lambda self, conn: None)
        write()
    assert not changes.installed(conn)


def test_the_creation_carries_only_valid_rowid_certificates(env, monkeypatch):  # noqa: F811
    """#918 인증이 유효하면 기록을 만든 뒤에도 색인 전체를 다시 읽지 않는다. 무효인 인증은 되살리지 않는다."""
    docs, conn = env.docs, env.shared.connection()
    scans = []
    real = rowid_guard.scan_rowids
    monkeypatch.setattr(rowid_guard, "scan_rowids", lambda *args: scans.append(args[1]) or real(*args))
    indexes = ("doc_sources_fts", nbm.FTS)

    def write(source_id):
        with env.shared.unit_of_work():
            env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
            docs.upsert_node_doc("resource", "Document", "a", {"pack_id": "alpha", "title": f"title {source_id}"})
            nbm.drain(conn, docs._row_to_node, 100)
            docs.upsert_source(source_id, "searchable", {"pack_id": "alpha"})

    def certificates():
        with env.shared.unit_of_work():
            return [rowid_guard.load(conn, fts) for fts in indexes]

    _without_the_log(monkeypatch, docs, lambda: write("s1"))
    before = certificates()
    assert None not in before
    scans.clear()
    with env.shared.unit_of_work():
        docs._ensure_source_change_log(conn)
    assert changes.installed(conn)
    assert certificates() == before
    write("s2")
    assert scans == []
    for fts, held in zip(indexes, certificates(), strict=True):
        content = "main.doc_sources_fts_content" if fts == "doc_sources_fts" else None
        vocab = ("temp.source_fts_protection_vinst" if content else f"main.{nbm.VINST}")
        assert (held.dirty, held.high) == real(conn, vocab, f"main.{fts}_docsize", content)

    # 보호를 거치지 않은 FTS 쓰기는 원문 색인의 인증만 무효로 만든다.
    _without_the_log(monkeypatch, docs, lambda: write("s3"))
    conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('direct', 'searchable')")
    conn.commit()
    assert [c is None for c in certificates()] == [True, False]
    with env.shared.unit_of_work():
        docs._ensure_source_change_log(conn)
    assert [c is None for c in certificates()] == [True, False]
    scans.clear()
    write("s4")
    assert len(scans) == 1
