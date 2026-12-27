"""팩 정합성 진단(#237 1단계) 시험.

저장소는 factory가 만들고 내용은 MCP 도구(``pack_create``, ``pack_ingest``, ``pack_fork``)와 판본 쓰기로 넣는다.
결함은 저장소를 닫은 뒤 SQL로 넣는다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.query import HybridQuery
from opencrab.pack import audit
from opencrab.pack.ownership import anchor_node_id
from opencrab.versions import admin
from tests._document_indexes import drop_document_indexes
from tests._version_env import batch, law_item
from tests._versions_admin_env import AdminWorld
from tests.test_factory_single_file import _DIM, _point_at
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)

LAYOUTS = ["single", "five"]
A, B = "alpha", "beta"
SECRET = "sekret-body-marker"
# 노드 id로 쓸 수 없게 긴 원문 id. 제품은 이런 원문의 그래프 노드를 만들지 않는다.
RAW = f"{A}-raw-" + "x" * 600
NODE = f"{A}-e3"
_FILES = {"graph": "graph.db", "docs": "doc_store.db", "sql": "opencrab.db", "vec": "vectors.db"}
VEC = "vectors_kure"


class World:
    """한 배치의 저장소와 설정. ``open()``과 ``close()`` 사이에만 저장소가 열려 있다."""

    def __init__(self, layout: str, tmp_path: Path, monkeypatch) -> None:
        self.layout, self.monkeypatch = layout, monkeypatch
        self.admin: AdminWorld | None = None
        self.stores: tuple = ()
        if layout == "single":
            self.admin = AdminWorld(tmp_path, monkeypatch)
            self.settings, self.root = self.admin.settings, self.admin.root
            self.user_id = self.admin.user_id
            # 게시 root의 기본 자료는 일부러 어긋난 행이다.
            self.run("graph", "DELETE FROM graph_nodes WHERE node_id = 'n1'")
            self.run("docs", "DELETE FROM doc_nodes WHERE node_id = 'n1'")
            self.run("vec", f"DELETE FROM {VEC} WHERE node_id = 'v1'")
            # 벡터가 없는 원문이다(#1129). 행을 지우면 FTS에 고아가 남으므로 글만 비운다.
            self.run("docs", "UPDATE doc_sources SET text = '' WHERE source_id = 'src1'")
        else:
            from opencrab.config import Settings

            self.root = tmp_path / "five"
            self.root.mkdir()
            _point_at(monkeypatch, self.root)
            self.settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(self.root),
                                     EMBEDDING_BACKEND="openai", EMBED_DIM=_DIM)
            self.open()
            self.user_id = create_user(self.stores[3], "owner", is_local=True)
            self.close()

    def path(self, role: str) -> Path:
        return self.root / ("single.db" if self.layout == "single" else _FILES[role])

    def open(self) -> World:
        from opencrab.stores import factory

        graph, docs, vec, sql = self.stores = tuple(getattr(factory, f"make_{name}_store")(self.settings)
                                                    for name in ("graph", "doc", "vector", "sql"))
        billing = MagicMock()
        billing.on_ingest.return_value = {"ok": True}
        self.ctx = {"graph": graph, "docs": docs, "vector": vec, "sql": sql, "billing": billing,
                    "builder": OntologyBuilder(graph, docs, sql, vec=vec),
                    "hybrid": HybridQuery(vec, graph, doc_store=docs)}
        return self

    def close(self) -> None:
        if self.stores:
            assert self.ctx["hybrid"].stop_bm25_worker(timeout=10)
        for store in reversed(self.stores):
            store.close()
        self.stores = ()

    @property
    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, is_local=True, disabled=False)

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        import opencrab.mcp.tools as tools

        self.monkeypatch.setattr(tools, "_get_context", lambda: self.ctx)
        with principal_scope(self.principal):
            out = getattr(tools, tool)(**arguments)
        assert not out.get("error"), out
        assert not out.get("node_errors") and not out.get("edge_errors"), out
        return out

    def run(self, role: str, sql: str, params: tuple = ()) -> list[tuple]:
        """닫힌 파일에 문장 하나를 실행한다."""
        conn = admin._connect_write(self.path(role))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def fill_old_registry(self) -> None:
        """#635 앞의 판이 쓴 등록부 행을 만든다. 그래프의 노드와 엣지마다 하나다."""
        spaces = {node_id: (space, kind) for node_id, space, kind in self.run(
            "graph", "SELECT node_id, space_id, node_type FROM graph_nodes")}
        edges = self.run("graph", "SELECT from_id, relation, to_id FROM graph_edges")
        conn = admin._connect_write(self.path("sql"))
        try:
            conn.executemany("INSERT INTO ontology_nodes(space, node_type, node_id) VALUES (?, ?, ?)",
                             [(space, kind, node_id) for node_id, (space, kind) in sorted(spaces.items())])
            conn.executemany("INSERT INTO ontology_edges(from_space, from_id, relation, to_space, to_id) "
                             "VALUES (?, ?, ?, ?, ?)",
                             [(spaces[a][0], a, relation, spaces[b][0], b) for a, relation, b in edges])
        finally:
            conn.close()

    def set_vector_owner(self, node_id: str, pack: str) -> None:
        """벡터 행을 다른 파티션으로 옮긴다."""
        columns = "node_id, pack_id, metadata, document, embedding"
        columns = ", ".join(c for c in columns.split(", ") if c in self._vector_columns())
        [row] = self.run("vec", f"SELECT {columns} FROM {VEC} WHERE node_id = ?", (node_id,))
        values = [pack if name == "pack_id" else value for name, value in zip(columns.split(", "), row, strict=True)]
        self.run("vec", f"DELETE FROM {VEC} WHERE node_id = ?", (node_id,))
        self.run("vec", f"INSERT INTO {VEC}({columns}) VALUES ({', '.join('?' * len(values))})", tuple(values))

    def set_vector_metadata_owner(self, node_id: str, pack: str | None) -> None:
        """벡터 메타데이터의 ``pack_id``만 바꾼다. 파티션은 그대로다."""
        [(raw,)] = self.run("vec", f"SELECT metadata FROM {VEC} WHERE node_id = ?", (node_id,))
        meta = json.loads(raw) | {"pack_id": pack}
        self.run("vec", f"UPDATE {VEC} SET metadata = ? WHERE node_id = ?", (json.dumps(meta), node_id))

    def _vector_columns(self) -> set[str]:
        return {row[1] for row in self.run("vec", f"PRAGMA table_info({VEC})")}

    def audit(self, pack: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return audit.audit_packs(self.settings, pack, **kwargs)


def _content(pack: str) -> dict[str, Any]:
    def node(name: str, space: str = "concept", node_type: str = "Entity") -> dict[str, Any]:
        return {"space": space, "node_type": node_type, "node_id": f"{pack}-{name}",
                "properties": {"name": f"{pack} {name}", "entity_type": "other", "note": SECRET}}

    def edge(a: str, b: str) -> dict[str, Any]:
        return {"from_space": "concept", "from_id": f"{pack}-{a}", "relation": "related_to",
                "to_space": "concept", "to_id": f"{pack}-{b}"}

    return {"nodes": [node(f"e{i}") for i in range(4)],
            "edges": [edge("e0", "e1"), edge("e1", "e2")],
            "text": f"{pack} {SECRET}"}


def _write_source(world: World, pack: str, source_id: str) -> None:
    """원문 하나를 제품의 원문 쓰기로 넣는다."""
    from opencrab.pack.source_writer import write_source

    ctx = world.ctx
    with principal_scope(world.principal):
        receipt = write_source(ctx["sql"], ctx["hybrid"], ctx["docs"], ctx["vector"], graph=ctx["graph"],
                               text=f"{source_id[:20]} {SECRET}", source_id=source_id, pack_id=pack)
    assert all(str(receipt["stores"][leg]).startswith("ok") for leg in ("documents", "vector")), receipt


def _title_anchor(world: World, pack: str) -> None:
    """제목 백필 앵커처럼 그래프에만 있는 Dataset 노드로 바꾼다."""
    node_id = anchor_node_id(pack)
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.created_by', 'title-backfill') "
                       "WHERE node_id = ?", (node_id,))
    world.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (node_id,))


def _build(layout: str, tmp_path: Path, monkeypatch) -> World:
    w = World(layout, tmp_path, monkeypatch).open()
    for pack in (A, B):
        w.call("pack_create", title=pack, pack_id=pack, **_content(pack))
        _write_source(w, pack, f"{pack}-src")
    _write_source(w, A, RAW)
    w.close()
    return w


@pytest.fixture(params=LAYOUTS)
def world(request, tmp_path, monkeypatch):
    w = _build(request.param, tmp_path, monkeypatch)
    yield w
    w.close()


@pytest.fixture
def single(tmp_path, monkeypatch):
    w = _build("single", tmp_path, monkeypatch)
    yield w
    w.close()


def _hits(out: dict[str, Any]) -> dict[str, int]:
    return {name: check["count"] for name, check in out["checks"].items() if check["count"]}


# ---------------------------------------------------------------------------
# 건강한 저장소
# ---------------------------------------------------------------------------


def test_healthy_packs_pass(world):
    """제품 쓰기 경로로 만든 팩은 모든 검사가 0이다. 정상 차이는 건수로만 나온다."""
    _title_anchor(world, A)
    for pack in (None, A, B):
        out = world.audit(pack, json_values=True)
        assert (out["gate"], _hits(out)) == ("pass", {}), (pack, out)
        assert out["schema"] == "localcrab.pack-audit/v1"
        assert out["snapshot"] == ("single" if world.layout == "single" else "per_file")
    out = world.audit(A)
    assert out["counts"]["sources_only"] == 1 and out["counts"]["title_anchors"] == 1
    assert out["counts"]["nodes_without_vector"] == out["counts"]["forked_sources_without_vector"] == 0
    assert out["nodes_without_vector"] == {}
    assert out["scope"] == {"pack_id": A, "status": "ready"}
    assert out["counts"]["graph_edges"] == 2
    assert out["counts"]["graph_nodes"] == out["counts"]["doc_nodes"] + 1
    whole = world.audit()
    assert whole["packs_with_findings"] == {}
    assert whole["counts"]["vectors"] >= out["counts"]["vectors"] + 1


def test_forked_and_versioned_packs_pass(single):
    """fork한 팩, 노드 id가 될 수 없는 긴 원문 id와 판본 행(대상, 판본, 조각, 근거)이 있는 팩도 0이다."""
    assert admin.install_apply(single.settings)["result"] == "installed"
    single.admin.record(batch(law_item(body="body", chunks=["조각 하나", "조각 둘"],
                                       evidence=[{"purpose": "basis", "ordinal": 0}]), pack=A))
    single.open()
    _write_source(single, B, "long-" + "x" * 600)
    single.call("pack_fork", pack_id=B, title="fork")
    single.close()
    out = single.audit(json_values=True)
    assert (out["gate"], _hits(out)) == ("pass", {}), out
    assert out["counts"]["sources_only"] >= 2
    assert single.run("sql", "SELECT count(*) FROM packs WHERE forked_from = ?", (B,)) == [(1,)]


def _inc(name: str, space: str = "resource", node_type: str = "Document", **extra: Any) -> dict[str, Any]:
    return {"id": f"inc-{name}", "label": name, "node_type": node_type, "space": space, **extra}


def _load_inc(world: World, tmp_path: Path, nodes: list[dict[str, Any]], chunks: list[str]) -> dict[str, Any]:
    """팩 ``inc``를 제품의 증분 적재로 파일과 맞추고 진단한다."""
    from opencrab.pack import load

    nodes_file, chunks_file = tmp_path / "nodes.jsonl", tmp_path / "chunks.jsonl"
    nodes_file.write_text("".join(json.dumps(node) + "\n" for node in nodes), encoding="utf-8")
    chunks_file.write_text("".join(
        json.dumps({"id": f"inc-{name}", "document_id": "inc-n1", "text": f"text {name}"}) + "\n"
        for name in chunks), encoding="utf-8")
    new = not world.run("sql", "SELECT 1 FROM packs WHERE pack_id = 'inc'")
    world.open()
    graph, docs, vec, sql = world.stores
    if new:
        world.call("pack_create", title="inc", pack_id="inc", nodes=[], edges=[])
    with principal_scope(world.principal):
        state = load.live_pack_state("inc", graph, docs, vec)
        loaded = load.load_nodes_incremental("inc", nodes_file, world.ctx["builder"], {}, state["nodes"], graph,
                                             docs, state["doc_node_spaces"], vec=vec, sql=sql)
        done = load.load_chunks_incremental("inc", chunks_file, vec, docs, state["chunks"], sql=sql)
        load.incremental_finalize("inc", graph, docs, vec, state, set(loaded[5]), set(done[5]), set(), True,
                                  len(nodes), len(chunks), sql=sql)
    world.close()
    return world.audit("inc", json_values=True)


def test_incremental_loads_leave_no_findings(world, tmp_path):
    """제품의 증분 적재로 노드를 바꾸고, 공간을 옮기고, 지운 뒤에도 0이다."""
    for nodes, chunks in (([_inc("n1"), _inc("n2"), _inc("n3"), _inc("n4")], ["c1", "c2"]),
                          ([_inc("n1", note="new"), _inc("n2", "concept", "Entity"), _inc("n4")], ["c1", "c3"])):
        assert _hits(_load_inc(world, tmp_path, nodes, chunks)) == {}
    assert world.run("graph", "SELECT count(*) FROM graph_nodes WHERE node_id = 'inc-n3'") == [(0,)]
    assert _hits(world.audit(json_values=True)) == {}


def test_the_same_file_repairs_what_the_audit_finds(world, tmp_path):
    """#1129의 새 검사와 노드의 빈칸은 같은 파일의 증분 적재 뒤에 0이다."""
    nodes, chunks = [_inc("n1"), _inc("n2"), _inc("n3")], ["c1", "c2"]
    assert _hits(_load_inc(world, tmp_path, nodes, chunks)) == {}
    for lost in ("inc-c1", "inc-n1"):
        _drop_vector(world, lost)
    _source_node(world, "inc-c2")
    _set_type(world, "inc-n2", "OntologyAxis")
    _set_type(world, "inc-n3", "Document", "claim")
    out = world.audit("inc")
    assert _hits(out) == {"vector_missing": 1, "source_node_missing": 1, "node_type_unknown": 1, "node_space_differs": 1}
    assert out["nodes_without_vector"] == {"Document": 1}
    out = _load_inc(world, tmp_path, nodes, chunks)
    assert (_hits(out), out["nodes_without_vector"]) == ({}, {})


def test_a_wrong_space_only_in_the_properties_needs_a_changed_row(world, tmp_path):
    """증분 적재는 열의 공간이 맞으면 같은 노드로 본다. 파일에서 그 노드의 속성을 바꾸면 공간도 함께 맞는다."""
    _load_inc(world, tmp_path, [_inc("n1")], [])
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.space', 'claim') "
                       "WHERE node_id = 'inc-n1'")
    assert _hits(world.audit("inc")) == {"node_space_differs": 1}
    assert _hits(_load_inc(world, tmp_path, [_inc("n1", note="new")], [])) == {}


def test_a_document_with_another_property_space_needs_a_changed_row(world, tmp_path):
    """증분 적재는 속성 ``space``를 견주지 않는다. 다른 속성을 바꾸면 문서와 벡터가 함께 맞는다(#1169)."""
    _load_inc(world, tmp_path, [_inc("n1", properties={"space": "claim"})], [])
    assert _hits(world.audit("inc")) == {}
    for value, hits in (("claim", 1), ("", 1), (None, 1), (3, 1), ("resource", 0)):
        world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.space', ?) WHERE node_id = 'inc-n1'", (value,))
        assert _hits(world.audit("inc")) == ({"property_space_differs": 1} if hits else {})
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.space', 'claim') WHERE node_id = 'inc-n1'")
    assert _hits(_load_inc(world, tmp_path, [_inc("n1")], [])) == {"property_space_differs": 1}
    assert _hits(_load_inc(world, tmp_path, [_inc("n1", note="new")], [])) == {}


# ---------------------------------------------------------------------------
# 결함마다 양성 대조군
# ---------------------------------------------------------------------------

_SET_OWNER = "UPDATE {t} SET {c} = json_set({c}, '$.pack_id', ?) WHERE {i} = ?"


def _set_owner(world: World, role: str, table: str, column: str, key: str, pack: str, row_id: str) -> None:
    world.run(role, _SET_OWNER.format(t=table, c=column, i=key), (pack, row_id))


def _edge_missing(w):
    w.run("graph", "UPDATE graph_edges SET to_id = 'nowhere' WHERE from_id = ?", (f"{A}-e1",))


def _edge_type(w):
    w.run("graph", "UPDATE graph_edges SET to_type = 'Topic' WHERE from_id = ?", (f"{A}-e1",))


def _edge_owner(w):
    w.run("graph", "UPDATE graph_edges SET to_id = ? WHERE from_id = ?", (f"{B}-e3", f"{A}-e1"))


def _edge_grammar(w):
    w.run("graph", "UPDATE graph_edges SET relation = 'supports' WHERE from_id = ?", (f"{A}-e1",))


def _graph_missing(w):
    w.run("graph", "DELETE FROM graph_nodes WHERE node_id = ?", (f"{A}-e3",))


def _document_missing(w):
    w.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (f"{A}-e3",))


def _document_type(w):
    w.run("docs", "UPDATE doc_nodes SET node_type = 'Topic' WHERE node_id = ?", (f"{A}-e3",))


def _document_space(w):
    """정상 공간의 문서와 다른 공간의 잔여 문서가 함께 있다."""
    w.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                  "SELECT 'resource', node_id, node_type, properties, updated_at FROM doc_nodes WHERE node_id = ?",
          (f"{A}-e3",))


def _property_space(w):
    """그래프는 노드의 공간으로 덮고 문서에는 받은 값이 남은 상태(#1169 이전)."""
    w.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.space', 'claim') WHERE node_id = ?", (f"{A}-e3",))


def _document_owner(w):
    _set_owner(w, "docs", "doc_nodes", "properties", "node_id", B, f"{A}-e3")


def _source_owner(w):
    _set_owner(w, "docs", "doc_sources", "metadata", "source_id", B, f"{A}-src")


def _vector_owner(w):
    w.set_vector_owner(f"{A}-e3", B)


def _vector_owner_of_source(w):
    w.set_vector_owner(RAW, B)


def _vector_orphan(w):
    w.run("docs", "DELETE FROM doc_sources WHERE source_id = ?", (RAW,))


def _vector_text(w, node_id: str = f"{A}-src", text: str = "지운 글"):
    w.run("vec", f"UPDATE {VEC} SET document = ? WHERE node_id = ?", (text, node_id))


def _name_node(w, node_id: str = f"{A}-e3", **props: Any) -> None:
    """그래프와 문서의 속성을 나중에 채운다. 벡터는 그대로다(#1268)."""
    for role, table in (("graph", "graph_nodes"), ("docs", "doc_nodes")):
        w.run(role, f"UPDATE {table} SET properties = json_patch(properties, ?) WHERE node_id = ?",
              (json.dumps(props), node_id))


def _drop_vector(w, node_id: str = f"{A}-src"):
    w.run("vec", f"DELETE FROM {VEC} WHERE node_id = ?", (node_id,))


def _source_node(w, source_id: str = f"{A}-src"):
    w.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.node_id', 'nowhere') "
                  "WHERE source_id = ?", (source_id,))


def _foreign_source_node(w, source_id: str = f"{A}-src"):
    w.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.node_id', ?) WHERE source_id = ?",
          (f"{B}-e1", source_id))


def _claim_without_evidence(w):
    w.open()
    w.call("ontology_add_node", space="claim", node_type="Claim", node_id=f"{A}-claim",
           properties={"statement": "claim"}, pack_id=A)
    w.close()


def _promoted_without_evidence(w):
    _claim_without_evidence(w)
    w.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.status', 'promoted') "
                   "WHERE node_id = ?", (f"{A}-claim",))


def _influences(**properties):
    def write(w):
        w.open()
        w.call("ontology_add_edge", from_space="concept", from_id=f"{A}-e1", relation="influences", to_space="concept",
               to_id=f"{A}-e2", properties=properties, pack_id=A)
        w.close()
    return write


def _unregistered(w):
    w.run("sql", "DELETE FROM packs WHERE pack_id = ?", (A,))


def _status(status: str):
    def write(w):
        w.run("sql", "UPDATE packs SET status = ? WHERE pack_id = ?", (status, A))
    return write


def _nan(w):
    w.run("graph", "UPDATE graph_nodes SET properties = substr(properties, 1, length(properties) - 1) "
                   "|| ', \"score\": NaN}' WHERE node_id = ?", (f"{A}-e3",))


# 이름: (결함을 넣는 함수, 판정, 예시 id, 결함이 걸친 팩)
DEFECTS = {
    "edge_endpoint_missing": (_edge_missing, "fail", "nowhere", {A}),
    "edge_endpoint_type_differs": (_edge_type, "fail", f"{A}-e2", {A}),
    "edge_endpoint_owner_differs": (_edge_owner, "warn", f"{B}-e3", {A, B}),
    "edge_not_in_grammar": (_edge_grammar, "warn", f"{A}-e1 -[supports]-> {A}-e2", {A}),
    "relation_requirement": (_claim_without_evidence, "warn", f"{A}-claim", {A}),
    "claim_promoted_without_evidence": (_promoted_without_evidence, "warn", f"{A}-claim", {A}),
    "causal_basis_missing": (_influences(method="experiment"), "warn", f"{A}-e1 -[influences]-> {A}-e2", {A}),
    "causal_evidence_missing": (_influences(method="experiment", evidence_ids=["nowhere"]), "warn", "nowhere", {A}),
    "graph_missing": (_graph_missing, "fail", f"{A}-e3", {A}),
    "document_missing": (_document_missing, "fail", f"{A}-e3", {A}),
    "document_type_differs": (_document_type, "fail", f"{A}-e3", {A}),
    "document_space_differs": (_document_space, "fail", f"{A}-e3", {A}),
    "property_space_differs": (_property_space, "warn", f"{A}-e3", {A}),
    "document_owner_differs": (_document_owner, "fail", f"{A}-e3", {A, B}),
    "source_owner_differs": (_source_owner, "fail", f"{A}-src", {A, B}),
    "vector_owner_differs": (_vector_owner, "fail", f"{A}-e3", {A, B}),
    "vector_orphan": (_vector_orphan, "fail", RAW, {A}),
    "vector_text_differs": (_vector_text, "fail", f"{A}-src", {A}),
    "vector_text_incomplete": (lambda w: _name_node(w, name="연장근로 가산"), "warn", f"{A}-e3", {A}),
    "vector_missing": (_drop_vector, "warn", f"{A}-src", {A}),
    "source_node_missing": (_source_node, "warn", f"{A}-src", {A}),
    "source_node_owner_differs": (_foreign_source_node, "warn", f"{A}-src", {A}),
    "node_type_unknown": (lambda w: _set_type(w, f"{A}-e3", "OntologyAxis"), "warn", f"{A}-e3", {A}),
    "node_space_differs": (lambda w: _set_type(w, f"{A}-e3", "Entity", "claim"), "warn", f"{A}-e3", {A}),
    "pack_unregistered": (_unregistered, "fail", A, {A}),
    "pack_partial": (_status("partial"), "fail", A, {A}),
    "pack_creating": (_status("creating"), "warn", A, {A}),
    "json_not_standard": (_nan, "fail", f"{A}-e3", {A}),
}


# 근거 없는 promoted 주장은 근거가 없는 주장이기도 하다(#1090).
ALSO = {"claim_promoted_without_evidence": {"relation_requirement": 1}}


def test_every_check_has_a_positive_control():
    assert set(DEFECTS) | {"rows_without_pack", "vector_table_not_configured"} == set(audit.CHECKS)


@pytest.mark.parametrize("check", DEFECTS)
def test_each_defect_raises_only_its_check(world, check):
    """결함 하나는 그 검사만 한 건으로 올린다. 걸친 팩에만 나온다."""
    inject, gate, sample, packs = DEFECTS[check]
    found = {check: 1} | ALSO.get(check, {})
    inject(world)
    for scope in (None, A, B):
        out = world.audit(scope, json_values=True)
        if scope is not None and scope not in packs:
            assert (out["gate"], _hits(out)) == ("pass", {}), (scope, out)
            continue
        assert (out["gate"], _hits(out)) == (gate, found), (scope, out)
        assert out["checks"][check]["samples"] == [sample]
        if scope is None:
            assert out["packs_with_findings"] == {pack: found for pack in packs}


def test_a_document_of_another_pack_with_another_property_space_is_told_to_both(world):
    _property_space(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) WHERE node_id = ?", (B, f"{A}-e3"))
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"document_owner_differs": 1, "property_space_differs": 1}


def test_leftover_document_that_names_its_own_space_is_one_finding(world):
    """다른 공간에 남은 문서는 ``document_space_differs``가 센다. 속성의 공간은 같은 공간의 문서만 본다(#1169)."""
    _document_space(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.space', 'resource') "
                      "WHERE node_id = ? AND space = 'resource'", (f"{A}-e3",))
    assert _hits(world.audit()) == {"document_space_differs": 1}


def test_leftover_document_of_another_pack_is_an_owner_finding(world):
    """다른 공간에 남은 문서가 다른 팩의 것이면 공간과 소유를 모두 알린다."""
    _document_space(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                      "WHERE node_id = ? AND space = 'resource'", (B, f"{A}-e3"))
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"document_owner_differs": 1, "document_space_differs": 1}


@pytest.mark.parametrize("node_id", [f"{A}-e3", RAW])
@pytest.mark.parametrize("pack", [B, None])
def test_vector_metadata_owner_is_checked(world, node_id, pack):
    """파티션은 맞고 메타데이터의 팩만 다르면 그 팩의 검색에 나오지 않는다. 소유 팩의 결함이다."""
    world.set_vector_metadata_owner(node_id, pack)
    assert _hits(world.audit()) == {"vector_owner_differs": 1} == _hits(world.audit(A))
    assert _hits(world.audit(B)) == {}


@pytest.mark.parametrize("node_id, text, hits", [
    (f"{A}-e3", "지운 글", 1),
    (f"{A}-e3", f"{A} e3 Entity 옛 속성", 0),  # 노드의 글은 id로 시작한다. 이름(`alpha e3`)이 들어 있다.
    (f"{A}-src", f"{A} src TextUnit", 1),  # 원문이 있는 id에 노드의 글이 들어 있다.
    (RAW, "", 1),
])
def test_the_text_of_a_vector_is_that_of_its_source_or_node(world, node_id, text, hits):
    """원문이 있으면 원문의 글이고, 없으면 노드의 글이다(#1165)."""
    _vector_text(world, node_id, text)
    for scope in (None, A):
        assert _hits(world.audit(scope)) == ({"vector_text_differs": 1} if hits else {})
    assert _hits(world.audit(B)) == {}


def test_a_forked_node_keeps_the_text_of_the_original_id(world):
    """포크는 벡터를 다시 만들지 않고 복사한다. 원문의 글은 그대로 견준다."""
    world.open()
    fork = world.call("pack_fork", pack_id=B, title="fork")["pack_id"]
    world.close()
    assert _hits(world.audit(fork)) == {}
    [(source_id,)] = world.run("docs", "SELECT source_id FROM doc_sources WHERE json_extract(metadata, '$.pack_id') = ?",
                               (fork,))
    _vector_text(world, source_id)
    assert _hits(world.audit(fork)) == {"vector_text_differs": 1}


_NAME = {"name": "연장근로 가산", "label": "연장근로 가산"}


@pytest.mark.parametrize("props, text, lost", [
    (_NAME, "Entity pack id alpha pack alpha degree 0", ["name", "label"]),
    (_NAME, "", ["name", "label"]),
    (_NAME | {"description": "둘째"}, "Entity 연장근로 가산", ["description"]),
    # 뜻이 같은 글. 차례가 다르거나, 저장소가 더한 키가 있거나, 같은 값이 다른 이름의 속성으로 들어 있다.
    (_NAME, "Entity degree 0 연장근로 가산", []),
    (_NAME, "Entity 연장근로 가산 연장근로 가산 id alpha-e3 space concept", []),
    (_NAME | {"statement": "연장근로 가산"}, "Entity statement 연장근로 가산", []),
    ({"name": "", "label": None, "degree": 3}, "Entity degree 0", []),  # 본문 속성이 없다
    # 목록과 사전은 지금의 꼴이나 풀어 쓴 옛 꼴이다.
    ({"heading_path": ["제1장", "총칙"]}, "Entity ['제1장', '총칙']", []),
    ({"heading_path": ["제1장", "총칙"]}, "Entity heading path 제1장 총칙", []),
    ({"heading_path": ["제1장", "총칙"]}, "Entity heading path 제1장", ["heading_path"]),
    ({"evidence": {"law_id": "근로기준법"}}, "Entity evidence law id 근로기준법", []),
    # 사전은 키의 차례와 상관없다. 그래프는 차례만 다른 노드를 같은 것으로 본다.
    ({"evidence": {"source_id": "doc", "page": 2}}, "Entity {'page': 2, 'source_id': 'doc'}", []),
    ({"evidence": {"source_id": "doc", "page": 2}}, "Entity {'page': 3, 'source_id': 'doc'}", ["evidence"]),
    ({"evidence": {"b": "줄\n'바꿈'", "a": [{"c": None}, True]}}, "Entity " + str({"a": [{"c": None}, True], "b": "줄\n'바꿈'"}), []),
    # 최상위 글은 글자 그대로 견준다. 줄 바꿈과, 역슬래시와 n은 다른 글이다.
    ({"name": "보고서\n2026", "source": "보고서\\n2026"}, "Entity 보고서\\n2026", ["name"]),
    ({"name": "보고서\n2026"}, "Entity 보고서\n2026", []),
    ({"evidence": [[[["깊은 값"]]]]}, "Entity evidence", ["evidence"]),
    ({"risk": 0, "limitation": False, "law": [None], "standard": 7}, "Entity", ["standard"]),
    ({"rationale": "가" * 1300}, "Entity rationale " + "가" * 1200, ["rationale"]),
    ({"evidence": {"note": "가" * 1300}}, "Entity evidence note " + "가" * 1200, ["evidence"]),
    ({"rationale": "가" * 1300}, "Entity rationale " + "가" * 1300, []),
    ({"text": "본문", "provenance": {"method": "x"}}, "Entity 본문", []),
])
def test_a_vector_text_without_the_body_of_its_node_is_counted(world, props, text, lost):
    """값이 있는 본문 속성이 벡터의 글 어디에도 없는 노드를 센다(#1268). 글 전체가 같은지는 보지 않는다."""
    _name_node(world, **({"name": None} | props))
    _vector_text(world, NODE, f"{A} e3 {text}".rstrip())
    for scope in (None, A):
        out = world.audit(scope)
        assert _hits(out) == ({"vector_text_incomplete": 1} if lost else {})
        assert out["checks"]["vector_text_incomplete"]["fields"] == dict.fromkeys(lost, 1)
    assert _hits(world.audit(B)) == {}


def test_vector_text_check_uses_the_property_limit():
    """본문 문자열과 객체 안의 문자열 모두 65,536번째 글자까지 견준다."""
    value = "가" * 65535 + "나다"
    for name, prop in (("rationale", value), ("evidence", {"note": value})):
        assert audit.missing_fields("n", "n Entity " + value[:65535], {name: prop}) == (name,)
        assert audit.missing_fields("n", "n Entity " + value[:65536], {name: prop}) == ()


def test_only_the_vector_of_the_node_itself_is_compared_with_its_body(world):
    """다른 쪽의 글, 다른 팩의 벡터와 원문의 칸은 다른 검사의 몫이다. 한 id를 두 검사가 함께 세지 않는다."""
    _name_node(world, name="연장근로 가산")
    _vector_text(world, NODE, "지운 글")
    assert _hits(world.audit()) == {"vector_text_differs": 1}
    _vector_text(world, NODE, f"{A} e3 Entity")
    _vector_owner(world)
    assert _hits(world.audit()) == {"vector_owner_differs": 1}
    _drop_vector(world, NODE)
    assert _hits(world.audit()) == {}
    # 원문의 글이 우연히 그 id로 시작해도 원문의 칸이다.
    world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (f"{A} src 원문", f"{A}-src"))
    _vector_text(world, f"{A}-src", f"{A} src 원문")
    _name_node(world, f"{A}-src", name="없는 이름")
    assert _hits(world.audit()) == {}


@pytest.mark.parametrize("raw", [b"{", b'{"pack_id": "alpha", "name": "\xff"}', b'{"name": "a", "name": "b"}'])
def test_damaged_properties_do_not_stop_the_comparison(raw):
    """손상된 속성은 견주지 않는다. 같은 묶음의 다른 노드는 판정한다."""
    import sqlite3
    from types import SimpleNamespace

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE graph_nodes(node_id TEXT, properties TEXT)")
    conn.execute("INSERT INTO graph_nodes VALUES ('n1', CAST(? AS TEXT)), ('n2', '{\"name\": \"이름\"}')", (raw,))
    states = {node_id: audit.NodeState(graph=(A, "Entity", "concept"), has_vector=True, vector=A,
                                       vector_text=f"{node_id} Entity") for node_id in ("n1", "n2")}
    audit._Store.read_lost_fields(SimpleNamespace(nodes=SimpleNamespace(conn=conn)), states)
    assert (states["n1"].lost_fields, states["n2"].lost_fields) == ((), ("name",))


def test_a_vector_table_without_texts_skips_both_text_checks(world, monkeypatch):
    """글 열이 없는 벡터 표에서는 글을 보는 두 검사를 하지 않았다고 적는다."""
    from opencrab.stores import sqlite_vec_store

    _name_node(world, name="연장근로 가산")
    monkeypatch.setattr(sqlite_vec_store, "vec0_auxiliary", lambda *args: None)
    out = world.audit()
    names = {"vector_text_differs", "vector_text_incomplete"}
    assert _hits(out) == {} and not names & set(out["checks"])
    assert {item["name"] for item in out["not_checked"] if item["reason"] == "no_document_column"} == names


def test_the_body_of_a_node_is_read_once(world, monkeypatch):
    """한 노드는 문서와 벡터의 표에도 나온다. 속성은 한 번만 견준다."""
    seen: list[str] = []
    real = audit.missing_fields
    monkeypatch.setattr(audit, "missing_fields", lambda node_id, *args: seen.append(node_id) or real(node_id, *args))
    for scope in (None, A):
        seen.clear()
        world.audit(scope)
        assert NODE in seen and len(seen) == len(set(seen))


def test_a_forked_vector_without_the_name_is_counted_after_it_is_written_again(world):
    """포크가 복사한 글은 원본의 값이므로 보지 않는다. 포크의 id로 다시 쓴 글은 본다."""
    _name_node(world, f"{B}-e3", name="연장근로 가산")
    world.open()
    fork = world.call("pack_fork", pack_id=B, title="fork")["pack_id"]
    world.close()
    assert _hits(world.audit()) == {"vector_text_incomplete": 1} == _hits(world.audit(B))
    assert _hits(world.audit(fork)) == {}
    [(node_id,)] = world.run("graph", "SELECT node_id FROM graph_nodes WHERE node_id LIKE ?", (f"{B}-e3~%",))
    _vector_text(world, node_id, f"{node_id.replace('-', ' ')} Entity")
    assert _hits(world.audit(fork)) == {"vector_text_incomplete": 1}


def test_the_ids_before_the_forks_of_a_node():
    """fork의 표시는 id 끝의 `~`와 16진수 12자다. 옮긴 노드도 id로 안다."""
    from opencrab.pack.audit import text_differs

    one, two = "n-1~0123456789ab", "n-1~0123456789ab~abcdef012345"
    assert not any(text_differs(two, text, None) for text in (
        "n 1 Entity 이름", "n 1~0123456789ab Entity", "n 1~0123456789ab~abcdef012345 Entity", "n 1"))
    assert text_differs(one, "n 1~abcdef012345 Entity", None)
    assert text_differs("n-1~short", "n 1 Entity", None)
    assert text_differs("n1", "n10 지운 글", None)
    assert text_differs("~0123456789ab", " 지운 글", None)


@pytest.mark.parametrize("axis", ["vector", "source"])
def test_missing_graph_node_does_not_hide_an_owner_conflict(world, axis):
    """그래프 노드가 없는 id에서 벡터나 원문의 팩이 문서와 다르면 두 팩에 모두 나온다."""
    if axis == "vector":
        _vector_owner(world)
    else:
        world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 'x', ?, '')",
                  (f"{A}-e3", json.dumps({"pack_id": B})))
    _graph_missing(world)
    assert _hits(world.audit()) == {"graph_missing": 1, f"{axis}_owner_differs": 1} == _hits(world.audit(A))
    assert _hits(world.audit(B)) == {f"{axis}_owner_differs": 1}


@pytest.mark.parametrize("batch", [1, 500])
def test_id_with_documents_in_two_spaces_is_counted_once(world, monkeypatch, batch):
    """두 문서가 같은 묶음에 있어도, 다른 묶음에 있어도 한 번 센다."""
    monkeypatch.setattr(audit, "_BATCH", batch)
    _document_space(world)
    _graph_missing(world)
    assert _hits(world.audit()) == {"graph_missing": 1} == _hits(world.audit(A))


@pytest.mark.parametrize("stored,node_type,count", [
    ("claim", "Entity", 2),  # 저장된 공간이 유형보다 먼저다. 이 노드의 두 엣지가 모두 문법에 없게 된다.
    ("concept", "PackType", 0),
    (None, "Entity", 0),
    (None, "Claim", 2),
    (None, "PackType", 0),
])
def test_edge_grammar_uses_the_stored_space_and_then_the_type(world, stored, node_type, count):
    world.run("graph", "UPDATE graph_nodes SET space_id = ?, node_type = ?, "
                       "properties = json_remove(properties, '$.space') WHERE node_id = ?",
              (stored, node_type, f"{A}-e1"))
    world.run("graph", "UPDATE graph_edges SET from_type = ? WHERE from_id = ?", (node_type, f"{A}-e1"))
    assert _hits(world.audit()).get("edge_not_in_grammar", 0) == count


def test_edge_grammar_reads_the_space_like_every_other_reader(world):
    """속성에 적힌 공간이 열보다 먼저다."""
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.space', 'claim') WHERE node_id = ?",
              (f"{A}-e1",))
    assert _hits(world.audit())["edge_not_in_grammar"] == 2


@pytest.mark.parametrize("value", ["[]", '["claim"]', '{"a": 1}', "5", "true", '""', "null"])
def test_a_space_in_the_properties_that_is_not_a_name_does_not_count(world, value):
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.space', json(?)) WHERE node_id = ?",
              (value, f"{A}-e1"))
    assert "edge_not_in_grammar" not in _hits(world.audit())


def test_foreign_edge_inside_one_pack_is_counted_once(world):
    """두 끝점이 모두 A의 노드인 B의 엣지는 A의 진단에서 한 번만 센다."""
    _set_owner(world, "graph", "graph_edges", "properties", "from_id", B, f"{A}-e0")
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"edge_endpoint_owner_differs": 1}


def test_vector_owner_is_checked_against_a_source_without_graph_node(world):
    _vector_owner_of_source(world)
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"vector_owner_differs": 1}


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("empty", ["{}", '{"pack_id": 0}'])
@pytest.mark.parametrize("tag, hits", [(A, {}), ("report.pdf", {"vector_owner_differs": 1})])
def test_source_tag_owns_a_source_only_when_it_names_a_pack(world, tag, hits, empty, indexed):
    """``pack_id``가 없는 원문은 ``source``가 등록된 팩일 때만 그 팩의 것이다. 팩 색인이 있어도 같다."""
    if indexed:
        _pack_indexes(world)
    else:
        drop_document_indexes(world.path("docs"))
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(?, '$.source', ?) WHERE source_id = ?",
              (empty, tag, RAW))
    out = world.audit(A)
    assert _hits(out) == hits, out
    assert out["counts"]["doc_sources"] == 1 + (tag == A)  # alpha-src와, 폴백이 맞으면 alpha-raw
    whole = world.audit()
    assert _hits(whole) == {**hits, "rows_without_pack": 1}
    assert whole["checks"]["rows_without_pack"]["tables"]["doc_sources"] == {"count": 1, "fallback_tagged": 1}


def test_rows_without_pack_are_counted_per_table(world):
    world.run("graph", "UPDATE graph_nodes SET properties = json_remove(properties, '$.pack_id') WHERE node_id = ?",
              (f"{A}-e3",))
    out = world.audit()
    tables = out["checks"]["rows_without_pack"]["tables"]
    assert tables["graph_nodes"] == {"count": 1, "fallback_tagged": 0}
    assert tables["doc_nodes"] == tables["graph_edges"] == tables["doc_sources"] == {"count": 0, "fallback_tagged": 0}
    assert _hits(out) == {"rows_without_pack": 1, "document_owner_differs": 1, "vector_owner_differs": 1}


def test_edge_to_a_node_without_pack_is_not_an_owner_finding(world):
    """소유 팩이 없는 옛 노드로 가는 엣지는 저장소가 허용한다. 그 노드는 ``rows_without_pack``이 센다."""
    world.run("graph", "UPDATE graph_nodes SET properties = json_remove(properties, '$.pack_id') WHERE node_id = ?",
              (f"{A}-e2",))
    out = world.audit()
    assert out["checks"]["edge_endpoint_owner_differs"]["count"] == 0
    assert out["checks"]["rows_without_pack"]["count"] == 1


@pytest.mark.parametrize("value", ["0", "false", "''", "null"])
def test_empty_pack_values_are_rows_without_pack(world, value):
    """저장된 ``pack_id``가 빈 값, 0, false, null이면 소유 팩이 없다."""
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.pack_id', "
                      + (f"json('{value}')" if value != "''" else "''") + ") WHERE source_id = ?", (f"{A}-src",))
    tables = world.audit()["checks"]["rows_without_pack"]["tables"]
    assert tables["doc_sources"]["count"] == 1


@pytest.mark.parametrize("value", ["5", "true", json.dumps({"note": SECRET}), json.dumps([SECRET])])
def test_pack_values_that_are_not_strings_name_no_pack(world, value):
    """문자열이 아닌 ``pack_id``는 어느 팩의 조회에도 걸리지 않는다. 값은 팩 이름으로 출력하지 않는다."""
    for role, table, column, key, row_id in (("docs", "doc_sources", "metadata", "source_id", f"{A}-src"),
                                             ("graph", "graph_nodes", "properties", "node_id", f"{A}-e3")):
        world.run(role, f"UPDATE {table} SET {column} = json_set({column}, '$.pack_id', json(?)) WHERE {key} = ?",
                  (value, row_id))
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.source', ?) WHERE source_id = ?",
              (A, f"{A}-src"))
    whole = world.audit(json_values=True)
    assert SECRET not in json.dumps(whole)
    assert world.audit(A)["counts"]["doc_sources"] == 1, "문자열이 아닌 pack_id는 source로 메우지 않는다"
    assert set(whole["packs_with_findings"]) == {A}
    tables = whole["checks"]["rows_without_pack"]["tables"]
    assert tables["doc_sources"] == {"count": 1, "fallback_tagged": 0}
    assert tables["graph_nodes"]["count"] == 1
    assert _hits(world.audit(A)) == whole["packs_with_findings"][A]


def test_json_check_follows_the_source_tag(world):
    """``source``로 소유를 정한 원문의 깨진 값도 그 팩의 결함이다."""
    world.run("docs", "UPDATE doc_sources SET metadata = ? WHERE source_id = ?",
              (json.dumps({"source": A, "score": float("nan")}), f"{A}-src"))
    whole = world.audit(json_values=True)
    assert whole["packs_with_findings"][A]["json_not_standard"] == 1
    assert _hits(world.audit(A, json_values=True))["json_not_standard"] == 1


@pytest.mark.parametrize("column", ["created_by", "node_id"])
def test_dataset_node_that_is_not_a_title_anchor_needs_its_document(world, column):
    """예외는 만든 이와 id 규약이 모두 맞는 제목 백필 앵커뿐이다."""
    _title_anchor(world, A)
    if column == "created_by":
        world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.created_by', 'other') "
                           "WHERE node_id = ?", (anchor_node_id(A),))
    else:
        world.run("graph", "INSERT INTO graph_nodes(node_type, node_id, space_id, properties) SELECT node_type, "
                           "'other', space_id, properties FROM graph_nodes WHERE node_id = ?", (anchor_node_id(A),))
    assert _hits(world.audit()) == {"document_missing": 1} == _hits(world.audit(A))


def test_pack_result_holds_only_findings_of_that_pack(world):
    """두 팩에 걸친 id에서, 한 팩만의 어긋남과 상태는 다른 팩의 결과에 나오지 않는다."""
    _vector_owner(world)
    _status("partial")(world)
    _nan(world)
    assert _hits(world.audit(B, json_values=True)) == {"vector_owner_differs": 1}
    assert _hits(world.audit(A, json_values=True)) == {
        "vector_owner_differs": 1, "pack_partial": 1, "json_not_standard": 1}


def test_deleted_vectors_are_not_read(world):
    """지운 벡터는 그 팩의 행으로 세지 않는다."""
    before = world.audit(A)["counts"]["vectors"]
    world.run("vec", f"DELETE FROM {VEC} WHERE node_id = ?", (f"{A}-e3",))
    out = world.audit(A)
    assert (out["counts"]["vectors"], _hits(out)) == (before - 1, {})


def test_whole_store_result_equals_each_pack_result(world):
    """결함을 섞은 저장소에서 전체 진단의 팩별 건수와 팩 하나의 진단이 같다."""
    moves = iter([(f"{B}-e0", A), (f"{B}-e1", A)])
    for name in ("edge_endpoint_owner_differs", "document_space_differs", "source_owner_differs", "vector_orphan",
                 "json_not_standard", "pack_partial"):
        DEFECTS[name][0](world)
    for node_id, pack in moves:
        _set_owner(world, "graph", "graph_nodes", "properties", "node_id", pack, node_id)
    world.run("graph", "DELETE FROM graph_nodes WHERE node_id = ?", (f"{A}-e2",))
    world.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (f"{B}-e2",))
    whole = world.audit(json_values=True)
    assert len(_hits(whole)) >= 8, whole
    for pack in (A, B):
        assert _hits(world.audit(pack, json_values=True)) == whole["packs_with_findings"][pack], pack


# ---------------------------------------------------------------------------
# 빈칸과 옛 유형(#1129)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source_id", [f"{A}-src", RAW], ids=["with_node", "source_only"])
def test_a_source_without_a_vector_is_counted_with_or_without_its_node(world, source_id):
    _drop_vector(world, source_id)
    for scope in (None, A):
        out = world.audit(scope)
        assert (out["gate"], _hits(out)) == ("warn", {"vector_missing": 1})
        assert out["checks"]["vector_missing"]["samples"] == [source_id]
        assert (out["counts"]["nodes_without_vector"], out["nodes_without_vector"]) == (0, {})
    assert _hits(world.audit(B)) == {}


@pytest.mark.parametrize("text", ["", " \n\t"])
def test_a_blank_source_needs_no_vector(world, text):
    _drop_vector(world, RAW)
    world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (text, RAW))
    assert _hits(world.audit()) == {} == _hits(world.audit(A))


def test_a_forked_source_without_a_vector_is_counted_apart(world):
    """포크는 원본에 없는 벡터를 만들지 않는다. 원본은 경고이고 복사본은 수만 나온다."""
    _drop_vector(world, f"{B}-src")
    world.open()
    fork = world.call("pack_fork", pack_id=B, title="fork")["pack_id"]
    world.close()
    out = world.audit(fork)
    assert (_hits(out), out["counts"]["forked_sources_without_vector"]) == ({}, 1)
    assert out["counts"]["nodes_without_vector"] == 0
    original = world.audit(B)
    assert (_hits(original), original["counts"]["forked_sources_without_vector"]) == ({"vector_missing": 1}, 0)
    whole = world.audit()
    assert (_hits(whole), whole["counts"]["forked_sources_without_vector"]) == ({"vector_missing": 1}, 1)


def test_nodes_without_a_vector_are_counted_by_type(world):
    """일부러 비운 노드와 쓰기가 실패한 노드를 가릴 수 없어 경고하지 않는다. 팩의 앵커는 세지 않는다."""
    for node_id in (f"{A}-e1", f"{A}-e3", f"{B}-e0", anchor_node_id(A)):
        _drop_vector(world, node_id)
    for scope, count in ((None, 3), (A, 2), (B, 1)):
        out = world.audit(scope)
        assert (out["gate"], _hits(out)) == ("pass", {})
        assert (out["counts"]["nodes_without_vector"], out["nodes_without_vector"]) == (count, {"Entity": count})


def test_a_node_counts_only_for_its_own_pack(world):
    """다른 팩의 문서가 남은 노드도 유형과 빈칸은 그래프의 소유 팩에서만 센다."""
    _set_type(world, f"{A}-e3", "OntologyAxis")
    _document_owner(world)
    _drop_vector(world, f"{A}-e3")
    for scope, types in ((None, {"OntologyAxis": 1}), (A, {"OntologyAxis": 1}), (B, {})):
        out = world.audit(scope)
        assert out["nodes_without_vector"] == types == out["checks"]["node_type_unknown"]["types"]
        assert out["checks"]["document_owner_differs"]["count"] == 1


def test_the_nodes_of_a_version_are_written_without_a_vector(single):
    assert admin.install_apply(single.settings)["result"] == "installed"
    single.admin.record(batch(law_item(body="body", chunks=["조각 하나"]), pack=A))
    out = single.audit(A)
    assert (_hits(out), out["nodes_without_vector"]) == ({}, {})
    [(source_id,)] = single.run("sql", "SELECT source_id FROM content_sources WHERE role = 'body'")
    _drop_vector(single, source_id)
    assert _hits(single.audit(A)) == {"vector_missing": 1}


@pytest.mark.parametrize("pointed, count", [
    ("nowhere", 1), (f"{A}-e1", 0), (RAW, 0), ("", 0), (None, 0), (7, 0), (["x"], 0), ([], 0), ({}, 0),
    ("\ud800", 1)])
def test_a_source_names_a_node_of_the_graph(world, pointed, count):
    """원문이 같은 팩의 노드를 가리키거나 저장 키를 쓰면 경고가 없다.

    글이 아닌 값은 노드를 가리키지 않는다. UTF-8이 아닌 값도 진단을 멈추지 않는다.
    """
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.node_id', json(?)) WHERE source_id = ?",
              (json.dumps(pointed), RAW))
    for scope in (None, A):
        assert _hits(world.audit(scope)) == ({"source_node_missing": 1} if count else {})
    assert _hits(world.audit(B)) == {}


def test_a_source_without_its_own_node_points_to_another_pack(world):
    """가리킨 노드의 팩은 원문을 고칠 수 없다. 원문의 팩에서만 센다."""
    _foreign_source_node(world, RAW)
    for scope in (None, A):
        assert _hits(world.audit(scope)) == {"source_node_owner_differs": 1}
    assert _hits(world.audit(B)) == {}


def _set_type(world: World, node_id: str, node_type: str, space: str = "concept") -> None:
    """그래프와 문서의 유형과 공간을 함께 바꾼다. 둘 사이는 어긋나지 않는다."""
    world.run("graph", "UPDATE graph_nodes SET node_type = ?, space_id = ?, "
                       "properties = json_set(properties, '$.space', ?) WHERE node_id = ?",
              (node_type, space, space, node_id))
    world.run("docs", "UPDATE doc_nodes SET node_type = ?, space = ? WHERE node_id = ?", (node_type, space, node_id))


@pytest.mark.parametrize("node_type", ["OntologyAxis", "Component", "Disease"])
def test_a_type_that_the_grammar_does_not_know_is_reported(world, monkeypatch, node_type):
    """적재기가 바꿔 저장하는 옛 이름도 저장된 채로는 모르는 유형이다. 스키마 팩의 유형은 설치해야 안다."""
    _set_type(world, f"{A}-e3", node_type)
    out = world.audit(A)
    assert _hits(out) == {"node_type_unknown": 1}
    assert out["checks"]["node_type_unknown"]["types"] == {node_type: 1}
    monkeypatch.setattr(audit, "installed_types", lambda: {node_type: {"space": "concept"}})
    assert _hits(world.audit(A)) == {}
    monkeypatch.setattr(audit, "installed_types", lambda: {node_type: {"space": "claim"}})
    out = world.audit(A)
    assert _hits(out) == {"node_space_differs": 1}
    assert out["checks"]["node_space_differs"]["spaces"] == [
        {"node_type": node_type, "space": "concept", "expected": "claim", "count": 1}]


@pytest.mark.parametrize("column, given, count", [
    ("concept", "claim", 1), ("claim", "concept", 0), ("claim", None, 1), (None, None, 0), ("claim", 5, 1)])
def test_the_space_of_a_node_is_read_like_everywhere_else(world, column, given, count):
    """속성의 공간이 이름이면 열보다 먼저다. 공간이 없으면 유형의 공간으로 읽으므로 어긋나지 않는다."""
    world.run("graph", "UPDATE graph_nodes SET space_id = ?, properties = json_set(properties, '$.space', json(?)) "
                       "WHERE node_id = ?", (column, json.dumps(given), f"{A}-e3"))
    assert world.audit(A)["checks"]["node_space_differs"]["count"] == count


def test_the_names_of_unknown_types_are_limited_and_the_count_is_not(world):
    raw = json.dumps({"pack_id": A})
    conn = admin._connect_write(world.path("graph"))
    try:
        conn.executemany("INSERT INTO graph_nodes(node_type, node_id, space_id, properties) VALUES (?, ?, 'concept', ?)",
                         [(f"Old{i}", f"old-{i}-{n}", raw) for i in range(50) for n in range(1 + (i == 49))])
    finally:
        conn.close()
    out = world.audit(A)
    check = out["checks"]["node_type_unknown"]
    assert check["count"] == 51 and len(check["types"]) == 40
    assert next(iter(check["types"].items())) == ("Old49", 2)
    assert out["counts"]["nodes_without_vector"] == 51 and len(out["nodes_without_vector"]) == 40


# ---------------------------------------------------------------------------
# 읽기만 한다
# ---------------------------------------------------------------------------


def _tree(root: Path) -> dict[str, str]:
    """내용이 같은지 볼 파일 목록. SQLite 보조 파일과 잠금 파일만 뺀다."""
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in sorted(os.listdir(root))
            if (root / name).is_file() and not name.endswith(("-wal", "-shm", ".lock"))}


# 다른 프로세스가 write.lock과 쓰기 트랜잭션을 쥔다.
_HOLD_WRITER = (
    "import sqlite3, sys; from opencrab.locking import write_lock\n"
    "with write_lock(sys.argv[1], purpose='test'):\n"
    "    conn = sqlite3.connect(sys.argv[2], isolation_level=None); conn.execute('BEGIN IMMEDIATE')\n"
    "    print('held', flush=True); sys.stdin.readline()\n"
)


def test_audit_changes_nothing_and_takes_no_write_lock(world):
    before = _tree(world.root)
    holder = subprocess.Popen([sys.executable, "-c", _HOLD_WRITER, str(world.root), str(world.path("graph"))],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        for scope in (None, A):
            assert world.audit(scope)["gate"] == "pass"
    finally:
        holder.communicate("\n", timeout=30)
    assert _tree(world.root) == before


def _commit_after_nodes(world: World, monkeypatch) -> None:
    """노드를 다 본 뒤, 엣지를 보기 전에 다른 연결이 노드 문서를 지우고 확정한다."""
    real = audit._Audit.edges

    def edges(self) -> None:
        _document_missing(world)
        _edge_missing(world)
        real(self)

    monkeypatch.setattr(audit._Audit, "edges", edges)


def test_single_file_audit_reads_one_snapshot(single, monkeypatch):
    with monkeypatch.context() as patched:
        _commit_after_nodes(single, patched)
        assert single.audit()["gate"] == "pass"
    assert _hits(single.audit()) == {"document_missing": 1, "edge_endpoint_missing": 1}


def test_five_file_audit_refuses_a_store_that_changes(tmp_path, monkeypatch):
    """파일별 첫 읽기 사이에 확정된 쓰기는 없는 결함을 만든다. 판정하지 않고 거부한다."""
    world = _build("five", tmp_path, monkeypatch)
    real = admin.connect_read
    opened: list[Path] = []

    def connect_read(path: Path, *, immutable: bool):
        opened.append(path)
        if len(opened) == 6:  # 감시 연결 넷과 그래프 연결 뒤, 노드 문서 연결 앞
            assert path == world.path("docs")
            world.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) SELECT "
                              "space, 'late', node_type, properties, updated_at FROM doc_nodes WHERE node_id = ?",
                      (f"{A}-e0",))
        return real(path, immutable=immutable)

    with monkeypatch.context() as patched:
        patched.setattr(admin, "connect_read", connect_read)
        with pytest.raises(admin.AdminError) as err:
            world.audit()
    assert (err.value.error, err.value.rc) == ("store_changed", 2)
    assert _hits(world.audit()) == {"graph_missing": 1}


@pytest.mark.parametrize("role", ["graph", "docs", "sql", "vec"])
def test_five_file_audit_does_not_block_writers(tmp_path, monkeypatch, role):
    """진단하는 동안 다른 연결이 기다리지 않고 확정한다. WAL이 아닌 ``opencrab.db``도 같다."""
    world = _build("five", tmp_path, monkeypatch)
    written = []

    def write(self) -> None:
        conn = admin._connect_write(world.path(role))
        try:
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute("CREATE TABLE probe(x)")
            written.append(role)
        finally:
            conn.close()

    with monkeypatch.context() as patched:
        patched.setattr(audit._Audit, "edges", write)
        with pytest.raises(admin.AdminError, match="store_changed"):
            world.audit()
    assert written == [role]


def _grow(world: World, count: int) -> None:
    """B 팩의 행을 모든 표에서 늘린다."""
    props = "json_object('pack_id', 'beta', 'pad', 'x' || i)"
    seq = f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {count}) "
    node = f"SELECT 'Entity', 'grow' || i, 'concept', {props} FROM n"
    world.run("graph", f"INSERT INTO graph_nodes(node_type, node_id, space_id, properties) {seq}{node}")
    world.run("graph", "INSERT INTO graph_edges(from_type, from_id, relation, to_type, to_id, properties) "
                       f"{seq}SELECT 'Entity', 'grow' || i, 'related_to', 'Entity', 'grow1', {props} FROM n")
    world.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                      f"{seq}SELECT 'concept', 'grow' || i, 'Entity', {props}, '' FROM n")
    world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
                      f"{seq}SELECT 'gsrc' || i, 'x', {props}, '' FROM n")
    world.run("sql", "INSERT INTO ontology_nodes(space, node_type, node_id) "
                     f"{seq}SELECT 'concept', 'Entity', 'grow' || i FROM n")
    conn = admin._connect_write(world.path("vec"))
    try:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({VEC})")]
        names = [c for c in columns if c in ("node_id", "pack_id", "metadata", "document", "embedding")]
        row = conn.execute(f"SELECT {', '.join(names)} FROM {VEC} WHERE node_id = ?", (f"{B}-e0",)).fetchone()
        conn.execute("BEGIN")
        for i in range(1, count + 1):
            values = [f"grow{i}" if name == "node_id" else value for name, value in zip(names, row, strict=True)]
            conn.execute(f"INSERT INTO {VEC}({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", values)
        conn.execute("COMMIT")
    finally:
        conn.close()


def _pack_indexes(world: World) -> None:
    world.run("docs", "CREATE INDEX IF NOT EXISTS idx_doc_nodes_pack ON doc_nodes (json_extract(properties, '$.pack_id'))")
    world.run("docs", "CREATE INDEX IF NOT EXISTS idx_doc_sources_pack ON doc_sources (json_extract(metadata, '$.pack_id'))")
    world.run("graph", "CREATE INDEX IF NOT EXISTS idx_edges_pack ON graph_edges "
                       "(json_extract(properties, '$.pack_id'))")


def _steps(world: World, monkeypatch, pack: str) -> tuple[int, dict[str, Any]]:
    """진단 한 번이 실행한 SQLite 명령 수(16개 단위)."""
    ticks = [0]
    real = admin.connect_read

    def connect_read(path: Path, *, immutable: bool):
        conn = real(path, immutable=immutable)
        conn.set_progress_handler(lambda: ticks.__setitem__(0, ticks[0] + 1), 16)
        return conn

    with monkeypatch.context() as patched:
        patched.setattr(admin, "connect_read", connect_read)
        out = world.audit(pack)
    return ticks[0], out


def test_one_pack_does_not_read_the_rows_of_other_packs(world, monkeypatch):
    """팩 색인이 있으면 다른 팩이 커져도 읽는 양이 늘지 않는다. 벡터는 청크마다 파티션 값 하나다."""
    _pack_indexes(world)
    before, small = _steps(world, monkeypatch, A)
    assert small["full_scans"] == []
    _grow(world, 3000)
    after, out = _steps(world, monkeypatch, A)
    assert out["gate"] == "pass" and out["counts"] == small["counts"]
    assert after < before + 30, (before, after)
    grown, _out = _steps(world, monkeypatch, B)
    assert grown > before + 3000, "양성 대조군: 커진 팩의 진단은 그만큼 읽는다"


@pytest.mark.parametrize("metadata", [{"pack_id": B}, {"source": B}, {"source": "report.pdf"}])
def test_the_text_of_a_source_of_another_pack_is_not_read(world, monkeypatch, metadata):
    """두 팩이 같은 id를 쓰면 한 팩의 진단은 다른 팩의 원문에서 소유 팩만 읽는다."""
    text, seen = "beta-only-text", []
    world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, ?, ?, '')",
              (f"{A}-e3", text, json.dumps(metadata | {"node_id": "nowhere"})))
    real = admin.connect_read

    def connect_read(path: Path, *, immutable: bool):
        conn = real(path, immutable=immutable)
        conn.text_factory = lambda raw: seen.append(raw.decode()) or seen[-1]
        return conn

    whole = world.audit()["packs_with_findings"]
    monkeypatch.setattr(admin, "connect_read", connect_read)
    assert _hits(world.audit(A)) == whole[A] == {"source_owner_differs": 1}
    assert text not in seen
    world.audit()
    assert text in seen, "양성 대조군: 전체 진단은 읽는다"


def test_the_fallback_rows_of_other_packs_are_not_read(world, monkeypatch):
    """팩 태그가 없고 ``source``가 다른 팩인 원문이 늘어도 한 팩의 진단은 그대로다(#975)."""
    many = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000) "
            "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
            "SELECT 'fallback-' || i, 'x', json_object('source', 'beta'), '' FROM n")
    before, small = _steps(world, monkeypatch, A)
    world.run("docs", many)
    after, out = _steps(world, monkeypatch, A)
    assert out["counts"] == small["counts"]
    assert after < before + 30, (before, after)
    world.run("docs", "DROP INDEX idx_doc_sources_source")
    without, _out = _steps(world, monkeypatch, A)
    assert without > before + 1000, "양성 대조군: 색인이 없으면 다른 팩의 폴백 행도 읽는다"


@pytest.mark.parametrize("json_values", [False, True])
def test_tables_without_a_pack_index_are_scanned_once(world, monkeypatch, json_values):
    """실행한 문장마다 실행 계획을 보고 표를 통째로 훑은 횟수를 센다."""
    drop_document_indexes(world.path("docs"))
    statements: list[str] = []
    real = admin.connect_read

    def connect_read(path: Path, *, immutable: bool):
        conn = real(path, immutable=immutable)
        conn.set_trace_callback(statements.append)
        return conn

    with monkeypatch.context() as patched:
        patched.setattr(admin, "connect_read", connect_read)
        out = world.audit(A, json_values=json_values)
    scans = dict.fromkeys(("doc_nodes", "doc_sources"), 0)
    conn = real(world.path("docs"), immutable=False)
    for sql in statements:
        for table in scans:
            if f"FROM {table}" in sql and "min(space)" not in sql:
                scans[table] += sum(str(row[3]).startswith(f"SCAN {table}")
                                    for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
    conn.close()
    assert out["full_scans"][-2:] == ["doc_nodes", "doc_sources"]
    assert scans == {"doc_nodes": 1, "doc_sources": 1}


def test_memory_does_not_follow_the_number_of_ids(world):
    """원문만 있는 id와 벡터가 없는 노드를 크게 늘려도 진단이 쥐는 메모리는 묶음의 크기에 머문다."""
    import tracemalloc

    def peak(scope: str | None, hits: dict[str, int]) -> int:
        tracemalloc.start()
        try:
            assert _hits(world.audit(scope)) == hits
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    before = {scope: peak(scope, {}) for scope in (None, B)}
    world.run("docs", "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000) "
                      "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
                      "SELECT 'many-' || i, 'x', json_object('pack_id', 'beta', 'node_id', 'gone-' || i), '' FROM n")
    world.run("graph", "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000) "
                       "INSERT INTO graph_nodes(node_type, node_id, space_id, properties) "
                       "SELECT 'Entity', 'bare-' || i, 'concept', json_object('pack_id', 'beta') FROM n")
    hits = dict.fromkeys(("document_missing", "vector_missing", "source_node_missing"), 30_000)
    for scope, small in before.items():
        # 파이썬이 이름을 모아 두는 표가 재는 도중에 커지면 꼭대기가 한 번 4 MB 가까이 뛴다. 넘으면 한 번 더 잰다.
        # id 하나에 약 130바이트를 쥐면 두 번 모두 4 MB 가까이 는다.
        assert any(peak(scope, hits) < small + 2_000_000 for _ in range(2)), scope


def test_missing_pack_index_scans_once_and_says_so(world):
    """팩 색인이 없어도 판정은 같다. 훑은 표를 결과에 적는다."""
    for name in ("idx_doc_nodes_pack", "idx_doc_sources_pack", "idx_edges_pack"):
        for role in ("docs", "graph"):
            world.run(role, f"DROP INDEX IF EXISTS {name}")
    _document_owner(world)
    out = world.audit(A)
    assert out["full_scans"] == ["graph_edges", "doc_nodes", "doc_sources"]
    assert _hits(out) == {"document_owner_differs": 1}
    assert "full_scans" not in world.audit()


# ---------------------------------------------------------------------------
# 표면
# ---------------------------------------------------------------------------


def _cli(world: World, *args: str):
    from opencrab import cli, config

    world.monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    return CliRunner().invoke(cli.main, ["packs", "audit", *args])


def test_cli_exit_codes_and_output(world):
    ok = _cli(world, "--all")
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.stdout)["gate"] == "pass"
    _edge_owner(world)
    assert _cli(world, A).exit_code == 0
    _document_missing(world)
    bad = _cli(world, A)
    assert bad.exit_code == 1 and json.loads(bad.stdout)["gate"] == "fail"
    unknown = _cli(world, "no-such-pack")
    assert unknown.exit_code == 2 and json.loads(unknown.stdout)["error"] == "pack_not_found"
    assert _cli(world).exit_code == 2 and _cli(world, A, "--all").exit_code == 2
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.pack_id', '') WHERE node_id = ?", (f"{B}-e3",))
    empty = _cli(world, "")
    assert empty.exit_code == 2 and json.loads(empty.stdout)["error"] == "pack_not_found"


@pytest.mark.parametrize("content", ["text", "truncated"])
def test_unreadable_file_is_not_a_failed_verdict(single, tmp_path, content):
    """읽지 못한 파일은 실패 판정(1)이 아니라 진단하지 못함(2)이다."""
    broken = tmp_path / "set" / "single.db"
    broken.parent.mkdir()
    whole = single.path("graph").read_bytes()
    broken.write_bytes(b"not a database " * 500 if content == "text" else whole[:len(whole) // 3])
    result = _cli(single, "--all", "--file", str(broken))
    assert result.exit_code == 2, result.output
    out = json.loads(result.stdout)
    assert out["error"] == "store_unreadable" and str(tmp_path) not in out["detail"]


def test_store_with_old_columns_is_not_a_failed_verdict(tmp_path, monkeypatch):
    world = World("five", tmp_path, monkeypatch)
    world.run("sql", "ALTER TABLE packs RENAME COLUMN status TO old_status")
    result = _cli(world, "--all")
    assert result.exit_code == 2 and json.loads(result.stdout)["error"] == "store_unreadable"


def test_vector_table_name_ignores_case(world):
    """벡터 저장소는 대소문자만 다른 컬렉션 이름으로도 같은 표를 연다."""
    _vector_owner(world)
    settings = world.settings.model_copy(update={"vector_collection": VEC.upper()})
    assert _hits(audit.audit_packs(settings, None)) == {"vector_owner_differs": 1}


def test_output_holds_no_body_and_no_property_value(world):
    for inject in (_edge_missing, _document_type, _vector_orphan, _nan, _source_node):
        inject(world)
    _set_type(world, f"{A}-e0", "OntologyAxis")
    _set_type(world, f"{A}-e1", "Entity", SECRET)
    spaces = world.audit(A)["checks"]["node_space_differs"]["spaces"]
    assert spaces == [{"node_type": "Entity", "space": None, "expected": "concept", "count": 1}]
    for args in (("--all", "--json-values"), (A, "--json-values")):
        result = _cli(world, *args)
        assert result.exit_code == 1
        assert SECRET not in result.output


def test_samples_are_limited_and_counts_are_not(world):
    world.run("docs", "DELETE FROM doc_nodes WHERE node_id LIKE 'alpha-e%'")
    check = world.audit(A, limit=2)["checks"]["document_missing"]
    assert check["count"] == 4 and len(check["samples"]) == 2
    assert world.audit(A, limit=0)["checks"]["document_missing"]["samples"] == []


def test_backup_file_is_audited_without_the_live_store(single, tmp_path):
    """``--file``은 불변 읽기다. 남은 WAL이 있으면 거부한다."""
    _document_missing(single)
    copy = tmp_path / "set" / "single.db"
    copy.parent.mkdir()
    shutil.copy2(single.path("graph"), copy)
    out = single.audit(file=str(copy))
    assert (out["source"], _hits(out)) == ("file", {"document_missing": 1})
    assert os.listdir(copy.parent) == ["single.db"]
    renamed = single.settings.model_copy(update={"vector_collection": "vectors_other"})
    out = audit.audit_packs(renamed, None, file=str(copy))
    assert "vectors" in out["counts"], "백업의 벡터 표 이름은 지금 설정과 다를 수 있다"
    assert {"name": "vectors", "reason": "vector_table_not_found"} in audit.audit_packs(renamed, None)["not_checked"]
    Path(f"{copy}-wal").write_bytes(b"x")
    with pytest.raises(admin.AdminError, match="file_has_wal"):
        single.audit(file=str(copy))


def test_unsupported_and_missing_stores_are_refused(tmp_path, monkeypatch):
    world = World("five", tmp_path, monkeypatch)
    other = world.settings.model_copy(update={"storage_mode": "pg"})
    with pytest.raises(admin.AdminError, match="unsupported_backend"):
        audit.audit_packs(other, None)
    world.path("docs").unlink()
    names = os.listdir(world.root)
    with pytest.raises(admin.AdminError, match="store_not_found"):
        world.audit()
    assert os.listdir(world.root) == names


def test_other_vector_backend_skips_only_the_vector_checks(tmp_path, monkeypatch):
    world = _build("five", tmp_path, monkeypatch)
    settings = world.settings.model_copy(update={"vector_backend": "pgvector"})
    world.path("vec").unlink()
    out = audit.audit_packs(settings, A)
    assert out["gate"] == "pass" and "vectors" not in out["counts"]
    assert {"name": "vectors", "reason": "backend_not_supported"} in out["not_checked"]
    assert not set(audit._VECTOR_CHECKS) & set(out["checks"])
    # 벡터를 읽지 못하면 빈칸의 수를 0으로 적지 않는다.
    assert "nodes_without_vector" not in out and not {
        "nodes_without_vector", "forked_sources_without_vector"} & set(out["counts"])
    _source_node(world)
    _set_type(world, f"{A}-e3", "OntologyAxis")
    assert _hits(audit.audit_packs(settings, A)) == {"source_node_missing": 1, "node_type_unknown": 1}


@pytest.mark.parametrize("pack", ["[old]", "{old}"])
def test_migrated_pack_names_keep_their_owner(world, pack):
    """이관한 팩 이름이 괄호로 시작해도 문서와 벡터의 소유가 맞는다."""
    world.run("sql", "UPDATE packs SET pack_id = ? WHERE pack_id = ?", (pack, B))
    for role, table in (("graph", "graph_nodes"), ("docs", "doc_nodes")):
        world.run(role, f"UPDATE {table} SET properties = json_set(properties, '$.pack_id', ?) WHERE node_id = ?",
                  (pack, NODE))
    world.set_vector_owner(NODE, pack)
    world.set_vector_metadata_owner(NODE, pack)
    assert _hits(world.audit(pack)) == {}
    assert world.audit()["checks"]["rows_without_pack"]["count"] == 0
    if world.layout == "single":
        from opencrab.pack import delete_plan, provenance_backfill

        plan = delete_plan.plan(world.settings, world.principal, pack)
        assert not plan.survey.blocked and plan.survey.deletes["nodes"] == 1
        world.run("graph", "UPDATE graph_nodes SET properties = json_remove(properties, '$.pack_id') WHERE node_id = ?",
                  (NODE,))
        with contextlib.closing(admin.connect_read(world.path("graph"), immutable=False)) as conn:
            backfill = provenance_backfill.plan_single(conn, pack, VEC)
        assert pack in backfill.gained and not backfill.summary["owner_conflicts"]


def test_container_is_not_a_pack_with_the_same_spelling(world):
    """배열의 JSON 표기가 옛 팩 이름과 같아도 그 팩의 행이 아니다."""
    world.run("sql", "UPDATE packs SET pack_id = '[]' WHERE pack_id = ?", (B,))
    world.run("graph", "UPDATE graph_nodes SET properties = ? WHERE node_id = ?", ('{"pack_id":[]}', NODE))
    assert world.audit("[]")["counts"]["graph_nodes"] == 0


def test_json_values_checks_repeated_keys_and_vector_metadata(world):
    """중첩한 키의 중복과 벡터 메타데이터의 비표준 값은 요청할 때만 센다."""
    world.run("docs", "UPDATE doc_nodes SET properties = ? WHERE node_id = ?",
              ('{"pack_id":"alpha","pack_id":"beta"}', NODE))
    if world.layout == "single":
        from opencrab.pack import delete_plan

        assert delete_plan.plan(world.settings, world.principal, A).survey.blocked
    world.run("docs", "UPDATE doc_sources SET metadata = ? WHERE source_id = ?",
              ('{"pack_id":"alpha","nested":[{"x":1,"x":2}]}', RAW))
    for suffix, raw in (("e0", '{"pack_id":"alpha","x":NaN}'), ("e1", '{"pack_id":"alpha","x":0,"x":1}'),
                        ("e2", '{"pack_id":"alpha","items":[{"x":1},{"x":2}]}'), ("e3", "broken")):
        world.run("vec", f"UPDATE {VEC} SET metadata = ? WHERE node_id = ?", (raw, f"{A}-{suffix}"))
    for scope in (None, A, B):
        assert "json_not_standard" not in world.audit(scope)["checks"]
        check = world.audit(scope, json_values=True)["checks"]["json_not_standard"]
        assert check["count"] == (0 if scope == B else 5)
        assert set(check["samples"]) == (set() if scope == B else {NODE, RAW, f"{A}-e0", f"{A}-e1"})


def test_other_vector_tables_warn_only_when_nonempty(world):
    """설정 밖의 벡터 표는 이름과 행 수만 알린다."""
    for name in ("previous", "unused"):
        world.run("vec", f"CREATE VIRTUAL TABLE {name} USING vec0(node_id TEXT PRIMARY KEY, "
                         "pack_id TEXT PARTITION KEY, embedding float[4])")
    world.run("vec", f"INSERT INTO previous(node_id, pack_id, embedding) SELECT node_id, pack_id, embedding "
                     f"FROM {VEC} WHERE node_id = ?", (NODE,))
    for scope in (None, A):
        out = world.audit(scope)
        assert out["gate"] == "warn"
        assert out["checks"]["vector_table_not_configured"]["tables"] == {"previous": 1}
    if world.layout == "single":
        from opencrab.pack import delete_plan

        assert delete_plan.plan(world.settings, world.principal, A).survey.blocked


def test_empty_vector_partition_has_no_owner(world):
    """벡터의 소유는 파티션으로 센다."""
    world.set_vector_owner(NODE, "")
    out = world.audit()["checks"]["rows_without_pack"]
    assert out["count"] == out["tables"]["vectors"]["count"] == 1
