"""#1219: 이미 열린 SQLite 파일을 SQLite 밖에서 닫지 않는다.

한 프로세스가 파일의 기술자를 하나라도 닫으면, 그 프로세스의 SQLite 연결이 쥔 ``fcntl`` 잠금이 모두 풀린다.
그 뒤 다른 프로세스가 파일을 닫으면 쓰고 있는 WAL을 지우고, 성공한 저장이 없어진다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from opencrab.stores import _single_file
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore

pytestmark = pytest.mark.skipif(not os.path.exists("/proc/locks"), reason="/proc/locks가 있어야 잠금을 본다")

_REPO = Path(__file__).resolve().parent.parent
_READ_AND_CLOSE = (
    "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
    "c.execute('SELECT count(*) FROM sqlite_master').fetchone(); c.close()"
)
_SAVE_TEN = """
import sys
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
store = LocalSQLDocStore(sys.argv[1])
for n in range(10):
    store.upsert_source(f"other-{n}", "beta", {"pack_id": "p"})
store.close()
"""


def _locks(path) -> list[tuple[str, ...]]:
    """이 프로세스가 ``path``에 쥔 잠금.

    읽는 동안 다른 프로세스의 잠금이 바뀌면 같은 줄이 두 번 나올 수 있어 겹친 줄을 하나로 본다.
    """
    end, me = f":{os.stat(path).st_ino}", str(os.getpid())
    rows = [line.split() for line in Path("/proc/locks").read_text().splitlines()]
    return sorted({(*row[1:4], *row[6:]) for row in rows if row[4] == me and row[5].endswith(end)})


def _holds(path) -> list[int]:
    """이 프로세스가 ``path``에 연 기술자."""
    want, found = os.stat(path), []
    for name in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            have = os.fstat(int(name))
            if (have.st_dev, have.st_ino) == (want.st_dev, want.st_ino):
                found.append(int(name))
    return found


def _run(code: str, path) -> None:
    subprocess.run([sys.executable, "-B", "-c", code, str(path)], check=True, cwd=_REPO, timeout=60,
                   env={**os.environ, "PYTHONPATH": str(_REPO)})


def _doc(path):
    store = LocalSQLDocStore(str(path))
    return store, lambda key: store.upsert_source(key, "alpha", {"pack_id": "p"})


def _graph(path):
    store = LocalGraphStore(str(path))
    return store, lambda key: store.upsert_node("Entity", key, {"name": key, "pack_id": "p"}, "concept")


def _vector(path):
    pytest.importorskip("sqlite_vec")
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    store = SqliteVecStore(str(path), embedding_function=lambda texts: [[1.0, 0.0, 0.0, 0.0] for _ in texts], dim=4)
    return store, lambda key: store.upsert_texts([key], [{"pack_id": "p"}], [key])


_KINDS = {
    "doc": (_doc, "SELECT count(*) FROM doc_sources WHERE source_id=?"),
    "graph": (_graph, "SELECT count(*) FROM graph_nodes WHERE node_id=?"),
    "vector": (_vector, "SELECT count(*) FROM vectors_kure_rowids WHERE id=?"),
}


@pytest.mark.parametrize("kind", _KINDS)
def test_a_second_store_keeps_the_locks_of_the_first(tmp_path, kind):
    make, count = _KINDS[kind]
    path = tmp_path / "store.db"
    first, save = make(path)
    save("before")
    held = _locks(path)
    assert held, "첫 저장소가 잠금을 쥐고 있어야 견줄 수 있다"

    second, _ = make(path)
    assert [lock for lock in held if lock not in _locks(path)] == []

    _run(_READ_AND_CLOSE, path)
    assert os.path.exists(f"{path}-wal")
    save("after")
    with contextlib.closing(sqlite3.connect(path)) as fresh:
        assert [fresh.execute(count, (key,)).fetchone()[0] for key in ("before", "after")] == [1, 1]
    second.close()
    first.close()


def test_a_second_sql_store_keeps_the_lock_of_a_reader(tmp_path):
    """SQL 저장소의 파일은 롤백 저널이다. 읽는 도중에만 잠금이 있다."""
    path = tmp_path / "billing.db"
    first = SQLStore(f"sqlite:///{path}")
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
        held = _locks(path)
        assert held
        second = SQLStore(f"sqlite:///{path}")
        assert second.available
        assert _locks(path) == held
    second.close()
    first.close()


def test_saves_of_two_processes_all_stay(tmp_path):
    path = tmp_path / "doc.db"
    first, save = _doc(path)
    save("before")
    second, _ = _doc(path)
    _run(_READ_AND_CLOSE, path)
    for n in range(10):
        save(f"mine-{n}")
    _run(_SAVE_TEN, path)
    second.close()
    first.close()
    with contextlib.closing(sqlite3.connect(path)) as conn:
        ids = {row[0] for row in conn.execute("SELECT source_id FROM doc_sources")}
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert ids == {"before", *(f"{who}-{n}" for who in ("mine", "other") for n in range(10))}


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_reading_the_header_of_a_locked_file_keeps_the_locks(tmp_path, monkeypatch, mode):
    """잠겨서 헤더까지 읽는 경우다. 몇 번을 읽어도 기술자가 늘지 않는다."""
    monkeypatch.setattr(_single_file, "_UNMANAGED_CHECK_TIMEOUT", 0.05)
    monkeypatch.setattr(_single_file, "_UNMANAGED_WAL_WAIT", 0.05)
    path = tmp_path / "locked.db"
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute(f"PRAGMA journal_mode={mode}")
        holder.execute("CREATE TABLE t(x)")
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("INSERT INTO t VALUES (1)")
        held, opened = _locks(path), []
        assert held
        for _ in range(3):
            refusal = _single_file.unmanaged_open_refusal(str(path))
            assert (refusal is None) == (mode == "delete"), refusal
            assert _locks(path) == held
            opened.append(_holds(path))
        # SQLite도 잠긴 파일의 기술자를 닫지 않고 다시 쓴다. 그래서 개수가 아니라 늘지 않는 것을 본다.
        assert opened[0] == opened[1] == opened[2]


def test_an_unlocked_file_is_not_opened_outside_sqlite(tmp_path):
    path = tmp_path / "plain.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t(x)")
    _single_file.reject_unmanaged_single_file(str(path))
    assert _holds(path) == []


def test_a_replaced_file_gets_its_own_header(tmp_path):
    """기술자를 경로로 찾으면 바뀐 파일을 옛 헤더로 판정한다."""
    path, other = tmp_path / "a.db", tmp_path / "b.db"
    for target, mode in ((path, "delete"), (other, "wal")):
        with contextlib.closing(sqlite3.connect(target)) as conn:
            conn.execute(f"PRAGMA journal_mode={mode}")
            conn.execute("CREATE TABLE t(x)")
    assert _single_file._journal_kind(str(path)) == "rollback"
    os.replace(other, path)
    assert _single_file._journal_kind(str(path)) == "wal"


def test_the_backfill_digest_reads_the_files_before_it_opens_them(tmp_path, monkeypatch):
    from scripts import backfill_space as bf

    order: list[str] = []
    monkeypatch.setattr(bf, "file_sha256", lambda path: order.append("hash") or "x")

    def stop(*_args, **_kwargs):
        order.append("open")
        raise RuntimeError("stop")

    monkeypatch.setattr(bf, "_open", stop)
    with pytest.raises(RuntimeError, match="stop"):
        bf._logical_snapshot(bf.Paths(tmp_path, "vectors.db", "c"))
    assert order == ["hash", "hash", "hash", "open"]


def test_a_paced_copy_closes_its_connection_first(tmp_path, monkeypatch):
    """나눠 fsync하는 기술자를 닫을 때, 같은 사본을 연 다른 기술자가 없다."""
    from opencrab.stores import backup as bk

    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    with contextlib.closing(sqlite3.connect(src)) as conn:
        conn.execute("CREATE TABLE t(x)")
    left: list[int] = []
    real_close = os.close

    def close(fd: int) -> None:
        if dst.exists() and os.fstat(fd).st_ino == dst.stat().st_ino:
            left.append(len(_holds(dst)))
        real_close(fd)

    monkeypatch.setattr(bk.os, "close", close)
    bk.backup_sqlite(src, dst, deadline=time.monotonic() + 30, flush_every=4096)
    assert left == [1, 1], "빈 파일을 만든 기술자와 fsync 기술자가 저마다 홀로 닫힌다"
