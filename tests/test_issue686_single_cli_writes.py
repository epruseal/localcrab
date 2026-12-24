"""단일 SQLite 파일에서 쓰는 운영 명령(#686) 시험.

``packs backfill-pack-id``와 ``packs source-fts-orphans``, user와 token 명령이다. 자료는
``tests/test_pack_audit.py``의 것이고 결함은 저장소를 닫은 뒤 SQL로 넣는다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from contextlib import closing
from typing import Any

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.cli import main
from opencrab.ontology import pack_provenance
from opencrab.ontology.pack_provenance import inspect_pack_ids
from opencrab.stores import _source_fts_sqlite as sfts
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.versions import admin
from tests._version_env import batch, law_item
from tests.test_factory_single_file import (
    _assert_lock_free,
    _authorized_and_pointed,
    _http_post,
    _names,
    _point_at,
    _single_env,
    _write_ledger_state,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import A, B, World, _build, _content, _hits, _tree
from tests.test_pack_audit import single as single  # noqa: PLC0414  (고정물)
from tests.test_pack_audit import world as world  # noqa: PLC0414  (고정물)
from tests.test_pack_repair_rows import _apply as _repair
from tests.test_pack_repair_rows import _plan as _repair_plan
from tests.test_pack_repair_rows import _reindex
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

BACKFILL = ("packs", "backfill-pack-id")
ORPHANS = ("packs", "source-fts-orphans")
NODE, FROM = f"{A}-e3", f"{A}-e1"
OLD = "2020-01-02 03:04:05"


def _cli(world: World, *args: str) -> tuple[int, dict[str, Any], str]:
    """명령을 실행하고 종료 코드, 줄 처음에서 시작하는 JSON과 전체 출력을 준다."""
    if world.layout == "single":
        _single_env(world.monkeypatch, world.root)
    else:
        _point_at(world.monkeypatch, world.root)
        world.monkeypatch.setenv("STORAGE_MODE", "sqlite")
    result = CliRunner().invoke(main, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
    text = result.output
    start = re.search(r"^\{", text, re.MULTILINE)
    out = json.JSONDecoder().raw_decode(text[start.start():])[0] if start else {}
    return result.exit_code, out, text


def _loosen(world: World, node_id: str | None = None, edge_from: str | None = None, pack: str = A) -> None:
    """행의 ``pack_id``를 지우고 ``pack``을 추론할 경로를 둔다."""
    table, key, value = ("graph_nodes", "node_id", node_id) if node_id else ("graph_edges", "from_id", edge_from)
    world.run("graph", f"UPDATE {table} SET properties = json_set(json_remove(properties, '$.pack_id'), "
                       f"'$.source_path', ?) WHERE {key} = ?", (f"/data/packs/{pack}/x.md", value))


def _alias(world: World, node_id: str) -> None:
    world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.pack', 'old') WHERE node_id = ?",
              (node_id,))


def _graph(world: World) -> list[list[tuple]]:
    return [world.run("graph", "SELECT node_id, node_type, space_id, properties FROM graph_nodes ORDER BY 1"),
            world.run("graph", "SELECT from_id, relation, to_id, properties FROM graph_edges ORDER BY 1, 2, 3")]


def _owner(world: World, table: str = "graph_nodes", key: str = "node_id", value: str = NODE) -> tuple:
    [row] = world.run("graph", f"SELECT json_extract(properties, '$.pack_id'), json_type(properties, '$.pack') "
                               f"FROM {table} WHERE {key} = ?", (value,))
    return row


def _age(world: World) -> None:
    world.run("sql", "UPDATE packs SET ingested_at = ?, updated_at = ?", (OLD, OLD))


def _dated(world: World) -> list[str]:
    """적재 시각과 수정 시각이 함께 바뀐 팩."""
    return [row[0] for row in world.run(
        "sql", "SELECT pack_id FROM packs WHERE ingested_at <> ? AND updated_at <> ? ORDER BY 1", (OLD, OLD))]


def _decoys(world: World, tmp_path) -> None:
    """root에 다른 내용의 옛 이름 파일을 둔다. 단일 모드는 읽지도 바꾸지도 않는다."""
    if world.layout == "single":
        for name in ("graph.db", "doc_store.db"):
            shutil.copy2(tmp_path / "live" / name, world.root / name)


# ---------------------------------------------------------------------------
# backfill-pack-id
# ---------------------------------------------------------------------------


def test_backfill_gives_the_same_rows_in_both_layouts(world, tmp_path):
    """dry-run은 바꾸지 않고, 적용은 노드와 엣지에 팩을 주고, 두 번째 적용은 바꾸는 것이 없다."""
    _loosen(world, NODE)
    _loosen(world, edge_from=FROM)
    _alias(world, f"{B}-e0")
    _age(world)
    _decoys(world, tmp_path)
    (world.root / "write.lock").unlink(missing_ok=True)
    files, rows = _tree(world.root), _graph(world)

    code, plan, text = _cli(world, *BACKFILL)
    assert code == 0, text
    assert (plan["dry_run"], plan["nodes_inferred"], plan["edges_inferred"]) == (True, 1, 1)
    assert _tree(world.root) == files and not (world.root / "write.lock").exists()

    code, out, text = _cli(world, *BACKFILL, "--apply")
    assert code == 0, text
    assert out["dry_run"] is False and out["records"] == plan["records"]
    assert sum(r["rowcount"] for r in out["receipt"]["records"]) == 3
    assert _owner(world) == (A, None) == _owner(world, "graph_edges", "from_id", FROM)
    assert _owner(world, value=f"{B}-e0") == (B, None)
    # 행을 새로 받은 팩만 적재 시각이 바뀐다. 옛 별칭만 지운 B는 아니다.
    assert _dated(world) == [A]
    changed = _graph(world)
    assert sum(a != b for old, new in zip(rows, changed, strict=True) for a, b in zip(old, new, strict=True)) == 3
    if world.layout == "single":
        assert len(out["receipt"]["records"]) == 3
        assert {k: v for k, v in _tree(world.root).items() if k != "single.db"} == {
            k: v for k, v in files.items() if k != "single.db"}

    _age(world)
    code, out, text = _cli(world, *BACKFILL, "--apply")
    assert code == 0, text
    assert _graph(world) == changed and _dated(world) == []
    if world.layout == "single":
        assert out["receipt"] is None


def test_backfill_of_an_empty_graph_ends_well(tmp_path, monkeypatch):
    """행이 없는 다섯 파일 그래프의 적용은 예외로 끝나지 않는다."""
    world = World("five", tmp_path, monkeypatch)
    code, out, text = _cli(world, *BACKFILL, "--apply")
    assert (code, out["receipt"], out["records"]) == (0, None, []), text


def _pending_delete(world: World, pack: str) -> None:
    world.run("sql", "INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
                     "SELECT 'op', pack_id, incarnation, 'pending' FROM packs WHERE pack_id = ?", (pack,))


REFUSED = {
    "not_registered": lambda w: _loosen(w, f"{A}-e0", pack="ghost"),
    "partial": lambda w: w.run("sql", "UPDATE packs SET status = 'partial' WHERE pack_id = ?", (B,)),
    "creating": lambda w: w.run("sql", "UPDATE packs SET status = 'creating' WHERE pack_id = ?", (B,)),
    "deletion_pending": lambda w: _pending_delete(w, B),
}


@pytest.mark.parametrize("name", REFUSED)
def test_backfill_refuses_a_pack_that_takes_no_writes(single, name):
    """쓸 수 없는 팩이 하나라도 있으면 다른 팩의 행도 쓰지 않는다. B는 옛 별칭만 지우는 행이다."""
    _loosen(single, NODE)
    _alias(single, f"{B}-e0")
    REFUSED[name](single)
    _age(single)
    rows = _graph(single)
    reason = "not_ready" if name in ("partial", "creating") else name
    want = [{"pack_id": "ghost" if name == "not_registered" else B, "reason": reason}]

    code, plan, text = _cli(single, *BACKFILL)
    assert (code, plan["refused_packs"]) == (0, want) and "--apply refuses this plan" in text
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert (code, out["refused_packs"], out["receipt"]) == (1, want, None), text
    assert "Nothing was written" in text
    assert _graph(single) == rows and _dated(single) == []


def test_backfill_refuses_a_pack_without_an_incarnation(single):
    ddl = single.run("sql", "SELECT sql FROM sqlite_master WHERE name = 'pack_incarnation_immutable'")[0][0]
    _loosen(single, NODE)
    single.run("sql", "DROP TRIGGER pack_incarnation_immutable")
    single.run("sql", "UPDATE packs SET incarnation = NULL WHERE pack_id = ?", (A,))
    single.run("sql", ddl)
    rows = _graph(single)
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert (code, out["refused_packs"]) == (1, [{"pack_id": A, "reason": "incarnation_missing"}]), text
    assert _graph(single) == rows


@pytest.mark.parametrize("name", ["edge_gains", "endpoint_gains", "both_gain"])
def test_backfill_does_not_make_a_cross_pack_edge(single, name):
    """엣지와 끝점의 소유가 새로 갈리면 거부한다."""
    if name != "endpoint_gains":
        _loosen(single, edge_from=FROM, pack=B if name == "edge_gains" else A)
    if name != "edge_gains":
        _loosen(single, FROM, pack=B)
    rows = _graph(single)
    ends = [end for end in ("from_id", "to_id") if name == "edge_gains" or end == "from_id"]
    code, plan, text = _cli(single, *BACKFILL)
    assert code == 0, text
    found = [e for e in plan["new_cross_pack_edges"] if e["from_id"] == FROM]
    owners = (B, A) if name == "edge_gains" else (A, B)
    assert [(e["pack_id"], e["endpoint_pack_id"], e["endpoint_id"]) for e in found] == [
        (*owners, e[end]) for e, end in zip(found, ends, strict=True)]
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert (code, out["receipt"], out["refused_packs"]) == (1, None, []), text
    assert _graph(single) == rows


def _times(world: World) -> list[tuple]:
    return world.run("sql", "SELECT pack_id, ingested_at, updated_at FROM packs ORDER BY 1")


def _document_pack(world: World, pack: str | None) -> None:
    world.run("docs", "UPDATE doc_nodes SET properties = json_patch(properties, json_object('pack_id', ?)) "
                      "WHERE node_id = ?", (pack, NODE))


def _unowned_source(world: World) -> None:
    world.run("docs", "UPDATE doc_sources SET source_id = ?, metadata = json_remove(metadata, '$.pack_id', '$.source') "
                      "WHERE source_id = ?", (NODE, f"{A}-src"))


CONFLICTS = {
    "document_without_pack": (lambda w: _document_pack(w, None), "document_owner_differs"),
    "document_of_another_pack": (lambda w: _document_pack(w, B), "document_owner_differs"),
    "vector_of_another_pack": (lambda w: w.set_vector_owner(NODE, B), "vector_owner_differs"),
    "vector_metadata_without_pack": (lambda w: w.set_vector_metadata_owner(NODE, None), "vector_owner_differs"),
    "source_without_pack": (_unowned_source, "source_owner_differs"),
}


@pytest.mark.parametrize("name", CONFLICTS)
def test_backfill_refuses_a_node_whose_other_rows_have_no_or_another_pack(single, name):
    """그래프만 팩을 얻으면 진단이 실패로 바뀐다. 맞는 노드가 함께 있어도 아무것도 쓰지 않는다."""
    inject, check = CONFLICTS[name]
    for node_id in (NODE, f"{A}-e0"):
        _loosen(single, node_id)
    inject(single)
    rows, times = _graph(single), _times(single)
    want = {check: {"count": 1, "samples": [NODE]}}

    code, plan, text = _cli(single, *BACKFILL)
    assert (code, plan["owner_conflicts"]) == (0, want) and "--apply refuses this plan" in text
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert (code, out["owner_conflicts"], out["receipt"]) == (1, want, None), text
    assert (out["refused_packs"], out["new_cross_pack_edges"]) == ([], [])
    message = " ".join(text.split())
    assert "Nothing was written" in message and f"{check}=1." in message
    assert "load all packs into a new empty store" in message
    assert _graph(single) == rows and _times(single) == times


def test_backfill_counts_every_conflict_and_limits_the_samples(single, monkeypatch):
    """검사마다 모든 노드를 센다. 노드 하나가 두 검사에 걸릴 수 있다. 예시 id의 수만 제한한다."""
    monkeypatch.setattr("opencrab.pack.audit.DEFAULT_LIMIT", 2)
    monkeypatch.setattr("opencrab.pack.audit._BATCH", 2)
    nodes = [f"{A}-e{i}" for i in range(4)]
    for node_id in nodes:
        _loosen(single, node_id)
        single.set_vector_owner(node_id, B)
    _document_pack(single, None)
    code, plan, text = _cli(single, *BACKFILL)
    found = plan["owner_conflicts"]
    assert code == 0 and found["document_owner_differs"] == {"count": 1, "samples": [NODE]}, text
    assert found["vector_owner_differs"]["count"] == 4 and len(found["vector_owner_differs"]["samples"]) == 2
    assert set(found["vector_owner_differs"]["samples"]) < set(nodes)
    assert "document_owner_differs=1" in text and "vector_owner_differs=4" in text


def test_backfill_needs_the_vector_table_to_compare_owners(single, monkeypatch):
    """벡터의 소유를 읽지 못하면 맞다고 보지 않는다."""
    monkeypatch.setattr("opencrab.pack.audit._vectors", lambda *_args: (None, "vector_layout_unknown"))
    _loosen(single, NODE)
    rows = _graph(single)
    code, _out, text = _cli(single, *BACKFILL, "--apply")
    assert code == 1 and "vector_layout_unknown" in text
    assert _graph(single) == rows


def test_a_load_repairs_rows_without_a_pack_only_in_five_files(world):
    """문서와 벡터에도 팩이 없는 노드. 다섯 파일은 역보충과 적재로 맞춰지고, 단일 파일은 둘 다 거부한다.

    결과가 바뀌면 docs/pack-contract-layer.md의 "단일 SQLite의 한계"도 고친다.
    """
    import opencrab.mcp.tools as tools

    _loosen(world, NODE)
    _document_pack(world, None)
    world.set_vector_metadata_owner(NODE, None)
    world.set_vector_owner(NODE, "")
    code, _out, text = _cli(world, *BACKFILL, "--apply")
    assert code == (1 if world.layout == "single" else 0), text
    [node] = [n for n in _content(A)["nodes"] if n["node_id"] == NODE]
    node["properties"]["source_path"] = f"/data/packs/{A}/x.md"  # _loosen이 넣은 경로. 원래의 입력에도 있던 값이다.
    world.open()
    world.monkeypatch.setattr(tools, "_get_context", lambda: world.ctx)
    with principal_scope(world.principal):
        errors = tools.pack_ingest(pack_id=A, nodes=[node], edges=[])["node_errors"]
    world.close()
    if world.layout == "single":
        assert errors
        assert _hits(world.audit()) == {"rows_without_pack": 2}
    else:
        assert not errors
        assert _hits(world.audit()) == {}


def test_backfill_accepts_a_cross_pack_edge_that_was_there(single):
    """이미 갈려 있던 엣지는 다른 행의 역보충을 막지 않는다."""
    single.run("graph", "UPDATE graph_edges SET to_id = ?1, properties = json_set(properties, '$.to_id', ?1) "
                        "WHERE from_id = ?2", (f"{B}-e3", FROM))
    _loosen(single, NODE)
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert (code, out["new_cross_pack_edges"]) == (0, []), text
    assert _owner(single) == (A, None)


def test_backfill_rolls_back_when_the_pack_time_is_not_recorded(single, monkeypatch):
    _loosen(single, NODE)
    rows = _graph(single)

    def fail(*_args, **_kwargs):
        raise RuntimeError("no time")

    monkeypatch.setattr("opencrab.pack.ownership.record_pack_write", fail)
    code, _out, text = _cli(single, *BACKFILL, "--apply")
    assert code == 1 and "no time" in text
    assert _graph(single) == rows


def _with_version_rows(world: World) -> tuple[list[str], list[str]]:
    """판본을 설치하고 조문 둘을 쓴다. 둘째 조문의 개정본이 첫째 조문을 인용한다. 논리 대상과 개정본의 id를 준다."""
    assert admin.install_apply(world.settings)["result"] == "installed"
    world.admin.record(batch(law_item("law:one", body="one", chunks=["one"]), pack=A))
    world.admin.record(batch(law_item("law:two", body="two", edges=[{"relation": "cites", "to_id": "law:one"}]), pack=A))
    contents = [row[0] for row in world.run("sql", "SELECT content_id FROM content_revisions ORDER BY 1")]
    return ["law:one", "law:two"], contents


def test_backfill_leaves_version_rows_alone(single):
    """논리 대상, 개정본과 개정본에서 나가는 엣지는 건너뛰고 센다.

    개정본으로 들어가는 엣지와 논리 대상 사이의 엣지는 판본 소유가 아니므로 고친다.
    """
    targets, contents = _with_version_rows(single)
    guards = single.run("sql", "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                               "AND tbl_name IN ('graph_nodes', 'graph_edges')")
    for name, _ddl in guards:
        single.run("graph", f"DROP TRIGGER {name}")
    for from_id, to_id in ((NODE, contents[0]), targets):
        single.run("graph", "INSERT INTO graph_edges(from_type, from_id, relation, to_type, to_id, properties) "
                            "SELECT f.node_type, f.node_id, 'related_to', t.node_type, t.node_id, "
                            "json_object('pack_id', ?) FROM graph_nodes f, graph_nodes t "
                            "WHERE f.node_id = ? AND t.node_id = ?", (A, from_id, to_id))
    single.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.pack', 'x')")
    single.run("graph", "UPDATE graph_edges SET properties = json_set(properties, '$.pack', 'x')")
    for _name, ddl in guards:
        single.run("graph", ddl)
    cited = single.run("graph", "SELECT from_id, to_id FROM graph_edges WHERE relation = 'cites'")
    assert guards and len(cited) == 1 and cited[0][0] in contents

    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert code == 0, text
    assert out["version_owned_skipped"] == len(targets) + len(contents) + 1
    left = single.run("graph", "SELECT node_id FROM graph_nodes WHERE json_type(properties, '$.pack') IS NOT NULL")
    assert {row[0] for row in left} == {*targets, *contents}
    assert single.run("graph", "SELECT from_id, to_id FROM graph_edges "
                               "WHERE json_type(properties, '$.pack') IS NOT NULL") == cited


def test_backfill_refuses_a_partial_version_schema(single):
    _with_version_rows(single)
    [(guard,)] = single.run("sql", "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                   "AND tbl_name = 'graph_edges' LIMIT 1")
    single.run("graph", f"DROP TRIGGER {guard}")
    _loosen(single, NODE)
    rows = _graph(single)
    code, _out, text = _cli(single, *BACKFILL, "--apply")
    assert code == 1, text
    assert _graph(single) == rows


def test_repair_rows_after_a_backfill(single):
    """역보충은 문서를 만들지 않는다. ``repair-rows``가 그래프에서 되살린다."""
    single.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (NODE,))
    _reindex(single)
    _loosen(single, NODE)
    assert _cli(single, *BACKFILL, "--apply")[0] == 0
    assert _hits(single.audit()), "역보충만으로는 문서가 없다"
    plan = _repair_plan(single)
    assert [a.rows.node_id for a in plan.actions] == [NODE]
    assert plan.skipped == []
    single.backups = single.root.parent / "backups"
    single.backups.mkdir()
    assert _repair(single, plan)["repaired"] == [NODE]
    assert not any(NODE in json.dumps(check) for check in single.audit()["checks"].values())


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_counts_and_the_plan_come_from_one_snapshot(layout, tmp_path, monkeypatch):
    """수를 센 뒤에 다른 연결이 쓴 행은 계획에도 없다."""
    world = _build(layout, tmp_path, monkeypatch)
    _loosen(world, NODE)
    real = pack_provenance._backfill_pack_ids_unlocked

    def count_then_write(*args, **kwargs):
        out = real(*args, **kwargs)
        _loosen(world, f"{A}-e0")
        return out

    monkeypatch.setattr(pack_provenance, "_backfill_pack_ids_unlocked", count_then_write)
    code, plan, text = _cli(world, *BACKFILL)
    assert code == 0, text
    gained = [r["node_id"] for r in plan["records"]
              if r["kind"] == "node" and "pack_id" in r["allowed_properties_delta"]["set"]]
    assert (plan["nodes_inferred"], gained) == (1, [NODE])
    assert _owner(world, value=f"{A}-e0")[0] is None


def test_the_plan_opens_a_path_with_uri_characters(tmp_path):
    folder = tmp_path / "a#b%41?c"
    folder.mkdir()
    with closing(LocalGraphStore(str(folder / "graph.db"))) as graph:
        graph.upsert_node("Agent", "n1", {"source_path": "/data/packs/p/x.md"})
    assert [r["node_id"] for r in inspect_pack_ids(folder / "graph.db")["records"]] == ["n1"]
    assert pack_provenance.backfill_pack_ids(folder / "graph.db")["nodes_inferred"] == 1


# ---------------------------------------------------------------------------
# source-fts-orphans
# ---------------------------------------------------------------------------


def _orphan(world: World, source_id: str, text: str = "orphan words") -> None:
    world.run("docs", "INSERT INTO doc_sources_fts(source_id, text) VALUES (?, ?)", (source_id, text))


def _write(world: World, source_id: str) -> str:
    """원문 하나를 제품의 원문 쓰기로 넣고 문서 쪽의 결과를 준다."""
    from opencrab.pack.source_writer import write_source

    ctx = world.ctx
    with principal_scope(world.principal):
        receipt = write_source(ctx["sql"], ctx["hybrid"], ctx["docs"], ctx["vector"], graph=ctx["graph"],
                               text="fresh words", source_id=source_id, pack_id=A)
    return str(receipt["stores"]["documents"])


def _fts(world: World) -> list[tuple]:
    return world.run("docs", "SELECT rowid, source_id, text FROM doc_sources_fts ORDER BY 1")


def test_orphans_are_reported_and_deleted_in_both_layouts(world, tmp_path):
    clean = _fts(world)
    for name in ("gone-1", "gone-2"):
        _orphan(world, name)
    _decoys(world, tmp_path)
    (world.root / "write.lock").unlink(missing_ok=True)
    files = _tree(world.root)

    code, report, text = _cli(world, *ORPHANS)
    assert (code, report["dry_run"], report["orphan_rows"]) == (0, True, 2), text
    assert report["fts_rows"] == len(clean) + 2
    assert _tree(world.root) == files and not (world.root / "write.lock").exists()

    code, out, text = _cli(world, *ORPHANS, "--apply")
    assert (code, out["deleted"]["deleted"], out["after"]["orphan_rows"]) == (0, 2, 0), text
    assert _fts(world) == clean
    if world.layout == "single":
        assert {k: v for k, v in _tree(world.root).items() if k != "single.db"} == {
            k: v for k, v in files.items() if k != "single.db"}
    code, out, text = _cli(world, *ORPHANS, "--apply")
    assert (code, out["deleted"]) == (0, {"deleted": 0, "rowid_min": None, "rowid_max": None}), text


def test_a_source_write_works_again_after_the_cleanup(single):
    """단일 파일은 같은 id의 고아 FTS 행이 있으면 원문을 쓰지 않는다."""
    _orphan(single, "again")
    single.open()
    try:
        refused = _write(single, "again")
    except Exception as exc:  # noqa: BLE001 -- 거부의 모양은 이 시험의 관심이 아니다
        refused = type(exc).__name__
    single.close()
    assert not refused.startswith("ok"), refused
    assert _cli(single, *ORPHANS, "--apply")[0] == 0
    single.open()
    assert _write(single, "again").startswith("ok")
    single.close()
    assert _hits(single.audit()) == {}


def test_a_duplicate_that_stays_is_reported_after_the_delete(world):
    """남은 중복은 지운 뒤의 보고다. 고아의 삭제는 저장되고 종료 코드는 3이다."""
    _orphan(world, "gone")
    _orphan(world, f"{A}-src")
    code, out, text = _cli(world, *ORPHANS, "--apply")
    assert (code, out["deleted"]["deleted"], out["after"]["duplicate_source_ids"]) == (3, 1, 1), text
    assert not any(row[1] == "gone" for row in _fts(world))


def _regular_tables(world: World) -> None:
    """FTS 표를 열 이름만 같은 일반 표로 바꾼다. 고아의 id는 남의 행 번호와 같다."""
    world.run("docs", "DROP TABLE doc_sources_fts")
    for ddl in ("CREATE TABLE doc_sources_fts(source_id, text)", "CREATE TABLE doc_sources_fts_data(id, block)",
                "CREATE TABLE doc_sources_fts_content(id INTEGER PRIMARY KEY, c0, c1)",
                "CREATE INDEX idx_doc_sources_fts_source_id ON doc_sources_fts_content(c0)",
                "INSERT INTO doc_sources_fts VALUES ('kept', 'words')",
                "INSERT INTO doc_sources_fts_content VALUES (1, 'gone', 'words')"):
        world.run("docs", ddl)


@pytest.mark.parametrize("name", ["trigger", "delete_fails", "regular_tables"])
def test_a_refused_or_failed_cleanup_deletes_nothing(single, monkeypatch, name):
    _orphan(single, "gone")
    if name == "regular_tables":
        _regular_tables(single)
    elif name == "trigger":
        single.run("docs", "CREATE TRIGGER surprise AFTER DELETE ON doc_sources BEGIN SELECT 1; END")
    else:
        real = sfts.prune_orphans

        def prune(conn):
            real(conn)
            raise RuntimeError("late failure")

        monkeypatch.setattr(sfts, "prune_orphans", prune)
    rows = _fts(single)
    code, _out, text = _cli(single, *ORPHANS, "--apply")
    assert code == 1, text
    assert _fts(single) == rows


@pytest.mark.parametrize(("index", "want"), [(sfts.INDEX, 3), ("idx_doc_nodes_updated", 0)])
def test_the_cleanup_does_not_make_a_missing_index(single, index, want):
    """저장소를 만들기 없이 연다. 명령이 스키마를 바꾸지 않는다. 조회 색인이 없으면 지우지도 않는다."""
    _orphan(single, "gone")
    single.run("docs", f"DROP INDEX {index}")
    rows, schema = _fts(single), single.run("docs", "SELECT name FROM sqlite_master ORDER BY 1")
    code, _out, text = _cli(single, *ORPHANS, "--apply")
    assert code == want, text
    assert single.run("docs", "SELECT name FROM sqlite_master ORDER BY 1") == schema
    assert (_fts(single) == rows) is (want == 3)


def test_a_failed_final_report_does_not_hide_the_delete(world, monkeypatch):
    _orphan(world, "gone")
    real, calls = LocalSQLDocStore.source_fts_report, []

    def report(self):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("report failure")
        return real(self)

    monkeypatch.setattr(LocalSQLDocStore, "source_fts_report", report)
    code, out, text = _cli(world, *ORPHANS, "--apply")
    assert (code, out["deleted"]["deleted"], out["after"]) == (3, 1, {}), text
    assert "report failure" in text
    assert not any(row[1] == "gone" for row in _fts(world))


def test_a_failed_close_after_the_backfill_is_not_a_failed_write(single, monkeypatch):
    _loosen(single, NODE)
    real = LocalGraphStore.close

    def close(self):
        real(self)
        raise RuntimeError("close failure")

    monkeypatch.setattr(LocalGraphStore, "close", close)
    code, out, text = _cli(single, *BACKFILL, "--apply")
    assert code == 0 and out["receipt"], text
    assert _owner(single) == (A, None)


def test_prune_checks_the_layout_and_writes_nothing_without_an_orphan(tmp_path):
    with closing(LocalSQLDocStore(str(tmp_path / "doc_store.db"))) as docs:
        docs.upsert_source("s1", "words", {"pack_id": A})
        conn = docs._conn
        sfts._certificate(conn, sfts._protected_vocab(conn))  # 인증이 있어도 다시 적지 않는다
        before = conn.total_changes
        assert sfts.prune_orphans(conn)["deleted"] == 0
        assert conn.total_changes == before
        conn.execute("DROP TABLE doc_sources_fts")
        conn.execute("CREATE VIRTUAL TABLE doc_sources_fts USING fts5(text, source_id UNINDEXED)")
        conn.execute("INSERT INTO doc_sources_fts(text, source_id) VALUES ('words', 's1')")
        with pytest.raises(RuntimeError, match="layout"):
            sfts.prune_orphans(conn)
        assert conn.execute("SELECT count(*) FROM doc_sources_fts").fetchone()[0] == 1


def test_a_running_reader_agrees_after_the_cleanup(single):
    """다른 프로세스가 지운 뒤에도, 이미 검색한 저장소의 답과 점수가 새 저장소와 같다."""
    for number in range(3):
        _orphan(single, f"gone-{number}", "fresh words" if number else "!!!")
    single.open()
    warm = single.ctx["docs"]

    def hits(docs) -> list[tuple]:
        return [(h["source_id"], h["score"]) for h in docs.keyword_search("sekret body fresh", pack_ids=[A, B])]

    before = hits(warm)
    _single_env(single.monkeypatch, single.root)
    done = subprocess.run([sys.executable, "-m", "opencrab.cli", *ORPHANS, "--apply"], capture_output=True, text=True,
                          timeout=300)
    assert done.returncode == 0, done.stderr
    for step in ("cleanup", "write"):
        if step == "write":
            assert _write(single, "later").startswith("ok")
        with closing(LocalSQLDocStore(warm._db_path, shared=warm._shared)) as other:
            assert hits(warm) == hits(other), step
        assert (hits(warm) == before) is (step == "cleanup")
    assert before


# ---------------------------------------------------------------------------
# 두 팩 명령의 거부
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("command", [BACKFILL, ORPHANS])
def test_an_unauthorized_root_is_refused_before_the_lock(tmp_path, monkeypatch, command, apply):
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _write_ledger_state(built.root, "ready")
    _single_env(monkeypatch, built.root)
    before, files = _names(built.root), _tree(built.root)
    result = CliRunner().invoke(main, [*command, *(["--apply"] if apply else [])])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.output
    assert _names(built.root) == before and _tree(built.root) == files


@pytest.mark.parametrize("command", [BACKFILL, ORPHANS])
def test_a_held_write_lock_stops_the_apply_only(single, monkeypatch, command):
    _loosen(single, NODE)
    _orphan(single, "gone")
    state = (_graph(single), _fts(single))
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.3")
    with _Holder(str(single.root)) as holder:
        assert _cli(single, *command)[0] == 0
        code, _out, text = _cli(single, *command, "--apply")
        assert holder.alive()
    assert code == 1 and "timed out after" in " ".join(text.split())
    assert (_graph(single), _fts(single)) == state


# ---------------------------------------------------------------------------
# user와 token
# ---------------------------------------------------------------------------


def test_user_and_token_commands_use_the_single_file(tmp_path, monkeypatch):
    """발급한 토큰은 HTTP 인증을 통과하고, 비활성 사용자의 토큰과 취소한 토큰은 통과하지 못한다."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)

    def run(*args: str) -> str:
        result = CliRunner().invoke(main, list(args))
        assert result.exit_code == 0, (args, result.output, result.exception)
        return result.output

    user_id = json.loads(run("user", "add", "Second"))["user_id"]
    assert "Second" in run("user", "list")
    issued = run("token", "issue", user_id, "--name", "desk")
    [secret] = re.findall(r"\blc_[\w.-]+", issued)
    token_id = re.search(r"token_id:\s*(\S+)", issued)[1]
    assert "desk" in run("token", "list", user_id)
    assert _http_post(secret).status_code == 200
    run("user", "disable", user_id)
    assert _http_post(secret).status_code == 401
    run("user", "enable", user_id)
    assert _http_post(secret).status_code == 200
    run("token", "revoke", token_id)
    assert _http_post(secret).status_code == 401
    assert not {"opencrab.db", "graph.db", "doc_store.db", "vectors.db"} & set(_names(built.root))


def test_a_user_command_leaves_no_lifetime_lock(tmp_path, monkeypatch):
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _single_env(monkeypatch, built.root)
    done = subprocess.run([sys.executable, "-m", "opencrab.cli", "user", "add", "Third"], capture_output=True,
                          text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["display_name"] == "Third"
    _assert_lock_free(built.root)
