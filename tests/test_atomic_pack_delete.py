"""단일 SQLite 운영자 삭제의 원자성과 세대 경계를 검증한다."""
from __future__ import annotations

import json

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack.load import delete_pack
from opencrab.pack.ownership import create_pack
from opencrab.stores._single_file import PackWriteRejectedError
from opencrab.stores.sql_store import SQLStore
from tests.test_single_file_store import supported_stores as _single_env  # noqa: F401


@pytest.fixture
def populated(_single_env):  # noqa: F811
    path, shared, graph, docs, vec = _single_env
    sql = SQLStore(f"sqlite:///{path}", shared=shared)
    owner = create_user(sql, "owner", is_local=True)
    create_pack(sql, owner, "p")
    create_pack(sql, owner, "q")
    with shared.unit_of_work():
        shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
        graph.upsert_node("Thing", "n", {"pack_id": "p"}, "evidence")
        docs.upsert_node_doc("evidence", "Thing", "n", {"pack_id": "p"})
        docs.upsert_source("s", "text", {"pack_id": "p"})
        vec.upsert_texts(["text"], [{"pack_id": "p"}], ["s"])
    conn = shared.connection()
    conn.execute("INSERT INTO ontology_nodes(space,node_type,node_id) VALUES ('evidence','Thing','n'),('other','Thing','n')")
    conn.commit()
    with shared.unit_of_work():
        shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
        graph.upsert_node("Thing", "q1", {"pack_id": "q"}, "concept")
        graph.upsert_node("Thing", "q2", {"pack_id": "q"}, "concept")
    yield path, shared, graph, docs, vec, sql, Principal(user_id=owner, is_local=True, disabled=False)
    sql.close()


def _state(shared):
    conn = shared.connection()
    return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
            for table in ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources",
                          "ontology_nodes", "ontology_edges", "packs", "pack_delete_operations", "pack_delete_active")}


def test_atomic_delete_success_and_recreated_incarnation(populated, monkeypatch):
    from opencrab.pack import delete_journal

    path, shared, graph, docs, vec, sql, principal = populated
    old = shared.pack_incarnation("p")
    monkeypatch.setattr(delete_journal, "save_journal", lambda *_a, **_k: pytest.fail("external journal"))
    with principal_scope(principal):
        assert delete_pack("p", graph, docs, vec, sql=sql) == (1, 1, 1)
    conn = shared.connection()
    assert conn.execute("SELECT 1 FROM packs WHERE pack_id='p'").fetchone() is None
    assert [tuple(row) for row in conn.execute("SELECT space FROM ontology_nodes WHERE node_id='n'")] == [("other",)]
    assert conn.execute("SELECT count(*) FROM graph_nodes").fetchone()[0] == 2
    assert docs.get_source("s") is None
    assert conn.execute("SELECT count(*) FROM vectors_kure").fetchone()[0] == 0
    assert conn.execute("SELECT state FROM pack_delete_operations").fetchone()[0] == "committed"
    assert conn.execute("SELECT count(*) FROM pack_delete_active").fetchone()[0] == 0
    create_pack(sql, principal.user_id, "p")
    assert shared.pack_incarnation("p") != old
    with pytest.raises(PackWriteRejectedError):
        with shared.unit_of_work():
            shared.validate_pack_writes({"p": old})
    with principal_scope(principal):
        with pytest.raises(Exception, match="resume"):
            delete_pack("p", graph, docs, vec, sql=sql, resume=True)
        assert delete_pack("p", graph, docs, vec, sql=sql) == (0, 0, 0)


@pytest.mark.parametrize("stage", ["evidence", "registry"])
def test_atomic_delete_rolls_back_new_operation_and_content(populated, monkeypatch, stage):
    from opencrab.pack import load

    _path, shared, graph, docs, vec, sql, principal = populated
    before = _state(shared)
    epoch = vec._ann_epoch
    if stage == "evidence":
        monkeypatch.setattr(load, "_single_file_delete_evidence", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("injected")))
    else:
        monkeypatch.setattr(load, "_atomic_delete_registry", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("injected")))
    with principal_scope(principal):
        with pytest.raises(RuntimeError, match="injected"):
            delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before
    assert shared.connection().execute("SELECT count(*) FROM vectors_kure").fetchone()[0] == 1
    assert vec._ann_epoch == epoch


def test_atomic_delete_column_space_and_owned_edge(populated):
    _path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='n'", (json.dumps({"pack_id": "p"}),))
    conn.commit()
    with shared.unit_of_work():
        shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
        graph.upsert_edge("Thing", "q1", "rel", "Thing", "q2", {"pack_id": "p"})
    conn.execute("INSERT INTO ontology_edges(from_space,from_id,relation,to_space,to_id) VALUES ('concept','q1','rel','concept','q2'),('other','q1','rel','other','q2')")
    conn.commit()
    with principal_scope(principal):
        delete_pack("p", graph, docs, vec, sql=sql)
    assert conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0] == 0
    assert [tuple(r) for r in conn.execute("SELECT from_space FROM ontology_edges")] == [("other",)]
    assert [tuple(r) for r in conn.execute("SELECT space FROM ontology_nodes WHERE node_id='n'")] == [("other",)]


def test_atomic_delete_old_history_does_not_claim_reused_key(populated):
    _path, shared, graph, docs, vec, sql, principal = populated
    with principal_scope(principal):
        delete_pack("p", graph, docs, vec, sql=sql)
    create_pack(sql, principal.user_id, "p")
    with shared.unit_of_work():
        shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
        graph.upsert_node("Thing", "n", {"pack_id": "q"}, "evidence")
        docs.upsert_node_doc("evidence", "Thing", "n", {"pack_id": "q"})
    with principal_scope(principal):
        delete_pack("p", graph, docs, vec, sql=sql)
    assert graph.get_node("Thing", "n") is not None
    assert docs.get_node_doc("evidence", "n") is not None


def test_atomic_delete_other_collection_refuses(populated):
    _path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    conn.execute("CREATE VIRTUAL TABLE vectors_other USING vec0(node_id TEXT PRIMARY KEY, embedding FLOAT[4], +pack_id TEXT)")
    conn.execute("INSERT INTO vectors_other(node_id,embedding,pack_id) VALUES ('other', '[1,0,0,0]', 'p')")
    conn.commit()
    before = _state(shared)
    with principal_scope(principal):
        with pytest.raises(RuntimeError, match="collection"):
            delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before


@pytest.mark.parametrize("reuse", [False, True])
def test_atomic_delete_real_legacy_registry_residue(populated, reuse):
    from pathlib import Path

    from opencrab.pack import delete_journal
    from opencrab.pack.load import _apply_single_file_delete, _start_single_file_delete

    path, shared, graph, docs, vec, sql, principal = populated
    root = str(Path(path).parent)
    journal = _start_single_file_delete(shared, sql, principal, "p", root)
    _apply_single_file_delete(shared, sql, principal, "p", journal, graph, docs, vec)
    assert shared.connection().execute("SELECT 1 FROM ontology_nodes WHERE space='evidence' AND node_id='n'").fetchone()
    delete_journal.clear_journal(root, "p")
    if reuse:
        with shared.unit_of_work():
            shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
            graph.upsert_node("Thing", "n", {"pack_id": "q"}, "evidence")
    before = _state(shared)
    with principal_scope(principal):
        if reuse:
            assert delete_pack("p", graph, docs, vec, sql=sql) == (0, 0, 0)
            assert shared.connection().execute("SELECT 1 FROM ontology_nodes WHERE space='evidence' AND node_id='n'").fetchone()
            assert graph.get_node("Thing", "n") is not None
        else:
            with pytest.raises(delete_journal.DeletePackJournalConflict, match="registry"):
                delete_pack("p", graph, docs, vec, sql=sql)
            assert _state(shared) == before


@pytest.mark.parametrize("state", ["creating", "partial", "ready"])
@pytest.mark.parametrize("visibility", ["private", "public-read"])
def test_atomic_delete_owner_and_nonowner_states(populated, state, visibility):
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    _path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    conn.execute("UPDATE packs SET status=?,visibility=? WHERE pack_id='p'", (state, visibility))
    conn.commit()
    other = create_user(sql, "remote", is_local=False)
    before = _state(shared)
    expected = PackForbiddenError if state == "ready" and visibility == "public-read" else PackNotFoundError
    with principal_scope(Principal(user_id=other, is_local=False, disabled=False)):
        with pytest.raises(expected):
            delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before
    with principal_scope(principal):
        assert delete_pack("p", graph, docs, vec, sql=sql) == (1, 1, 1)


@pytest.mark.parametrize("kind", ["pending", "journal", "nested", "temp", "space"])
def test_atomic_delete_conflicts_do_not_mutate(populated, kind):
    from pathlib import Path

    from opencrab.pack import delete_journal

    path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    if kind == "pending":
        conn.execute("INSERT INTO pack_delete_operations(operation_id,pack_id,incarnation,state) VALUES ('pending','p',?,'pending')", (shared.pack_incarnation("p"),))
    elif kind == "journal":
        delete_journal.save_journal(Path(path).parent, "p", {"schema": 1, "axes": {}})
    elif kind == "temp":
        conn.execute("CREATE TEMP TABLE ontology_nodes(space TEXT,node_id TEXT)")
    elif kind == "space":
        conn.execute("UPDATE graph_nodes SET space_id='other' WHERE node_id='n'")
    conn.commit()
    before = _state(shared)
    with principal_scope(principal):
        if kind == "nested":
            with pytest.raises(RuntimeError):
                with shared.unit_of_work():
                    delete_pack("p", graph, docs, vec, sql=sql)
        else:
            with pytest.raises(Exception):
                delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before


def test_atomic_delete_current_foreign_reference_is_cascaded(populated):
    _path, shared, graph, docs, vec, sql, principal = populated
    with shared.unit_of_work():
        shared.validate_pack_writes({"q": shared.pack_incarnation("q")})
        graph.upsert_edge("Thing", "n", "ref", "Thing", "q1", {"pack_id": "q"})
    shared.connection().execute("UPDATE doc_nodes SET properties=? WHERE node_id='n'", (json.dumps({"pack_id": "q"}),))
    shared.connection().commit()
    with principal_scope(principal):
        delete_pack("p", graph, docs, vec, sql=sql)
    assert shared.connection().execute("SELECT 1 FROM graph_edges").fetchone() is None
    assert docs.get_node_doc("evidence", "n") is None
    assert graph.get_node("Thing", "q1") is not None


def test_atomic_delete_late_registry_failure_rolls_back(populated, monkeypatch):
    from contextlib import contextmanager

    _path, shared, graph, docs, vec, sql, principal = populated
    before = _state(shared)
    original = shared.unit_of_work

    class FailAfterPackDelete:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, query, parameters=()):
            result = self.conn.execute(query, parameters)
            if query.startswith("DELETE FROM packs WHERE"):
                raise RuntimeError("late registry failure")
            return result

    @contextmanager
    def fail_unit(**kwargs):
        with original(**kwargs) as conn:
            yield FailAfterPackDelete(conn)

    monkeypatch.setattr(shared, "unit_of_work", fail_unit)
    with principal_scope(principal):
        with pytest.raises(RuntimeError, match="late registry"):
            delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before
    assert shared.connection().execute("SELECT count(*) FROM vectors_kure").fetchone()[0] == 1


@pytest.mark.parametrize("pointer_state", ["stable", "handoff", "clear_intent"])
def test_atomic_delete_rejects_invalid_active_pointer(populated, pointer_state):
    from opencrab.pack import delete_journal
    from opencrab.pack.load import _single_file_delete_evidence

    _path, shared, graph, docs, vec, sql, principal = populated
    conn = shared.connection()
    generation = shared.pack_incarnation("p")
    keys = {key: [] for key in ("nodes", "edges", "doc_twins", "doc_extras", "sources", "vectors")}
    evidence = _single_file_delete_evidence("old", generation, [0, 0, 0], keys)
    conn.execute("INSERT INTO pack_delete_operations(operation_id,pack_id,incarnation,state,result_json,evidence_json) VALUES ('old','p',?,'committed','[0,0,0]',?)", (generation, json.dumps(evidence)))
    if pointer_state == "handoff":
        conn.execute("INSERT INTO pack_delete_operations(operation_id,pack_id,incarnation,predecessor,state) VALUES ('next','p',?,'old','pending')", (generation,))
        conn.execute("INSERT INTO pack_delete_active VALUES ('p',?,'next','handoff','old')", (generation,))
    else:
        conn.execute("INSERT INTO pack_delete_active VALUES ('p',?,'old',?,NULL)", (generation, pointer_state))
    conn.commit()
    before = _state(shared)
    with principal_scope(principal):
        if pointer_state == "stable":
            delete_pack("p", graph, docs, vec, sql=sql)
            rows = conn.execute("SELECT operation_id,predecessor FROM pack_delete_operations").fetchall()
            assert len(rows) == 2 and any(row[1] == "old" for row in rows)
        else:
            with pytest.raises((delete_journal.DeletePackJournalConflict, delete_journal.DeletePackJournalPending)):
                delete_pack("p", graph, docs, vec, sql=sql)
            assert _state(shared) == before


def test_atomic_delete_authorization_before_new_operation(populated):
    from opencrab.pack.ownership import PackNotFoundError

    _path, shared, graph, docs, vec, sql, principal = populated
    other = create_user(sql, "other", is_local=False)
    before = _state(shared)
    with principal_scope(Principal(user_id=other, is_local=True, disabled=False)):
        with pytest.raises(PackNotFoundError):
            delete_pack("p", graph, docs, vec, sql=sql)
    assert _state(shared) == before
