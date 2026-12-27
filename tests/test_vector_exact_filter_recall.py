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

from opencrab.ontology.query import _build_where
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
    where = _build_where(spaces=["far"], pack_ids=None)
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_large_scope_without_ann_returns_the_exact_matches(opened, monkeypatch, mode):
    """전역 자리: 팩이 `_PACK_KNN_MAX`보다 많은 범위가 ANN 없이(`ann=""`) 전역 정확 KNN을 탄다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    rows = _rows(["P0", "P1", "P2"])
    _path, store = opened(mode, "", rows)
    where = _build_where(spaces=["far"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("ann", ["", "binary"])
def test_per_pack_scope_with_a_large_pack_returns_the_exact_matches(opened, mode, ann):
    """팩별 자리: 팩이 `_PACK_KNN_MAX` 이하인 범위. 팩 P0의 행 수가 k를 넘는다."""
    rows = _rows(["P0"]) + [("other", "P1", "far", _at(80, 9))]
    _path, store = opened(mode, ann, rows)
    where = _build_where(spaces=["far"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


@pytest.mark.parametrize("mode", MODES)
def test_every_cut_call_bounds_the_answer(opened, mode):
    """팩 두 개의 KNN이 모두 k개를 채운다. 맞는 행 n개는 먼 팩에서 찼지만, 가까운 팩의 마지막 행보다
    멀다. 가까운 팩의 k 밖에 더 가까운 맞는 행이 있으므로 완전하지 않다."""
    rows = [(f"p0near{i:02d}", "P0", "near", _at(1 + 0.5 * i, 1 + i % 7)) for i in range(K_CAP + 4)]
    rows += [(f"p0far{i}", "P0", "far", _at(10 + i, 8 + i)) for i in range(3)]
    rows += [(f"p1far{i:02d}", "P1", "far", _at(20 + 5 * i, 1 + i % 15)) for i in range(K_CAP + 4)]
    _path, store = opened(mode, "", rows)
    where = _build_where(spaces=["far"], pack_ids=["P0", "P1"])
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
    where = _build_where(spaces=["far"], pack_ids=["P0", "P1"])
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
        _build_where(spaces=["near"], pack_ids=None),
        _build_where(spaces=["near"], pack_ids=["P0", "P1"]),
        _build_where(spaces=None, pack_ids=["P0"]),
        _build_where(spaces=["far"], pack_ids=["P9"]),
        None,
    ):
        assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)
    # 상위 k개가 모두 맞고 요청 수가 k와 같다: n번째 맞는 행이 마지막 행이다.
    where = _build_where(spaces=["near"], pack_ids=None)
    assert _ids(store.query("Q", n_results=K_CAP, where=where)) == _reference(rows, where, K_CAP)
    assert fallback == []


def test_request_above_the_k_cap_keeps_the_prior_path(opened, monkeypatch):
    """`n_results`가 `_VEC0_K_MAX`보다 크면 대체 질의를 하지 않는다(KNN 하나의 k 상한)."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    fallback = _calls(monkeypatch, store, "_knn_matching")
    where = _build_where(spaces=["far"], pack_ids=["P0", "P1"])
    store.query("Q", n_results=K_CAP + 4, where=where)
    assert fallback == []


@pytest.mark.parametrize("metadata_text", ["{", "null", "[]"])
def test_bad_metadata_outside_the_first_knn_keeps_exact_matches(opened, caplog, metadata_text):
    """대체 질의는 첫 KNN 밖의 손상 행을 기록하고 정상 행으로 결과를 채운다."""
    rows = _rows(["P0", "P1"])
    path, store = opened("five", "", rows)
    _raw_insert(path, store._table, "bad", "P0", _at(85, 5), metadata_text)
    where = _build_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        hits = store.query("Q", n_results=4, where=where)
    assert _ids(hits) == _reference(rows, where, 4)
    assert "cannot read vector metadata: code=vector_metadata_corrupt rows=1" in caplog.messages
    assert "code=exact_filter_fallback_failed" not in caplog.text


def test_missing_layout_returns_the_prior_result(opened, monkeypatch, caplog):
    """shadow 표 배치를 찾지 못하면 대체 질의를 하지 않고 기존 결과를 낸다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    monkeypatch.setattr(store, "_ann_layout", lambda conn: None)
    where = _build_where(spaces=["far"], pack_ids=None)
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
        where = _build_where(spaces=["far"], pack_ids=None)
        with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
            assert store.query("Q", n_results=4, where=where) == []
        assert "code=exact_filter_fallback_unsupported" in caplog.text
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 다섯 파일 모드의 읽기 상태: 트랜잭션 문장 없이 data_version으로 확인한다
# ---------------------------------------------------------------------------


def _other_conn(path, sql):
    """다른 연결로 SQL 하나를 실행하고 커밋한다."""
    other = sqlite3.connect(path)
    try:
        other.enable_load_extension(True)
        sqlite_vec.load(other)
        other.execute(sql)
        other.commit()
    finally:
        other.close()


def _once_before(monkeypatch, store, name, action):
    """`store.<name>`의 첫 호출 전에만 `action()`을 실행한다."""
    original = getattr(store, name)
    done = []

    def wrapper(*args, **kwargs):
        if not done:
            done.append(1)
            action()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, name, wrapper)


MID = ("mid", "P0", "far", _at(0.2, 7))


def test_commit_between_knn_and_fallback_answers_from_one_state(opened, monkeypatch, caplog):
    """첫 KNN 뒤 대체 질의 전에 다른 연결이 맞는 행을 지우고 커밋하면, 다시 읽어 커밋 뒤 상태의 정답을 낸다."""
    rows = _rows(["P0", "P1"]) + [MID]
    path, store = opened("five", "", rows)
    _once_before(monkeypatch, store, "_knn_matching",
                 lambda: _other_conn(path, f"DELETE FROM {store._table} WHERE node_id = 'mid'"))
    where = _build_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        hits = _ids(store.query("Q", n_results=4, where=where))
    assert hits == _reference(rows[:-1], where, 4)
    assert "code=exact_read_state" not in caplog.text


def test_checkpoint_between_knn_and_fallback_keeps_the_answer(opened, monkeypatch):
    """쓰기 없는 체크포인트도 data_version을 바꿀 수 있다. 다시 읽으므로 정답을 버리지 않는다."""
    rows = _rows(["P0", "P1"]) + [MID]
    path, store = opened("five", "", rows)
    _once_before(monkeypatch, store, "_knn_matching",
                 lambda: _other_conn(path, "PRAGMA wal_checkpoint(TRUNCATE)"))
    versions = iter([1, 2, 2, 2])
    monkeypatch.setattr(store, "_data_version", lambda: next(versions))
    where = _build_where(spaces=["far"], pack_ids=None)
    assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)


def test_state_changing_on_every_attempt_returns_the_first_result(opened, monkeypatch, caplog):
    """시도마다 상태가 바뀌면 첫 시도의 첫 KNN 후필터 결과(#739 전 결과)를 낸다."""
    rows = _rows(["P0", "P1"]) + [MID]
    path, store = opened("five", "", rows)
    _once_before(monkeypatch, store, "_knn_matching",
                 lambda: _other_conn(path, f"DELETE FROM {store._table} WHERE node_id = 'mid'"))
    versions = iter(range(100))
    monkeypatch.setattr(store, "_data_version", lambda: next(versions))
    calls = _calls(monkeypatch, store, "_knn_matching")
    where = _build_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        hits = _ids(store.query("Q", n_results=4, where=where))
    assert hits == ["mid"]  # 첫 시도의 첫 KNN(mid + near 7개)을 거른 결과
    assert len(calls) == 3
    assert "code=exact_read_state_changed" in caplog.text


def test_commit_between_pack_knn_calls_answers_from_one_state(opened, monkeypatch):
    """팩별 자리: 첫 팩의 KNN 뒤 다른 연결이 커밋하면 두 상태가 섞인 답을 내지 않는다."""
    rows = [("a", "P0", "s", _at(3, 1)), ("x0", "P0", "t", _at(5, 2)), ("x1", "P1", "t", _at(7, 3))]
    path, store = opened("five", "", rows)

    def move():
        other = sqlite3.connect(path)
        try:
            other.enable_load_extension(True)
            sqlite_vec.load(other)
            other.execute(f"DELETE FROM {store._table} WHERE node_id = 'a'")
            other.execute(
                f"INSERT INTO {store._table}(node_id, pack_id, embedding, document, metadata)"
                " VALUES (?, ?, ?, ?, ?)",
                ("b", "P1", _at(4, 4).tobytes(), "doc b", json.dumps({"pack_id": "P1", "space": "s"})),
            )
            other.commit()
        finally:
            other.close()

    original = store._knn

    def knn(qvec, k, pack):
        result = original(qvec, k, pack)
        if pack == "P0" and not getattr(knn, "done", False):
            knn.done = True
            move()
        return result

    monkeypatch.setattr(store, "_knn", knn)
    where = _build_where(spaces=["s"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", n_results=2, where=where)) in (["a"], ["b"])


@pytest.mark.parametrize("kind", ["deny_begin", "interrupt_in_transaction"])
def test_connection_that_refuses_transactions_still_answers(opened, kind):
    """정확 경로는 트랜잭션 문장을 실행하지 않는다. 그 문장을 막는 연결에서도 정답을 내고 트랜잭션을 남기지 않는다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    conn = store._conn
    if kind == "deny_begin":
        conn.set_authorizer(
            lambda action, arg1, *_rest: sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "BEGIN" else sqlite3.SQLITE_OK
        )
    else:
        conn.set_progress_handler(lambda: int(conn.in_transaction), 1)
    try:
        where = _build_where(spaces=["far"], pack_ids=None)
        assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)
        assert not conn.in_transaction
    finally:
        conn.set_authorizer(None)
        conn.set_progress_handler(None, 1)


def test_unreadable_data_version_returns_the_first_result(opened, caplog):
    """data_version을 읽지 못하면 대체 질의 결과를 쓰지 않고 첫 KNN 후필터 결과를 낸다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened("five", "", rows)
    conn = store._conn
    conn.set_authorizer(
        lambda action, arg1, *_rest: sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" else sqlite3.SQLITE_OK
    )
    try:
        where = _build_where(spaces=["far"], pack_ids=None)
        with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
            assert store.query("Q", n_results=4, where=where) == []
        assert "code=exact_read_state_unavailable" in caplog.text
    finally:
        conn.set_authorizer(None)


def test_ignored_data_version_returns_the_first_result(opened, caplog):
    """authorizer가 data_version을 IGNORE로 막으면 그 PRAGMA는 행 없이 끝난다. 예외 없이 첫 KNN 후필터 결과를 낸다."""
    rows = _rows(["P0", "P1"]) + [MID]
    _path, store = opened("five", "", rows)
    conn = store._conn
    conn.set_authorizer(
        lambda action, arg1, *_rest: sqlite3.SQLITE_IGNORE
        if action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" else sqlite3.SQLITE_OK
    )
    try:
        where = _build_where(spaces=["far"], pack_ids=None)
        with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
            assert _ids(store.query("Q", n_results=4, where=where)) == ["mid"]
        assert "code=exact_read_state_unavailable" in caplog.text
    finally:
        conn.set_authorizer(None)


def test_failing_retry_returns_the_first_result(opened, monkeypatch, caplog):
    """다시 읽기가 실패하면 첫 시도의 결과를 낸다."""
    rows = _rows(["P0", "P1"]) + [MID]
    path, store = opened("five", "", rows)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("retry failed")

    def change():
        _other_conn(path, f"DELETE FROM {store._table} WHERE node_id = 'mid'")
        monkeypatch.setattr(store, "_knn", fail)

    _once_before(monkeypatch, store, "_knn_matching", change)
    where = _build_where(spaces=["far"], pack_ids=None)
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        assert _ids(store.query("Q", n_results=4, where=where)) == ["mid"]
    assert "code=exact_retry_failed" in caplog.text


def _after_first_knn(monkeypatch, store, action):
    """`store._knn`의 첫 호출이 끝난 직후에만 `action()`을 실행한다."""
    original = store._knn
    done = []

    def knn(qvec, k, pack):
        result = original(qvec, k, pack)
        if not done:
            done.append(1)
            action()
        return result

    monkeypatch.setattr(store, "_knn", knn)


def test_retry_rows_that_break_the_post_filter_return_the_first_result(opened, monkeypatch):
    """재시도에서 새로 읽은 행의 후필터가 실패하면 첫 시도의 결과를 낸다."""
    rows = [("kept", "P0", "s", _at(10, 1))] + [(f"x{i}", "P0", "t", _at(20 + i, 2 + i)) for i in range(3)]
    path, store = opened("five", "", rows)
    _after_first_knn(monkeypatch, store,
                     lambda: _raw_insert(path, store._table, "new", "P0", _at(0.5, 6), '{"space":"s"}'))
    original = store._post_filter

    def post_filter(hits, predicate, n):
        if "new" in _ids(hits):
            raise ValueError("post-filter failed")
        return original(hits, predicate, n)

    monkeypatch.setattr(store, "_post_filter", post_filter)
    assert _ids(store.query("Q", n_results=2, where={"space": "s"})) == ["kept"]


def test_failing_fallback_on_retry_returns_the_first_result(opened, monkeypatch):
    """재시도의 대체 질의가 정확한 답을 내지 못하면 그 시도의 절단 결과가 아니라 첫 시도의 결과를 낸다."""
    rows = [(f"n{i}", "P0", "t", _at(1 + i, 1 + i)) for i in range(K_CAP - 1)]
    rows += [("kept", "P0", "s", _at(K_CAP + 0.5, 9)), ("far", "P0", "s", _at(60, 10))]
    path, store = opened("five", "", rows)

    def push():
        _raw_insert(path, store._table, "n_new", "P0", _at(0.5, 11),
                    json.dumps({"pack_id": "P0", "space": "t"}))
        monkeypatch.setattr(store, "_knn_matching", lambda *args: None)

    _once_before(monkeypatch, store, "_knn_matching", push)
    assert _ids(store.query("Q", n_results=2, where={"space": "s"})) == ["kept"]


def test_concurrent_delete_in_retry_fallback_tries_the_next_attempt(opened, monkeypatch):
    """재시도의 대체 질의가 동시 삭제로 행이 모자라도 상태가 바뀌었으면 다음 시도가 한 상태의 답을 낸다.

    첫 팩의 KNN 뒤 a가 지워지고 b가 들어오므로 첫 시도의 행은 두 상태를 섞는다(a와 b).
    둘째 시도의 id 제한 KNN이 시작될 때 far가 지워진다. 셋째 시도는 마지막 상태(b만 맞음)를 읽는다.
    """
    rows = [(f"n{i}", "P0", "t", _at(1 + i, 1 + i)) for i in range(K_CAP - 1)]
    rows += [("a", "P0", "s", _at(K_CAP + 0.5, 9)), ("far", "P0", "s", _at(60, 10))]
    path, store = opened("five", "", rows)

    def move():
        other = sqlite3.connect(path)
        try:
            other.enable_load_extension(True)
            sqlite_vec.load(other)
            other.execute(f"DELETE FROM {store._table} WHERE node_id = 'a'")
            other.execute(
                f"INSERT INTO {store._table}(node_id, pack_id, embedding, document, metadata)"
                " VALUES (?, ?, ?, ?, ?)",
                ("b", "P1", _at(K_CAP + 1, 11).tobytes(), "doc b", json.dumps({"pack_id": "P1", "space": "s"})),
            )
            other.commit()
        finally:
            other.close()

    _after_first_knn(monkeypatch, store, move)
    restricted = []

    def trace(sql):
        if sql.startswith("SELECT node_id, distance") and "json_each" in sql:
            restricted.append(1)
            if len(restricted) == 2:
                _other_conn(path, f"DELETE FROM {store._table} WHERE node_id = 'far'")

    store._conn.set_trace_callback(trace)
    try:
        where = _build_where(spaces=["s"], pack_ids=["P0", "P1"])
        assert _ids(store.query("Q", n_results=3, where=where)) == ["b"]
    finally:
        store._conn.set_trace_callback(None)
    assert len(restricted) == 2


def test_short_restricted_knn_is_no_answer(opened, caplog):
    """id로 제한한 KNN이 요청보다 적은 행을 내면(연결이 json_each 값을 숨김) 정확한 답이 아니다. 첫 KNN 결과를 낸다."""
    rows = _rows(["P0", "P1"]) + [MID]
    _path, store = opened("five", "", rows)
    conn = store._conn
    conn.set_authorizer(
        lambda action, arg1, arg2, *_rest: sqlite3.SQLITE_IGNORE
        if action == sqlite3.SQLITE_READ and arg1 == "json_each" and arg2 == "value" else sqlite3.SQLITE_OK
    )
    try:
        where = _build_where(spaces=["far"], pack_ids=None)
        with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
            assert _ids(store.query("Q", n_results=4, where=where)) == ["mid"]
        assert "code=exact_filter_fallback_failed" in caplog.text
    finally:
        conn.set_authorizer(None)


@pytest.mark.parametrize("mode", MODES)
def test_query_inside_a_transaction_reads_no_data_version(opened, monkeypatch, mode):
    """단일 파일 모드의 질의 스냅숏과 호출자 트랜잭션 안에서는 이미 한 읽기 상태다."""
    rows = _rows(["P0", "P1"])
    _path, store = opened(mode, "", rows)
    calls = _calls(monkeypatch, store, "_data_version")
    where = _build_where(spaces=["far"], pack_ids=None)
    if mode == "five":
        store._conn.execute("BEGIN")
    try:
        assert _ids(store.query("Q", n_results=4, where=where)) == _reference(rows, where, 4)
    finally:
        if mode == "five":
            store._conn.rollback()
    assert calls == []


@pytest.mark.parametrize("mode", MODES)
def test_no_matching_rows_returns_nothing(opened, mode):
    rows = _rows(["P0", "P1"])
    _path, store = opened(mode, "", rows)
    assert store.query("Q", n_results=4, where={"space": "nosuch"}) == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("raw", ["{", "null", "[]"])
def test_corrupt_nearest_keeps_scoped_order(opened, monkeypatch, caplog, mode, raw):
    """손상된 첫 행이 팩 조건의 자리를 차지하거나 공간 색인을 막지 않는다."""
    from opencrab.stores.sqlite_vec_store import _SPACE_READ, _metadata_space

    rows = [("bad", "P0", "resource", _at(1, 1)), ("other", "P2", "resource", _at(2, 2)),
            ("first", "P1", "resource", _at(3, 3)), ("second", "P0", "concept", _at(4, 4)),
            ("third", "P0", "resource", _at(5, 5)), ("last", "P0", "resource", _at(6, 6))]
    _, store = opened(mode, "binary", rows)
    with store._tx() as conn:
        conn.execute(f"UPDATE {store._table} SET metadata=? WHERE node_id='bad'", (raw,))
    assert store.warm()
    warning = "cannot read vector metadata: code=vector_metadata_corrupt rows=1"
    cache = store._get_ann_cache()
    assert cache.spaces[list(cache.ids).index("bad")] == _SPACE_READ
    assert _ids(store.query("Q", 2, {"pack_id": "P0"})) == ["second", "third"]
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    refine = _calls(monkeypatch, store, "_ann_refine_exact")
    packs = ["P0", "P1"]
    assert _ids(store.query("Q", 3, {"pack_id": {"$in": packs}})) == ["first", "second", "third"]
    where = _build_where(spaces=["resource"], pack_ids=packs)
    assert _ids(store.query("Q", 3, where)) == ["first", "third", "last"]
    assert len(refine) == 2
    assert caplog.messages.count(warning) == 3
    assert _metadata_space(raw) is None
    assert "code=ann_scope_candidates_failed" not in caplog.text
    assert "code=exact_filter_fallback_failed" not in caplog.text


@pytest.mark.parametrize("raw", ["{", "null", "[]", None])
def test_corrupt_vector_reads_are_marked(opened, caplog, raw):
    """각 읽기 입구에서 손상 표식을 유지한다. 쓰기 검사는 소유를 추정하지 않는다."""
    from opencrab.pack.write_gate import CONFLICT_UNVERIFIABLE, source_identity_conflict

    path, store = opened("five", "", [])
    _raw_insert(path, store._table, "bad", "P0", _at(1, 1), raw)
    record = store.export_pack_vectors("P0")[0]
    for hit in (record, store.get_by_id("bad"), store.distances_of(Q.tolist(), ["bad"], ["P0"])[0],
                store.query("Q", 1)[0], store._ann_refine_exact(Q.tolist(), ["bad"])[0]):
        assert hit["id"] == "bad"
        assert hit["metadata"] == {}
        assert hit["property_decode_error"] is True
    assert [msg for msg in caplog.messages if "code=vector_metadata_corrupt" in msg] == [
        "cannot read vector metadata: code=vector_metadata_corrupt rows=1"
    ] * 5
    assert source_identity_conflict(None, store, source_id="bad", pack_id="P0") == CONFLICT_UNVERIFIABLE


def test_vector_search_skips_marked_hits():
    """혼합 검색은 팩 열로 고른 손상 행을 노출하지 않는다."""
    from unittest.mock import Mock

    from opencrab.ontology.query import HybridQuery

    query = HybridQuery.__new__(HybridQuery)
    query._vector = Mock(available=True)
    query._vector.query.return_value = [
        {"id": "bad", "metadata": {}, "property_decode_error": True},
        {"id": "good", "metadata": {"pack_id": "P0"}},
    ]
    assert [hit.source_id for hit in query._vector_search("Q", None, 2, pack_ids=["P0"])] == ["good"]


@pytest.mark.parametrize("ann", ["", "binary"])
def test_corrupt_metadata_warning_counts_rows_once(opened, monkeypatch, caplog, ann):
    """같은 손상 행을 여러 번 읽어도 질의마다 한 줄에 행 수만 남긴다."""
    rows = [(f"bad{i}", "P0", "resource", _at(i + 1, 1)) for i in range(50)]
    rows.append(("good", "P1", "resource", _at(60, 2)))
    _, store = opened("five", ann, rows)
    with store._tx() as conn:
        conn.executemany(
            f"UPDATE {store._table} SET metadata='broken' WHERE node_id=?",
            [(f"bad{i}",) for i in range(50)],
        )
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    monkeypatch.setattr(store, "_ann_coarse_k", K_CAP)
    where = _build_where(spaces=["resource"], pack_ids=["P0", "P1"])
    assert _ids(store.query("Q", 1, where)) == ["good"]
    assert [msg for msg in caplog.messages if "code=vector_metadata_corrupt" in msg] == [
        "cannot read vector metadata: code=vector_metadata_corrupt rows=50"
    ]
    assert "code=ann_scope_candidates_failed" not in caplog.text


def test_uncertain_spaces_do_not_warn_about_corruption(opened, caplog):
    """공간 키가 없거나 둘인 객체, SQLite가 읽는 깊이를 넘은 객체는 손상으로 세지 않는다."""
    rows = [("missing", "P0", "resource", _at(1, 1)), ("twice", "P0", "resource", _at(2, 2)),
            ("deep", "P0", "resource", _at(3, 3))]
    _, store = opened("five", "binary", rows)
    with store._tx() as conn:
        conn.executemany(
            f"UPDATE {store._table} SET metadata=? WHERE node_id=?",
            [('{"pack_id":"P0"}', "missing"), ('{"pack_id":"P0","space":"concept","space":"resource"}', "twice"),
             ('{"pack_id":"P0","space":"resource","provenance":' + "[" * 1001 + "]" * 1001 + "}", "deep")],
        )
    assert store.warm()
    where = _build_where(spaces=["resource"], pack_ids=["P0"])
    assert _ids(store.query("Q", 2, where)) == ["twice", "deep"]
    assert "code=vector_metadata_corrupt" not in caplog.text
