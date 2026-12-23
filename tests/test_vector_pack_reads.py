"""팩 하나의 벡터 수, id와 본문을 읽는 조회가 ``vec0`` 표 전체를 훑지 않는다 (#989).

기준은 가상 표의 답이다. 그림자 표로 고른 행이 어떤 쓰기 뒤에도 그 답과 같은지, 실제로 실행한 문장의
실행 계획에 전체 훑기가 없는지를 본다.
"""

from __future__ import annotations

import sqlite3
import struct

import pytest

sqlite_vec = pytest.importorskip("sqlite_vec")

from opencrab.pack import diagnostics, load  # noqa: E402
from opencrab.pack.fork import count_pack_vectors  # noqa: E402
from opencrab.stores import sqlite_vec_store  # noqa: E402
from opencrab.stores._single_file import SharedSqliteFile  # noqa: E402
from opencrab.stores.local_graph_store import LocalGraphStore  # noqa: E402
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore  # noqa: E402
from opencrab.stores.sqlite_vec_store import SqliteVecStore, pack_rows_from  # noqa: E402

DIM = 8
TABLE = "reads_table"
BIG = 1100  # more rows than one vec0 chunk holds
PACKS = ("alpha", "beta", "big", "missing")


def _vector(seed: int) -> list[float]:
    return [((seed * 7 + i * 3) % 11) - 5.5 for i in range(DIM)]


@pytest.fixture(params=["five", "single", "binary"])
def store(request, tmp_path):
    path = str(tmp_path / "vec.db")
    made = SqliteVecStore(
        path, embedding_function=lambda texts: [_vector(len(t)) for t in texts], dim=DIM,
        collection_name=TABLE, ann="binary" if request.param == "binary" else "",
        shared=SharedSqliteFile(path) if request.param == "single" else None,
    )
    assert made.available and made._table == TABLE
    # The owners arrive interleaved, so the row order and the chunk order differ.
    _put(made, [(f"{pack}-{i}", pack) for i in range(12) for pack in ("beta", "alpha")])
    _put(made, [(f"big-{i}", "big") for i in range(BIG)])
    _put(made, [(f"alpha-{i}", "alpha") for i in range(12, 20)])
    yield made
    made.close()


def _put(store, rows, conn=None):
    """저장소의 쓰기 문장으로 행을 넣는다."""
    params = [store._insert_params(rid, f"문서 {rid}", {"pack_id": pack, "n": n}, _vector(n))
              for n, (rid, pack) in enumerate(rows)]
    if conn is not None:
        conn.executemany(store._insert_sql(), params)
        return
    with store._tx() as tx:
        tx.executemany(store._insert_sql(), params)


def _virtual(store, pack):
    """가상 표를 직접 읽은 기준 답: 행의 순서까지."""
    return [tuple(r) for r in store._conn.execute(
        f"SELECT node_id, embedding, document, metadata FROM {store._table} WHERE pack_id = ?", (pack,))]


def _agree(store, sizes=None):
    for pack in PACKS:
        expected = _virtual(store, pack)
        ids = [row[0] for row in expected]
        if sizes is not None:
            assert len(ids) == sizes.get(pack, 0), pack
        assert count_pack_vectors(store, pack) == len(ids)
        assert diagnostics.vectors_axis(store, pack) == {"state": "known", "count": len(ids)}
        assert load._live_vec_ids(store, pack) == set(ids)
        assert [(r["id"], struct.pack(f"{DIM}f", *r["embedding"]), r["document"]) for r in
                store.export_pack_vectors(pack)] == [(i, bytes(v), d) for i, v, d, _m in expected]


def test_the_reads_agree_with_the_virtual_table_after_writes(store):
    sizes = {"alpha": 20, "beta": 12, "big": BIG}
    _agree(store, sizes)

    store.delete(["alpha-3", "beta-0", "big-5", *(f"big-{i}" for i in range(1000, 1050))])
    sizes = {"alpha": 19, "beta": 11, "big": BIG - 51}
    _agree(store, sizes)

    # An update puts the row in a chunk of the new owner.
    store.delete(["beta-1"])
    _put(store, [("beta-1", "alpha"), ("alpha-3", "beta")])
    _agree(store, {"alpha": 20, "beta": 11, "big": BIG - 51})

    store.delete([f"beta-{i}" for i in range(2, 12)] + ["alpha-3"])
    _agree(store, {"alpha": 20, "big": BIG - 51})


def test_the_reads_agree_inside_a_transaction_and_after_its_rollback(store):
    sizes = {"alpha": 20, "beta": 12, "big": BIG}
    conn = store._conn
    conn.execute("BEGIN")
    try:
        conn.execute(f"DELETE FROM {TABLE} WHERE pack_id = 'beta'")
        conn.execute(f"DELETE FROM {TABLE} WHERE node_id = 'alpha-0'")
        _put(store, [(f"new-{i}", "beta") for i in range(3)], conn)
        _agree(store, {"alpha": 19, "beta": 3, "big": BIG})
    finally:
        conn.rollback()
    _agree(store, sizes)


def test_the_metadata_and_the_order_of_an_export_do_not_change(store, monkeypatch):
    store.delete(["alpha-1", "alpha-2"])
    _put(store, [("alpha-late", "alpha")])
    fast = {pack: store.export_pack_vectors(pack) for pack in PACKS}
    monkeypatch.setattr(sqlite_vec_store, "_pack_rows_in_shadow", lambda conn, table: None)
    assert {pack: store.export_pack_vectors(pack) for pack in PACKS} == fast
    assert fast["alpha"][0]["metadata"]["pack_id"] == "alpha"


def _plans(conn, action):
    """``action``이 실행한 SELECT 가운데 이 벡터 표를 읽는 문장의 실행 계획."""
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        action()
    finally:
        conn.set_trace_callback(None)
    reads = [s for s in dict.fromkeys(seen) if s.startswith("SELECT") and f"{TABLE}" in s and "sqlite_master" not in s]
    assert reads
    return [row[3] for sql in reads for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def _full_scans(plans):
    # vec0 puts its query plan in the first character of the index string: 1 is a full scan, 2 a point read.
    return [p for p in plans if "VIRTUAL TABLE INDEX" in p and p.rsplit(":", 1)[1].startswith("1")]


def test_no_read_scans_the_virtual_table(store, tmp_path):
    shared = store.shared_file
    graph = LocalGraphStore(str(tmp_path / ("vec.db" if shared else "graph.db")), shared=shared)
    docs = LocalSQLDocStore(str(tmp_path / ("vec.db" if shared else "doc.db")), shared=shared)
    conn = store._conn
    try:
        reads = {
            "count_pack_vectors": lambda: count_pack_vectors(store, "alpha"),
            "live_vec_ids": lambda: load._live_vec_ids(store, "alpha"),
            "live_counts": lambda: load.pack_live_counts("alpha", graph, docs, store),
            "export": lambda: store.export_pack_vectors("alpha"),
        }
        if shared:
            reads["delete_scope"] = lambda: load._single_file_delete_scope(conn, "alpha", graph, docs, store)
            # The check before a deletion must not depend on the shadow tables.
            assert _full_scans(_plans(conn, lambda: load._independent_single_file_delete_keys(conn, "alpha", store)))
            scope = load._single_file_delete_scope(conn, "alpha", graph, docs, store)
            assert {row[0] for row in scope["vectors"]} == {row[0] for row in _virtual(store, "alpha")}
        assert load.pack_live_counts("alpha", graph, docs, store)["vectors"] == 20
        for name, read in reads.items():
            assert _full_scans(_plans(conn, read)) == [], name
    finally:
        docs.close()
        graph.close()
    assert _full_scans(_plans(store._conn, lambda: _virtual(store, "alpha")))


@pytest.fixture
def raw(tmp_path):
    conn = sqlite3.connect(tmp_path / "raw.db")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    yield conn
    conn.close()


_KEY, _PACK, _AUX = "node_id TEXT PRIMARY KEY", "pack_id TEXT partition key", "+document TEXT, +metadata TEXT"
_EMBED = "embedding float[2] distance_metric=cosine"
_PRODUCT = f"USING vec0({_KEY}, {_PACK}, {_EMBED}, {_AUX})"
# vec0 reads these as a normal pack_id column and one partition key, ``zone``.
_NOT_PARTITIONS = [f"USING vec0({_KEY}, pack_id TEXT {word} partition key, zone TEXT partition key, {_EMBED}, {_AUX})"
                   for word in ("/* */", "x")] + [
    f"USING vec0({_KEY}, pack_id TEXT /* partition key */, zone TEXT partition key, {_EMBED}, {_AUX})"]


@pytest.mark.parametrize(("columns", "fast"), [
    (_PRODUCT, True),
    (f"using vec0(node_id text primary key,\n  pack_id TEXT PARTITION KEY, {_EMBED}, {_AUX})", True),
    (f"USING vec0({_KEY}, zone TEXT partition key, {_PACK}, {_EMBED}, {_AUX})", False),
    (f"USING vec0(node_id INTEGER PRIMARY KEY, {_PACK}, {_EMBED}, {_AUX})", False),
    (f"USING vec0({_KEY}, {_PACK}, {_EMBED})", False),
    (f"USING vec0({_KEY}, pack_id TEXT, {_EMBED}, {_AUX})", False),
    *((columns, False) for columns in _NOT_PARTITIONS),
    (None, False),
])
def test_another_layout_gives_the_same_answer(raw, columns, fast):
    table = "t"
    integer = columns is not None and "INTEGER" in columns
    if columns is None:
        raw.execute(f"CREATE TABLE {table} (node_id TEXT PRIMARY KEY, pack_id TEXT, embedding BLOB)")
    else:
        raw.execute(f"CREATE VIRTUAL TABLE {table} {columns}")
    zone = ", zone" if columns is not None and "zone" in columns else ""
    for i in range(6):
        values = [i if integer else f"n{i}", "a" if i % 3 else "b", struct.pack("2f", i + 1, 1.0)]
        # The other partition column holds the pack names the other way round.
        extra = ["b" if i % 3 else "a"] if zone else []
        raw.execute(f"INSERT INTO {table}(node_id, pack_id, embedding{zone}) VALUES "
                    f"({', '.join('?' * (3 + len(extra)))})", values + extra)
    source = pack_rows_from(raw, table)
    assert ("_rowids" in source) is fast
    for pack, count in (("a", 4), ("b", 2), ("c", 0)):
        expected = {r[0] for r in raw.execute(f"SELECT node_id FROM {table} WHERE pack_id = ?", (pack,))}
        assert len(expected) == count
        assert {r[0] for r in raw.execute(f"SELECT node_id {source}", (pack,))} == expected
        assert raw.execute(f"SELECT COUNT(*) {source}", (pack,)).fetchone()[0] == count


@pytest.mark.parametrize("columns", _NOT_PARTITIONS)
def test_the_layout_follows_the_partition_rule_of_vec0(raw, columns):
    """ANN과 감사도 이 배치로 팩을 고른다. 파티션이 아닌 ``pack_id``에 다른 열의 자리를 주지 않는다."""
    raw.execute(f"CREATE VIRTUAL TABLE t {columns}")
    assert sqlite_vec_store._vec0_layout(raw, "t") is None


def test_a_text_key_other_than_node_id_is_read_directly(raw):
    """행 표의 id는 주 키다. ``node_id``가 보조 열이면 그 id로 다른 팩의 행을 집을 수 있다."""
    raw.execute("CREATE VIRTUAL TABLE t USING vec0(other TEXT PRIMARY KEY, +node_id TEXT, "
                f"{_PACK}, {_EMBED}, {_AUX})")
    raw.executemany("INSERT INTO t(other, node_id, pack_id, embedding) VALUES (?, ?, ?, ?)", [
        ("other-id", "n", "a", struct.pack("2f", 1, 1)), ("x", "other-id", "b", struct.pack("2f", 1, 2))])
    source = pack_rows_from(raw, "t")
    assert raw.execute(f"SELECT node_id {source}", ("a",)).fetchall() == [("n",)]


def _two_packs(raw):
    raw.execute(f"CREATE VIRTUAL TABLE t {_PRODUCT}")
    raw.executemany("INSERT INTO t(node_id, pack_id, embedding) VALUES (?, ?, ?)",
                    [(f"{pack}{i}", pack, struct.pack("2f", i, 1)) for pack in "ab" for i in range(3)])


@pytest.mark.parametrize("damage", [
    "ALTER TABLE t_chunks RENAME COLUMN chunk_id TO other",
    "DELETE FROM t_chunks WHERE partition00 = 'a'",
])
def test_a_damaged_chunk_table_fails_as_before(raw, damage):
    """가상 표가 오류를 내는 손상에서 다른 팩의 행이나 모자란 답을 내지 않는다."""
    _two_packs(raw)
    raw.execute(damage)
    with pytest.raises(sqlite3.OperationalError):
        raw.execute("SELECT node_id FROM t WHERE pack_id = 'a'").fetchall()
    source = pack_rows_from(raw, "t")
    assert "_rowids" not in source
    with pytest.raises(sqlite3.OperationalError):
        raw.execute(f"SELECT node_id {source}", ("a",)).fetchall()


def test_a_temp_table_does_not_hide_a_shadow_table(raw):
    _two_packs(raw)
    raw.execute("CREATE TEMP TABLE t_rowids AS SELECT * FROM main.t_rowids WHERE 0")
    raw.execute("CREATE TEMP TABLE t_chunks AS SELECT * FROM main.t_chunks WHERE 0")
    source = pack_rows_from(raw, "t")
    assert "_rowids" in source
    assert raw.execute(f"SELECT COUNT(*) {source}", ("a",)).fetchone()[0] == 3


def test_a_table_name_in_another_case_uses_the_shadow_tables(raw):
    raw.execute(f"CREATE VIRTUAL TABLE Mixed {_PRODUCT}")
    raw.execute("INSERT INTO Mixed(node_id, pack_id, embedding) VALUES ('n', 'a', ?)", (struct.pack("2f", 1, 1),))
    source = pack_rows_from(raw, "mixed")
    assert "_rowids" in source
    assert raw.execute(f"SELECT node_id {source}", ("a",)).fetchall() == [("n",)]
