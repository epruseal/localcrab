"""단일 SQLite의 저장소 형태 확인은 한 번 통과하면 스키마 판 번호가 바뀔 때까지 다시 하지 않는다 (#1077).

- 형태가 그대로면 두 번째 쓰기부터 DDL을 토큰으로 나누지 않는다.
- 다른 프로세스의 DDL, 임시 객체, 되돌린 DDL 뒤의 같은 번호, 새 연결은 모두 다시 확인한다.
- 스키마 판 번호에 나타나지 않는 행은 쓸 때마다 확인한다.

합성 자료만 쓴다.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest

from opencrab.stores import _single_file as single_file
from opencrab.stores._single_file import (
    PackStateChangedError,
    PackWriteRejectedError,
    SharedSqliteFile,
)
from opencrab.versions import schema as vschema
from tests._version_env import PACK, VersionEnv
from tests.test_load_receipts import _Load, _open
from tests.test_single_incremental_load import _edge, _node

ROGUE = "CREATE TRIGGER rogue AFTER INSERT ON main.graph_nodes BEGIN SELECT 1; END"
ROGUE_TEMP = ROGUE.replace("TRIGGER", "TEMP TRIGGER")


def _warm(env):
    """형태를 기억한 상태로 만든다. 첫 쓰기가 엣지 색인을 만들므로 두 번째 쓰기가 통과한 형태를 기억한다."""
    env.seed_node("w0")
    env.seed_node("w1")
    assert env.shared.local.known_shape[:2] == (env.conn, _version(env))


@pytest.fixture(params=[True, False], ids=["versions", "no-versions"])
def env(request, tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch, install=request.param)
    _warm(e)
    yield e
    e.close()


@pytest.fixture
def versioned(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    _warm(e)
    yield e
    e.close()


@pytest.fixture
def checks(monkeypatch):
    """형태 전체 확인과 DDL 토큰 나누기를 부른 횟수."""
    calls = {"shape": 0, "tokens": 0}

    def count(owner, name, key):
        real = getattr(owner, name)

        def counted(*args, **kwargs):
            calls[key] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, counted)

    count(SharedSqliteFile, "_protected_names", "shape")
    count(single_file, "_schema_tokens", "tokens")
    return calls


def _other_process(path, sql):
    code = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute(sys.argv[2]); c.commit(); c.close()"
    subprocess.run([sys.executable, "-c", code, str(path), sql], check=True, timeout=60)


def _version(env):
    return single_file._schema_version(env.conn)


def _refused(env, node_id, match):
    with pytest.raises(PackWriteRejectedError, match=match):
        env.seed_node(node_id)
    assert not env.conn.in_transaction
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = ?", (node_id,)) == 0


# ───────────────────── 다시 확인하지 않는다 ─────────────────────


def test_later_writes_do_not_tokenize_the_schema(env, checks):
    for i in range(4):
        env.seed_node(f"n{i}")
    assert checks == {"shape": 0, "tokens": 0}
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id IN ('n0', 'n1', 'n2', 'n3')") == 4
    # 형태가 바뀌면 한 번만 다시 확인한다.
    _other_process(env.path, "CREATE TABLE spare (x)")
    env.seed_node("n4")
    env.seed_node("n5")
    assert checks["shape"] == 1 and checks["tokens"] > 0


def test_a_loader_checks_the_shape_once_for_all_rows(tmp_path, monkeypatch, checks):
    env = _open("single", tmp_path, monkeypatch)
    try:
        load = _Load(env, tmp_path)
        assert load.nodes([_node("a")]) == (1, 0, 0)
        checks.update(shape=0, tokens=0)
        assert load.nodes([_node(f"n{i}") for i in range(5)]) == (5, 0, 0)
        assert load.edges([_edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(4)])[0] == 4
        assert checks == {"shape": 0, "tokens": 0}
    finally:
        env.close()


def test_the_layout_check_tokenizes_each_statement_once(env):
    """청크 적재, 복제, 이동은 묶음마다 이 확인을 부른다."""

    def layout():
        with env.shared.unit_of_work():
            env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=env.vec)

    layout()
    before = single_file._schema_tokens.cache_info()
    layout()
    after = single_file._schema_tokens.cache_info()
    assert after.misses == before.misses and after.hits > before.hits


# ───────────────────── 다시 확인한다 ─────────────────────


def test_a_trigger_from_another_process_is_refused(env):
    _other_process(env.path, ROGUE)
    _refused(env, "n2", "unexpected trigger")
    # 거부는 기억하지 않는다.
    _refused(env, "n3", "unexpected trigger")
    _other_process(env.path, "DROP TRIGGER rogue")
    env.seed_node("n4")


def test_a_cascading_foreign_key_from_another_process_is_refused(env):
    _other_process(env.path, "CREATE TABLE child (p TEXT REFERENCES packs(pack_id) ON DELETE CASCADE)")
    _refused(env, "n2", "unexpected foreign key action")


@pytest.mark.parametrize("ddl", [ROGUE_TEMP, "CREATE TEMP TABLE graph_nodes (x)"])
def test_a_temporary_object_is_refused(env, ddl):
    env.conn.execute(ddl)
    with pytest.raises(PackWriteRejectedError, match="temporary object"):
        env.seed_node("n2")
    env.conn.execute(ddl.split("(")[0].split(" AFTER")[0].replace("CREATE TEMP", "DROP").replace("graph_nodes", "temp.graph_nodes"))
    env.seed_node("n3")
    assert env.scalar("SELECT count(*) FROM main.graph_nodes WHERE node_id IN ('n2', 'n3')") == 1


@pytest.mark.parametrize("where", ["main", "temp"])
def test_another_schema_with_the_number_of_a_rolled_back_one_is_refused(env, where):
    seen = []
    with pytest.raises(LookupError), env.shared.unit_of_work() as conn:
        conn.execute("CREATE TABLE spare (x)" if where == "main" else "CREATE TEMP TABLE spare (x)")
        env.seed_node("inner")
        seen.append(_version(env))
        raise LookupError
    if where == "main":
        _other_process(env.path, ROGUE)
    else:
        env.conn.execute(ROGUE_TEMP)
    assert _version(env) == seen[0]
    _refused(env, "n2", "unexpected trigger" if where == "main" else "temporary object")


def test_a_new_connection_is_checked_even_with_the_same_number(env, checks):
    old, before = env.conn, _version(env)
    env.shared.local.conn = env.shared.new_conn()
    assert env.conn is not old and _version(env) == before
    env.seed_node("n1")
    env.seed_node("n2")
    assert checks["shape"] == 1


def test_a_reopened_store_is_checked_only_at_the_first_write(env, checks):
    env.reopen()
    seen = []
    for i in range(3):
        checks.update(shape=0)
        env.seed_node(f"n{i}")
        seen.append(checks["shape"])
    assert seen == [1, 0, 0]


def test_a_version_object_dropped_by_another_process_is_refused(versioned):
    _other_process(versioned.path, f"DROP TRIGGER {sorted(vschema.expected_triggers())[0]}")
    _refused(versioned, "n2", "partially installed")


@pytest.mark.parametrize(("table", "trigger"), [("record_clock", "clock_del"), ("record_tx", "rtx_del")])
def test_a_missing_version_row_is_refused_with_the_same_number(versioned, table, trigger):
    env = versioned
    before = _version(env)
    other = sqlite3.connect(env.path)
    try:
        name, ddl = other.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name LIKE ?", (f"%{trigger}",)).fetchone()
        other.execute(f"DROP TRIGGER {name}")
        assert other.execute(f"DELETE FROM {table}").rowcount == 1  # noqa: S608
        other.execute(ddl)
        other.commit()
        other.execute(f"PRAGMA schema_version = {before}")
    finally:
        other.close()
    assert _version(env) == before
    assert vschema.schema_state(env.conn) == vschema.VersionSchemaState.PARTIAL
    _refused(env, "n2", "partially installed")


def test_the_pack_rows_are_read_on_every_write(env):
    with pytest.raises(PackStateChangedError), env.shared.unit_of_work():
        env.shared.validate_pack_writes({PACK: "0" * 32})


# ───────────────────── 단위 ─────────────────────


def test_a_failure_to_read_the_number_releases_the_write_lock(env, monkeypatch):
    def broken(_conn):
        raise sqlite3.OperationalError("cannot read")

    with monkeypatch.context() as patch:
        patch.setattr(single_file, "_schema_version", broken)
        with pytest.raises(sqlite3.OperationalError, match="cannot read"), env.shared.unit_of_work():
            raise AssertionError("the body must not run")
        assert not env.conn.in_transaction and not env.shared.in_unit_of_work
    env.seed_node("n1")


def test_the_layout_check_outside_a_unit_does_not_remember(env):
    env.reopen()
    env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=env.vec)
    assert getattr(env.shared.local, "known_shape", None) is None
