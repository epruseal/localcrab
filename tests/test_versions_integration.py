"""판본 쓰기와 기존 경로의 결합 시험(#839, #808 계약 13.1절 W-T08~W-T11, W-T16~W-T19b, W-T21).

증분 적재와 마감, 예약 id, 보호 행, 팩 삭제, 이동, 스키마 판정, 운영 도구를 실제 저장소 클래스로
확인한다. 합성 자료만 쓴다. 각 사례 뒤에 #807 모델 16.2절의 검증 질의가 모두 0인지 본다.

#848(18절 U2): 판본 쓰기를 거치는 사례는 직접 호출과 네 입구로 다시 돈다(``tests/_version_entry.py``).
기존 경로, 보호 행, 팩 삭제, 이동, 스키마 판정, 운영 도구 사례는 입구와 무관해 직접 호출만 돈다
(``DIRECT_ONLY``).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import load as pack_load
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import schema as vschema
from opencrab.versions.errors import ReservedIdError, VersionOwnedRowError
from tests._version_entry import generate_entry_tests
from tests._version_env import DIM, OTHER, PACK, VersionEnv, batch, event_item, law_item

REPO = Path(__file__).resolve().parent.parent

pytest_generate_tests = generate_entry_tests

# 입구와 무관한 사례. 판본 쓰기는 준비에만 쓰고 기존 경로와 보호, 스키마를 본다.
DIRECT_ONLY = frozenset({
    "test_wt08_loader_version_ids_are_the_finalize_version_input",
    "test_wt16_reserved_ids_are_refused_on_existing_paths",
    "test_wt16_reserved_ids_are_skipped_by_loaders",
    "test_wt16_pack_ingest_reports_reserved_ids_as_final_rejections",
    "test_wt16_direct_bypass_is_refused_by_trigger_and_vector_function",
    "test_rewrite_source_metadata_skips_version_owned_sources",
    "test_wt17_protected_rows_cannot_change",
    "test_store_mutation_methods_on_version_rows_are_refused_by_db_triggers",
    "test_old_revision_locator_reads_the_same_bytes_after_correction",
    "test_endpoint_type_change_cascade_is_refused",
    "test_wt19_atomic_pack_delete_removes_version_history",
    "test_wt19_journal_delete_resumes_after_interruption",
    "test_wt19b_public_resume_is_refused",
    "test_version_tables_refuse_delete_without_pending_operation",
    "test_move_db_trigger_is_the_last_line",
    "test_single_fork_copies_a_versioned_pack",
    "test_installed_schema_keeps_general_writes_and_graph_classification",
    "test_unexpected_trigger_is_rejected",
    "test_modified_version_trigger_is_rejected",
    "test_partial_schema_rejects_general_writes",
    "test_extra_cascade_into_version_table_is_rejected",
    "test_wt21_tools_refuse_a_single_root_with_version_tables",
    "test_wt21_tool_entries_refuse_before_any_work",
    "test_wt21_index_rebuild_commands_do_not_touch_version_rows",
})


@pytest.fixture
def env(tmp_path, monkeypatch, entry):
    e = VersionEnv(tmp_path / "store", monkeypatch, entry=entry)
    e.builder = OntologyBuilder(e.graph, e.docs, e.sql, vec=e.vec)
    yield e
    assert e.violations() == {}
    e.close()


def _jsonl(path: Path, rows) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _node(nid: str) -> dict:
    return {"id": nid, "label": f"node {nid}", "node_type": "Document", "space": "resource"}


def _chunk(i: int) -> dict:
    return {"id": f"c{i}", "document_id": "n1", "text": f"chunk text {i}"}


def _round(env, work: Path, nodes, chunks, *, force_delete=False, before_finalize=None, version_input=None):
    """증분 한 회. 노드, 청크, (판본 입력), 마감 순서다."""
    work.mkdir(parents=True, exist_ok=True)
    nf = _jsonl(work / "nodes.jsonl", nodes)
    cf = _jsonl(work / "chunks.jsonl", chunks)
    with principal_scope(env.principal):
        state = pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)
        n_res = pack_load.load_nodes_incremental(
            PACK, nf, env.builder, {}, state["nodes"], env.graph, env.docs, state["doc_node_spaces"],
            vec=env.vec, sql=env.sql)
        c_res = pack_load.load_chunks_incremental(PACK, cf, env.vec, env.docs, state["chunks"], sql=env.sql)
        if before_finalize is not None:
            before_finalize()
        fin = pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, state, set(n_res[5]), set(c_res[5]), set(), force_delete,
            len(nodes), len(chunks), sql=env.sql, version_input=version_input)
    return state, n_res, c_res, fin


def _version_rows(env) -> dict:
    return {t: env.scalar(f"SELECT count(*) FROM {t}") for t in vschema.TABLES}  # noqa: S608


def _owned(env, pack=PACK) -> dict:
    from opencrab.versions.owned import pack_owned

    return pack_owned(env.conn, pack)


def _present(env, ids) -> set:
    out = set()
    for i in ids:
        if (env.scalar("SELECT 1 FROM graph_nodes WHERE node_id = ?", (i,))
                or env.scalar("SELECT 1 FROM doc_sources WHERE source_id = ?", (i,))):
            out.add(i)
    return out


def _vectors(env, ids) -> set:
    marks = ",".join("?" * len(ids))
    return {r[0] for r in env.conn.execute(
        f"SELECT node_id FROM {env.vec._table} WHERE node_id IN ({marks})", list(ids))}  # noqa: S608


# --- W-T08, W-T09, W-T10: 증분 적재와 마감 ------------------------------------------------


def test_wt08_partial_event_input_keeps_every_version_row(env, tmp_path):
    """같은 세션의 사건 셋 가운데 e1만 담은 증분 실행. 판본 입력은 노드와 청크 적재 뒤, 마감 전에 쓴다(10.3절)."""
    session = [event_item("e1"), event_item("e2", event_at="2026-03-01T11:00:00Z"),
               event_item("e3", event_at="2026-03-01T12:00:00Z")]
    nodes, chunks = [_node(f"n{i}") for i in range(1, 5)], [_chunk(i) for i in range(1, 5)]
    first: dict = {}
    _round(env, tmp_path / "r1", nodes, chunks,
           before_finalize=lambda: first.update(env.record(batch(*session, law_item("law:L:art1",
                                                                                    chunks=["one", "two"])))))
    assert {i["result"] for i in first["items"]} == {"recorded"}
    ids = {i["version_id"]: i for i in first["items"]}
    owned = _owned(env)
    rows = _version_rows(env)
    partial: dict = {}
    e1 = next(v for v, i in ids.items() if i["content_id"] == env.record(
        batch(session[0], dry_run=True))["items"][0]["content_id"])
    _, _, _, fin = _round(env, tmp_path / "r2", nodes, chunks, version_input={e1},
                          before_finalize=lambda: partial.update(env.record(batch(session[0]))))
    # 이번 실행의 판본 입력은 e1 하나이고 그 결과는 unchanged다.
    assert [(i["version_id"], i["result"]) for i in partial["items"]] == [(e1, "unchanged")]
    # 입력에 없는 e2, e3와 조문 판본의 모든 행이 남는다.
    assert _version_rows(env) == rows
    assert _present(env, owned["nodes"] | owned["sources"]) == owned["nodes"] | owned["sources"]
    assert _vectors(env, sorted(owned["sources"])) == owned["sources"]
    assert len(owned["targets"]) == 4 and len(owned["contents"]) == 4 and owned["sources"]
    assert env.scalar("SELECT count(*) FROM version_states WHERE recorded_to_seq IS NULL") == 4
    assert fin["version_owned"] == {"targets": 4, "contents": 4, "sources": len(owned["sources"]), "rechecked": 0}
    # 입력에 없는 판본은 e2, e3와 조문 판본이다. 보고만 하고 지우지 않는다.
    assert len(fin["version_targets_absent"]) == 4
    assert fin["versions_absent"] == sorted(set(ids) - {e1})
    assert (fin["node_del"], fin["chunk_del"], fin["vec_orphan_del"], fin["doc_orphan_del"]) == (0, 0, 0, 0)


def test_wt08_loader_version_ids_are_the_finalize_version_input(env, tmp_path):
    """적재기 보고의 ``version_ids``를 마감의 판본 입력으로 넘긴다(#848, 10.3절). 적재기는 노드와 청크 적재 뒤,
    마감 전에 돈다. 입력에 없는 판본은 누락 보고에만 들고 지워지지 않는다."""
    from opencrab.pack.load_versions import load_versions

    session = [event_item("e1"), event_item("e2", event_at="2026-03-01T11:00:00Z")]
    nodes, chunks = [_node(f"n{i}") for i in range(1, 5)], [_chunk(i) for i in range(1, 5)]
    reports: list[dict] = []
    version_input: set[str] = set()

    def load(n: int, *items) -> None:
        path = _jsonl(tmp_path / f"versions-{n}.jsonl",
                      [{"build": {"id": f"b{n}", "built_at": f"2026-12-0{n}T00:00:00Z"}, "items": list(items)}])
        with principal_scope(env.principal):
            report = load_versions(PACK, path, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql)
        assert report["stopped"] is None
        reports.append(report)
        version_input.update(report["version_ids"])

    _round(env, tmp_path / "r1", nodes, chunks, before_finalize=lambda: load(1, *session))
    rows = _version_rows(env)
    version_input.clear()
    _, _, _, fin = _round(env, tmp_path / "r2", nodes, chunks, before_finalize=lambda: load(2, session[0]),
                          version_input=version_input)
    e1, e2 = reports[0]["version_ids"]
    assert reports[1]["version_ids"] == [e1] and version_input == {e1}
    assert [i["result"] for i in reports[1]["batches"][0]["items"]] == ["unchanged"]
    assert fin["versions_absent"] == [e2]
    assert _version_rows(env) == rows
    assert (fin["node_del"], fin["chunk_del"]) == (0, 0)


@pytest.mark.parametrize("force_delete", [False, True])
def test_wt09_full_reload_without_versioned_targets(env, tmp_path, force_delete):
    nodes = [_node(f"n{i}") for i in range(1, 5)] + [_node("law:L:art1"), _node("law:L:art2")]
    chunks = [_chunk(i) for i in range(1, 5)]
    _round(env, tmp_path / "r1", nodes, chunks)
    env.record(batch(law_item("law:L:art1", chunks=["a1"]), law_item("law:L:art2", chunks=["a2"])))
    owned = _owned(env)
    rows = _version_rows(env)
    # 논리 대상 둘(전체 노드의 3분의 1)이 입력에서 빠진다. 판본 소유 행은 안전핀 비율에 들지 않는다.
    _, _, _, fin = _round(env, tmp_path / "r2", nodes[:4], chunks)
    assert fin["node_del"] == 0
    if force_delete:
        _, _, _, fin = _round(env, tmp_path / "r3", nodes[:2], chunks[:2], force_delete=True)
        assert fin["node_del"] == 2 and fin["chunk_del"] == 2
        assert _present(env, ["n3", "n4", "c3", "c4"]) == set()
    assert _version_rows(env) == rows
    assert _present(env, owned["nodes"] | owned["sources"]) == owned["nodes"] | owned["sources"]
    assert _vectors(env, sorted(owned["sources"])) == owned["sources"]


def test_wt09_safety_pin_counts_only_general_rows(env, tmp_path):
    nodes = [_node(f"n{i}") for i in range(1, 5)]
    chunks = [_chunk(i) for i in range(1, 5)]
    _round(env, tmp_path / "r1", nodes, chunks)
    env.record(batch(*(event_item(f"e{i}", event_at=f"2026-03-01T1{i}:00:00Z") for i in range(6))))
    # 일반 노드 넷 가운데 둘이 빠지면 50%다. 판본 소유 행 여섯은 분모에 들지 않으므로 안전핀이 멈춘다.
    with pytest.raises(SystemExit):
        _round(env, tmp_path / "r2", nodes[:2], chunks)


@pytest.mark.parametrize("when", ["before_finalize", "before_recheck"])
def test_wt10_target_registered_after_snapshot_is_protected(env, tmp_path, caplog, monkeypatch, when):
    """스냅숏 뒤 등록된 논리 대상을 마감이 지우지 않는다. 마감 진입 전 등록은 진입의 지금 소유 집합이,
    진입 뒤 등록은 삭제 전 재판정이 막는다(10.2절)."""
    nodes = [_node(f"n{i}") for i in range(1, 6)]
    chunks = [_chunk(i) for i in range(1, 5)]
    _round(env, tmp_path / "r1", nodes, chunks)
    done: list[bool] = []

    def register():
        if not done:
            done.append(True)
            env.record(batch(law_item("n5", chunks=["late"])))

    caplog.set_level(logging.WARNING)
    hook = register
    if when == "before_recheck":
        real = pack_load._finalize_protection

        def protect_after_register(*args, **kwargs):
            register()
            return real(*args, **kwargs)

        monkeypatch.setattr(pack_load, "_finalize_protection", protect_after_register)
        hook = None
    _, _, _, fin = _round(env, tmp_path / "r2", nodes[:4], chunks, before_finalize=hook)
    assert done and fin["node_del"] == 0 and fin["version_owned"]["targets"] == 1
    assert fin["version_owned"]["rechecked"] == (1 if when == "before_recheck" else 0)
    assert _present(env, ["n5"]) == {"n5"}
    messages = [r.getMessage() for r in caplog.records]
    assert any("n5 reason=version_owned" in m for m in messages) == (when == "before_recheck")
    assert not any("delete_failed" in m for m in messages)


def test_load_nodes_incremental_keeps_same_judgement_for_targets(env, tmp_path):
    nodes = [_node(f"n{i}") for i in range(1, 4)] + [_node("law:L:art1")]
    chunks = [_chunk(1)]
    _round(env, tmp_path / "r1", nodes, chunks)
    env.record(batch(law_item("law:L:art1")))
    _, n_res, _, _ = _round(env, tmp_path / "r2", nodes, chunks)
    # 입력에 있는 논리 대상은 지금처럼 같음 판정을 받는다. 다시 쓰지 않는다(#808 계약 10.3절).
    assert (n_res[0], n_res[1], n_res[2]) == (0, 0, 4)


# --- W-T11: 프로세스 중단 ---------------------------------------------------------------


def test_wt11_process_kill_before_commit_leaves_nothing(env):
    before = env.counts(), env.loader_rows()
    env.close()
    child = subprocess.run(
        [sys.executable, "-m", "tests._version_kill_child", str(env.path), env.user_id, env.entry],
        cwd=REPO, capture_output=True, text=True, timeout=300,
        env={**os.environ, "LOCAL_DATA_DIR": str(env.d)})
    assert child.returncode == 9, child.stderr[-2000:]
    env.open()
    assert (env.counts(), env.loader_rows()) == before


# --- W-T16: 예약 id ----------------------------------------------------------------------


def test_wt16_reserved_ids_are_refused_on_existing_paths(env, tmp_path):
    from opencrab.pack.source_writer import write_source

    with principal_scope(env.principal):
        with pytest.raises(ReservedIdError):
            env.builder.add_node("resource", "Document", "vrev:x", {"title": "x"}, pack_id=PACK)
        env.builder.add_node("resource", "Document", "plain", {"title": "plain"}, pack_id=PACK)
        with pytest.raises(ReservedIdError):
            env.builder.add_edge("resource", "evt:x", "cites", "resource", "plain", pack_id=PACK)
        with pytest.raises(ReservedIdError):
            write_source(env.sql, None, env.docs, env.vec, graph=env.graph, text="t", source_id="ver:x",
                         metadata={}, pack_id=PACK)
    assert _present(env, ["vrev:x", "ver:x"]) == set()


def test_wt16_reserved_ids_are_skipped_by_loaders(env, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    nodes = [_node("n1"), _node("evt:bad"), _node("n2")]
    chunks = [_chunk(1), {"id": "vrev:bad#0", "document_id": "n1", "text": "bad"}]
    _, n_res, c_res, _ = _round(env, tmp_path / "r1", nodes, chunks)
    assert n_res[3] == 1 and "evt:bad" not in n_res[5]
    assert "vrev:bad#0" not in c_res[5]
    work = tmp_path / "bulk"
    work.mkdir()
    with principal_scope(env.principal):
        ok, err = pack_load.load_chunks(PACK, _jsonl(work / "c.jsonl", [{"id": "ver:bulk", "text": "b"}]),
                                        env.vec, env.docs, sql=env.sql)
    assert (ok, err) == (0, 1)
    assert _present(env, ["evt:bad", "vrev:bad#0", "ver:bulk"]) == set()
    assert sum("reason=reserved_id" in r.getMessage() for r in caplog.records) >= 3


@pytest.mark.parametrize("text_as_node", [True, False])
def test_wt16_pack_ingest_reports_reserved_ids_as_final_rejections(env, text_as_node):
    """MCP ``pack_ingest`` 경로. 예약 id는 재시도 불가 거부이고 아무것도 쓰지 않는다(W-07, 14절)."""
    from unittest.mock import MagicMock, patch

    from opencrab.mcp.tools.pack import _ingest_into_pack

    ctx = {"neo4j": env.graph, "chroma": env.vec, "mongo": env.docs, "sql": env.sql, "builder": env.builder,
           "hybrid": MagicMock(), "billing": MagicMock(), "rebac": MagicMock(), "impact": MagicMock()}
    env.seed_node("plain")
    before = env.counts()
    with principal_scope(env.principal), patch("opencrab.mcp.tools._get_context", return_value=ctx):
        result = _ingest_into_pack(
            PACK,
            nodes=[{"space": "resource", "node_type": "Document", "node_id": "vrev:x"}],
            edges=[{"from_space": "resource", "from_id": "evt:x", "relation": "cites",
                    "to_space": "resource", "to_id": "plain"}],
            text="reserved text", source_id="ver:t", text_as_node=text_as_node)
    assert result["status"] == "partial"
    assert result["retryable"] is False and result["reject_codes"] == ["reserved_id"]
    assert result["text_ingested"] is False and result["added_nodes"] == 0 and result["added_edges"] == 0
    assert len(result["node_errors"]) == 2 and len(result["edge_errors"]) == 1
    assert env.counts() == before
    assert _present(env, ["vrev:x", "evt:x", "ver:t"]) == set()


def test_rewrite_source_metadata_skips_version_owned_sources(env):
    """메타데이터 재작성은 판본 소유 원문을 건너뛴다(10.3절). 보호 거부가 나지 않고 행이 그대로다."""
    _, source = _recorded_plain(env)
    before = env.scalar("SELECT metadata FROM doc_sources WHERE source_id = ?", (source,))
    state = env.docs.read_source_state_exact(source)
    assert _in_unit(env, lambda c: env.docs.rewrite_source_metadata(source, {"pack_id": PACK, "x": 1}, state)) is None
    assert env.scalar("SELECT metadata FROM doc_sources WHERE source_id = ?", (source,)) == before


def test_finalize_pin_counts_input_without_version_owned_ids(env, tmp_path):
    """입력에 논리 대상만 남아도 일반 노드 입력 0건 안전핀이 걸린다. 강제 삭제도 이 핀을 넘지 못한다(10.2절)."""
    nodes, chunks = [_node("n1"), _node("n2")], [_chunk(1)]
    _round(env, tmp_path / "r1", nodes, chunks)
    env.record(batch(law_item("law:L:art1")))
    with pytest.raises(SystemExit, match="by-pack 노드 0건"):
        _round(env, tmp_path / "r2", [_node("law:L:art1")], chunks, force_delete=True)
    assert _present(env, ["n1", "n2"]) == {"n1", "n2"}


def test_finalize_pin_sees_a_target_registered_after_the_snapshot(env, tmp_path):
    """스냅숏 뒤 마감 전에 입력 노드가 논리 대상으로 등록돼도 일반 노드 입력 0건 안전핀이 걸린다(10.2절)."""
    nodes, chunks = [_node("n1"), _node("n2")], [_chunk(1)]
    _round(env, tmp_path / "r1", nodes, chunks)
    with pytest.raises(SystemExit, match="by-pack 노드 0건"):
        _round(env, tmp_path / "r2", [_node("n1")], chunks, force_delete=True,
               before_finalize=lambda: env.record(batch(law_item("n1"))))
    assert _present(env, ["n1", "n2"]) == {"n1", "n2"}
    assert _owned(env)["targets"] == {"n1"}


@pytest.mark.parametrize("when", ["before_finalize", "before_recheck"])
def test_versions_absent_counts_versions_registered_after_the_snapshot(env, tmp_path, monkeypatch, when):
    """누락 보고는 보고 시점의 팩 전체 판본과 이번 판본 입력을 대조한다(10.2절, 10.3절).
    마감 진입 전 등록과 진입 뒤 재판정 전 등록을 모두 본다."""
    nodes, chunks = [_node(f"n{i}") for i in range(1, 5)], [_chunk(1)]
    _round(env, tmp_path / "r1", nodes, chunks)
    late: list[str] = []

    def record_late() -> None:
        if not late:
            late.append(env.record(batch(law_item("law:V:1")))["items"][0]["version_id"])

    hook = record_late
    if when == "before_recheck":
        real = pack_load._finalize_protection

        def protect_after_record(*args, **kwargs):
            record_late()
            return real(*args, **kwargs)

        monkeypatch.setattr(pack_load, "_finalize_protection", protect_after_record)
        hook = None
    _, _, _, fin = _round(env, tmp_path / "r2", nodes, chunks, before_finalize=hook, version_input=set())
    assert fin["versions_absent"] == late
    assert fin["version_owned"]["targets"] == 1 and fin["version_targets_absent"] == ["law:V:1"]
    assert _present(env, ["law:V:1"]) == {"law:V:1"}


def test_finalize_with_content_edge_to_absent_target_has_no_delete_failure(env, tmp_path, caplog):
    """개정본 엣지가 가리키는 논리 대상이 이번 입력에 없어도 마감이 그 노드를 지우려 하지 않는다."""
    caplog.set_level(logging.WARNING)
    nodes, chunks = [_node(f"n{i}") for i in range(1, 5)], [_chunk(1)]
    _round(env, tmp_path / "r1", nodes, chunks)
    _recorded_plain(env)
    rows = _version_rows(env)
    _, _, _, fin = _round(env, tmp_path / "r2", nodes, chunks)
    assert fin["node_del"] == 0 and _version_rows(env) == rows
    assert not [r for r in caplog.records if "delete_failed" in r.getMessage()]
    assert _present(env, ["plain"]) == {"plain"}


def test_wt16_direct_bypass_is_refused_by_trigger_and_vector_function(env):
    with pytest.raises(sqlite3.DatabaseError, match="reserved_id"), shared_write_unit(env.sql) as conn:
        conn.execute("INSERT INTO graph_nodes(node_type, node_id, space_id, properties) "
                     "VALUES ('Document', 'vrev:raw', 'resource', '{}')")
    assert _present(env, ["vrev:raw"]) == set()
    with pytest.raises(ReservedIdError):
        _in_unit(env, lambda c: env.vec.upsert_precomputed(["t"], [{"pack_id": PACK}], ["vrev:raw#0"], [[0.1] * DIM]))
    assert _vectors(env, ["vrev:raw#0"]) == set()


# --- W-T17, W-T18: 보호 행 ---------------------------------------------------------------


def _recorded(env):
    """판본 하나와 그 개정본의 엣지. 엣지 도착은 같은 팩의 논리 대상이어야 하므로(7.7절) 기존 일반 노드
    ``plain``을 같은 묶음에서 논리 대상으로 등록한다."""
    env.record(batch(law_item("plain", version_key="base"),
                     law_item("law:L:art1", chunks=["one", "two"],
                              edges=[{"relation": "cites", "to_id": "plain"}])))
    content = env.scalar("SELECT r.content_id FROM content_revisions r JOIN versions v "
                         "ON v.version_id = r.version_id WHERE v.logical_id = 'law:L:art1'")
    source = env.scalar("SELECT source_id FROM content_sources WHERE source_id != content_id "
                        "ORDER BY source_id LIMIT 1")
    return content, source


def _recorded_plain(env):
    env.seed_node("plain")
    return _recorded(env)


def _in_unit(env, fn):
    with shared_write_unit(env.sql) as conn:
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        return fn(conn)


def test_wt17_protected_rows_cannot_change(env):
    env.seed_node("plain")
    content, source = _recorded(env)
    before = env.counts()
    attempts = [
        lambda c: env.graph.delete_node("Document", content),
        lambda c: env.docs.delete_sources_with_state([source]),
        lambda c: c.execute("UPDATE doc_sources SET text = 'changed' WHERE source_id = ?", (source,)),
        lambda c: c.execute("DELETE FROM graph_edges WHERE from_id = ?", (content,)),
        lambda c: c.execute("UPDATE graph_nodes SET properties = '{}' WHERE node_id = ?", (content,)),
        lambda c: c.execute("DELETE FROM doc_nodes WHERE node_id = ?", (content,)),
    ]
    for attempt in attempts:
        with pytest.raises(Exception, match="version_content_immutable|version_history_immutable|version_owner_mismatch|derived_protection_rejected"):
            _in_unit(env, attempt)
        assert env.counts() == before
    for scope in ({}, {"pack_id": PACK}):
        with pytest.raises(VersionOwnedRowError):
            _in_unit(env, lambda c, scope=scope: env.vec.delete([source], **scope))
    with pytest.raises(VersionOwnedRowError):
        _in_unit(env, lambda c: env.vec.upsert_precomputed(["x"], [{"pack_id": PACK}], [source], [[0.2] * DIM]))
    assert env.counts() == before


def test_store_mutation_methods_on_version_rows_are_refused_by_db_triggers(env):
    """원문, 그래프, 노드 문서의 삭제와 메타데이터 재작성은 쓰기 경로 목록의 분류가 아니라 DB 트리거가 막는다
    (#808 계약 10.4절). 목록 분류 없이 저장소 메서드를 바로 불러도 DB 트리거나 저장소 보호가 거부하고 판본 소유
    행이 바뀌지 않는다."""
    content, source = _recorded_plain(env)
    space, node_type = "resource", "Document"
    meta = {"pack_id": PACK, "content_id": content, "role": "chunk", "ordinal": 1, "extra": 1}
    attempts = {
        "graph.upsert_node": lambda c: env.graph.upsert_node(node_type, content, {"pack_id": PACK, "x": 1}, space),
        "graph.delete_node": lambda c: env.graph.delete_node(node_type, content),
        "graph.delete_edge": lambda c: env.graph.delete_edge(content, "cites", "plain", owner_pack_id=PACK),
        "graph.delete_node(target)": lambda c: env.graph.delete_node(node_type, "plain"),
        "docs.upsert_node_doc": lambda c: env.docs.upsert_node_doc(space, node_type, content, {"pack_id": PACK}),
        "docs.delete_node_doc": lambda c: env.docs.delete_node_doc(space, content),
        "docs.upsert_source": lambda c: env.docs.upsert_source(source, "changed text", meta),
        "docs.delete_sources_with_state": lambda c: env.docs.delete_sources_with_state([source]),
        "sql.metadata": lambda c: c.execute("UPDATE doc_sources SET metadata = '{}' WHERE source_id = ?", (source,)),
    }
    def snapshot():
        q = env.conn.execute
        return (env.counts(),
                [tuple(r) for r in q("SELECT node_id, node_type, properties FROM graph_nodes "
                                     "WHERE node_id IN (?, 'plain') ORDER BY node_id", (content,))],
                [tuple(r) for r in q("SELECT from_id, relation, to_id, properties FROM graph_edges WHERE from_id = ?",
                                     (content,))],
                [tuple(r) for r in q("SELECT space, node_id, properties FROM doc_nodes WHERE node_id = ?", (content,))],
                [tuple(r) for r in q("SELECT source_id, text, metadata FROM doc_sources WHERE source_id = ?",
                                     (source,))])

    first = snapshot()
    outcome = {}
    for name, attempt in attempts.items():
        try:
            _in_unit(env, attempt)
            outcome[name] = "no change"
        except Exception as exc:  # noqa: BLE001 -- 거부 이름만 본다.
            outcome[name] = "refused" if any(word in repr(exc) or word in str(exc.__cause__) for word in (
                "version_content_immutable", "version_history_immutable", "version_owner_mismatch",
                "derived_protection_rejected", "reserved_id", "node identity conflict")) else repr(exc)
        assert snapshot() == first, name
    # 모든 시도가 거부로 끝나고 행은 그대로다. 그래프 노드 갱신은 저장소의 식별 검사가 먼저 거부한다. 같은 갱신의
    # 직접 SQL은 W-T17이 트리거 거부로 고정한다.
    assert outcome == dict.fromkeys(attempts, "refused"), outcome
    assert env.violations() == {}


def test_wt18_version_metadata_is_owned_by_the_pack(env):
    from opencrab.stores._graph_common import decode_properties

    env.seed_node("plain")
    _, source = _recorded(env)
    raw = env.scalar("SELECT metadata FROM doc_sources WHERE source_id = ?", (source,))
    meta, corrupted = decode_properties(raw)
    assert not corrupted and "source" not in meta
    assert pack_load._source_owner(meta) == PACK
    pred = pack_load._doc_owner_pred(env.docs._dialect)
    row = env.docs._fetch_one(f"SELECT {pred} AS owned FROM doc_sources WHERE source_id = :sid",
                              {"sid": source, "pack": PACK})
    assert bool(env.docs._row_get(row, "owned"))


# --- #807 모델 16.2절의 SQLite 항목 ------------------------------------------------------------


def test_old_revision_locator_reads_the_same_bytes_after_correction(env):
    first = env.record(batch(law_item("law:L:art1", body="old body text", chunks=["old chunk"])))["items"][0]
    old = dict(env.conn.execute("SELECT source_id, text FROM doc_sources WHERE source_id LIKE ?",
                                (first["content_id"] + "%",)).fetchall())
    state = env.conn.execute("SELECT recorded_from_seq FROM version_states WHERE version_id = ?",
                             (first["version_id"],)).fetchone()[0]
    expected = {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": state}
    second = env.record(batch(law_item("law:L:art1", body="new body text", chunks=["new chunk"],
                                       expected=expected)))["items"][0]
    assert second["result"] == "corrected" and second["content_id"] != first["content_id"]
    marks = ",".join("?" * len(old))
    again = dict(env.conn.execute(f"SELECT source_id, text FROM doc_sources WHERE source_id IN ({marks})",  # noqa: S608
                                  list(old)).fetchall())
    # 앞 개정본의 원문 id와 바이트 위치는 정정 뒤에도 같은 바이트를 읽는다.
    assert again == old


def test_endpoint_type_change_cascade_is_refused(env):
    env.seed_node("plain")
    _recorded(env)
    before = env.counts()
    props = json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id = 'plain'"))
    digest = env.graph.get_node_digest("plain", node_type="Document")
    # 그래프 저장소는 끝점 유형 변경과 끝점 삭제를 인접 엣지에 연쇄한다. 개정본 엣지의 도착은 논리 대상이므로
    # (7.7절) 끝점 자신의 보호(version_owner_mismatch)나 엣지 연쇄의 보호(version_content_immutable)가 거부한다.
    attempts = [
        lambda c: env.graph.reclassify_node("plain", expected_current_digest=digest, new_type="Concept",
                                            new_properties=props),
        lambda c: env.graph.delete_node("Document", "plain"),
    ]
    for attempt in attempts:
        with pytest.raises(Exception, match="version_content_immutable|version_owner_mismatch"):
            _in_unit(env, attempt)
        assert env.counts() == before


# --- W-T19, W-T19b: 팩 삭제 ---------------------------------------------------------------


def _two_packs(env):
    env.seed_node("plain")
    env.record(batch(law_item("law:L:art1", chunks=["one"]), event_item("e1")))
    env.record(batch(law_item("law:M:art1", chunks=["other"]), pack=OTHER))
    other = {t: env.scalar(f"SELECT count(*) FROM {t} WHERE {c}", (OTHER,))  # noqa: S608
             for t, c in (("logical_targets", "pack_id = ?"), ("versions", "pack_id = ?"))}
    other["tx"] = env.scalar("SELECT count(*) FROM record_tx")
    return _owned(env), _owned(env, OTHER), other


def _after_delete(env, owned, other_owned, other):
    for table in ("logical_targets", "versions"):
        assert env.scalar(f"SELECT count(*) FROM {table} WHERE pack_id = ?", (PACK,)) == 0  # noqa: S608
        assert env.scalar(f"SELECT count(*) FROM {table} WHERE pack_id = ?", (OTHER,)) == other[table]  # noqa: S608
    assert _present(env, owned["nodes"] | owned["sources"]) == set()
    assert _vectors(env, sorted(owned["sources"])) == set()
    assert _owned(env, OTHER) == other_owned
    assert env.scalar("SELECT count(*) FROM record_tx") == other["tx"]


def test_wt19_atomic_pack_delete_removes_version_history(env):
    owned, other_owned, other = _two_packs(env)
    with principal_scope(env.principal):
        pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    _after_delete(env, owned, other_owned, other)


def test_wt19_journal_delete_resumes_after_interruption(env, monkeypatch):
    owned, other_owned, other = _two_packs(env)
    rows = _version_rows(env)
    journal = pack_load._start_single_file_delete(env.shared, env.sql, env.principal, PACK, str(env.d))

    def fail(*_a, **_k):
        raise RuntimeError("injected interruption")

    with monkeypatch.context() as m:
        m.setattr(pack_load, "_single_file_delete_evidence", fail)
        with pytest.raises(RuntimeError, match="injected"):
            pack_load._apply_single_file_delete(env.shared, env.sql, env.principal, PACK, journal,
                                                env.graph, env.docs, env.vec)
    assert _version_rows(env) == rows
    pack_load._apply_single_file_delete(env.shared, env.sql, env.principal, PACK, journal,
                                        env.graph, env.docs, env.vec)
    _after_delete(env, owned, other_owned, other)


def test_wt19b_public_resume_is_refused(env):
    _two_packs(env)
    rows = _version_rows(env)
    with principal_scope(env.principal), pytest.raises(Exception, match="cannot resume"):
        pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql, resume=True)
    assert _version_rows(env) == rows


def test_version_tables_refuse_delete_without_pending_operation(env):
    env.seed_node("plain")
    _recorded(env)
    rows = _version_rows(env)
    with pytest.raises(sqlite3.DatabaseError, match="version_history_immutable"):
        with shared_write_unit(env.sql) as conn:
            conn.execute("DELETE FROM state_evidence")
            conn.execute("DELETE FROM version_states")
    assert _version_rows(env) == rows


# --- S-12: 이동 -------------------------------------------------------------------------------


def _mover(env):
    from opencrab.pack.move import MoveNodes
    from opencrab.stores import _node_bm25_sqlite as bm25

    with env.shared.unit_of_work():
        while not bm25.is_ready(env.conn):
            bm25.backfill_step(env.conn, env.docs._row_to_node, 100)
        bm25.drain(env.conn, env.docs._row_to_node, 100)
    return MoveNodes(env.shared, env.graph, env.docs, env.vec, env.principal)


def _no_backup(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setattr("opencrab.pack.move.backup_single_root",
                        lambda *a, **k: SimpleNamespace(counts=lambda: {}, set_dir=tmp_path / "backup"))


def test_move_db_trigger_is_the_last_line(env, tmp_path, monkeypatch):
    """판본 팩 이동의 정상 경로와 거부는 ``tests/test_versions_move.py``(#843)가 본다."""
    from opencrab.pack import move

    _no_backup(monkeypatch, tmp_path)
    env.seed_node("n1")
    mover = _mover(env)
    plan = mover.plan(PACK, OTHER, node_ids=["n1"], batch_rows=1)
    env.record(batch(law_item("n1")))
    before = env.counts()
    # 배치 검사를 끈 변이에서도 S-15 트리거가 논리 대상 노드만 옮기는 쓰기를 거부한다.
    monkeypatch.setattr(move.MoveNodes, "_version_batch", staticmethod(lambda *a: []))
    with pytest.raises(Exception, match="version_owner_mismatch|version_history_immutable"):
        mover.apply(plan, manifest=tmp_path / "move2.json", backup_to=tmp_path / "backup")
    assert env.counts() == before
    assert json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id = 'n1'"))["pack_id"] == PACK


def test_single_fork_copies_a_versioned_pack(env):
    """판본 팩 fork의 세부 사례는 ``tests/test_versions_fork.py``(#844)가 본다."""
    from opencrab.pack.fork import fork_pack

    env.record(batch(law_item("law:F:1")))
    with principal_scope(env.principal):
        out = fork_pack(env.sql, env.graph, env.docs, env.vec, None,
                        OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec),
                        principal=env.principal, src_pack_id=PACK)
    assert out["status"] == "ok" and out["copied"]["versions"] == 1, out
    assert env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (out["pack_id"],)) == 1
    assert env.violations() == {}


# --- 스키마 판정 -------------------------------------------------------------------------------


def _raw(env):
    conn = sqlite3.connect(env.path)
    conn.enable_load_extension(True)
    import sqlite_vec

    sqlite_vec.load(conn)
    return conn


def _general_write_rejected(env, match):
    env.reopen()
    with pytest.raises(Exception, match=match):
        env.seed_node("after-change")


def test_installed_schema_keeps_general_writes_and_graph_classification(env):
    env.seed_node("n1")
    env.record(batch(law_item("law:L:art1")))
    env.reopen()
    env.seed_node("n2")
    assert env.graph.get_node("Document", "n2") is not None
    assert vschema.schema_state(env.conn) == "installed"


def test_unexpected_trigger_is_rejected(env):
    env.close()
    with _raw(env) as conn:
        conn.execute("CREATE TRIGGER x_extra BEFORE INSERT ON graph_nodes BEGIN SELECT 1; END")
    env.open()
    with pytest.raises(Exception):  # noqa: B017 - 지원 스키마 밖 객체는 어느 판정이든 쓰기를 막는다
        env.seed_node("after-change")
    env.close()
    with _raw(env) as conn:
        conn.execute("DROP TRIGGER x_extra")
    env.open()


def test_modified_version_trigger_is_rejected(env):
    name = sorted(vschema.expected_triggers())[0]
    env.close()
    with _raw(env) as conn:
        table = conn.execute("SELECT tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
        original = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
        conn.execute(f"DROP TRIGGER {name}")
        conn.execute(f"CREATE TRIGGER {name} BEFORE INSERT ON {table} BEGIN SELECT 1; END")
    env.open()
    assert vschema.schema_state(env.conn) == "partial"
    with pytest.raises(Exception, match="partially installed|unexpected"):
        env.seed_node("after-change")
    env.close()
    with _raw(env) as conn:
        conn.execute(f"DROP TRIGGER {name}")
        conn.execute(original)
    env.open()


def test_partial_schema_rejects_general_writes(env):
    env.close()
    with _raw(env) as conn:
        conn.execute("DROP TABLE state_evidence")
    env.open()
    assert vschema.schema_state(env.conn) == "partial"
    with pytest.raises(Exception, match="partially installed"):
        env.seed_node("after-change")
    env.close()
    with _raw(env) as conn:
        ddl = [d for name, (kind, d) in vschema.expected_objects().items()
               if name == "state_evidence" or (kind != "table" and "state_evidence" in d.lower().split("on", 1)[-1])]
        for statement in ddl:
            conn.execute(statement)
    env.open()


def test_cascade_allowlist():
    rows = [(0, 0, "logical_targets", "logical_id", "logical_id", "CASCADE", "NO ACTION", "NONE"),
            (0, 1, "logical_targets", "pack_id", "pack_id", "CASCADE", "NO ACTION", "NONE")]
    assert vschema.is_allowed_cascade("versions", rows)
    assert not vschema.is_allowed_cascade("versions", [r[:6] + ("CASCADE",) + r[7:] for r in rows])
    assert not vschema.is_allowed_cascade("content_revisions", rows)
    assert not vschema.is_allowed_cascade("versions", rows[:1])


def test_extra_cascade_into_version_table_is_rejected(env):
    env.close()
    with _raw(env) as conn:
        conn.execute("CREATE TABLE x_child (lid TEXT, pid TEXT, FOREIGN KEY (lid, pid) "
                     "REFERENCES logical_targets(logical_id, pack_id) ON DELETE CASCADE)")
    env.open()
    with pytest.raises(Exception, match="foreign key action"):
        env.seed_node("after-change")
    env.close()
    with _raw(env) as conn:
        conn.execute("DROP TABLE x_child")
    env.open()


# --- W-T21: 운영 도구 ----------------------------------------------------------------------


def test_wt21_tools_refuse_a_single_root_with_version_tables(env):
    from opencrab.stores._single_file import reject_single_root, reject_unmanaged_single_file

    env.record(batch(law_item("law:L:art1")))
    assert vschema.tables_present(env.conn)
    with pytest.raises(RuntimeError):
        reject_single_root(str(env.d))
    with pytest.raises(RuntimeError):
        reject_unmanaged_single_file(str(env.path))
    for script in ("migrate_sqlite_to_pg", "backfill_space", "cleanup_openclaw_heartbeat_493",
                   "migrate_add_binary_quantization", "repair_store_mismatch_499"):
        text = (REPO / "scripts" / f"{script}.py").read_text(encoding="utf-8")
        assert "reject_single_root" in text or "reject_unmanaged_single_file" in text, script
    merge = (REPO / "scripts" / "merge_sqlite_stores.py").read_text(encoding="utf-8")
    assert "single SQLite source requires authorized access" in merge
    # migrate_graph_identity의 로컬 저장소는 공유 연결 없이 단일 파일을 열지 못한다.
    from opencrab.stores.local_graph_store import LocalGraphStore

    with pytest.raises(RuntimeError, match="single SQLite root"):
        LocalGraphStore(str(env.path))


def _copy_single(env, dst: Path) -> None:
    with sqlite3.connect(dst) as out:
        env.conn.backup(out)


def test_wt21_tool_entries_refuse_before_any_work(env, tmp_path, monkeypatch):
    """실제 도구 진입: 백필과 정리, 병합, 이관이 판본 표가 있는 단일 SQLite를 시작 전에 거부한다(10.4절)."""
    from opencrab.config import get_settings

    env.record(batch(law_item("law:L:art1", chunks=["one"])))
    before = env.counts()
    # 백필과 정리: 단일 root를 데이터 디렉터리로 받으면 열기 전에 거부한다.
    from scripts import backfill_space

    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    try:
        assert backfill_space.main(["--data-dir", str(env.d), "--dry-run-scratch", str(tmp_path / "s")]) == 2
    finally:
        get_settings.cache_clear()
    assert not (tmp_path / "s").exists()
    # 병합: 판본 표가 있는 단일 파일을 원본으로 주면 출력 파일을 만들기 전에 거부한다.
    from scripts import merge_sqlite_stores as merge_tool

    src = tmp_path / "five"
    src.mkdir()
    for name in merge_tool.FILES:
        _copy_single(env, src / name)
    with pytest.raises(merge_tool.MergeError, match="single SQLite source"):
        merge_tool.plan(src, list(merge_tool.FILES), immutable=True)
    out = tmp_path / "merged.db"
    with pytest.raises(merge_tool.MergeError, match="single SQLite source"):
        merge_tool.merge(src, out, list(merge_tool.FILES), {}, immutable=True, cache_kib=1024, min_free_gib=0.0,
                         log=lambda *_a, **_k: None)
    assert not out.exists() and not out.with_name(out.name + ".partial").exists()
    # 이관: 섞인 원본(다섯 파일 문서 원본 + 단일 root 벡터 원본)은 앞 저장소를 옮기기 전에 거부한다.
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    import migrate_sqlite_to_pg as to_pg

    called: list[str] = []
    monkeypatch.setattr(to_pg, "migrate_doc", lambda *a, **k: called.append("doc"))
    monkeypatch.setattr(to_pg, "migrate_vector", lambda *a, **k: called.append("vector"))
    five = tmp_path / "five-dir"
    five.mkdir()
    monkeypatch.setattr(sys, "argv", ["migrate_sqlite_to_pg", "--data-dir", str(five), "--vector-db",
                                      str(env.path), "--only", "doc,vector", "--dry-run",
                                      "--pg-url", "postgresql://unused@127.0.0.1:1/none"])
    try:
        with pytest.raises(RuntimeError, match="single SQLite root"):
            to_pg.main()
    finally:
        get_settings.cache_clear()
    assert called == []
    assert env.counts() == before


def test_wt21_index_rebuild_commands_do_not_touch_version_rows(env):
    """노드 BM25 색인의 지우기와 다시 채우기 명령은 단일 SQLite에서 보호 단위 밖 쓰기로 거부된다(기존 동작).
    재구성은 작업 단위 안에서 돈다(#942). 어느 쪽이든 판본 행, 색인 항목과 대기 키가 그대로다. 색인을 다시 만드는 경로는 보호 원천을 고치지 않는다."""
    env.record(batch(law_item("law:L:art1", chunks=["one"])))
    before = env.counts()
    with pytest.raises(RuntimeError, match="guarded unit of work"):
        env.docs.node_bm25_drop()
    with pytest.raises(RuntimeError, match="guarded unit of work"):
        env.docs.node_bm25_backfill_step()
    assert env.counts() == before
    # 재구성은 작업 단위 안에서 돌고 원본과 판본 행을 바꾸지 않는다(#942).
    assert env.docs.node_bm25_rebuild()["state"] == "ready"
    assert env.docs.node_bm25_verify()["ok"] and env.counts() == before


# --- 외부 입구(S-10) -------------------------------------------------------------------------


# 판본 쓰기 입구 모듈과 그 채널(#848, #808 계약 18절 U2, W-01).
ENTRY_MODULES = {
    "opencrab/mcp/tools/versions.py": "mcp",
    "apps/api/main.py": "rest",
    "opencrab/cli.py": "cli",
    "opencrab/pack/load_versions.py": "loader",
}


def test_write_entries_go_through_the_entry_module():
    """판본 쓰기 입구는 네 모듈뿐이다(S-10을 연 #848). 각 입구는 ``opencrab.versions.entry``를 거치고 자기 채널
    값만 넘긴다. 쓰기 함수 모듈(``write``)을 제품 코드에서 참조하는 곳은 판본 패키지 안뿐이다.

    외부 입구가 참조할 수 있는 판본 모듈은 읽기 쪽(#840 R1, #842 ``search``)과 ``entry``다. CLI는 운영 명령
    모듈(``admin``: #811 V1)을 더 참조한다. ``admin``과 ``search``는 쓰기 모듈을 참조하지 않는다.
    """
    import re

    pattern = re.compile(r"opencrab\.versions(?:\.(\w+))?(?: import ([\w, ]+))?")
    read_side = {"read", "read_args", "coords", "search"}
    channel_literal = re.compile(r'channel="(\w+)"')
    entry_users: dict[str, set[str]] = {}
    files = sorted((REPO / "opencrab").rglob("*.py")) + sorted((REPO / "apps").rglob("*.py"))
    for path in files:
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith("opencrab/versions/"):
            continue
        text = path.read_text(encoding="utf-8")
        names: set[str] = set()
        for m in pattern.finditer(text):
            got = {m.group(1)} if m.group(1) else _imported_names(m.group(2))
            assert got, (rel, m.group(0))
            names |= got
        assert "write" not in names and "import record_versions" not in text, rel
        if "entry" in names:
            entry_users[rel] = set(channel_literal.findall(text))
        if rel.startswith(("opencrab/mcp/", "apps/")) or rel == "opencrab/cli.py":
            allowed = read_side | {"entry"} | ({"admin"} if rel == "opencrab/cli.py" else set())
            assert names <= allowed, (rel, names - allowed)
    assert entry_users == {
        rel: {channel} for rel, channel in ENTRY_MODULES.items()}
    for module in ("admin", "search"):
        module_text = (REPO / "opencrab" / "versions" / f"{module}.py").read_text(encoding="utf-8")
        assert "record_versions" not in module_text, module
        for m in pattern.finditer(module_text):
            names = {m.group(1)} if m.group(1) else _imported_names(m.group(2))
            assert "write" not in names, (module, m.group(0))


def _imported_names(clause: str | None) -> set[str]:
    """``import a, b as c``의 이름 목록에서 별칭을 뺀 모듈 이름들."""
    return {n.strip().split(" as ")[0].strip() for n in (clause or "").split(",") if n.strip()}


# --- 판정과 시간 해석의 참조 대조 ------------------------------------------------------------


def test_decide_matches_the_reference_probe():
    import itertools

    from opencrab.versions.decide import decide
    from scripts.probe_version_write_contract import decide as reference

    states = [
        {"kind": "absent"},
        {"kind": "current", "epoch": 1, "seq": 5, "digest": "d1"},
        {"kind": "current", "epoch": 2, "seq": 5, "digest": "d1"},
        {"kind": "retracted", "epoch": 1, "last_seq": 5, "retracted_seq": 7},
    ]
    expecteds = [None, "absent", {"epoch": 1, "recorded_from_seq": 5}, {"epoch": 1, "recorded_from_seq": 6},
                 {"epoch": 2, "recorded_from_seq": 5}, {"epoch": 1, "retracted_seq": 7},
                 {"epoch": 1, "retracted_seq": 8}, {"epoch": 1}]
    count = 0
    for op, exp, state, digest in itertools.product(("record", "retract"), expecteds, states, ("d1", "d2", None)):
        assert decide(op, exp, state, digest) == reference(op, exp, state, digest), (op, exp, state, digest)
        count += 1
    assert count == 2 * len(expecteds) * len(states) * 3


@pytest.mark.parametrize("text", ["2026-03-08T02:30:00", "2026-11-01T01:30:00", "2026-06-01T12:00:00"])
def test_resolve_local_matches_the_reference_probe(text):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from opencrab.versions.errors import VersionWriteError
    from opencrab.versions.timevalue import resolve_local
    from scripts.probe_version_write_contract import resolve_local as reference

    expected, _attrs = reference(text, "America/New_York")
    try:
        resolve_local(datetime.fromisoformat(text), ZoneInfo("America/New_York"))
        actual = "accepted"
    except VersionWriteError as exc:
        actual = exc.error
    assert actual == expected
