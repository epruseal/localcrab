"""Order, conditions, offset and pack family of the node and edge lists (#583, #779).

The expected rows come from an oracle in Python that applies the written rules to
the seeded values, so it shares no SQL with the stores. The layouts are one file
for each store, one file for both, and PostgreSQL (with ``OPENCRAB_PG_TEST_URL``).
"""

from __future__ import annotations

import os
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.grammar.manifest import SPACES
from opencrab.mcp import tools
from opencrab.mcp.tools._registry import _REGISTRY
from opencrab.pack.ownership import create_pack
from opencrab.services import node_listing
from opencrab.stores import _sql_doc_base
from opencrab.stores import _sql_graph_base as graph_base
from opencrab.stores.sql_store import SQLStore

FAMILY = "conv"
MEMBERS = ["conv", "conv-a", "conv.b"]
OTHERS = ["convx", "other"]
FOREIGN = "conv-secret"
INT64 = 2**63

# Every kind of value that a property can hold, with ties and both edges of the range.
VALUES: list[Any] = [
    0, 1, 1.0, -1, 2, 10, 0.5, True, False, None, "", "0", "1", "10", "2", "true", "a", "B", "b", "é", "가", "나",
    "\U0001f600", "\uffff", [1], {"a": 1}, INT64 - 1, INT64, -INT64, -INT64 - 1, 2**53, 2**53 + 1, 1e300, -1e300,
    float(INT64), 10**17 + 16, 10**17 + 20,
    "a'b", 'a"b', "a\\b", "%", "a", "a",
]


class World:
    def __init__(self, graph, docs, sql):
        self.graph, self.docs, self.sql = graph, docs, sql
        self.alice = Principal(user_id=create_user(sql, "Alice"), is_local=False, disabled=False)
        self.bob = Principal(user_id=create_user(sql, "Bob"), is_local=False, disabled=False)
        for pack in MEMBERS + OTHERS:
            create_pack(sql, self.alice.user_id, pack, title=pack)
        create_pack(sql, self.bob.user_id, FOREIGN, title=FOREIGN)
        # (pack, space, node_id, node_type) -> properties
        self.nodes: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def add(self, pack, node_id, space="resource", node_type="Document", doc_at=None, monkeypatch=None, **props):
        props = {**props, "pack_id": pack}
        self.graph.upsert_node(node_type, node_id, dict(props), space_id=space)
        self.nodes[pack, space, node_id, node_type] = props
        if doc_at is not None:
            self.document(monkeypatch, pack, node_id, doc_at, space)

    def document(self, monkeypatch, pack, node_id, at, space="resource"):
        clock = MagicMock()
        clock.now.return_value = at
        with monkeypatch.context() as patched:
            patched.setattr(_sql_doc_base, "datetime", clock)
            self.docs.upsert_node_doc(space, "Document", node_id, {"pack_id": pack})

    def call(self, name, principal=None, **kw):
        ctx = {"graph": self.graph, "docs": self.docs, "sql": self.sql}
        with principal_scope(principal or self.alice), patch.object(tools, "_get_context", return_value=ctx):
            return getattr(tools, name)(**kw)

    def list(self, **kw):
        answer = self.call("ontology_list_nodes", **kw)
        assert "error" not in answer, answer
        return answer

    def ids(self, **kw):
        return [n["node_id"] for n in self.list(**kw)["nodes"]]


def _stores(layout, tmp_path):
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    if layout == "files":
        return LocalGraphStore(str(tmp_path / "graph.db")), LocalSQLDocStore(str(tmp_path / "doc.db")), None
    if layout == "one_file":
        from opencrab.stores._single_file import SharedSqliteFile

        (tmp_path / "single").mkdir()
        path = str(tmp_path / "single" / "single.db")
        shared = SharedSqliteFile(path)
        return LocalGraphStore(path, shared=shared), LocalSQLDocStore(path, shared=shared), None
    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"t583_{uuid.uuid4().hex[:8]}"
    return PGGraphStore(url, schema=schema), PgDocStore(url, schema=schema), (url, schema)


def _open_world(layout, tmp_path):
    graph, docs, pg = _stores(layout, tmp_path)
    sql = SQLStore(f"sqlite:///{tmp_path / 'registry.db'}")
    try:
        yield World(graph, docs, sql)
    finally:
        docs.close()
        graph.close()
        sql._engine.dispose()
        if pg:
            from sqlalchemy import create_engine, text

            engine = create_engine(pg[0])
            with engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{pg[1]}" CASCADE'))
            engine.dispose()


@pytest.fixture(params=["files", "one_file", "pg"])
def world(request, tmp_path):
    yield from _open_world(request.param, tmp_path)


@pytest.fixture
def local(tmp_path):
    yield from _open_world("files", tmp_path)


# ---------------------------------------------------------------------------
# Order, conditions and pages
# ---------------------------------------------------------------------------


def _kind(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and -INT64 <= value < INT64:
        return 0
    return 1 if isinstance(value, str) else 2


def _field(key, props, name):
    return key[3] if name == "node_type" else {**props, "id": key[2]}.get(name)


def _equal(stored, asked):
    if isinstance(asked, bool) or isinstance(stored, bool):
        return stored is asked
    return _kind(stored) == _kind(asked) < 2 and stored == asked


def _expected(nodes, packs, *, space=None, where=None, order_by=None, direction="desc"):
    """The written rules of #583 on the seeded nodes. The keys of ``nodes`` hold the identity."""
    rows = sorted(
        (item for item in nodes.items()
         if item[0][0] in packs and (space is None or item[0][1] == space)
         and all(_equal(_field(*item, name), value) for name, value in (where or {}).items())),
        key=lambda item: item[0][2],
    )
    if order_by is not None:
        groups: list[list] = [[], [], []]
        for item in rows:
            groups[_kind(_field(*item, order_by))].append(item)
        for group in groups[:2]:
            group.sort(key=lambda item: _field(*item, order_by), reverse=direction == "desc")
        rows = groups[0] + groups[1] + groups[2]
    return [key[2] for key, _props in rows]


def _seed_values(world):
    values = VALUES
    if world.graph._dialect.name == "postgres":
        # jsonb gives 1e300 back as an integer, and the first write of such a float is refused.
        values = [int(v) if isinstance(v, float) and abs(v) >= 1e16 else v for v in VALUES]
    rng = random.Random(583)
    names = [f"{rng.choice(['a', 'B', 'é', '가', '-', 'z'])}{k}" for k in range(len(values) + 6)]
    for k, node_id in enumerate(names):
        props = {"이름": values[(k * 7) % len(values)], "a.b[0]": k % 3, "flag": k % 2 == 0}
        if k < len(values):
            props["v"] = values[k]
        world.add(
            [*MEMBERS, "other"][k % 4], node_id,
            space=["resource", "concept"][k % 5 == 0], node_type=["Document", "LogEntry"][k % 3 == 0], **props,
        )
    # Another user's node holds the same values. It must never show.
    for k, value in enumerate(values):
        world.add(FOREIGN, f"foreign-{k}", v=value, 이름=value, flag=True)


CONDITIONS = [
    {}, {"v": 1}, {"v": 1.0}, {"v": "1"}, {"v": True}, {"v": False}, {"v": "a"}, {"v": "가"}, {"이름": "가"},
    {"v": INT64 - 1}, {"v": -INT64}, {"v": 2**53 + 1}, {"v": float(2**53)}, {"v": 1.0000000000000002e17}, {"v": -float(INT64)}, {"v": 0.5}, {"v": ""}, {"v": 'a"b'},
    {"v": "a\\b"}, {"a.b[0]": 1}, {"flag": True, "a.b[0]": 2}, {"node_type": "LogEntry"}, {"node_type": 1},
    {"node_type": True}, {"node_type": "LogEntry", "flag": True}, {"absent": "x"},
]


def test_order_and_conditions_match_the_written_rules(world):
    _seed_values(world)
    readable = [*MEMBERS, *OTHERS]
    for where in CONDITIONS:
        for order_by in (None, "v", "이름", "id", "node_type", "absent"):
            for direction in ("desc", "asc"):
                want = _expected(world.nodes, readable, where=where, order_by=order_by, direction=direction)
                got = world.list(where=where, order_by=order_by, direction=direction, limit=1000)
                case = (where, order_by, direction)
                assert [n["node_id"] for n in got["nodes"]] == want, case
                assert got["total"] == len(want), case
    assert _expected(world.nodes, readable, where={"v": 1}) != _expected(world.nodes, readable, where={"v": "1"})


def test_pages_join_to_the_whole_and_keep_the_total(world):
    _seed_values(world)
    for kw in ({"order_by": "v"}, {"order_by": "flag", "direction": "asc"}, {"where": {"flag": True}}, {},
               {"order_by": "v", "where": {"flag": False}, "space": "resource"}, {"pack_id": "other", "order_by": "v"}):
        packs = [kw["pack_id"]] if "pack_id" in kw else [*MEMBERS, *OTHERS]
        want = _expected(world.nodes, packs, **{k: v for k, v in kw.items() if k != "pack_id"})
        joined = []
        for offset in range(0, len(want) + 5, 5):
            page = world.list(limit=5, offset=offset, **kw)
            assert page["total"] == len(want), (kw, offset)
            joined += [n["node_id"] for n in page["nodes"]]
        assert joined == want, kw
        for empty in ({"limit": 0}, {"offset": 10**6}, {"offset": INT64 - 1}):
            page = world.list(**{"limit": 5, **kw, **empty})
            assert (page["nodes"], page["total"]) == ([], len(want)), (kw, empty)


def test_a_small_limit_finds_a_match_at_the_end_of_the_id_order(world):
    """The defect of #583: the page was cut in id order before anything else."""
    for k in range(400):
        world.add("other", f"n{k:04}", ended_at=f"2026-01-01T00:{k // 60:02}:{k % 60:02}Z", channel="a")
    world.add("other", "zz-match", ended_at="2025-01-01T00:00:00Z", channel="b")
    assert world.ids(pack_id="other", where={"channel": "b"}, limit=1) == ["zz-match"]
    assert world.ids(pack_id="other", order_by="ended_at", limit=2) == ["n0399", "n0398"]
    assert world.ids(pack_id="other", order_by="ended_at", direction="asc", limit=1) == ["zz-match"]


def test_an_offset_past_the_end_reads_no_row(local):
    for k in range(3):
        local.add("other", f"n{k}")
    with patch.object(local.graph, "export_nodes_scoped") as read:
        for offset in (3, 4, INT64 - 1):
            answer = local.list(offset=offset)
            assert (answer["nodes"], answer["total"]) == ([], 3)
    read.assert_not_called()
    assert local.ids(offset=2) == ["n2"]


def test_whole_number_floats_are_accepted_for_offset(world):
    _seed_values(world)
    assert world.ids(offset=2.0, limit=3) == world.ids(limit=5)[2:]


@pytest.mark.parametrize("route", ["one_statement_size", "walk", "index_pair"])
def test_offset_skips_the_id_order_on_every_route(world, monkeypatch, route):
    from tests.test_capped_graph_reads import _use_route

    _use_route(monkeypatch, route)
    for k in range(60):
        world.add(["other", "conv", "convx"][k % 3], f"{'aB가'[k % 3]}{k}")
    whole = world.graph.export_nodes_scoped(["other", "conv"], limit=100)
    assert len(whole) == 40
    for offset in (0, 1, 7, 39, 40, 41):
        for limit in (1, 6, 100):
            got = world.graph.export_nodes_scoped(["other", "conv"], limit, offset=offset)
            assert got == whole[offset:offset + limit], (offset, limit)


def test_revision_nodes_are_left_out_of_a_sorted_list(world):
    world.add("other", "kept", v=1)
    row = {"i": "vrev:x", "p": '{"pack_id": "other", "id": "vrev:x", "v": 1}'}
    cast = "CAST(:p AS jsonb)" if world.graph._dialect.name == "postgres" else ":p"
    _raw(world.graph, f"INSERT INTO {world.graph._table('graph_nodes')} (node_type, node_id, space_id, properties)"
                      f" VALUES ('Item', :i, 'resource', {cast})", row)
    for kw in ({"where": {"v": 1}}, {"order_by": "v"}, {"order_by": "$updated_at"}, {"offset": 0}):
        answer = world.list(**kw)
        assert ([n["node_id"] for n in answer["nodes"]], answer["total"]) == (["kept"], 1), kw


# ---------------------------------------------------------------------------
# $updated_at
# ---------------------------------------------------------------------------

T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)


def test_updated_at_order(world, monkeypatch):
    def add(node_id, minutes, **kw):
        at = None if minutes is None else T0 + timedelta(minutes=minutes)
        world.add(kw.pop("pack", "other"), node_id, doc_at=at, monkeypatch=monkeypatch, **kw)

    add("c-old", 0)
    add("b-tie", 5)
    add("a-tie", 5)
    add("d-new", 9)
    add("e-micro", 9 + 1e-6)
    add("no-doc", None)
    # A document of another pack or another space is not the document of the node.
    add("other-space", None, space="concept")
    world.document(monkeypatch, "other", "other-space", T0 + timedelta(days=1), space="resource")
    add("other-pack", None)
    world.document(monkeypatch, "conv", "other-pack", T0 + timedelta(days=1))
    world.add(FOREIGN, "foreign", doc_at=T0 + timedelta(days=2), monkeypatch=monkeypatch)

    # A number is not the id of a pack, on any backend.
    create_pack(world.sql, world.alice.user_id, "7", title="7")
    world.add("7", "number")
    with monkeypatch.context() as patched:
        patched.setattr(_sql_doc_base, "datetime", MagicMock(now=lambda tz: T0))
        world.docs.upsert_node_doc("resource", "Document", "number", {"pack_id": 7})
    world.add("7", "text", doc_at=T0, monkeypatch=monkeypatch)
    assert world.ids(order_by="$updated_at", pack_id="7") == ["text", "number"]

    rest = ["no-doc", "other-pack", "other-space"]
    packs = {"pack_id": "other"}
    newest = ["e-micro", "d-new", "a-tie", "b-tie", "c-old", *rest]
    assert world.ids(order_by="$updated_at", **packs) == newest
    assert world.ids(order_by="$updated_at", direction="asc", **packs) == [
        "c-old", "a-tie", "b-tie", "d-new", "e-micro", *rest]
    page = world.list(order_by="$updated_at", limit=2, offset=1, **packs)
    assert ([n["node_id"] for n in page["nodes"]], page["total"]) == (newest[1:3], 8)
    assert world.list(order_by="$updated_at", limit=0, **packs)["total"] == 8
    assert world.ids(order_by="$updated_at", space="concept") == ["other-space"]
    assert world.ids(order_by="$updated_at", space="resource", **packs) == [i for i in newest if i != "other-space"]
    chosen = world.list(order_by="$updated_at", where={"id": "c-old"}, limit=1)
    assert ([n["node_id"] for n in chosen["nodes"]], chosen["total"]) == (["c-old"], 1)
    # The rows are those of the ordinary list.
    plain = {n["node_id"]: n for n in world.list()["nodes"]}
    assert world.list(order_by="$updated_at", **packs)["nodes"] == [plain[i] for i in newest]


def test_the_page_read_applies_the_scope_and_the_conditions_again(world):
    """A node can move or change between the read of the keys and the read of the page."""
    world.add("other", "mine", v=1)
    world.add("other", "changed", v=2)
    world.add(FOREIGN, "foreign", v=1)
    ids = ["mine", "changed", "foreign"]
    found = world.graph.export_nodes_by_id_scoped(["other"], ids, where={"v": 1})
    assert list(found) == [("mine", "Document")]
    assert len(world.graph.export_nodes_by_id_scoped(["other"], ids)) == 2
    assert world.graph.export_nodes_by_id_scoped(["other"], ids, "concept") == {}


def test_updated_at_reads_every_stored_form_of_a_time():
    graph, docs = MagicMock(), MagicMock(available=True)
    graph.list_node_keys_scoped.return_value = [("p", "s", i, "T") for i in "abcd"]
    graph.export_nodes_by_id_scoped.side_effect = lambda packs, ids, space, where: {(i, "T"): i for i in ids}
    # The column default writes the second form. A time that does not parse counts as none.
    docs.list_node_updated_at.return_value = [
        ("p", "a", "2026-03-01T12:00:00+00:00"), ("p", "b", "2026-03-01 12:00:01"),
        ("p", "c", "soon"), ("p", "d", "2026-03-01T13:30:00+02:00"),
    ]
    selection = node_listing.parse_selection(None, "$updated_at", "desc", 0)
    assert node_listing.select_nodes(graph, docs, ["p"], None, selection, 10, scope_size=4) == (["b", "a", "d", "c"], 4)


def test_updated_at_without_a_document_store_is_an_error(local):
    local.add("other", "n1")
    local.docs = MagicMock(available=False)
    answer = local.call("ontology_list_nodes", order_by="$updated_at")
    assert answer == {"error": "$updated_at needs the document store, which is not available"}
    assert local.ids(order_by="id") == ["n1"]


# ---------------------------------------------------------------------------
# Rows that do not decode
# ---------------------------------------------------------------------------


def _raw(store, sql, params):
    if store._dialect.name == "sqlite":
        store._conn.execute(sql, params)
        store._conn.commit()
    else:
        with store._engine.begin() as conn:
            conn.execute(store._text(sql), params)


@pytest.mark.parametrize("order_by", ["v", "$updated_at", None])
def test_broken_rows(local, order_by):
    for node_id in ("a", "b", "c"):
        local.add("other", node_id, v=1)
    where = {"v": 1}
    # Valid for SQL, refused by the decoder: counted, withheld and reported.
    _raw(local.graph, "UPDATE graph_nodes SET properties = :p WHERE node_id = 'a'",
         {"p": '{"pack_id": "other", "id": "a", "v": 1, "v": 1}'})
    answer = local.list(order_by=order_by, where=where)
    assert [n["node_id"] for n in answer["nodes"]] == ["b", "c"]
    assert (answer["total"], answer["property_decode_error_count"]) == (3, 1)
    # Not JSON at all: SQL drops the row. Only a table without the pack index can hold it.
    _raw(local.graph, "DROP INDEX idx_nodes_pack", {})
    _raw(local.graph, "UPDATE graph_nodes SET properties = '{broken' WHERE node_id = 'b'", {})
    answer = local.list(order_by=order_by, where=where)
    assert [n["node_id"] for n in answer["nodes"]] == ["c"]
    assert (answer["total"], answer["property_decode_error_count"]) == (2, 1)


def test_the_guarded_field_reads_a_row_that_is_not_json(local):
    """The scope condition can stop the row first, but SQL does not promise that order."""
    dialect = local.graph._dialect
    for bad, want in (("{broken", (None, None, None)), ('{"v": 1}', (1, None, None))):
        field = dialect.json_field("t.p", ":k", safe=True)
        row = local.graph._conn.execute(
            f"SELECT {field.number}, {field.text}, {field.boolean} FROM (SELECT :p AS p) AS t",
            {"p": bad, "k": dialect.json_field_key("v")},
        ).fetchone()
        assert tuple(row) == want


# ---------------------------------------------------------------------------
# Cost, scope bound and arguments
# ---------------------------------------------------------------------------


def test_the_reads_start_at_the_pack_and_at_the_document_key(local):
    """A scan of the space or of all documents would cost the size of the store."""
    for k in range(30):
        local.add("other", f"n{k}", v=k)
        local.docs.upsert_node_doc("resource", "Document", f"n{k}", {"pack_id": "other"})
    for store, call in ((local.graph, {"order_by": "v"}), (local.docs, {"order_by": "$updated_at"})):
        seen = []
        fetch = store._fetch_all
        with patch.object(store, "_fetch_all", side_effect=lambda sql, params: seen.append((sql, params)) or fetch(sql, params)):
            local.list(pack_id="other", space="resource", **call)
        plans = [r[3] for sql, params in seen for r in store._conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
        assert plans and not [p for p in plans if "idx_nodes_space" in p or "SCAN doc_nodes" in p], plans
        assert any("idx_nodes_pack" in p or "space=? AND node_id=?" in p for p in plans), plans




def test_a_large_scope_is_refused_with_its_size(local, monkeypatch):
    for k in range(4):
        local.add("other", f"n{k}", v=k)
    local.add("conv", "m0", v=9)
    monkeypatch.setattr(node_listing, "MAX_SCOPE_NODES", 4)
    for kw in ({"order_by": "v"}, {"where": {"v": 1}}, {"order_by": "$updated_at"}):
        with patch.object(local.graph, "select_nodes_scoped") as select, \
                patch.object(local.graph, "list_node_keys_scoped") as keys:
            error = local.call("ontology_list_nodes", **kw)["error"]
        assert "5 nodes" in error and "4" in error and "pack_family" in error
        select.assert_not_called()
        keys.assert_not_called()
    assert local.ids(pack_id="other", order_by="v") == ["n3", "n2", "n1", "n0"]
    assert len(local.ids(offset=1)) == 4


BAD_ARGUMENTS = [
    {"offset": -1}, {"offset": True}, {"offset": 1.5}, {"offset": "1"}, {"offset": None}, {"offset": INT64},
    {"limit": "1"}, {"limit": None}, {"limit": 1.5},
    {"direction": "down"}, {"direction": None}, {"direction": ["desc"]},
    {"order_by": ""}, {"order_by": 1}, {"order_by": 'a"b'}, {"order_by": "a\\b"}, {"order_by": "a\nb"},
    {"order_by": "a\x00"}, {"order_by": "\ud800"}, {"order_by": "$created_at"}, {"order_by": ["v"]},
    {"where": []}, {"where": "v"}, {"where": {"v": None}}, {"where": {"v": [1]}}, {"where": {"v": {}}},
    {"where": {"": 1}}, {"where": {'a"': 1}}, {"where": {"$updated_at": "x"}}, {"where": {"v": "a\x00"}},
    {"where": {"v": "\udc00"}}, {"where": {"v": INT64}}, {"where": {"v": -INT64 - 1}}, {"where": {"v": 1e300}},
    {"where": {"v": float("nan")}}, {"where": {"v": float("inf")}}, {"where": {f"k{n}": 1 for n in range(21)}},
    {"pack_family": ""}, {"pack_family": "conv-"}, {"pack_family": 1},
]


@pytest.mark.parametrize("bad", BAD_ARGUMENTS, ids=str)
def test_a_bad_argument_is_refused_before_a_store_opens(bad):
    with patch.object(tools, "_get_context") as opened:
        answer = tools.ontology_list_nodes(**bad)
        if "pack_family" in bad or "limit" in bad:
            assert tools.ontology_list_edges(**bad) == answer
    opened.assert_not_called()
    assert list(answer) == ["error"] and next(iter(bad)) in answer["error"]


def test_a_call_without_the_new_arguments_answers_as_before(world):
    _seed_values(world)
    want = _expected(world.nodes, [*MEMBERS, *OTHERS])
    with patch.object(world.graph, "select_nodes_scoped") as select:
        answer = world.list()
    select.assert_not_called()
    assert list(answer) == ["nodes", "total", "space_filter", "pack_id_filter"]
    assert [n["node_id"] for n in answer["nodes"]] == want
    assert world.list(where={}, order_by=None, pack_family=None, offset=0, direction="asc") == answer
    assert list(world.call("ontology_list_edges")) == ["edges", "total", "pack_id_filter"]
    # An unreadable pack and an absent pack get the same warning (#1148).
    for tool in ("ontology_list_nodes", "ontology_list_edges"):
        foreign, absent = (world.call(tool, pack_id=name) for name in (FOREIGN, "no-such-pack"))
        assert foreign.pop("pack_id_filter") == FOREIGN and absent.pop("pack_id_filter") == "no-such-pack"
        assert foreign == absent and foreign["warnings"] and "pack_family_filter" not in foreign


def test_a_limit_above_the_integer_range_reads_all(world):
    world.add("other", "a", v=1)
    for kw in ({"order_by": "v"}, {"where": {"v": 1}}, {"order_by": "$updated_at"}):
        assert world.ids(limit=2**70, **kw) == ["a"]


# ---------------------------------------------------------------------------
# pack_family (#779)
# ---------------------------------------------------------------------------


def _edges(world):
    """Edges inside each pack and between every two packs, another user's pack included."""
    packs = [*MEMBERS, *OTHERS, FOREIGN]
    for pack in packs:
        world.add(pack, f"n-{pack}")
    for a in packs:
        for b in packs:
            world.graph.upsert_edge("Document", f"n-{a}", "relates", "Document", f"n-{b}", {})


def test_a_family_lists_the_nodes_of_its_members(world):
    _seed_values(world)
    for kw in ({}, {"order_by": "v"}, {"where": {"flag": True}}, {"order_by": "$updated_at"}):
        answer = world.list(pack_family=FAMILY, limit=1000, **kw)
        want = _expected(world.nodes, MEMBERS, **{k: v for k, v in kw.items() if v != "$updated_at"})
        assert [n["node_id"] for n in answer["nodes"]] == want, kw
        assert (answer["total"], answer["pack_family_filter"]) == (len(want), FAMILY)
        assert "warnings" not in answer
    both = world.list(pack_family=FAMILY, pack_id="other", limit=1000)
    assert [n["node_id"] for n in both["nodes"]] == _expected(world.nodes, [*MEMBERS, "other"])
    assert both["pack_id_filter"] == "other"


def test_a_family_lists_the_edges_of_its_members(world):
    _edges(world)
    readable = [*MEMBERS, *OTHERS]
    whole = world.graph.export_edges_scoped(readable, limit=100, owner_packs=MEMBERS)
    assert len(whole) == len(MEMBERS) * len(readable)  # to other packs too, but not to the pack of Bob (#1297)
    for limit in (1, 4, len(whole) - 1, len(whole), 100):
        answer = world.call("ontology_list_edges", pack_family=FAMILY, limit=limit)
        assert answer["edges"] == whole[:limit], limit
        assert answer.get("truncated", False) == (limit < len(whole)), limit
        assert answer["pack_family_filter"] == FAMILY and "warnings" not in answer
    joined = world.call("ontology_list_edges", pack_family=FAMILY, pack_id="other", limit=100)
    assert joined["edges"] == world.graph.export_edges_scoped(readable, limit=100, owner_packs=[*MEMBERS, "other"])


def test_an_empty_family_never_reads_the_whole_scope(world):
    _edges(world)
    empty = ["pack_family matched no packs you can read"]
    unreadable, absent = FOREIGN, "conv-absent"
    for name, key in (("ontology_list_nodes", "nodes"), ("ontology_list_edges", "edges")):
        answers = []
        for family in (unreadable, absent):
            answer = world.call(name, pack_family=family)
            assert (answer[key], answer["total"], answer["warnings"]) == ([], 0, empty), (name, family)
            answers.append({**answer, "pack_family_filter": None})
        assert answers[0] == answers[1]
        # The named pack is still read.
        named = world.call(name, pack_family=absent, pack_id="other")
        assert named[key] == world.call(name, pack_id="other")[key] != [] and named["warnings"] == empty
        outside = world.call(name, pack_family=FAMILY, pack_id=unreadable)
        assert outside["warnings"] == ["one or more requested pack_ids are unavailable"]
        assert outside["total"] == world.call(name, pack_family=FAMILY)["total"]
    for kw in ({"order_by": "id"}, {"where": {"id": "n-other"}}, {"order_by": "$updated_at"}, {"offset": 1}):
        answer = world.list(pack_family=absent, **kw)
        assert (answer["nodes"], answer["total"]) == ([], 0), kw


# ---------------------------------------------------------------------------
# Public schema
# ---------------------------------------------------------------------------


def _shape(schema):
    return {k: _shape(v) if isinstance(v, dict) else v for k, v in schema.items() if k != "description"}


def test_schema_of_the_new_arguments():
    nodes = _REGISTRY["ontology_list_nodes"].schema["inputSchema"]
    edges = _REGISTRY["ontology_list_edges"].schema["inputSchema"]
    assert {k: _shape(v) for k, v in nodes["properties"].items()} == {
        "space": {"type": "string", "enum": list(SPACES)},
        "pack_id": {"type": "string"},
        "pack_family": {"type": ["string", "null"]},
        "where": {
            "type": ["object", "null"],
            "additionalProperties": {"type": ["string", "number", "boolean"]},
            "maxProperties": node_listing.MAX_CONDITIONS,
        },
        "order_by": {"type": ["string", "null"]},
        "direction": {"type": "string", "enum": ["desc", "asc"], "default": "desc"},
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "default": 100},
    }
    assert {k: _shape(v) for k, v in edges["properties"].items()} == {
        "node_id": {"type": "string"},
        "pack_id": {"type": "string"},
        "pack_family": {"type": ["string", "null"]},
        "limit": {"type": "integer", "default": 200},
        "offset": {"type": "integer", "minimum": 0, "default": 0},
    }
    assert nodes["required"] == edges["required"] == []
    order_by = _REGISTRY["ontology_list_nodes"].argument_details["order_by"]
    assert "ISO 8601" in order_by and "last wrote" in order_by


def test_the_store_page_size_does_not_change_the_offset(local, monkeypatch):
    """The skipped rows span several id pages."""
    monkeypatch.setattr(graph_base, "_LEAST_ID_PAGE", 2)
    for k in range(20):
        local.add("other", f"n{k:02}")
    assert local.ids(limit=2, offset=13) == ["n13", "n14"]
