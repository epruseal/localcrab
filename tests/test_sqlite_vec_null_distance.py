"""영벡터의 NULL cosine 거리가 정상 검색 결과를 막지 않는지 검사한다."""

from __future__ import annotations

import json
import sqlite3

import pytest

from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore

DIM = 8
Q = [1.0] + [0.0] * (DIM - 1)
ZERO = [0.0] * DIM
VEC_MODULE = "opencrab.stores.sqlite_vec_store"
ROWS = [
    ("near", "P0", "near", Q),
    ("tie0", "P0", "far", [0.6, 0.8] + [0.0] * 6),
    ("tie1", "P1", "far", [0.5, -0.8660254] + [0.0] * 6),
    ("orthogonal", "P1", "far", [0.0, 1.0] + [0.0] * 6),
    ("opposite", "P0", "far", [-1.0] + [0.0] * 7),
]


@pytest.fixture
def opened(tmp_path):
    stores = []

    def make(name, mode="five", ann="", zeros=False, rows=ROWS):
        path = str(tmp_path / f"{name}.db")
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = SqliteVecStore(
            path, lambda texts: [ZERO if text == "zero" else Q for text in texts],
            DIM, ann=ann, shared=shared,
        )
        stores.append(store)
        data = list(rows)
        if zeros:
            data = [("zero0", "P0", "far", ZERO), *data, ("zero1", "P1", "far", ZERO)]
        # 옛 파일의 영벡터와 행 순서를 재현한다.
        with store._tx() as conn:
            for rid, pack, space, vec in data:
                params = store._insert_params(rid, rid, {"pack_id": pack, "space": space}, vec)
                conn.execute(store._insert_sql(), params)
        return store

    yield make
    for store in reversed(stores):
        store.close()


@pytest.mark.parametrize("mode", ["five", "single"])
@pytest.mark.parametrize("where", [None, {"pack_id": "P0"}, {"pack_id": {"$in": ["P0", "P1"]}}])
@pytest.mark.parametrize("n", [1, 4, 8])
def test_null_rows_do_not_displace_exact_top_k(opened, mode, where, n):
    clean = opened("clean", mode)
    mixed = opened("mixed", mode, zeros=True)
    assert mixed.query("Q", n, where) == clean.query("Q", n, where)


@pytest.mark.parametrize("mode", ["five", "single"])
@pytest.mark.parametrize("large_scope", [False, True])
def test_null_rows_preserve_residual_fallback(opened, monkeypatch, mode, large_scope, caplog):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 2)
    if large_scope:
        monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    where = {"$and": [{"pack_id": {"$in": ["P0", "P1"]}}, {"space": "far"}]}
    clean = opened("clean", mode)
    mixed = opened("mixed", mode, zeros=True)
    assert mixed.query("Q", 2, where) == clean.query("Q", 2, where)
    assert "code=exact_filter_fallback_failed" not in caplog.text


@pytest.mark.parametrize("mode", ["five", "single"])
@pytest.mark.parametrize("ann", ["", "binary"])
@pytest.mark.parametrize("where", [None, {"pack_id": "P0"}, {"space": "far"}])
def test_zero_query_fails(opened, mode, ann, where):
    store = opened("mixed", mode, ann, zeros=True)
    with pytest.raises(ValueError, match="float32"):
        store.query("zero", 4, where)
    assert not store._conn.in_transaction


@pytest.mark.parametrize("mode", ["five", "single"])
@pytest.mark.parametrize("ann", ["", "binary"])
def test_only_zero_rows_return_no_results(opened, mode, ann):
    store = opened("zero", mode, ann, zeros=True, rows=[])
    assert store.query("Q", 4) == []
    assert store.query("Q", 4, {"space": "far"}) == []


@pytest.mark.parametrize("mode", ["five", "single"])
def test_binary_refinement_skips_the_same_null_distance(opened, mode):
    clean = opened("clean", mode, "binary")
    mixed = opened("mixed", mode, "binary", zeros=True)
    assert mixed.query("Q", 4) == clean.query("Q", 4)
    refined = mixed._ann_refine_exact(Q, ["zero0", "near", "opposite", "zero1"])
    assert [row["id"] for row in refined] == ["near", "opposite"]
    assert [row["distance"] for row in refined] == [0.0, 2.0]


def test_short_restricted_result_can_exclude_null_rows(opened, monkeypatch, caplog):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 2)
    rows = [("near0", "P0", "near", Q), ("near1", "P0", "near", Q), ROWS[-1]]
    store = opened("mixed", zeros=True, rows=rows)
    assert [row["id"] for row in store.query("Q", 2, {"space": "far"})] == ["opposite"]
    assert "code=exact_filter_fallback_failed" not in caplog.text


def test_null_row_predicate_error_does_not_hide_valid_match(opened, monkeypatch, caplog):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 2)
    store = opened("mixed", zeros=True)
    for rid, score in [("zero0", "bad"), ("zero1", "bad"), ("near", 0),
                       ("tie0", 0), ("tie1", 0), ("orthogonal", 0), ("opposite", 1)]:
        store._conn.execute(
            f"UPDATE {store._table} SET metadata = ? WHERE node_id = ?",
            [json.dumps({"pack_id": "P0", "score": score}), rid],
        )
    store._conn.commit()
    assert [row["id"] for row in store.query("Q", 1, {"score": {"$gt": 0}})] == ["opposite"]
    assert "code=exact_filter_fallback_failed" not in caplog.text


def test_hidden_first_restricted_ids_do_not_become_exact_empty_answer(opened, monkeypatch, caplog):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 2)
    store = opened("mixed")
    hidden = []

    def authorizer(action, arg1, arg2, *_rest):
        if action == sqlite3.SQLITE_READ and arg1 == "json_each" and arg2 == "value" and not hidden:
            hidden.append(1)
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        assert store.query("Q", 2, {"space": "far"})
        assert "code=exact_filter_fallback_failed" in caplog.text
    finally:
        store._conn.set_authorizer(None)


def test_null_mix_keeps_tie_distance_and_count_without_new_id_policy(opened):
    rows = [(f"v{i}", "P0", "same", Q) for i in range(1025)]
    clean = opened("clean", rows=rows)
    mixed = opened("mixed", rows=rows, zeros=True)
    for n in (1, 4):
        expected = clean.query("Q", n)
        found = mixed.query("Q", n)
        assert len(found) == len(expected) == n
        assert len({row["id"] for row in found}) == n
        assert all(row["id"].startswith("v") for row in found)
        assert [row["distance"] for row in found] == [row["distance"] for row in expected]


def test_null_rows_outside_pack_do_not_change_its_top_k(opened):
    clean = opened("clean")
    mixed = opened("mixed", rows=[("outside", "P9", "far", ZERO), *ROWS])
    assert mixed.query("Q", 4, {"pack_id": "P1"}) == clean.query("Q", 4, {"pack_id": "P1"})


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("metric", ["l2", "l2 /* embedding float[8] distance_metric=cosine */"])
def test_l2_zero_row_does_not_become_a_cosine_null_exclusion(opened, temporary, metric):
    store = opened("metric")
    if temporary:
        ddl = store._create_table_sql().replace(
            f"IF NOT EXISTS {store._table}", f"IF NOT EXISTS temp.{store._table}", 1,
        )
    else:
        store._conn.execute(f"DROP TABLE {store._table}")
        ddl = store._create_table_sql()
    store._conn.execute(ddl.replace("distance_metric=cosine", f"distance_metric={metric}"))
    store._conn.execute(store._insert_sql(), store._insert_params("zero", "zero", {}, ZERO))
    store._conn.commit()
    assert store._knn(Q, 1, None)[0]["distance"] == 1.0
    assert store._knn_distances(Q, ["zero"]) == {"zero": 1.0}
    with pytest.raises(TypeError):
        store._ann_refine_exact(Q, ["zero"])
    store._conn.execute(f"UPDATE {store._table} SET metadata = ? WHERE node_id = ?", ["{", "zero"])
    store._conn.commit()
    with pytest.raises(json.JSONDecodeError):
        store._knn_matching(Q, lambda metadata: True, 1, None)
    with pytest.raises(json.JSONDecodeError):
        store._ann_refine_exact(Q, ["zero"])


def test_metadata_error_keeps_original_exception_when_null_check_fails(opened, monkeypatch):
    store = opened("metadata")
    store._conn.execute(
        f"UPDATE {store._table} SET metadata = ? WHERE node_id = ?", ["{", "near"],
    )
    store._conn.commit()

    def unreadable(*_args):
        raise sqlite3.OperationalError("unreadable")

    monkeypatch.setattr(store, "_knn_distances", unreadable)
    with pytest.raises(json.JSONDecodeError):
        store._knn_matching(Q, lambda metadata: True, 1, None)


@pytest.mark.parametrize("temporary", [False, True])
def test_float32_cosine_null_uses_actual_knn_distance(opened, temporary):
    store = opened("metric")
    if temporary:
        ddl = store._create_table_sql().replace(
            f"IF NOT EXISTS {store._table}", f"IF NOT EXISTS temp.{store._table}", 1,
        )
    else:
        store._conn.execute(f"DROP TABLE {store._table}")
        ddl = store._create_table_sql()
    store._conn.execute(ddl.replace("embedding float[", "embedding float32["))
    for rid, vec in [("zero", ZERO), ("near", Q)]:
        store._conn.execute(store._insert_sql(), store._insert_params(rid, rid, {}, vec))
    store._conn.commit()
    assert store._knn_distances(Q, ["zero", "near"]) == {"zero": None, "near": 0.0}
    assert [row["id"] for row in store._knn_matching(Q, lambda metadata: True, 2, None)] == ["near"]
    assert [row["id"] for row in store._ann_refine_exact(Q, ["zero", "near"])] == ["near"]


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("metric", ["cosine", "l2"])
def test_distance_probe_batches_unique_ids_across_the_cap(opened, monkeypatch, temporary, metric):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 2)
    store = opened("batches")
    if temporary:
        ddl = store._create_table_sql().replace(
            f"IF NOT EXISTS {store._table}", f"IF NOT EXISTS temp.{store._table}", 1,
        )
    else:
        store._conn.execute(f"DROP TABLE {store._table}")
        ddl = store._create_table_sql()
    store._conn.execute(ddl.replace("embedding float[", "embedding float32[").replace(
        "distance_metric=cosine", f"distance_metric={metric}",
    ))
    ids = ["z0", "n0", "z1", "n1", "z2"]
    for index, rid in enumerate(ids):
        vec = ZERO if index % 2 == 0 else Q
        store._conn.execute(store._insert_sql(), store._insert_params(rid, rid, {}, vec))
    store._conn.commit()
    queries = []
    store._conn.set_trace_callback(
        lambda sql: queries.append(sql) if sql.startswith("SELECT distance, node_id") else None,
    )
    try:
        distances = store._knn_distances(Q, ids + ids)
    finally:
        store._conn.set_trace_callback(None)
    assert len(queries) == 3
    assert set(distances) == set(ids)
    assert all(distances[rid] == 0.0 for rid in ["n0", "n1"])
    assert all(distances[rid] == (None if metric == "cosine" else 1.0) for rid in ["z0", "z1", "z2"])
    with pytest.raises(sqlite3.DatabaseError, match="cannot confirm KNN distance"):
        store._knn_distances(Q, [*ids, "missing"])


def test_distance_probe_requires_the_requested_row(opened):
    store = opened("probe")
    with pytest.raises(sqlite3.DatabaseError, match="cannot confirm KNN distance"):
        store._knn_distances(Q, ["missing"])


@pytest.mark.parametrize("mode", ["five", "single"])
def test_ann_null_pool_recovers_a_negative_cosine_neighbor(opened, mode):
    rows = [(f"z{i}", "P0", "far", ZERO) for i in range(32)] + [ROWS[-1]]
    store = opened("pool", mode, "binary", rows=rows)
    assert [row["id"] for row in store.query("Q", 1)] == ["opposite"]


def test_ann_without_nulls_does_not_gain_an_exact_fallback(opened, monkeypatch):
    store = opened("pool", ann="binary")

    def forbidden(*_args, **_kwargs):
        pytest.fail("NULL 없는 ANN은 exact로 복귀하지 않는다")

    monkeypatch.setattr(store, "_exact_filtered", forbidden)
    assert store.query("Q", 1)[0]["id"] == "near"


def test_ann_null_pool_preserves_exact_fallback_error(opened, monkeypatch):
    rows = [(f"z{i}", "P0", "far", ZERO) for i in range(32)] + [ROWS[-1]]
    store = opened("pool", ann="binary", rows=rows)
    error = sqlite3.OperationalError("exact failed")

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(store, "_exact_filtered", fail)
    with pytest.raises(sqlite3.OperationalError) as caught:
        store.query("Q", 1)
    assert caught.value is error


def test_predicate_errors_probe_a_block_without_evaluating_later_rows(opened, monkeypatch):
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 4)
    rows = [(f"z{i}", "P0", "far", ZERO) for i in range(3)] + [ROWS[-1], ROWS[0]]
    store = opened("errors", rows=rows)
    evaluated = []
    error = ValueError("first nonnull error")
    original = store._knn_distances
    probes = []

    def probe(qvec, ids):
        probes.append(ids)
        return original(qvec, ids)

    def predicate(metadata):
        evaluated.append(metadata["order"])
        raise error

    for index, (rid, _p, _s, _v) in enumerate(rows):
        store._conn.execute(f"UPDATE {store._table} SET metadata = ? WHERE node_id = ?",
                            [json.dumps({"order": index}), rid])
    store._conn.commit()
    monkeypatch.setattr(store, "_knn_distances", probe)
    with pytest.raises(ValueError) as caught:
        store._knn_matching(Q, predicate, 1, None)
    assert caught.value is error
    assert evaluated == [0, 1, 2, 3]
    assert len(probes) == 1
    assert len(probes[0]) == 4


def test_valid_distance_metadata_error_is_not_suppressed(opened):
    store = opened("metadata")
    store._conn.execute(
        f"UPDATE {store._table} SET metadata = ? WHERE node_id = ?", ["{", "near"],
    )
    store._conn.commit()
    with pytest.raises(json.JSONDecodeError):
        store._knn_matching(Q, lambda metadata: True, 1, None)
