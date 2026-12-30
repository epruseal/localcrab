"""#1494: 빈 벡터 표의 차원은 정해진 것이 아니다. 첫 벡터를 쓸 때 ``EMBED_DIM``으로 정한다."""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import closing

import pytest

from opencrab.stores.sqlite_vec_store import SqliteVecStore, VectorTableMismatchError, _declared_dim
from tests._version_env import PACK
from tests.test_issue1165_vector_slot import full, slots, sync
from tests.test_issue932_http_shutdown import _five_files, _Served, embedding  # noqa: F401
from tests.test_prepared_load import world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _node

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
RIGHT, WRONG = 8, 4


# ---------------------------------------------------------------------------
# 실제 명령
# ---------------------------------------------------------------------------


class _Install:
    def __init__(self, tmp_path, server, layout):
        self.tmp, self.server, self.layout = tmp_path, server, layout
        if layout == "five":
            self.data, self.secret = _five_files(tmp_path)
        else:
            self.data, self.secret = tmp_path / "data", ""
            out = self.run("init")
            assert out.returncode == 0, out.stderr
            self.secret = re.search(r"[\w-]{24,}", out.stdout.partition("save it now")[2]).group()

    def env(self, dim):
        dropped = ("OPENCRAB_", "LOCAL_", "MCP_", "OPENAI_", "EMBED", "VECTOR_", "SINGLE_", "WRITE_LOCK", "STORAGE_")
        return {**{k: v for k, v in os.environ.items() if not k.startswith(dropped)},
                "HOME": str(self.tmp), "LOCALCRAB_ENV_FILE": os.devnull, "STORAGE_MODE": "sqlite",
                "LOCAL_DATA_DIR": str(self.data), "EMBEDDING_BACKEND": "openai", "EMBED_DIM": str(dim),
                "OPENAI_API_BASE": f"http://127.0.0.1:{self.server.server_port}/v1", "COLUMNS": "200"}

    def run(self, *args, dim=RIGHT, **env):
        return subprocess.run([sys.executable, "-m", "opencrab.cli", *args], capture_output=True, text=True,
                              cwd=self.tmp, env={**self.env(dim), **env}, timeout=120)

    def ingest(self, dim=RIGHT, name="note", **env):
        path = self.tmp / f"{name}.md"
        path.write_text(f"{name} 여과기를 청소한다.\n", encoding="utf-8")
        return self.run("ingest", str(path), dim=dim, **env)

    def declared(self):
        with closing(sqlite3.connect(self.data / ("single.db" if self.layout == "single" else "vectors.db"))) as conn:
            row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'vectors_kure'").fetchone()
            rows = conn.execute("SELECT count(*) FROM vectors_kure_rowids").fetchone()[0] if row else 0
        return _declared_dim(row[0]) if row else None, rows


    def content(self):
        """노드, 원문, 벡터의 모든 행."""
        found = {}
        for name, file, sql in (
            ("nodes", "graph.db", "SELECT * FROM graph_nodes ORDER BY node_id"),
            ("sources", "doc_store.db", "SELECT source_id, text, metadata FROM doc_sources ORDER BY source_id"),
            ("vectors", "vectors.db", "SELECT id, value00 FROM vectors_kure_rowids JOIN vectors_kure_auxiliary USING (rowid) ORDER BY id"),
        ):
            with closing(sqlite3.connect(self.data / ("single.db" if self.layout == "single" else file))) as conn:
                found[name] = conn.execute(sql).fetchall()
        return found


@pytest.fixture(params=["five", "single"])
def install(request, tmp_path, embedding):  # noqa: F811
    embedding.dim = RIGHT
    return _Install(tmp_path, embedding, request.param)


@pytest.mark.parametrize("command", [
    ("status",), ("query", "여과기"), ("packs", "register", "sample", "--apply"),
    ("packs", "repair-registry", "--older-than", "1", "--apply"),
    ("packs", "move-nodes", "--from", "a", "--to", "b", "--node-id", "n", "--apply",
     "--manifest", "moved.json", "--backup-to", "backup.db"),  # 단일 파일에만 있는 명령이다.
], ids=lambda value: "-".join(value[:2]))
def test_a_command_before_the_first_vector_does_not_decide_the_dimension(install, command):
    install.run(*command, dim=WRONG)
    if command[1:2] != ("move-nodes",) or install.layout == "single":
        assert install.declared() == (WRONG, 0)  # 명령이 저장소를 열었다.
    status = install.run("status")
    assert "UNAVAILABLE" not in status.stdout, status.stdout + status.stderr
    out = install.ingest()
    assert out.returncode == 0, out.stdout + out.stderr
    dim, rows = install.declared()
    assert dim == RIGHT and rows > 0
    refused = install.run("status", dim=WRONG)
    assert "UNAVAILABLE" in refused.stdout
    assert install.ingest(dim=WRONG, name="other").returncode != 0 and install.declared() == (dim, rows)


@pytest.mark.parametrize("install", ["five"], indirect=True)
def test_separate_files_with_an_empty_table_can_be_imported_with_the_corrected_dimension(install):
    install.run("status", dim=WRONG)
    assert install.declared() == (WRONG, 0)
    out = install.run("storage", "import", "--apply")
    assert out.returncode == 0, out.stdout + out.stderr
    install.layout = "single"
    assert install.declared() == (WRONG, 0)  # 가져오기는 표를 그대로 옮긴다.
    status = install.run("status")
    assert status.returncode == 0 and "UNAVAILABLE" not in status.stdout, status.stdout + status.stderr
    out = install.ingest()
    assert out.returncode == 0, out.stdout + out.stderr
    assert install.declared()[0] == RIGHT and install.declared()[1] > 0
    found = install.run("query", "여과기")
    assert found.returncode == 0 and "note" in found.stdout and "vector" in found.stdout, found.stdout + found.stderr


def test_a_server_that_opened_the_table_before_refuses_after_the_change(install):
    """앞의 차원으로 떠 있는 서버는 바뀐 표에서 틀린 답을 내지 않는다. 쓰기는 아무것도 남기지 않고 거부한다."""
    install.server.dim = WRONG
    server = _Served(install.tmp, install.server, install.data, install.secret)
    try:
        def call(name, **arguments):
            status, body = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": arguments}})
            assert status == 200
            return str(body)
        assert "vector" not in str(call("ontology_query", question="여과기")).partition("warnings")[2]
        assert install.declared()[1] == 0
        install.server.dim = RIGHT
        out = install.ingest()
        assert out.returncode == 0, out.stdout + out.stderr
        before = install.content()
        assert install.declared()[0] == RIGHT and all(before.values())
        [(source, _text, metadata)] = before["sources"]
        install.server.dim = WRONG
        answer = call("ontology_query", question="여과기")
        assert "vector" in answer.partition("warnings")[2], answer
        for name, arguments in (
            ("ontology_add_node", {"space": "resource", "node_type": "Document", "node_id": "n1",
                                   "properties": {"title": "새 노드"}}),
            ("pack_ingest", {"pack_id": json.loads(metadata)["pack_id"], "source_id": source, "text": "바꾼 글", "text_as_node": False}),
        ):
            written = call(name, **arguments)
            assert "rror" in written and "pack not found" not in written, written
            assert install.content() == before, written
    finally:
        server.close()


@pytest.mark.parametrize(("before", "after"), [("", "binary"), ("binary", "")], ids=["binary-added", "binary-removed"])
def test_a_server_writes_after_another_process_made_the_table_with_other_columns(install, before, after):
    """표를 다시 만들면 이진 근사의 열도 생기거나 없어진다. 먼저 떠 있던 서버의 첫 쓰기가 거부되지 않는다."""
    install.run("status", dim=WRONG, VECTOR_ANN=before)
    assert install.declared() == (WRONG, 0)
    server = _Served(install.tmp, install.server, install.data, install.secret, VECTOR_ANN=after)
    try:
        def add(node_id):
            status, body = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "ontology_add_node", "arguments": {
                    "space": "resource", "node_type": "Document", "node_id": node_id,
                    "properties": {"title": "새 노드"}}}})
            assert status == 200
            return str(body)
        status, _ = server.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "ontology_query", "arguments": {"question": "여과기"}}})
        assert status == 200 and install.declared() == (WRONG, 0)  # 서버가 앞의 표를 열었다.
        out = install.ingest(VECTOR_ANN=after)
        assert out.returncode == 0, out.stdout + out.stderr
        dim, rows = install.declared()
        written = add("n1")
        assert dim == RIGHT and install.declared() == (RIGHT, rows + 1), written
    finally:
        server.close()


# ---------------------------------------------------------------------------
# 저장소
# ---------------------------------------------------------------------------


def _vector(dim):
    return lambda texts: [[1.0] + [float(len(t))] + [0.0] * (dim - 2) for t in texts]


@pytest.fixture(params=["sqlite", "binary", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))])
def opened(request, tmp_path):
    """같은 표를 정한 차원으로 여는 함수."""
    stores, table = [], f"t1494_{uuid.uuid4().hex[:10]}"

    def make(dim):
        if request.param == "pg":
            from opencrab.stores.pg_vector_store import PgVectorStore

            store = PgVectorStore(PG_URL, _vector(dim), dim=dim, collection_name=table)
        else:
            store = SqliteVecStore(str(tmp_path / "v.db"), _vector(dim), dim, table, guard_existing_table=True,
                                   ann="binary" if request.param == "binary" else "")
        stores.append(store)
        assert store.available
        return store
    def declared():
        """표에 적힌 차원. 다른 연결로 읽는다."""
        if request.param == "pg":
            from sqlalchemy import create_engine, text

            engine = create_engine(PG_URL)
            try:
                with engine.connect() as conn:
                    return conn.execute(text("SELECT atttypmod FROM pg_attribute WHERE attrelid = to_regclass(:t)"
                                             " AND attname = 'embedding'"), {"t": table}).scalar_one()
            finally:
                engine.dispose()
        with closing(sqlite3.connect(tmp_path / "v.db")) as conn:
            return _declared_dim(conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0])

    make.declared = declared
    yield make
    for store in stores:
        store.close()
    if request.param == "pg":
        from sqlalchemy import create_engine, text

        engine = create_engine(PG_URL)
        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        engine.dispose()


def _add(store, name="a"):
    return store.upsert_texts([name], [{"pack_id": "p", "space": "resource"}], [name])


def _import(store, name="a"):
    return store.import_vectors([{"id": name, "embedding": _vector(store._dim)([name])[0], "document": name,
                                  "metadata": {"pack_id": "p"}}], pack_id="p")


@pytest.mark.parametrize("write", [_add, _import, lambda store: store.add_texts(["a"], [{"pack_id": "p"}], ["a"])],
                         ids=["upsert", "import", "add"])
def test_the_first_vector_decides(opened, write):
    opened(16)
    store = opened(8)
    assert store.query("a") == [] and store.count() == 0 and store.get_by_id("a") is None
    assert store.delete(["a"]) == 0 and store.export_pack_vectors("p") == [] and not store.has_pack_rows("p")
    assert store.distances_of(_vector(8)(["a"])[0], ["a"], ["p"]) == []
    write(store)
    assert [hit["id"] for hit in store.query("a")] == ["a"] and store.count() == 1
    assert len(store.export_pack_vectors("p")[0]["embedding"]) == 8
    _add(store, "bb")
    assert not store._dim_open  # 정해진 뒤에는 검색마다 표의 정의를 다시 읽지 않는다.
    assert {hit["id"] for hit in opened(8).query("a")} == {"a", "bb"}
    with pytest.raises(VectorTableMismatchError) as caught:
        opened(16)
    assert caught.value.reason == "dim"


def test_an_open_or_a_read_does_not_change_the_table(opened):
    right = opened(8)
    wrong = opened(16)
    assert wrong.query("a") == [] and wrong.delete(["a"]) == 0
    assert wrong.upsert_precomputed([], [], [], []) == [] and wrong.upsert_texts([]) == []
    assert opened.declared() == 8
    _add(right)
    assert [hit["id"] for hit in right.query("a")] == ["a"]
    with pytest.raises(Exception):  # noqa: B017 -- 저장소마다 형이 다르다.
        wrong.query("a")
    with pytest.raises(VectorTableMismatchError):
        _add(wrong, "b")
    assert right.count() == 1 and [hit["id"] for hit in right.query("a")] == ["a"]


def test_a_store_with_the_old_dimension_refuses_after_the_change(opened):
    old = opened(16)
    assert old.query("a") == []
    _add(opened(8))
    for call in (lambda: old.query("a"), lambda: _add(old, "b")):
        with pytest.raises(Exception):  # noqa: B017
            call()
    assert opened(8).count() == 1


def test_two_stores_with_the_same_new_dimension_share_the_change(opened):
    opened(16)
    one, two = opened(8), opened(8)
    _add(one)
    assert [hit["id"] for hit in two.query("a")] == ["a"]
    _add(two, "bb")
    assert one.count() == two.count() == 2


def test_two_first_writers_at_the_same_time(opened):
    opened(16)
    stores, failed, ready = [opened(8) for _ in range(4)], [], threading.Barrier(4)

    def write(store, name):
        ready.wait(30)
        try:
            _add(store, name)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
    threads = [threading.Thread(target=write, args=(store, f"n{i}")) for i, store in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not failed and opened(8).count() == 4


def test_the_second_first_writer_waits_for_the_first(opened, monkeypatch):
    """하나가 빈 표를 확인한 바로 뒤에 다른 하나가 쓴다. 잠금이 없으면 벡터를 잃거나 교착한다."""
    opened(16)
    one, two, failed = opened(8), opened(8), []
    check = one._awaits_dimension

    def write():
        try:
            _add(two, "bb")
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
    other = threading.Thread(target=write)

    def check_then_let_the_other_write(conn):
        found = check(conn)
        if other.ident is None:
            other.start()
            other.join(1)
        return found
    monkeypatch.setattr(one, "_awaits_dimension", check_then_let_the_other_write)
    _add(one)
    other.join(60)
    assert not failed and opened(8).count() == 2


def test_two_first_writers_with_two_dimensions(opened):
    """먼저 쓴 쪽의 차원이 남는다. 다른 쪽은 거부되고 행을 남기지 않는다."""
    opened(16)
    stores, failed, ready = {8: opened(8), 24: opened(24)}, [], threading.Barrier(2)

    def write(dim):
        ready.wait(30)
        try:
            _add(stores[dim], f"n{dim}")
        except Exception:  # noqa: BLE001
            failed.append(dim)
    threads = [threading.Thread(target=write, args=(dim,)) for dim in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    [loser] = failed
    winner = 32 - loser
    assert opened.declared() == winner and opened(winner).count() == 1


def test_a_failed_first_write_leaves_the_table(opened):
    opened(16)
    store = opened(8)
    with pytest.raises(Exception):  # noqa: B017 -- 같은 id 둘
        store.add_texts(["a", "a"], [{"pack_id": "p"}] * 2, ["a", "a"])
    assert opened.declared() == 16 and store.count() == 0
    assert store.query("a") == []
    _add(store)
    assert [hit["id"] for hit in store.query("a")] == ["a"]


def test_a_table_whose_vectors_are_all_deleted_is_empty_again(opened):
    old = opened(16)
    _add(old)
    with pytest.raises(VectorTableMismatchError):
        opened(8)
    assert old.delete(["a"]) == 1
    store = opened(8)
    assert store.query("a") == []  # 색인에는 지운 벡터가 아직 남아 있을 수 있다.
    _add(store, "bb")
    assert [hit["id"] for hit in opened(8).query("a")] == ["bb"]


def test_a_cache_of_the_old_table_is_not_used_for_the_new_one(tmp_path, monkeypatch):
    """행 번호가 다시 1부터 시작하면, 떠 있는 프로세스의 캐시가 새 행을 옛 행으로 본다."""
    monkeypatch.setattr(SqliteVecStore, "_ANN_FILE_MIN_ROWS", 1)
    made = []

    def store(dim):
        made.append(SqliteVecStore(str(tmp_path / "v.db"), _vector(dim), dim, "t", guard_existing_table=True, ann="binary"))
        return made[-1]
    old = store(8)
    names = ["a", "bb", "ccc"]
    for name in names:
        _add(old, name)
    assert len(old.query("a")) == 3
    other = store(8)
    assert other.delete(names) == 3
    middle = store(16)
    _add(middle, "m")
    assert middle.delete(["m"]) == 1
    last = store(8)
    for name in ("dddd", "eeeee", "ffffff"):
        _add(last, name)
    for reader in (old, store(8)):  # 떠 있던 프로세스와, 캐시 파일을 읽는 새 프로세스
        assert {hit["id"] for hit in reader.query("a")} == {"dddd", "eeeee", "ffffff"}
    for each in made:
        each.close()


@pytest.mark.parametrize(("before", "after"), [("", "binary"), ("binary", "")], ids=["binary-added", "binary-removed"])
def test_a_first_write_at_any_moment_of_a_read(tmp_path, before, after):
    """검색이나 열기의 문장마다 그 앞에 다른 연결의 첫 쓰기를 넣는다. 어느 때에도 거부되지 않고 뒤의 쓰기가 남는다."""
    def store(path, dim, ann):
        return SqliteVecStore(str(path), _vector(dim), dim, "t", guard_existing_table=True, ann=ann)
    for step in range(200):
        path = tmp_path / f"{step}.db"
        store(path, 16, before).close()
        reader, writer, seen = store(path, 8, after), store(path, 8, after), []

        def first_write(_sql, seen=seen, step=step, writer=writer):
            seen.append(1)
            if len(seen) == step + 1:
                _add(writer)
        reader._conn.set_trace_callback(first_write)
        assert reader.query("a") in ([], writer.query("a"))
        reader._check_existing_table(reader._conn)
        reader._conn.set_trace_callback(None)
        if len(seen) <= step:
            break
        _add(reader, "bb")
        assert {hit["id"] for hit in reader.query("a")} == {"a", "bb"}
        reader.close()
        writer.close()
    assert 3 < step < 199
    reader.close()
    writer.close()


def test_a_search_on_another_thread_during_the_first_write(tmp_path, monkeypatch):
    SqliteVecStore(str(tmp_path / "v.db"), _vector(16), 16, "t", guard_existing_table=True).close()
    store = SqliteVecStore(str(tmp_path / "v.db"), _vector(8), 8, "t", guard_existing_table=True, ann="binary")
    owners, answers = store._slot_owners, []

    def search_first(*args):
        thread = threading.Thread(target=lambda: answers.append(store.query("a")))
        thread.start()
        thread.join(30)
        return owners(*args)
    monkeypatch.setattr(store, "_slot_owners", search_first)
    _add(store)
    assert answers == [[]] and [hit["id"] for hit in store.query("a")] == ["a"]
    store.close()


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
def test_a_first_write_between_the_two_reads_of_the_check(monkeypatch):
    """정의를 읽은 뒤 행을 보기 앞에 다른 연결이 첫 벡터를 쓴다. 올바른 차원의 검색은 거부되지 않는다."""
    from sqlalchemy import create_engine, text

    from opencrab.stores import pg_vector_store as module

    table, check, engine = f"t1494_{uuid.uuid4().hex[:10]}", module.check_vector_table, create_engine(PG_URL)

    def store(dim):
        return module.PgVectorStore(engine, _vector(dim), dim=dim, collection_name=table)
    try:
        assert store(16).available
        reader, writer, wrote = store(8), store(8), []

        def check_then_write(conn, *args):
            try:
                check(conn, *args)
            finally:
                if not wrote:
                    wrote.append(1)
                    _add(writer)
        monkeypatch.setattr(module, "check_vector_table", check_then_write)
        assert [hit["id"] for hit in reader.query("a")] == ["a"]
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        engine.dispose()


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
def test_a_first_dimension_past_the_limit_of_the_index_can_be_corrected():
    """HNSW는 2000차원까지다. 표만 남고 색인이 실패한 뒤에도 고친 값으로 열린다."""
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_vector_store import PgVectorStore

    table = f"t1494_{uuid.uuid4().hex[:10]}"
    engine = create_engine(PG_URL)
    try:
        assert not PgVectorStore(engine, _vector(3072), dim=3072, collection_name=table).available
        store = PgVectorStore(engine, _vector(8), dim=8, collection_name=table)
        assert store.available and store.query("a") == []
        _add(store)
        assert [hit["id"] for hit in store.query("a")] == ["a"]
        with engine.connect() as conn:
            assert conn.execute(text("SELECT to_regclass(:name)"), {"name": f"{table}_hnsw_idx"}).scalar_one()
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        engine.dispose()


def test_a_unit_of_work_changes_the_table_once_and_takes_it_back(tmp_path, monkeypatch):
    """단일 파일의 쓰기 단위 안에서 두 번 쓰고, 단위가 되돌아가면 표도 되돌아간다."""
    from opencrab.stores.sql_store import shared_write_unit
    from tests._version_env import DIM, VersionEnv

    env = VersionEnv(tmp_path / "single", monkeypatch)
    store = SqliteVecStore(str(env.path), _vector(8), 8, env.vec._table, shared=env.shared, guard_existing_table=True)

    def declared():
        with closing(sqlite3.connect(env.path)) as conn:
            return _declared_dim(conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (store._table,)).fetchone()[0])

    def write(fail):
        with shared_write_unit(env.sql):
            env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
            env.shared._uow.requested_pack = PACK
            for name in ("a", "bb"):
                store.upsert_texts([name], [{"pack_id": PACK}], [name])
            assert store.count() == 2
            if fail:
                raise RuntimeError("뒤의 쓰기가 실패했다")
    try:
        assert declared() == DIM != 8
        with pytest.raises(RuntimeError, match="뒤의"):
            write(True)
        assert declared() == DIM and store.count() == 0 and store.query("a") == []
        write(False)
        assert declared() == 8 and {hit["id"] for hit in store.query("a")} == {"a", "bb"}
    finally:
        store.close()
        env.close()


def test_the_layout_check_accepts_the_table_that_another_process_made_again(tmp_path, monkeypatch):
    """적재는 쓰기 앞에 표의 정의를 견준다. 첫 벡터 앞에도, 다른 프로세스가 열을 바꾼 뒤에도 거부하지 않는다."""
    from opencrab.stores.sql_store import shared_write_unit
    from tests._version_env import VersionEnv

    first = VersionEnv(tmp_path / "single", monkeypatch)
    second = copy.copy(first)
    second.open()  # 같은 파일을 따로 연 두 번째 프로세스에 해당한다.
    stores = [SqliteVecStore(str(env.path), _vector(8), 8, env.vec._table, shared=env.shared,
                             guard_existing_table=True, ann="binary") for env in (first, second)]
    try:
        assert not any(store._has_bit_column for store in stores)
        def load(env, store, name, fail=False):
            with shared_write_unit(env.sql):
                env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=store)
                env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
                env.shared._uow.requested_pack = PACK
                store.upsert_texts([name], [{"pack_id": PACK}], [name])
                if fail:
                    raise RuntimeError("뒤의 쓰기가 실패했다")
        with pytest.raises(RuntimeError, match="뒤의"):
            load(first, stores[0], "a", fail=True)
        load(first, stores[0], "a")  # 되돌아간 표에는 다시 앞의 열이 있다.
        load(second, stores[1], "bb")
        for store in stores:
            assert store._has_bit_column and {hit["id"] for hit in store.query("a")} == {"a", "bb"}
    finally:
        for store in stores:
            store.close()
        second.close()
        first.close()


@pytest.mark.parametrize("world", ["five", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))], indirect=True)
def test_a_store_that_cannot_write_refuses_before_the_graph_changes(world):  # noqa: F811
    """저장소마다 커밋하는 배치에서, 표가 빈 때에 연 저장소의 차원이 졌으면 노드와 원문도 바꾸지 않는다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.source_writer import write_source

    loads = world()
    dep = loads.dep
    if dep.mode == "pg":
        from opencrab.stores.pg_vector_store import PgVectorStore

        old = PgVectorStore(dep.vec._engine, _vector(16), dim=16, collection_name=dep.vec._table)
    else:
        old = SqliteVecStore(dep.vec._db_path, _vector(16), 16, dep.vec._table, guard_existing_table=True)
    assert old._dim_open
    assert full(loads, [_node("n1")], [_chunk(1)]) == ((1, 0, 0), (1, 0))

    def state():
        return slots(loads), dep.graph.get_node_by_id("n1"), dep.docs.get_source("c1"), dep.docs.get_node_doc("resource", "n1")
    before, builder = state(), OntologyBuilder(dep.graph, dep.docs, dep.sql, vec=old)
    assert set(before[0]) == {"n1", "c1"}
    with principal_scope(dep.principal):
        with pytest.raises(VectorTableMismatchError):
            builder.update_node_properties("n1", {"label": "바꾼 이름"}, None)
        with pytest.raises(VectorTableMismatchError):
            write_source(dep.sql, dep.hybrid, dep.docs, old, graph=dep.graph, text="바꾼 글", source_id="c1", pack_id=PACK)
    assert state() == before
    if dep.mode == "five":  # 묶음 적재는 행마다 실패로 세고 끝난다.
        right, dep.vec, dep.builder = dep.vec, old, builder
        by_node, by_chunk = loads([_node("n1", label="바꾼 이름")], [_chunk(1, "바꾼 글")], prepared=False)
        assert by_node[4] == by_chunk[4] == 1 and state() == before
        dep.vec = right  # 원문을 지운 뒤 노드의 칸을 다시 쓰는 자리도 실패로 센다.
        full(loads, [_node("n1"), _node("c1")], [_chunk(i) for i in range(1, 9)])
        dep.vec = old
        sync(loads, [_node("n1"), _node("c1")], [_chunk(i) for i in range(2, 9)])
        assert dep.docs.get_source("c1") is None and dep.graph.get_node_by_id("c1")
        dep.vec = right
    old.close()
