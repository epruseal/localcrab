"""벡터 표가 드는 새 파일은 ``auto_vacuum=INCREMENTAL``이다(#1231). 지어낸 자료만 쓴다.

- 새 파일의 모든 길(새 설치, 가져오기, 병합, 다섯 파일의 ``vectors.db``)에서 켜지고, 백업과 복원 뒤에도 남는다.
- 있는 파일은 여는 것만으로 바뀌지 않고, 여는 일이 쓰지도 않는다.
- 답과 거리는 같고, 벡터 한 줄을 읽는 양은 묶음 안의 자리를 따르지 않는다.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from _vec_helpers import MockEF

from opencrab.stores import backup as bk
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue973_import import command, five  # noqa: F401
from tests.test_issue973_new_install import init, new  # noqa: F401
from tests.test_single_restore import _make_set, _restore, _world

INCREMENTAL, OFF = 2, 0
CHUNK = 1024
IO = Path("/proc/self/io")


def mode(path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("PRAGMA auto_vacuum").fetchone()[0]


def _open(path, dim=32, **options):
    return SqliteVecStore(str(path), embedding_function=MockEF(dim), dim=dim, **options)


def _old_file(path, patch, **options):
    """이 변경 앞의 코드가 만든 파일."""
    with patch.context() as before:
        before.setattr(SqliteVecStore, "_configure_empty_file", lambda self, conn: None)
        return _open(path, **options)


def _convert(path) -> None:
    """docs/migrations.md 28절의 명령. sqlite-vec을 싣지 않은 연결로 한다."""
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


# -- 새 파일 -----------------------------------------------------------------------------


def test_only_a_new_vector_file_gets_the_setting(tmp_path):
    for kind, store in (("vectors", _open(tmp_path / "vectors.db")),
                        ("graph", LocalGraphStore(str(tmp_path / "graph.db"))),
                        ("doc", LocalSQLDocStore(str(tmp_path / "doc.db")))):
        assert store.available
        store.close()
        assert mode(tmp_path / f"{kind}.db") == (INCREMENTAL if kind == "vectors" else OFF), kind


def test_an_import_of_five_files_gets_the_setting(five):  # noqa: F811
    code, said = command("--apply")
    assert code == 0, said
    assert mode(five.folder / "single.db") == INCREMENTAL


def test_a_new_install_gets_the_setting(new):  # noqa: F811
    init()
    assert mode(new / "single.db") == INCREMENTAL


def test_a_merged_root_keeps_the_setting_through_backup_and_restore(tmp_path, monkeypatch, single_registry):  # noqa: F811
    built, settings = _world(tmp_path, monkeypatch)
    single = Path(built.root) / "single.db"
    assert mode(single) == INCREMENTAL
    saved = _make_set(built, tmp_path)
    assert mode(next(saved.rglob("single.db"))) == INCREMENTAL
    with closing(sqlite3.connect(single)) as conn:
        conn.execute("CREATE TABLE zz_after(a INTEGER)")
        conn.commit()
    code, out = _restore(saved, settings, apply=True)
    assert code == 0, out
    with closing(sqlite3.connect(single)) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='zz_after'").fetchone()
    assert mode(single) == INCREMENTAL


def test_a_copy_of_a_vector_file_keeps_the_setting(tmp_path):
    _open(tmp_path / "vectors.db").close()
    bk.backup_sqlite(tmp_path / "vectors.db", tmp_path / "copy.db", deadline=time.monotonic() + 30)
    assert mode(tmp_path / "copy.db") == INCREMENTAL


# -- 있는 파일 ---------------------------------------------------------------------------


@pytest.mark.parametrize("made", ["old", "new"])
def test_opening_an_existing_file_neither_changes_nor_writes_it(tmp_path, monkeypatch, made):
    path = tmp_path / "vectors.db"
    store = _old_file(path, monkeypatch) if made == "old" else _open(path)
    store.upsert_texts(["글"], [{"pack_id": "p"}], ["n1"])
    store.close()
    with closing(sqlite3.connect(path)) as watch:
        version = lambda: watch.execute("PRAGMA data_version").fetchone()[0]  # noqa: E731
        before = version()
        again = _open(path)
        assert again.available and again.query("글", 1)[0]["id"] == "n1"
        assert version() == before
        again.upsert_texts(["글"], [{"pack_id": "p"}], ["n2"])  # 대조: 쓰면 값이 바뀐다.
        assert version() != before
        again.close()
    assert mode(path) == (OFF if made == "old" else INCREMENTAL)


# -- 답과 읽는 양 -------------------------------------------------------------------------


def _fill(store, count):
    vectors = np.random.default_rng(1231).standard_normal((count, 32)).astype("f4")
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    store.upsert_precomputed([f"글 {i}" for i in range(count)],
                             [{"pack_id": f"p{i % 40}", "space": "s"} for i in range(count)],
                             [f"n{i}" for i in range(count)], vectors.tolist())


def _answers(store):
    many = {"pack_id": {"$in": [f"p{i}" for i in range(40)]}}
    return [[(r["id"], r["distance"], r["document"], r["metadata"]) for r in store.query(f"물음 {i}", 10, where)]
            for i in range(4) for where in (None, many, {"pack_id": "p3"})]


@pytest.mark.parametrize("ann", ["", "binary"])
def test_the_answers_do_not_change(tmp_path, monkeypatch, ann):
    old = _old_file(tmp_path / "old.db", monkeypatch, ann=ann)
    fresh = _open(tmp_path / "new.db", ann=ann)
    for store in (old, fresh):
        _fill(store, 300)
    want = _answers(old)
    assert all(len(found) for found in want) and _answers(fresh) == want
    old.close()
    fresh.close()
    _convert(tmp_path / "old.db")
    assert mode(tmp_path / "old.db") == INCREMENTAL
    converted = _open(tmp_path / "old.db", ann=ann)
    assert _answers(converted) == want
    converted.close()


DIM = 256  # 묶음 하나가 1MB다.


def _read_kb(store, node_id) -> float:
    """후보 하나의 정확한 거리를 다시 셀 때 파일에서 읽은 양."""
    count = lambda: int(IO.read_text().split("rchar: ")[1].split()[0])  # noqa: E731
    query = [1.0] + [0.0] * (DIM - 1)
    store._conn.execute("PRAGMA cache_size=-64")
    store._conn.execute("PRAGMA mmap_size=0")
    store._ann_refine_exact(query, ["n1"])
    before = count()
    assert [row["id"] for row in store._ann_refine_exact(query, [node_id])] == [node_id]
    return (count() - before) / 1024


@pytest.mark.skipif(not IO.exists(), reason="the read count comes from /proc")
def test_the_exact_step_reads_the_same_amount_at_every_place_of_a_chunk(tmp_path, monkeypatch):
    path = tmp_path / "vectors.db"
    store, fresh = _old_file(path, monkeypatch, dim=DIM, ann="binary"), _open(tmp_path / "new.db", DIM, ann="binary")
    # 묶음은 팩마다 하나씩이므로 한 팩에 넣는다.
    vectors = np.random.default_rng(7).standard_normal((CHUNK, DIM)).astype("f4").tolist()
    for made in (store, fresh):
        made.upsert_precomputed(["글"] * CHUNK, [{"pack_id": "p"}] * CHUNK, [f"n{i}" for i in range(CHUNK)], vectors)
    places = [f"n{i}" for i in (10, 500, 1000)]
    first, middle, last = [_read_kb(store, key) for key in places]
    assert last > middle + 300 > first + 600  # 대조: 설정이 없으면 앞의 쪽을 모두 읽는다.
    store.close()
    _convert(path)
    for made in (fresh, _open(path, DIM, ann="binary")):
        assert max(_read_kb(made, key) for key in places) < 200
        made.close()
