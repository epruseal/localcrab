"""정확 경로 후필터의 상위 k 절단 누락 (#739).

vec0 KNN은 상위 k(많아야 `_VEC0_K_MAX`)개만 낸다. 조건(space 등)을 그 뒤에 거르면 조건에 맞는 행이
상위 k 밖에 있을 때 결과에서 빠진다. 아래 시험은 `_VEC0_K_MAX`를 작게 바꾸고 조건에 맞는 행을 질의에서
멀리 둔다. 정답은 조건에 맞는 행 전부를 정확한 cosine 거리로 채점한 상위 n개다. 시험 데이터의 거리는
모두 서로 다르다.
"""

from __future__ import annotations

import json
import logging
import sqlite3

import numpy as np
import pytest
import sqlite_vec

from opencrab.ontology.query import _build_chroma_where
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore, _build_predicate

DIM = 16
K_CAP = 8
MODES = ["five", "single"]
VEC_MODULE = "opencrab.stores.sqlite_vec_store"

Q = np.zeros(DIM, dtype=np.float32)
Q[0] = 1.0


def _query_ef(texts):
    return [Q.tolist() for _ in texts]


def _at(angle_deg, axis):
    """Q와 cosine 거리가 `1 - cos(angle)`인 단위 벡터. 각도가 다르면 거리가 다르다."""
    vec = np.zeros(DIM, dtype=np.float32)
    vec[0] = np.cos(np.radians(angle_deg))
    vec[axis] = np.sin(np.radians(angle_deg))
    return vec


def _rows(packs):
    """`near` 행 24개가 상위 `K_CAP`개를 채운다. `far` 행 6개는 모두 그보다 멀다."""
    rows = [
        (f"near{i:02d}", packs[i % len(packs)], "near", _at(1 + 0.5 * i, 1 + i % (DIM - 1)))
        for i in range(3 * K_CAP)
    ]
    rows += [(f"far{j}", packs[j % len(packs)], "far", _at(40 + 6 * j, 1 + j)) for j in range(6)]
    return rows


def _reference(rows, where, n):
    pred = _build_predicate(where)
    scored = sorted(
        (1.0 - float(np.dot(Q, vec)), rid)
        for rid, pack, space, vec in rows
        if pred is None or pred({"pack_id": pack, "space": space})
    )
    return [rid for _d, rid in scored[:n]]


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """`make(mode, ann, rows)`로 저장소를 열고 행을 쓴다. 시험 끝에 모두 닫는다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", K_CAP)
    stores = []

    def make(mode, ann, rows):
        path = str(tmp_path / "vec.db")
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = SqliteVecStore(path, embedding_function=_query_ef, dim=DIM, ann=ann, shared=shared)
        stores.append(store)
        store.upsert_precomputed(
            [f"doc {rid}" for rid, _p, _s, _v in rows],
            [{"pack_id": pack, "space": space} for _r, pack, space, _v in rows],
            [rid for rid, _p, _s, _v in rows],
            [vec.tolist() for _r, _p, _s, vec in rows],
        )
        return path, store

    yield make
    for store in reversed(stores):
        store.close()


def _calls(monkeypatch, store, name):
    original = getattr(store, name)
    calls = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, name, wrapper)
    return calls


def _ids(hits):
    return [hit["id"] for hit in hits]


def _raw_insert(path, table, node_id, partition, vec, metadata_text):
    """저장소의 쓰기 경로를 거치지 않고 행 하나를 쓴다(bit 열이 없는 `ann=""` 표)."""
    conn = sqlite3.connect(path)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute(
            f"INSERT INTO {table}(node_id, pack_id, embedding, document, metadata) VALUES (?, ?, ?, ?, ?)",
            (node_id, partition, vec.astype(np.float32).tobytes(), f"doc {node_id}", metadata_text),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 두 KNN 자리의 누락 (수정 전 실패)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("ann", ["", "binary"])
def test_filter_without_pack_scope_returns_the_exact_matches(opened, mode, ann):
    """전역 자리: 팩 조건 없이 space 조건만 있는 질의. ANN 설정과 무관하게 정확 경로를 탄다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened(mode, ann, rows)
    where = _build_chroma_where(spaces=["far"], pack_ids=None)
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_large_scope_without_ann_returns_the_exact_matches(opened, monkeypatch, mode):
    """전역 자리: 팩이 `_PACK_KNN_MAX`보다 많은 범위가 ANN 없이(`ann=""`) 전역 정확 KNN을 탄다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    rows = _rows(["P0", "P1", "P2"])
    _path, store = opened(mode, "", rows)
    where = _build_chroma_where(spaces=["far"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("ann", ["", "binary"])
def test_per_pack_scope_with_a_large_pack_returns_the_exact_matches(opened, mode, ann):
    """팩별 자리: 팩이 `_PACK_KNN_MAX` 이하인 범위. 팩 P0의 행 수가 k를 넘는다."""
    rows = _rows(["P0"]) + [("other", "P1", "far", _at(80, 9))]
    _path, store = opened(mode, ann, rows)
    where = _build_chroma_where(spaces=["far"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_every_cut_call_bounds_the_answer(opened, mode):
    """팩 두 개의 KNN이 모두 k개를 채운다. 맞는 행 n개는 먼 팩에서 찼지만, 가까운 팩의 마지막 행보다
    멀다. 가까운 팩의 k 밖에 더 가까운 맞는 행이 있으므로 완전하지 않다."""
    rows = [(f"p0near{i:02d}", "P0", "near", _at(1 + 0.5 * i, 1 + i % 7)) for i in range(K_CAP + 4)]
    rows += [(f"p0far{i}", "P0", "far", _at(10 + i, 8 + i)) for i in range(3)]
    rows += [(f"p1far{i:02d}", "P1", "far", _at(20 + 5 * i, 1 + i % 15)) for i in range(K_CAP + 4)]
    _path, store = opened(mode, "", rows)
    where = _build_chroma_where(spaces=["far"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


# ---------------------------------------------------------------------------
# 범위, 대조군, 기존 동작으로 돌아가기
# ---------------------------------------------------------------------------


def test_per_pack_fallback_keeps_the_partition_scope(opened):
    """partition 값이 요청 팩 밖인 행은 메타데이터 `pack_id`가 요청 팩이어도 팩별 자리의 답에 들지 않는다."""
    rows = _rows(["P0"])
    path, store = opened("five", "", rows)
    _raw_insert(
        path, store._table, "outside", "P9", _at(30, 3),
        json.dumps({"pack_id": "P0", "space": "far"}),
    )
    where = _build_chroma_where(spaces=["far"], pack_ids=["P0", "P1"])
    hits = store.query("Q", n_results=4, where=where)
    assert "outside" not in _ids(hits)
    assert _ids(hits) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_complete_results_do_not_take_the_fallback(opened, monkeypatch, mode):
    """상위 k 안에서 맞는 행이 n개 차거나, 절단된 KNN 호출이 없으면 대체 질의를 하지 않는다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened(mode, "", rows)
    fallback = _calls(monkeypatch, store, "_knn_matching")
    for where in (
        _build_chroma_where(spaces=["near"], pack_ids=None),
        _build_chroma_where(spaces=["near"], pack_ids=["P0", "P1"]),
        _build_chroma_where(spaces=None, pack_ids=["P0"]),
        _build_chroma_where(spaces=["far"], pack_ids=["P9"]),
        None,
    ):
        assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)
    # 상위 k개가 모두 맞고 요청 수가 k와 같다: n번째 맞는 행이 마지막 행이다.
    where = _build_chroma_where(spaces=["near"], pack_ids=None)
    assert _ids(store.query("Q", n_results=K_CAP, where=where)) == _reference(rows, where, K_CAP)
    assert fallback == []


def test_request_above_the_k_cap_keeps_the_prior_path(opened, monkeypatch):
    """`n_results`가 `_VEC0_K_MAX`보다 크면 대체 질의를 하지 않는다(KNN 하나의 k 상한)."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    fallback = _calls(monkeypatch, store, "_knn_matching")
    where = _build_chroma_where(spaces=["far"], pack_ids=["P0", "P1"])
    store.query("Q", n_results=K_CAP + 4, where=where)
    assert fallback == []


@pytest.mark.parametrize("metadata_text", ["{", "[]"])
def test_bad_metadata_outside_the_first_knn_returns_the_prior_result(opened, caplog, metadata_text):
    """첫 KNN 밖의 행 메타데이터를 판정하지 못하면 대체 질의를 버리고 기존 결과를 낸다."""
    rows = _rows(["P0", "P1"])
    path, store = opened("five", "", rows)
    _raw_insert(path, store._table, "bad", "P0", _at(85, 5), metadata_text)
    where = _build_chroma_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        hits = store.query("Q", n_results=4, where=where)
    assert hits == []  # 첫 KNN(near 행 8개)에는 맞는 행이 없다: 수정 전과 같은 결과
    assert "code=exact_filter_fallback_failed" in caplog.text


def test_missing_layout_returns_the_prior_result(opened, monkeypatch, caplog):
    """shadow 표 배치를 찾지 못하면 대체 질의를 하지 않고 기존 결과를 낸다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    monkeypatch.setattr(store, "_ann_layout", lambda conn: None)
    where = _build_chroma_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        assert store.query("Q", n_results=4, where=where) == []
    assert "code=exact_filter_fallback_unsupported" in caplog.text


def test_non_text_primary_key_returns_the_prior_result(tmp_path, monkeypatch, caplog):
    """`node_id`가 TEXT 기본 키가 아닌 표에서는 대체 질의를 하지 않는다."""
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", K_CAP)
    path = str(tmp_path / "custom.db")
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.execute(
        "CREATE VIRTUAL TABLE vectors_kure USING vec0(node_id INTEGER PRIMARY KEY, "
        f"pack_id TEXT partition key, embedding float[{DIM}] distance_metric=cosine, "
        "+document TEXT, +metadata TEXT)"
    )
    rows = _rows(["P0", "P1"])
    for i, (rid, pack, space, vec) in enumerate(rows):
        conn.execute(
            "INSERT INTO vectors_kure(node_id, pack_id, embedding, document, metadata) VALUES (?, ?, ?, ?, ?)",
            (i + 1, pack, vec.tobytes(), rid, json.dumps({"pack_id": pack, "space": space})),
        )
    conn.commit()
    conn.close()
    store = SqliteVecStore(path, embedding_function=_query_ef, dim=DIM)
    try:
        where = _build_chroma_where(spaces=["far"], pack_ids=None)
        with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
            assert store.query("Q", n_results=4, where=where) == []
        assert "code=exact_filter_fallback_unsupported" in caplog.text
    finally:
        store.close()


def test_fallback_reads_the_state_of_the_first_knn(opened, monkeypatch):
    """다섯 파일 모드: 첫 KNN 뒤 대체 질의 전에 다른 연결이 맞는 행을 지워도 첫 KNN의 읽기 상태로 답한다."""
    rows = _rows(["P0", "P1"]) + [("mid", "P0", "far", _at(0.2, 7))]
    path, store = opened("five", "", rows)
    original = store._knn_matching

    def delete_then_match(*args, **kwargs):
        other = sqlite3.connect(path)
        try:
            other.enable_load_extension(True)
            sqlite_vec.load(other)
            other.execute(f"DELETE FROM {store._table} WHERE node_id = 'mid'")
            other.commit()
        finally:
            other.close()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "_knn_matching", delete_then_match)
    where = _build_chroma_where(spaces=["far"], pack_ids=None)
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_no_matching_rows_returns_nothing(opened, mode):
    rows = _rows(["P0", "P1"])
    _path, store = opened(mode, "", rows)
    assert store.query("Q", n_results=4, where={"space": "nosuch"}) == []
