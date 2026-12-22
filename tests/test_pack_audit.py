"""팩 정합성 진단(#237 1단계) 시험.

저장소는 factory가 만들고 내용은 MCP 도구(``pack_create``, ``pack_ingest``, ``pack_fork``)와 판본 쓰기로 넣는다.
결함은 저장소를 닫은 뒤 SQL로 넣는다. 합성 자료만 쓴다.
"""

from __future__ import annotations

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
        else:
            from opencrab.config import Settings

            self.root = tmp_path / "five"
            self.root.mkdir()
            _point_at(monkeypatch, self.root)
            self.settings = Settings(STORAGE_MODE="local", LOCAL_DATA_DIR=str(self.root),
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
        self.ctx = {"neo4j": graph, "mongo": docs, "chroma": vec, "sql": sql, "billing": billing,
                    "builder": OntologyBuilder(graph, docs, sql, vec=vec),
                    "hybrid": HybridQuery(vec, graph, doc_store=docs)}
        return self

    def close(self) -> None:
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

    def set_vector_owner(self, node_id: str, pack: str) -> None:
        """벡터 행을 다른 파티션으로 옮긴다."""
        columns = "node_id, pack_id, metadata, document, embedding"
        columns = ", ".join(c for c in columns.split(", ") if c in self._vector_columns())
        [row] = self.run("vec", f"SELECT {columns} FROM {VEC} WHERE node_id = ?", (node_id,))
        values = [pack if name == "pack_id" else value for name, value in zip(columns.split(", "), row, strict=True)]
        self.run("vec", f"DELETE FROM {VEC} WHERE node_id = ?", (node_id,))
        self.run("vec", f"INSERT INTO {VEC}({columns}) VALUES ({', '.join('?' * len(values))})", tuple(values))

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
        receipt = write_source(ctx["sql"], ctx["hybrid"], ctx["mongo"], ctx["chroma"], graph=ctx["neo4j"],
                               text=f"{source_id[:20]} {SECRET}", source_id=source_id, pack_id=pack)
    assert all(str(receipt["stores"][leg]).startswith("ok") for leg in ("documents", "chromadb")), receipt


def _title_anchor(world: World, pack: str) -> None:
    """제목 백필 앵커처럼 그래프에만 있는 Dataset 노드로 바꾼다."""
    node_id = anchor_node_id(pack)
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.created_by', 'title-backfill') "
                       "WHERE node_id = ?", (node_id,))
    world.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (node_id,))
    world.run("sql", "DELETE FROM ontology_nodes WHERE node_id = ?", (node_id,))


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


def test_incremental_registry_leftovers_are_not_findings(world):
    """증분 적재가 남기는 옛 공간의 등록부 행과 지운 노드의 등록부 행은 결함이 아니다."""
    world.run("sql", "INSERT INTO ontology_nodes(space, node_type, node_id) VALUES ('resource', 'Document', ?)",
              (f"{A}-e0",))
    world.run("sql", "INSERT INTO ontology_nodes(space, node_type, node_id) VALUES ('concept', 'Entity', 'gone')")
    assert _hits(world.audit()) == {} == _hits(world.audit(A))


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


def _registry_missing(w):
    w.run("sql", "DELETE FROM ontology_nodes WHERE node_id = ?", (f"{A}-e3",))


def _registry_type(w):
    w.run("sql", "UPDATE ontology_nodes SET node_type = 'Topic' WHERE node_id = ?", (f"{A}-e3",))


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
    "graph_missing": (_graph_missing, "fail", f"{A}-e3", {A}),
    "document_missing": (_document_missing, "fail", f"{A}-e3", {A}),
    "document_type_differs": (_document_type, "fail", f"{A}-e3", {A}),
    "document_space_differs": (_document_space, "fail", f"{A}-e3", {A}),
    "document_owner_differs": (_document_owner, "fail", f"{A}-e3", {A, B}),
    "source_owner_differs": (_source_owner, "fail", f"{A}-src", {A, B}),
    "vector_owner_differs": (_vector_owner, "fail", f"{A}-e3", {A, B}),
    "vector_orphan": (_vector_orphan, "fail", RAW, {A}),
    "registry_missing": (_registry_missing, "warn", f"{A}-e3", {A}),
    "registry_type_differs": (_registry_type, "warn", f"{A}-e3", {A}),
    "pack_unregistered": (_unregistered, "fail", A, {A}),
    "pack_partial": (_status("partial"), "fail", A, {A}),
    "pack_creating": (_status("creating"), "warn", A, {A}),
    "json_not_standard": (_nan, "fail", f"{A}-e3", {A}),
}


def test_every_check_has_a_positive_control():
    assert set(DEFECTS) | {"rows_without_pack"} == set(audit.CHECKS)


@pytest.mark.parametrize("check", DEFECTS)
def test_each_defect_raises_only_its_check(world, check):
    """결함 하나는 그 검사만 한 건으로 올린다. 걸친 팩에만 나온다."""
    inject, gate, sample, packs = DEFECTS[check]
    inject(world)
    for scope in (None, A, B):
        out = world.audit(scope, json_values=True)
        if scope is not None and scope not in packs:
            assert (out["gate"], _hits(out)) == ("pass", {}), (scope, out)
            continue
        assert (out["gate"], _hits(out)) == (gate, {check: 1}), (scope, out)
        assert out["checks"][check]["samples"] == [sample]
        if scope is None:
            assert out["packs_with_findings"] == {pack: {check: 1} for pack in packs}


def test_leftover_document_of_another_pack_is_an_owner_finding(world):
    """다른 공간에 남은 문서가 다른 팩의 것이면 공간과 소유를 모두 알린다."""
    _document_space(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                      "WHERE node_id = ? AND space = 'resource'", (B, f"{A}-e3"))
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"document_owner_differs": 1, "document_space_differs": 1}


def test_vector_owner_is_checked_against_a_source_without_graph_node(world):
    _vector_owner_of_source(world)
    for scope in (None, A, B):
        assert _hits(world.audit(scope)) == {"vector_owner_differs": 1}


@pytest.mark.parametrize("tag, hits", [(A, {}), ("report.pdf", {"vector_owner_differs": 1})])
def test_source_tag_owns_a_source_only_when_it_names_a_pack(world, tag, hits):
    """``pack_id``가 없는 원문은 ``source``가 등록된 팩일 때만 그 팩의 것이다."""
    world.run("docs", "UPDATE doc_sources SET metadata = json_object('source', ?) WHERE source_id = ?",
              (tag, RAW))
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
    assert _hits(world.audit()) == {"document_missing": 1, "registry_missing": 1} == _hits(world.audit(A))


def test_pack_result_holds_only_findings_of_that_pack(world):
    """두 팩에 걸친 id에서, 한 팩만의 어긋남과 상태는 다른 팩의 결과에 나오지 않는다."""
    _vector_owner(world)
    _registry_missing(world)
    _status("partial")(world)
    _nan(world)
    assert _hits(world.audit(B, json_values=True)) == {"vector_owner_differs": 1}
    assert _hits(world.audit(A, json_values=True)) == {
        "vector_owner_differs": 1, "registry_missing": 1, "pack_partial": 1, "json_not_standard": 1}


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
    world.run("docs", "CREATE INDEX idx_doc_nodes_pack ON doc_nodes (json_extract(properties, '$.pack_id'))")
    world.run("docs", "CREATE INDEX idx_doc_sources_pack ON doc_sources (json_extract(metadata, '$.pack_id'))")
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
    _registry_missing(world)
    assert _cli(world, A).exit_code == 0
    _document_missing(world)
    bad = _cli(world, A)
    assert bad.exit_code == 1 and json.loads(bad.stdout)["gate"] == "fail"
    unknown = _cli(world, "no-such-pack")
    assert unknown.exit_code == 2 and json.loads(unknown.stdout)["error"] == "pack_not_found"
    assert _cli(world).exit_code == 2 and _cli(world, A, "--all").exit_code == 2


def test_output_holds_no_body_and_no_property_value(world):
    for inject in (_edge_missing, _document_type, _vector_orphan, _nan):
        inject(world)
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
    other = world.settings.model_copy(update={"storage_mode": "docker"})
    with pytest.raises(admin.AdminError, match="unsupported_backend"):
        audit.audit_packs(other, None)
    world.path("docs").unlink()
    names = os.listdir(world.root)
    with pytest.raises(admin.AdminError, match="store_not_found"):
        world.audit()
    assert os.listdir(world.root) == names


def test_other_vector_backend_skips_only_the_vector_checks(tmp_path, monkeypatch):
    world = _build("five", tmp_path, monkeypatch)
    settings = world.settings.model_copy(update={"vector_backend": "chroma"})
    world.path("vec").unlink()
    out = audit.audit_packs(settings, A)
    assert out["gate"] == "pass" and "vectors" not in out["counts"]
    assert {"name": "vectors", "reason": "backend_not_supported"} in out["not_checked"]
    assert not {"vector_orphan", "vector_owner_differs"} & set(out["checks"])
