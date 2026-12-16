"""The revision exclusion SQL is the same on SQLite and PostgreSQL (#841).

PostgreSQL has no version write path yet (#847). So this test seeds rows
whose ids carry the revision prefix (``vrev:``) straight into a bare graph
store, without version tables, and runs the same reads on both dialects.
It checks the shared condition, not the version tables: #809 10.1 decides
by the id prefix alone. The PostgreSQL case runs only with
``OPENCRAB_PG_TEST_URL`` (CI sets it).
"""

from __future__ import annotations

import os
import uuid

import pytest

PACK = "p1"
REV = "vrev:" + "0" * 32
# Not revisions: another reserved prefix, an upper-case look-alike (SQLite
# LIKE would match it), and a prefix without the colon.
LOOKALIKES = ("evt:" + "1" * 32, "VREV:" + "2" * 32, "vrevx")


@pytest.fixture(params=["local", "pg"])
def store(request, tmp_path):
    if request.param == "local":
        from opencrab.stores.local_graph_store import LocalGraphStore

        s = LocalGraphStore(str(tmp_path / "graph.db"))
        yield s
        s.close()
        return
    pg_url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not pg_url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"t841_{uuid.uuid4().hex[:8]}"
    s = PGGraphStore(pg_url, schema=schema)
    yield s
    s.close()
    engine = create_engine(pg_url)
    with engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    engine.dispose()


def _seed(store) -> None:
    for nid in ("a", "b", REV, *LOOKALIKES):
        store.upsert_node("Doc", nid, {"pack_id": PACK, "name": nid})
    store.upsert_edge("Doc", "a", "cites", "Doc", REV, {"pack_id": PACK})
    store.upsert_edge("Doc", REV, "cites", "Doc", "b", {"pack_id": PACK})
    store.upsert_edge("Doc", "a", "raises", "Doc", "b", {"pack_id": PACK})
    for nid in LOOKALIKES:
        store.upsert_edge("Doc", "a", "links", "Doc", nid, {"pack_id": PACK})


def _ids(rows, key="props"):
    return {(r[key].get("node_id") or r[key].get("id")) for r in rows}


def test_listing_and_counts(store):
    _seed(store)
    expected = {"a", "b", *LOOKALIKES}
    assert _ids(store.export_nodes_scoped([PACK], 100)) == expected
    assert store.count_exported_nodes_scoped([PACK]) == len(expected)
    assert store.count_exported_nodes_scoped([PACK], include_revisions=True) == len(expected) + 1
    edges = store.export_edges_scoped([PACK], 100)
    pairs = {(_ids([e], "source_props").pop(), e["relation"], _ids([e], "target_props").pop()) for e in edges}
    assert pairs == {("a", "raises", "b"), *{("a", "links", n) for n in LOOKALIKES}}
    assert store.count_exported_edges_scoped([PACK]) == len(pairs)
    assert store.count_exported_edges_scoped([PACK], include_revisions=True) == len(pairs) + 2


@pytest.mark.parametrize("pack_ids", [None, [PACK]])
def test_neighbours_and_relations(store, pack_ids):
    _seed(store)
    kw = {} if pack_ids is None else {"pack_ids": pack_ids}
    got = {r["to_id"] if r["from_id"] == "a" else r["from_id"]
           for r in store.find_neighbors("a", direction="both", depth=2, limit=100, **kw)}
    assert REV not in got and "b" in got and set(LOOKALIKES) <= got
    assert store.find_neighbors(REV, direction="both", depth=1, limit=100, **kw) == []
    one = store.find_neighbors("a", direction="out", depth=1, limit=1, **kw)
    assert one and one[0]["to_id"] != REV
    rels = store.find_by_relations_scoped("a", ["cites"], [PACK], "out", 10)
    assert rels == []
    assert store.find_by_relations("a", ["cites"], "out", 10) == []
    assert store.find_by_relations_scoped(REV, ["cites"], [PACK], "out", 10) == []
    # Reverse direction: the revision cites "b", so "in" on "b" must skip it.
    assert store.find_by_relations_scoped("b", ["cites"], [PACK], "in", 10) == []
    assert store.find_by_relations("b", ["cites"], "in", 10) == []
    assert store.find_path("a", "b")
    assert store.find_path(REV, "b") == []
