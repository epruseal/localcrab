"""단일 SQLite 적재 중 DDL은 재사용하고 번호 밖의 상태는 매번 확인한다(#1429)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from opencrab.pack import load
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import _single_file as single
from opencrab.stores import _source_fts_sqlite as sfts
from opencrab.stores.sqlite_vec_store import VectorTableMismatchError
from tests.test_load_receipts import _Load, _open
from tests.test_single_incremental_load import PACK, _node


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = _open("single", tmp_path, monkeypatch)
    try:
        yield store
    finally:
        store.close()


def _unit(env, nodes=True):
    return load._loader_write_unit(
        env.shared, env.sql, env.principal, PACK, env.shared.pack_incarnation(PACK),
        docs=env.docs, graph=env.graph, vec=env.vec, node_indexes=nodes,
    )


def _check(env, nodes=True):
    with _unit(env, nodes):
        pass


@pytest.fixture
def compare(monkeypatch):
    spy = Mock(wraps=single._schema_matches)
    monkeypatch.setattr(single, "_schema_matches", spy)
    return spy


def test_loader_compares_once(env, tmp_path, monkeypatch, compare):
    loader = _Load(env, tmp_path)
    layout = Mock(wraps=env.shared.require_write_layout)
    monkeypatch.setattr(env.shared, "require_write_layout", layout)
    assert loader.nodes([_node(f"n{i}") for i in range(5)], mode="incremental") == (5, 0, 0)
    assert layout.call_count >= 5
    assert sum(call.args[0] == "idx_packs_incarnation" for call in compare.call_args_list) == 1


def test_each_branch_compares_once_per_connection(env, compare):
    for _ in range(2):
        for nodes in (False, True):
            compare.reset_mock()
            _check(env, nodes)
            assert compare.called
        compare.reset_mock()
        _check(env, False)
        _check(env, True)
        assert not compare.called
        env.shared.local.conn = env.shared.new_conn()


@pytest.mark.parametrize("nodes", [True, False])
def test_temp_index_disables_layout_memo_in_both_directions(env, compare, nodes):
    conn = env.shared.connection()
    conn.execute("CREATE TEMP TABLE scratch(x)")
    conn.execute("CREATE INDEX temp.spare ON scratch(x)")
    _check(env, nodes)
    compare.reset_mock()
    _check(env, nodes)
    assert compare.called
    conn.execute("DROP INDEX temp.spare")
    compare.reset_mock()
    _check(env, nodes)
    assert compare.called
    conn.execute("CREATE INDEX temp.spare ON scratch(x)")
    compare.reset_mock()
    _check(env, nodes)
    assert compare.called


@pytest.mark.parametrize("field", ["_table", "_dim", "_has_bit_column"])
def test_vector_settings_are_part_of_the_key(env, field):
    _check(env)
    setattr(env.vec, field, {"_table": "other_vectors", "_dim": env.vec._dim + 1,
                             "_has_bit_column": not env.vec._has_bit_column}[field])
    with pytest.raises(single.PackWriteRejectedError if field == "_has_bit_column" else VectorTableMismatchError):
        _check(env)


def _other(env, sql):
    with closing(sqlite3.connect(env.path)) as conn:
        conn.execute(sql)
        conn.commit()


@pytest.mark.parametrize("ddl, name", [
    ("ALTER TABLE ontology_nodes ADD COLUMN spare TEXT", "ontology_nodes"),
    ("DROP INDEX idx_packs_incarnation", "idx_packs_incarnation"),
    ("DROP TRIGGER pack_incarnation_new", "pack_incarnation_new"),
])
def test_next_unit_rejects_other_ddl_even_after_version_reuse(env, ddl, name):
    _check(env)
    with pytest.raises(LookupError), env.shared.unit_of_work() as conn:
        conn.execute("CREATE TABLE spare(x)")
        env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=env.vec)
        version = single._schema_version(conn)
        raise LookupError
    _other(env, ddl)
    assert single._schema_version(conn) == version
    for _ in range(2):
        with pytest.raises(single.PackWriteRejectedError, match=name), _unit(env):
            pytest.fail("바뀐 배치에서 쓰기를 허용했다")
        assert not conn.in_transaction


@pytest.mark.parametrize("defect", ["temp", "vocab", "meta", "_fts_ok", "_node_bm25_ok", "docs", "graph", "vec",
                                    "_read_only_fts_ok", "_read_only_node_bm25_ok"])
def test_next_unit_rechecks_state_with_same_number(env, defect, monkeypatch):
    _check(env)
    conn = env.shared.connection()
    before = single._schema_version(conn)
    if defect == "temp":
        conn.execute("CREATE TEMP TRIGGER extra AFTER INSERT ON main.graph_nodes BEGIN SELECT 1; END")
    elif defect == "vocab":
        conn.execute(f"DROP TABLE IF EXISTS temp.{sfts._PROTECTED_VOCAB}")
        conn.execute(f"CREATE TEMP TABLE {sfts._PROTECTED_VOCAB}(x)")
    elif defect == "meta":
        _other(env, f"UPDATE {nbm.META} SET value='unknown' WHERE key='format'")
    elif defect.startswith("_read_only_"):
        monkeypatch.setattr(env.docs, defect, lambda *args, **kwargs: False)
    elif defect.startswith("_"):
        monkeypatch.setattr(env.docs, defect, False)
    else:
        monkeypatch.setattr(getattr(env, defect), "_available", False)
    assert single._schema_version(conn) == before
    with pytest.raises(RuntimeError, match="temporary|vocabulary|unavailable|not available"), _unit(env):
        pytest.fail("바뀐 상태에서 쓰기를 허용했다")
    assert not conn.in_transaction
