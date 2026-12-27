"""Capped graph reads choose rows in key order and tell when rows are left out (#995, #994).

The store tests run on SQLite and PostgreSQL. The PostgreSQL case runs only with
``OPENCRAB_PG_TEST_URL`` (CI sets it). The expected rows come from an oracle that
applies the written contract to the seeded data, so it shares no SQL with the store.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import uuid
from unittest.mock import MagicMock, patch

import pytest

from opencrab.ontology.impact import ImpactEngine
from opencrab.stores import _sql_graph_base as base

ROUTES = ["one_statement_size", "walk", "index_pair"]
LEVER = ["raises", "lowers", "stabilizes", "optimizes"]


@pytest.fixture(params=["sqlite", "pg"])
def store(request, tmp_path):
    if request.param == "sqlite":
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

    schema = f"t995_{uuid.uuid4().hex[:8]}"
    s = PGGraphStore(pg_url, schema=schema)
    yield s
    s.close()
    engine = create_engine(pg_url)
    with engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    engine.dispose()


@pytest.fixture
def local(tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore

    s = LocalGraphStore(str(tmp_path / "local.db"))
    yield s
    s.close()


def _raw(store, sql: str, params: dict | None = None) -> list:
    """Run one statement on the store's own tables, below its write API."""
    if store._dialect.name == "sqlite":
        rows = store._conn.execute(sql, params or {}).fetchall()
        store._conn.commit()
        return rows
    with store._engine.begin() as conn:
        result = conn.execute(store._text(sql), params or {})
        return result.fetchall() if result.returns_rows else []


def _seed(store, nodes: list[tuple], edges: list[tuple]) -> None:
    """nodes: (id, pack, space). edges: (from, relation, to, pack). One insert for each
    table, because the write API would take most of the test time."""
    cast = "CAST(:props AS jsonb)" if store._dialect.name == "postgres" else ":props"

    def props(pack, **more):
        return json.dumps(more if pack is None else {**more, "pack_id": pack})

    writes = [
        (f"INSERT INTO {store._table('graph_nodes')} (node_type, node_id, space_id, properties)"
         f" VALUES ('Item', :i, :space, {cast})",
         [{"i": i, "space": space, "props": props(pack, id=i)} for i, pack, space in nodes]),
        (f"INSERT INTO {store._table('graph_edges')} (from_type, from_id, relation, to_type, to_id, properties)"
         f" VALUES ('Item', :a, :r, 'Item', :b, {cast})",
         [{"a": a, "r": r, "b": b, "props": props(pack)} for a, r, b, pack in edges]),
    ]
    for sql, rows in writes:
        if not rows:
            continue
        if store._dialect.name == "sqlite":
            store._conn.executemany(sql, rows)
            store._conn.commit()
        else:
            with store._engine.begin() as conn:
                conn.execute(store._text(sql), rows)


def _node_ids(rows: list[dict]) -> list[str]:
    return [r["props"]["id"] for r in rows]


def _edge_keys(rows: list[dict]) -> list[tuple]:
    return [(r["source_props"]["id"], r["relation"], r["target_props"]["id"]) for r in rows]


def _related(rows: list[dict]) -> list[tuple]:
    return [(r["relation_type"], r["properties"]["id"]) for r in rows]


def _use_route(monkeypatch, route: str) -> None:
    """Make a small store take the route that a large one takes."""
    monkeypatch.setattr(base, "_LEAST_ID_PAGE", 3)
    if route == "one_statement_size":
        return
    monkeypatch.setattr(base, "_SMALL_SCOPE", 0)
    monkeypatch.setattr(base, "_WALK_ROWS", 10_000 if route == "walk" else 2)


def _random_graph(rng: random.Random) -> tuple[list[tuple], list[tuple]]:
    names = [f"{rng.choice(['a', 'B', '_', 'é', '가', '-', 'vrev:', 'VREV:', 'z'])}{k}" for k in range(rng.randrange(1, 45))]
    nodes = [(n, rng.choice(["p", "p", "q", "r", None]), rng.choice(["s", "t", None])) for n in names]
    edges = {}
    for _ in range(rng.randrange(0, 120)):
        a, b = rng.choice(names[:8]) if rng.random() < 0.5 else rng.choice(names), rng.choice(names)
        edges[a, rng.choice(["r", "R", "x"]), b] = rng.choice(["p", None, None, "q"])
    return nodes, [(*key, pack) for key, pack in edges.items()]


def _want_nodes(nodes, packs, space=None):
    return sorted(i for i, p, s in nodes if p in packs and not i.startswith("vrev:") and space in (None, s))


def _want_edges(nodes, edges, packs, revisions=False, owners=None):
    pack = {i: p for i, p, _s in nodes}
    if owners is not None:
        edges = [e for e in edges if (e[3] or pack[e[0]]) in owners]
    return sorted(
        (a, r, b) for a, r, b, p in edges
        if pack[a] in packs and pack[b] in packs and (p is None or p in packs)
        and (revisions or not (a.startswith("vrev:") or b.startswith("vrev:")))
    )


class TestOrder:
    @pytest.mark.parametrize("route", ROUTES)
    def test_lists_match_the_oracle(self, store, monkeypatch, route):
        _use_route(monkeypatch, route)
        if store._dialect.name == "sqlite":
            # The first write of the store API makes it, and _seed does not use that API.
            store._ensure_edge_pack_index(store._conn)
        rng = random.Random(995)
        for _round in range(12):
            _raw(store, f"DELETE FROM {store._table('graph_edges')}")
            _raw(store, f"DELETE FROM {store._table('graph_nodes')}")
            nodes, edges = _random_graph(rng)
            _seed(store, nodes, edges)
            for packs in (["p"], ["q", "p"], ["none"], ["p", "q", "r"]):
                for limit in (1, 2, 5, 1000):
                    want = _want_nodes(nodes, packs)
                    assert _node_ids(store.export_nodes_scoped(packs, limit)) == want[:limit]
                    in_space = _want_nodes(nodes, packs, "s")
                    assert _node_ids(store.export_nodes_scoped(packs, limit, space="s")) == in_space[:limit]
                    keys = _want_edges(nodes, edges, packs)
                    assert _edge_keys(store.export_edges_scoped(packs, limit)) == keys[:limit]
                    keys = _want_edges(nodes, edges, packs, revisions=True)
                    assert _edge_keys(store.export_edges_scoped(packs, limit, include_revisions=True)) == keys[:limit]
                    for owners in (["p"], ["r", "q"], ["none"], []):  # #1297
                        for revisions in (False, True):
                            got = store.export_edges_scoped(packs, limit, include_revisions=revisions, owner_packs=owners)
                            keys = _want_edges(nodes, edges, packs, revisions, owners)
                            assert _edge_keys(got) == keys[:limit]

    def test_relation_lookups_match_the_oracle(self, store):
        rng = random.Random(994)
        for _round in range(12):
            _raw(store, f"DELETE FROM {store._table('graph_edges')}")
            _raw(store, f"DELETE FROM {store._table('graph_nodes')}")
            nodes, edges = _random_graph(rng)
            _seed(store, nodes, edges)
            anchor = nodes[0][0]
            relations = ["x", "R", "r", "R"]
            for packs in (["p"], ["p", "q", "r"], None):
                usable = (
                    _want_edges(nodes, edges, packs) if packs
                    else sorted((a, r, b) for a, r, b, _p in edges if "vrev:" not in (a[:5], b[:5]))
                )
                out = sorted((r, b) for a, r, b in usable if a == anchor)
                into = sorted((r, a) for a, r, b in usable if b == anchor)
                for direction, want in (("out", out), ("in", into), ("both", out + into)):
                    for limit in (1, 3, 1000):
                        got = (
                            store.find_by_relations_scoped(anchor, relations, packs, direction, limit) if packs
                            else store.find_by_relations(anchor, relations, direction, limit)
                        )
                        assert _related(got) == want[:limit]

    def test_a_long_relation_list_is_one_order(self, store):
        """SQLite refuses a statement of more than 500 SELECTs."""
        relations = [f"r{k:03d}" for k in range(300)]
        _seed(store, [("hub", "p", "s"), ("a", "p", "s"), ("b", "p", "s")],
              [("hub", r, "a", "p") for r in relations[::60]] + [("b", r, "hub", "p") for r in relations[::60]])
        want = [(r, "a") for r in relations[::60]] + [(r, "b") for r in relations[::60]]
        for limit in (1, 3, 4, 6, 100):
            assert _related(store.find_by_relations("hub", relations, "both", limit)) == want[:limit]
            assert _related(store.find_by_relations_scoped("hub", relations, ["p"], "both", limit)) == want[:limit]

    def test_an_update_that_moves_a_row_does_not_change_the_choice(self, store):
        """On PostgreSQL the long value moves the row to another page."""
        ids = [f"n{i:02d}" for i in range(30)]
        _seed(store, [("hub", "p", "s"), *((i, "p", "s") for i in ids)], [])
        for i in ids:
            store.upsert_edge("Item", "hub", "raises", "Item", i, {"pack_id": "p", "note": "x" * 1500})

        def results():
            return (
                _related(store.find_by_relations_scoped("hub", LEVER, ["p"], "out", 20)),
                _related(store.find_by_relations("hub", LEVER, "out", 20)),
                _edge_keys(store.export_edges_scoped(["p"], 20)),
                _node_ids(store.export_nodes_scoped(["p"], 20)),
            )

        before = results()
        place = f"SELECT (ctid::text::point)[0] FROM {store._table('graph_edges')} WHERE to_id='n01'"
        old_page = _raw(store, place) if store._dialect.name == "postgres" else None
        store.update_edge(
            "Item", "hub", "raises", "Item", "n01", {"pack_id": "p", "note": "y" * 1600},
            expected_current_digest=store.get_edge_digest("hub", "raises", "n01"), owner_pack_id="p",
        )
        if old_page is not None:
            assert _raw(store, place) != old_page, "the update must move the row to another page"

        assert results() == before
        assert before[0] == before[1] == [("raises", i) for i in ids[:20]]
        assert before[2] == [("hub", "raises", i) for i in ids[:20]]

    @pytest.mark.parametrize("route", ROUTES)
    def test_order_is_by_code_point(self, store, monkeypatch, route):
        """The ids sort differently under a locale collation."""
        _use_route(monkeypatch, route)
        ids = ["b", "B", "a", "_x", "가", "나", "é", "-1", "Z"]
        _seed(store, [("hub", "p", "s"), *((i, "p", "s") for i in ids)], [("hub", "r", i, "p") for i in ids])
        want = ["-1", "B", "Z", "_x", "a", "b", "é"]

        assert _node_ids(store.export_nodes_scoped(["p"], 6)) == want[:6]
        assert [k[2] for k in _edge_keys(store.export_edges_scoped(["p"], 7))] == want
        assert [i for _r, i in _related(store.find_by_relations_scoped("hub", ["r"], ["p"], "out", 7))] == want
        assert [i for _r, i in _related(store.find_by_relations("hub", ["r"], "out", 7))] == want


class TestDamagedAndOldRows:
    @pytest.mark.parametrize("scoped", [True, False])
    def test_relation_lookup_reads_past_damaged_rows(self, store, scoped):
        """A caller asks for one row more than it shows. A damaged row must not
        use up a place, or the caller would miss that more rows exist."""
        ids = [f"n{i:02d}" for i in range(12)]
        _seed(store, [("hub", "p", "s"), *((i, "p", "s") for i in ids)], [("hub", "r", i, "p") for i in ids])
        nodes, edges = store._table("graph_nodes"), store._table("graph_edges")
        damaged = '{"pack_id": "p", "pack_id": "p"}'
        if store._dialect.name == "postgres":
            damaged = '["p"]'  # jsonb drops a repeated key, so use a value that is not an object
        _raw(store, f"UPDATE {edges} SET properties='{damaged}' WHERE to_id IN ('n00', 'n01', 'n02')")
        if store._dialect.name == "sqlite":
            _raw(store, f"UPDATE {nodes} SET properties='{damaged}' WHERE node_id='n03'")
        first = 4 if store._dialect.name == "sqlite" else 3

        got = (
            store.find_by_relations_scoped("hub", ["r"], ["p"], "out", 3) if scoped
            else store.find_by_relations("hub", ["r"], "out", 3)
        )

        assert [i for _r, i in _related(got)] == ids[first:first + 3]

    def test_a_later_relation_does_not_fill_the_place_of_a_damaged_row(self, store):
        """The first relation is cut at the limit, and one of its rows is damaged. Its
        next row comes before every row of the second relation."""
        ids = ["n0", "n1", "n2"]
        _seed(store, [("hub", "p", "s"), *((i, "p", "s") for i in ids)],
              [*(("hub", "affects", i, "p") for i in ids), *(("hub", "raises", i, "p") for i in ids)])
        damaged = '["p"]' if store._dialect.name == "postgres" else '{"pack_id": "p", "pack_id": "p"}'
        _raw(store, f"UPDATE {store._table('graph_edges')} SET properties='{damaged}'"
                    " WHERE relation='affects' AND to_id='n0'")

        got = store.find_by_relations("hub", ["raises", "affects"], "out", 2)

        assert _related(got) == [("affects", "n1"), ("affects", "n2")]

    def test_old_table_with_one_id_in_two_types_lists_each_row_once(self):
        """The old key is (node_type, node_id), so one id can fall on both sides of a page."""
        from tests.test_sql_graph_base import _legacy_double

        store = _legacy_double()
        rows = [("A", f"n{i:04d}") for i in range(99)] + [("A", "x"), ("B", "x"), ("A", "z")]
        for node_type, node_id in rows:
            props = json.dumps({"pack_id": "p", "id": node_id})
            store._conn.execute("INSERT INTO graph_nodes(node_type,node_id,properties) VALUES (?,?,?)",
                                (node_type, node_id, props))
        for node_id in ("x", "z"):
            store._conn.execute("INSERT INTO graph_edges VALUES ('A',?,'r','A','n0000','{}')", (node_id,))
        store._conn.commit()

        listed = [(r["node_type"], r["props"]["id"]) for r in store.export_nodes_scoped(["p"], 101)]
        assert listed == sorted(rows, key=lambda r: (r[1], r[0]))[:101]
        assert _edge_keys(store.export_edges_scoped(["p"], 2)) == [("x", "r", "n0000"), ("z", "r", "n0000")]

    def test_damaged_edge_keeps_the_fast_route(self, local, monkeypatch):
        """The pack index of the edges is optional. Without it an edge can hold text that
        is not JSON. That edge must not send a wide list to the slow statement."""
        _use_route(monkeypatch, "walk")
        _seed(local, [(f"n{i}", "p", "s") for i in range(4)], [("n0", "r", "n1", "p"), ("n2", "r", "n3", "p")])
        _raw(local, "DROP INDEX IF EXISTS idx_edges_pack")
        _raw(local, "UPDATE graph_edges SET properties='{broken' WHERE from_id='n0'")
        ran = _spy(local, monkeypatch)

        rows = local.export_edges_scoped(["p"], 5)

        assert _edge_keys(rows) == [("n0", "r", "n1"), ("n2", "r", "n3")]
        assert [r.get("property_decode_error", False) for r in rows] == [True, False]
        assert not any("ORDER BY e.from_id" in sql for sql, _params, _rows in ran)
        # The source ids of a pack's edges come from the missing index (#1297).
        owned = local.export_edges_scoped(["p"], 5, owner_packs=["p"])
        assert _edge_keys(owned) == [("n0", "r", "n1"), ("n2", "r", "n3")]
        assert any("ORDER BY e.from_id" in sql for sql, _params, _rows in ran)

    @pytest.mark.parametrize("limit", [2**63 - 1, 2**63])
    def test_the_largest_limit_reads_all_edges_without_the_pack_index(self, store, limit):
        """#1297: the tool asks for one edge more than its limit, and SQL has no such integer."""
        _seed(store, [("a", "p", "s"), ("b", "p", "s")], [("a", "r", "b", "p")])
        for owners in (None, ["p"]):
            assert _edge_keys(store.export_edges_scoped(["p"], limit, owner_packs=owners)) == [("a", "r", "b")]

    def test_an_edge_with_a_false_pack_belongs_to_the_pack_of_its_source(self, store):
        """#1297: the scope rule reads such a value as no pack."""
        _seed(store, [("a", "p", "s"), ("b", "q", "s")],
              [("a", f"r{i}", "b", pack) for i, pack in enumerate(["", 0, False, "q", "p"])])

        def listed(*owners):
            return [k[1] for k in _edge_keys(store.export_edges_scoped(["p", "q"], 9, owner_packs=list(owners)))]

        assert (listed("p"), listed("q")) == (["r0", "r1", "r2", "r4"], ["r3"])
        assert (listed(""), listed("0"), listed("false")) == ([], [], [])


def _spy(store, monkeypatch) -> list:
    ran: list = []
    fetch_all = store._fetch_all

    def spy(sql, params):
        rows = fetch_all(sql, params)
        ran.append((sql, params, rows))
        return rows

    monkeypatch.setattr(store, "_fetch_all", spy)
    return ran


class TestCost:
    def _wide(self, store) -> None:
        nodes = [(f"a{i:04d}", "early", "s") for i in range(1500)] + [(f"z{i:04d}", "late", "s") for i in range(1500)]
        edges = [("z0000", "r", f"z{i:04d}", "late") for i in range(1, 1500)] + [("z0001", "r", "z0002", "late")]
        _seed(store, nodes, edges)

    def test_a_large_scope_reads_few_rows(self, local, monkeypatch):
        """The late pack sorts after every row of the early one. The list must find it
        from indexes and read properties for about one page."""
        monkeypatch.setattr(base, "_SMALL_SCOPE", 500)
        self._wide(local)
        ran = _spy(local, monkeypatch)

        assert _node_ids(local.export_nodes_scoped(["late"], 5)) == [f"z{i:04d}" for i in range(5)]
        assert _edge_keys(local.export_edges_scoped(["late"], 5)) == [("z0000", "r", f"z{i:04d}") for i in range(1, 6)]

        with_properties = [len(rows) for sql, _params, rows in ran if "properties FROM" in sql or "e.properties" in sql]
        assert with_properties and max(with_properties) <= base._LEAST_ID_PAGE
        for sql, params, _rows in ran:
            plan = [row[3] for row in local._conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
            for step in plan:
                bare_scan = step.startswith("SCAN graph_") or step.startswith(("SCAN e", "SCAN a", "SCAN b"))
                assert not bare_scan or "INDEX" in step, step
            if "+rowid IN" in sql:
                assert any("USING COVERING INDEX" in step for step in plan)
            assert len(params) <= 999

    def test_a_large_scope_is_not_read_whole(self, local, monkeypatch):
        """The early pack fills its first page from the walk, so nothing else is read. The
        late pack is not on the walk, and the walk must stop at its bound."""
        monkeypatch.setattr(base, "_SMALL_SCOPE", 500)
        self._wide(local)
        page = base._LEAST_ID_PAGE
        ran = _spy(local, monkeypatch)

        assert _node_ids(local.export_nodes_scoped(["early"], 5)) == [f"a{i:04d}" for i in range(5)]
        assert sum(len(rows) for _sql, _params, rows in ran) < 3 * page

        del ran[:]
        local.export_nodes_scoped(["late"], 5)
        bounds = [params["after"] for sql, params, _rows in ran if "LIMIT :size" in sql]
        assert bounds == [f"a{10 * page - 1:04d}"]

    @pytest.mark.parametrize("small", [True, False])
    def test_the_edges_of_one_pack_are_found_from_indexes(self, local, monkeypatch, small):
        """#1297: the pack is a small part of the readable scope. Its own edges also start
        at nodes of another pack, and those nodes are not on the first page."""
        monkeypatch.setattr(base, "_SMALL_SCOPE", 500 if small else 0)
        self._wide(local)
        _seed(local, [(f"y{i}", "tiny", "s") for i in range(3)],
              [("y0", "r", "a0000", "tiny"), ("y1", "r", "y2", None), ("z1400", "r", "y0", "tiny")])
        local._ensure_edge_pack_index(local._conn)
        ran = _spy(local, monkeypatch)

        readable = ["early", "late", "tiny"]
        rows = local.export_edges_scoped(readable, 5, owner_packs=["tiny"])

        assert _edge_keys(rows) == [("y0", "r", "a0000"), ("y1", "r", "y2"), ("z1400", "r", "y0")]
        assert max(len(found) for sql, _params, found in ran if "e.properties" in sql) <= 5
        assert any("DISTINCT from_id" in sql for sql, _params, _rows in ran) is not small
        for sql, params, _rows in ran:
            for row in local._conn.execute("EXPLAIN QUERY PLAN " + sql, params):
                step = row[3]
                assert "INDEX" in step or not step.startswith(("SCAN graph_", "SCAN e", "SCAN a", "SCAN b")), step
                # The walk follows the source index, so it can stop when a page is full.
                assert "DISTINCT from_id" not in sql or "TEMP B-TREE" not in step, step

    def test_a_small_scope_does_not_walk_the_table(self, local, monkeypatch):
        self._wide(local)
        _seed(local, [("zz1", "tiny", "s"), ("zz2", "tiny", "s")], [("zz1", "r", "zz2", "tiny")])
        ran = _spy(local, monkeypatch)

        assert _node_ids(local.export_nodes_scoped(["tiny"], 100)) == ["zz1", "zz2"]
        assert _edge_keys(local.export_edges_scoped(["tiny"], 200)) == [("zz1", "r", "zz2")]

        for sql, params, _rows in ran:
            plan = " ".join(row[3] for row in local._conn.execute("EXPLAIN QUERY PLAN " + sql, params))
            assert "SCAN graph_" not in plan and "SCAN e" not in plan, plan

    def test_relation_lookup_follows_the_key_index(self, local, monkeypatch):
        """The outgoing side of a hub must stop at the limit, not sort every edge."""
        self._wide(local)
        ran = _spy(local, monkeypatch)

        assert len(local.find_by_relations_scoped("z0000", ["r", "raises"], ["late"], "out", 21)) == 21
        assert len(local.find_by_relations("z0000", ["r", "raises"], "out", 21)) == 21

        assert len(ran) == 2  # one statement each, so the far node is not read again
        for sql, params, _rows in ran:
            plan = " ".join(row[3] for row in local._conn.execute("EXPLAIN QUERY PLAN " + sql, params))
            assert "TEMP B-TREE" not in plan

    @pytest.mark.parametrize("read", ["export_nodes_scoped", "export_edges_scoped"])
    @pytest.mark.parametrize("route", ROUTES)
    def test_a_write_between_the_queries_is_not_seen(self, local, tmp_path, monkeypatch, read, route):
        _use_route(monkeypatch, route)
        _seed(local, [(f"n{i}", "p", "s") for i in range(9)], [(f"n{i}", "r", f"n{i + 1}", "p") for i in range(8)])
        before = getattr(local, read)(["p"], 100)
        fetch_all, writes = local._fetch_all, []

        def spy(sql, params):
            rows = fetch_all(sql, params)
            if not writes:
                writes.append(1)
                other = sqlite3.connect(tmp_path / "local.db")
                other.execute("DELETE FROM graph_edges WHERE from_id='n1'")
                other.execute("DELETE FROM graph_nodes WHERE node_id='n0'")
                other.commit()
                other.close()
            return rows

        monkeypatch.setattr(local, "_fetch_all", spy)
        assert getattr(local, read)(["p"], 100) == before
        monkeypatch.undo()
        assert getattr(local, read)(["p"], 100) != before


# ---------------------------------------------------------------------------
# What the caller is told
# ---------------------------------------------------------------------------


class _Broken:
    """A graph store whose reads fail with a text that must not reach the caller."""

    available = True

    def __init__(self, inner, *names):
        self._inner, self._names = inner, names

    def __getattr__(self, name):
        if name in self._names:
            return self._fail
        return getattr(self._inner, name)

    def _fail(self, *_args, **_kwargs):
        raise sqlite3.OperationalError("secret path /data/graph.db")


@pytest.fixture
def star(local):
    """Return a function that seeds a lever with N readable outcomes and M unreadable ones."""

    def seed(outcomes: int, hidden: int = 0, relation: str = "raises"):
        nodes = [{"node_type": "Lever", "node_id": "lev", "space_id": "lever", "properties": {"pack_id": "p"}}]
        nodes += [{"node_type": "Outcome", "node_id": f"o{i:03d}", "space_id": "outcome",
                   "properties": {"pack_id": "p" if i < outcomes else "secret"}} for i in range(outcomes + hidden)]
        local.upsert_nodes_batch(nodes)
        local.upsert_edges_batch([
            {"from_type": "Lever", "from_id": "lev", "relation": relation, "to_type": "Outcome",
             "to_id": f"o{i:03d}", "properties": {}} for i in range(outcomes + hidden)])
        return local

    return seed


class TestImpact:
    KEYS = {"node_id", "change_type", "found", "space", "node_type", "triggered_impacts", "affected_nodes",
            "affected_spaces", "summary"}

    @pytest.mark.parametrize("count, nodes_cut, spaces_cut", [
        (1, False, False), (20, False, False), (21, True, False), (50, True, False), (51, True, True),
    ])
    def test_tells_which_list_is_cut(self, star, count, nodes_cut, spaces_cut):
        got = ImpactEngine(star(count, hidden=60)).analyse("lev", pack_ids=["p"]).to_dict()

        assert len(got["affected_nodes"]) == min(count, 20)
        assert got.get("affected_nodes_truncated") is (True if nodes_cut else None)
        assert got.get("affected_spaces_truncated") is (True if spaces_cut else None)
        assert set(got) - self.KEYS == {
            *(["affected_nodes_truncated"] if nodes_cut else []), *(["affected_spaces_truncated"] if spaces_cut else [])}

    def test_the_extra_neighbour_does_not_change_the_spaces(self, star):
        """The 51st neighbour only tells that more exist."""
        graph = star(50)
        engine = ImpactEngine(graph)
        before = engine.analyse("lev", pack_ids=["p"]).to_dict()
        graph.upsert_node("Policy", "zzz", {"pack_id": "p"}, space_id="policy")
        graph.upsert_edge("Lever", "lev", "raises", "Policy", "zzz", {})

        after = engine.analyse("lev", pack_ids=["p"]).to_dict()

        assert after.pop("affected_spaces_truncated") is True
        assert after == before

    def test_a_failed_read_differs_from_no_neighbours(self, star, caplog):
        graph = star(2)
        absent = ImpactEngine(graph).analyse("missing", pack_ids=["p"]).to_dict()
        assert "graph_error" not in absent
        for broken in (["find_neighbors"], ["get_node_by_id_scoped"], ["find_neighbors", "get_node_by_id_scoped"]):
            caplog.clear()
            got = ImpactEngine(_Broken(graph, *broken)).analyse("lev", pack_ids=["p"]).to_dict()
            assert got["graph_error"] == "graph read failed (OperationalError)"
            assert "secret" not in json.dumps(got)
            assert "none detected" not in got["summary"] and "not found" not in got["summary"]
            # Without the node there is nothing to classify (#1072).
            read = "get_node_by_id_scoped" not in broken
            assert got["found"] is (True if read else None) and bool(got["triggered_impacts"]) is read
            assert any(r.levelname == "WARNING" for r in caplog.records)

    def test_an_unavailable_store_is_not_an_empty_graph(self):
        graph = MagicMock(available=False)
        got = ImpactEngine(graph).analyse("lev", pack_ids=["p"]).to_dict()
        assert got["graph_error"] == "graph store is unavailable" and got["found"] is None
        assert got["affected_nodes"] == got["triggered_impacts"] == []

    def test_an_unreadable_node_looks_absent(self, star):
        engine = ImpactEngine(star(3, hidden=1))
        hidden = engine.analyse("o003", pack_ids=["p"]).to_dict()
        absent = engine.analyse("nope", pack_ids=["p"]).to_dict()
        assert json.dumps(hidden).replace("o003", "nope") == json.dumps(absent)
        assert absent["found"] is False and absent["triggered_impacts"] == []

    def test_mcp_and_rest_return_the_same_body(self, star, monkeypatch):
        from apps.api import main as api
        from opencrab.mcp import tools

        engine = ImpactEngine(star(51))
        monkeypatch.setattr(tools, "_get_context", lambda: {"impact": engine})
        monkeypatch.setattr(tools, "_current_read_scope", lambda _ctx: {"p"})
        monkeypatch.setattr(api, "read_scope", lambda _sql, _principal: {"p"})
        for name in ("_log_event", "_meter_call"):
            monkeypatch.setattr(api, name, MagicMock())
        rest = api.analyse_impact(api.ImpactRequest(node_id="lev", change_type="update"), auth=MagicMock(),
                                  ctx=MagicMock(impact=engine))
        assert rest == tools.ontology_impact("lev")
        assert rest["affected_nodes_truncated"] is rest["affected_spaces_truncated"] is True


class TestLever:
    @pytest.mark.parametrize("relation, field, listed, cap", [
        ("raises", "predicted_outcome_changes_truncated", "predicted_outcome_changes", 20),
        ("affects", "affected_outcomes_truncated", "affected_outcomes", 20),
    ])
    @pytest.mark.parametrize("extra", [0, 1])
    def test_tells_when_a_list_is_cut(self, star, relation, field, listed, cap, extra):
        engine = ImpactEngine(star(cap + extra, hidden=30, relation=relation))
        got = engine.lever_simulate("lev", "raises", 0.5, pack_ids=["p"])
        assert [r["node_id"] for r in got[listed]] == [f"o{i:03d}" for i in range(cap)]
        assert {k for k in got if k.endswith("_truncated")} == ({field} if extra else set())

    @pytest.mark.parametrize("outcomes, concepts", [(0, 10), (0, 11), (20, 200), (21, 200), (200, 3), (200, 200)])
    def test_affects_lists_outcomes_and_concepts_apart(self, star, outcomes, concepts):
        # 개념의 id가 앞이라, 한 번에 자르면 결과가 목록에 들지 못한다.
        graph = star(outcomes, relation="affects")
        graph.upsert_nodes_batch([
            {"node_type": "Concept", "node_id": f"c{i:03d}", "space_id": "concept", "properties": {"pack_id": "p"}}
            for i in range(concepts)])
        graph.upsert_edges_batch([
            {"from_type": "Lever", "from_id": "lev", "relation": "affects", "to_type": "Concept",
             "to_id": f"c{i:03d}", "properties": {}} for i in range(concepts)])
        got = ImpactEngine(graph).lever_simulate("lev", "raises", 0.5, pack_ids=["p"])
        assert got["predicted_outcome_changes"] == []
        assert [r["node_id"] for r in got["affected_outcomes"]] == [f"o{i:03d}" for i in range(min(outcomes, 20))]
        assert [r["node_id"] for r in got["affected_concepts"]] == [f"c{i:03d}" for i in range(min(concepts, 10))]
        assert all(set(r) == {"node_id", "node_type", "name", "basis_missing"} for r in got["affected_outcomes"])
        assert {k for k in got if k.endswith("_truncated")} == {
            *(["affected_outcomes_truncated"] if outcomes > 20 else []),
            *(["affected_concepts_truncated"] if concepts > 10 else [])}

    def test_a_failed_read_differs_from_no_relations(self, star):
        graph = star(2)
        absent = ImpactEngine(graph).lever_simulate("missing", "raises", 0.5, pack_ids=["p"])
        assert "graph_error" not in absent
        for name in ("find_by_relations_scoped", "get_node_by_id_scoped"):
            got = ImpactEngine(_Broken(graph, name)).lever_simulate("lev", "raises", 0.5, pack_ids=["p"])
            assert got["graph_error"] == "graph read failed (OperationalError)"
            assert "secret" not in json.dumps(got)
            read = name != "get_node_by_id_scoped"
            assert (got["found"], got["is_lever"], got["node_type"]) == (
                (True, True, "Lever") if read else (None, None, None))
        down = ImpactEngine(MagicMock(available=False)).lever_simulate("lev", "raises", 0.5, pack_ids=["p"])
        assert down["graph_error"] == "graph store is unavailable" and down["found"] is None


class TestListTools:
    @pytest.fixture
    def list_edges(self, local, monkeypatch):
        from opencrab.mcp import tools

        monkeypatch.setattr(tools, "_current_read_scope", lambda _ctx: {"p"})
        with patch("opencrab.mcp.tools._get_context", return_value={"graph": local, "sql": None}):
            yield tools.ontology_list_edges

    def _seed(self, store, readable: int, hidden: int = 0) -> None:
        total = readable + hidden
        _seed(store, [(f"n{i}", "p", "s") for i in range(total + 1)],
              [(f"n{i}", "r", f"n{i + 1}", "p" if i < readable else "secret") for i in range(total)])

    def test_tells_when_more_edges_exist(self, local, list_edges):
        self._seed(local, readable=4, hidden=5)
        cut = list_edges(limit=3)
        assert cut["truncated"] is True and cut["total"] == len(cut["edges"]) == 3
        for limit in (4, 5, 200):
            whole = list_edges(limit=limit)
            assert "truncated" not in whole and whole["total"] == 4

    def test_a_limit_of_zero_is_an_empty_page_and_a_negative_one_is_refused(self, local, list_edges):
        self._seed(local, readable=2)
        assert list_edges(limit=0) == {"edges": [], "total": 0, "pack_id_filter": None}
        assert list_edges(limit=-1) == {"error": "limit must be an integer >= 0"}

    def test_a_whole_float_is_a_limit(self, local, list_edges):
        """JSON Schema lets a client send 2.0 for an integer."""
        from opencrab.mcp import tools

        self._seed(local, readable=130)
        for limit in (2, 101):
            assert list_edges(limit=float(limit)) == list_edges(limit=limit)
            nodes = tools.ontology_list_nodes(limit=float(limit))
            assert nodes == tools.ontology_list_nodes(limit=limit) and len(nodes["nodes"]) == limit

    @pytest.mark.parametrize("damaged", ["n0", "n2"])
    def test_a_damaged_edge_does_not_hide_the_cut(self, local, list_edges, damaged):
        """n0 is on the page. n2 is the extra row that only tells that more exist."""
        self._seed(local, readable=4)
        _raw(local, "UPDATE graph_edges SET properties='[]' WHERE from_id=:i", {"i": damaged})
        got = list_edges(limit=2)
        assert got["truncated"] is True
        assert got["total"] == (1 if damaged == "n0" else 2)
        assert got.get("property_decode_error_count") == (1 if damaged == "n0" else None)

    def test_rest_views_tell_when_rows_are_left_out(self, local, monkeypatch):
        from apps.api import main as api

        self._seed(local, readable=4, hidden=2)
        monkeypatch.setattr(api, "read_scope", lambda _sql, _principal: {"p"})
        ctx = MagicMock(graph=local)
        assert "truncated" not in api.list_edges(auth=MagicMock(), ctx=ctx)
        assert "truncated" not in api.list_nodes(auth=MagicMock(), ctx=ctx)
        # A scope that is as large as the cap is complete.
        monkeypatch.setattr(api, "EDGE_VIZ_LIMIT", 4)
        monkeypatch.setattr(api, "NODE_VIZ_LIMIT", 7)
        assert "truncated" not in api.list_edges(auth=MagicMock(), ctx=ctx)
        assert "truncated" not in api.list_nodes(auth=MagicMock(), ctx=ctx)
        monkeypatch.setattr(api, "EDGE_VIZ_LIMIT", 3)
        monkeypatch.setattr(api, "NODE_VIZ_LIMIT", 3)
        edges = api.list_edges(auth=MagicMock(), ctx=ctx)
        nodes = api.list_nodes(auth=MagicMock(), ctx=ctx)
        assert edges["truncated"] is nodes["truncated"] is True
        assert edges["total"] == nodes["total"] == 3
        # The degree counts the edges of the view, not the extra one that was read.
        assert sum(n["degree_in_view"] for n in nodes["nodes"]) == 5
