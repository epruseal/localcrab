"""id로 고른 벡터의 거리와 본문을 조각마다 한 번 열어 같은 스냅숏에서 읽는다 (#1482)."""

from __future__ import annotations

import random
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from _vec_helpers import MockEF

from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore

Q = [1.0] + [0.0] * 7


def _open(path, single=False, ann="binary"):
    shared = SharedSqliteFile(str(path)) if single else None
    return SqliteVecStore(str(path), MockEF(8), 8, ann=ann, shared=shared)


def _put(store, rows):
    with store._tx() as conn:
        conn.executemany(store._insert_sql(), [
            store._insert_params(i, f"본문 {i}", {"pack_id": pack, "key": i}, v) for i, pack, v in rows
        ])


class _Watch:
    """조각을 여는 시점에 다른 연결을 끼우거나 읽기 실패를 재현한다."""

    def __init__(self, store, before=None):
        self.conn = store._conn
        self.view = store.read_view(self)
        self.before = before
        self.opened = []
        self.blobs = []

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def blobopen(self, table, column, chunk, *, readonly):
        assert readonly
        self.opened.append(chunk)
        if self.before:
            self.before()
        blob = self.conn.blobopen(table, column, chunk, readonly=readonly)
        self.blobs.append(blob)
        return blob

    def check_closed(self):
        for blob in self.blobs:
            with pytest.raises(sqlite3.ProgrammingError):
                len(blob)

    def commit(self):
        self.check_closed()
        self.conn.commit()

    def rollback(self):
        self.check_closed()
        self.conn.rollback()


def _fail():
    raise sqlite3.OperationalError("조각 열기 실패")


def _both(store, ids):
    """두 자리의 답. 다시 읽기에서 거리가 같은 행의 차례는 따로 시험한다."""
    exact = store._ann_refine_exact(Q, ids)
    assert [h["distance"] for h in exact] == sorted(h["distance"] for h in exact)
    return store.distances_of(Q, ids, ["a", "b"]), sorted(exact, key=lambda h: (h["distance"], h["id"]))


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("ann", ["", "binary"])
def test_answers_match_vec0(tmp_path, single, ann):
    """입력 수와 차례를 바꾸며 모든 필드를 가상 표의 답과 견준다."""
    rng = random.Random(1482)
    with closing(_open(tmp_path / "v.db", single, ann)) as store:
        ids = [f"글{i}" for i in range(88)] + ["a\0b", "따옴\"표'\\"]
        _put(store, [(i, rng.choice("abc"), [rng.uniform(-1, 1) for _ in Q]) for i in ids])
        _put(store, [("tie", "b", Q), ("bad", "a", Q), ("other", "c", Q),
                     ("zero", "a", [0.0] * 8), ("nan", "b", [float("nan")] * 8)])
        with store._tx() as conn:
            conn.execute(f"UPDATE {store._table} SET metadata = '{{' WHERE node_id = 'bad'")
        for n in (0, 1, 13, 90, 150):
            wanted = rng.choices(ids, k=n) + ["bad", "tie", "bad", "other", "zero", "nan", "missing"]
            rng.shuffle(wanted)
            direct, fallback = _Watch(store), _Watch(store, _fail)
            near, exact = _both(direct.view, wanted)
            assert (near, exact) == _both(fallback.view, wanted)
            assert len(direct.opened) == 5 and len(fallback.opened) == 2
            assert [h["id"] for h in exact if h["distance"] == 0] == sorted(
                i for i in wanted if i in ("bad", "tie", "other"))
            assert all(h["document"] == f"본문 {h['id']}" for h in exact)
            assert [h["id"] for h in near if h["distance"] == 0] == list(
                dict.fromkeys(i for i in wanted if i in ("bad", "tie")))
            for hits in near, exact:
                assert not {"nan", "zero", "missing"}.intersection(h["id"] for h in hits)
                bad = next(h for h in hits if h["id"] == "bad")
                assert bad["metadata"] == {} and bad["property_decode_error"] is True
            direct.check_closed()
            assert not conn.in_transaction


def test_rows_with_the_same_distance_come_as_in_the_exact_knn(tmp_path):
    """팩을 적지 않은 질의도 캐시가 있을 때와 없을 때의 차례가 같다."""
    with closing(_open(tmp_path / "v.db")) as store:
        _put(store, [(f"n{i}", "ab"[i % 3 == 0], [Q, Q[::-1]][i % 2]) for i in range(1800)])
        store.delete(["n1700", "n1702"])
        _put(store, [("late", "a", Q)])
        ids = [f"n{i}" for i in range(1800)] + ["late"]
        random.Random(3).shuffle(ids)
        exact = [(h["id"], h["distance"]) for h in store._knn(Q, 1799, None)]
        assert [(h["id"], h["distance"]) for h in store._ann_refine_exact(Q, ids)] == exact
        store._ann_coarse_k = 1799
        assert [h["id"] for h in store.query("질문", 1700)] == [h["id"] for h in store._knn(store._ef(["질문"])[0], 1700, None)]


@pytest.mark.parametrize("refine", [False, True])
def test_same_slot_in_another_commit(tmp_path, refine):
    """자리 번호를 읽은 뒤 그 자리에 다른 벡터가 들어가도 처음 거리로 답한다."""
    path = tmp_path / "v.db"
    with closing(_open(path)) as store, closing(_open(path)) as writer:
        _put(writer, [("first", "a", Q), ("keep", "a", Q)])

        def slot():
            sql = f"SELECT chunk_id, chunk_offset FROM {writer._table}_rowids WHERE id != 'keep'"
            return tuple(writer._conn.execute(sql).fetchone())

        def replace():
            before = slot()
            writer.delete(["first"])
            _put(writer, [("second", "a", Q[::-1])])
            assert slot() == before

        watch = _Watch(store, replace)
        view = watch.view
        got = view._ann_refine_exact(Q, ["first"]) if refine else view.distances_of(Q, ["first"], ["a"])
        assert len(watch.opened) == 1
        assert [(h["id"], h["distance"]) for h in got] == [("first", 0.0)]
        assert not store._conn.in_transaction
        assert store.distances_of(Q, ["second"], ["a"])[0]["distance"] == 1.0


@pytest.mark.parametrize("read", ["_ann_refine_exact", "query"])
def test_two_vectors_of_one_commit_are_scored_from_one_state(tmp_path, read):
    """첫 거리를 읽은 뒤에 한 커밋이 두 벡터를 맞바꿔도 두 거리는 같은 때의 것이다(#1486의 재현 3)."""
    path = tmp_path / "v.db"
    with closing(_open(path)) as store, closing(_open(path)) as writer:
        near = store._ef(["질문"])[0]
        far = [-x for x in near]
        _put(writer, [("left", "a", near), ("right", "b", far)])
        counts = []

        class Swap(_Watch):
            def execute(self, sql, *args):
                if "vec_distance_cosine" in sql:
                    counts.append(sql)
                    if len(counts) == 2:
                        writer.upsert_precomputed(["새 글"] * 2, [{"pack_id": "a"}, {"pack_id": "b"}], ["left", "right"], [far, near])
                return self.conn.execute(sql, *args)

        hits = getattr(Swap(store).view, read)(*(("질문", 2) if read == "query" else (near, ["left", "right"])))
        assert len(counts) == 2
        assert {h["id"]: round(h["distance"], 5) for h in hits} == {"left": 0.0, "right": 2.0}
        assert [h["id"] for h in store.query("질문", 1)] == ["right"]


def test_outer_snapshot_and_query(tmp_path):
    """이미 열린 구간은 호출자가 닫는다. 단일 파일 질의도 다시 시작하지 않는다."""
    with closing(_open(tmp_path / "v.db", True)) as store:
        _put(store, [("one", "a", Q), ("two", "a", Q[::-1])])
        watch = _Watch(store)
        assert watch.view.query("질문", 1)
        assert len(watch.opened) == 1
        with store._shared.unit_of_work() as conn:
            _put(store, [("mine", "b", Q)])
            assert all(_both(watch.view, ["mine"]))
            assert conn.in_transaction
            watch.check_closed()
            broken = _Watch(store, _fail)
            assert _both(broken.view, ["mine"]) == _both(watch.view, ["mine"])
            assert conn.in_transaction  # 읽기가 실패해도 호출자의 쓰기를 되돌리지 않는다.
        assert store.get_by_id("mine")


def test_a_connection_that_refuses_transactions_still_answers(tmp_path):
    """스냅숏을 열지 못하면 행마다 읽는 전의 길로 답한다."""
    with closing(_open(tmp_path / "v.db")) as store:
        _put(store, [("one", "a", Q), ("two", "b", Q[::-1])])
        expected = _both(store, ["two", "one"])
        store._conn.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY
                                   if action == sqlite3.SQLITE_TRANSACTION else sqlite3.SQLITE_OK)
        assert _both(store, ["two", "one"]) == expected and len(expected[1]) == 2
        store._conn.set_authorizer(None)


def test_partial_read_and_epoch_failure(tmp_path, caplog):
    """두 번째 조각을 못 열면 처음부터 다시 읽는다. 판본 검사 실패 뒤에도 연결을 쓸 수 있다."""
    caplog.set_level("INFO", logger=SqliteVecStore.__module__)
    with closing(_open(tmp_path / "v.db")) as store:
        _put(store, [("one", "a", Q), ("two", "b", Q[::-1])])

        def fail_second():
            if len(watch.opened) == 2:
                watch.check_closed()
                _fail()

        def check_epoch(conn):
            assert conn.in_transaction
            watch.check_closed()
            raise RuntimeError("판본 변경")

        watch = _Watch(store, fail_second)
        ids = ["two", "one"]
        hits = watch.view.distances_of(Q, ids, ["a", "b"])
        assert len(watch.opened) == 2 and len(watch.blobs) == 1
        assert [(h["id"], h["distance"]) for h in hits] == [("two", 1.0), ("one", 0.0)]
        assert "code=chunk_points_unused reason=OperationalError" in caplog.text and "실패" not in caplog.text
        with pytest.raises(RuntimeError, match="판본 변경"):
            watch.view.distances_of(Q, ids, ["a"], version=SimpleNamespace(check_epoch=check_epoch))
        assert not store._conn.in_transaction
        assert store.query("질문", 1)


def test_a_table_of_another_dimension_gives_no_distance(tmp_path):
    """설정의 차원이 표와 다르면 조각에서 엉뚱한 자리를 읽지 않고 vec0의 오류를 낸다."""
    path = str(tmp_path / "v.db")
    with closing(SqliteVecStore(path, MockEF(16), 16)) as store:
        _put(store, [("one", "a", Q + Q)])
    with closing(_open(path)) as store:
        for read in (lambda: store.distances_of(Q, ["one"], ["a"]), lambda: store._ann_refine_exact(Q, ["one"])):
            with pytest.raises(sqlite3.OperationalError):
                read()


@pytest.mark.parametrize("shadow", ["rowids", "chunks", "auxiliary"])
def test_a_temporary_table_does_not_take_the_place_of_a_shadow_table(tmp_path, shadow):
    with closing(_open(tmp_path / "v.db")) as store:
        _put(store, [("one", "a", Q), ("two", "a", Q[::-1])])
        expected = _both(store, ["one", "two"])
        name = f"{store._table}_{shadow}"
        store._conn.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM main.{name} WHERE 0")
        watch = _Watch(store)
        assert _both(watch.view, ["one", "two"]) == expected and len(watch.opened) == 2


@pytest.mark.parametrize("lost", ["chunks", "auxiliary"])
def test_a_damaged_row_gives_what_vec0_gives(tmp_path, lost):
    """팩이나 본문을 담은 행이 없으면 vec0의 답이나 오류를 그대로 낸다. 행을 조용히 빼지 않는다."""
    with closing(_open(tmp_path / "v.db")) as store:
        _put(store, [("one", "a", Q)])
        expected = store._ann_refine_exact(Q, ["one"])
        with store._tx() as conn:
            conn.execute(f"DELETE FROM {store._table}_{lost}")
        watch = _Watch(store)
        with pytest.raises(sqlite3.OperationalError):
            watch.view.distances_of(Q, ["one"], ["a"])
        if lost == "chunks":
            assert expected and watch.view._ann_refine_exact(Q, ["one"]) == expected
        else:
            with pytest.raises(sqlite3.OperationalError):
                watch.view._ann_refine_exact(Q, ["one"])
        assert not watch.opened


@pytest.mark.parametrize("layout", ["reversed", "ordinary", "temporary", "no_partition", "no_pack"])
def test_other_layout_uses_original_read(tmp_path, layout):
    """열 순서, 그림자 표, 팩 칸이 다른 표에 고정된 열 번호를 쓰지 않는다."""
    with closing(_open(tmp_path / "v.db", ann="")) as store:
        table = store._table
        ddl = store._create_table_sql()
        if layout in ("ordinary", "temporary"):
            kind = "TEMP TABLE" if layout == "temporary" else "TABLE"
            ddl = (f"CREATE {kind} {table}(node_id TEXT PRIMARY KEY, pack_id TEXT, embedding BLOB,"
                   " document TEXT, metadata TEXT)")
        elif layout == "reversed":
            ddl = ddl.replace("+document TEXT, +metadata TEXT", "+metadata TEXT, +document TEXT")
        elif layout == "no_partition":
            ddl = ddl.replace("partition key", "")
        else:
            ddl = ddl.replace("pack_id TEXT partition key, ", "")
        with store._tx() as conn:
            if layout != "temporary":
                conn.execute(f"DROP TABLE {table}")
            conn.execute(ddl)
            if layout == "no_pack":
                conn.execute(f"INSERT INTO {table} VALUES (?, ?, ?, ?)", ("one", store._serialize(Q), "본문 one", "{}"))
            else:
                conn.execute(store._insert_sql(), store._insert_params("one", "본문 one", {"pack_id": "a"}, Q))
        watch = _Watch(store)
        assert watch.view._ann_refine_exact(Q, ["one"])[0]["document"] == "본문 one"
        if layout != "no_pack":
            assert watch.view.distances_of(Q, ["one"], ["a"])[0]["metadata"] == {"pack_id": "a"}
        assert not watch.opened
