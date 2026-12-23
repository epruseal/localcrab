"""노드와 엣지의 등록부(``ontology_nodes``, ``ontology_edges``)에는 아무도 쓰지 않는다 (#635).

- 적재, 도구, 원문, fork와 판본의 쓰기가 등록부에 행을 더하지 않는다. 나머지 저장소의 결과는 그대로다.
- 앞 판이 쓴 행은 남는다. 형이 그래프와 달라도 진단과 수리는 보지 않고, 팩 삭제는 멈추지 않고 함께 지운다.
- 도구가 남기는 ``node_upsert``와 ``edge_upsert``의 감사 행에 팩의 id가 있다.

합성 자료만 쓴다. 적재와 도구의 쓰기는 다섯 파일, 단일 SQLite, PostgreSQL에서 돈다.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import (
    REGISTRY_NOT_WRITTEN,
    load_write_failures,
    store_write_failures,
)
from opencrab.pack import repair
from opencrab.pack.source_writer import write_source
from opencrab.stores._data_folder import MissingStoreFileError, refuse_missing_store_files
from opencrab.versions import admin
from tests._version_env import batch, law_item
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_load_receipts import _open, load  # noqa: F401 -- fixture
from tests.test_pack_audit import A, B, World, _build, _hits
from tests.test_pack_delete_command import _apply, _plan
from tests.test_single_incremental_load import PACK, _edge, _node

_REGISTRY = ("ontology_nodes", "ontology_edges")


def _counts(env) -> dict[str, int]:
    """등록부 표의 행 수. 세 배치가 같은 함수로 센다."""
    counted = env.sql.table_counts()
    return {table: counted[table] for table in _REGISTRY}


NONE = dict.fromkeys(_REGISTRY, 0)


# ───────────────────── 쓰기 ─────────────────────


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_a_load_stores_the_pack_and_no_registry_row(load, mode):  # noqa: F811
    env, before = load.env, _counts(load.env)
    assert load.nodes([_node("a1"), _node("a2")], mode) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)
    live = load.live()
    assert {"a1", "a2"} <= set(live["nodes"]) and ("a1", "cites", "a2") in live["edges"]
    assert _counts(env) == before


def test_a_tool_write_says_so_and_names_the_pack_in_the_audit_row(load):  # noqa: F811
    env, before = load.env, _counts(load.env)
    with principal_scope(env.principal):
        nodes = [env.builder.add_node("resource", "Document", name, {"title": name}, pack_id=PACK)
                 for name in ("t1", "t2")]
        edge = env.builder.add_edge("resource", "t1", "cites", "resource", "t2", pack_id=PACK)
        gone = env.builder.add_edge("resource", "t1", "cites", "resource", "nowhere", pack_id=PACK)
    for made, kind in ((nodes[0], "node"), (nodes[1], "node"), (edge, "edge")):
        assert made["stores"]["sql"] == REGISTRY_NOT_WRITTEN and made["stores"]["graph"] == "ok"
        assert load_write_failures(made, kind) == [] == store_write_failures(made["stores"])
    assert gone["stores"]["sql"] == REGISTRY_NOT_WRITTEN
    rows = env.docs.get_audit_log(limit=100)
    named = {row["event_type"]: row["details"]["pack_id"] for row in rows if row["event_type"].endswith("_upsert")}
    assert named == {"node_upsert": PACK, "edge_upsert": PACK}
    assert _counts(env) == before


def test_an_id_longer_than_the_registry_column_is_a_success(load):  # noqa: F811
    """PostgreSQL의 등록부 열은 256자다. 전에는 그래프가 받은 노드를 실패로 답했다."""
    env, name = load.env, "n" * 257
    with principal_scope(env.principal):
        nodes = [env.builder.add_node("resource", "Document", key, {"title": "long"}, pack_id=PACK)
                 for key in (name, "short")]
        edge = env.builder.add_edge("resource", name, "cites", "resource", "short", pack_id=PACK)
    assert [load_write_failures(made, "node") for made in nodes] == [[], []]
    assert load_write_failures(edge, "edge") == []
    assert env.graph.get_edge("Document", name, "cites", "Document", "short") is not None


def test_a_source_write_says_so(load):  # noqa: F811
    from opencrab.ontology.query import HybridQuery

    env, before = load.env, _counts(load.env)
    hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
    try:
        with principal_scope(env.principal):
            receipt = write_source(env.sql, hybrid, env.docs, env.vec, graph=env.graph, text="본문", source_id="s1",
                                   pack_id=PACK)
    finally:
        assert hybrid.stop_bm25_worker(timeout=10)
    stores = receipt["stores"]
    assert stores["sql"] == REGISTRY_NOT_WRITTEN
    assert [str(stores[key]).split(" ")[0] for key in ("graph", "docs", "documents", "vector")] == ["ok"] * 4
    assert _counts(env) == before


@pytest.fixture(params=["single", "five"])
def world(request, tmp_path, monkeypatch):
    w = _build(request.param, tmp_path, monkeypatch)
    yield w
    w.close()


@pytest.fixture
def single(tmp_path, monkeypatch):
    w = _build("single", tmp_path, monkeypatch)
    w.backups = tmp_path / "backups"
    w.backups.mkdir()
    yield w
    w.close()


def _rows(world: World) -> dict[str, int]:
    return {table: world.run("sql", f"SELECT count(*) FROM {table}")[0][0] for table in _REGISTRY}


def test_a_fork_and_a_version_write_add_no_row(single):
    """판본의 논리 대상, 개정본과 그 엣지, fork가 다시 쓴 노드와 엣지다."""
    assert admin.install_apply(single.settings)["result"] == "installed"
    single.admin.record(batch(
        law_item("law:one", body="첫 조문", chunks=["조각"]),
        law_item("law:two", body="둘째 조문", edges=[{"relation": "cites", "to_id": "law:one"}]), pack=A))
    single.open()
    fork = single.call("pack_fork", pack_id=A, title="fork")
    single.close()
    assert fork["copied"]["nodes"] and single.run("graph", "SELECT count(*) FROM graph_edges WHERE relation = 'cites'")[0][0] == 2
    assert _rows(single) == NONE
    assert _hits(single.audit()) == {}


# ───────────────────── 앞 판이 쓴 행 ─────────────────────


def test_old_rows_are_not_evidence_for_the_audit(world):
    """행이 없거나 형이 다르거나 그래프에 없는 id여도 어긋남이 아니다."""
    world.fill_old_registry()
    world.run("sql", "UPDATE ontology_nodes SET node_type = 'Topic' WHERE node_id = ?", (f"{A}-e3",))
    world.run("sql", "DELETE FROM ontology_nodes WHERE node_id = ?", (f"{A}-e2",))
    world.run("sql", "INSERT INTO ontology_nodes(space, node_type, node_id) VALUES ('concept', 'Entity', 'gone')")
    out = world.audit()
    assert _hits(out) == {} == _hits(world.audit(A))
    assert not [name for name in out["checks"] if name.startswith("registry")]
    assert {"name": "registry", "reason": "no_longer_written"} in out["not_checked"]


def test_the_repair_does_not_look_at_old_rows(single):
    single.fill_old_registry()
    single.run("sql", "UPDATE ontology_nodes SET node_type = 'Topic' WHERE node_id = ?", (f"{A}-e3",))
    before = single.run("sql", "SELECT * FROM ontology_nodes ORDER BY id")
    planned = repair.plan(single.settings, single.principal, None)
    assert planned.public()["repairs"] == [] == planned.public()["skipped"]
    assert single.run("sql", "SELECT * FROM ontology_nodes ORDER BY id") == before


def test_a_pack_with_old_rows_of_another_type_is_deleted(single):
    """전에는 형이 다른 행 하나가 삭제를 멈췄다."""
    single.fill_old_registry()
    single.run("sql", "UPDATE ontology_nodes SET node_type = 'Topic' WHERE node_id = ?", (f"{A}-e3",))
    whole = _rows(single)
    plan = _plan(single)
    deletes = plan.public()["deletes"]
    assert deletes["registry_nodes"] == deletes["nodes"] == 7 and deletes["registry_edges"] == deletes["edges"] == 2
    assert _apply(single, plan)["ok"]
    assert _rows(single) == {"ontology_nodes": whole["ontology_nodes"] - 7, "ontology_edges": whole["ontology_edges"] - 2}
    left = {row[0] for row in single.run("sql", "SELECT node_id FROM ontology_nodes")}
    assert left and all(node.startswith((B, "dataset:")) for node in left), left


def test_a_lost_graph_file_is_still_found_without_registry_rows(tmp_path, monkeypatch):
    """전에는 등록부의 행이 '내용이 있던 폴더'의 근거였다. 팩의 주입 시각이 그 일을 한다."""
    world = World("five", tmp_path, monkeypatch).open()
    world.call("ontology_add_node", space="concept", node_type="Entity", node_id="only",
               properties={"name": "only", "entity_type": "other"})
    world.close()
    with closing(sqlite3.connect(world.path("sql"))) as conn:
        assert conn.execute("SELECT is_default FROM packs").fetchall() == [(1,)]
        assert conn.execute("SELECT count(*) FROM ontology_nodes").fetchone() == (0,)
    refuse_missing_store_files(world.settings)
    world.path("graph").unlink()
    with pytest.raises(MissingStoreFileError, match="graph.db missing"):
        refuse_missing_store_files(world.settings)
