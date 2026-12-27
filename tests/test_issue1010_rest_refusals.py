"""#1009, #1010: a request that cannot be stored or answered is refused before it changes a row.

A deep ``properties`` object was saved in every store and then answered with status 500,
because pydantic cannot serialize 255 levels. From then on each response with that row
failed, also for other users when the pack was public. A deeper request raised
``RecursionError``. PostgreSQL cannot hold U+0000 in JSONB, so a source with one left a
graph node without its text (#1010). A visibility change of a pack in deletion was an
unhandled exception (#1009).

The tests send requests to the real app and the real tools with real local stores. The
PostgreSQL cases replace the graph and document stores of the same environment.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic_core import to_json
from sqlalchemy import create_engine, text

from apps.api import main as api
from opencrab.auth import Principal, principal_scope
from opencrab.common.json_walk import MAX_REQUEST_DEPTH, has_nul, nested_deeper_than
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack.ownership import create_pack, get_pack, set_visibility
from opencrab.pack.source_writer import write_source
from tests import test_issue925_graph_write_is_error as env925
from tests._pack_fixtures import ensure_test_user
from tests.test_issue925_graph_write_is_error import EDGE_ARGS, ERAS, NODE_ARGS, _body
from tests.test_issue948_rest_source_write_status import PACK_CHANGED, SOURCE, _embed, _rest
from tests.test_pack_fork import ALICE, _fork, _seed_pack, stack  # noqa: F401 -- stack is a fixture

pytestmark = pytest.mark.usefixtures("bind_test_principal")

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
TOO_DEEP = "must not be nested deeper than 100 levels"
NUL_REFUSED = "metadata must not contain U+0000: PostgreSQL cannot store it"
OWNER = Principal(user_id="test-user", is_local=True, disabled=False)


def _nest(levels, kind="list", leaf="leaf"):
    value = leaf
    for _ in range(levels):
        value = [value] if kind == "list" else {"k": value}
    return value


def _recorded(monkeypatch, tmp_path, *, single):
    """The app writes the records of a read in a thread (#949). Here they are written at once."""
    for rest in _rest(monkeypatch, tmp_path, single=single):
        rest.ctx = api.app.dependency_overrides[api.get_context]()
        rest.ctx.records = SimpleNamespace(add=api._log_event)
        rest.ctx.settings = SimpleNamespace(local_data_dir=str(tmp_path))
        yield rest


@pytest.fixture
def five(tmp_path, monkeypatch):
    yield from _recorded(monkeypatch, tmp_path, single=False)


@pytest.fixture
def single(tmp_path, monkeypatch):
    yield from _recorded(monkeypatch, tmp_path, single=True)


# ---------------------------------------------------------------------------
# The two walks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["list", "dict"])
def test_the_depth_counts_objects_and_lists(kind):
    assert MAX_REQUEST_DEPTH == 100  # the documented value
    assert not nested_deeper_than(_nest(7, kind), 7)
    assert nested_deeper_than(_nest(8, kind), 7)
    assert nested_deeper_than({"a": "x", "b": [1, _nest(100_000, kind)]}, 100)


@pytest.mark.parametrize("value", ["text", 1, None, {}, []])
def test_a_flat_value_is_not_deep(value):
    assert not nested_deeper_than(value, 1)


@pytest.mark.parametrize(("value", "found"), [
    ("a\x00", True), ({"a\x00": 1}, True), ({"a": [{"b": ("x", "y\x00")}]}, True),
    ({"a": ["\\u0000", 0, None, 1.5]}, False), (_nest(100_000), False),
])
def test_has_nul_reads_keys_and_nested_values(value, found):
    assert has_nul(value) is found


# ---------------------------------------------------------------------------
# #1010: the depth of a request
# ---------------------------------------------------------------------------


def _rest_body(path, value):
    if path == "/api/ingest":
        return {**SOURCE, "metadata": {"k": value}}
    if path == "/api/nodes":
        return {**NODE_ARGS, "properties": {"title": "t", "k": value}}
    return {**EDGE_ARGS, "properties": {"k": value}}


@pytest.mark.parametrize("path", ["/api/ingest", "/api/nodes", "/api/edges"])
@pytest.mark.parametrize("kind", ["list", "dict"])
def test_rest_stores_the_deepest_request(single, path, kind):
    single.env.seed_endpoints()
    # The body and ``properties`` are two levels.
    value = _nest(MAX_REQUEST_DEPTH - 2, kind)
    response = single.post(path, _rest_body(path, value))
    assert response.status_code == 200, response.text
    if path == "/api/ingest":
        stored = single.docs.get_source("s948")["metadata"]
    elif path == "/api/nodes":
        stored = single.graph.get_node(NODE_ARGS["node_type"], NODE_ARGS["node_id"])
        assert response.json()["properties"]["k"] == value
    else:
        with contextlib.closing(sqlite3.connect(single.tmp_path / "single.db")) as conn:
            ((stored,),) = conn.execute("SELECT properties FROM graph_edges").fetchall()
        stored = json.loads(stored)
    assert stored["k"] == value
    assert single.client.get("/api/nodes").status_code == 200


@pytest.mark.parametrize("path", ["/api/ingest", "/api/nodes", "/api/edges"])
@pytest.mark.parametrize("levels", [MAX_REQUEST_DEPTH - 1, 300, 1200, 5000])
def test_rest_refuses_a_deeper_request(single, path, levels):
    single.env.seed_endpoints()
    before = single.tables()
    body = json.dumps(_rest_body(path, "HERE") | ({} if path == "/api/ingest" else {"pack_id": single.env.pack_id}))
    # json.dumps cannot write the deepest value.
    response = single.client.post(path, content=body.replace('"HERE"', "[" * levels + "]" * levels),
                                  headers={"content-type": "application/json"})
    # The decoder of some Python versions stops at about 1000 levels. FastAPI then answers with 400.
    if levels < 1000 or response.status_code != 400:
        assert response.status_code == 422, response.text[:300]
        assert TOO_DEEP in response.text
    assert "[[[" not in response.text
    assert single.tables() == before


def test_rest_versions_refuses_a_deeper_request(single):
    before = single.tables()
    response = single.client.post("/api/versions", json={"pack_id": "p", "k": _nest(MAX_REQUEST_DEPTH)})
    assert response.status_code == 422 and TOO_DEEP in response.text, response.text[:300]
    assert single.tables() == before


def _mcp_arguments(tool, value):
    node = {**NODE_ARGS, "properties": {"title": "t", "k": value}}
    edge = {**EDGE_ARGS, "properties": {"k": value}}
    return {"ontology_add_node": node, "ontology_add_edge": edge, "pack_ingest": {"nodes": [node]}}[tool]


# The levels above the value: the arguments, ``properties``, and for pack_ingest the list and the item.
MCP_TOOLS = [("ontology_add_node", 2), ("ontology_add_edge", 2), ("pack_ingest", 4)]


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize(("tool", "outer"), MCP_TOOLS)
def test_mcp_refuses_a_deeper_request(single, tool, outer, era):
    single.env.seed_endpoints()
    single.env.ctx["billing"].on_ingest.return_value = {"ok": True}
    before = single.tables()
    for levels in (MAX_REQUEST_DEPTH - outer + 1, 1200, 5000):
        result = single.env.call(era, tool, _mcp_arguments(tool, _nest(levels)))
        assert result["isError"] is True
        assert _body(result) == {"error": f"tool '{tool}': arguments {TOO_DEEP}"}
    assert single.tables() == before
    assert single.env.ctx["billing"].mock_calls == []

    result = single.env.call(era, tool, _mcp_arguments(tool, _nest(MAX_REQUEST_DEPTH - outer)))
    assert result.get("isError") is not True, result
    assert single.tables() != before


def test_a_line_that_the_decoder_cannot_read_does_not_end_the_stdio_server(single, monkeypatch):
    lines = ['{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": ' + "[" * 200_000 + "]" * 200_000 + "}",
             '{"jsonrpc": "2.0", "id": 2, "method": "ping"}']
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines) + "\n"))
    monkeypatch.setattr("sys.stdout", out)
    single.env.server._read_loop()
    first, second = map(json.loads, out.getvalue().splitlines())
    assert first["id"] is None
    assert first["error"] == {"code": -32700, "message": "Parse error: nested too deep"}
    assert second["id"] == 2 and "result" in second


# ---------------------------------------------------------------------------
# #1010: a deep row that is already stored
# ---------------------------------------------------------------------------


def _as_user(user_id):
    auth = api.AuthContext(user_id=user_id, tier="api",
                           principal=Principal(user_id=user_id, is_local=False, disabled=False))
    api.app.dependency_overrides[api.require_auth] = lambda: auth


def _store_deep_node(rest, levels=300):
    """The builder has no limit: the pack loader and older versions wrote such rows."""
    rest.env.seed_endpoints()
    receipt = rest.env.builder.add_node(
        "resource", "Document", "deep", {"title": "깊은 deep", "k": _nest(levels, leaf="잎")}, pack_id=rest.env.pack_id)
    assert receipt["stores"]["graph"] == "ok"
    receipt = rest.env.builder.add_edge("resource", "from925", "cites", "resource", "deep", pack_id=rest.env.pack_id)
    assert receipt["stores"]["graph"] == "ok"


def _depth(value):
    levels = 0
    while isinstance(value, (list, dict)):
        value = value[0] if isinstance(value, list) else value["k"]
        levels += 1
    return levels, value


@pytest.mark.parametrize("reader", ["owner", "other"])
def test_a_stored_deep_node_does_not_fail_the_node_list(single, reader):
    plain = single.client.get("/api/nodes")
    _store_deep_node(single)
    if reader == "other":
        ensure_test_user(single.sql, "reader1010")
        set_visibility(single.sql, OWNER, single.env.pack_id, "public-read")
        _as_user("reader1010")
    response = single.client.get("/api/nodes")
    assert response.status_code == 200
    assert response.headers["content-type"] == plain.headers["content-type"]
    nodes = {node["id"]: node for node in response.json()["nodes"]}
    assert _depth(nodes["deep"]["properties"]["k"]) == (300, "잎")
    assert nodes["from925"]["properties"]["title"] == "from925"


def test_the_node_list_has_no_gap_at_the_limit_of_pydantic(single):
    single.env.seed_endpoints()
    for levels in range(240, 262):
        receipt = single.env.builder.add_node(
            "resource", "Document", f"deep{levels}", {"title": "deep", "k": _nest(levels)}, pack_id=single.env.pack_id)
        assert receipt["stores"]["graph"] == "ok"
        response = single.client.get("/api/nodes")
        assert response.status_code == 200, levels
        (deep,) = [node for node in response.json()["nodes"] if node["id"] == f"deep{levels}"]
        assert _depth(deep["properties"]["k"]) == (levels, "leaf")


def test_a_stored_deep_node_does_not_fail_the_impact_analysis(single):
    _store_deep_node(single)
    single.ctx.impact = ImpactEngine(single.graph)
    response = single.client.post("/api/impact", json={"node_id": "from925"})
    assert response.status_code == 200, response.text[:300]
    (deep,) = response.json()["affected_nodes"]
    assert deep["to_id"] == "deep" and _depth(deep["properties"]["k"]) == (300, "잎")


def test_a_stored_deep_node_does_not_fail_the_query(single):
    _store_deep_node(single)
    response = single.client.post("/api/query", json={"question": "from925", "limit": 5})
    assert response.status_code == 200, response.text[:300]
    deep = [item["metadata"]["k"] for item in response.json()["results"] if "k" in (item.get("metadata") or {})]
    assert deep and _depth(deep[0]) == (300, "잎"), response.text[:600]


def test_a_plain_response_is_the_same_object():
    content = {"nodes": [{"k": _nest(80)}]}
    assert api._with_stored_rows(content) is content


def test_a_deep_response_writes_a_time_as_a_plain_response_does():
    when = datetime(2026, 1, 1, tzinfo=UTC)
    deep = json.loads(api._with_stored_rows({"when": when, "k": _nest(300)}).body)
    assert deep["when"] == "2026-01-01T00:00:00Z" == json.loads(to_json({"when": when}))["when"]


# ---------------------------------------------------------------------------
# #1010: U+0000 in the metadata of a source
# ---------------------------------------------------------------------------

NUL_VALUES = [{"k": "x\x00y"}, {"k\x00": "x"}, {"k": [{"a": "\x00"}]}]


@pytest.mark.parametrize("metadata", NUL_VALUES)
def test_sqlite_stores_a_nul(five, metadata):
    response = five.ingest(metadata=metadata)
    assert response.status_code == 200, response.text
    stored = five.docs.get_source("s948")["metadata"]
    assert {key: stored[key] for key in metadata} == metadata


@pytest.mark.parametrize("which", ["docs", "vec"])
@pytest.mark.parametrize("default_pack", [True, False])
def test_a_store_that_refuses_a_nul_stops_the_source_before_the_first_write(
        five, monkeypatch, which, default_pack):
    """One PostgreSQL store is enough: the vectors can be in pgvector and the rest in SQLite."""
    if default_pack:
        five.default_pack()
    monkeypatch.setattr(type(getattr(five, which)), "refuses_nul", True, raising=False)
    embedded = []
    monkeypatch.setattr(five.vec, "_ef", lambda texts: embedded.append(texts) or _embed(texts))
    before = five.tables()
    response = five.ingest(metadata={"k": ["\x00"]})
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": NUL_REFUSED}
    assert five.tables() == before and embedded == []
    assert five.ingest(metadata={"k": ["\\u0000"]}).status_code == 200
    assert embedded


def test_a_fork_copies_a_source_with_a_nul(stack, monkeypatch):  # noqa: F811
    """A fork writes no vector from the source, so the vector store must not refuse it."""
    pack = _seed_pack(stack, ALICE, "nul-origin")
    with principal_scope(ALICE):
        receipt = write_source(
            stack["sql"], stack["hybrid"], stack["docs"], stack["vector"], graph=stack["graph"],
            text="본문", source_id="nul1010", metadata={"k": "x\x00"}, pack_id=pack)
    assert receipt["stores"]["documents"].startswith("ok")
    monkeypatch.setattr(type(stack["vector"]), "refuses_nul", True, raising=False)
    result = _fork(stack, principal=ALICE, src_pack_id=pack)
    assert result["status"] == "ok", result
    copies = [row["metadata"] for row in stack["docs"].list_sources_scoped([result["pack_id"]])]
    assert [meta["k"] for meta in copies if "k" in meta] == ["x\x00"]


def test_the_postgres_stores_refuse_a_nul():
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_vector_store import PgVectorStore

    assert PgDocStore.refuses_nul is PgVectorStore.refuses_nul is True


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
@pytest.mark.parametrize("metadata", NUL_VALUES)
def test_postgres_has_no_part_of_a_refused_source(tmp_path, monkeypatch, metadata):
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    schema = f"rest1010_{uuid.uuid4().hex[:10]}"
    engine = create_engine(PG_URL)
    monkeypatch.setattr(env925, "LocalGraphStore", lambda *_a, **_k: PGGraphStore(engine, schema=schema))
    monkeypatch.setattr(env925, "LocalSQLDocStore", lambda *_a, **_k: PgDocStore(engine, schema=schema))

    def rows():
        with engine.connect() as conn:
            return {table: conn.execute(text(f'SELECT count(*) FROM "{schema}"."{table}"')).scalar()
                    for table in ("graph_nodes", "doc_nodes", "doc_sources")}

    try:
        for rest in _recorded(monkeypatch, tmp_path, single=False):
            before = rows()
            response = rest.ingest(metadata=metadata)
            assert response.status_code == 422 and response.json() == {"detail": NUL_REFUSED}
            assert rows() == before
            assert rest.ingest().status_code == 200
            assert rows() != before
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


# ---------------------------------------------------------------------------
# #1009: the visibility of a pack in deletion
# ---------------------------------------------------------------------------


def _publish(rest, pack_id, visibility="public-read"):
    return rest.client.post(f"/api/packs/{pack_id}/visibility", json={"visibility": visibility})


def test_a_visibility_change_of_a_pack_in_deletion_is_a_409(single):
    pack_id = single.env.pack_id
    assert _publish(single, pack_id).status_code == 200
    metered = single.events()
    assert metered == ["/api/packs/{pack_id}/visibility"]
    single.start_deletion(pack_id)
    before = get_pack(single.sql, pack_id)
    response = _publish(single, pack_id, "private")
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": {"error": PACK_CHANGED, "stores": {}}}
    assert get_pack(single.sql, pack_id) == before
    assert single.events() == metered


@pytest.mark.parametrize("era", ERAS)
def test_mcp_says_why_the_pack_refused_the_visibility(single, era):
    single.start_deletion(single.env.pack_id)
    result = single.env.call(era, "pack_publish", {"visibility": "public-read"})
    assert result["isError"] is True
    assert _body(result) == {"error": "pack_publish failed (PackStateChangedError)", "refused": "pack_changed"}
    assert get_pack(single.sql, single.env.pack_id)["visibility"] == "private"


def test_the_other_refusals_of_a_visibility_change_stay(single):
    ensure_test_user(single.sql, "other1009")
    private = create_pack(single.sql, "other1009", "other-private-1009")
    public = create_pack(single.sql, "other1009", "other-public-1009")
    set_visibility(single.sql, Principal(user_id="other1009", is_local=False, disabled=False), public, "public-read")
    assert _publish(single, "missing").status_code == 404
    assert _publish(single, private).json() == _publish(single, "missing").json()
    assert _publish(single, public).status_code == 403
    assert _publish(single, single.env.pack_id, "unknown").status_code == 422


@pytest.mark.parametrize("which", ["graph", "docs", "vec"])
@pytest.mark.parametrize("default_pack", [True, False])
def test_nul_text_stops_before_embedding_and_writes(five, monkeypatch, which, default_pack):
    """벡터만 PostgreSQL이어도 본문을 쓰기 전에 거부한다."""
    if default_pack:
        five.default_pack()
    monkeypatch.setattr(getattr(five, which), "refuses_nul", True, raising=False)
    embedded = []
    monkeypatch.setattr(five.vec, "_ef", lambda texts: embedded.append(texts) or _embed(texts))
    before = five.tables()
    response = five.ingest(text="앞\x00뒤")
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": NUL_REFUSED.replace("metadata", "text")}
    assert five.tables() == before and embedded == []


@pytest.mark.parametrize("path", ["/api/nodes", "/api/edges"])
def test_nul_properties_are_input_errors(five, monkeypatch, path):
    """그래프가 거부할 속성은 저장 오류와 구분한다."""
    from opencrab.stores.pg_graph_store import PGGraphStore

    five.env.seed_endpoints()
    monkeypatch.setattr(five.graph, "stored_form", PGGraphStore.stored_form)
    before = five.tables()
    response = five.post(path, _rest_body(path, [{"key\x00": "value"}]))
    assert response.status_code == 422, response.text
    assert "properties" in response.json()["detail"] and "U+0000" in response.json()["detail"]
    assert five.tables() == before


@pytest.mark.parametrize(("path", "store"), [("/api/nodes", "vec"), ("/api/nodes", "docs"), ("/api/edges", "graph")])
@pytest.mark.parametrize("existing", [False, True])
def test_nul_precedes_default_pack_and_embedding(five, monkeypatch, path, store, existing):
    """끝점이 없어도 속성 오류를 먼저 알린다. 기본 팩도 만들지 않는다."""
    monkeypatch.setattr(getattr(five, store), "refuses_nul", True, raising=False)
    embedded = []
    monkeypatch.setattr(five.vec, "_ef", lambda texts: embedded.extend(texts) or _embed(texts))
    before = five.tables()
    body = _rest_body(path, [{"private\x00": "secret"}])
    if existing:
        body["pack_id"] = five.env.pack_id
    response = five.client.post(path, json=body)
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": NUL_REFUSED.replace("metadata", "properties")}
    assert five.tables() == before and not embedded
