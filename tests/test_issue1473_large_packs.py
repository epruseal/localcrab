"""행이 많은 팩으로 좁힌 질의가 그 팩의 벡터를 모두 읽지 않는다 (#1473).

경계의 상수를 낮춰 작은 저장소에서 새 길을 지난다. 답은 모든 행을 읽어 고른 정답과 견준다.
"""

from __future__ import annotations

import sqlite3
import types
from fractions import Fraction

import numpy as np
import pytest

from opencrab.stores import sqlite_vec_store as vs
from tests.test_issue1307_space_rows import FEW, NAMES, World

ANY = None  # 공간 조건이 없는 질의


class Packs(World):
    """팩만으로 좁힌 질의도 정답과 견준다."""

    def expected(self, packs, spaces, n=10):
        if spaces is not ANY:
            return super().expected(packs, spaces, n)
        norm = float(np.linalg.norm(self.q))
        return sorted((round(1 - float(v @ self.q) / float(np.linalg.norm(v) * norm), 5), i)
                      for i, (pack, _, v) in self.rows.items() if pack in packs)[:n]

    def check(self, packs, spaces, n=10, store=None, **kw):
        want = self.expected(packs, spaces, n + 4)
        got = (store or self.vec).query("q", n, self.where(packs, spaces), **kw)
        assert [round(hit["distance"], 5) for hit in got] == pytest.approx([d for d, _ in want[:n]], abs=2e-5)
        assert len({hit["id"] for hit in got}) == len(got)
        assert {hit["id"] for hit in got} <= {i for _, i in want}
        assert all(hit["metadata"]["pack_id"] in packs for hit in got)
        return got

    @staticmethod
    def where(packs, spaces):
        pack = {"pack_id": {"$in": packs}}
        return pack if spaces is ANY else {"$and": [pack, {"space": {"$in": spaces}}]}


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 100)
    monkeypatch.setattr(vs, "_KNN_ROWS_PER_READ", Fraction(100, 30))  # 요청 10은 30행을 다시 읽으므로 100행이 경계다.
    monkeypatch.setattr(vs, "_KNN_ROWS_PER_READ_OLD_FILE", Fraction(100, 30))  # 단일 파일은 병합이 만들 때만 쪽 지도를 가진다.
    built = Packs(tmp_path / "v.db", getattr(request, "param", "single"))
    yield built
    built.close()


both = pytest.mark.parametrize("world", ["single", "five"], indirect=True)


@pytest.fixture
def paths(world, monkeypatch):
    """질의가 지난 길: 배열로 고른 답은 "int8", 정확한 KNN은 그 팩의 이름(표 전체는 None)."""
    seen = []
    refine, knn = world.vec._ann_refine_exact, world.vec._knn
    monkeypatch.setattr(world.vec, "_ann_refine_exact", lambda *a: seen.append("int8") or refine(*a))
    monkeypatch.setattr(world.vec, "_knn", lambda qvec, k, pack: seen.append(pack) or knn(qvec, k, pack))
    return seen


@both
@pytest.mark.parametrize("spaces", [ANY, NAMES[:1], [*NAMES[:2], "not-in-the-grammar"]])
@pytest.mark.parametrize("packs", [["big"], FEW])
def test_a_large_scope_does_not_read_every_vector(world, paths, packs, spaces):
    """다른 팩의 가까운 행, 지워진 행, 거리가 없는 벡터가 있어도 요청한 수의 맞는 행이 나온다."""
    world.write({f"other{i}": ("p30", NAMES[0], world.q) for i in range(200)})
    rng = np.random.default_rng(5)  # 다른 팩의 행과 벡터가 같으면 정확한 길이 차례를 정한다(아래 시험).
    alone = {i: (pack, space, rng.standard_normal(32).astype(np.float32))
             for i, (pack, space, _) in world.rows.items() if pack in ("p01", "p02")}
    world.write(alone)
    world.rows.update(alone)
    gone = [i for _, i in world.expected(packs, spaces, 3)]
    world.vec.delete(gone)
    for i in gone:
        del world.rows[i]
    with world.vec._tx() as conn:  # 지금의 적재는 영벡터를 받지 않는다. 옛 파일에는 있다.
        for i in range(20):
            conn.execute(world.vec._insert_sql(), world.vec._insert_params(
                f"zero{i}", "글", {"pack_id": "big", "space": NAMES[0]}, [0.0] * 32))
    world.warm()
    for n in (1, 10, 30):
        world.check(packs, spaces, n)
    assert set(paths) == {"int8"}


@both
def test_a_small_scope_or_one_that_the_cache_cannot_help_keeps_the_exact_knn(world, paths, monkeypatch):
    def takes(expected, packs=("big",), spaces=ANY, n=10):
        paths.clear()
        world.check(list(packs), spaces, n)
        assert paths == expected

    def edge(rows, n=10):
        monkeypatch.setattr(world.vec, "_knn_rows_per_read", Fraction(rows, vs._refine_pool(n)))

    built = []
    build = world.vec._build_ann_cache
    monkeypatch.setattr(world.vec, "_build_ann_cache", lambda: built.append(1) or build())
    takes(["big"])
    assert not built and world.vec._ann_cache is None  # 만들지 않는다.
    world.warm()
    takes(["int8"])
    takes(["p01", "p02"], ["p01", "p02"])
    rare = sum((pack, space) == ("big", NAMES[3]) for pack, space, _ in world.rows.values())
    assert 30 < rare <= 100
    takes(["int8"], spaces=[NAMES[3]])  # 맞는 행이 경계보다 적어도 팩이 크면 새 길이다(#1504).
    rows = sum(pack == "big" for pack, *_ in world.rows.values())
    for most, path in ((rows, []), (rows - 1, ["int8"])):  # 팩의 행을 모두 센다.
        edge(most)
        takes(path, spaces=[NAMES[3]])
    edge(rows)  # 작은 팩은 맞는 행들의 정확한 KNN이다(#1307).
    unsure = sum(pack == "big" and space not in NAMES[:-1] for pack, space, _ in world.rows.values())
    for most, path in ((rare + unsure, []), (rare + unsure - 1, ["big"])):
        monkeypatch.setattr(vs, "_SPACE_IDS_MAX", most)
        takes(path, spaces=[NAMES[3]])
    n = rows // 3  # 다시 읽을 행이 3n개다. 경계에서는 정확한 길이다.
    edge(rows, n)
    takes(["big"], n=n)
    takes(["int8"], n=n - 1)


@both
def test_the_packs_of_two_terms_are_those_in_both(world, paths):
    """팩 조건이 둘이면 교집합의 행을 센다."""
    world.warm()
    small = {"pack_id": "p01"}
    for terms in ([{"pack_id": {"$in": ["big", "p01"]}}, small], [small, {"pack_id": {"$in": ["big", "p01"]}}]):
        got = world.vec.query("q", 10, {"$and": terms})
        assert [round(h["distance"], 5) for h in got] == pytest.approx(
            [d for d, _ in world.expected(["p01"], ANY)], abs=2e-5)
        got = world.vec.query("q", 10, {"$and": [*terms, {"space": NAMES[0]}]})  # 팩의 행도 교집합으로 센다(#1504).
        assert [round(h["distance"], 5) for h in got] == pytest.approx(
            [d for d, _ in world.expected(["p01"], NAMES[:1])], abs=2e-5)
    assert "int8" not in paths and None not in paths


@both
@pytest.mark.parametrize("packs", [["big"], ["big", "p01"]])
@pytest.mark.parametrize("matching", [0, 1, 9, 10, 29, 30, 31, 60])
def test_few_matching_rows_of_a_large_pack_come_without_a_read_of_its_vectors(world, paths, monkeypatch, packs, matching):
    """요청 10은 30행을 다시 읽는다. 맞는 행이 그보다 적거나 없어도 답은 정확한 길과 같다(#1504)."""
    # 거리가 같은 짝, 공간을 읽어야 아는 행, 개정본이 섞여 있고 개정본은 하나만 받는다. 두 팩의 행은 거리가 다르다.
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 1000)
    axis = np.linalg.norm(world.q) * np.eye(32)[0]
    world.write({f"m{i:02d}": (packs[i % 3 == 2 and len(packs) > 1], "policy", world.q + (i // 3 * 2 + (i % 3 == 2)) / 50 * axis)
                 for i in range(matching - 1)})
    world.write({f"r{i}": ("big", "policy", world.q) for i in range(40)})
    world.sql("UPDATE vectors_kure_rowids SET id = 'vrev:' || id WHERE id LIKE 'r%'")
    world.write({f"none{i}": ("big", ANY, world.q) for i in range(300)})
    world.vec.delete([i for i, (_, space, _) in world.rows.items() if space == "policy"])
    world.warm()
    lists, ranked, rank = [], [], world.vec._ann_best_cosines
    monkeypatch.setattr(world.vec, "_ann_best_cosines", lambda cache, rows, q: ranked.append(len(rows)) or rank(cache, rows, q))
    refused = []
    monkeypatch.setattr(world.vec, "_knn_of_space", lambda *a, real=world.vec._knn_of_space, **kw: refused.append(1) or real(*a, **kw))
    for edge in (vs._KNN_ROWS_PER_READ, 10**6):
        assert not refused  # 새 길이 스스로 답했다.
        world.vec._knn_rows_per_read = edge
        lists.append([(h["id"], h["distance"], h["document"], h["metadata"]) for h in world.vec.query(
            "q", 10, world.where(packs, ANY), version=_judge(True, ["policy"], {"vrev:r3"} if matching else ()))])
    assert lists[0] == lists[1] and len(lists[0]) == min(matching, 10)
    assert ("vrev:r3" in [row[0] for row in lists[0]]) == bool(matching)
    assert paths == ["int8"] and refused == [1]  # 앞의 질의만 새 길이고, 뒤의 질의는 맞는 행들의 KNN이다.
    assert ranked == ([matching] if matching > 30 else [])  # 모두 읽을 때는 줄 세우지 않는다.


@both
@pytest.mark.parametrize("n", [1, 5, 10])
def test_few_rows_of_two_packs_with_one_distance_keep_their_order(world, paths, monkeypatch, caplog, n):
    """맞는 행을 모두 읽어도 두 팩의 거리가 같으면 정확한 길이 차례를 정한다(#1504)."""
    caplog.set_level("INFO", logger=vs.logger.name)
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 1000)
    for pack in ("p01", "big"):  # 적재한 차례와 요청에 적힌 차례가 다르다.
        world.write({f"{pack}-{i}": (pack, "policy", np.roll(world.q, i // 2)) for i in range(8)})
    world.vec.delete([i for i, (_, space, _) in world.rows.items() if space == "policy"])
    world.warm()
    lists = []
    for edge in (vs._KNN_ROWS_PER_READ, 10**6):
        world.vec._knn_rows_per_read = edge
        lists.append([(h["id"], h["distance"], h["document"], h["metadata"])
                      for h in world.vec.query("q", n, world.where(["big", "p01"], ["policy"]))])
        assert ("code=large_packs_unused reason=tie" in caplog.text) == (edge != 10**6)
        caplog.clear()
    assert lists[0] == lists[1] and len(lists[0]) == n and paths.count("int8") == 1


@both
def test_the_rows_that_need_their_metadata_are_judged_once(world, monkeypatch):
    """새 길이 답하지 못해도 다음 길이 같은 행의 메타데이터를 또 읽지 않는다(#1504)."""
    world.write({f"none{i}": ("big", ANY, world.q) for i in range(300)})
    odd = {f"odd-in{i}": ("big", NAMES[-1], np.roll(world.q, i)) for i in range(5)}  # 읽어야 알고, 맞는 행이다.
    world.write(odd)
    world.rows.update(odd)
    world.warm()
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 1000)
    judged, real = [], world.vec._matching_rows
    monkeypatch.setattr(world.vec, "_matching_rows", lambda cache, rows, *a: judged.append(len(rows)) or real(cache, rows, *a))
    monkeypatch.setattr(world.vec, "_ann_refine_exact", None)
    world.check(["big"], [NAMES[3], NAMES[-1]])
    assert len(judged) == 1 and judged[0] >= 300


@both
def test_an_external_table_keeps_its_own_distance(world, paths):
    """제품이 만들지 않은 L2 표에서 정확히 다시 읽는 cosine은 그 표의 거리가 아니다(#1504)."""
    ddl = world.vec._create_table_sql(with_bit=True)
    with world.vec._tx() as conn:
        conn.execute(f"DROP TABLE {world.vec._table}")
        conn.execute(ddl.replace("distance_metric=cosine", "distance_metric=l2"))
    axis = np.eye(32, dtype=np.float32)[0]
    rows = {"same-way": ("big", "claim", 10 * world.q), "nearest": ("big", "claim", world.q + axis)}
    world.write({**rows, **{f"far{i}": ("big", "evidence", -world.q) for i in range(200)}})
    world.warm()
    for spaces in (["claim"], ANY):
        [hit] = world.vec.query("q", 1, world.where(["big"], spaces))
        assert hit["id"] == "nearest" and hit["distance"] == pytest.approx(1)
    assert "int8" not in paths


@both
@pytest.mark.parametrize("zeros", [1, 12])
def test_rows_without_a_distance_do_not_each_read_the_table(world, paths, monkeypatch, zeros):
    """옛 영벡터가 다시 읽을 행에 있으면 행마다 표 전체를 읽어 확인하지 않고 정확한 KNN이 답한다(#1504)."""
    rows = {f"m{i}": ("big", "policy", np.roll(world.q, i)) for i in range(12)}
    world.vec.delete([i for i, (_, space, _) in world.rows.items() if space == "policy"])
    world.write(rows)
    with world.vec._tx() as conn:  # 지금의 적재는 영벡터를 받지 않는다. 옛 파일에는 있다.
        for i in range(zeros):
            conn.execute(world.vec._insert_sql(), world.vec._insert_params(
                f"zero{i}", "글", {"pack_id": "big", "space": "policy"}, [0.0] * 32))
    world.warm()
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 1000)
    lists, whole, real = [], [], world.vec._knn_distances
    monkeypatch.setattr(world.vec, "_knn_distances", lambda *a: whole.append(1) or real(*a))
    for edge in (vs._KNN_ROWS_PER_READ, 10**6):
        world.vec._knn_rows_per_read = edge
        lists.append([(h["id"], h["distance"]) for h in world.vec.query("q", 10, world.where(["big"], ["policy"]))])
    assert lists[0] == lists[1] and {i for i, _ in lists[0]} <= rows.keys() and len(lists[0]) == 10
    assert paths == ["int8"] and not whole


@both
def test_another_field_keeps_the_exact_knn(world, paths):
    world.warm()
    assert world.vec.query("q", 10, {"$and": [{"pack_id": "big"}, {"title": "없음"}]}) == []
    assert "int8" not in paths


def test_a_query_inside_a_transaction_keeps_the_exact_knn(world, paths):
    world.warm()
    with world.vec._shared.unit_of_work():
        world.write({"mine": ("big", "claim", world.q)})
        assert world.vec.query("q", 3, world.where(["big"], ANY))[0]["id"] == "mine"
    assert paths == ["big"]


@pytest.mark.parametrize("world", ["five"], indirect=True)
def test_a_file_without_the_page_map_needs_more_rows(tmp_path, monkeypatch, world):
    """그런 파일에서는 행 하나를 읽을 때 청크의 앞쪽을 함께 읽는다."""
    monkeypatch.setattr(vs, "_KNN_ROWS_PER_READ_OLD_FILE", 30)
    monkeypatch.setattr(vs.SqliteVecStore, "_configure_empty_file", lambda self, conn: None)
    old = Packs(tmp_path / "old.db", "five")
    try:
        assert old.vec._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        for built, answered in ((old, "exact"), (world, "int8")):
            built.warm()
            used = []
            real = built.vec._ann_refine_exact
            monkeypatch.setattr(built.vec, "_ann_refine_exact", lambda *a, r=real, u=used, **k: u.append(1) or r(*a, **k))
            built.check(["big"], ANY, 10)  # 행은 820개쯤, 다시 읽을 행은 30개다.
            assert bool(used) == (answered == "int8")
        old.vec._knn_rows_per_read = 10
        monkeypatch.setattr(old.vec, "_exact_filtered", None)
        old.check(["big"], ANY, 10)
    finally:
        old.close()


@both
@pytest.mark.parametrize("broken", ["_get_ann_cache", "_wanted_rows", "_ann_best_cosines", "_ann_refine_exact"])
def test_a_failure_gives_the_exact_answer_of_the_packs(world, paths, monkeypatch, broken, caplog):
    world.warm()
    monkeypatch.setattr(world.vec, broken, lambda *a, **k: (_ for _ in ()).throw(ValueError("비밀")))
    world.check(["big", "p01"], ANY)
    assert paths == ["big", "p01"]  # 표 전체의 KNN(None)은 없다.
    assert "비밀" not in caplog.text


@both
@pytest.mark.parametrize("most, path", [(1000, []), (100, ["big"])])
def test_a_space_scope_that_int8_refuses_keeps_the_knn_of_its_rows(world, paths, monkeypatch, most, path):
    """경계보다 행이 많아도, int8이 답하지 못하면 ``_SPACE_IDS_MAX``까지는 맞는 행들의 KNN이 답한다(#1482)."""
    world.warm()
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", most)
    with monkeypatch.context() as patch:
        patch.setattr(world.vec, "_knn_of_space", None)  # int8이 답하면 다시 고르지 않는다.
        world.check(["big"], NAMES[:1])
        assert paths == ["int8"]
    paths.clear()
    monkeypatch.setattr(world.vec, "_ann_best_cosines", None)
    world.check(["big"], NAMES[:1])
    assert paths == path


@both
def test_rows_with_the_same_distance_come_as_in_the_exact_knn(world, paths):
    """같은 글은 벡터가 같다. 조각과 팩이 여럿이고 지운 자리를 다시 써도 두 길의 목록이 같다(#1482)."""
    near = [world.q, np.roll(world.q, 1), world.q + np.roll(world.q, 2)]
    same = {f"s{i:04d}": (("big", "p01")[i % 5 == 0], "claim", near[i * 7 % 3]) for i in range(1500)}
    world.write(same)
    world.vec.delete(list(same)[1100:1120])
    world.write({f"t{i}": ("big", "claim", near[i % 3]) for i in range(20)})  # 지운 자리에 들어간다.
    world.warm()
    sql = f"SELECT count(DISTINCT chunk_id), max(id >= 't' AND chunk_offset < 1000) FROM {world.vec._table}_rowids"
    chunks, reused = world.vec._conn.execute(sql + " WHERE id >= 's'").fetchone()
    assert chunks > 2 and reused
    for packs in (["big"], ["big", "p01"], ["p01", "big"]):
        # 거리가 같은 행의 사이에서 자른다. 1과 7은 읽지 않은 행에도 같은 거리가 있어 정확한 길이 답한다(close).
        for n in (1, 7, 300, 400):
            lists = []
            for edge in (0, 10**6):
                world.vec._knn_rows_per_read = edge
                paths.clear()
                hits = world.vec.query("q", n, world.where(packs, ANY))
                lists.append([(h["id"], h["distance"], h["document"], h["metadata"]) for h in hits])
                assert paths == (packs if edge else ["int8"] if n >= 300 else ["int8", *packs])
            assert lists[0] == lists[1] and len(lists[0]) == n


@both
@pytest.mark.parametrize("case", ["space", "revision"])
def test_a_tie_of_two_packs_keeps_the_order_of_the_exact_path(world, monkeypatch, caplog, case):
    """팩의 행이 다 맞지 않으면 정확한 길은 맞는 행을 한 KNN으로 묶을 수 있다. 그때 차례는 팩이 아니라 조각이 정한다(#1482)."""
    monkeypatch.setattr(vs, "_VEC0_K_MAX", 60)  # 가까운 행 100개가 정확한 길의 KNN을 자른다.
    caplog.set_level("INFO", logger=vs.logger.name)
    far = [np.cos(a) * world.q + np.sin(a) * np.linalg.norm(world.q) * np.eye(32)[0] for a in np.linspace(0.6, 1.5, 150)]
    for pack in ("zeta", "alpha"):  # 적재한 차례와 요청에 적힌 차례가 다르다.
        world.write({f"{pack}-near{i}": (pack, "evidence", world.q) for i in range(100)})
        world.write({f"{pack}{i}": (pack, "claim", v) for i, v in enumerate(far)})
    how = {"where": world.where(["alpha", "zeta"], ["claim"])}
    if case == "revision":
        world.sql("UPDATE vectors_kure_rowids SET id = 'vrev:' || id WHERE id LIKE '%-near%'")
        how = {"where": world.where(["alpha", "zeta"], ANY), "version": _judge(present=False)}
    world.vec._knn_rows_per_read = 1
    for n in (1, 3, 10):
        world.warm()
        fast = world.vec.query("q", n, **how)
        assert "code=large_packs_unused reason=tie" in caplog.text
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setattr(world.vec, "_ann", "")
            exact = world.vec.query("q", n, **how)
        assert fast == exact and exact[0]["id"] == "zeta0" and len(exact) == n


@both
def test_the_partition_decides_the_order_of_the_packs(world, paths):
    """메타데이터에 팩이 없는 행은 이름이 빈 팩에 든다. 거리가 같으면 그 팩이 요청에 적힌 차례를 따른다(#1482)."""
    world.vec.upsert_precomputed(["글"] * 2, [{}, {"pack_id": "p01"}], ["none", "named"], [world.q.tolist()] * 2)
    world.warm()
    for packs, first in ((["p01", "", "big"], "named"), (["", "p01", "big"], "none")):
        for edge in (0, 10**6):
            world.vec._knn_rows_per_read = edge
            paths.clear()
            hits = world.vec.query("q", 2, {"pack_id": {"$in": packs}})
            assert hits[0]["id"] == first and (paths[0] == "int8") == (edge == 0), packs


@both
@pytest.mark.parametrize("spaces", [ANY, ["policy"]])
def test_a_short_result_gives_the_exact_answer_of_the_packs(world, paths, monkeypatch, spaces):
    """후보가 마지막 단계에서 빠져 모자라면 정확한 길로 간다. 맞는 행을 모두 읽은 때도 같다(#1504)."""
    world.write({f"m{i}": ("big", "policy", np.roll(world.q, i)) for i in range(12)})
    world.rows.update({f"m{i}": ("big", "policy", np.roll(world.q, i)) for i in range(12)})
    world.warm()
    assert len(world.expected(["big"], ["policy"], 99)) < 30
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 1)
    real = world.vec._ann_refine_exact
    monkeypatch.setattr(world.vec, "_ann_refine_exact", lambda *a: real(*a)[:4])
    world.check(["big"], spaces)
    assert paths[:2] == ["int8", "big"]


@both
@pytest.mark.parametrize("spaces", [ANY, ["claim"]])
def test_a_commit_while_the_candidates_are_read(world, paths, monkeypatch, spaces):
    """후보를 읽는 사이 다른 프로세스가 공간 없는 행을 옮기면, 다섯 파일 배치는 새 상태에서 다시 답하고 단일 파일은
    질의의 스냅숏으로 답한다. 앞에서 한 공간의 판정이 새 답에 남지 않는다(#1504)."""
    world.warm()
    other = world.open()
    before = [d for d, _ in world.expected(["big"], spaces)]
    real = world.vec._ann_refine_exact

    def raced(*args):
        got = real(*args)
        world.write({"odd0": ("big", "claim", world.q)}, other)
        return got

    monkeypatch.setattr(world.vec, "_ann_refine_exact", raced)
    got = world.vec.query("q", 10, world.where(["big"], spaces))
    if world.mode == "single":
        assert [round(h["distance"], 5) for h in got] == pytest.approx(before, abs=2e-5)
        assert paths == ["int8"]
    else:
        assert got[0]["id"] == "odd0" and paths == ["int8", "big"]


@both
def test_the_cache_is_obtained_once_and_only_for_a_large_scope(world, paths, monkeypatch):
    """두 번째로 얻으면 스냅숏을 연 뒤에 무효화 세대를 읽는다. 작은 팩의 질의는 바뀐 행도 읽지 않는다."""
    world.warm()
    got = []
    real = world.vec._get_ann_cache
    monkeypatch.setattr(world.vec, "_get_ann_cache", lambda **k: got.append(k) or real(**k))
    world.check(["p01"], ANY)
    world.check(["big"], ANY, 300)  # 다시 읽을 행이 팩의 행보다 많다.
    assert got == []
    world.write({"late": ("big", NAMES[0], world.q)})
    world.rows["late"] = ("big", NAMES[0], world.q)
    for spaces in (ANY, NAMES[:1]):
        got.clear()
        paths.clear()
        assert world.check(["big"], spaces)[0]["id"] == "late"
        assert got == [{"full": False}] and paths == ["int8"]


def _judge(present, spaces=None, accepted=()):
    """``SourceJudge``의 자리에 서는 판정자. ``accepted``의 개정본만 받는다."""
    def nothing(*_):
        return None

    return types.SimpleNamespace(spaces=spaces, scope=types.SimpleNamespace(present=present), bind=nothing,
                                 finish=nothing, seal=nothing, prefetch=nothing, load_all=nothing,
                                 accepts=lambda row_id: row_id in accepted)


@both
def test_revision_rows_do_not_take_the_place_of_other_rows(world, paths):
    """개정본이 가장 가깝고 후보의 예산보다 많아도, 판본 조건을 지나는 행이 요청한 수만큼 나온다."""
    world.write({f"r{i}": ("big", "claim", world.q) for i in range(700)})
    world.sql("UPDATE vectors_kure_rowids SET id = 'vrev:' || id WHERE id LIKE 'r%'")
    world.warm()
    kept = "vrev:r5"
    world.check(["big"], ANY, version=_judge(present=False))
    assert paths == ["int8"]
    got = world.vec.query("q", 10, world.where(["big"], ANY), version=_judge(True, NAMES[:1], {kept}))
    assert got[0]["id"] == kept and paths == ["int8", "int8"]
    want = [d for d, _ in world.expected(["big"], NAMES[:1], 9)]
    assert [round(h["distance"], 5) for h in got[1:]] == pytest.approx(want, abs=2e-5)
    got = world.vec.query("q", 10, world.where(["big"], ANY), version=_judge(True, None, {kept}))
    assert got[0]["id"] == kept and paths == ["int8"] * 3
    want = [d for d, _ in world.expected(["big"], ANY, 9)]
    assert [round(h["distance"], 5) for h in got[1:]] == pytest.approx(want, abs=2e-5)


@pytest.mark.parametrize("groups, noise, fast", [
    (1, 0.6, True), (100, 0.9, True), (0, 1.0, True), (1, 0.1, None), (4, 0.1, None), (1, 0.03, None), (1, 0.01, False)])
def test_the_nearest_rows_are_found_in_packs_of_any_shape(tmp_path, monkeypatch, caplog, groups, noise, fast):
    """부호의 거리로 후보를 자르면 한 방향에 몰린 팩과 고르게 흩은 팩에서 가까운 행을 잃는다. int8로 갈리지 않을 만큼
    촘촘한 팩은 정확한 KNN이 답한다."""
    monkeypatch.setattr(vs, "_SPACE_IDS_MAX", 100)
    monkeypatch.setattr(vs, "_KNN_ROWS_PER_READ", 1)
    caplog.set_level("INFO", logger=vs.logger.name)
    dim, rng = 1024, np.random.default_rng(11)
    centers = rng.standard_normal((groups, dim)) if groups else np.zeros((1, dim))

    def near(n, share, spread):
        rows = share * centers[np.arange(n) % len(centers)] + spread * rng.standard_normal((n, dim))
        return (rows / np.linalg.norm(rows, axis=1, keepdims=True)).astype(np.float32)

    rows, asked = near(3000, 1, noise), near(10, 0.75, 1)
    store = vs.SqliteVecStore(str(tmp_path / "v.db"), lambda texts: [asked[int(t)].tolist() for t in texts], dim,
                              ann="binary")
    try:
        store.upsert_precomputed(["글"] * len(rows), [{"pack_id": "big"}] * len(rows),
                                 [str(i) for i in range(len(rows))], rows.tolist())
        store.warm()
        cache = store._ann_cache
        best = store._ann_best_cosines(cache, np.arange(len(rows)), asked[0].tolist())
        assert np.mean(best >= rows[[int(i) for i in cache.ids]] @ asked[0]) > 0.99  # 반올림 오차를 더한 값이다.
        found = 0
        for i, vector in enumerate(asked):
            last = np.sort(1 - rows @ vector)[9] + 1e-6  # 단정밀도의 끝자리로 갈리는 짝은 어느 것이든 맞다.
            found += sum(hit["distance"] <= last for hit in store.query(str(i), 10, {"pack_id": "big"}))
        assert found >= 0.99 * 10 * len(asked)
        close = caplog.text.count("code=large_packs_unused reason=close")
        assert caplog.text.count("large_packs_unused") == close <= len(asked)
        assert fast is None or close == (0 if fast else len(asked))
    finally:
        store.close()


@pytest.mark.parametrize("space", [None, "claim"])
def test_a_rounding_error_that_leans_one_way_does_not_hide_the_nearest_row(tmp_path, caplog, space):
    """첫 행의 작은 값 31개는 int8에서 모두 0이 되어 점수가 가장 낮아진다. 가장 가까운 행인데 다시 읽을 행에 들지 못한다(#1482)."""
    caplog.set_level("INFO", logger=vs.logger.name)
    rows = [[1.0] + [0.0038] * 31, [1.0, 0.09] + [0.0] * 30, *[[1.0, 0.01] + [0.0] * 30] * 524]
    store = vs.SqliteVecStore(str(tmp_path / "v.db"), lambda texts: [[0.0] + [1.0] * 31 for _ in texts], 32, ann="binary")
    try:
        store.upsert_precomputed(["글"] * len(rows), [{"pack_id": "p", "space": "claim"}] * len(rows),
                                 [f"r{i}" for i in range(len(rows))], rows)
        store.warm()
        where = {"pack_id": "p"} if space is None else {"$and": [{"pack_id": "p"}, {"space": space}]}
        [hit] = store.query("q", 1, where)
        assert hit["id"] == "r0" and "code=large_packs_unused reason=close" in caplog.text
        caplog.clear()
        store.delete(["r9"])  # 요청 1은 21행을 다시 읽는다. 그 25배인 525행까지는 int8을 쓰지 않는다.
        store.warm()
        assert store.query("q", 1, where)[0]["id"] == "r0" and "large_packs_unused" not in caplog.text
    finally:
        store.close()


def test_a_store_without_the_cache_does_not_read_the_page_map(tmp_path):
    """``VECTOR_ANN``을 켜지 않은 설치는 새 길의 경계가 필요 없다."""
    asked = []
    for ann in ("", "binary"):
        store = vs.SqliteVecStore(str(tmp_path / f"v{ann}.db"), list, 32, ann=ann)
        store._conn.set_trace_callback(asked.append)
        store._init_db()
        assert any("auto_vacuum" in sql for sql in asked) == (ann == "binary")
        store.close()


def test_a_file_that_does_not_tell_the_page_map_counts_as_an_old_one(tmp_path):
    """``PRAGMA auto_vacuum``이 행을 주지 않아도 저장소가 열린다(#1482)."""
    store = vs.SqliteVecStore(str(tmp_path / "v.db"), list, 32, ann="binary")
    assert store._knn_rows_per_read == vs._KNN_ROWS_PER_READ
    store._conn.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_IGNORE
                               if (action, name) == (sqlite3.SQLITE_PRAGMA, "auto_vacuum") else sqlite3.SQLITE_OK)
    store._init_db()
    assert store._available and store._knn_rows_per_read == vs._KNN_ROWS_PER_READ_OLD_FILE
    store.close()
