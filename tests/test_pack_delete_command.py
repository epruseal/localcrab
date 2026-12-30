"""팩 삭제 명령(#178)과 등록부 밖 잔여의 회수(#179) 시험. 자료는 ``tests/test_pack_audit.py``의 것을 쓴다."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from opencrab.auth import Principal, principal_scope
from opencrab.pack import delete_plan, load, ownership
from opencrab.pack.delete_journal import journal_path
from opencrab.versions import admin
from tests._version_env import batch, law_item
from tests.test_factory_single_file import (
    _DIM,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import RAW, SECRET, VEC, A, B, World, _build, _hits, _tree, _write_source
from tests.test_single_source_tables import _forget_in_manifest

NODE = f"{A}-e3"
OTHER = "someone-else"
_TABLES = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", "doc_source_integrity", "ontology_nodes",
           "ontology_edges", "packs", "pack_delete_operations")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = _build("single", tmp_path, monkeypatch)
    w.fill_old_registry()  # 삭제는 #635 앞의 판이 쓴 행도 함께 지운다.
    w.backups = tmp_path / "backups"
    w.backups.mkdir()
    yield w
    w.close()


def _dump(world: World) -> dict[str, list[tuple]]:
    """모든 표의 행. 삭제 예약과 등록부도 본다."""
    out = {table: sorted(world.run("graph", f"SELECT * FROM {table}"), key=repr) for table in _TABLES}
    return out | {VEC: sorted(world.run("graph", f"SELECT node_id, pack_id, document, metadata, embedding FROM {VEC}"),
                              key=repr)}


def _of(dump: dict[str, list[tuple]], pack: str) -> dict[str, list[tuple]]:
    """이름이 ``pack``으로 시작하는 id나 그 팩의 이름이 든 행."""
    return {table: [row for row in rows if any(isinstance(cell, str) and (cell == pack or cell.startswith(f"{pack}-"))
                                               for cell in row)]
            for table, rows in dump.items() if table != "pack_delete_operations"}


def _plan(world: World, pack: str = A, **kwargs: Any) -> delete_plan.Plan:
    return delete_plan.plan(world.settings, world.principal, pack, **kwargs)


def _stores(world: World) -> SimpleNamespace:
    """열린 저장소 넷을 명령이 주는 모양으로 낸다."""
    graph, docs, vec, sql = world.stores
    return SimpleNamespace(graph=graph, doc=docs, vector=vec, sql=sql)


def _apply(world: World, plan: delete_plan.Plan, sha: str | None = None) -> dict[str, Any]:
    world.open()
    try:
        return delete_plan.apply(world.settings, _stores(world), plan, plan_sha256=sha or plan.sha256,
                                 backup_to=str(world.backups))
    finally:
        world.close()


def _node_count(world: World, pack: str) -> int:
    return world.run("graph", "SELECT count(*) FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ?", (pack,))[0][0]


def _reasons(plan: delete_plan.Plan) -> dict[str, int]:
    return {entry["reason"]: entry.get("count", 0) for entry in plan.survey.blocked}


def _reads(world: World, pack: str) -> dict[str, Any]:
    """열린 저장소에서 읽기 도구가 내는 그 팩의 것."""
    import opencrab.mcp.tools as tools

    world.monkeypatch.setattr(tools, "_get_context", lambda: world.ctx)
    with principal_scope(world.principal):
        listed = [row["pack_id"] for row in tools.content_pack_list()["packs"]]
        found = json.dumps(tools.ontology_query(question=f"{pack} e1"), default=str)
        node = tools.ontology_get_node(node_id=f"{pack}-e1")
        nodes = json.dumps(tools.ontology_list_nodes(limit=200), default=str)
    return {"listed": pack in listed, "query": f'"{pack}-' in found, "node": node["found"],
            "nodes": f'"{pack}-' in nodes,
            "source": world.ctx["docs"].get_source(f"{pack}-src") is not None}


ALL, NONE = (dict.fromkeys(("listed", "query", "node", "nodes", "source"), value) for value in (True, False))


def _residue(world: World, *, graph: bool = False) -> None:
    """등록 행이 없는 옛 잔여(#179). 앵커의 그래프 쓰기가 실패하면 문서와 벡터만 남았다."""
    if not graph:
        world.run("graph", "DELETE FROM graph_edges WHERE from_id LIKE ?", (f"{A}-%",))
        world.run("graph", "DELETE FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ?", (A,))
    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (A,))


def _add_user(world: World) -> Principal:
    world.run("sql", "INSERT INTO users(user_id, display_name, is_local, disabled) VALUES (?, 'other', 0, 0)", (OTHER,))
    return Principal(user_id=OTHER, is_local=False, disabled=False)


# ---------------------------------------------------------------------------
# 등록된 팩
# ---------------------------------------------------------------------------


def test_plan_reads_only_and_apply_deletes_that_pack(world):
    """계획은 파일을 바꾸지 않는다. 적용하면 그 팩만 모든 읽기에서 사라지고 나머지는 그대로다."""
    before = _dump(world)
    world.open()
    assert _reads(world, A) == ALL == _reads(world, B)
    world.close()
    files = _tree(world.root)
    plan = _plan(world)
    public = plan.public()
    assert _tree(world.root) == files
    assert public["blocked"] == [] and public["registered"] is True and public["forks"] == 0
    assert public["pack"] == {"status": "ready", "visibility": "private", "is_default": False, "is_fork": False}
    counts = public["deletes"]
    # 앵커, 노드 넷과 본문 노드 둘. 노드 id로 쓸 수 없게 긴 원문은 원문과 벡터만 있다.
    assert (counts["nodes"], counts["node_documents"], counts["edges"], counts["sources"]) == (7, 7, 2, 2), counts
    out = _apply(world, plan)
    assert out["ok"] is True and out["mode"] == "apply" and os.path.isdir(out["backup"])
    assert SECRET not in json.dumps(out) + json.dumps(public)
    after = _dump(world)
    assert _of(after, B) == _of(before, B) and not any(_of(after, A).values())
    assert {name: len(before[table]) - len(after[table]) for name, table in (
        ("nodes", "graph_nodes"), ("edges", "graph_edges"), ("node_documents", "doc_nodes"),
        ("sources", "doc_sources"), ("vectors", VEC), ("registry_nodes", "ontology_nodes"),
        ("registry_edges", "ontology_edges"))} == {k: v for k, v in counts.items() if k != "version_rows"}
    assert _hits(world.audit()) == {}
    world.open()
    assert _reads(world, A) == NONE and _reads(world, B) == ALL
    world.close()
    with pytest.raises(admin.AdminError, match="pack_not_found"):
        _plan(world)


def test_deletion_by_the_real_command_is_seen_by_an_open_service(world):
    """다른 프로세스가 명령으로 지운 팩은 이미 열려 있고 색인을 데운 저장소의 읽기에서도 사라진다."""
    env = {**os.environ, "STORAGE_MODE": "sqlite", "LOCAL_DATA_DIR": str(world.root), "EMBED_DIM": str(_DIM),
           "SINGLE_SQLITE_FILE": str(world.root / "single.db"), "EMBEDDING_BACKEND": "openai"}

    def command(*args: str) -> dict[str, Any]:
        done = subprocess.run([sys.executable, "-m", "opencrab.cli", "packs", "delete", A, *args], env=env,
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    world.open()
    assert _reads(world, A) == ALL
    planned = command()
    assert _reads(world, A) == ALL
    out = command("--apply", "--plan-sha256", planned["plan_sha256"], "--backup-to", str(world.backups))
    assert out["ok"] is True and out["deletes"] == planned["deletes"]
    assert _reads(world, A) == NONE and _reads(world, B) == ALL


@pytest.mark.parametrize("state", ["creating", "partial", "empty", "default"])
def test_unfinished_empty_and_default_packs_are_deleted(world, state):
    """만들다 만 팩, 빈 팩과 기본 팩도 소유자가 지운다. 다음에 필요하면 새 기본 팩이 생긴다."""
    pack = A
    if state in ("creating", "partial"):
        world.run("sql", "UPDATE packs SET status = ? WHERE pack_id = ?", (state, A))
    else:
        world.open()
        sql = world.ctx["sql"]
        pack = ownership.ensure_default_pack(sql, world.user_id) if state == "default" else ownership.create_pack(
            sql, world.user_id, "empty")
        world.close()
    plan = _plan(world, pack)
    assert plan.pack["is_default"] is (state == "default")
    assert _apply(world, plan)["ok"]
    assert world.run("sql", "SELECT count(*) FROM packs WHERE pack_id = ?", (pack,)) == [(0,)]
    assert _hits(world.audit()) == {}


def test_versions_go_with_the_pack_and_a_fork_stays(world):
    """판본과 그 이력은 함께 지워지고, 먼저 만든 fork 사본은 내용과 판본이 온전하다."""
    assert admin.install_apply(world.settings)["result"] == "installed"
    world.admin.record(batch(law_item(body="body", chunks=["조각 하나", "조각 둘"],
                                      evidence=[{"purpose": "basis", "ordinal": 0}]), pack=A))
    world.open()
    fork = world.call("pack_fork", pack_id=A, title="fork")["pack_id"]
    world.close()
    before = admin.verify_store(world.settings, pack=fork)["digest"]
    plan = _plan(world)
    assert plan.survey.forks == 1 and plan.survey.deletes["version_rows"]["versions"] == 1
    kept = {table: rows for table, rows in _dump(world).items() if table != "pack_delete_operations"}
    assert _apply(world, plan)["ok"]
    after = _dump(world)
    for table, rows in after.items():
        assert table == "pack_delete_operations" or set(map(repr, rows)) <= set(map(repr, kept[table]))
    assert world.run("sql", "SELECT forked_from FROM packs WHERE pack_id = ?", (fork,)) == [(A,)]
    checked = admin.verify_store(world.settings, pack=fork)
    assert checked["ok"] and checked["digest"] == before
    assert world.run("sql", "SELECT count(*) FROM versions WHERE pack_id = ?", (A,)) == [(0,)]
    assert _hits(world.audit()) == {}
    world.open()
    assert world.call("content_pack_list")["packs"] and _node_count(world, fork) == plan.survey.deletes["nodes"]


def _edge_of_other(world: World, target: str = NODE) -> None:
    """B의 엣지 하나가 A의 노드를 가리킨다. 등록부의 엣지 행도 함께 옮긴다."""
    world.run("graph", "UPDATE graph_edges SET to_id = ? WHERE from_id = ?", (target, f"{B}-e1"))
    world.run("sql", "UPDATE ontology_edges SET to_id = ? WHERE from_id = ?", (target, f"{B}-e1"))


def test_edges_of_other_packs_are_shown_and_go(world):
    """지울 노드에 닿은 다른 팩의 엣지는 계획에 나온 만큼 없어진다."""
    _edge_of_other(world)
    before = len(_dump(world)["graph_edges"])
    plan = _plan(world)
    assert plan.survey.other_edges == [{"pack_id": B, "count": 1}] and plan.survey.deletes["edges"] == 3
    assert _apply(world, plan)["ok"]
    assert len(_dump(world)["graph_edges"]) == before - 3
    assert _hits(world.audit()) == {}


# ---------------------------------------------------------------------------
# 막는 상태
# ---------------------------------------------------------------------------


def _doc_owner(node_id: str, pack: str):
    return lambda w: w.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                                   "WHERE node_id = ?", (pack, node_id))


def _source_owner(source_id: str, pack: str):
    return lambda w: w.run("docs", "UPDATE doc_sources SET metadata = json_set(metadata, '$.pack_id', ?) "
                                   "WHERE source_id = ?", (pack, source_id))


def _document_in_other_space(world: World) -> None:
    world.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                      "SELECT 'resource', node_id, node_type, json_set(properties, '$.pack_id', ?), updated_at "
                      "FROM doc_nodes WHERE node_id = ?", (B, NODE))


def _untagged_source(world: World) -> None:
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(json_remove(metadata, '$.pack_id'), '$.source', ?) "
                      "WHERE source_id = ?", (A, RAW))


def _other_collection(world: World) -> None:
    world.run("vec", "CREATE VIRTUAL TABLE vectors_other USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT "
                     "partition key, embedding FLOAT[4])")
    world.run("vec", "INSERT INTO vectors_other(node_id, pack_id, embedding) VALUES ('x', ?, '[1,0,0,0]')", (A,))


def _other_collection_of_other(world: World) -> None:
    _other_collection(world)
    world.run("vec", "DELETE FROM vectors_other")
    world.run("vec", "INSERT INTO vectors_other(node_id, pack_id, embedding) VALUES (?, ?, '[1,0,0,0]')", (NODE, B))


def _pending(world: World) -> None:
    world.run("sql", "INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
                     "SELECT 'op', pack_id, incarnation, 'pending' FROM packs WHERE pack_id = ?", (A,))


def _journal(world: World) -> None:
    path = journal_path(str(world.root), A)
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}", encoding="utf-8")


BLOCKS = {
    "document_of_other": (_doc_owner(NODE, B), {"shared_ids": 1}),
    "own_document_on_other_node": (_doc_owner(f"{B}-e3", A), {"shared_ids": 1}),
    "document_in_other_space": (_document_in_other_space, {"shared_ids": 1}),
    "vector_of_other": (lambda w: w.set_vector_owner(NODE, B), {"shared_ids": 1}),
    "own_vector_on_other_node": (lambda w: w.set_vector_owner(f"{B}-e3", A), {"shared_ids": 1}),
    "source_under_other_vector": (lambda w: w.set_vector_owner(RAW, B), {"shared_ids": 1}),
    "vector_over_other_source": (_source_owner(RAW, B), {"shared_ids": 1}),
    "untagged_source": (_untagged_source, {"source_without_pack_id": 1}),
    "number_tag": (None, {"unmatched_tag": 1}),
    "other_collection": (_other_collection, {"refused": 0}),
    "other_collection_of_other": (_other_collection_of_other, {"shared_ids": 1}),
    "pending": (_pending, {"pending_deletion": 1}),
    "journal": (_journal, {"external_journal": 1}),
}


@pytest.mark.parametrize("name", BLOCKS)
def test_states_that_would_hurt_other_rows_stop_the_deletion(world, name):
    """지우면 다른 팩의 행이 없어지거나 짝을 잃는 상태, 삭제가 다 고르지 못하는 상태에서는 지우지 않는다."""
    inject, expected = BLOCKS[name]
    pack = A
    if name == "number_tag":
        pack = "5"
        world.open()
        ownership.create_pack(world.ctx["sql"], world.user_id, pack)
        world.close()
        world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.pack_id', 5) "
                           "WHERE node_id = ?", (NODE,))
    else:
        inject(world)
    before = _dump(world)
    plan = _plan(world, pack)
    assert _reasons(plan) == expected, plan.public()
    with pytest.raises(admin.AdminError, match="blocked"):
        _apply(world, plan)
    assert _dump(world) == before and list(world.backups.iterdir()) == []


def test_untagged_sources_go_only_when_accepted(world):
    """소유의 근거가 없는 원문은 운영자가 확인했을 때만 함께 지운다. 확인은 지문을 바꾼다."""
    _untagged_source(world)
    refused, accepted = _plan(world), _plan(world, accept_untagged=True)
    assert accepted.survey.blocked == [] and accepted.sha256 != refused.sha256
    assert _apply(world, accepted)["ok"]
    assert not any(_of(_dump(world), A).values())


def test_a_document_without_an_owner_goes_with_its_node(world):
    """노드의 문서 행에 팩 태그가 없는 것은 다른 팩의 근거가 아니다. 노드와 함께 지운다."""
    world.run("docs", "UPDATE doc_nodes SET properties = json_remove(properties, '$.pack_id') WHERE node_id = ?", (NODE,))
    plan = _plan(world)
    assert plan.survey.blocked == [] and plan.survey.deletes["node_documents"] == 7
    assert _apply(world, plan)["ok"]
    assert not any(_of(_dump(world), A).values())


def test_resolving_a_block_needs_a_new_approval(world):
    """막는 상태도 지문에 든다. 막힌 계획의 지문으로는 그 상태를 푼 뒤에도 적용하지 못한다."""
    clean = _plan(world).sha256
    _journal(world)
    blocked = _plan(world).sha256
    journal_path(str(world.root), A).unlink()
    assert blocked != clean == _plan(world).sha256
    with pytest.raises(admin.AdminError, match="plan_changed"):
        _apply(world, _plan(world), sha=blocked)


def test_a_stale_index_row_goes_with_its_document(world):
    """BM25 색인의 행은 문서에서 만든 것이다. 팩 이름이 낡은 행도 그 문서와 함께 없어지고 다른 문서의 행은 그대로다."""
    rows = "SELECT space, node_id, pack_id, dl FROM doc_nodes_bm25_docs WHERE node_id NOT LIKE ? ORDER BY 1, 2"
    others = [row for row in world.run("docs", rows, (f"{A}%",)) if row[2] != A]
    world.run("docs", "UPDATE doc_nodes_bm25_docs SET pack_id = ? WHERE node_id = ?", (B, NODE))
    assert _apply(world, _plan(world))["ok"]
    assert world.run("docs", rows, ("",)) == others


# ---------------------------------------------------------------------------
# 인가
# ---------------------------------------------------------------------------


def test_the_answer_to_a_user_who_does_not_own_the_pack(world):
    """남의 private 팩, 만들다 만 팩과 없는 팩은 같은 답이다. 공개된 팩은 쓸 수 없다고 답한다."""
    _add_user(world)
    answers = []
    for change in ("UPDATE packs SET visibility = 'private' WHERE pack_id = ?",
                   "UPDATE packs SET visibility = 'public', status = 'partial' WHERE pack_id = ?",
                   "DELETE FROM packs WHERE pack_id = ?"):
        if change.startswith("DELETE"):
            world.run("sql", "UPDATE packs SET visibility = 'public', status = 'ready' WHERE pack_id = ?", (A,))
            with pytest.raises(admin.AdminError) as public:
                _plan(world, as_user=OTHER)
            assert public.value.error == "pack_not_writable"
        world.run("sql", change, (A,))
        with pytest.raises(admin.AdminError) as refused:
            _plan(world, as_user=OTHER)
        answers.append(refused.value.payload())
    assert answers == [answers[0]] * 3 and answers[0]["error"] == "pack_not_found"
    with pytest.raises(admin.AdminError, match="user_not_found"):
        _plan(world, as_user="nobody")


def test_an_operator_deletes_the_pack_of_another_owner(world):
    """``as_user``는 그 소유자로 인가한다. 로컬 사용자 자신에게는 남의 팩이 없는 팩이다."""
    _add_user(world)
    world.run("sql", "UPDATE packs SET owner_id = ? WHERE pack_id = ?", (OTHER, A))
    with pytest.raises(admin.AdminError, match="pack_not_found"):
        _plan(world)
    plan = _plan(world, as_user=OTHER)
    assert plan.public()["on_behalf_of_owner"] is True
    assert _apply(world, plan)["ok"]
    assert not any(_of(_dump(world), A).values())


# ---------------------------------------------------------------------------
# 지문과 실패
# ---------------------------------------------------------------------------


def _new_node(world: World) -> None:
    world.run("graph", "INSERT INTO graph_nodes SELECT * FROM graph_nodes WHERE 0")
    columns = [row[1] for row in world.run("graph", "PRAGMA table_info(graph_nodes)")]
    values = ", ".join(f"'{A}-new'" if name == "node_id" else name for name in columns)
    world.run("graph", f"INSERT INTO graph_nodes({', '.join(columns)}) SELECT {values} FROM graph_nodes "
                       "WHERE node_id = ?", (NODE,))


def _new_fork(world: World) -> None:
    world.run("sql", "UPDATE packs SET forked_from = ? WHERE pack_id = ?", (A, B))


def _recreate(world: World) -> None:
    """같은 id의 등록 행을 지웠다 다시 넣는다. 세대만 달라진다."""
    [(owner,)] = world.run("sql", "SELECT owner_id FROM packs WHERE pack_id = ?", (A,))
    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (A,))
    world.run("sql", "INSERT INTO packs(pack_id, owner_id, status) VALUES (?, ?, 'ready')", (A, owner))


def _move_vector_key(world: World) -> None:
    """원문의 벡터를 내용은 그대로 두고 다른 id로 옮긴다."""
    columns = ", ".join(sorted(world._vector_columns() & {"pack_id", "metadata", "document", "embedding"}))
    [row] = world.run("vec", f"SELECT {columns} FROM {VEC} WHERE node_id = ?", (RAW,))
    world.run("vec", f"DELETE FROM {VEC} WHERE node_id = ?", (RAW,))
    world.run("vec", f"INSERT INTO {VEC}(node_id, {columns}) VALUES (?{', ?' * len(row)})", ("moved", *row))


CHANGES = {
    "vector_key": _move_vector_key,
    "title": lambda w: w.run("sql", "UPDATE packs SET title = 'new' WHERE pack_id = ?", (A,)),
    "source_text": lambda w: w.run("docs", "UPDATE doc_sources SET text = 'new' WHERE source_id = ?", (RAW,)),
    "node_property": lambda w: w.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.name', "
                                              "'new') WHERE node_id = ?", (NODE,)),
    "document": lambda w: w.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.name', 'new') "
                                        "WHERE node_id = ?", (NODE,)),
    "embedding": lambda w: w.run("vec", f"UPDATE {VEC} SET embedding = zeroblob(length(embedding)) "
                                        "WHERE node_id = ?", (NODE,)),
    "edge_property": lambda w: w.run("graph", "UPDATE graph_edges SET properties = json_set(properties, '$.x', 1) "
                                              "WHERE from_id = ?", (f"{A}-e1",)),
    "edge_of_other": _edge_of_other,
    "registry_node": lambda w: w.run("sql", "DELETE FROM ontology_nodes WHERE node_id = ?", (NODE,)),
    "registry_node_type": lambda w: w.run("sql", "UPDATE ontology_nodes SET node_type = 'Dataset' WHERE node_id = ?", (NODE,)),
    "integrity": lambda w: w.run("docs", "UPDATE doc_source_integrity SET source_integrity = "
                                         "json_object('state', 'changed') WHERE source_id = ?", (RAW,)),
    "integrity_removed": lambda w: w.run("docs", "DELETE FROM doc_source_integrity WHERE source_id = ?", (RAW,)),
    "new_node": _new_node,
    "fork": _new_fork,
    "status": lambda w: w.run("sql", "UPDATE packs SET status = 'partial' WHERE pack_id = ?", (A,)),
    "visibility": lambda w: w.run("sql", "UPDATE packs SET visibility = 'public' WHERE pack_id = ?", (A,)),
    "incarnation": _recreate,
    "shared_id": lambda w: w.set_vector_owner(NODE, B),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_after_the_plan_stops_the_deletion(world, monkeypatch, name):
    """백업 뒤에 바뀐 행은 삭제 트랜잭션 안에서 잡는다. 새 계획은 지문이 다르다."""
    approved = _plan(world)
    import opencrab.stores.backup as backup

    real, changed = backup.backup_single_root, {}

    def change_after_backup(*args, **kwargs):
        outcome = real(*args, **kwargs)
        CHANGES[name](world)
        changed.update(_dump(world))
        return outcome

    with monkeypatch.context() as patched:
        patched.setattr(backup, "backup_single_root", change_after_backup)
        with pytest.raises(admin.AdminError, match="plan_changed") as raised:
            _apply(world, approved)
    assert os.path.isdir(raised.value.payload()["backup"])
    assert _dump(world) == changed
    new = _plan(world)
    assert new.sha256 != approved.sha256
    with pytest.raises(admin.AdminError, match="plan_changed"):
        _apply(world, new, sha=approved.sha256)
    assert _dump(world) == changed


def test_an_old_file_without_integrity_records_can_be_planned(world):
    """무결성 표가 없는 옛 파일의 계획도 만들고 그대로 적용한다(#1455)."""
    _forget_in_manifest(world.root, "doc_source_integrity")
    world.run("docs", "DROP TABLE doc_source_integrity")
    plan = _plan(world)
    assert _apply(world, plan)["ok"], "적용이 저장소를 열며 빈 표를 만들어도 앞의 승인이 남는다"
    assert not any(_of(_dump(world), A).values())


def test_the_integrity_table_is_found_in_any_letter_case(world):
    """SQLite의 표 이름은 대소문자를 가리지 않는다. 이름만 다르게 적힌 표의 기록도 지문에 든다."""
    world.run("docs", "ALTER TABLE doc_source_integrity RENAME TO kept_aside")
    world.run("docs", "ALTER TABLE kept_aside RENAME TO Doc_Source_Integrity")
    before = _plan(world).sha256
    CHANGES["integrity"](world)
    assert _plan(world).sha256 != before


def test_a_version_after_the_plan_changes_the_fingerprint(world):
    assert admin.install_apply(world.settings)["result"] == "installed"
    prints = [_plan(world).sha256]
    for article in ("law:L:art1", "law:L:art2"):
        world.admin.record(batch(law_item(article), pack=A))
        prints.append(_plan(world).sha256)
    assert len(set(prints)) == 3
    # 판본 표에만 있는 행도 지문에 든다.
    _loader_row(world, A)
    prints.append(_plan(world).sha256)
    world.run("graph", "UPDATE version_loader_builds SET build_id = 'b2'")
    prints.append(_plan(world).sha256)
    assert len(set(prints)) == 5


def _loader_row(world: World, pack: str) -> None:
    world.run("graph", "INSERT INTO version_loader_builds VALUES (?, 'b1', 1, '1970-01-01T00:00:00.000001Z')", (pack,))


def test_an_id_with_only_a_loader_record_is_reclaimed(world):
    """판본 적재 기록만 남은 id는 진단에 나오지 않는다. 이름을 알면 회수한다."""
    assert admin.install_apply(world.settings)["result"] == "installed"
    _loader_row(world, "gone")
    assert _hits(world.audit()) == {}
    plan = _plan(world, "gone", unregistered=True)
    assert plan.survey.deletes["version_rows"]["version_loader_builds"] == 1
    assert _apply(world, plan)["ok"]
    assert world.run("graph", "SELECT count(*) FROM version_loader_builds") == [(0,)]


def _events(caplog) -> list[dict[str, Any]]:
    return [json.loads(record.message) for record in caplog.records if record.name == "opencrab.pack.delete_plan"]


def _raise(error: BaseException):
    def fail(*_args, **_kwargs):
        raise error
    return fail


FAILURES = {
    "store_error": ("opencrab.pack.load._atomic_delete_registry", _raise(RuntimeError(SECRET)), "delete_failed"),
    "rows_remain": ("opencrab.pack.ownership.leftover_content", lambda *_a: "the graph", "rows_remain"),
    "unreadable_store": ("opencrab.pack.ownership.leftover_content", _raise(OSError(SECRET)), "delete_failed"),
    "interrupt": ("opencrab.pack.ownership.leftover_content", _raise(KeyboardInterrupt()), None),
}


@pytest.mark.parametrize("unregistered", [False, True])
@pytest.mark.parametrize("name", FAILURES)
def test_a_failure_leaves_every_row(world, monkeypatch, caplog, name, unregistered):
    """삭제 도중에 끝나면 내용, 등록 행, 삭제 예약이 모두 앞의 상태다. 임시 등록 행도 없다."""
    if unregistered:
        _residue(world)
    target, fault, error = FAILURES[name]
    before, plan = _dump(world), _plan(world, unregistered=unregistered)
    with monkeypatch.context() as patched, caplog.at_level(logging.INFO):
        patched.setattr(target, fault)
        with pytest.raises(admin.AdminError if error else KeyboardInterrupt) as raised:
            _apply(world, plan)
    assert _dump(world) == before
    if error:
        assert raised.value.error == error and SECRET not in json.dumps(raised.value.payload())
    events = _events(caplog)
    assert [event["phase"] for event in events] == ["start", "failed" if error else "cancelled"]
    assert len({event["run_id"] for event in events}) == 1 and A not in json.dumps(events)
    assert SECRET not in caplog.text
    assert _apply(world, _plan(world, unregistered=unregistered))["ok"], "다시 실행하면 끝난다"


def test_the_deletion_does_not_log_database_messages(world, monkeypatch):
    """삭제 트랜잭션의 정리에서 난 SQLite 오류는 고정된 이름으로만 기록한다."""
    seen = []
    real = ownership.leftover_content

    def leftover(sql, *args):
        seen.append(sql.shared_file.safe_log_active)
        return real(sql, *args)

    monkeypatch.setattr(ownership, "leftover_content", leftover)
    assert _apply(world, _plan(world))["ok"] and seen == [True]


def test_a_failed_backup_deletes_nothing(world):
    before, plan = _dump(world), _plan(world)
    world.backups = world.backups / "no-such-folder"
    with pytest.raises(admin.AdminError) as raised:
        _apply(world, plan)
    assert raised.value.error == "backup_failed" and "no-such-folder" not in json.dumps(raised.value.payload())
    assert _dump(world) == before


# ---------------------------------------------------------------------------
# 등록부 밖 id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("graph", [False, True])
def test_rows_without_a_registry_row_are_reclaimed(world, graph):
    """등록 행 없이 남은 내용을 지운다. 그 뒤 같은 id로 만든 팩은 비어 있고 다른 팩은 그대로다."""
    _residue(world, graph=graph)
    before = _dump(world)
    assert _hits(world.audit())["pack_unregistered"] == 1
    with pytest.raises(admin.AdminError, match="pack_not_found"):
        _plan(world)
    plan = _plan(world, unregistered=True)
    public = plan.public()
    assert public["registered"] is False and public["pack"] is None and public["register_instead"]
    assert public["deletes"]["node_documents"] == 7 and public["deletes"]["sources"] == 2
    assert (public["deletes"]["nodes"] > 0) is graph
    assert _apply(world, plan)["ok"]
    after = _dump(world)
    # 그래프에 없는 id의 등록부 행은 남는다. 진단은 이것을 결함으로 세지 않는다.
    registry = () if graph else ("ontology_nodes", "ontology_edges")
    assert not any(rows for table, rows in _of(after, A).items() if table not in registry)
    assert _of(after, B) == _of(before, B) and _hits(world.audit()) == {}
    with pytest.raises(admin.AdminError, match="pack_not_found"):
        _plan(world, unregistered=True)
    world.open()
    assert world.call("pack_create", title=A, pack_id=A, nodes=[], edges=[])["pack_id"] == A
    world.close()
    assert _node_count(world, A) == 1
    # 완료 이력이 있는 저장소도 백업할 수 있다.
    assert _apply(world, _plan(world))["ok"]


def test_a_failed_anchor_is_deleted_as_a_registered_pack(world, monkeypatch):
    """지금의 앵커 실패는 만들다 만 등록 행을 남긴다. 소유자가 등록된 팩으로 지운다(#179의 재현)."""
    import opencrab.mcp.tools as tools

    world.open()
    monkeypatch.setattr(tools, "_get_context", lambda: world.ctx)
    with monkeypatch.context() as patched, principal_scope(world.principal):
        patched.setattr(type(world.ctx["graph"]), "upsert_node", _raise(RuntimeError("graph is down")))
        out = tools.pack_create(title="broken", pack_id="broken", nodes=[], edges=[])
    world.close()
    assert out.get("error") and world.run("sql", "SELECT status FROM packs WHERE pack_id = 'broken'") != [("ready",)]
    plan = _plan(world, "broken")
    assert plan.pack["status"] in ("partial", "creating")
    assert _apply(world, plan)["ok"]
    assert world.run("sql", "SELECT count(*) FROM packs WHERE pack_id = 'broken'") == [(0,)]


@pytest.mark.parametrize("status", ["ready", "partial", "creating"])
def test_a_registered_pack_is_never_reclaimed(world, monkeypatch, status):
    """등록 행이 있으면 상태와 무관하게 대상이 아니다. 계획과 삭제 사이에 생긴 등록도 막는다."""
    _residue(world)
    plan = _plan(world, unregistered=True)

    def register(*_args) -> None:
        world.run("sql", "INSERT INTO packs(pack_id, owner_id, status) VALUES (?, ?, ?)", (A, world.user_id, status))

    import opencrab.stores.backup as backup

    real = backup.backup_single_root
    with monkeypatch.context() as patched:
        patched.setattr(backup, "backup_single_root", lambda *a, **k: (real(*a, **k), register())[0])
        with pytest.raises(admin.AdminError, match="registered"):
            _apply(world, plan)
    assert world.run("sql", "SELECT status FROM packs WHERE pack_id = ?", (A,)) == [(status,)]
    assert len(_of(_dump(world), A)["doc_sources"]) == 2
    with pytest.raises(admin.AdminError, match="registered"):
        _plan(world, unregistered=True)


def test_edges_of_a_registered_pack_stop_the_reclaim(world):
    """회수는 등록된 팩의 엣지를 지우지 않는다. 등록부 밖 id의 엣지는 막지 않는다."""
    _edge_of_other(world)
    _residue(world, graph=True)
    plan = _plan(world, unregistered=True)
    assert _reasons(plan) == {"registered_rows_affected": 1}
    with pytest.raises(admin.AdminError, match="blocked"):
        _apply(world, plan)
    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (B,))
    both = _plan(world, unregistered=True)
    assert both.survey.blocked == [] and both.survey.other_edges == [{"pack_id": B, "count": 1}]
    assert _apply(world, both)["ok"]


def test_rows_of_a_registered_legacy_id_stop_the_reclaim(world):
    """이관이 등록한 옛 id는 지금의 규칙에 없는 글자로 시작할 수 있다. 그 팩의 행도 지우지 않는다."""
    legacy = "[legacy]"
    world.run("sql", "UPDATE packs SET pack_id = ? WHERE pack_id = ?", (legacy, B))
    _edge_of_other(world)
    world.run("graph", "UPDATE graph_edges SET properties = json_set(properties, '$.pack_id', ?) WHERE from_id = ?",
              (legacy, f"{B}-e1"))
    _doc_owner(f"{A}-e2", legacy)(world)
    _residue(world, graph=True)
    assert _reasons(_plan(world, unregistered=True)) == {"registered_rows_affected": 1, "shared_ids": 1}


def test_an_edge_of_an_unregistered_id_is_reclaimed_first(world):
    """등록된 팩에 닿은 등록부 밖 id의 엣지가 있으면 그 id를 먼저 회수한다. 등록된 팩의 노드는 그대로다."""
    _edge_of_other(world)
    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (B,))
    refused = _plan(world)
    assert _reasons(refused) == {"refused": 0}
    with pytest.raises(admin.AdminError, match="blocked"):
        _apply(world, refused)
    before = _dump(world)
    assert _apply(world, _plan(world, B, unregistered=True))["ok"]
    assert _dump(world)["doc_nodes"] == [row for row in before["doc_nodes"] if B not in repr(row)]
    assert _apply(world, _plan(world))["ok"]
    assert _dump(world)["graph_nodes"] == []


def test_a_source_name_is_not_a_reason_to_reclaim(world):
    """``source``에만 이 이름이 있는 원문은 다른 뜻일 수 있다. 확인 없이는 지우지 않는다."""
    _residue(world)
    _untagged_source(world)
    assert _reasons(_plan(world, unregistered=True)) == {"source_without_pack_id": 1}


def test_reviewed_deletions_need_the_single_file(tmp_path, monkeypatch):
    """다른 배치에서 확인 함수를 버리고 지우지 않는다."""
    five = World("five", tmp_path, monkeypatch).open()
    five.call("pack_create", title=A, pack_id=A, nodes=[], edges=[])
    graph, docs, vec, sql = five.stores
    with principal_scope(five.principal):
        with pytest.raises(RuntimeError, match="single SQLite file"):
            load.delete_pack(A, graph, docs, vec, sql=sql, review=object())
        with pytest.raises(RuntimeError, match="single SQLite file"):
            load.delete_unregistered_pack("gone", graph, docs, vec, sql=sql, review=object())
    five.close()
    with pytest.raises(admin.AdminError, match="unsupported_backend"):
        delete_plan.plan(five.settings, five.principal, A)


# ---------------------------------------------------------------------------
# 표면
# ---------------------------------------------------------------------------


def _cli(world: World, *args: str):
    from opencrab import auth, cli, config

    world.monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    world.monkeypatch.setattr(auth, "require_local_principal", lambda *a, **k: world.principal)
    return CliRunner().invoke(cli.main, ["packs", "delete", *args])


def test_cli_options_and_exit_codes(world):
    for args in ((), (A, "--apply"), (A, "--plan-sha256", "x"), (A, "--apply", "--plan-sha256", "x"),
                 (A, "--unregistered", "--as", OTHER)):
        assert _cli(world, *args).exit_code == 2, args
    missing = _cli(world, "no-such-pack")
    assert missing.exit_code == 1 and json.loads(missing.stdout)["error"] == "pack_not_found"
    changed = _cli(world, A, "--apply", "--plan-sha256", "0" * 64, "--backup-to", str(world.backups))
    assert changed.exit_code == 1 and json.loads(changed.stdout)["error"] == "plan_changed"
    from opencrab import cli

    files = _dump(world)
    with world.monkeypatch.context() as patched:
        patched.setattr(cli, "_make_stores", _raise(RuntimeError(SECRET)))
        closed = _cli(world, A, "--apply", "--plan-sha256", _plan(world).sha256, "--backup-to", str(world.backups))
    assert closed.exit_code == 1 and json.loads(closed.stdout) == {"error": "store_unavailable", "detail": "RuntimeError"}
    assert _dump(world) == files
    _residue(world)
    sources = _source_count(world)
    planned = _cli(world, A, "--unregistered")
    assert planned.exit_code == 0, planned.output
    done = _cli(world, A, "--unregistered", "--apply", "--plan-sha256", json.loads(planned.stdout)["plan_sha256"],
                "--backup-to", str(world.backups))
    assert done.exit_code == 0 and json.loads(done.stdout)["ok"] is True, done.output
    assert _source_count(world) == sources - 2


def _source_count(world: World) -> int:
    return world.run("docs", "SELECT count(*) FROM doc_sources")[0][0]


def test_long_source_without_a_node_is_deleted(world):
    """노드가 없는 긴 원문도 원문과 벡터가 함께 없어진다."""
    others = _source_count(world) - 2
    world.open()
    _write_source(world, A, "long-" + "y" * 600)
    world.close()
    assert _apply(world, _plan(world))["ok"]
    assert _source_count(world) == others
    assert world.run("vec", f"SELECT count(*) FROM {VEC} WHERE pack_id = ?", (A,)) == [(0,)]
