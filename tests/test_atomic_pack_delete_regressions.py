"""원자 삭제의 검증 반례와 인가 경합을 검사한다."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from opencrab.auth import create_user, principal_scope
from opencrab.pack import delete_journal, load
from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, create_pack
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests.test_atomic_pack_delete import _single_env, _state, populated  # noqa: F401
from tests.test_single_file_store import DIM, _embed


def _delete(fixture, **kwargs):
    _path, _shared, graph, docs, vec, sql, principal = fixture
    with principal_scope(principal):
        return load.delete_pack("p", graph, docs, vec, sql=sql, **kwargs)


@pytest.mark.parametrize("kind", ["column", "empty", "ghost", "type", "edge", "twin"])
def test_legacy_history_always_refuses_without_guessing(populated, kind):  # noqa: F811
    path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    if kind == "column":
        conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='n'", (json.dumps({"pack_id": "p"}),))
        conn.commit()
    journal = load._start_single_file_delete(shared, sql, principal, "p", str(Path(path).parent))
    load._apply_single_file_delete(shared, sql, principal, "p", journal, graph, docs, vec)
    delete_journal.clear_journal(Path(path).parent, "p")
    if kind != "column":
        with shared.unit_of_work():
            shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
            graph.upsert_node("Other" if kind == "type" else "Thing", "n", {"pack_id": "q"}, "evidence")
            if kind == "edge":
                graph.upsert_edge("Thing", "n", "ref", "Thing", "q1", {"pack_id": "q"})
            if kind == "twin":
                docs.upsert_node_doc("evidence", "Thing", "n", {"pack_id": "q"})
        if kind in ("empty", "ghost"):
            conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='n'", (json.dumps({"pack_id": "" if kind == "empty" else "ghost"}),))
            conn.commit()
    before = _state(shared)
    with pytest.raises(delete_journal.DeletePackJournalConflict, match="prior deletion history"):
        _delete(populated)
    assert _state(shared) == before


@pytest.mark.parametrize("declaration", ['"vec0"', 'vec0', "'vec0'", '[vec0]', '`vec0`', '/* sqlite */ vec0', '-- sqlite\nvec0'])
def test_other_collection_declaration_refuses(populated, declaration):  # noqa: F811
    conn = populated[1].connection()
    conn.execute(f"CREATE VIRTUAL TABLE vectors_extra USING {declaration}(node_id TEXT PRIMARY KEY, embedding FLOAT[4], +pack_id TEXT)")
    conn.execute("INSERT INTO vectors_extra VALUES ('extra','[1,0,0,0]','p')")
    conn.commit()
    before = _state(populated[1])
    with pytest.raises(RuntimeError, match="collection"):
        _delete(populated)
    assert _state(populated[1]) == before


def test_selected_collection_ascii_case_is_same_table(populated):  # noqa: F811
    path, shared, graph, docs, _vec, sql, principal = populated
    alias = SqliteVecStore(path, _embed, DIM, collection_name="VECTORS_KURE", shared=shared, guard_existing_table=True)
    try:
        with principal_scope(principal):
            assert load.delete_pack("p", graph, docs, alias, sql=sql) == (1, 1, 1)
    finally:
        alias.close()


def test_duplicate_direct_edge_owner_refuses(populated):  # noqa: F811
    _path, shared, graph, _docs, _vec, _sql, _principal = populated
    with shared.unit_of_work():
        shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
        graph.upsert_edge("Thing", "q1", "ref", "Thing", "q2", {"pack_id": "q"})
    shared.connection().execute("UPDATE graph_edges SET properties=?", ('{"pack_id":"q","pack_id":"p"}',))
    shared.connection().commit()
    before = _state(shared)
    with pytest.raises(RuntimeError, match="properties"):
        _delete(populated)
    assert _state(shared) == before


def test_private_delete_after_recreated_atomic_pack(populated):  # noqa: F811
    path, shared, graph, docs, vec, sql, principal = populated
    old = shared.pack_incarnation("p")
    _delete(populated)
    create_pack(sql, principal.user_id, "p")
    root = str(Path(path).parent)
    journal = load._start_single_file_delete(shared, sql, principal, "p", root)
    assert load._apply_single_file_delete(shared, sql, principal, "p", journal, graph, docs, vec) == (0, 0, 0)
    delete_journal.clear_journal(root, "p")
    conn = shared.connection()
    conn.execute("DELETE FROM packs WHERE pack_id='p'")
    conn.execute("INSERT INTO packs(pack_id,owner_id,incarnation) VALUES ('p',?,?)", (principal.user_id, old))
    conn.commit()
    before = _state(shared)
    with pytest.raises(delete_journal.DeletePackJournalConflict, match="ended"):
        load._reserve_single_file_delete(shared, sql, principal, "p")
    assert _state(shared) == before


@pytest.mark.parametrize("change", ["generation", "owner"])
def test_delete_rechecks_identity_after_first_admission(populated, monkeypatch, change):  # noqa: F811
    _path, shared, _graph, _docs, _vec, sql, principal = populated
    real = load.file_lock
    other_owner = create_user(sql, "other-owner", is_local=False)
    swapped = False

    @contextmanager
    def swap(*args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            conn = shared.connection()
            if change == "generation":
                conn.execute("DELETE FROM packs WHERE pack_id='p'")
                conn.commit()
                create_pack(sql, principal.user_id, "p")
            else:
                conn.execute("UPDATE packs SET owner_id=? WHERE pack_id='p'", (other_owner,))
                conn.commit()
        with real(*args, **kwargs):
            yield

    monkeypatch.setattr(load, "file_lock", swap)
    before_counts = {key: value for key, value in _state(shared).items() if key != "packs"}
    expected = RuntimeError if change == "generation" else (PackForbiddenError, PackNotFoundError)
    with pytest.raises(expected):
        _delete(populated)
    assert {key: value for key, value in _state(shared).items() if key != "packs"} == before_counts


def test_journal_lock_uses_delete_timeout(populated):  # noqa: F811
    import threading

    ready, release = threading.Event(), threading.Event()
    root = Path(populated[0]).parent

    def hold():
        with delete_journal.journal_lock(root):
            ready.set()
            release.wait(5)

    worker = threading.Thread(target=hold)
    worker.start()
    assert ready.wait(5)
    before = _state(populated[1])
    try:
        with pytest.raises(TimeoutError):
            _delete(populated, lock_timeout=0.01)
        assert _state(populated[1]) == before
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()


def test_column_space_preserves_other_space_document(populated):  # noqa: F811
    _path, shared, _graph, docs, _vec, _sql, _principal = populated
    conn = shared.connection()
    conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='n'", (json.dumps({"pack_id": "p"}),))
    conn.execute("INSERT INTO doc_nodes(space,node_type,node_id,properties,updated_at) VALUES ('concept','Thing','n',?, 'now')", (json.dumps({"pack_id": "q"}),))
    conn.commit()
    _delete(populated)
    assert docs.get_node_doc("concept", "n") is not None
    assert docs.get_node_doc("evidence", "n") is None


@pytest.mark.parametrize("schema", ["main", "temp"])
@pytest.mark.parametrize("metadata", ["pragma_table_list", "pragma_table_xinfo"])
def test_metadata_shadow_cannot_hide_owned_collection(populated, schema, metadata):  # noqa: F811
    conn = populated[1].connection()
    conn.execute("CREATE VIRTUAL TABLE vectors_extra USING vec0(node_id TEXT PRIMARY KEY, embedding FLOAT[4], +pack_id TEXT)")
    conn.execute("INSERT INTO vectors_extra VALUES ('extra','[1,0,0,0]','p')")
    if metadata == "pragma_table_list":
        conn.execute(f"CREATE TABLE {schema}.pragma_table_list(name TEXT,type TEXT,schema TEXT)")
        conn.execute(f"INSERT INTO {schema}.pragma_table_list VALUES ('vectors_kure','virtual','main')")
    else:
        conn.execute(f"CREATE TABLE {schema}.pragma_table_xinfo(name TEXT)")
    conn.commit()
    assert any(row[1] == "vectors_extra" and row[2] == "virtual" for row in conn.execute("PRAGMA main.table_list"))
    before = _state(populated[1])
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        _delete(populated)
    assert _state(populated[1]) == before
    assert conn.execute("SELECT count(*) FROM vectors_extra WHERE pack_id='p'").fetchone()[0] == 1


@pytest.mark.parametrize("merge_ids", [False, True])
def test_content_space_conflict_refuses_completion(populated, monkeypatch, merge_ids):  # noqa: F811
    shared, graph = populated[1:3]
    with shared.unit_of_work():
        shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
        graph.upsert_node("Thing", "control", {"pack_id": "p"}, "concept")
    original = load._single_file_delete_evidence
    first = True

    def record(operation, generation, result, keys):
        nonlocal first
        if first and merge_ids:
            keys = dict(keys)
            keys["nodes"] = [(kind, "n" if identity == "control" else identity, space) for kind, identity, space in keys["nodes"]]
        first = False
        return original(operation, generation, result, keys)

    monkeypatch.setattr(load, "_single_file_delete_evidence", record)
    before = _state(shared)
    if merge_ids:
        with pytest.raises(delete_journal.DeletePackJournalConflict):
            _delete(populated)
        assert _state(shared) == before
    else:
        assert _delete(populated) == (2, 1, 1)


@pytest.mark.parametrize("corrupt", [False, True])
def test_external_endpoint_matches_graph_before_completion(populated, monkeypatch, corrupt):  # noqa: F811
    shared, graph = populated[1:3]
    with shared.unit_of_work() as conn:
        shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
        graph.upsert_edge("Thing", "q1", "ref", "Thing", "q2", {"pack_id": "p"})
        conn.execute("INSERT INTO ontology_edges(from_space,from_id,relation,to_space,to_id) VALUES ('concept','q1','ref','concept','q2')")
    original = load._atomic_delete_registry

    def record(conn, registry):
        original(conn, registry)
        if corrupt:
            registry["endpoints"] = [("wrong" if identity == "q2" else space, identity) for space, identity in registry["endpoints"]]
            registry["edges"] = [(left, source, relation, "wrong", target) for left, source, relation, _right, target in registry["edges"]]

    monkeypatch.setattr(load, "_atomic_delete_registry", record)
    before = _state(shared)
    vectors = list(shared.connection().execute("SELECT node_id,pack_id FROM vectors_kure"))
    if corrupt:
        with pytest.raises(delete_journal.DeletePackJournalConflict, match="external endpoint differs from graph space"):
            _delete(populated)
        assert _state(shared) == before
        assert list(shared.connection().execute("SELECT node_id,pack_id FROM vectors_kure")) == vectors
    else:
        assert _delete(populated) == (1, 1, 1)
        assert graph.get_node("Thing", "q2") is not None
