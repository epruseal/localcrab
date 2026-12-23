"""A pack_id the registry does not hold but the stores still use (#776).

Two leftover states have no ``packs`` row: a pending delete record, and graph
rows tagged with the pack_id. A creation call must treat such an id as taken.
``pack_create`` negotiates a suffix and ``pack_ingest(create_if_missing=True)``
returns its not-found response, the same as for an id that another owner holds.
The states come from a manual registry delete, so the tests make them the same
way. Synthetic data only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import load as pack_load
from opencrab.pack import ownership
from opencrab.pack.ownership import anchor_node_id, get_pack
from opencrab.stores.local_graph_store import LocalGraphStore
from tests._version_env import OTHER, VersionEnv

NODE = {"space": "concept", "node_type": "Entity", "node_id": "e-776",
        "properties": {"name": "one", "entity_type": "other"}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    e.monkeypatch = monkeypatch
    e.bob = Principal(user_id=create_user(e.sql, "bob"), is_local=False, disabled=False)
    yield e
    e.close()


def call(env, tool: str, principal: Principal | None = None, **args: Any) -> dict[str, Any]:
    from opencrab.mcp import tools

    billing = MagicMock()
    billing.on_ingest.return_value = {"ok": True}
    context = {
        "neo4j": env.graph, "mongo": env.docs, "chroma": env.vec, "sql": env.sql,
        "hybrid": MagicMock(), "billing": billing, "rebac": MagicMock(), "impact": MagicMock(),
        "builder": OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec),
    }
    env.monkeypatch.setattr(tools, "_get_context", lambda: context)
    with principal_scope(principal or env.principal):
        return tools.dispatch_tool(tool, args)


def ensure(env, pack_id: str, principal: Principal | None = None) -> dict[str, Any]:
    return call(env, "pack_ingest", principal, pack_id=pack_id, nodes=[NODE], create_if_missing=True)


def not_found(pack_id: str) -> dict[str, Any]:
    return {"error": "pack not found; use pack_create first", "pack_id": pack_id}


def pending(env, pack_id: str) -> None:
    env.conn.execute(
        "INSERT INTO pack_delete_operations (operation_id, pack_id, incarnation, state) "
        "VALUES (?, ?, 'old', 'pending')", ("op-" + pack_id, pack_id))
    env.conn.commit()


def drop_row(env, pack_id: str) -> None:
    """The manual ``DELETE FROM packs`` that leaves the content behind."""
    env.conn.execute("DELETE FROM packs WHERE pack_id = ?", (pack_id,))
    env.conn.commit()


def graph_rows(env) -> list[tuple]:
    return (env.conn.execute("SELECT node_id, properties FROM graph_nodes ORDER BY 1").fetchall()
            + env.conn.execute("SELECT from_id, relation, to_id, properties FROM graph_edges ORDER BY 1, 2, 3")
            .fetchall())


def assert_suffixed(result: dict[str, Any], pack_id: str) -> None:
    assert result["status"] == "ok", result
    assert re.fullmatch(re.escape(pack_id) + "-[0-9a-f]{8}", result["pack_id"]), result


def without_id(result: dict[str, Any]) -> str:
    """The whole response with its assigned pack_id replaced."""
    return json.dumps(result, sort_keys=True).replace(result["pack_id"], "ID")


# --- 삭제 대기 표지 ----------------------------------------------------------


def test_pending_record_without_a_row_looks_like_a_taken_id(env):
    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    pending(env, "marked")

    taken = call(env, "pack_create", env.bob, title="t", pack_id="taken")
    marked = call(env, "pack_create", env.bob, title="t", pack_id="marked")

    assert_suffixed(taken, "taken")
    assert_suffixed(marked, "marked")
    assert without_id(taken) == without_id(marked)
    assert get_pack(env.sql, "marked") is None


def test_a_taken_id_and_a_marked_id_cost_the_same_reads(env, monkeypatch):
    """The graph read can take seconds, so its use would show in the time."""
    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    pending(env, "marked")
    asked = []
    monkeypatch.setattr(env.graph, "has_pack_rows", lambda pack_id: asked.append(pack_id) or False)

    for pack_id in ("taken", "marked"):
        asked.clear()
        ensure(env, pack_id, env.bob)
        assert asked == []
        # Only the new suffixed id needs the read. Each request reads it once before
        # the lock to prepare the embeddings and once to reserve the id (#331).
        assigned = call(env, "pack_create", env.bob, title="t", pack_id=pack_id)["pack_id"]
        assert asked == [assigned] * 2 and assigned != pack_id

    asked.clear()
    assert call(env, "pack_create", env.bob, title="t", pack_id="free")["pack_id"] == "free"
    assert asked == ["free"] * 2


def test_a_suffixed_id_with_leftover_content_is_not_given_out(env, orphan, monkeypatch):
    """The suffix is random, but an id is free only when the stores say so."""
    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    monkeypatch.setattr(ownership, "_pack_id_candidates", lambda _pack_id: iter(["taken", "left", "taken-new"]))

    assert call(env, "pack_create", env.bob, title="t", pack_id="taken")["pack_id"] == "taken-new"
    assert get_pack(env.sql, "left") is None


def test_a_record_that_comes_after_the_check_still_makes_the_id_taken(env, monkeypatch):
    """``_insert_pack`` looks again in its own transaction."""
    pending(env, "marked")
    with pytest.raises(ownership.PackDeletionPendingError):
        ownership._insert_pack(env.sql, "marked", env.bob.user_id, "t", None, None)
    assert get_pack(env.sql, "marked") is None

    monkeypatch.setattr(ownership, "_deletion_pending", lambda _sql, pack_id: False)
    assert ensure(env, "marked", env.bob) == not_found("marked")
    assert_suffixed(call(env, "pack_create", env.bob, title="t", pack_id="marked"), "marked")


def test_unreadable_registry_stops_the_creation(env, monkeypatch):
    real, calls = ownership.get_pack, []

    def broken_twice(sql, pack_id):
        """The preparation and the reservation fail (#331). A third read would succeed."""
        calls.append(pack_id)
        if len(calls) <= 2:
            raise RuntimeError("registry read failed: secret detail")
        return real(sql, pack_id)

    monkeypatch.setattr(ownership, "get_pack", broken_twice)
    assert call(env, "pack_create", title="t", pack_id="fresh") == {
        "error": "pack registration failed (RuntimeError)"}
    assert calls == ["fresh"] * 2
    assert real(env.sql, "fresh") is None


def test_the_other_tools_do_not_show_a_pending_record(env):
    pending(env, "marked")
    for tool in ("pack_ingest", "pack_publish", "pack_fork", "pack_diagnose_residue"):
        args = {"pack_ingest": {"nodes": [NODE]}, "pack_publish": {"visibility": "public-read"}}.get(tool, {})
        marked = call(env, tool, env.bob, pack_id="marked", **args)
        unused = call(env, tool, env.bob, pack_id="unused", **args)
        assert json.dumps(marked, sort_keys=True).replace("marked", "unused") == json.dumps(
            unused, sort_keys=True), tool


def test_create_if_missing_hides_a_pending_record_without_a_row(env):
    assert call(env, "pack_create", title="t", pack_id="taken")["pack_id"] == "taken"
    pending(env, "marked")
    before = graph_rows(env)

    assert ensure(env, "taken", env.bob) == not_found("taken")
    assert ensure(env, "marked", env.bob) == not_found("marked")
    assert get_pack(env.sql, "marked") is None
    assert graph_rows(env) == before


def test_pack_create_hides_another_owners_running_deletion(env):
    """The row is still there during a deletion, and ``pack_create`` tried the
    INSERT without reading it first."""
    assert call(env, "pack_create", title="t", pack_id="going")["pack_id"] == "going"
    pending(env, "going")

    assert_suffixed(call(env, "pack_create", env.bob, title="t", pack_id="going"), "going")


def test_fork_name_with_a_pending_record_gets_a_suffix(env):
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    pending(env, "copy")

    assert_suffixed(call(env, "pack_fork", pack_id=OTHER, new_pack_id="copy"), "copy")


# --- 그래프에 남은 내용 ------------------------------------------------------


@pytest.fixture
def orphan(env):
    """Alice's pack ``left`` with its anchor and one node, without its row."""
    assert call(env, "pack_create", title="secret", pack_id="left", nodes=[NODE])["status"] == "ok"
    drop_row(env, "left")
    return graph_rows(env)


@pytest.mark.parametrize("who", ["other", "same"])
def test_pack_create_does_not_take_over_leftover_content(env, orphan, who, caplog):
    principal = env.bob if who == "other" else env.principal
    with caplog.at_level(logging.WARNING, logger="opencrab.pack.ownership"):
        result = call(env, "pack_create", principal, title="mine", pack_id="left")

    assert_suffixed(result, "left")
    assert get_pack(env.sql, "left") is None
    assert [row for row in graph_rows(env) if row in orphan] == orphan
    assert [r for r in caplog.records if "left" in r.getMessage()]


def test_create_if_missing_does_not_take_over_leftover_content(env, orphan):
    assert ensure(env, "left", env.bob) == not_found("left")
    assert get_pack(env.sql, "left") is None
    assert graph_rows(env) == orphan


def test_leftover_content_without_an_anchor_is_enough(env, orphan):
    env.conn.execute("DELETE FROM graph_nodes WHERE node_id = ?", (anchor_node_id("left"),))
    env.conn.commit()

    assert ensure(env, "left", env.bob) == not_found("left")
    assert_suffixed(call(env, "pack_create", env.bob, title="mine", pack_id="left"), "left")


@pytest.fixture
def edge_only(env):
    """An edge tagged ``left`` between two nodes of another pack."""
    for node_id in ("n1", "n2"):
        env.seed_node(node_id, pack=OTHER, props={"title": node_id})  # a fork copies only titled documents
    env.conn.execute(
        "INSERT INTO graph_edges (from_type, from_id, relation, to_type, to_id, properties) "
        "SELECT a.node_type, a.node_id, 'cites', b.node_type, b.node_id, '{\"pack_id\": \"left\"}' "
        "FROM graph_nodes a, graph_nodes b WHERE a.node_id = 'n1' AND b.node_id = 'n2'")
    env.conn.commit()


def test_fork_refuses_a_name_with_only_an_edge_tag(env, edge_only):
    out = call(env, "pack_fork", pack_id=OTHER, new_pack_id="left")

    assert out == {"error": "pack registry state inconsistent after reservation"}
    assert get_pack(env.sql, "left") is None


def test_an_edge_tag_alone_is_enough(env, edge_only):
    assert ensure(env, "left", env.bob) == not_found("left")
    assert_suffixed(call(env, "pack_create", env.bob, title="mine", pack_id="left"), "left")


def test_unreadable_graph_stops_the_creation_before_the_row(env, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("graph read failed: secret detail")

    monkeypatch.setattr(env.graph, "has_pack_rows", broken)

    expected = {"error": "pack registration failed (RuntimeError)"}
    assert call(env, "pack_create", title="t", pack_id="fresh") == expected
    assert ensure(env, "fresh") == expected
    assert get_pack(env.sql, "fresh") is None


# --- 그대로인 동작 -----------------------------------------------------------


def test_free_id_and_a_cleanly_deleted_id_are_given_out(env):
    first = call(env, "pack_create", title="t", pack_id="again", nodes=[NODE])
    assert (first["status"], first["pack_id"]) == ("ok", "again")
    with principal_scope(env.principal):
        pack_load.delete_pack("again", env.graph, env.docs, env.vec, sql=env.sql)
    assert env.conn.execute(
        "SELECT state FROM pack_delete_operations WHERE pack_id='again'").fetchall()[0][0] == "committed"

    second = ensure(env, "again", env.bob)

    assert (second["status"], second["created"]) == ("ok", True)
    assert get_pack(env.sql, "again")["owner_id"] == env.bob.user_id


def test_failed_creation_keeps_its_id_until_the_cleanup(env):
    """The anchor write fails, so the row stays ``partial`` without content."""
    def broken(*_args, **_kwargs):
        raise RuntimeError("write failed")

    with env.monkeypatch.context() as patched:
        patched.setattr(env.graph, "upsert_node", broken)
        assert "error" in ensure(env, "half")
    assert get_pack(env.sql, "half")["status"] == "partial"
    assert ensure(env, "half") == not_found("half")

    with principal_scope(env.principal):
        pack_load.delete_pack("half", env.graph, env.docs, env.vec, sql=env.sql)

    assert ensure(env, "half")["created"] is True


def test_repeated_create_if_missing_keeps_one_pack(env):
    assert ensure(env, "one")["created"] is True
    assert ensure(env, "one")["created"] is False


# --- 저장소 술어 -------------------------------------------------------------

# 저장 값과, 읽기 경로가 그 값으로 읽는 팩 id. None은 팩 없음이다.
TAGS = [("p", "p"), (5, "5"), (1.5, "1.5"), (True, "True"),
        ("0", "0"), (0, None), (0.0, None), (False, None), ("", None), (None, None)]


@pytest.fixture(params=["sqlite", "postgres"])
def graph_store(request, tmp_path):
    if request.param == "sqlite":
        store = LocalGraphStore(str(tmp_path / "graph.db"))
        yield store
        store.close()
        return
    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_graph_store import PGGraphStore

    engine = create_engine(url)
    schema = f"t{uuid.uuid4().hex[:12]}_776"
    try:
        yield PGGraphStore(engine, schema=schema)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def set_edge_properties(store, raw: str) -> None:
    if isinstance(store, LocalGraphStore):
        store._conn.execute("UPDATE graph_edges SET properties = ?", (raw,))
        store._conn.commit()
        return
    from sqlalchemy import text

    with store._engine.begin() as conn:
        conn.execute(text(f"UPDATE {store._table('graph_edges')} SET properties = CAST(:p AS jsonb)"), {"p": raw})


@pytest.mark.parametrize("where", ["node", "edge"])
@pytest.mark.parametrize(("tag", "reads_as"), TAGS)
def test_has_pack_rows_agrees_with_the_read_paths(graph_store, where, tag, reads_as):
    graph_store.upsert_node("Item", "a", {"pack_id": tag} if where == "node" else {})
    graph_store.upsert_node("Item", "b", {})
    if where == "edge":
        # The current write path refuses a tag that is not a text. Only older
        # rows have one, so the test writes the stored value itself.
        graph_store.upsert_edge("Item", "a", "touches", "Item", "b", {})
        set_edge_properties(graph_store, json.dumps({"pack_id": tag}))

    assert graph_store.list_pack_ids() == ({reads_as} if reads_as else set())
    found = {pid for pid in ("p", "5", "1.5", "True", "0", "0.0", "False", "None", "")
             if graph_store.has_pack_rows(pid)}
    assert found == ({reads_as} if reads_as else set())


@pytest.mark.parametrize(("used", "free"), [
    ("1.1", "1.10"), ("1.10", "1.1"), ("2026.1", "2026.10"), ("7", "007"), ("true", "True"), ("True", "true"),
    ("1", "True"), ("True", "1"), ("1000", "1e3"),
])
def test_two_text_ids_with_one_value_are_two_packs(graph_store, used, free):
    graph_store.upsert_node("Item", "a", {"pack_id": used})
    graph_store.upsert_node("Item", "b", {})
    graph_store.upsert_edge("Item", "a", "touches", "Item", "b", {"pack_id": used})

    assert graph_store.has_pack_rows(used) is True
    assert graph_store.has_pack_rows(free) is False


@pytest.mark.parametrize("raw", ["1.50", "0.000010", "1.5e1", "123456789012345678"])
def test_a_number_tag_is_found_in_each_spelling(graph_store, raw):
    """PostgreSQL keeps the spelling of a number. A traversal shows ``str()``
    of the decoded number."""
    graph_store.upsert_node("Item", "a", {})
    graph_store.upsert_node("Item", "b", {})
    graph_store.upsert_edge("Item", "a", "touches", "Item", "b", {})
    set_edge_properties(graph_store, '{"pack_id": ' + raw + "}")

    assert graph_store.has_pack_rows(str(json.loads(raw))) is True
    assert graph_store.has_pack_rows("77") is False


def test_has_pack_rows_accepts_every_id(graph_store):
    for pack_id in ("9" * 40, "9" * 400, "9" * 5000, "1e999", "nan", "1_000", "a.b-c"):
        assert graph_store.has_pack_rows(pack_id) is False


def test_has_pack_rows_skips_a_malformed_row(tmp_path):
    """A row that is not JSON has no tag. It does not hide the good rows."""
    store = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        store.upsert_node("Item", "a", {})
        store.upsert_node("Item", "b", {})
        store.upsert_edge("Item", "a", "touches", "Item", "b", {})
        store.upsert_edge("Item", "b", "touches", "Item", "a", {"pack_id": "p"})
        # #822: the edge pack index rejects malformed JSON. Such a row exists only in a DB without it.
        store._conn.execute("DROP INDEX idx_edges_pack")
        store._conn.execute("UPDATE graph_edges SET properties = '{bad' WHERE from_id = 'a'")
        store._conn.commit()
        assert store.has_pack_rows("p") is True
        assert store.has_pack_rows("absent") is False
    finally:
        store.close()
