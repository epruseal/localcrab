"""ANN 캐시의 증분 갱신 (#820).

벡터 쓰기 뒤 질의는 캐시 전체를 다시 짓지 않고 바뀐 행만 반영한다. 갱신한 캐시는 같은 상태의
전체 빌드(`_build_ann_cache`)와 필드 단위로 같아야 한다. 증분 전제가 깨지면 전체 빌드로 간다.
갱신은 질의가 읽는 중일 수 있는 기존 캐시의 배열을 바꾸지 않는다.

두 모드를 도는 시험은 다섯 파일 모드(`five`)와 단일 파일 모드(`single`)로 매개변수화한다.
"""

from __future__ import annotations

import logging
import sqlite3

import numpy as np
import pytest
from _vec_helpers import MockEF

from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import _PACK_KNN_MAX, SqliteVecStore

MODES = ["five", "single"]
VEC_MODULE = "opencrab.stores.sqlite_vec_store"
FIELDS = ("ids", "rowids", "bits", "q8", "scale", "packs", "pack_names", "meta_column", "stamp")
SLOT_FIELDS = ("bits", "q8", "scale")


def _field(cache, name):
    """캐시 행 순서의 필드 값. 행 배열은 버퍼의 칸에 있으므로 `slots`로 뽑는다(#956)."""
    value = getattr(cache, name)
    return value[cache.slots] if name in SLOT_FIELDS and value is not None else value


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """`make(mode, dim=..., name=...)`로 저장소를 열고 시험 끝에 모두 닫는다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    stores = []

    def make(mode, *, dim=64, name="vec.db"):
        path = str(tmp_path / name)
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = SqliteVecStore(path, embedding_function=MockEF(dim), dim=dim, ann="binary", shared=shared)
        stores.append(store)
        return path, store

    yield make
    for store in reversed(stores):
        store.close()


def _upsert(store, ids, packs):
    store.upsert_texts(
        texts=[f"document {i}" for i in ids],
        metadatas=[{"pack_id": pack, "space": "s1"} for pack in packs],
        ids=list(ids),
    )


def _seed(store, n=60, packs=("A", "B", "C")):
    ids = [f"n{i:03d}" for i in range(n)]
    _upsert(store, ids, [packs[i % len(packs)] for i in range(n)])
    return ids


class _Paths:
    """질의 경로가 고른 빌드 방식을 센다. 증분 결과 None은 전체 빌드로 넘어간 경우다."""

    def __init__(self, monkeypatch, store):
        self.full = 0
        self.updated = 0
        self.skipped = 0
        build, update = store._build_ann_cache, store._update_ann_cache

        def counting_build():
            self.full += 1
            return build()

        def counting_update(base):
            result = update(base)
            if result is None:
                self.skipped += 1
            else:
                self.updated += 1
            return result

        monkeypatch.setattr(store, "_build_ann_cache", counting_build)
        monkeypatch.setattr(store, "_update_ann_cache", counting_update)

    def reset(self):
        self.full = self.updated = self.skipped = 0


def _snapshot(cache):
    """캐시 배열의 내용 사본. 갱신 뒤에도 기존 캐시가 그대로인지 비교한다."""
    return {
        name: (_field(cache, name).copy() if isinstance(_field(cache, name), np.ndarray)
               else list(_field(cache, name)) if isinstance(_field(cache, name), list)
               else _field(cache, name))
        for name in FIELDS
    }


def _assert_same(cache, full):
    """두 캐시가 필드 단위로 같다: 값, dtype, shape, 파이썬 형식까지."""
    for name in FIELDS:
        got, want = _field(cache, name), _field(full, name)
        if isinstance(want, np.ndarray):
            assert isinstance(got, np.ndarray), name
            assert got.dtype == want.dtype, name
            assert got.shape == want.shape, name
            assert np.array_equal(got, want), name
        else:
            assert type(got) is type(want), name
            assert got == want, name
    assert [type(i) for i in cache.ids] == [type(i) for i in full.ids]
    assert [type(v) for v in cache.stamp] == [type(v) for v in full.stamp]


def _assert_unchanged(cache, before):
    for name in FIELDS:
        value = _field(cache, name)
        if isinstance(value, np.ndarray):
            assert np.array_equal(value, before[name]), name
        else:
            assert value == before[name], name


def _refresh(store):
    """실제 질의 경로로 캐시를 새로 고친 뒤 설치된 캐시를 돌려준다."""
    store.query("document 1", n_results=5)
    assert store._ann_cache is not None
    return store._ann_cache


def _check_against_full(store):
    cache = _refresh(store)
    _assert_same(cache, store._build_ann_cache())
    return cache


# ---------------------------------------------------------------------------
# 쓰기 종류별 증분과 전체 빌드의 동일성
# ---------------------------------------------------------------------------


def _write_insert(store, path):
    _upsert(store, ["x-new"], ["B"])


def _write_upsert_existing(store, path):
    store.upsert_texts(["changed text"], [{"pack_id": "A", "space": "s1"}], ["n003"])


def _write_delete_one(store, path):
    store.delete(["n010"])


def _write_batch(store, path):
    _upsert(store, [f"b{i:02d}" for i in range(32)], [("A", "B", "Z")[i % 3] for i in range(32)])


def _write_new_pack(store, path):
    _upsert(store, ["first-of-new"], ["NEW"])


def _write_delete_max_then_insert(store, path):
    store.delete(["n059"])
    _upsert(store, ["after-max"], ["C"])


def _write_delete_first_pack(store, path):
    # 팩 A는 rowid 순으로 처음 나온다. 그 팩이 사라지면 남은 팩의 코드가 다시 매겨진다.
    store.delete([f"n{i:03d}" for i in range(0, 60, 3)])


def _write_other_connection(store, path):
    other = sqlite3.connect(path)
    try:
        other.enable_load_extension(True)
        import sqlite_vec

        sqlite_vec.load(other)
        table = store._table
        other.execute(f"DELETE FROM {table} WHERE node_id = ?", ("n020",))
        other.commit()
    finally:
        other.close()
    writer = SqliteVecStore(path, embedding_function=MockEF(store._dim), dim=store._dim, ann="binary")
    try:
        _upsert(writer, ["from-other"], ["C"])
    finally:
        writer.close()


WRITES = {
    "insert": _write_insert,
    "upsert_existing": _write_upsert_existing,
    "delete_one": _write_delete_one,
    "batch": _write_batch,
    "new_pack": _write_new_pack,
    "delete_max_then_insert": _write_delete_max_then_insert,
    "delete_first_pack": _write_delete_first_pack,
    "other_connection": _write_other_connection,
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("dim", [64, 32])
@pytest.mark.parametrize("kind", sorted(WRITES))
def test_incremental_update_equals_full_build(opened, monkeypatch, mode, dim, kind):
    path, vec = opened(mode, dim=dim)
    _seed(vec)
    base = _refresh(vec)
    before = _snapshot(base)
    paths = _Paths(monkeypatch, vec)

    WRITES[kind](vec, path)
    cache = _check_against_full(vec)

    assert (paths.updated, paths.skipped) == (1, 0)
    assert paths.full == 1  # the comparison build of `_check_against_full` only
    assert cache is not base
    _assert_unchanged(base, before)


@pytest.mark.parametrize("mode", MODES)
def test_sequence_of_writes_stays_equal_to_full_build(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    for kind in sorted(WRITES):
        WRITES[kind](vec, path)
        _check_against_full(vec)
    assert paths.skipped == 0 and paths.updated == len(WRITES)


@pytest.mark.parametrize("mode", MODES)
def test_bits_view_matches_the_full_build_for_both_row_widths(opened, mode):
    for dim, dtype in ((64, np.uint64), (32, np.uint8)):
        path, vec = opened(mode, dim=dim, name=f"w{dim}.db")
        _seed(vec)
        _refresh(vec)
        _upsert(vec, ["x"], ["A"])
        cache = _check_against_full(vec)
        assert cache.bits.dtype == dtype


# ---------------------------------------------------------------------------
# 쓰기가 없거나 되돌려진 경우, 빈 표
# ---------------------------------------------------------------------------


def test_rollback_keeps_the_cache_without_any_rebuild(opened, monkeypatch):
    path, vec = opened("single")
    _seed(vec)
    base = _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    with pytest.raises(RuntimeError, match="abort"):
        with vec._shared.unit_of_work():
            vec.delete(["n005"])
            raise RuntimeError("abort")
    assert _refresh(vec) is base
    assert (paths.full, paths.updated, paths.skipped) == (0, 0, 0)


@pytest.mark.parametrize("mode", MODES)
def test_drop_without_a_row_change_reinstalls_the_base(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    vec._drop_ann_cache()  # e.g. a write path that committed no vector row change
    assert _refresh(vec) is base
    assert (paths.full, paths.updated, paths.skipped) == (0, 1, 0)


@pytest.mark.parametrize("mode", MODES)
def test_unit_of_work_write_updates_after_commit(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    if mode == "single":
        with vec._shared.unit_of_work():
            vec.delete(["n005"])
            _upsert(vec, ["in-uow"], ["B"])
    else:
        vec.delete(["n005"])
        _upsert(vec, ["in-uow"], ["B"])
    _check_against_full(vec)
    assert (paths.updated, paths.skipped) == (1, 0)


@pytest.mark.parametrize("mode", MODES)
def test_delete_everything_then_insert_uses_full_builds(opened, monkeypatch, mode):
    path, vec = opened(mode)
    ids = _seed(vec)
    _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    vec.delete(ids)
    assert vec.query("document 1", n_results=5) == []
    assert vec._ann_cache is not None and vec._ann_cache.ids == []
    _assert_same(vec._ann_cache, vec._build_ann_cache())
    _upsert(vec, ["again"], ["A"])
    _check_against_full(vec)
    assert paths.updated == 0 and paths.skipped == 2


# ---------------------------------------------------------------------------
# 여유 용량 버퍼: 읽는 배열을 바꾸지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_insert_only_update_appends_into_the_spare_capacity(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    _upsert(vec, ["x1"], ["A"])
    cache = _check_against_full(vec)
    assert cache.buffer is base.buffer
    assert cache.buffer.used == len(cache.ids)


@pytest.mark.parametrize("mode", MODES)
def test_growth_past_the_capacity_moves_to_a_new_buffer(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    before = _snapshot(base)
    spare = base.buffer.capacity - len(base.ids)
    _upsert(vec, [f"g{i:04d}" for i in range(spare + 1)], ["G"] * (spare + 1))
    cache = _check_against_full(vec)
    assert cache.buffer is not base.buffer
    _assert_unchanged(base, before)


@pytest.mark.parametrize("mode", MODES)
def test_refused_update_does_not_let_a_later_update_overwrite_its_rows(opened, monkeypatch, mode):
    """설치되지 않은 갱신이 쓴 칸을, 같은 기준의 다음 갱신이 덮어쓰지 않는다."""
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    _upsert(vec, ["first"], ["A"])
    unused = vec._update_ann_cache(base)  # a query whose install was refused keeps reading this
    assert unused is not None and unused.buffer is base.buffer
    kept = _snapshot(unused)
    _upsert(vec, ["second"], ["B"])
    later = vec._update_ann_cache(base)
    assert later is not None and later.buffer is base.buffer
    assert set(later.slots.tolist()) & set(unused.slots.tolist()) == set(base.slots.tolist())
    _assert_unchanged(unused, kept)
    _assert_same(later, vec._build_ann_cache())


@pytest.mark.parametrize("mode", MODES)
def test_delete_update_leaves_the_old_cache_intact(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    before = _snapshot(base)
    vec.delete(["n001", "n030"])
    cache = _check_against_full(vec)
    # 칸 번호만 뺀다. 행 배열을 옮기지 않는다(#956).
    assert cache.buffer is base.buffer and cache.buffer.used == len(base.ids)
    _assert_unchanged(base, before)


@pytest.mark.parametrize("mode", MODES)
def test_dead_slots_are_compacted(opened, monkeypatch, mode):
    """버린 칸이 산 칸보다 많아지면 산 행만 새 버퍼로 옮긴다."""
    monkeypatch.setattr(VEC_MODULE + "._ANN_SPARE_FLOOR", 8)
    path, vec = opened(mode)
    ids = _seed(vec)
    base = _refresh(vec)
    before = _snapshot(base)
    vec.delete(ids[:-20])
    cache = _check_against_full(vec)
    assert cache.buffer is not base.buffer and cache.buffer.used == 20
    _assert_unchanged(base, before)


# ---------------------------------------------------------------------------
# 증분 전제가 깨지면 전체 빌드
# ---------------------------------------------------------------------------


def _expect_fallback(vec, monkeypatch, caplog, reason):
    paths = _Paths(monkeypatch, vec)
    with caplog.at_level(logging.INFO, logger=VEC_MODULE):
        cache = _check_against_full(vec)
    assert (paths.updated, paths.skipped, paths.full) == (0, 1, 2)
    assert f"code=ann_update_fallback reason={reason}" in caplog.text
    return cache


@pytest.mark.parametrize("mode", MODES)
def test_layout_change_falls_back_to_full_build(opened, monkeypatch, caplog, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    monkeypatch.setattr(vec, "_ann_layout", lambda conn: None)
    cache = _expect_fallback(vec, monkeypatch, caplog, "layout_changed")
    assert cache.packs is None


@pytest.mark.parametrize("mode", MODES)
def test_rowids_without_autoincrement_fall_back(opened, monkeypatch, caplog, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    monkeypatch.setattr(vec, "_rowids_autoincrement", lambda conn: False)
    _expect_fallback(vec, monkeypatch, caplog, "not_autoincrement")


@pytest.mark.parametrize("mode", MODES)
def test_rowid_missing_from_the_base_falls_back(opened, monkeypatch, caplog, mode):
    """기준 캐시에 없는 rowid가 남아 있으면(전제 위반) 증분하지 않는다."""
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    keep = np.arange(1, len(base.ids))
    base.ids = [base.ids[i] for i in keep]
    base.rowids = base.rowids[keep]
    base.packs = base.packs[keep]
    base.slots = base.slots[keep]
    base.stamp = (base.stamp[0], base.stamp[1] - 1)
    # 58 rows remain against a base of 59, so the update lists the current rowids.
    vec.delete(["n030", "n031"])
    _expect_fallback(vec, monkeypatch, caplog, "unknown_rowid")


@pytest.mark.parametrize("mode", MODES)
def test_unexpected_vector_column_falls_back(opened, monkeypatch, caplog, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    monkeypatch.setattr(vec, "_ann_vector_layout_ok", lambda conn: False)
    _expect_fallback(vec, monkeypatch, caplog, "vector_layout")


def test_vector_layout_check_reads_the_first_vector_column(opened, monkeypatch):
    path, vec = opened("five", dim=64)
    assert vec._ann_vector_layout_ok(vec._conn)
    monkeypatch.setattr(vec, "_dim", 32)
    assert not vec._ann_vector_layout_ok(vec._conn)  # the table declares float[64]
    monkeypatch.setattr(vec, "_dim", 64)
    vec._conn.execute(
        "CREATE VIRTUAL TABLE bit_first USING vec0(node_id TEXT PRIMARY KEY, "
        "embedding_bit bit[64], embedding float[64] distance_metric=cosine, "
        "pack_id text partition key, +document TEXT, +metadata TEXT)"
    )
    vec._conn.commit()
    monkeypatch.setattr(vec, "_table", "bit_first")
    assert not vec._ann_vector_layout_ok(vec._conn)


@pytest.mark.parametrize("element", ["i8", "int8", "bit"])
def test_vector_layout_check_sees_element_type_aliases(opened, monkeypatch, element):
    """vec0의 자료형 별칭(`i8` 등)으로 선언한 열이 먼저 오면 첫 벡터 열이 embedding이 아니다."""
    path, vec = opened("five", dim=64)
    vec._conn.execute(
        f"CREATE VIRTUAL TABLE alias_first USING vec0(node_id TEXT PRIMARY KEY, aux {element}[64], "
        "embedding float[64] distance_metric=cosine, pack_id text partition key, "
        "+document TEXT, +metadata TEXT)"
    )
    vec._conn.execute(
        "CREATE VIRTUAL TABLE f32_named USING vec0(node_id TEXT PRIMARY KEY, "
        "embedding f32[64] distance_metric=cosine, pack_id text partition key, "
        "+document TEXT, +metadata TEXT)"
    )
    vec._conn.commit()
    monkeypatch.setattr(vec, "_table", "alias_first")
    assert not vec._ann_vector_layout_ok(vec._conn)
    monkeypatch.setattr(vec, "_table", "f32_named")
    assert vec._ann_vector_layout_ok(vec._conn)


def test_rowids_autoincrement_check_reads_the_table_definition(opened, monkeypatch):
    path, vec = opened("five")
    assert vec._rowids_autoincrement(vec._conn)
    vec._conn.execute(
        'CREATE TABLE "plain_rowids"(rowid INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, '
        "chunk_id INTEGER, chunk_offset INTEGER)"
    )
    vec._conn.commit()
    monkeypatch.setattr(vec, "_table", "plain")
    assert not vec._rowids_autoincrement(vec._conn)


@pytest.mark.parametrize("mode", MODES)
def test_sqlite_error_on_a_chunk_read_falls_back_to_a_full_build(opened, monkeypatch, caplog, mode):
    """청크 읽기의 실제 SQLite 오류도 고정 사유 코드를 남기고 같은 읽기 상태의 전체 빌드로 간다."""
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    conn = vec._conn
    chunks = f"{vec._table}_vector_chunks00"
    denied = []

    def authorizer(action, arg1, arg2, dbname, source):
        if action == sqlite3.SQLITE_READ and arg1 == chunks and not denied:
            denied.append(arg2)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    try:
        cache = _expect_fallback(vec, monkeypatch, caplog, "vector_chunk")
    finally:
        conn.set_authorizer(None)
    assert denied and "x" in cache.ids


def test_chunk_offset_outside_the_chunk_raises(opened):
    from opencrab.stores._ann_rows import AnnBuffer

    path, vec = opened("five")
    _seed(vec)
    rowid, node, chunk, _offset = vec._conn.execute(
        f"SELECT rowid, id, chunk_id, chunk_offset FROM {vec._table}_rowids LIMIT 1"
    ).fetchone()
    with pytest.raises(RuntimeError, match="offset"):
        vec._read_ann_rows(vec._conn, [(rowid, node, chunk, 10**6)], AnnBuffer.in_memory(1, vec._dim))


@pytest.mark.parametrize("mode", MODES)
def test_fallback_reason_codes_of_ordinary_states(opened, monkeypatch, caplog, mode):
    """최대 rowid 삭제, 빈 표, 빈 기준은 고정 사유 코드를 남기고 전체 빌드로 간다."""
    path, vec = opened(mode)
    ids = _seed(vec)
    _refresh(vec)
    vec.delete([ids[-1]])
    _expect_fallback(vec, monkeypatch, caplog, "stamp_regressed")
    monkeypatch.undo()
    caplog.clear()
    vec.delete(ids[:-1])
    with caplog.at_level(logging.INFO, logger=VEC_MODULE):
        assert vec.query("document 1", n_results=5) == []
    assert "code=ann_update_fallback reason=empty_table" in caplog.text
    caplog.clear()
    _upsert(vec, ["again"], ["A"])
    _expect_fallback(vec, monkeypatch, caplog, "empty_base")


@pytest.mark.parametrize("mode", MODES)
def test_update_without_partition_layout_equals_full_build(opened, monkeypatch, mode):
    """`_ann_layout`이 열을 찾지 못한 표(팩 값 없는 캐시)도 같은 규칙으로 증분한다."""
    path, vec = opened(mode)
    _seed(vec)
    monkeypatch.setattr(vec, "_ann_layout", lambda conn: None)
    base = _refresh(vec)
    assert base.packs is None and base.meta_column is None
    paths = _Paths(monkeypatch, vec)
    vec.delete(["n010"])
    _upsert(vec, ["x"], ["A"])
    cache = _check_against_full(vec)
    assert cache.packs is None and cache.pack_names is None
    assert (paths.updated, paths.skipped) == (1, 0)


@pytest.mark.parametrize("mode", MODES)
def test_failure_keeps_a_base_installed_by_another_query(opened, monkeypatch, mode):
    """실패한 질의는 자기가 시작한 뒤 다른 질의가 설치한 기준을 지우지 않는다."""
    path, vec = opened(mode)
    _seed(vec)
    newer = _refresh(vec)

    def install_then_fail(epoch, installs, full):
        with vec._ann_epoch_lock:
            vec._ann_installs += 1  # another query installed `newer` meanwhile
        raise sqlite3.OperationalError("injected")

    def fail(epoch, installs, full):
        raise sqlite3.OperationalError("injected")

    monkeypatch.setattr(vec, "_obtain_ann_cache", install_then_fail)
    assert vec.query("document 1", n_results=5)  # the exact path serves the query
    assert vec._ann_base is newer
    monkeypatch.setattr(vec, "_obtain_ann_cache", fail)
    assert vec.query("document 1", n_results=5)
    assert vec._ann_base is None  # no install since this query started


def test_five_file_update_and_build_read_in_one_transaction(opened, monkeypatch):
    path, vec = opened("five")
    _seed(vec)
    seen = []
    build, update = vec._build_ann_cache, vec._update_ann_cache

    def checking_build():
        seen.append(("build", vec._conn.in_transaction))
        return build()

    def checking_update(base):
        seen.append(("update", vec._conn.in_transaction))
        return update(base)

    monkeypatch.setattr(vec, "_build_ann_cache", checking_build)
    monkeypatch.setattr(vec, "_update_ann_cache", checking_update)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    _refresh(vec)
    vec.delete(["x"])  # the largest rowid: the update gives way to a full build
    _refresh(vec)
    assert seen == [("build", True), ("update", True), ("update", True), ("build", True)]
    assert not vec._conn.in_transaction


@pytest.mark.parametrize("mode", MODES)
def test_unreadable_vector_chunk_falls_back(opened, monkeypatch, caplog, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])
    original = vec._read_ann_rows
    calls = []

    def failing_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("ANN cache: missing vector chunk 1")
        return original(*args, **kwargs)

    monkeypatch.setattr(vec, "_read_ann_rows", failing_once)
    _expect_fallback(vec, monkeypatch, caplog, "vector_chunk")


@pytest.mark.parametrize("mode", MODES)
def test_non_text_partition_value_falls_back(opened, monkeypatch, caplog, mode):
    path, vec = opened(mode)
    _seed(vec)
    base = _refresh(vec)
    base.pack_names = [1 if name == "A" else name for name in base.pack_names]
    _upsert(vec, ["x"], ["B"])
    _expect_fallback(vec, monkeypatch, caplog, "pack_value_type")


@pytest.mark.parametrize("mode", MODES)
def test_cache_failure_clears_the_incremental_base(opened, monkeypatch, mode):
    path, vec = opened(mode)
    _seed(vec)
    _refresh(vec)
    _upsert(vec, ["x"], ["A"])

    def broken(base):
        raise sqlite3.OperationalError("injected")

    monkeypatch.setattr(vec, "_update_ann_cache", broken)
    assert vec.query("document 1", n_results=5)  # the exact path serves the query
    assert vec._ann_cache is None and vec._ann_base is None
    monkeypatch.undo()
    paths = _Paths(monkeypatch, vec)
    _check_against_full(vec)
    assert (paths.updated, paths.skipped) == (0, 0)


# ---------------------------------------------------------------------------
# 질의 결과 불변
# ---------------------------------------------------------------------------


def _results(store, where=None):
    return [
        (hit["id"], hit["distance"])
        for text in ("document 3", "document 17", "changed text", "unrelated words")
        for hit in store.query(text, n_results=8, where=where)
    ]


@pytest.mark.parametrize("mode", MODES)
def test_query_results_match_a_fresh_full_build(opened, monkeypatch, mode):
    packs = [f"p{i:02d}" for i in range(_PACK_KNN_MAX + 8)]
    path, vec = opened(mode)
    _seed(vec, n=200, packs=packs)
    _refresh(vec)
    paths = _Paths(monkeypatch, vec)
    for kind in sorted(WRITES):
        WRITES[kind](vec, path)
        scope = {"pack_id": {"$in": packs + ["A", "B", "C", "NEW", "Z", "G"]}}
        got = (_results(vec), _results(vec, scope))
        assert paths.skipped == 0
        fresh = SqliteVecStore(
            path, embedding_function=MockEF(vec._dim), dim=vec._dim, ann="binary",
            shared=SharedSqliteFile(path) if mode == "single" else None,
        )
        try:
            want = (_results(fresh), _results(fresh, scope))
            assert fresh._ann_base is not None
        finally:
            fresh.close()
        assert got == want, kind
    assert paths.updated == len(WRITES)
