"""공간으로 좁힌 질의가 행마다 메타데이터를 읽지 않는다 (#1307).

벡터는 ANN 캐시가 행마다 공간의 번호를 들고, 원문 낱말 검색은 행 지도가 공간을 든다. 배열은 후보만 고르므로,
어느 길로 가도 모든 행을 읽어 고른 정확한 답과 같아야 한다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import numpy as np
import pytest

from opencrab.grammar.manifest import SPACES
from opencrab.ontology.query import _build_where
from opencrab.pack.load import _vec_meta_update
from opencrab.stores import sqlite_vec_store as vs
from opencrab.stores._single_file import SharedSqliteFile

DIM = 32
MANY = ["big", *(f"p{i:02d}" for i in range(40))]
FEW = ["p01", "big", "p02"]
SCOPES = [MANY, FEW, ["big"]]
NAMES = [*SPACES, "not-in-the-grammar"]


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    built = World(tmp_path / "v.db", getattr(request, "param", "single"))
    yield built
    built.close()


class World:
    """행이 1,640개인 저장소. 넷째 행마다 앞 행과 벡터가 같고, 공간이 없거나 글자가 아닌 행이 섞여 있다."""

    def __init__(self, path, mode, ann="binary"):
        self.path, self.mode, self.ann = str(path), mode, ann
        self.stores = []
        self.vec = self.open()
        rng = np.random.default_rng(7)
        self.rows = {}
        last = None
        for i in range(1640):
            vector = last if i % 4 == 3 else rng.standard_normal(DIM).astype(np.float32)
            last = vector
            # 뒤의 공간일수록 드물다. "evidence"가 아닌 것이 큰 팩에 한 줄뿐인 공간도 있다.
            space = NAMES[min(int(rng.geometric(0.45)) - 1, len(NAMES) - 1)]
            self.rows[f"n{i:04d}"] = ("big" if i % 2 else MANY[1 + i // 2 % 40], space, vector)
        for i, odd in enumerate([None, 7, ["claim"], ""]):
            self.rows[f"odd{i}"] = ("big", odd, rng.standard_normal(DIM).astype(np.float32))
        self.write(self.rows)

    def open(self, **kw):
        shared = SharedSqliteFile(self.path) if self.mode == "single" else None
        store = vs.SqliteVecStore(self.path, lambda texts: [self.q.tolist() for _ in texts], DIM, ann=self.ann,
                                  shared=shared, **kw)
        self.stores.append(store)
        return store

    q = np.random.default_rng(3).standard_normal(DIM).astype(np.float32)

    def close(self):
        for store in self.stores:
            store.close()

    def write(self, rows, store=None):
        (store or self.vec).upsert_precomputed(
            [f"글 {i}" for i in rows],
            [{"pack_id": pack} if space is None else {"pack_id": pack, "space": space} for pack, space, _ in rows.values()],
            list(rows), [vector.tolist() for *_, vector in rows.values()])

    def sql(self, statement, *params):
        """다른 연결의 쓰기."""
        import sqlite_vec

        conn = sqlite3.connect(self.path)
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            assert conn.execute(statement, params).rowcount != 0
            conn.commit()
        finally:
            conn.close()

    def expected(self, packs, spaces, n=10):
        """모든 행을 읽어 고른 (거리, id)."""
        def distance(v):
            return 1 - float(v @ self.q) / float(np.linalg.norm(v) * np.linalg.norm(self.q))
        return sorted((round(distance(v), 5), i) for i, (pack, space, v) in self.rows.items()
                      if pack in packs and isinstance(space, str) and space in spaces)[:n]

    def ask(self, packs, spaces, n=10, store=None):
        return (store or self.vec).query("q", n, _build_where(spaces=spaces, pack_ids=packs))

    def check(self, packs, spaces, n=10, store=None):
        want, got = self.expected(packs, spaces, n + 4), self.ask(packs, spaces, n, store)
        assert [round(hit["distance"], 5) for hit in got] == pytest.approx([d for d, _ in want[:n]], abs=2e-5)
        # 거리가 같은 행은 어느 것이 와도 된다. 그래서 끝에 걸린 짝까지 놓고 본다.
        assert len({hit["id"] for hit in got}) == len(got)
        assert {hit["id"] for hit in got} <= {i for _, i in want}
        assert all(hit["metadata"]["space"] in spaces and hit["metadata"]["pack_id"] in packs for hit in got)

    def check_all(self, store=None):
        for packs in SCOPES:
            for name in NAMES:
                self.check(packs, [name], store=store)
            self.check(packs, ["claim", NAMES[4], "not-in-the-grammar"], store=store)

    def warm(self, store=None):
        (store or self.vec).warm()
        assert (store or self.vec)._ann_cache.spaces.all()


def _judged(monkeypatch):
    """메타데이터를 풀어 판정한 행을 센다."""
    seen, real = [], vs._matches

    def counted(predicate, meta, row_id):
        seen.append(row_id)
        return real(predicate, meta, row_id)

    monkeypatch.setattr(vs, "_matches", counted)
    return seen


both = pytest.mark.parametrize("world", ["single", "five"], indirect=True)


@both
def test_every_space_and_scope_gives_the_exact_answer(world, monkeypatch):
    """배열이 없을 때, 질의가 채울 때, 데운 뒤가 모두 같다. 문법에 없는 이름과 공간 없는 행도 본다."""
    world.check_all()
    world.warm()
    world.check_all()
    monkeypatch.setattr(world.vec, "_exact_filtered", None)  # 아래 질의는 정확 검색으로 넘어가지 않는다.
    seen = _judged(monkeypatch)
    odd = sum(not isinstance(space, str) or space not in SPACES for _, space, _ in world.rows.values())
    for packs in (MANY, ["big"]):
        for name in NAMES:
            seen.clear()
            world.check(packs, [name])
            assert len(seen) <= 40 + odd  # 돌려줄 행과 "읽어서 판정"인 행뿐이다.


@both
def test_the_ids_and_their_order_are_those_of_the_path_that_reads_each_row(world, monkeypatch):
    """거리가 같은 행이 한 팩이나 두 팩에 있어도 팩을 좁힌 질의의 차례까지 같다."""
    world.warm()
    for packs in [*SCOPES[1:], MANY[10:20]]:
        for name in NAMES:
            fast = [(h["id"], h["distance"], h["document"]) for h in world.ask(packs, [name])]
            with monkeypatch.context() as patch:
                patch.setattr(world.vec, "_space_rows", lambda *_: None)
                assert [(h["id"], h["distance"], h["document"]) for h in world.ask(packs, [name])] == fast


@both
def test_rows_of_two_packs_with_one_distance_keep_their_order(tmp_path, monkeypatch, world):
    """팩마다 KNN을 돌려 합치면 뒤집히는 입력. 첫 KNN이 잘려 정확한 검색으로 넘어가는 때다."""
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 64)
    same = -np.roll(world.q, 5)
    world.write({"hitB": ("p02", "lever", same), "hitA": ("p01", "lever", same)})
    world.write({f"block{i}": ("p01", "evidence", world.q) for i in range(64)})
    world.warm()
    for n in (1, 2, 30):
        with monkeypatch.context() as patch:
            patch.setattr(world.vec, "_knn_matching", None)  # 거리가 같아도 모든 행을 읽지는 않는다.
            fast = [h["id"] for h in world.ask(["p02", "p01"], ["lever"], n)]
        with monkeypatch.context() as patch:
            patch.setattr(world.vec, "_space_rows", lambda *_: None)
            assert [h["id"] for h in world.ask(["p02", "p01"], ["lever"], n)] == fast
    assert fast.index("hitA") < fast.index("hitB")  # 팩의 차례와 반대다.


@both
def test_the_candidates_of_many_packs_are_those_of_the_path_that_reads_each_row(world, monkeypatch):
    """후보의 묶음과 차례가 같으므로 근사의 결과도 전과 같다. 읽어서 판정하는 행이 예산을 차지하지 않는 것도 본다."""
    world.write({f"none{i}": (MANY[i % 41], None, world.q) for i in range(200)})
    world.warm()
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 16)
    world.vec._ann_coarse_k = 16
    real, seen = world.vec._scoped_candidates, []
    monkeypatch.setattr(world.vec, "_scoped_candidates",
                        lambda *a, **k: seen.append(real(*a, **k).tolist()) or np.array(seen[-1], dtype=np.int64))
    for name in NAMES:
        fast = [h["id"] for h in world.ask(MANY, [name])]
        with monkeypatch.context() as patch:
            patch.setattr(world.vec, "_fill_ann_spaces", lambda *_: False)
            assert [h["id"] for h in world.ask(MANY, [name])] == fast
        assert seen[-1] == seen[-2] and seen[-1]


def test_the_candidates_are_the_nearest_rows_of_the_space(world):
    """거리가 한 바이트를 넘는 차원에서도 가까운 행부터 고른다."""
    world.warm()
    cache = world.vec._ann_cache
    ham = np.random.default_rng(5).permutation(len(cache.ids))
    where = _build_where(spaces=["claim"], pack_ids=MANY)
    got = world.vec._scoped_candidates(cache, ham, frozenset(MANY), vs._build_predicate(where), 8, pack_only=False,
                                       by_space=vs._space_filter(where, None))
    of_space = [i for i, row in enumerate(cache.ids) if world.rows[row][1] == "claim"]
    assert len(got) >= 8 and sorted(got) == sorted(sorted(of_space, key=ham.__getitem__)[:len(got)])


def test_the_knn_of_one_pack_reads_the_vectors_of_that_pack(world, monkeypatch):
    """팩의 조건이 없으면 sqlite-vec이 모든 팩의 벡터 조각을 읽는다. 답은 같으므로 문장을 본다."""
    world.warm()
    statements = []
    world.vec._conn.set_trace_callback(statements.append)
    world.check(["big"], ["claim"])
    monkeypatch.setattr(world.vec, "_space_rows", lambda *_: None)
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 16)
    world.check(["big"], [NAMES[5]])
    world.vec._conn.set_trace_callback(None)
    by_ids = [s for s in statements if "embedding MATCH" in s and "node_id IN" in s]
    assert len(by_ids) == 2 and all("pack_id = 'big'" in s for s in by_ids)


def test_a_revision_row_is_read_whatever_its_metadata_says(world):
    """개정본을 받을지는 메타데이터의 공간이 아니라 판본이 정한다."""
    world.write({"x": ("p01", "claim", world.q)})
    world.sql("UPDATE vectors_kure_rowids SET id = 'vrev:x' WHERE id = 'x'")
    world.warm()
    cache = world.vec._ann_cache
    assert cache.spaces[cache.ids.index("vrev:x")] == vs._SPACE_READ


@pytest.mark.parametrize("packs", [MANY, ["big"], ["p02", "p11"]])
@both
def test_the_rows_read_do_not_follow_the_size_of_the_store(world, monkeypatch, packs):
    """드문 공간의 두 번째 질의. 고치기 전 코드는 범위의 모든 행을 읽는다."""
    rare = NAMES[5]
    seen = _judged(monkeypatch)
    counts = []
    for extra in (0, 1600):
        world.write({f"x{i}": (MANY[i % 41], "evidence", np.roll(world.q, i % 7 + 1)) for i in range(extra)})
        world.ask(MANY, [rare])  # 첫 질의가 배열을 만들고 채운다.
        seen.clear()
        assert world.ask(packs, [rare])
        counts.append(len(seen))
    assert counts[0] == counts[1] <= 40


@both
def test_a_query_of_one_pack_does_not_read_the_metadata_of_the_others(world, monkeypatch):
    """배열이 없어도(근사를 끈 저장소) 다른 팩의 메타데이터를 읽지 않는다."""
    world.sql("UPDATE vectors_kure_auxiliary SET value01 = '{broken' WHERE rowid IN (SELECT r.rowid FROM"
              " vectors_kure_rowids r JOIN vectors_kure_chunks c USING (chunk_id) WHERE c.partition00 = 'p07')")
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 16)  # 첫 KNN이 드문 공간의 행에 닿지 못하게 한다.
    world.ann = ""
    exact = world.open()
    for store in (exact, world.vec):
        for name in NAMES:
            world.check(["big"], [name], store=store)
            world.check(["p01", "p02", "p03"], [name], store=store)
    statements = []
    exact._conn.set_trace_callback(statements.append)
    world.check(["p01"], [NAMES[5]], store=exact)
    exact._conn.set_trace_callback(None)
    (walk,) = [s for s in statements if "_auxiliary a" in s]
    assert len(exact._conn.execute(walk).fetchall()) == sum(pack == "p01" for pack, *_ in world.rows.values())


@both
def test_a_row_whose_metadata_is_not_json_does_not_hide_the_others(world):
    """깨진 행은 배열이 고르지 않고 읽어서 판정한다. 그 행이 범위에 있어도 다른 행의 답은 전과 같다."""
    world.warm()
    world.sql("UPDATE vectors_kure_auxiliary SET value01 = '{broken' WHERE rowid = (SELECT max(rowid) FROM"
              " vectors_kure_auxiliary)")
    fresh = world.open()
    world.warm(fresh)
    assert fresh._ann_cache.spaces[-1] == vs._SPACE_READ
    world.check(["p01"], ["evidence"], store=fresh)


@both
@pytest.mark.parametrize("second", ["space", "sp\\u0061ce"])
def test_metadata_with_two_space_keys(world, second):
    """Python은 뒤의 값을, SQLite는 앞의 값을 읽는다. 이런 행은 읽어서 판정한다."""
    node = world.expected(["big"], ["evidence"])[0][1]
    world.sql("UPDATE vectors_kure SET metadata = ? WHERE node_id = ? AND pack_id = ?",
              f'{{"pack_id": "big", "space": "evidence", "{second}": "claim"}}', node, "big")
    world.rows[node] = ("big", "claim", world.rows[node][2])
    world.warm()
    world.check_all()


@both
def test_the_word_space_elsewhere_in_the_metadata(world):
    """값이나 안쪽 키가 "space"인 행도 공간을 안다. 이런 행을 읽어서 판정하면 흔한 제목 하나로 모든 행을 읽는다."""
    node = world.expected(["big"], ["evidence"])[0][1]
    world.sql("UPDATE vectors_kure SET metadata = ? WHERE node_id = ? AND pack_id = ?",
              json.dumps({"title": "space", "from": {"space": "claim"}, "pack_id": "big", "space": "evidence"}), node, "big")
    world.warm()
    cache = world.vec._ann_cache
    assert cache.spaces[cache.ids.index(node)] == vs._SPACE_CODES["evidence"]


@both
def test_rows_whose_metadata_names_another_pack(world):
    """vec0의 칸은 이 팩인데 메타데이터의 팩이 다른 행은 답이 아니다. 그 행이 답할 행의 자리를 차지하지 않는다."""
    world.write({"n0": (1, "claim", world.q), "n1": (1, "claim", world.q), "n2": ("1", "claim", np.roll(world.q, 1))})
    world.warm()
    for n in (1, 3):
        assert [hit["id"] for hit in world.ask(["1"], ["claim"], n)] == ["n2"]


@both
def test_a_query_of_few_packs_does_not_build_or_wait(world, monkeypatch):
    """배열이 있던 뒤에도 전체 구축을 시작하지 않고, 다른 스레드의 구축을 기다리지 않는다."""
    world.write({"newest": ("p01", "claim", world.q)})
    world.warm()
    world.vec.delete(["newest"])  # 가장 큰 행 번호가 없어지면 바뀐 행만 고칠 수 없다.
    with monkeypatch.context() as patch:
        built = []
        patch.setattr(world.vec, "_build_ann_cache", lambda: built.append("build"))
        patch.setattr(world.vec, "_load_ann_cache", lambda: built.append("load"))
        with world.vec._ann_cache_lock:
            start = time.monotonic()
            world.check(["big"], ["claim"])
            assert time.monotonic() - start < 2.5
        world.check(["big"], ["claim"])
        assert not built
    world.check(MANY, ["claim"])
    assert world.vec._ann_cache is not None
    world.check(["big"], ["claim"])


@both
def test_a_query_reads_the_spaces_of_its_own_packs_only(world):
    if world.mode == "single":
        world.vec._conn.execute("BEGIN")
    cache = world.vec._get_ann_cache()
    world.vec._conn.rollback()
    world.check(["p01"], ["evidence"])
    known = {world.rows[cache.ids[i]][0] for i in np.flatnonzero(cache.spaces)}
    assert known == {"p01"}


@both
def test_a_node_that_moves_to_another_space(world):
    world.warm()
    nearest = [i for _, i in world.expected(["big"], ["evidence"], 6)]
    moved = {i: ("big", "claim", world.rows[i][2]) for i in nearest}
    world.rows.update(moved)
    world.write(moved)
    world.check_all()
    gone = [i for _, i in world.expected(["big"], ["claim"], 3)]
    world.vec.delete(gone)
    for i in gone:
        del world.rows[i]
    world.check_all()


@both
def test_another_process_moves_and_deletes_nodes(world):
    """캐시를 든 저장소 객체를 거치지 않은 쓰기."""
    world.warm()
    other = world.open()
    nearest = [i for _, i in world.expected(["big"], ["evidence"], 6)]
    moved = {i: ("big", "policy", world.rows[i][2]) for i in nearest[:3]}
    world.rows.update(moved)
    world.write(moved, other)
    other.delete(nearest[3:])
    for i in nearest[3:]:
        del world.rows[i]
    world.check_all()


@both
def test_a_commit_between_the_rows_and_their_knn(world, monkeypatch):
    """배열에서 id를 얻은 뒤 다른 프로세스가 노드를 옮기면, 다섯 파일 배치는 새 상태에서 다시 답한다. 단일 파일은
    질의의 스냅숏으로 답한다."""
    world.vec._knn_rows_per_read = 1000  # 행이 많은 팩의 길(#1504)로 가지 않는다.
    world.warm()
    other = world.open()
    before = world.expected(["big"], ["claim"])
    far = world.expected(["big"], ["evidence"], 400)[-1][1]
    near = {far: ("big", "claim", world.q)}
    real = world.vec._knn_of_ids

    def raced(*args):
        monkeypatch.setattr(world.vec, "_knn_of_ids", real)
        world.write(near, other)
        return real(*args)

    monkeypatch.setattr(world.vec, "_knn_of_ids", raced)
    got = world.ask(["big"], ["claim"])
    if world.mode == "single":
        assert [round(h["distance"], 5) for h in got] == pytest.approx([d for d, _ in before], abs=2e-5)
    else:
        assert got[0]["id"] == far
    world.rows.update(near)
    world.check_all()


@pytest.mark.parametrize("new", ["claim", "not-in-the-grammar", None])
@pytest.mark.parametrize("old", ["evidence", "not-in-the-grammar"])
@both
def test_a_load_that_changes_only_the_metadata(world, old, new):
    """``_vec_meta_update``는 글과 벡터를 그대로 두고 메타데이터만 바꾼다. 다른 프로세스의 캐시도 알아채야 한다."""
    world.warm()
    other = world.open()
    nearest = [i for _, i in world.expected(["big"], [old], 5)]
    before = {i: world.vec._conn.execute("SELECT embedding, embedding_bit, document FROM vectors_kure"
                                         " WHERE node_id = ?", (i,)).fetchone()[:] for i in nearest}
    for i in nearest:
        meta = {"pack_id": "big", "title": "새 제목"} | ({} if new is None else {"space": new})
        assert _vec_meta_update(other, i, meta, "big")
        world.rows[i] = ("big", new, world.rows[i][2])
        row = other._conn.execute("SELECT embedding, embedding_bit, document, metadata FROM vectors_kure"
                                  " WHERE node_id = ?", (i,)).fetchall()
        assert len(row) == 1 and row[0][:3] == before[i] and json.loads(row[0][3]) == meta
    world.check_all()
    assert not _vec_meta_update(other, nearest[0], {"pack_id": "p01"}, "p01")


@both
def test_two_metadata_updates_in_a_row(world):
    """첫 갱신이 메타데이터의 다른 곳에 "space"를 넣어도, 다음 갱신이 공간을 바꾼 것을 캐시가 안다."""
    for extra in ({"kind": "space"}, {"origin": {"space": "claim"}}):
        world.warm()
        node = world.expected(["big"], ["evidence"])[0][1]
        for space in ("evidence", "claim"):
            assert _vec_meta_update(world.vec, node, {"pack_id": "big", "space": space, **extra}, "big")
        world.rows[node] = ("big", "claim", world.rows[node][2])
        world.check_all()


@pytest.mark.parametrize("new", ["claim", "evidence"])
def test_no_other_process_writes_during_the_update(tmp_path, monkeypatch, new):
    """읽은 뒤에 다른 프로세스가 그 행을 지우거나 새로 쓰면, 다시 쓴 행이 그것을 되돌린다. 그래서 읽을 때부터 막는다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    world = World(tmp_path / "v.db", "five")
    try:
        world.warm()
        other = sqlite3.connect(world.path, timeout=0)
        node = world.expected(["big"], ["evidence"])[0][1]
        blocked = []

        def race(statement):
            if "BEGIN" in statement or blocked or "vectors_kure " not in statement:
                return
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
                blocked.append(False)
            except sqlite3.OperationalError:
                blocked.append(True)

        world.vec._conn.set_trace_callback(race)
        assert _vec_meta_update(world.vec, node, {"pack_id": "big", "space": new}, "big")
        world.vec._conn.set_trace_callback(None)
        assert blocked == [True]
        other.execute("BEGIN IMMEDIATE")  # 끝나면 놓는다.
        other.close()
        world.rows[node] = ("big", new, world.rows[node][2])
        world.check_all()
    finally:
        world.close()


@both
def test_the_row_stays_when_the_space_does_not_change(world):
    """공간이 그대로인 메타데이터 갱신은 행 번호를 바꾸지 않는다. 바꾸면 적재마다 벡터를 다시 쓴다."""
    rowid = "SELECT rowid FROM vectors_kure_rowids WHERE id = ?"
    node = next(i for i, row in world.rows.items() if row[:2] == ("big", "evidence"))
    before = world.vec._conn.execute(rowid, (node,)).fetchone()[0]
    assert _vec_meta_update(world.vec, node, {"pack_id": "big", "space": "evidence", "title": "새 제목"}, "big")
    assert world.vec._conn.execute(rowid, (node,)).fetchone()[0] == before


@pytest.mark.parametrize("fails", [("INSERT",), ("INSERT", "ROLLBACK TO")])
@pytest.mark.parametrize("outer", [False, True])
@both
def test_a_failed_rewrite_keeps_the_old_row(world, fails, outer):
    """부르는 쪽의 트랜잭션 안에서는 앞선 쓰기도 남는다. 저장점으로 되돌리지 못하면 지운 것을 확정하지 않는다."""
    node, before = [i for _, i in world.expected(["big"], ["evidence"], 2)]
    conn = world.vec._conn
    title = "SELECT metadata FROM vectors_kure WHERE node_id = ?"

    class Broken:
        def execute(self, sql, *args):
            if sql.startswith(fails):
                raise sqlite3.OperationalError("disk full")
            return conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(conn, name)

    if outer:
        conn.execute("BEGIN")
        assert vs.replace_vector_metadata(conn, "vectors_kure", before, "big", '{"pack_id": "big", "space": "evidence", "t": 1}')
    with pytest.raises(sqlite3.OperationalError):
        vs.replace_vector_metadata(Broken(), "vectors_kure", node, "big", json.dumps({"space": "claim"}))
    assert conn.in_transaction is outer
    if outer and len(fails) == 1:
        conn.commit()
    else:
        conn.rollback()
    assert ('"t"' in conn.execute(title, (before,)).fetchone()[0]) is (outer and len(fails) == 1)
    world.check_all()


@both
def test_an_interrupted_begin_leaves_no_transaction(world):
    """``BEGIN IMMEDIATE``가 트랜잭션을 연 뒤에 끊겨도 쓰기 잠금을 남기지 않는다(#1452)."""
    conn = world.vec._conn

    class Interrupted:
        def execute(self, sql, *args):
            conn.execute(sql, *args)
            raise sqlite3.OperationalError("interrupted")

        def __getattr__(self, name):
            return getattr(conn, name)

    with pytest.raises(sqlite3.OperationalError):
        vs.replace_vector_metadata(Interrupted(), "vectors_kure", "any", "big", "{}")
    assert not conn.in_transaction


@both
def test_the_caller_commits_the_new_metadata(world):
    node = world.expected(["big"], ["evidence"])[0][1]
    assert vs.replace_vector_metadata(world.vec._conn, "vectors_kure", node, "big", '{"pack_id": "big", "space": "claim"}')
    world.vec._conn.rollback()
    world.check_all()


@both
def test_a_space_that_backfill_gives_to_old_rows(world):
    """``backfill_space.py``는 공간이 없거나 문법에 없는 값인 행을 제자리에서 고친다. 행 번호가 그대로여도 찾는다."""
    world.warm()
    for i, (pack, space, vector) in [*world.rows.items()]:
        if space not in SPACES if isinstance(space, str) else True:
            world.sql("UPDATE vectors_kure SET metadata = ? WHERE node_id = ? AND pack_id = ?",
                      json.dumps({"pack_id": pack, "space": "lever"}), i, pack)
            world.rows[i] = (pack, "lever", vector)
    for packs in SCOPES:
        world.check(packs, ["lever"])


@both
def test_a_start_with_and_without_the_row_file(world, monkeypatch):
    """앞 판의 행 파일에는 공간이 없다. 파일의 형식이 그대로이므로 지금 쓰는 파일과 같다."""
    monkeypatch.setattr(vs.SqliteVecStore, "_ANN_FILE_MIN_ROWS", 1)
    assert world.open()._get_ann_cache() is not None
    saved = world.open()
    assert saved._load_ann_cache() is not None
    assert not saved._load_ann_cache().spaces.any()
    world.check_all(saved)
    (path,) = [saved._ann_file_path()]
    import os

    os.unlink(path)
    world.check_all(world.open())


@both
def test_queries_while_another_thread_reads_the_spaces(world, monkeypatch):
    """채우는 도중의 질의는 기다리지 않고 지금까지의 길로 같은 답을 낸다."""
    world.vec._ann_cache = None
    if world.mode == "single":
        world.vec._conn.execute("BEGIN")
    cache = world.vec._get_ann_cache()
    world.vec._conn.rollback()
    with world.vec._ann_space_lock:
        start = time.monotonic()
        world.check(MANY, ["claim"])
        assert time.monotonic() - start < 2.5
        world.check_all()
        assert not cache.spaces.any()
    monkeypatch.setattr(vs, "_ANN_BLOCK_MAX", 100)  # 질의 한 번이 100행씩 채운다.
    world.check(MANY, ["claim"])
    assert 0 < np.count_nonzero(cache.spaces) <= 100
    failed = []

    def ask():
        try:
            world.check_all()
        except BaseException as exc:  # noqa: BLE001 - 아래에서 다시 본다.
            failed.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert not failed
    # 겹친 질의는 채우기를 건너뛰므로 세 스레드가 다 채우지 못할 수 있다. 남은 행은 뒤의 질의가 100행씩 채운다.
    for _ in range(len(cache.spaces) // 100 + 1):
        world.check(MANY, ["claim"])
    assert cache.spaces.all()


@both
def test_a_failed_read_of_the_spaces_does_not_fail_the_query(world, caplog):
    if world.mode == "single":
        world.vec._conn.execute("BEGIN")
    cache = world.vec._get_ann_cache()
    world.vec._conn.rollback()
    cache.meta_column, column = "value99", cache.meta_column
    assert not world.vec._fill_ann_spaces(cache, None)
    assert "code=ann_spaces_failed" in caplog.text
    cache.meta_column = column
    world.check_all()


def test_a_query_of_few_packs_does_not_build_the_cache(world):
    world.check(FEW, ["claim"])
    assert world.vec._ann_cache is None
    world.warm()
    world.write({"late": ("big", "lever", world.q)})
    world.rows["late"] = ("big", "lever", world.q)
    world.check(FEW, ["lever"])  # 바뀐 행만 갱신한다.
    assert world.vec._ann_cache.ids[-1] == "late"
    assert world.vec._ann_cache.spaces.all()  # 다른 팩에서 읽어 둔 공간도 남는다.


def test_a_common_space_keeps_the_knn_of_the_pack(world, monkeypatch):
    """맞는 행이 아주 많으면 id를 넘기는 KNN이 더 느리다. 그때는 앞의 차례대로 하고, 모자라면 배열의 id를 쓴다."""
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 10)
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 16)
    world.warm()
    seen, first, real = _judged(monkeypatch), [], world.vec._knn_of_space
    monkeypatch.setattr(world.vec, "_knn_of_space", lambda *a, each: first.append(each) or real(*a, each=each))
    for packs in SCOPES[1:]:
        for name in NAMES[:4]:
            seen.clear()
            world.check(packs, [name], n=12)
            assert len(seen) < 200
    assert first and not any(first)


def test_space_filter_keeps_all_pack_tests_and_space_codes():
    """공간 배열은 요청한 공간과 직접 읽어야 하는 행을 남긴다. 팩 조건은 모두 적용한다."""
    where = {"$and": [
        {"pack_id": {"$in": ["A", "B"]}},
        {"space": {"$in": ["claim", "evidence"]}},
        {"pack_id": {"$in": ["B", "C"]}},
    ]}
    by_space = vs._space_filter(where, None)
    assert by_space is not None
    assert set(by_space.codes) == {vs._SPACE_READ, vs._SPACE_CODES["claim"], vs._SPACE_CODES["evidence"]}
    assert [p for p in ("A", "B", "C") if by_space.pack({"pack_id": p})] == ["B"]


def test_a_filter_that_the_array_cannot_decide(world, monkeypatch):
    """다른 필드가 있거나 공간 조건이 여럿이면 배열로 판정하지 않는다."""
    scope = {"pack_id": {"$in": MANY}}
    assert vs._space_filter({"$and": [scope, {"space": "claim"}]}, None).codes
    for where in (None, scope, {"$and": [scope, {"title": "x"}, {"space": "claim"}]},
                  {"$and": [{"space": "claim"}, {"space": "policy"}]}):
        assert vs._space_filter(where, None) is None
    for where in ({"$and": [scope, {"space": {"$ne": "claim"}}]},
                  {"$and": [scope, {"space": {"$in": [1]}}]}, {"$or": [scope, {"space": "claim"}]}):
        with pytest.raises(ValueError):
            vs._space_filter(where, None)
    world.warm()
    # 팩의 조건이 둘이면 둘 다 맞아야 한다.
    def ask(packs):
        return world.vec.query("q", 10, {"$and": [{"pack_id": {"$in": packs}}, {"pack_id": {"$in": MANY[1:]}},
                                                  {"space": {"$in": ["claim"]}}]})

    for packs in (MANY, FEW):
        want = world.expected([p for p in packs if p != "big"], ["claim"])
        assert [round(h["distance"], 5) for h in ask(packs)] == pytest.approx([d for d, _ in want], abs=2e-5)
    # 맞지 않는 행이 후보의 자리를 차지하지도 않는다.
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 16)
    world.vec._ann_coarse_k = 16
    fast = [h["id"] for h in ask(MANY)]
    monkeypatch.setattr(world.vec, "_fill_ann_spaces", lambda *_: False)
    assert len(fast) == 10 and [h["id"] for h in ask(MANY)] == fast


# -- 시점 판본(#810) ------------------------------------------------------------


@pytest.mark.parametrize("wide", [False, True])
def test_the_revisions_of_a_space(tmp_path, monkeypatch, wide):
    """개정본의 공간은 메타데이터가 아니라 개정본 노드가 정한다. 배열이 있어도 수용한 개정본만 나오고, 받아들이지
    않는 개정본의 메타데이터는 읽지 않는다."""
    from tests._version_search_env import PACK, SearchEnv
    from tests.test_versioned_search_legs import _two_spaces

    env = SearchEnv(tmp_path / "s", monkeypatch, ann=True)
    try:
        kept, refused = _two_spaces(env)
        packs = [PACK] + ([f"zz{i:02d}" for i in range(40)] if wide else [])
        content = env.content_of()

        def ask(version, spaces):
            hits = env.vec.query("zz-near alpha", 10, _build_where(spaces=None if version else spaces, pack_ids=packs),
                                 version=version and version.source_judge(packs, spaces))
            return [hit["id"] for hit in hits]

        plain = {(v is None, s): ask(v, [s]) for v in (None, env.scope()) for s in ("resource", "evidence", "claim")}
        env.vec.warm()
        assert env.vec._ann_cache.spaces.all()
        read, real = [], env.vec._matching_rows
        monkeypatch.setattr(env.vec, "_matching_rows",
                            lambda cache, block, p: read.extend(cache.ids[i] for i in block) or real(cache, block, p))
        monkeypatch.setattr(env.vec, "_exact_filtered", None)  # 이 길로 가지 않는다.
        for (no_version, space), want in plain.items():
            read.clear()
            version = None if no_version else env.scope()
            assert ask(version, [space]) == want
            if version is not None:
                assert set(read) <= {i for i in want if i.startswith("vrev:")}
        got = {content.get(i, i) for i in plain[False, "resource"]}
        assert kept["cur"] in got and refused["t-cur"] not in got
    finally:
        env.close()


# -- 원문 낱말 검색 --------------------------------------------------------------


@pytest.fixture
def docs(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    for i in range(300):
        space = {"space": NAMES[i % 11]} if i % 11 < 10 else {} if i % 2 else {"space": 3}
        store.upsert_source(f"s{i}", f"alpha {'beta ' * (i % 5)}word{i % 7}", {"pack_id": "pq"[i % 2], **space})
    yield store
    store.close()


def _found(docs, spaces, packs=("p", "q")):
    return [(h["source_id"], h["score"]) for h in docs.keyword_search(
        "alpha beta", pack_ids=list(packs), limit=500, spaces=spaces)]


def test_word_search_reads_only_the_sources_that_it_returns(docs, monkeypatch):
    """고치기 전 코드는 낱말이 맞은 모든 원문의 메타데이터를 읽어 공간을 본다."""
    everything = docs.keyword_search("alpha beta", pack_ids=["p", "q"], limit=500)
    assert len(everything) == 300
    conn, statements = docs._fts_read_conn(), []
    for spaces in ([NAMES[2]], [NAMES[0], NAMES[9]], ["none"], ["3"]):
        want = [(h["source_id"], h["score"]) for h in everything if h["metadata"].get("space") in spaces]
        conn.set_trace_callback(statements.append)
        assert _found(docs, spaces) == want
        assert len(docs.keyword_search("alpha beta", pack_ids=["p", "q"], limit=3, spaces=spaces)) == min(3, len(want))
        conn.set_trace_callback(None)
    reads = [s for s in statements if "doc_sources s" in s]
    assert len(reads) == 4  # 결과가 있는 질의마다 돌려줄 행을 읽는 문장 하나.
    assert all("s.text AS text" in s for s in reads)


def test_word_search_follows_a_source_that_moves_to_another_space(docs):
    from tests._document_indexes import drop_document_indexes

    drop_document_indexes(docs._conn)  # 팩의 색인은 깨진 메타데이터의 쓰기를 거부한다.
    space = NAMES[2]
    before = _found(docs, [space])
    builds = docs._fts_scope_cache.counts["builds"]
    sid = before[0][0]
    row = next(h for h in docs.keyword_search("alpha beta", pack_ids=["p", "q"], limit=500) if h["source_id"] == sid)
    docs.upsert_source(sid, row["text"], {**row["metadata"], "space": "a-new-space"})
    assert _found(docs, [space]) == before[1:]
    assert _found(docs, ["a-new-space"]) == before[:1]
    with sqlite3.connect(docs._db_path) as other:  # 깨진 메타데이터는 어느 공간에도 없고 다른 행을 막지 않는다.
        other.execute("UPDATE doc_sources SET metadata = '{' WHERE source_id = ?", (before[1][0],))
    assert [i for i, _ in _found(docs, [space])] == [i for i, _ in before[2:]]
    assert docs._fts_scope_cache.counts["builds"] == builds  # 새로 만들지 않고 고쳤다.
