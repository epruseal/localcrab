"""A load call keeps the pack incarnation that it started with (#732).

Each row that ``load_edges`` and ``load_nodes`` write is its own write unit. In a
single SQLite store, the pack can be deleted and made again under the same name
between two rows. The rest of the call must not reach the new pack. ``load_edges``
reads its input in batches (#1078). A batch of one row puts the change between two
writes. Synthetic data only.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, create_pack
from opencrab.stores.sql_store import shared_write_unit
from tests.test_single_incremental_load import OTHER, PACK, _Env, _write_jsonl

ENDS = {f"n{i}": ("resource", "Document") for i in range(1, 5)}
EDGES = [("n1", "n2"), ("n2", "n3"), ("n3", "n4")]


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = _Env("single", tmp_path / "single", monkeypatch)
    yield e
    e.close()


def node_row(node_id: str) -> dict[str, Any]:
    return {"id": node_id, "space": "resource", "node_type": "Document", "properties": {"title": node_id}}


def edge_row(source: str, target: str, **props: Any) -> dict[str, Any]:
    return {"id": f"{source}-{target}", "source_id": source, "target_id": target, "label": "cites",
            "properties": props}


def add_ends(env) -> None:
    for node_id in ENDS:
        result = env.builder.add_node("resource", "Document", node_id, {"title": node_id}, pack_id=PACK,
                                      origin="server")
        assert result["stores"]["graph"] == "ok", result


def edges(env) -> set[tuple[str, str]]:
    return {(source, target) for source, target in EDGES
            if env.graph.get_edge("Document", source, "cites", "Document", target) is not None}


def load_edges(env, path: Path, **kwargs: Any):
    return pack_load.load_edges(PACK, path, env.builder, dict(ENDS), **kwargs)


def new_row(env) -> None:
    """The registry row goes away and comes back. The content stays."""
    with sqlite3.connect(env.path) as other:
        other.execute("DELETE FROM packs WHERE pack_id = ?", (PACK,))
    create_pack(env.sql, env.user_id, PACK)


def new_pack(env) -> None:
    """A real deletion. The new pack gets the same end nodes."""
    pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    if not env.sql.shared_file.connection().execute("SELECT 1 FROM packs WHERE pack_id = ?", (PACK,)).fetchone():
        create_pack(env.sql, env.user_id, PACK)
    add_ends(env)


def between_rows(monkeypatch, env, action, *, after: int = 1) -> None:
    """Run ``action`` before the loader reads the row number ``after``."""
    real = pack_load.iter_jsonl

    def rows(path):
        for number, row in enumerate(real(path)):
            if number == after:
                before = env.shared.pack_incarnation(PACK)
                action(env)
                assert env.shared.pack_incarnation(PACK) != before
            yield row

    monkeypatch.setattr(pack_load, "iter_jsonl", rows)


@pytest.mark.parametrize("change", [new_row, new_pack])
def test_the_rest_of_an_edge_load_stays_out_of_the_new_pack(env, monkeypatch, change):
    path = _write_jsonl(env.d / "edges.jsonl", [edge_row(*pair) for pair in EDGES])
    applied: set = set()
    monkeypatch.setattr(pack_load, "EDGE_BATCH", 1)
    with principal_scope(env.principal):
        add_ends(env)
        between_rows(monkeypatch, env, change)
        assert load_edges(env, path, applied=applied) == (1, 0, 2)
        # new_row keeps the edge that the first row wrote. new_pack deleted it.
        assert edges(env) == ({EDGES[0]} if change is new_row else set())
        assert {row[0] for row in env.shared.connection().execute(
            "SELECT from_id FROM ontology_edges WHERE to_id IN ('n3', 'n4')")} == set()
        assert applied == {(source, "cites", target) for source, target in EDGES}
        # The endpoints are there: a direct builder call and a new load reach the new pack.
        direct = env.builder.add_edge("resource", "n2", "cites", "resource", "n3", {"source_label": "cites"},
                                      pack_id=PACK, origin="server")
        assert direct["stores"]["graph"] == "ok", direct
        monkeypatch.undo()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(env.d))
        assert load_edges(env, path) == (3, 0, 0)
    assert edges(env) == set(EDGES)


@pytest.mark.parametrize("change", [new_row, new_pack])
def test_the_rest_of_a_node_load_stays_out_of_the_new_pack(env, monkeypatch, change):
    names = ["m1", "m2", "m3"]
    path = _write_jsonl(env.d / "nodes.jsonl", [node_row(name) for name in names])
    with principal_scope(env.principal):
        between_rows(monkeypatch, env, change)
        assert pack_load.load_nodes(PACK, path, env.builder, {}) == (1, 0, 2)
        conn = env.shared.connection()
        left = {"m1"} if change is new_row else set()
        for table, column in (("graph_nodes", "node_id"), ("doc_nodes", "node_id"), ("ontology_nodes", "node_id"),
                              (env.vec._table, "node_id")):
            found = {row[0] for row in conn.execute(f"SELECT {column} FROM {table}")} & set(names)
            assert found == left, table
        monkeypatch.undo()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(env.d))
        assert pack_load.load_nodes(PACK, path, env.builder, {}) == (3, 0, 0)


@pytest.mark.parametrize(("batch", "counts"), [(1, (1, 0, 2)), (256, (0, 0, 3))])
def test_an_unchanged_edge_of_the_new_pack_is_not_counted_as_stored(env, monkeypatch, batch, counts):
    """The new pack keeps the same edges. The loader must not take them for its own (#1078)."""
    path = _write_jsonl(env.d / "edges.jsonl", [edge_row(*pair) for pair in EDGES])
    monkeypatch.setattr(pack_load, "EDGE_BATCH", batch)
    with principal_scope(env.principal):
        add_ends(env)
        assert load_edges(env, path) == (3, 0, 0)
        between_rows(monkeypatch, env, new_row)
        assert load_edges(env, path) == counts


def test_a_new_pack_inside_one_batch_gets_no_row(env, monkeypatch):
    """The batch read saw the last two edges in the old pack, so they count as stored."""
    old = _write_jsonl(env.d / "old.jsonl", [edge_row(*pair) for pair in EDGES[1:]])
    path = _write_jsonl(env.d / "edges.jsonl", [edge_row(*pair) for pair in EDGES])
    with principal_scope(env.principal):
        add_ends(env)
        assert load_edges(env, old) == (2, 0, 0)
        real = env.builder.add_edge

        def add_edge(*args, **kwargs):
            monkeypatch.setattr(env.builder, "add_edge", real)
            new_pack(env)
            return real(*args, **kwargs)

        monkeypatch.setattr(env.builder, "add_edge", add_edge)
        assert load_edges(env, path) == (2, 0, 1)
        assert edges(env) == set()
        assert load_edges(env, path) == (3, 0, 0)


def test_an_unchanged_edge_of_a_pack_with_a_reserved_deletion_is_an_error(env):
    path = _write_jsonl(env.d / "edges.jsonl", [edge_row(*pair) for pair in EDGES])
    with principal_scope(env.principal):
        add_ends(env)
        assert load_edges(env, path) == (3, 0, 0)
        conn = env.shared.connection()
        conn.execute("INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
                     "VALUES ('op', ?, ?, 'pending')", (PACK, env.shared.pack_incarnation(PACK)))
        conn.commit()
        assert load_edges(env, path) == (0, 0, 3)


def test_a_replacement_stays_out_of_the_new_pack(env, monkeypatch):
    old = _write_jsonl(env.d / "old.jsonl", [edge_row(*pair, note="old") for pair in EDGES])
    new = _write_jsonl(env.d / "new.jsonl", [edge_row(*pair, note="new") for pair in EDGES])
    with principal_scope(env.principal):
        add_ends(env)
        assert load_edges(env, old) == (3, 0, 0)
        monkeypatch.setattr(pack_load, "EDGE_BATCH", 1)
        between_rows(monkeypatch, env, new_row)
        assert load_edges(env, new, replace_changed=True) == (1, 0, 2)
    assert [notes(env, *pair) for pair in EDGES] == ["new", "old", "old"]


def notes(env, source: str, target: str) -> str:
    raw = env.shared.connection().execute(
        "SELECT properties FROM graph_edges WHERE from_id = ? AND to_id = ?", (source, target)).fetchone()[0]
    return json.loads(raw)["note"]


@pytest.mark.parametrize("loader", ["load_edges", "load_nodes"])
def test_a_missing_pack_and_a_private_pack_of_another_owner_answer_the_same(env, loader):
    stranger = Principal(user_id=create_user(env.sql, "stranger"), is_local=False, disabled=False)
    path = _write_jsonl(env.d / "rows.jsonl", [edge_row(*EDGES[0]) if loader == "load_edges" else node_row("m1")])
    errors = {}
    with principal_scope(stranger):
        for pack in (OTHER, "absent"):
            with pytest.raises(PackNotFoundError) as caught:
                getattr(pack_load, loader)(pack, path, env.builder, dict(ENDS))
            errors[pack] = str(caught.value).replace(pack, "ID")
        assert errors[OTHER] == errors["absent"]
        env.shared.connection().execute("UPDATE packs SET visibility = 'public-read' WHERE pack_id = ?", (OTHER,))
        env.shared.connection().commit()
        with pytest.raises(PackForbiddenError):
            getattr(pack_load, loader)(OTHER, path, env.builder, dict(ENDS))


def test_an_edge_load_in_an_open_write_unit_uses_that_unit(env):
    """The caller holds the transaction. No other connection can see its rows."""
    path = _write_jsonl(env.d / "edges.jsonl", [edge_row(*pair) for pair in EDGES])
    with principal_scope(env.principal):
        add_ends(env)
        with shared_write_unit(env.sql):
            assert load_edges(env, path) == (3, 0, 0)
        assert edges(env) == set(EDGES)
        with pytest.raises(PackNotFoundError), shared_write_unit(env.sql):
            pack_load.load_edges("absent", path, env.builder, dict(ENDS))


def test_a_single_file_without_incarnations_loads_as_before(env, monkeypatch):
    monkeypatch.setattr(type(env.shared), "pack_incarnation", lambda self, pack_id, *, snapshot=None: None)
    with principal_scope(env.principal):
        assert pack_load._start_incarnation(env.builder, env.principal, PACK) == {}


@pytest.mark.parametrize("loader", ["load_edges", "load_nodes"])
def test_a_store_without_incarnations_gets_no_expected_value(tmp_path, monkeypatch, loader):
    """The builder call stays as it was. PostgreSQL takes the same path as five files."""
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        with principal_scope(env.principal):
            add_ends(env)
            asked = []
            method = "add_edge" if loader == "load_edges" else "add_node"
            real = getattr(env.builder, method)
            monkeypatch.setattr(env.builder, method, lambda *a, **kw: asked.append(kw) or real(*a, **kw))
            rows = [edge_row(*pair) for pair in EDGES] if loader == "load_edges" else [node_row("m1")]
            path = _write_jsonl(env.d / "rows.jsonl", rows)
            assert getattr(pack_load, loader)(PACK, path, env.builder, dict(ENDS)) == (len(rows), 0, 0)
        assert len(asked) == len(rows)
        assert not [kw for kw in asked if "_expected_pack_incarnation" in kw]
    finally:
        env.close()
