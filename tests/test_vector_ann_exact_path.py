"""ANN 캐시를 쓰지 못한 질의의 답과 기록, 재채점의 메모리, 실패 뒤의 비우기 (#742, #740, #741).

- #742: 경합이나 실패로 정확 경로에 간 질의가 맞는 행을 놓치지 않고, 갈래마다 고정 코드를 한 줄 남긴다.
- #740: 재채점이 역양자화한 행을 조각 하나만큼만 들고, 고르는 행은 한 번에 계산할 때와 같다.
- #741: 실패의 기록에 예외 원문이 없고, ANN 상태는 epoch 락 안에서만 바뀐다.
"""

from __future__ import annotations

import logging
import threading
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from opencrab.stores import sqlite_vec_store
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests._version_env import PACK, batch, law_item
from tests._version_search_env import SearchEnv

DIM = 16
K_CAP = 8
MODES = ["five", "single"]
VEC_MODULE = "opencrab.stores.sqlite_vec_store"
PACKS = [f"private-pack-{i}" for i in range(4)]
QUESTION = "private question text"
MARKER = "private exception text"
FAR_IN_SCOPE = {"$and": [{"pack_id": {"$in": PACKS}}, {"space": "far"}]}


def _at(angle_deg, axis):
    """질의 벡터(첫 축)와 cosine 거리가 `1 - cos(angle)`인 단위 벡터."""
    vec = np.zeros(DIM, dtype=np.float32)
    vec[0] = np.cos(np.radians(angle_deg))
    vec[axis] = np.sin(np.radians(angle_deg))
    return vec.tolist()


# `near` 행 24개가 상한을 줄인 전역 KNN을 채운다. 요청하는 `far` 행은 모두 그보다 멀다.
NEAR = [(f"near{i:02d}", "near", _at(1 + 0.5 * i, 1 + i % (DIM - 1))) for i in range(3 * K_CAP)]
FAR = [(f"far{j}", "far", _at(40 + 6 * j, 1 + j)) for j in range(6)]
FAR_IDS = [rid for rid, _s, _v in FAR]


def _write(store, rows):
    store.upsert_precomputed(
        [f"doc {rid}" for rid, _s, _v in rows],
        [{"pack_id": PACKS[i % len(PACKS)], "space": space} for i, (_r, space, _v) in enumerate(rows)],
        [rid for rid, _s, _v in rows],
        [vec for _r, _s, vec in rows],
    )


@pytest.fixture
def opened(tmp_path, monkeypatch, caplog):
    """`make(mode, cls)`로 같은 파일의 저장소를 연다. 부를 때마다 새 연결이다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", K_CAP)
    monkeypatch.setattr(f"{VEC_MODULE}._PACK_KNN_MAX", 1)
    caplog.set_level(logging.INFO, logger=VEC_MODULE)
    stores = []

    def make(mode, cls=SqliteVecStore):
        path = str(tmp_path / "vec.db")
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = cls(
            path, embedding_function=lambda texts: [_at(0, 1) for _ in texts], dim=DIM, ann="binary",
            ann_coarse_k=K_CAP, shared=shared,
        )
        stores.append(store)
        return store

    yield make
    for store in reversed(stores):
        store.close()


def _far(store, n=6):
    return [hit["id"] for hit in store.query(QUESTION, n_results=n, where=FAR_IN_SCOPE)]


def _codes(caplog):
    """정확 경로로 간 까닭의 기록만 고른다."""
    return [r.getMessage().split("code=")[1] for r in caplog.records
            if "exact search serves the query: code=" in r.getMessage()]


def _assert_no_private_text(caplog):
    text = "\n".join(r.getMessage() for r in caplog.records)
    for private in (*PACKS, QUESTION, MARKER):
        assert private not in text


def _while_waiting(monkeypatch, store, action):
    """질의 하나가 빌드 락 앞에서 기다리는 동안 `action`을 끝낸 뒤 그 질의의 답을 돌려준다."""
    real = store._ann_cache_lock
    waiting, go = threading.Event(), threading.Event()
    box = {}

    class PauseWaiter:
        def __enter__(self):
            if threading.current_thread() is waiter:
                waiting.set()
                assert go.wait(30)
            real.acquire()

        def __exit__(self, *exc):
            real.release()

    def run():
        try:
            box["ids"] = _far(store, n=8)
        except BaseException as exc:  # noqa: BLE001 - checked below
            box["error"] = exc

    waiter = threading.Thread(target=run)
    monkeypatch.setattr(store, "_ann_cache_lock", PauseWaiter())
    waiter.start()
    try:
        assert waiting.wait(30)
        action()
    finally:
        go.set()
        waiter.join(60)
    assert "error" not in box, box
    return box["ids"]


# ---------------------------------------------------------------------------
# #742: 정확 경로로 간 질의의 답과 기록
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_write_during_the_wait_loses_no_match(opened, monkeypatch, caplog, mode):
    store = opened(mode)
    _write(store, NEAR + FAR)
    got = _while_waiting(monkeypatch, store, lambda: _write(store, [("late", "far", _at(80, 7))]))
    assert got == [*FAR_IDS, "late"]
    assert _codes(caplog) == ["ann_cache_contended reason=epoch"]
    _assert_no_private_text(caplog)


@pytest.mark.parametrize("mode", MODES)
def test_install_during_the_wait_loses_no_match(opened, monkeypatch, caplog, mode):
    """기다리는 동안 다른 질의가 캐시를 설치하고, 다른 연결이 그 캐시를 다시 낡게 만든다."""
    store, other = opened(mode), opened(mode)
    _write(store, NEAR + FAR)

    def action():
        assert _far(store) == FAR_IDS
        assert store._ann_installs == 1
        _write(other, [("late", "far", _at(80, 7))])

    assert _while_waiting(monkeypatch, store, action) == [*FAR_IDS, "late"]
    assert store._ann_installs == 1
    assert _codes(caplog) == ["ann_cache_contended reason=install"]
    _assert_no_private_text(caplog)


@pytest.mark.parametrize("mode", MODES)
def test_candidate_stage_failure_loses_no_match(opened, monkeypatch, caplog, mode):
    store = opened(mode)
    _write(store, NEAR + FAR)

    def fail(*args, **kwargs):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(store, "_matching_rows", fail)
    assert _far(store) == FAR_IDS
    assert _codes(caplog) == ["ann_scope_candidates_failed type=RuntimeError"]
    _assert_no_private_text(caplog)


@pytest.mark.parametrize("mode", MODES)
def test_null_distance_loses_no_match(opened, caplog, mode):
    """거리가 NULL인 영벡터가 정밀 재계산의 자리를 차지해 결과가 모자란 경우."""
    store = opened(mode)
    zeros = [(f"zero{i}", "far", [0.0] * DIM) for i in range(2)]
    with patch(f"{VEC_MODULE}.validate_vector_values"):  # 옛 파일의 영벡터를 재현한다.
        _write(store, NEAR + zeros + FAR)
    assert _far(store, n=8) == FAR_IDS
    assert _codes(caplog) == ["ann_result_short"]
    _assert_no_private_text(caplog)


@pytest.mark.parametrize("mode", MODES)
def test_short_result_above_the_exact_cap_is_served(opened, caplog, mode):
    """정확 경로는 상한보다 큰 요청을 보충하지 못하므로, 후보가 빠져도 ANN의 결과로 답한다."""
    store = opened(mode)
    zeros = [(f"zero{i}", "far", [0.0] * DIM) for i in range(2)]
    with patch(f"{VEC_MODULE}.validate_vector_values"):
        _write(store, NEAR + zeros + FAR)
    assert _far(store, n=K_CAP + 1) == FAR_IDS
    assert _codes(caplog) == []


@pytest.mark.parametrize("mode", MODES)
def test_query_on_the_cache_logs_no_exact_path(opened, caplog, mode):
    store = opened(mode)
    _write(store, NEAR + FAR)
    for n in (6, 8):  # 8: fewer matches than requested, and no candidate dropped out
        assert _far(store, n=n) == FAR_IDS
    assert _codes(caplog) == []


# ---------------------------------------------------------------------------
# #741: 실패 뒤의 비우기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_cache_failure_logs_a_code_and_the_next_query_builds_once(opened, monkeypatch, caplog, mode):
    store = opened(mode)
    _write(store, NEAR + FAR)
    build = store._build_ann_cache
    calls = []

    def fail_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(MARKER)
        return build()

    monkeypatch.setattr(store, "_build_ann_cache", fail_once)
    epoch = store._ann_epoch
    assert _far(store) == FAR_IDS
    assert _codes(caplog) == ["ann_cache_failed type=RuntimeError"]
    _assert_no_private_text(caplog)
    assert store._ann_cache is None and store._ann_base is None
    assert store._ann_epoch == epoch  # no row changed
    for _ in range(2):
        assert _far(store) == FAR_IDS
    assert len(calls) == 2
    assert len(_codes(caplog)) == 1


@pytest.mark.parametrize("mode", MODES)
def test_failure_keeps_a_cache_that_another_query_installed(opened, monkeypatch, caplog, mode):
    store = opened(mode)
    _write(store, NEAR + FAR)
    obtain = store._obtain_ann_cache

    def install_then_fail(epoch, installs, full):
        monkeypatch.setattr(store, "_obtain_ann_cache", obtain)
        other = threading.Thread(target=_far, args=(store,))
        other.start()
        other.join(60)
        raise RuntimeError(MARKER)

    monkeypatch.setattr(store, "_obtain_ann_cache", install_then_fail)
    assert _far(store) == FAR_IDS
    assert _codes(caplog) == ["ann_cache_failed type=RuntimeError"]
    installed = store._ann_cache
    assert installed is not None and store._ann_base is installed
    assert _far(store) == FAR_IDS
    assert store._ann_cache is installed and store._ann_installs == 1


class _GuardedStore(SqliteVecStore):
    """생성자가 끝난 뒤 epoch 락 없이 ANN 상태를 바꾸면 실패한다."""

    changes = None

    def __setattr__(self, name, value):
        if self.changes is not None and name in {"_ann_cache", "_ann_base", "_ann_epoch", "_ann_installs"}:
            assert self._ann_epoch_lock.locked(), name
            self.changes.append(name)
        super().__setattr__(name, value)


@pytest.mark.parametrize("mode", MODES)
def test_ann_state_changes_only_under_the_epoch_lock(opened, monkeypatch, caplog, mode):
    store = opened(mode, _GuardedStore)
    store.changes = []
    _write(store, NEAR + FAR)
    assert _far(store) == FAR_IDS
    fresh = store._ann_cache_fresh

    def fail(cache):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(store, "_ann_cache_fresh", fail)
    store.changes.clear()
    assert _far(store) == FAR_IDS
    assert _codes(caplog) == ["ann_cache_failed type=RuntimeError"]
    assert store.changes == ["_ann_cache", "_ann_base"]
    monkeypatch.setattr(store, "_ann_cache_fresh", fresh)
    assert _far(store) == FAR_IDS
    store.delete(["far0"])
    assert _far(store, n=5) == FAR_IDS[1:]
    assert len(_codes(caplog)) == 1


# ---------------------------------------------------------------------------
# #740: 재채점
# ---------------------------------------------------------------------------


def _quantized(rows, dim):
    """양자화한 난수 행. 캐시 행과 버퍼 칸의 순서가 다르고 영벡터가 하나 있다."""
    rng = np.random.default_rng(rows)
    q8 = rng.integers(-127, 128, (rows, dim), dtype=np.int8)
    q8[rows // 2] = 0
    return SimpleNamespace(
        ids=[f"n{i}" for i in range(rows)], q8=q8, slots=rng.permutation(rows),
        scale=rng.uniform(0.001, 0.01, rows).astype(np.float32),
    )


def _rerank_at_once(cache, cand, qvec, n):
    """기준: 후보 전체를 한 번에 채점해 고른 상위 R개의 id."""
    slots = cache.slots[cand]
    sub = cache.q8[slots].astype(np.float64) * cache.scale[slots, None]
    norm = np.linalg.norm(sub, axis=1) * np.linalg.norm(qvec)
    sims = (sub @ np.asarray(qvec)) / np.where(norm == 0, 1.0, norm)
    top = np.argsort(-sims, kind="stable")[:min(len(cand), max(3 * n, n + 20))]
    return {cache.ids[i] for i in cand[top]}


@pytest.mark.parametrize("extra", [-1000, -1, 0, 1, 2500])
def test_rerank_in_steps_picks_the_same_rows(extra):
    count = sqlite_vec_store._ANN_RERANK_ROWS + extra
    cache = _quantized(4000, 32)
    rng = np.random.default_rng(1)
    cand = rng.permutation(4000)[:count]
    qvec = rng.standard_normal(32).tolist()
    got = SqliteVecStore._ann_rerank_candidates(None, cache, cand, qvec, 10)
    assert len(got) == len(set(got)) == min(count, 30)
    assert set(got) == _rerank_at_once(cache, cand, qvec, 10)


def test_rerank_ranks_a_zero_row_above_opposite_rows():
    """영벡터의 점수는 0이다. 나머지가 모두 질의의 반대쪽이면 영벡터가 가장 먼저 뽑힌다."""
    cache = _quantized(200, 32)
    cache.q8 = -np.abs(cache.q8.astype(np.int16)).astype(np.int8)
    zero = int(np.flatnonzero(cache.slots == 100)[0])  # `_quantized` puts the zero vector in slot 100
    cand, qvec = np.arange(200), [1.0] * 32
    with np.errstate(all="raise"):
        got = SqliteVecStore._ann_rerank_candidates(None, cache, cand, qvec, 10)
    assert f"n{zero}" in got
    assert set(got) == _rerank_at_once(cache, cand, qvec, 10)


def test_rerank_holds_the_float_rows_of_one_step_only():
    dim = 256
    step = sqlite_vec_store._ANN_RERANK_ROWS
    cache = _quantized(16 * step, dim)
    qvec = np.random.default_rng(2).standard_normal(dim).tolist()
    peaks = []
    for steps in (4, 16):
        cand = np.arange(steps * step)
        tracemalloc.start()
        try:
            SqliteVecStore._ann_rerank_candidates(None, cache, cand, qvec, 10)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    one_step = step * dim * 4  # float32 rows of one step
    assert max(peaks) < 5 * one_step
    assert peaks[1] - peaks[0] < one_step


def test_rerank_drops_the_float_rows_before_the_next_step():
    """조각마다 처음 읽는 `slots`의 자리에서, 앞 조각의 역양자화한 행이 남아 있지 않다."""
    dim = 256
    step = sqlite_vec_store._ANN_RERANK_ROWS
    cache = _quantized(4 * step, dim)
    slots, held = cache.slots, []

    class Slots:
        def __getitem__(self, rows):
            held.append(tracemalloc.get_traced_memory()[0])
            return slots[rows]

    cache.slots = Slots()
    tracemalloc.start()
    try:
        SqliteVecStore._ann_rerank_candidates(None, cache, np.arange(4 * step), [1.0] * dim, 10)
    finally:
        tracemalloc.stop()
    assert len(held) == 4
    assert max(held) - held[0] < step * dim * 4 / 2


# ---------------------------------------------------------------------------
# 짧은 결과, 겹친 실패, 판본이 없는 범위의 개정본 행
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [K_CAP, 1000])
@pytest.mark.parametrize("n", [3, 6])
def test_rows_deleted_before_the_refine_lose_no_match(opened, monkeypatch, caplog, n, budget):
    """다섯 파일 모드는 질의 전체의 스냅숏이 없다. 후보를 고른 뒤 다른 연결이 앞쪽 후보를 모두 지운다.

    남은 맞는 행은 작은 예산에서는 후보 밖에, 큰 예산에서는 후보 안이지만 재계산하는 묶음 밖에 있다.
    """
    store, other = opened("five"), opened("five")
    store._ann_coarse_k = budget
    _write(store, NEAR + FAR)
    refine = store._ann_refine_exact

    def delete_first(qvec, ids):
        other.delete([rid for rid, _s, _v in NEAR])
        return refine(qvec, ids)

    monkeypatch.setattr(store, "_ann_refine_exact", delete_first)
    where = {"pack_id": {"$in": PACKS}}
    assert [h["id"] for h in store.query(QUESTION, n_results=n, where=where)] == FAR_IDS[:n]
    assert _codes(caplog) == ["ann_result_short"]


def test_rows_rewritten_out_of_the_filter_lose_no_match(opened, monkeypatch, caplog):
    """다섯 파일 모드에서 다른 연결이 앞쪽 후보의 공간을 바꿔 다시 쓰면 후필터가 그 행을 뺀다."""
    store, other = opened("five"), opened("five")
    _write(store, [(rid, "far", vec) for rid, _s, vec in NEAR] + FAR)
    refine = store._ann_refine_exact

    def rewrite_first(qvec, ids):
        _write(other, NEAR)
        return refine(qvec, ids)

    monkeypatch.setattr(store, "_ann_refine_exact", rewrite_first)
    assert _far(store, n=3) == FAR_IDS[:3]
    assert _codes(caplog) == ["ann_result_short"]


@pytest.mark.parametrize("n", [6, 8])
def test_short_result_with_no_other_match_is_the_answer(opened, monkeypatch, caplog, n):
    """맞는 행이 모두 정밀 재계산에 들었으면 하나가 지워진 짧은 결과가 정답이다.

    이때 정확 경로로 가면, 다른 연결이 커밋을 이어 가는 동안 잘린 KNN의 빈 답을 낼 수 있다(#739의 예외).
    """
    store, other = opened("five"), opened("five")
    _write(store, NEAR + FAR)
    refine, matching = store._ann_refine_exact, store._knn_matching
    commits = []

    def delete_one(qvec, ids):
        other.delete(["far0"])
        return refine(qvec, ids)

    def commit_after(*args, **kwargs):
        found = matching(*args, **kwargs)
        commits.append(1)
        _write(other, [(f"unrelated{len(commits)}", "near", _at(30, 3))])
        return found

    monkeypatch.setattr(store, "_ann_refine_exact", delete_one)
    monkeypatch.setattr(store, "_knn_matching", commit_after)
    assert _far(store, n=n) == FAR_IDS[1:]
    assert _codes(caplog) == []


@pytest.mark.parametrize("mode", MODES)
def test_failed_exact_fallback_after_a_failed_candidate_stage_is_logged(opened, monkeypatch, caplog, mode):
    """두 단계가 함께 실패하면 잘린 KNN의 결과로 답한다(#739의 규칙). 두 기록이 모두 남는다."""
    store = opened(mode)
    _write(store, NEAR + FAR)

    def fail(*args, **kwargs):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(store, "_matching_rows", fail)
    monkeypatch.setattr(store, "_knn_matching", fail)
    assert _far(store) == []
    assert _codes(caplog) == ["ann_scope_candidates_failed type=RuntimeError"]
    assert "code=exact_filter_fallback_failed type=RuntimeError" in caplog.text
    _assert_no_private_text(caplog)


def test_revision_rows_do_not_fill_the_budget_of_a_scope_without_versions(tmp_path, monkeypatch):
    """판본을 기록하기 전의 시점을 묻는 범위에는 판본이 없지만, 저장소에는 개정본 원문의 벡터가 있다.

    개정본 행이 후보 예산을 채워도 일반 원문을 찾는다(#1016).
    """
    env = SearchEnv(tmp_path / "ann", monkeypatch, ann=True)
    monkeypatch.setattr(f"{VEC_MODULE}._VEC0_K_MAX", 4)
    try:
        env.vec._ann_coarse_k = 4
        env.seed_node("plain:0", props={"summary": "alpha plain words"})
        for i in range(3):
            env.seed_source(f"doc:{i}", f"zz-far alpha plain words {i}", node_id="plain:0")
        env.record(batch(*(
            law_item(f"law:L:{i}", "v1", body=f"zz-near alpha revision words {i}", valid_from="2020-01-01")
            for i in range(8)
        )))
        scope = env.scope(known_at="2000-01-01T00:00:00Z")
        assert not scope.present
        packs = [PACK, *(f"zz{i:02d}" for i in range(40))]
        ann = env.vec._knn_bit_rerank
        served = []

        def spy(*args, **kwargs):
            served.append(ann(*args, **kwargs))
            return served[-1]

        monkeypatch.setattr(env.vec, "_knn_bit_rerank", spy)
        hits = env.hybrid._vector_search("zz-near alpha", None, 3, pack_ids=packs, warnings=[], version=scope)
        assert {hit.source_id for hit in hits} == {f"doc:{i}" for i in range(3)}
        assert served[0] is not None  # the ANN path answered
    finally:
        env.close()
