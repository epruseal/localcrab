"""#948, #952: the status code of a REST write says what the stores have.

``POST /api/ingest`` returned status 200 and metered the call when no store had the
text (#948). A write to a pack that is being deleted was a 500, and a write to an id
whose owner cannot be read was a 422 (#952). #927 fixed the first problem for
``/api/nodes`` and ``/api/edges``. The bodies here follow the same table.

The tests send HTTP requests to the real app with real local stores. Only the failing
store call is replaced. ``five-files`` commits each store separately. ``single-file``
has one shared transaction, so one failed store undoes all of them.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sqlite_vec
from fastapi.testclient import TestClient

from apps.api import main as api
from opencrab.auth import Principal, create_user
from opencrab.common.graph_identity import GraphSchemaMigrationRequired, GraphWriteUnavailable
from opencrab.ontology.builder import REGISTRY_NOT_WRITTEN
from opencrab.ontology.query import HybridQuery
from opencrab.pack import source_writer
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET
from opencrab.pack.ownership import create_pack, ensure_default_pack
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from scripts.probe_single_db_crash import _supported_single_fixture
from tests.test_issue925_graph_write_is_error import (
    EDGE_ARGS,
    NODE_ARGS,
    _body,
    _build_env,
    _close,
    _raise,
)

pytestmark = pytest.mark.usefixtures("bind_test_principal")

# Literals on purpose: these texts are the response contract.
SOURCE_NOT_CONFIRMED = (
    "no store confirmed the source text; see stores for the status of each store"
)
PACK_CHANGED = (
    "the pack is being deleted or was replaced; read the pack again before you resend this write"
)
UNVERIFIABLE = "cannot verify existing ownership on this backend"
SOURCE = {"text": "body 948", "source_id": "s948"}
ROLLED_BACK = "error: rolled back"
WRITES = [("/api/nodes", NODE_ARGS), ("/api/edges", EDGE_ARGS), ("/api/ingest", SOURCE)]


def _embed(texts):
    return [[float(len(t) % 5), 1.0, 0.0, 0.5] for t in texts]


class Rest:
    def __init__(self, env, vec, hybrid, tmp_path):
        self.env, self.vec, self.hybrid, self.tmp_path = env, vec, hybrid, tmp_path
        self.graph, self.docs, self.sql = env.graph, env.docs, env.ctx["sql"]
        self.client = TestClient(api.app, raise_server_exceptions=False)

    @property
    def single(self):
        return self.sql.shared_file is not None

    def post(self, path, body):
        pack = {} if path == "/api/ingest" else {"pack_id": self.env.pack_id}
        # json.dumps writes NaN and Infinity. The client library refuses them.
        return self.client.post(path, content=json.dumps({**body, **pack}),
                                headers={"content-type": "application/json"})

    def ingest(self, **fields):
        return self.post("/api/ingest", {**SOURCE, **fields})

    def events(self, event_type="api_meter"):
        return [row["details"].get("endpoint") for row in self.docs.get_audit_log(event_type=event_type)]

    def where(self, source_id="s948"):
        """The stores that have the source."""
        found = {
            "graph": self.graph.get_node("TextUnit", source_id),
            "docs": self.docs.get_node_doc("evidence", source_id),
            "documents": self.docs.get_source(source_id),
            "vector": self.vec.get_by_id(source_id),
        }
        return {name for name, row in found.items() if row is not None}

    def tables(self):
        """Every row of every ordinary table in the data directory."""
        out = {}
        for path in sorted(self.tmp_path.glob("*.db")):
            with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
                names = [row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND upper(sql) NOT LIKE 'CREATE VIRTUAL%'")]
                for name in names:
                    rows = conn.execute(f'SELECT * FROM "{name}"')  # noqa: S608
                    out[path.name, name] = sorted(map(repr, rows))
        return out

    def execute(self, sql, *params, name="graph.db"):
        """Change a row outside the app, as another process does."""
        name = "single.db" if self.single else name
        with contextlib.closing(sqlite3.connect(self.tmp_path / name)) as conn, conn:
            if name == "vec.db" or self.single:
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
            assert conn.execute(sql, params).rowcount != 0

    def set_tier(self, tier):
        auth = api.app.dependency_overrides[api.require_auth]()
        changed = api.AuthContext(user_id=auth.user_id, tier=tier, principal=auth.principal)
        api.app.dependency_overrides[api.require_auth] = lambda: changed

    def start_deletion(self, pack_id):
        incarnation = self.sql.shared_file.pack_incarnation(pack_id)
        self.execute(
            "INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
            "VALUES ('op952', ?, ?, 'pending')", pack_id, incarnation)

    def default_pack(self):
        """The pack that receives a REST source. The first source creates it."""
        assert self.ingest(source_id="first").status_code == 200
        return self.docs.get_source("first")["metadata"]["pack_id"]


def _rest(monkeypatch, tmp_path, *, single):
    if single:
        # The layout of a converted file: it has the deletion tables.
        assert _supported_single_fixture(tmp_path, dim=4) == tmp_path / "single.db"
    shared = SharedSqliteFile(str(tmp_path / "single.db")) if single else None
    env = _build_env(monkeypatch, tmp_path, shared=shared)
    vec = SqliteVecStore(
        str(tmp_path / ("single.db" if single else "vec.db")), embedding_function=_embed, dim=4,
        **({"shared": shared} if single else {}),
    )
    hybrid = HybridQuery(vec, env.graph, doc_store=env.docs)
    env.ctx.update(vector=vec, hybrid=hybrid)
    ctx = SimpleNamespace(graph=env.graph, docs=env.docs, sql=env.ctx["sql"], vector=vec, hybrid=hybrid)
    principal = Principal(user_id="test-user", is_local=True, disabled=False)
    auth = api.AuthContext(user_id="test-user", tier="api", principal=principal)
    api.app.dependency_overrides[api.require_auth] = lambda: auth
    api.app.dependency_overrides[api.get_context] = lambda: ctx
    try:
        yield Rest(env, vec, hybrid, tmp_path)
    finally:
        api.app.dependency_overrides.pop(api.require_auth, None)
        api.app.dependency_overrides.pop(api.get_context, None)
        hybrid.shutdown_bm25()
        vec.close()
        _close(env)


@pytest.fixture
def five(tmp_path, monkeypatch):
    yield from _rest(monkeypatch, tmp_path, single=False)


@pytest.fixture
def single(tmp_path, monkeypatch):
    yield from _rest(monkeypatch, tmp_path, single=True)


@pytest.fixture(params=["five-files", "single-file"])
def either(request, tmp_path, monkeypatch):
    yield from _rest(monkeypatch, tmp_path, single=request.param == "single-file")


def _assert_refused(rest, response, code, error):
    assert response.status_code == code, response.text
    assert set(response.json()) == {"detail"}
    detail = response.json()["detail"]
    assert set(detail) == {"error", "stores"}
    assert detail["error"] == error
    assert "secret-925" not in response.text and "/srv/private" not in response.text
    return detail["stores"]


def _assert_no_record(rest):
    assert rest.events() == []
    assert rest.events("ingest") == []


# ---------------------------------------------------------------------------
# #948: a source that a store has
# ---------------------------------------------------------------------------


def test_a_saved_source_is_a_metered_200(either):
    response = either.ingest()
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"source_id", "stores", "vector_id", "tier", "usage"}
    stores = response.json()["stores"]
    assert set(stores) == {"graph", "docs", "sql", "audit", "documents", "vector"}
    assert all(status.startswith("ok") for key, status in stores.items() if key not in ("audit", "sql"))
    assert stores["sql"] == REGISTRY_NOT_WRITTEN
    assert either.where() == {"graph", "docs", "documents", "vector"}
    assert either.events() == ["/api/ingest"]
    assert len(either.events("ingest")) == 1


def test_an_id_too_long_for_a_graph_node_is_a_metered_200(either):
    source_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    response = either.ingest(source_id=source_id)
    assert response.status_code == 200, response.text
    assert response.json()["stores"]["graph"].startswith("skipped (id exceeds")
    assert either.where(source_id) == {"documents", "vector"}
    assert either.events() == ["/api/ingest"]


def test_only_the_vector_fails_in_separate_files(five, monkeypatch):
    monkeypatch.setattr(five.vec, "upsert_texts", _raise)
    response = five.ingest()
    assert response.status_code == 200, response.text
    assert response.json()["stores"]["vector"] == "error: RuntimeError"
    assert five.where() == {"graph", "docs", "documents"}
    assert five.events() == ["/api/ingest"]


def _without_docs(rest, monkeypatch):
    """``write_source`` sees a deployment without a document store."""
    real = source_writer.write_source
    docs = MagicMock(available=False)

    def write(sql, hybrid, _docs, vector, **kwargs):
        return real(sql, hybrid, docs, vector, **kwargs)

    monkeypatch.setattr(source_writer, "write_source", write)


def test_the_vector_store_has_the_text_when_there_is_no_document_store(five, monkeypatch):
    _without_docs(five, monkeypatch)
    response = five.ingest()
    assert response.status_code == 200, response.text
    assert response.json()["stores"]["documents"] == "unavailable"
    assert five.where() >= {"vector"}
    assert five.events() == ["/api/ingest"]


# ---------------------------------------------------------------------------
# #948: a source that no store has
# ---------------------------------------------------------------------------


def test_a_failed_embedding_that_rolls_back_is_a_500(single, monkeypatch):
    monkeypatch.setattr(single.vec, "_ef", _raise)
    stores = _assert_refused(single, single.ingest(), 500, SOURCE_NOT_CONFIRMED)
    assert stores["documents"] == ROLLED_BACK and stores["vector"] == "error: RuntimeError"
    assert single.where() == set()
    _assert_no_record(single)


def test_a_graph_exception_is_a_500(either, monkeypatch):
    monkeypatch.setattr(either.graph, "upsert_node", _raise)
    stores = _assert_refused(either, either.ingest(), 500, SOURCE_NOT_CONFIRMED)
    assert stores["graph"] == "error: RuntimeError"
    assert stores["documents"] == "skipped (graph write failed)"
    assert either.where() == set()
    _assert_no_record(either)


@pytest.mark.parametrize("error", [GraphSchemaMigrationRequired, GraphWriteUnavailable])
def test_a_graph_that_refuses_all_writes_is_a_503(either, monkeypatch, error):
    def refuse(*_args, **_kwargs):
        raise error("secret-925")

    monkeypatch.setattr(either.graph, "upsert_node", refuse)
    # The receipt keeps the text of an exception that this package raised.
    monkeypatch.setattr(source_writer, "receipt_text", str)
    stores = _assert_refused(either, either.ingest(), 503, SOURCE_NOT_CONFIRMED)
    assert stores["graph"] == "unavailable (the graph refuses all writes)"
    assert either.where() == set()
    _assert_no_record(either)


@pytest.mark.parametrize(("store", "method", "leg"), [
    ("docs", "upsert_node_doc", "docs"),
    ("docs", "upsert_source", "documents"),
    ("vec", "upsert_precomputed", "vector"),
])
def test_a_failed_store_that_rolls_back_the_source_is_a_500(single, monkeypatch, store, method, leg):
    monkeypatch.setattr(getattr(single, store), method, _raise)
    stores = _assert_refused(single, single.ingest(), 500, SOURCE_NOT_CONFIRMED)
    assert stores[leg] == "error: RuntimeError"
    assert single.where() == set()
    _assert_no_record(single)


def test_a_graph_node_without_the_text_is_a_500(five, monkeypatch):
    """Separate files: the graph has a node, but no store has the text."""
    with monkeypatch.context() as patch:
        patch.setattr(five.docs, "upsert_source", _raise)
        stores = _assert_refused(five, five.ingest(), 500, SOURCE_NOT_CONFIRMED)
    assert stores["graph"] == "ok"
    assert stores["documents"] == "error: RuntimeError"
    assert five.where() == {"graph", "docs"}
    _assert_no_record(five)

    # The same request completes the source.
    assert five.ingest().status_code == 200
    assert five.where() == {"graph", "docs", "documents", "vector"}


@pytest.mark.parametrize(("vector_fails", "code"), [(False, 503), (True, 500)])
def test_no_document_store_and_no_vector(five, monkeypatch, vector_fails, code):
    _without_docs(five, monkeypatch)
    if vector_fails:
        monkeypatch.setattr(five.vec, "upsert_texts", _raise)
    else:
        monkeypatch.setattr(five.hybrid, "_vector", MagicMock(available=False))
    stores = _assert_refused(five, five.ingest(), code, SOURCE_NOT_CONFIRMED)
    assert stores["documents"] == "unavailable"
    _assert_no_record(five)


def test_an_unavailable_graph_is_a_503(five, monkeypatch):
    monkeypatch.setattr(type(five.graph), "available", property(lambda _self: False))
    stores = _assert_refused(five, five.ingest(), 503, SOURCE_NOT_CONFIRMED)
    assert stores["graph"] == "unavailable"


@pytest.mark.parametrize("vectors", [[], [[0.0, 1.0, 0.0, 0.5]] * 2])
def test_an_embedding_without_one_vector_for_each_text_is_not_a_saved_vector(five, monkeypatch, vectors):
    """The writer paired the texts with the vectors, so an empty answer saved no row."""
    _without_docs(five, monkeypatch)
    monkeypatch.setattr(five.vec, "_ef", lambda _texts: vectors)
    source_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    stores = _assert_refused(five, five.ingest(source_id=source_id), 500, SOURCE_NOT_CONFIRMED)
    assert stores["vector"] == "error: RuntimeError"
    assert five.where(source_id) == set()
    _assert_no_record(five)


@pytest.mark.parametrize("stores", [
    {}, None, {"documents": None}, {"documents": "okay"}, {"graph": "ok"},
    # The vector counts only when there is no document store.
    {"documents": "error: RuntimeError", "vector": "ok"}, {"vector": "ok"},
])
def test_an_unknown_receipt_is_a_500(either, monkeypatch, stores):
    monkeypatch.setattr(source_writer, "write_source",
                        lambda *_a, **_k: {"source_id": "s948", "metadata": {}, "stores": stores})
    assert _assert_refused(either, either.ingest(), 500, SOURCE_NOT_CONFIRMED) == (stores or {})
    _assert_no_record(either)


def test_an_exception_before_the_write_has_the_same_body(either, monkeypatch, caplog):
    """The wait for write.lock can end before the write starts."""
    monkeypatch.setattr(api, "write_lock", _raise)
    stores = _assert_refused(either, either.ingest(), 500, SOURCE_NOT_CONFIRMED)
    assert stores == {"documents": "error: RuntimeError"}
    assert "ingest failed: RuntimeError" in caplog.text


# ---------------------------------------------------------------------------
# #948: metadata that the document store cannot save
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metadata", [
    {"k": [float("nan")]}, {"k": {"deep": [float("inf")]}}, {"k": float("-inf")},
])
def test_metadata_without_a_json_form_changes_no_row(either, metadata):
    before = either.tables()
    response = either.ingest(metadata=metadata)
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "metadata must contain only values that JSON can represent"}
    # Not even the default pack of this user.
    assert either.tables() == before

    assert either.ingest(metadata={"k": [1.5, None, {"deep": "x"}]}).status_code == 200


@pytest.mark.parametrize("value", [float("nan"), object()])
def test_the_shared_source_write_refuses_it_before_the_first_store(either, value):
    """MCP, the CLI and fork call this function. Their own inputs cannot carry the value."""
    before = either.tables()
    with pytest.raises(ValueError, match="only values that JSON can represent"):
        source_writer.write_source(
            either.sql, either.hybrid, either.docs, either.vec, graph=either.graph,
            text="body", source_id="s948", metadata={"k": [value]}, pack_id=either.env.pack_id)
    assert either.tables() == before


# ---------------------------------------------------------------------------
# #952: the pack is being deleted or was replaced
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "body"), WRITES)
def test_a_write_to_a_pack_in_deletion_is_a_409(single, path, body):
    single.env.seed_endpoints()
    pack_id = single.default_pack() if path == "/api/ingest" else single.env.pack_id
    records = single.events(), single.events("ingest")
    single.start_deletion(pack_id)
    stores = _assert_refused(single, single.post(path, body), 409, PACK_CHANGED)
    # The source endpoint reads the default pack first. It has no receipt then.
    assert set(stores.values()) == (set() if path == "/api/ingest" else {ROLLED_BACK, REGISTRY_NOT_WRITTEN})
    assert single.where() == set()
    assert (single.events(), single.events("ingest")) == records
    assert "op952" not in single.post(path, body).text

    single.execute("DELETE FROM pack_delete_operations")
    assert single.post(path, body).status_code == 200


@pytest.mark.parametrize(("path", "body"), WRITES[:2])
def test_a_write_without_a_pack_id_is_a_409_when_the_default_pack_is_in_deletion(single, path, body):
    """The default pack is read before the write starts, so there is no receipt."""
    pack_id = single.default_pack()
    records = single.events()
    single.start_deletion(pack_id)
    response = single.client.post(path, json=body)
    assert _assert_refused(single, response, 409, PACK_CHANGED) == {}
    assert single.events() == records
    assert single.graph.get_node("Document", "n925") is None


@pytest.mark.parametrize(("path", "body"), WRITES)
def test_a_write_to_a_replaced_pack_is_a_409(single, monkeypatch, path, body):
    single.env.seed_endpoints()
    single.default_pack()
    monkeypatch.setattr(single.sql.shared_file, "pack_incarnation", lambda *_a, **_k: "older")
    _assert_refused(single, single.post(path, body), 409, PACK_CHANGED)


@pytest.mark.parametrize(("path", "body"), WRITES)
def test_a_damaged_file_layout_stays_a_500(single, path, body):
    """The same store exception, but a new read of the pack does not help."""
    single.env.seed_endpoints()
    single.default_pack()
    with contextlib.closing(sqlite3.connect(single.tmp_path / "single.db")) as conn, conn:
        conn.execute("CREATE TRIGGER other952 AFTER INSERT ON graph_nodes BEGIN SELECT 1; END")
    response = single.post(path, body)
    assert response.status_code == 500, response.text
    statuses = {"error: PackWriteRejectedError"} if path == "/api/ingest" else {ROLLED_BACK, REGISTRY_NOT_WRITTEN}
    assert set(response.json()["detail"]["stores"].values()) == statuses
    assert response.json()["detail"]["error"] != PACK_CHANGED


@pytest.mark.parametrize(("tool", "arguments", "bill"), [
    ("ontology_add_node", NODE_ARGS, "on_node_write"), ("ontology_add_edge", EDGE_ARGS, "on_edge_write"),
])
@pytest.mark.parametrize("era", ["legacy", "modern"])
def test_mcp_says_why_the_pack_refused_the_write(single, era, tool, arguments, bill):
    single.env.seed_endpoints()
    single.start_deletion(single.env.pack_id)
    result = single.env.call(era, tool, arguments)
    assert result["isError"] is True
    body = _body(result)
    assert body["refused"] == "pack_changed"
    assert set(body["stores"].values()) == {ROLLED_BACK, REGISTRY_NOT_WRITTEN}
    getattr(single.env.ctx["billing"], bill).assert_not_called()


# ---------------------------------------------------------------------------
# #952: the owner of the stored row cannot be read
# ---------------------------------------------------------------------------


def _damage(rest, node_id):
    rest.execute("UPDATE graph_nodes SET properties = '[]' WHERE node_id = ?", node_id)


@pytest.mark.parametrize(("path", "body", "damaged", "named"), [
    ("/api/nodes", {**NODE_ARGS, "node_id": "from925"}, "from925", "from925"),
    ("/api/edges", EDGE_ARGS, "from925", "from925"),
    ("/api/edges", EDGE_ARGS, "to925", "to925"),
    ("/api/ingest", {**SOURCE, "source_id": "from925"}, "from925", "from925"),
])
def test_a_damaged_row_is_a_503(either, path, body, damaged, named):
    if path == "/api/ingest":
        either.env.pack_id = ensure_default_pack(either.sql, "test-user")
    either.env.seed_endpoints()
    _damage(either, damaged)
    before = either.tables()
    stores = _assert_refused(either, either.post(path, body), 503, f"{named}: {UNVERIFIABLE}")
    assert stores == {}
    assert either.tables() == before
    _assert_no_record(either)


def test_foreign_document_precedes_damaged_graph(either):
    """다른 팩의 노드 문서가 있으면 손상된 그래프를 읽기 전에 원문 쓰기를 거부한다."""
    either.env.seed_endpoints()
    _damage(either, "from925")
    before = either.tables()
    response = either.ingest(source_id="from925")
    assert response.status_code == 422, response.text
    assert "source identity is already attributed to a different pack" in response.json()["detail"]
    assert either.tables() == before
    _assert_no_record(either)


@pytest.mark.parametrize(("path", "body", "store", "method"), [
    ("/api/nodes", NODE_ARGS, "docs", "get_node_doc"),
    ("/api/edges", EDGE_ARGS, "graph", "get_edge"),
    ("/api/ingest", SOURCE, "vec", "get_by_id"),
    ("/api/ingest", SOURCE, "docs", "get_node_doc"),
])
def test_a_failed_ownership_read_is_a_503(either, monkeypatch, path, body, store, method):
    either.env.seed_endpoints()
    monkeypatch.setattr(getattr(either, store), method, _raise)
    ident = {"/api/nodes": "n925", "/api/edges": "from925", "/api/ingest": "s948"}[path]
    assert _assert_refused(either, either.post(path, body), 503, f"{ident}: {UNVERIFIABLE}") == {}
    _assert_no_record(either)


@pytest.mark.parametrize("metadata", ["[]", "[1]", '"text"', "0"])
@pytest.mark.parametrize(("path", "body", "ident"), [
    ("/api/nodes", NODE_ARGS, "n925"), ("/api/ingest", SOURCE, "s948"),
])
def test_a_damaged_vector_row_is_a_503(either, path, body, ident, metadata):
    """Only the vector store has a row, and its metadata is not an object.

    The row belongs to another pack. The vector store found that only after the graph
    and the document store had saved the write.
    """
    vector = sqlite_vec.serialize_float32([1.0, 1.0, 0.0, 0.5])
    either.execute(either.vec._insert_sql(), ident, "pack952", vector, "text", metadata, name="vec.db")
    before = either.tables()
    assert _assert_refused(either, either.post(path, body), 503, f"{ident}: {UNVERIFIABLE}") == {}
    assert either.tables() == before
    assert either.vec.get_by_id(ident)["document"] == "text"
    _assert_no_record(either)


def test_the_free_tier_updates_its_source_and_refuses_a_second_one(either):
    either.set_tier("free")
    assert either.ingest().status_code == 200
    assert either.ingest(text="new body").status_code == 200
    response = either.ingest(source_id="second")
    assert response.status_code == 429, response.text
    assert either.where("second") == set()
    assert len(either.events("ingest")) == 2


@pytest.mark.parametrize("fault", ["raises", "damaged"])
def test_the_free_tier_limit_does_not_hide_an_unreadable_source(either, monkeypatch, fault):
    # The second source keeps the user at the limit when the damaged row has no owner.
    for source_id in ("s948", "other"):
        assert either.ingest(source_id=source_id).status_code == 200
    either.set_tier("free")
    if fault == "raises":
        monkeypatch.setattr(either.docs, "get_source", _raise)
    else:
        either.execute("UPDATE doc_sources SET metadata = '[]' WHERE source_id = 's948'", name="doc_store.db")
    before = either.tables()
    assert _assert_refused(either, either.ingest(text="new"), 503, f"s948: {UNVERIFIABLE}") == {}
    assert either.tables() == before


@pytest.mark.parametrize("path", ["/api/nodes", "/api/edges", "/api/ingest"])
def test_an_id_of_another_pack_stays_a_422(either, path):
    from opencrab.auth import principal_scope

    other = create_user(either.sql, "owner952")
    create_pack(either.sql, other, "pack952")
    with principal_scope(Principal(user_id=other, is_local=False, disabled=False)):
        for node_id in ("from925", "to925"):
            receipt = either.env.builder.add_node(
                "resource", "Document", node_id, {"title": "t"}, pack_id="pack952")
            assert receipt["stores"]["graph"] == "ok"
    body = {"/api/nodes": {**NODE_ARGS, "node_id": "from925"}, "/api/edges": EDGE_ARGS,
            "/api/ingest": {**SOURCE, "source_id": "from925"}}[path]
    response = either.post(path, body)
    assert response.status_code == 422, response.text
    assert "is already attributed to a different pack" in response.json()["detail"]
    assert "pack952" not in response.text and other not in response.text
    _assert_no_record(either)


def test_other_callers_get_the_same_exception_family_and_text(either, monkeypatch):
    """MCP and the pack loader catch the base types."""
    from opencrab.pack.write_gate import IdentityWriteRejectedError

    either.env.seed_endpoints()
    _damage(either, "from925")
    with pytest.raises(IdentityWriteRejectedError, match=UNVERIFIABLE) as raised:
        either.env.builder.add_node(
            "resource", "Document", "from925", {"title": "t"}, pack_id=either.env.pack_id)
    assert isinstance(raised.value, ValueError)
    result = either.env.call("modern", "ontology_add_node", {**NODE_ARGS, "node_id": "from925"})
    assert result["isError"] is True
    assert UNVERIFIABLE in result["content"][0]["text"]
