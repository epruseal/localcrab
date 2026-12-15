"""범위 질의의 ANN 후보 단계와 ANN 캐시 신선도 (#705, #706, #707, #708).

#705: 큰 범위 질의(`pack_scope`)의 후보 단계가 조건 판정보다 먼저 후보 풀을 자르면 맞는 행을 잃는다.
#706: 이 저장소 객체를 거치지 않은 삭제가 가장 큰 rowid를 남기면 낡은 캐시가 계속 쓰인다.
#707: 비벡터 commit 뒤 락을 기다린 질의가 각자 재빌드한다. 더 오래된 스냅숏이 새 캐시를 덮는다.
#708: 쓰기 경로의 무효화가 commit 뒤에 일어나는 순서를 시험이 고정한다.

설계: `docs/issue-705-ann-scope-freshness.md`. 두 모드를 도는 시험은 다섯 파일 모드(`five`)와
단일 파일 모드(`single`)로 매개변수화한다.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
import sys
import threading

import numpy as np
import pytest
from _vec_helpers import MockEF

from opencrab.ontology.query import _build_chroma_where
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore, _build_predicate

DIM = 32
N = 40
IDS = [f"n{i:02d}" for i in range(N)]
PACKS = ["A", "B", "C"]
MODES = ["five", "single"]
VEC_MODULE = "opencrab.stores.sqlite_vec_store"


# ---------------------------------------------------------------------------
# 공용 도우미
# ---------------------------------------------------------------------------


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """`make(mode, name, **kw)`로 저장소를 열고 시험 끝에 모두 닫는다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    stores = []

    def make(mode, name="vec.db", *, shared=None, ef=None, **kw):
        path = str(tmp_path / name)
        if shared is None and mode == "single":
            shared = SharedSqliteFile(path)
        store = SqliteVecStore(
            path, embedding_function=ef or MockEF(DIM), dim=DIM, ann="binary", shared=shared, **kw
        )
        stores.append(store)
        return path, shared, store

    yield make
    for store in reversed(stores):
        store.close()


def _load(store, ids=IDS):
    """팩 A, B, C를 돌려 가며 쓴다. 가장 큰 rowid의 행(마지막 id)은 팩 A다."""
    store.upsert_texts(
        texts=[f"synthetic document {i} topic {i % 7}" for i in range(len(ids))],
        metadatas=[{"pack_id": PACKS[i % 3], "space": "s1"} for i in range(len(ids))],
        ids=list(ids),
    )


def _ids(hits):
    return [hit["id"] for hit in hits]


def _counter(monkeypatch, obj, name):
    original = getattr(obj, name)
    calls = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)
    return calls


def _cache_builds(monkeypatch, vec):
    """새 캐시를 만든 횟수: 전체 빌드와 성공한 증분 갱신(#820)을 함께 센다.

    증분 갱신이 전제 불충족으로 None을 내면 뒤따르는 전체 빌드만 센다."""
    calls = []
    for name in ("_build_ann_cache", "_update_ann_cache"):
        original = getattr(vec, name)

        def wrapper(*args, _original=original, **kwargs):
            result = _original(*args, **kwargs)
            if result is not None:
                calls.append(1)
            return result

        monkeypatch.setattr(vec, name, wrapper)
    return calls


def _in_thread(fn):
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised by the caller
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


def _pause_once(monkeypatch, obj, name):
    """`obj.name`의 첫 호출에서 멈추는 래퍼. (멈춤 시작 이벤트, 풀기 이벤트)를 돌려준다."""
    original = getattr(obj, name)
    paused, resume = threading.Event(), threading.Event()
    state = {"done": False}

    def wrapper(*args, **kwargs):
        if not state["done"]:
            state["done"] = True
            paused.set()
            assert resume.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)
    return paused, resume


def _refined(monkeypatch, store):
    """정밀 재계산 단계에 넘어간 id를 모은다. 이 단계가 ANN 경로의 마지막 후보 집합이다."""
    seen: list[str] = []
    original = store._ann_refine_exact

    def wrapper(qvec, ids):
        seen.extend(ids)
        return original(qvec, ids)

    monkeypatch.setattr(store, "_ann_refine_exact", wrapper)
    return seen


def _non_vector_commit(path):
    side = sqlite3.connect(path)
    try:
        side.execute("CREATE TABLE IF NOT EXISTS unrelated (x INTEGER)")
        side.execute("INSERT INTO unrelated VALUES (1)")
        side.commit()
    finally:
        side.close()


_EXTERNAL_DELETE = (
    "import sqlite3, sys\n"
    "import sqlite_vec\n"
    "conn = sqlite3.connect(sys.argv[1])\n"
    "conn.enable_load_extension(True)\n"
    "sqlite_vec.load(conn)\n"
    "cur = conn.execute(sys.argv[2], tuple(sys.argv[3:]))\n"
    "conn.commit()\n"
    "print(cur.rowcount)\n"
)


def _external_delete(path, sql, *params):
    """다른 프로세스가 벡터 표의 행을 지운다. 시험 대상 저장소 객체의 무효화 훅은 불리지 않는다."""
    done = subprocess.run(
        [sys.executable, "-c", _EXTERNAL_DELETE, path, sql, *params],
        check=True, capture_output=True, text=True, timeout=120,
    )
    assert int(done.stdout.strip()) > 0, done


# ---------------------------------------------------------------------------
# 통제된 벡터: 질의 Q에 가까운 행과 먼 행
# ---------------------------------------------------------------------------

Q = np.zeros(DIM, dtype=np.float32)
Q[0] = 1.0


def _query_ef(texts):
    return [Q.tolist() for _ in texts]


def _unit(vec):
    return (vec / np.linalg.norm(vec)).astype(np.float32)


def _near(rng):
    """Q와 cosine이 1에 가깝다. 다른 축의 부호가 무작위라 Q와의 hamming 거리는 중간값 근처다."""
    return _unit(Q + 0.05 * rng.standard_normal(DIM).astype(np.float32))


def _far(angle_deg, axis):
    """Q와 `angle_deg`만큼 떨어진다. 모든 성분이 양수라 Q와의 hamming 거리가 가장 크다."""
    vec = np.full(DIM, 0.01, dtype=np.float32)
    vec[0] += np.cos(np.radians(angle_deg))
    vec[axis] += np.sin(np.radians(angle_deg))
    return _unit(vec)


def _write_rows(store, rows):
    """rows: (id, pack, space, vector) 목록을 임베딩 없이 쓴다."""
    store.upsert_precomputed(
        [f"doc {rid}" for rid, _p, _s, _v in rows],
        [{"pack_id": pack, "space": space} for _r, pack, space, _v in rows],
        [rid for rid, _p, _s, _v in rows],
        [vec.tolist() for _r, _p, _s, vec in rows],
    )


def _reference(rows, where, n):
    """조건에 맞는 행 가운데 Q와의 정확한 cosine 거리 상위 n개의 id. 팩별 정확 KNN과 같은 정답이다."""
    pred = _build_predicate(where)
    scored = [
        (1.0 - float(np.dot(Q, vec)), rid)
        for rid, pack, space, vec in rows
        if pred is None or pred({"pack_id": pack, "space": space})
    ]
    scored.sort()
    return [rid for _d, rid in scored[:n]]


# ---------------------------------------------------------------------------
# #705: 범위 질의의 후보 단계
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_scoped_space_filter_matches_exact_reference(opened, monkeypatch, mode):
    """팩이 `_PACK_KNN_MAX`보다 많은 범위에서 space 조건 질의가 팩별 정확 KNN 정답과 같다.

    질의에 가까운 다른 공간의 행이 rerank 상위 R개를 채우고, 요청 공간의 행은 그보다 멀다.
    """
    packs = [f"P{i:02d}" for i in range(34)]
    rng = np.random.default_rng(5)
    rows = [(f"near{i:03d}", packs[i % 34], "near", _near(rng)) for i in range(200)]
    rows += [(f"far{j}", packs[(5 * j) % 34], "far", _far(40 + 5 * j, 1 + j)) for j in range(8)]
    _path, _shared, vec = opened(mode, ef=_query_ef)
    _write_rows(vec, rows)
    rerank = _counter(monkeypatch, vec, "_knn_bit_rerank")
    refined = _refined(monkeypatch, vec)
    where = _build_chroma_where(spaces=["far"], pack_ids=packs)
    hits = vec.query("Q", n_results=5, where=where)
    assert rerank, "the binary ANN path must serve the large-scope query"
    # 후보 단계가 실패해 정확 경로로 답한 경우와 구별한다.
    assert refined, "the ANN path, not the exact fallback, must answer"
    assert _ids(hits) == _reference(rows, where, 5)


def _widen_rows():
    rng = np.random.default_rng(9)
    rows = [(f"near{i:02d}", ("N0", "N1", "N2")[i % 3], "near", _near(rng)) for i in range(60)]
    rows += [(f"far{j}", ("F0", "F1")[j % 2], "far", _far(30 + 5 * j, 1 + j)) for j in range(10)]
    return rows


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["residual", "pack_only"])
def test_scoped_candidates_widen_past_the_first_block(opened, monkeypatch, mode, kind):
    """후보 예산 T를 16으로 줄인다. 맞는 행은 모두 hamming 순서에서 첫 16개 밖에 있다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 16)
    rows = _widen_rows()
    _path, _shared, vec = opened(mode, ef=_query_ef, ann_coarse_k=16)
    _write_rows(vec, rows)
    rerank = _counter(monkeypatch, vec, "_knn_bit_rerank")
    refined = _refined(monkeypatch, vec)
    if kind == "residual":
        where = _build_chroma_where(spaces=["far"], pack_ids=["N0", "N1", "N2", "F0", "F1"])
    else:
        where = {"pack_id": {"$in": ["F0", "F1"]}}
    hits = vec.query("Q", n_results=5, where=where)
    assert rerank
    assert refined, "the ANN path, not the exact fallback, must answer"
    assert _ids(hits) == _reference(rows, where, 5)


@pytest.mark.parametrize("mode", MODES)
def test_extra_pack_operators_stay_in_the_candidate_filter(opened, monkeypatch, mode):
    """한 `pack_id` 조건의 `$ne`와 둘째 팩 절이 후보 판정에 든다. 가장 가까운 팩이 R개를 채워도 n개가 나온다."""
    packs = [f"P{i:02d}" for i in range(40)]
    rng = np.random.default_rng(3)
    rows = [(f"near{i:02d}", "P00", "s", _near(rng)) for i in range(40)]
    rows += [(f"far{j:02d}", packs[j], "s", _far(20 + 1.5 * j, 1 + (j % 31))) for j in range(1, 40)]
    _path, _shared, vec = opened(mode, ef=_query_ef)
    _write_rows(vec, rows)
    rerank = _counter(monkeypatch, vec, "_knn_bit_rerank")
    cases = [
        ({"pack_id": {"$in": packs[:33], "$ne": "P00"}}, 5),
        ({"$and": [{"pack_id": {"$in": packs[:34]}}, {"pack_id": {"$in": ["P10", "P20", "P30"]}}]}, 3),
        ({"$and": [{"pack_id": {"$in": packs[:33], "$ne": "P00"}}, {"space": "s"}]}, 5),
    ]
    for where, n in cases:
        hits = vec.query("Q", n_results=n, where=where)
        assert len(hits) == n, where
        assert all(_build_predicate(where)(hit["metadata"]) for hit in hits)
        assert _ids(hits) == _reference(rows, where, n)
    assert len(rerank) == len(cases)


def _load_mixed(store):
    store.upsert_texts(
        texts=[f"synthetic document {i} topic {i % 7}" for i in range(N)],
        metadatas=[{"pack_id": PACKS[i % 3], "space": ("s1", "s2")[(i // 3) % 2]} for i in range(N)],
        ids=list(IDS),
    )


@pytest.mark.parametrize("mode", MODES)
def test_pack_only_scope_reads_no_metadata(opened, monkeypatch, mode):
    """팩만 거르는 범위 질의는 후보 단계에서 메타데이터를 읽지 않는다. 다른 조건이 있으면 읽는다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    _path, _shared, vec = opened(mode)
    _load_mixed(vec)
    assert vec.query("synthetic document 3 topic 3")  # builds the cache
    conn = vec._conn
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        hits = vec.query("synthetic document 3 topic 3", n_results=N, where={"pack_id": {"$in": ["A", "B"]}})
        pack_only = list(statements)
        statements.clear()
        residual = vec.query(
            "synthetic document 3 topic 3", n_results=N,
            where=_build_chroma_where(spaces=["s1"], pack_ids=["A", "B"]),
        )
    finally:
        conn.set_trace_callback(None)
    # Statements that vec0 runs inside its own virtual-table calls (the refine point reads)
    # reach the trace with a leading "--"; only the store's own statements count here.
    def own(trace):
        return [s for s in trace if not s.lstrip().startswith("--")]

    assert hits and {h["metadata"]["pack_id"] for h in hits} == {"A", "B"}
    assert not [s for s in own(pack_only) if "_auxiliary" in s or "json_each" in s], pack_only
    assert residual and {h["metadata"]["space"] for h in residual} == {"s1"}
    assert [s for s in own(statements) if "_auxiliary" in s]


@pytest.mark.parametrize("mode", MODES)
def test_missing_partition_layout_falls_back_to_exact_path(opened, monkeypatch, caplog, mode):
    """캐시가 팩 값 없이 빌드되면 범위 질의는 경고 뒤 정확 경로로 답하고 캐시는 남는다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    _path, _shared, vec = opened(mode)
    _load_mixed(vec)
    monkeypatch.setattr(vec, "_ann_layout", lambda conn: None)
    where = _build_chroma_where(spaces=["s1"], pack_ids=["A", "B"])
    with caplog.at_level(logging.WARNING, logger=VEC_MODULE):
        hits = vec.query("synthetic document 3 topic 3", n_results=N, where=where)
    assert any("candidate" in record.getMessage() for record in caplog.records)
    cache = vec._ann_cache
    assert cache is not None
    monkeypatch.setattr(vec, "_ann", "")
    assert _ids(hits) == _ids(vec.query("synthetic document 3 topic 3", n_results=N, where=where))
    monkeypatch.setattr(vec, "_ann", "binary")
    build = _counter(monkeypatch, vec, "_build_ann_cache")
    exact = _counter(monkeypatch, vec, "_knn")
    assert vec.query("synthetic document 3 topic 3")
    assert not build and not exact
    assert vec._ann_cache is cache


# ---------------------------------------------------------------------------
# #706: 이 객체를 거치지 않은 삭제
# ---------------------------------------------------------------------------


def _scoped_query(store, n):
    return store.query("synthetic document 2 topic 2", n_results=n, where={"pack_id": {"$in": ["A", "B"]}})


def _assert_deleted_never_refined(monkeypatch, vec, deleted, first):
    """삭제 뒤 같은 스레드와 새 스레드의 질의(전역과 범위)가 지운 id를 정밀 재계산에 넘기지 않는다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    seen = _refined(monkeypatch, vec)

    def both():
        return vec.query("synthetic document 2 topic 2", n_results=N), _scoped_query(vec, N)

    order = ["new_thread", "same_thread"] if first == "new_thread" else ["same_thread", "new_thread"]
    for who in order:
        if who == "same_thread":
            both()
        else:
            thread, box = _in_thread(both)
            thread.join(60)
            assert "error" not in box, box
        assert seen, who
        assert not set(seen) & set(deleted), (who, sorted(set(seen) & set(deleted)))
        seen.clear()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("first", ["same_thread", "new_thread"])
def test_other_process_pack_delete_is_not_a_candidate(opened, monkeypatch, mode, first):
    path, _shared, vec = opened(mode)
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")  # the cache now holds pack B
    deleted = [rid for i, rid in enumerate(IDS) if PACKS[i % 3] == "B"]
    _external_delete(path, f"DELETE FROM {vec._table} WHERE pack_id = ?", "B")
    _assert_deleted_never_refined(monkeypatch, vec, deleted, first)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("first", ["same_thread", "new_thread"])
def test_other_process_non_max_row_delete_is_not_a_candidate(opened, monkeypatch, mode, first):
    path, _shared, vec = opened(mode)
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")
    _external_delete(path, f"DELETE FROM {vec._table} WHERE node_id = ?", "n05")
    _assert_deleted_never_refined(monkeypatch, vec, ["n05"], first)


def test_same_connection_write_by_another_store_is_seen(opened, monkeypatch):
    """단일 파일 모드에서 같은 연결을 쓰는 다른 저장소 객체의 삭제와 삽입을 다음 질의가 반영한다."""
    path, shared, vec = opened("single")
    _p, _s, other = opened("single", shared=shared)
    _load(vec)
    assert other._conn is vec._conn

    def warm():
        # 빌드 뒤 두 번째 질의가 stamp 비교를 통과해 빠른 경로 기록을 남긴다.
        # 그래서 아래 쓰기 뒤의 질의는 stamp가 아니라 빠른 경로를 먼저 만난다.
        # 내부 기록은 단언하지 않는다. 수정 전 코드에도 이 시험이 삭제 단언까지 닿아야 한다.
        assert vec.query("synthetic document 2 topic 2")
        assert vec.query("synthetic document 2 topic 2")

    warm()
    seen = _refined(monkeypatch, vec)
    other.delete(["n05"])
    assert vec.query("synthetic document 2 topic 2", n_results=N)
    assert seen and "n05" not in seen
    warm()
    seen.clear()
    other.upsert_texts(["brand new document"], [{"pack_id": "A", "space": "s1"}], ["added"])
    assert "added" in _ids(vec.query("brand new document", n_results=N))
    assert "added" in seen


@pytest.mark.parametrize("mode", MODES)
def test_reopened_connection_does_not_reuse_the_record(opened, monkeypatch, mode):
    """연결을 폐기한 스레드는 옛 연결의 빠른 경로 기록을 믿지 않는다.

    다른 프로세스가 그 사이에 commit해도 새 연결은 닫힌 연결과 같은 data_version과
    total_changes를 낼 수 있다. 두 연결은 연결 객체로만 구별된다.
    """
    path, _shared, vec = opened(mode)
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")  # the cache now holds pack B
    deleted = [rid for i, rid in enumerate(IDS) if PACKS[i % 3] == "B"]
    seen = _refined(monkeypatch, vec)

    def reader():
        assert vec.query("synthetic document 2 topic 2")
        # 옛 연결의 값은 연결에서 직접 읽는다. 수정 전 코드에도 이 시험이 동작 단언까지 닿아야 한다.
        old_conn = vec._conn
        old_dv = old_conn.execute("PRAGMA data_version").fetchone()[0]
        old_changes = old_conn.total_changes
        _external_delete(path, f"DELETE FROM {vec._table} WHERE pack_id = ?", "B")
        vec._discard_conn(old_conn)
        new_conn = vec._conn
        assert new_conn is not old_conn
        # 이 시험이 기대는 충돌: 다른 연결이 같은 값을 낸다.
        assert (new_conn.execute("PRAGMA data_version").fetchone()[0], new_conn.total_changes) == (
            old_dv,
            old_changes,
        )
        seen.clear()
        vec.query("synthetic document 2 topic 2", n_results=N)
        _scoped_query(vec, N)
        return list(seen)

    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    thread, box = _in_thread(reader)
    thread.join(60)
    assert "error" not in box, box
    assert box["value"]
    assert not set(box["value"]) & set(deleted), sorted(set(box["value"]) & set(deleted))


# ---------------------------------------------------------------------------
# #707: 비벡터 commit 뒤 대기 질의, 오래된 스냅숏
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_waiting_queries_after_non_vector_commit_build_at_most_once(opened, monkeypatch, mode):
    """각자 기록을 남긴 질의 스레드 네 개가 비벡터 commit 뒤 동시에 질의해도 빌드는 한 번이다."""
    path, _shared, vec = opened(mode)
    _load(vec)
    workers = 4
    recorded = threading.Barrier(workers + 1)
    go = threading.Event()
    boxes = [dict() for _ in range(workers)]

    def worker(k):
        try:
            vec.query(f"synthetic document {k} topic {k}", n_results=5)
            recorded.wait(30)
            assert go.wait(30)
            boxes[k]["value"] = vec.query(f"synthetic document {k} topic {k}", n_results=5)
        except BaseException as exc:  # noqa: BLE001 - checked below
            boxes[k]["error"] = exc

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(workers)]
    for thread in threads:
        thread.start()
    recorded.wait(30)
    vec._drop_ann_cache()
    _non_vector_commit(path)
    build = _cache_builds(monkeypatch, vec)
    exact = _counter(monkeypatch, vec, "_knn")
    # #820: the dropped cache stays as the base, so the first waiter updates it (no row
    # changed, nothing to quantize). Pause there, inside the build lock.
    paused, resume = _pause_once(monkeypatch, vec, "_update_ann_cache")
    real_lock = vec._ann_cache_lock
    attempts = []
    all_waiting = threading.Event()

    class Counted:
        def __enter__(self):
            attempts.append(1)
            if len(attempts) == workers:
                all_waiting.set()
            real_lock.acquire()

        def __exit__(self, *exc):
            real_lock.release()

    vec._ann_cache_lock = Counted()
    go.set()
    assert paused.wait(30)
    assert all_waiting.wait(30)
    resume.set()
    for thread in threads:
        thread.join(60)
    assert all("error" not in box for box in boxes), boxes
    assert all(box["value"] for box in boxes)
    assert len(build) == 1
    assert not exact


@pytest.mark.parametrize("mode", MODES)
def test_non_vector_commit_keeps_a_warm_cache(opened, monkeypatch, mode):
    path, _shared, vec = opened(mode)
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    build = _counter(monkeypatch, vec, "_build_ann_cache")
    for _ in range(3):
        _non_vector_commit(path)
        assert vec.query("synthetic document 1 topic 1")
    assert not build


@pytest.mark.parametrize("cleared", [False, True])
def test_older_snapshot_does_not_replace_a_newer_cache(opened, monkeypatch, cleared):
    """질의 X가 오래된 스냅숏을 고정하고 빌드 락 앞에서 기다리는 동안 질의 Y가 새 캐시를 설치한다.

    `cleared`이면 X가 이어 가기 전에 락 없는 실패 처리처럼 캐시를 비운다. 어느 경우든 X는 빌드하지
    않고 자기 스냅숏의 정확 경로로 답한다.
    """
    path, _shared, vec = opened("single")
    _wp, _ws, writer = opened("single")  # another SharedSqliteFile: another connection, no hook into `vec`
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    writer.upsert_texts(["first external document"], [{"pack_id": "A", "space": "s1"}], ["ext1"])
    build = _cache_builds(monkeypatch, vec)
    real_lock = vec._ann_cache_lock
    entered, release = threading.Event(), threading.Event()
    state = {"calls": 0}

    class PauseFirst:
        def __enter__(self):
            state["calls"] += 1
            if state["calls"] == 1:
                entered.set()
                assert release.wait(30)
            real_lock.acquire()

        def __exit__(self, *exc):
            real_lock.release()

    vec._ann_cache_lock = PauseFirst()
    x_thread, x_box = _in_thread(lambda: vec.query("synthetic document 1 topic 1", n_results=N + 2))
    assert entered.wait(30)  # X has read the stamp inside its snapshot and waits before the build lock
    writer.upsert_texts(["second external document"], [{"pack_id": "A", "space": "s1"}], ["ext2"])
    y_hits = vec.query("synthetic document 1 topic 1", n_results=N + 2)
    assert "ext2" in _ids(y_hits)
    assert len(build) == 1
    newer = vec._ann_cache
    assert newer is not None
    if cleared:
        vec._ann_cache = None
    release.set()
    x_thread.join(60)
    assert "error" not in x_box, x_box
    assert len(build) == 1
    assert vec._ann_cache is (None if cleared else newer)
    x_ids = _ids(x_box["value"])
    assert "ext1" in x_ids and "ext2" not in x_ids


# ---------------------------------------------------------------------------
# #708: 무효화는 commit 뒤에 일어난다
# ---------------------------------------------------------------------------


def _write_call(vec, path):
    texts, metas = ["inserted document"], [{"pack_id": "A", "space": "s1"}]
    return {
        "add_texts": lambda: vec.add_texts(texts, metas, ["w1"]),
        "upsert_texts": lambda: vec.upsert_texts(texts, metas, ["n03"]),
        "upsert_precomputed": lambda: vec.upsert_precomputed(texts, metas, ["w1"], MockEF(DIM)(texts)),
        "import_vectors": lambda: vec.import_vectors(
            [{"id": "w1", "document": texts[0], "metadata": dict(metas[0]), "embedding": MockEF(DIM)(texts)[0]}],
            pack_id="A",
        ),
        "reset_collection": lambda: vec.reset_collection(),
    }[path]


def _states_at_commit(conn, vec):
    """연결이 COMMIT을 실행하는 순간의 (캐시 있음, epoch)를 모은다."""
    states = []

    def trace(statement):
        if statement.strip().upper().startswith("COMMIT"):
            states.append((vec._ann_cache is not None, vec._ann_epoch))

    conn.set_trace_callback(trace)
    return states


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("path", ["add_texts", "upsert_texts", "upsert_precomputed", "import_vectors"])
def test_insert_paths_invalidate_after_commit(opened, mode, path):
    _p, shared, vec = opened(mode)
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    epoch = vec._ann_epoch
    write = _write_call(vec, path)
    if mode == "single":
        with shared.unit_of_work():
            write()
            assert vec._ann_cache is not None and vec._ann_epoch == epoch
    else:
        conn = vec._conn
        states = _states_at_commit(conn, vec)
        try:
            write()
        finally:
            conn.set_trace_callback(None)
        assert states == [(True, epoch)], states
    assert vec._ann_cache is None and vec._ann_epoch == epoch + 1


def test_reset_collection_invalidates_after_commit(opened):
    """다섯 파일 모드만 시험한다. 전환 스키마가 있는 단일 모드는 `reset_collection`을 거부한다."""
    _p, _s, vec = opened("five")
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    epoch = vec._ann_epoch
    conn = vec._conn
    states = _states_at_commit(conn, vec)
    try:
        _write_call(vec, "reset_collection")()
    finally:
        conn.set_trace_callback(None)
    assert states == [(True, epoch)], states
    assert vec._ann_cache is None and vec._ann_epoch == epoch + 1


def test_pack_delete_sql_branch_invalidates_after_commit(opened):
    from opencrab.pack.load import _delete_pack_vectors

    _p, _s, vec = opened("five")
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    epoch = vec._ann_epoch
    conn = vec._conn
    states = _states_at_commit(conn, vec)
    try:
        count, _kind, confirmed = _delete_pack_vectors("B", vec, True)
    finally:
        conn.set_trace_callback(None)
    assert confirmed and count > 0
    assert states == [(True, epoch)], states
    assert vec._ann_cache is None and vec._ann_epoch == epoch + 1


def test_drop_waits_for_the_epoch_lock(opened):
    _p, _s, vec = opened("five")
    _load(vec)
    assert vec.query("synthetic document 1 topic 1")
    epoch = vec._ann_epoch
    vec._ann_epoch_lock.acquire()
    try:
        thread, box = _in_thread(vec._drop_ann_cache)
        thread.join(0.5)
        assert thread.is_alive()
        assert vec._ann_cache is not None and vec._ann_epoch == epoch
    finally:
        vec._ann_epoch_lock.release()
    thread.join(30)
    assert "error" not in box, box
    assert vec._ann_cache is None and vec._ann_epoch == epoch + 1


# ---------------------------------------------------------------------------
# 구현 후 검증 1회차 지적: 열린 트랜잭션, 표 이름 대소문자, 메타데이터 읽기 단위
# ---------------------------------------------------------------------------


def test_open_transaction_query_does_not_touch_the_cache(opened, monkeypatch):
    """AC11: 다섯 파일 모드에서 열린 트랜잭션 안의 질의는 캐시를 빌드하지 않는다.

    롤백은 `total_changes`를 되돌리지 않는다. 트랜잭션 안에서 미커밋 상태로 빌드한 캐시가
    남으면 롤백 뒤 질의가 지운 적 없는 행을 잃는다.
    """
    _p, _s, vec = opened("five")
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")
    assert vec.query("synthetic document 2 topic 2")
    conn = vec._conn
    build = _counter(monkeypatch, vec, "_build_ann_cache")
    conn.execute("BEGIN")
    try:
        conn.execute(f"DELETE FROM {vec._table} WHERE node_id = ?", ("n05",))
        for _ in range(2):
            hits = vec.query("synthetic document 2 topic 2", n_results=N)
            assert hits and "n05" not in _ids(hits)
    finally:
        conn.rollback()
    assert not build
    seen = _refined(monkeypatch, vec)
    hits = vec.query("synthetic document 2 topic 2", n_results=N)
    assert "n05" in _ids(hits)
    assert "n05" in seen


@pytest.mark.parametrize("mode", MODES)
def test_table_name_case_still_uses_the_ann_path(opened, monkeypatch, mode):
    """AC12: 소문자로 만든 표를 대문자 이름으로 연 저장소가 큰 범위 질의를 ANN 경로로 답한다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    _p, _s, lower = opened(mode, collection_name="vectors_case")
    _load_mixed(lower)
    _p, _s, upper = opened(mode, collection_name="VECTORS_CASE")
    assert upper._ann_layout(upper._conn) is not None
    refined = _refined(monkeypatch, upper)
    where = _build_chroma_where(spaces=["s1"], pack_ids=["A", "B"])
    hits = upper.query("synthetic document 3 topic 3", n_results=N, where=where)
    assert refined, "the ANN path, not the exact fallback, must answer"
    assert hits and all(_build_predicate(where)(hit["metadata"]) for hit in hits)
    monkeypatch.setattr(upper, "_ann", "")
    assert _ids(hits) == _ids(upper.query("synthetic document 3 topic 3", n_results=N, where=where))


_JSON_ARG = re.compile(r"json_each\('(\[[^']*\])'\)")


@pytest.mark.parametrize("mode", MODES)
def test_metadata_statement_reads_at_most_the_block_cap(opened, monkeypatch, mode):
    """AC13: 후보 예산(16)이 블록 상한(4)보다 커도 메타데이터 SQL 문 하나는 상한 이하의 행만 읽는다."""
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 16)
    monkeypatch.setattr(f"{VEC_MODULE}._ANN_BLOCK_MAX", 4)
    rows = _widen_rows()
    _path, _shared, vec = opened(mode, ef=_query_ef, ann_coarse_k=16)
    _write_rows(vec, rows)
    assert vec.query("Q")  # builds the cache
    refined = _refined(monkeypatch, vec)
    where = _build_chroma_where(spaces=["far"], pack_ids=["N0", "N1", "N2", "F0", "F1"])
    conn = vec._conn
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        hits = vec.query("Q", n_results=5, where=where)
    finally:
        conn.set_trace_callback(None)
    reads = [
        len(json.loads(match.group(1)))
        for s in statements
        if not s.lstrip().startswith("--") and "_auxiliary" in s
        for match in [_JSON_ARG.search(s)]
        if match
    ]
    assert reads, statements
    assert max(reads) <= 4, reads
    assert sum(reads) > 4, reads  # the first block of 16 rows was read in chunks
    assert refined
    assert _ids(hits) == _reference(rows, where, 5)


def test_chunks_of_one_block_read_one_commit_state(opened, monkeypatch):
    """AC14: 다섯 파일 모드에서 한 블록의 두 조각 사이에 다른 연결이 두 조각의 행을 하나씩 지우고
    commit해도 그 블록의 후보에는 두 행이 모두 있거나 모두 없다."""
    monkeypatch.setattr(f"{VEC_MODULE}._ANN_BLOCK_MAX", 4)
    _p, _s, vec = opened("five")
    _p, _s, other = opened("five")  # same file, another store object and connection
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")  # builds the cache
    cache = vec._ann_cache
    block = np.arange(8)
    first, second = str(cache.ids[block[0]]), str(cache.ids[block[4]])
    conn = vec._conn
    started = []

    def trace(statement):
        if statement.lstrip().startswith("--") or "_auxiliary" not in statement:
            return
        started.append(1)
        if len(started) == 2:
            other.delete([first, second])

    conn.set_trace_callback(trace)
    try:
        matched = vec._matching_rows(cache, block, lambda meta: True)
    finally:
        conn.set_trace_callback(None)
    assert len(started) == 2
    assert other.get_by_id(first) is None and other.get_by_id(second) is None  # the delete committed
    assert (block[0] in matched) == (block[4] in matched), (matched, first, second)
    assert not conn.in_transaction


class _FailingConn:
    """실제 연결을 감싸 한 자리에서 예외를 낸다. `begin`은 BEGIN이 트랜잭션을 연 뒤에 낸다."""

    def __init__(self, conn, where):
        self._real, self._where, self._reads = conn, where, 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, *params):
        cursor = self._real.execute(sql, *params)
        if self._where == "begin" and sql.strip().upper() == "BEGIN":
            raise sqlite3.OperationalError("interrupted")
        if "_auxiliary" in sql:
            self._reads += 1
            if self._where == "second_chunk" and self._reads == 2:
                raise sqlite3.OperationalError("interrupted")
        return cursor


@pytest.mark.parametrize("where", ["begin", "second_chunk"])
def test_block_transaction_closes_on_errors(opened, monkeypatch, where):
    """AC15: 블록이 연 읽기 트랜잭션은 시작 문장이나 조각 읽기의 예외 뒤에도 닫힌다.

    예외는 호출자에게 전해지고, 같은 연결의 다음 쓰기가 성공한다.
    """
    monkeypatch.setattr(f"{VEC_MODULE}._ANN_BLOCK_MAX", 4)
    _p, _s, vec = opened("five")
    _load(vec)
    assert vec.query("synthetic document 2 topic 2")  # builds the cache
    cache = vec._ann_cache
    real = vec._conn
    failing = _FailingConn(real, where)
    with monkeypatch.context() as patch:
        patch.setattr(SqliteVecStore, "_conn", property(lambda self: failing))
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            vec._matching_rows(cache, np.arange(8), lambda meta: True)
    assert vec._conn is real
    assert not real.in_transaction
    vec.delete(["n05"])
    assert vec.get_by_id("n05") is None
