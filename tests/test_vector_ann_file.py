"""ANN 행 파일 (#956).

전체 구축이 남긴 파일에서 되살린 캐시는 같은 상태의 전체 구축과 필드 단위로 같다. 파일이 낡았거나,
다른 이력의 것이거나, 손상돼도 같다. 파일을 쓰지 못해도 질의는 성공한다.

부호 비트만으로는 이력을 가르지 못한다. 그래서 이력 시험은 부호가 모두 같고 비율만 다른 벡터를 쓴다.
"""

from __future__ import annotations

import errno
import logging
import mmap
import os
import shutil
import sqlite3
import stat
import time
from types import SimpleNamespace

import pytest
from _vec_helpers import MockEF
from test_vector_ann_incremental import (
    MODES,
    WRITES,
    _assert_same,
    _assert_unchanged,
    _results,
    _seed,
    _snapshot,
    _upsert,
)

from opencrab.stores import _ann_rows
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import _PACK_KNN_MAX, SqliteVecStore, _sign_bits

STORE = "opencrab.stores.sqlite_vec_store"
DIM = 64


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """`make(mode)`로 같은 DB를 새 저장소 객체로 연다. 행 수와 무관하게 파일을 쓴다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(SqliteVecStore, "_ANN_FILE_MIN_ROWS", 1)
    stores = []

    def make(mode="five", *, name="vec.db", ann="binary", dim=DIM, **options):
        path = str(tmp_path / name)
        shared = SharedSqliteFile(path) if mode == "single" else None
        store = SqliteVecStore(path, embedding_function=MockEF(dim), dim=dim, ann=ann, shared=shared, **options)
        stores.append(store)
        return store

    yield make
    for store in reversed(stores):
        store.close()


def _file(store):
    return store._ann_file_path()


def _tmp_files(store):
    folder, name = os.path.split(_file(store))
    return [entry for entry in os.listdir(folder) if entry.startswith(name + ".tmp-")]


def _float_chunk_reads(store, action):
    """`action`이 읽은 float 덩이의 수."""
    seen = []
    store._conn.set_trace_callback(lambda sql: seen.append(sql) if "_vector_chunks00" in sql else None)
    try:
        action()
    finally:
        store._conn.set_trace_callback(None)
    return sum(sql.startswith("SELECT vectors FROM") for sql in seen)


def _full(store):
    """메모리에 지은 전체 구축. 파일을 읽지도 쓰지도 않는다."""
    failed, store._ann_file_failed = store._ann_file_failed, True
    try:
        return store._build_ann_cache()
    finally:
        store._ann_file_failed = failed


def _query(store):
    store.query("document 1", n_results=5)
    assert store._ann_cache is not None
    return store._ann_cache


def _forbid_full_build(monkeypatch, store):
    def refuse():
        raise AssertionError("full build")

    monkeypatch.setattr(store, "_build_ann_cache", refuse)


def _loaded(monkeypatch, store):
    """전체 구축 없이 되살린 캐시."""
    with monkeypatch.context() as patch:
        _forbid_full_build(patch, store)
        cache = store._load_ann_cache()
        assert cache is not None
        installed = _query(store)
    _assert_same(installed, cache)
    return installed


# ---------------------------------------------------------------------------
# 되살린 캐시와 전체 구축의 동일성
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_a_new_process_reuses_the_rows_without_float_reads(opened, monkeypatch, mode):
    first = opened(mode)
    _seed(first)
    built = _query(first)
    assert built.buffer.on_file and built.unsaved == frozenset()
    assert os.path.exists(_file(first)) and _tmp_files(first) == []

    second = opened(mode)
    with monkeypatch.context() as patch:
        _forbid_full_build(patch, second)
        assert _float_chunk_reads(second, lambda: _query(second)) == 0
    _assert_same(second._ann_cache, _full(second))
    _assert_same(built, _full(first))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("dim", [64, 32])
@pytest.mark.parametrize("kind", sorted(WRITES))
def test_rows_written_after_the_file_are_caught_up(opened, monkeypatch, mode, dim, kind):
    first = opened(mode, dim=dim)
    _seed(first)
    _query(first)
    WRITES[kind](first, first._db_path)
    second = opened(mode, dim=dim)
    cache = _loaded(monkeypatch, second)
    _assert_same(cache, _full(second))
    assert _results(second) == _results(first)


@pytest.mark.parametrize("mode", MODES)
def test_results_of_every_scope_equal_a_full_build(opened, monkeypatch, mode):
    packs = [f"p{i:02d}" for i in range(_PACK_KNN_MAX + 8)]
    scopes = {
        "none": None,
        "large": {"pack_id": {"$in": packs + ["A", "B", "C", "NEW", "Z", "G"]}},
        "small": {"pack_id": {"$in": packs[:3] + ["NEW"]}},
        "one": {"pack_id": packs[0]},
    }
    first = opened(mode)
    _seed(first, n=200, packs=packs)
    _query(first)
    for kind in sorted(WRITES):
        WRITES[kind](first, first._db_path)
    second = opened(mode)
    _loaded(monkeypatch, second)
    got = {name: _results(second, scope) for name, scope in scopes.items()}
    third = opened(mode)
    third._ann_cache = third._ann_base = _full(third)
    assert got == {name: _results(third, scope) for name, scope in scopes.items()}
    assert all(any(hits) for hits in got.values())


def test_catching_up_reads_only_the_chunks_of_the_new_rows(opened, monkeypatch):
    first = opened()
    _seed(first)  # packs A, B and C: one chunk each
    _query(first)
    _upsert(first, ["x"], ["B"])
    second = opened()
    assert _float_chunk_reads(second, lambda: _loaded(monkeypatch, second)) == 2  # load twice, one chunk each
    assert len(second._ann_cache.unsaved) == 1  # the next start reads this chunk again


# ---------------------------------------------------------------------------
# 다른 이력의 파일
# ---------------------------------------------------------------------------


def _same_signs(a, b):
    """부호가 모두 양수이고 비율이 다른 벡터. a와 b가 앞 두 성분이다."""
    return [float(a), float(b)] + [0.0] * (DIM - 2)


def _put(store, node, vector):
    store.upsert_precomputed(["text"], [{"pack_id": "A", "space": "s1"}], [node], [vector])


def _history(opened, tmp_path):
    """백업 뒤 `target`을 쓰고 파일을 남긴 저장소를 닫는다. 백업 경로를 돌려준다."""
    store = opened()
    for i in range(30):
        _put(store, f"rival{i}", _same_signs(1, 1))
    backup = tmp_path / "backup.db"
    with sqlite3.connect(backup) as out:
        store._conn.backup(out)
    _put(store, "target", _same_signs(1, 127))
    _query(store)
    path = store._db_path
    store.close()
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(path + suffix)
    return path, backup


def _check_target(store):
    """현재 `target`은 질의와 같은 방향이다. 낡은 int8로는 재순위에서 탈락한다."""
    store._ef = lambda texts: [_same_signs(127, 1)] * len(texts)
    hits = store.query("q", n_results=1)
    assert [hit["id"] for hit in hits] == ["target"]
    _assert_same(store._ann_cache, _full(store))


@pytest.mark.parametrize("ann", ["binary", ""])
@pytest.mark.parametrize("restore", ["rename", "in_place"])
def test_restore_from_a_backup_discards_the_file(opened, tmp_path, caplog, restore, ann):
    path, backup = _history(opened, tmp_path)
    if restore == "rename":
        os.replace(backup, path)
    else:
        with open(backup, "rb") as src, open(path, "r+b") as dst:
            dst.truncate()
            shutil.copyfileobj(src, dst)
    with caplog.at_level(logging.WARNING, logger=STORE):
        writer = opened(ann=ann)
    assert "code=ann_file_discarded reason=lineage" in caplog.text
    _put(writer, "target", _same_signs(127, 1))  # the rowid of the lost row, the same signs
    writer.close()
    _check_target(opened())


def test_stale_int8_rows_would_lose_the_right_row(opened, tmp_path, monkeypatch):
    """위 시험의 대조: 이력 확인을 끄면 부호 비트는 같으므로 낡은 int8을 쓰고 정답을 잃는다."""
    path, backup = _history(opened, tmp_path)
    os.replace(backup, path)
    monkeypatch.setattr(SqliteVecStore, "_continues", staticmethod(lambda saved, current: True))
    writer = opened()
    _put(writer, "target", _same_signs(127, 1))
    with pytest.raises(AssertionError):
        _check_target(writer)


def test_the_file_of_another_db_is_discarded(opened, tmp_path, caplog):
    other = opened(name="other.db")
    for i in range(30):
        _put(other, f"rival{i}", _same_signs(1, 1))
    _put(other, "target", _same_signs(1, 127))
    _query(other)
    vec = opened()
    for i in range(30):
        _put(vec, f"rival{i}", _same_signs(1, 1))
    _put(vec, "target", _same_signs(127, 1))
    _put(vec, "later", _same_signs(1, 1))
    vec.close()
    shutil.copyfile(_file(other), _file(vec))
    with caplog.at_level(logging.WARNING, logger=STORE):
        reopened = opened()
    assert "code=ann_file_discarded reason=lineage" in caplog.text
    _check_target(reopened)


def test_a_recreated_table_discards_the_file(opened, caplog):
    vec = opened()
    for i in range(30):
        _put(vec, f"rival{i}", _same_signs(1, 1))
    _put(vec, "target", _same_signs(1, 127))
    _query(vec)
    vec.close()
    vec = opened()
    vec._conn.execute(f"DROP TABLE {vec._table}")
    vec._conn.commit()
    vec.close()
    with caplog.at_level(logging.WARNING, logger=STORE):
        vec = opened()
    assert "code=ann_file_discarded reason=lineage" in caplog.text
    for i in range(30):
        _put(vec, f"rival{i}", _same_signs(1, 1))
    _put(vec, "target", _same_signs(127, 1))
    vec.close()
    _check_target(opened())


@pytest.mark.parametrize("mode", MODES)
def test_other_sign_bits_discard_the_whole_file(opened, caplog, mode):
    """이력 확인과 CRC를 통과한 파일이라도 한 행의 부호 비트가 다르면 어느 행도 쓰지 않는다."""
    first = opened(mode)
    _seed(first)
    _query(first)
    second = opened(mode)
    path = _file(second)
    buffer, rowids = _ann_rows.open_ann_file(path, DIM, lambda lineage: True)
    n = len(rowids)
    bits = buffer.bits[:n].copy()
    bits[n // 2, 0] ^= 1
    writer = _ann_rows.AnnFileWriter(path, n, DIM, mode=0o600, lineage=second._ann_lineage(second._conn))
    writer.append(rowids, bits, buffer.q8[:n], buffer.scale[:n])
    writer.finish()
    writer.close()
    with caplog.at_level(logging.WARNING, logger=STORE):
        assert second._load_ann_cache() is None
    assert "code=ann_file_discarded reason=sign_bits" in caplog.text
    assert not os.path.exists(path)
    _assert_same(_query(second), _full(second))


@pytest.mark.parametrize("mode", MODES)
def test_an_older_snapshot_does_not_remove_a_newer_file(opened, mode):
    reader, writer = opened(mode), opened(mode)
    _seed(writer)
    reader._conn.execute("BEGIN")
    reader._conn.execute(f"SELECT count(*) FROM {reader._table}_rowids").fetchone()
    _upsert(writer, ["x"], ["A"])
    _query(writer)
    try:
        assert reader._load_ann_cache() is None
    finally:
        reader._conn.rollback()
    assert os.path.exists(_file(reader))
    assert reader._load_ann_cache() is not None


def _refill(put):
    for i in range(30):
        put(f"rival{i}", _same_signs(1, 1))
    put("target", _same_signs(127, 1))


@pytest.mark.parametrize("history", ["restored", "recreated"])
def test_a_file_that_cannot_be_removed_is_never_used_again(opened, tmp_path, monkeypatch, history):
    """폴더가 삭제를 거부해도, 순번이 파일을 따라잡은 뒤에 연 저장소가 옛 행을 쓰지 않는다."""
    path, backup = _history(opened, tmp_path)
    if history == "restored":
        with open(backup, "rb") as src, open(path, "r+b") as dst:
            dst.truncate()
            shutil.copyfileobj(src, dst)
    else:
        with sqlite3.connect(path) as conn:
            _load_vec(conn)
            conn.execute(f"DROP TABLE {opened(name='names.db')._table}")
        conn.close()
    with monkeypatch.context() as patch:
        patch.setattr(_ann_rows.os, "unlink", _fail(errno.EACCES))
        writer = opened()
    assert os.path.exists(_file(writer))
    if history == "restored":
        _put(writer, "target", _same_signs(127, 1))
    else:
        _refill(lambda node, vector: _put(writer, node, vector))
    writer.close()
    _check_target(opened())


def test_a_file_that_stays_usable_is_reported(opened, tmp_path, monkeypatch, caplog):
    path, backup = _history(opened, tmp_path)
    os.replace(backup, path)
    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR, logger=STORE):
        patch.setattr(_ann_rows.os, "unlink", _fail(errno.EACCES))
        patch.setattr(_ann_rows.os, "pwrite", _fail(errno.EACCES))
        opened()
    assert "code=ann_file_discard_failed reason=lineage" in caplog.text and "injected" not in caplog.text


def _load_vec(conn):
    import sqlite_vec

    conn.enable_load_extension(True)
    sqlite_vec.load(conn)


def test_a_table_recreated_and_filled_before_the_open_discards_the_file(opened, tmp_path, caplog):
    """저장소를 거치지 않고 표를 다시 만들어 채우면 순번으로는 가리지 못한다. 스키마 번호가 가린다."""
    import sqlite_vec

    path, _ = _history(opened, tmp_path)
    table = opened(name="names.db")._table
    conn = sqlite3.connect(path)
    _load_vec(conn)
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    conn.execute(f"DROP TABLE {table}")
    conn.execute(ddl)
    _refill(lambda node, vector: conn.execute(
        f"INSERT INTO {table}(node_id, pack_id, embedding, embedding_bit, document, metadata)"
        " VALUES (?, 'A', ?, vec_bit(?), 'text', '{\"pack_id\": \"A\"}')",
        (node, sqlite_vec.serialize_float32(vector), _sign_bits(vector)),
    ))
    conn.commit()
    conn.close()
    with caplog.at_level(logging.WARNING, logger=STORE):
        reopened = opened()
    assert "code=ann_file_discarded reason=lineage" in caplog.text
    _check_target(reopened)


def test_the_schema_number_comes_from_the_snapshot_of_the_rows(opened):
    """스냅숏을 잡은 뒤 다른 연결이 표를 바꿔도, 파일에 적는 값은 읽은 행의 상태다."""
    vec = opened()
    _seed(vec)
    before = vec._ann_lineage(vec._conn)
    vec._conn.execute("BEGIN")
    vec._conn.execute(f"SELECT count(*) FROM {vec._table}_rowids").fetchone()
    with sqlite3.connect(vec._db_path) as other:
        other.execute("CREATE TABLE unrelated(v)")
    other.close()
    assert vec._ann_lineage(vec._conn) == before
    vec._conn.rollback()
    assert vec._ann_lineage(vec._conn).schema > before.schema


def test_a_restart_of_all_stores_keeps_the_schema_number(tmp_path, monkeypatch):
    """평소의 기동과 쓰기가 DDL로 이 값을 바꾸면 재시작마다 전체를 구축하게 된다."""
    from opencrab.auth import create_user
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore
    from scripts.probe_single_db_crash import _supported_single_fixture

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    path = str(_supported_single_fixture(tmp_path, dim=DIM))

    def run(number):
        shared = SharedSqliteFile(path)
        stores = []
        try:
            stores.append(LocalGraphStore(path, shared=shared))
            stores.append(LocalSQLDocStore(path, shared=shared))
            stores.append(SqliteVecStore(path, embedding_function=MockEF(DIM), dim=DIM, ann="binary", shared=shared))
            stores.append(SQLStore(url=f"sqlite:///{path}", shared=shared))
            graph, docs, vec, sql = stores
            if number == 1:
                create_pack(sql, create_user(sql, "owner", is_local=True), "p")
            with shared.unit_of_work():
                shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
                graph.upsert_node("Document", f"n{number}", {"pack_id": "p"}, "evidence")
                docs.upsert_source(f"s{number}", "text", {"pack_id": "p"})
                vec.upsert_texts(texts=["text"], ids=[f"s{number}"], metadatas=[{"pack_id": "p"}])
            assert vec.query("text", n_results=1)
            return vec._ann_lineage(vec._conn)
        finally:
            for store in reversed(stores):
                store.close()

    first, second = run(1), run(2)
    assert second.schema == first.schema and second.sequence > first.sequence


def test_the_file_name_ignores_the_case_of_the_table_name(opened, tmp_path):
    """SQLite는 표 이름의 대소문자를 가리지 않는다. 다른 표기로 연 저장소도 같은 파일을 확인한다."""
    path, backup = _history(opened, tmp_path)
    with open(backup, "rb") as src, open(path, "r+b") as dst:
        dst.truncate()
        shutil.copyfileobj(src, dst)
    table = opened(name="names.db")._table
    writer = opened(collection_name=table.upper())
    assert _file(writer) == f"{path}.{table}.anncache" and not os.path.exists(_file(writer))
    _put(writer, "target", _same_signs(127, 1))
    writer.close()
    _check_target(opened())


def test_a_store_of_a_replaced_db_file_neither_reads_nor_writes_the_file(opened, tmp_path):
    """DB 파일을 바꿔 놓은 뒤에도 도는 옛 저장소가 새 DB의 이름으로 자기 행을 남기지 않는다."""
    vec = opened()
    _refill(lambda node, vector: _put(vec, node, vector))
    with sqlite3.connect(tmp_path / "copy.db") as out:
        vec._conn.backup(out)
    os.replace(tmp_path / "copy.db", vec._db_path)
    cache = _query(vec)
    assert not cache.buffer.on_file and not os.path.exists(_file(vec))


def test_reused_rowids_keep_the_file_out_of_use(opened):
    """rowid가 AUTOINCREMENT가 아니면 지운 rowid가 다시 쓰이고 순번이 없다. 이력을 가릴 수 없는 표다."""
    vec = opened()
    vec._conn.execute("PRAGMA writable_schema = ON")
    vec._conn.execute(
        "UPDATE sqlite_master SET sql = replace(sql, 'AUTOINCREMENT', '') WHERE name = ?", (f"{vec._table}_rowids",)
    )
    vec._conn.commit()
    vec.close()
    vec = opened()
    assert not vec._rowids_autoincrement(vec._conn)
    for i in range(30):
        _put(vec, f"rival{i}", _same_signs(1, 1))
    _put(vec, "target", _same_signs(1, 127))
    old = _query(vec).rowids[-1]
    vec.delete(["target"])
    _put(vec, "target", _same_signs(127, 1))  # the same rowid, the same signs
    vec.close()
    reopened = opened()
    assert os.path.exists(_file(reopened))  # the check at open cannot see the difference
    _check_target(reopened)
    assert reopened._ann_cache.rowids[-1] == old


def test_another_bit_column_is_not_compared_with_the_file(opened, tmp_path, caplog):
    """`embedding_bit`가 둘째 벡터 열이 아니면 `_vector_chunks01`은 다른 열이다. 그 열로 파일을 판정하지 않는다."""
    import sqlite_vec

    path = tmp_path / "vec.db"
    conn = sqlite3.connect(path)
    _load_vec(conn)
    table = opened(name="names.db")._table
    conn.execute(
        f"CREATE VIRTUAL TABLE {table} USING vec0(node_id TEXT PRIMARY KEY, pack_id text partition key, "
        f"embedding float[{DIM}] distance_metric=cosine, other bit[{DIM}], embedding_bit bit[{DIM}], "
        "+document TEXT, +metadata TEXT)"
    )
    for i in range(20):
        vector = _same_signs(1, i + 1)
        conn.execute(
            f"INSERT INTO {table}(node_id, pack_id, embedding, other, embedding_bit, document, metadata)"
            " VALUES (?, 'A', ?, vec_bit(?), vec_bit(?), 'text', '{\"pack_id\": \"A\"}')",
            (f"n{i}", sqlite_vec.serialize_float32(vector), bytes(DIM // 8), _sign_bits(vector)),
        )
    conn.commit()
    conn.close()
    first = opened()
    assert not first._ann_bit_layout_ok(first._conn)
    _query(first)
    second = opened()
    with caplog.at_level(logging.WARNING, logger=STORE):
        assert second._load_ann_cache() is None
    assert "ann_file" not in caplog.text and os.path.exists(_file(second))
    _assert_same(_query(second), _full(second))


# ---------------------------------------------------------------------------
# 칸과 캐시 행의 순서가 다른 캐시의 후보 선정
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["update", "load"])
@pytest.mark.parametrize("scope", [None, {"pack_id": {"$in": ["A"] + [f"x{i}" for i in range(_PACK_KNN_MAX)]}}],
                         ids=["global", "large_scope"])
def test_dead_slots_do_not_shift_the_coarse_distances(opened, monkeypatch, path, scope):
    """앞쪽 행을 지우면 행 번호와 칸 번호가 어긋난다. 후보 수를 줄여 거리가 틀리면 정답이 후보에서 빠지게 한다."""
    want = [1.0] * DIM
    first = opened()
    for i in range(40):
        _put(first, f"early{i}", [-1.0] * DIM)
    _put(first, "target", want)
    for i in range(400):
        _put(first, f"late{i}", [-1.0] * DIM)
    _query(first)
    first.delete([f"early{i}" for i in range(40)])
    store = first if path == "update" else opened()
    cache = _query(store) if path == "update" else _loaded(monkeypatch, store)
    assert cache.slots[0] == 40 and cache.ids[0] == "target"

    stored = dict(store._conn.execute(
        f"SELECT node_id, vec_distance_hamming(embedding_bit, vec_bit(?)) FROM {store._table}", (_sign_bits(want),)
    ))
    ham = store._ann_hamming(cache, want)
    assert ham.tolist() == [stored[node] for node in cache.ids]

    store._ef = lambda texts: [want] * len(texts)
    store._ann_coarse_k = 1
    with monkeypatch.context() as patch:
        patch.setattr(store, "_exact_filtered", _fail(errno.EIO))  # the ANN path must answer
        hits = store.query("q", n_results=1, where=scope)
    assert [hit["id"] for hit in hits] == ["target"]


# ---------------------------------------------------------------------------
# 손상된 파일
# ---------------------------------------------------------------------------


def _flip(path, offset):
    with open(path, "r+b") as handle:
        handle.seek(offset)
        byte = handle.read(1)
        handle.seek(offset)
        handle.write(bytes([byte[0] ^ 0x01]))


def _region_offset(path, name):
    with open(path, "rb") as handle:
        capacity = _ann_rows._read_header(handle.fileno())[2]
    return _ann_rows._regions(capacity, DIM)[0][name] + 8


DAMAGE = {
    "truncated": lambda path: os.truncate(path, os.path.getsize(path) - 1),
    "short_header": lambda path: os.truncate(path, 10),
    "empty": lambda path: os.truncate(path, 0),
    "magic": lambda path: _flip(path, 0),
    "version": lambda path: _flip(path, 8),
    "header_field": lambda path: _flip(path, 16),
    "header_crc": lambda path: _flip(path, _ann_rows._HEADER.size),
    "rowids": lambda path: _flip(path, _region_offset(path, "rowids")),
    "scale": lambda path: _flip(path, _region_offset(path, "scale")),
    "bits": lambda path: _flip(path, _region_offset(path, "bits")),
    "q8": lambda path: _flip(path, _region_offset(path, "q8")),
}


@pytest.mark.parametrize("when", ["before_open", "after_open"])
@pytest.mark.parametrize("damage", sorted(DAMAGE))
def test_a_damaged_file_gives_way_to_a_full_build(opened, damage, when):
    first = opened()
    _seed(first)
    want = _results(first)
    path = _file(first)
    second = opened() if when == "after_open" else None
    DAMAGE[damage](path)
    second = second or opened()
    assert second._load_ann_cache() is None
    assert _results(second) == want
    _assert_same(second._ann_cache, _full(second))
    third = opened()  # the full build has replaced the file
    assert third._load_ann_cache() is not None


def test_a_file_of_another_dimension_is_not_used(opened):
    first = opened()
    _seed(first)
    _query(first)
    with pytest.raises(ValueError, match="dimension"):
        _ann_rows.open_ann_file(_file(first), DIM * 2, lambda lineage: True)


def test_a_folder_with_the_file_name_does_not_break_queries(opened):
    first = opened()
    _seed(first)
    os.mkdir(_file(first))
    second = opened()
    cache = _query(second)
    _assert_same(cache, _full(second))
    assert not cache.buffer.on_file and _tmp_files(second) == []


# ---------------------------------------------------------------------------
# 쓰기 실패
# ---------------------------------------------------------------------------


def _fail(code):
    def raiser(*args, **kwargs):
        raise OSError(code, "injected")

    return raiser


def _fail_create(real):
    def fake(path, flags, *args, **kwargs):
        if flags & os.O_CREAT:
            raise OSError(errno.EACCES, "injected")
        return real(path, flags, *args, **kwargs)

    return fake


FAILURES = {
    "write": lambda patch: patch.setattr(_ann_rows.os, "pwrite", _fail(errno.ENOSPC)),
    "create": lambda patch: patch.setattr(_ann_rows.os, "open", _fail_create(os.open)),
    "rename": lambda patch: patch.setattr(_ann_rows.os, "replace", _fail(errno.EIO)),
    "map": lambda patch: patch.setattr(_ann_rows.mmap, "mmap", _fail(errno.ENOMEM)),
    "free_space": lambda patch: patch.setattr(
        _ann_rows.shutil, "disk_usage", lambda path: SimpleNamespace(free=_ann_rows._MIN_FREE_BYTES)
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("failure", sorted(FAILURES))
def test_a_failed_file_write_keeps_the_rows_in_memory(opened, monkeypatch, caplog, mode, failure):
    vec = opened(mode)
    _seed(vec)
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger=STORE):
        FAILURES[failure](patch)
        cache = _query(vec)
    assert "code=ann_file_write_failed" in caplog.text and "injected" not in caplog.text
    assert not cache.buffer.on_file
    assert not os.path.exists(_file(vec)) and _tmp_files(vec) == []
    _assert_same(cache, _full(vec))
    # 파일에 없는 덩이가 많아도 메모리의 행을 새 버퍼로 옮기지 않는다.
    with monkeypatch.context() as patch:
        patch.setattr(STORE + "._ANN_STALE_MIN", 0)
        _upsert(vec, ["one"], ["A"])
        assert _query(vec).buffer is cache.buffer
    # 같은 저장소 객체는 다시 시도하지 않는다.
    _upsert(vec, [f"g{i}" for i in range(400)], ["G"] * 400)
    assert not _query(vec).buffer.on_file and not os.path.exists(_file(vec))
    _assert_same(vec._ann_cache, _full(vec))


def test_an_error_at_close_does_not_fail_the_build(opened, monkeypatch):
    vec = opened()
    _seed(vec)
    real = os.close

    def close(fd):
        real(fd)
        raise OSError(errno.EIO, "injected")

    with monkeypatch.context() as patch:
        patch.setattr(_ann_rows.os, "close", close)
        cache = vec._build_ann_cache()
    assert cache.buffer.on_file and _tmp_files(vec) == []
    _assert_same(cache, _full(vec))


def test_a_platform_without_positional_writes_keeps_the_rows_in_memory(opened, monkeypatch):
    monkeypatch.delattr(os, "pwrite")
    vec = opened()
    _seed(vec)
    cache = _query(vec)
    assert _file(vec) is None and not cache.buffer.on_file
    _assert_same(cache, _full(vec))


def test_short_writes_are_completed(opened, monkeypatch):
    real = os.pwrite
    first = opened()
    _seed(first)
    with monkeypatch.context() as patch:
        patch.setattr(_ann_rows.os, "pwrite", lambda fd, data, at: real(fd, data[: max(1, len(data) // 2)], at))
        _query(first)
    second = opened()
    _assert_same(_loaded(monkeypatch, second), _full(second))


def test_temporary_files_of_dead_writers_are_removed(opened):
    vec = opened()
    _seed(vec)
    dead, live = _file(vec) + ".tmp-1-dead", _file(vec) + ".tmp-2-live"
    for name in (dead, live):
        with open(name, "wb") as handle:
            handle.write(b"partial")
    old = time.time() - 2 * _ann_rows._STALE_TMP_SECONDS
    os.utime(dead, (old, old))
    _query(vec)
    assert not os.path.exists(dead) and os.path.exists(live)
    # 파일을 쓰지 않고 되살리기만 하는 기동도 치운다.
    os.utime(live, (old, old))
    opened()
    assert not os.path.exists(live) and os.path.exists(_file(vec))


# ---------------------------------------------------------------------------
# 게시한 파일과 앞 캐시의 불변, 다시 쓰기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_two_stores_update_from_one_file_without_changing_it(opened, monkeypatch, mode):
    first = opened(mode)
    _seed(first)
    _query(first)
    second = opened(mode)
    base = _loaded(monkeypatch, second)
    before = _snapshot(base)
    with open(_file(first), "rb") as handle:
        saved = handle.read()
        for kind in ("insert", "upsert_existing", "delete_one", "new_pack"):
            WRITES[kind](first, first._db_path)
            for store in (first, second):
                cache = _query(store)
                assert cache.buffer.on_file
                _assert_same(cache, _full(store))
        handle.seek(0)
        assert handle.read() == saved
    assert second._ann_cache.buffer is base.buffer  # deletions keep the mapped rows
    _assert_unchanged(base, before)


def test_the_file_is_written_again_when_it_lacks_too_many_chunks(opened, monkeypatch):
    monkeypatch.setattr(STORE + "._ANN_STALE_MIN", 1)
    first = opened()
    _seed(first)
    base = _query(first)
    before = _snapshot(base)
    _upsert(first, ["one"], ["A"])
    assert _query(first).buffer is base.buffer  # one chunk: not yet
    _upsert(first, ["two"], ["B"])
    first.delete(["n001"])
    cache = _query(first)
    assert cache.buffer is not base.buffer and cache.buffer.on_file and cache.unsaved == frozenset()
    _assert_same(cache, _full(first))
    _assert_unchanged(base, before)
    second = opened()
    assert _float_chunk_reads(second, lambda: _loaded(monkeypatch, second)) == 0
    _assert_same(second._ann_cache, _full(second))


@pytest.mark.parametrize("path", ["update", "load"])
def test_growth_past_the_capacity_writes_a_new_file(opened, monkeypatch, path):
    first = opened()
    _seed(first)
    base = _query(first)
    rows = base.buffer.capacity - base.buffer.used + 1
    _upsert(first, [f"g{i:04d}" for i in range(rows)], ["G"] * rows)
    store = first if path == "update" else opened()
    cache = _query(store) if path == "update" else _loaded(monkeypatch, store)
    assert cache.buffer is not base.buffer and cache.buffer.on_file
    _assert_same(cache, _full(store))
    later = opened()
    assert _float_chunk_reads(later, lambda: _loaded(monkeypatch, later)) == 0


@pytest.mark.parametrize("mode", MODES)
def test_a_commit_during_the_load_refuses_the_install(opened, monkeypatch, mode):
    first = opened(mode)
    _seed(first)
    _query(first)
    second = opened(mode)
    load = second._load_ann_cache

    def load_then_write():
        cache = load()
        second._drop_ann_cache()  # what a commit of this store does while the load runs
        return cache

    with monkeypatch.context() as patch:
        patch.setattr(second, "_load_ann_cache", load_then_write)
        assert second.query("document 1", n_results=5)
    assert second._ann_cache is None and second._ann_base is None
    _assert_same(_query(second), _full(second))


# ---------------------------------------------------------------------------
# 파일을 쓰지 않는 저장소와 파일 권한
# ---------------------------------------------------------------------------


def test_a_small_store_writes_no_file(opened, monkeypatch):
    vec = opened()
    _seed(vec)
    monkeypatch.setattr(SqliteVecStore, "_ANN_FILE_MIN_ROWS", 61)
    assert not _query(vec).buffer.on_file
    assert not os.path.exists(_file(vec))
    _upsert(vec, ["x"], ["A"])
    vec._ann_base = None
    vec._drop_ann_cache()
    assert _query(vec).buffer.on_file


def test_a_private_db_has_no_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the bootstrap lock of ":memory:" lies in the working directory
    vec = SqliteVecStore(":memory:", embedding_function=MockEF(DIM), dim=DIM, ann="binary")
    try:
        _seed(vec)
        vec.query("document 1", n_results=5)
        assert _file(vec) is None and not vec._ann_cache.buffer.on_file
    finally:
        vec.close()


def test_the_file_has_the_mode_of_the_db(opened):
    vec = opened()
    _seed(vec)
    os.chmod(vec._db_path, 0o640)
    _query(vec)
    assert stat.S_IMODE(os.stat(_file(vec)).st_mode) == 0o640


def test_regions_are_aligned_for_every_page_size():
    offsets, size = _ann_rows._regions(12345, 1024)
    assert all(offset % 65536 == 0 for offset in offsets.values()) and size % 65536 == 0
    assert 65536 % mmap.PAGESIZE == 0
