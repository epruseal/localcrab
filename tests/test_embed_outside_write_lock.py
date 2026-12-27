"""쓰기 입구가 임베딩을 write.lock 앞에서 끝낸다(#331). 첫 커밋은 임베딩 뒤에 온다(#934).

실제 저장소와 입구를 쓴다. 가짜 임베딩 함수가 불릴 때마다 다른 파일 핸들로 write.lock을 잡아 보고, 잠겨
있었는지 기록한다. 다섯 파일 배치는 저장소 생성 함수로 만들고, 단일 파일은 판본 시험의 환경을 쓴다.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from opencrab.auth import create_user, principal_scope
from opencrab.mcp import tools
from opencrab.pack.ownership import create_pack
from opencrab.pack.source_writer import write_source
from opencrab.stores import _prepared_embeddings as embeddings
from tests._version_entry import ADAPTERS, api_module, loader_line
from tests._version_env import DIM, PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment, make_node

MODES = ("five", "single", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")))
_ROOT = str(Path(__file__).resolve().parent.parent)


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    built = Deployment(tmp_path / "store", monkeypatch, request.param)
    yield built
    built.close()


@pytest.fixture(params=MODES[1:])
def versioned(request, tmp_path, monkeypatch):
    """판본과 팩 세대가 있는 배치."""
    built = Deployment(tmp_path / "store", monkeypatch, request.param)
    yield built
    built.close()


@pytest.fixture
def single(tmp_path, monkeypatch):
    built = Deployment(tmp_path / "store", monkeypatch, "single")
    yield built
    built.close()


@pytest.fixture
def five(tmp_path, monkeypatch):
    built = Deployment(tmp_path / "store", monkeypatch, "five")
    yield built
    built.close()


def _promotion(*node_ids: str) -> dict:
    nodes = [{k: v for k, v in make_node(n).items() if k != "pack_id"} for n in node_ids]
    return {"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": nodes, "edges": []}


@pytest.fixture
def crabharness(monkeypatch):
    for name in [n for n in sys.modules if n == "crabharness" or n.startswith("crabharness.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(Path(_ROOT) / "crabharness"))


@pytest.fixture
def rest(dep):
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token
    from opencrab.config import get_settings

    api = api_module()
    api.app.state.context = api.ApiContext(
        settings=get_settings(), graph=dep.graph, vector=dep.vec, docs=dep.docs, sql=dep.sql,
        hybrid=dep.hybrid, impact=None,
    )
    token = issue_token(dep.sql, dep.user_id, "issue331")[1]
    client = TestClient(api.app, raise_server_exceptions=False)
    return lambda path, body: client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})


# --- 입구마다 임베딩이 잠금 밖에서 끝난다 ---------------------------------------------------------


def test_mcp_add_node_embeds_outside_the_lock(dep, caplog):
    caplog.set_level(logging.INFO, logger="opencrab.stores._prepared_embeddings")
    out = dep.mcp("ontology_add_node", **make_node())
    assert out["stores"]["vector"] == "ok" and dep.node_ids() == {"n-1"}
    dep.embedder.assert_outside(1)
    stored = dep.vec.get_by_id("n-1")
    assert stored is not None and stored["document"] == dep.embedder.calls[0][0][0]
    lines = [r.getMessage() for r in caplog.records if "write embeddings" in r.getMessage()]
    assert len(lines) == 1 and "texts=1 failed=0" in lines[0] and "under_lock=0 reasons=-" in lines[0]
    assert "one title" not in lines[0] and "n-1" not in lines[0]


def test_another_process_takes_the_lock_while_the_request_embeds(dep):
    seen = []

    def other_process(texts):
        code = "import sys; from opencrab.locking import write_lock\nwith write_lock(sys.argv[1], timeout=5): print('in')"
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": _ROOT, "LOCAL_DATA_DIR": str(dep.folder)}
        seen.append(subprocess.run([sys.executable, "-c", code, str(dep.folder)], env=env, capture_output=True,
                                   text=True, timeout=60).stdout)

    dep.embedder.before = other_process
    assert dep.mcp("ontology_add_node", **make_node())["stores"]["graph"] == "ok"
    assert seen == ["in\n"]


def test_mcp_promotion_embeds_outside_the_lock(dep, crabharness):
    out = dep.mcp("harness_promotion_apply", package=_promotion("n-1", "s1"), pack_id=PACK)
    assert out["errors"] == [] and dep.node_ids() == {"n-1", "s1"}
    dep.embedder.assert_outside(2)


def test_mcp_promotion_dry_run_opens_no_context(crabharness, monkeypatch, bind_test_principal):
    monkeypatch.setattr(tools, "_get_context", mock.Mock(side_effect=AssertionError("context opened")))
    out = tools.dispatch_tool("harness_promotion_apply", {"package": _promotion("n-1"), "dry_run": True})
    assert out["errors"] == [] and out["dry_run"] is True


@pytest.mark.parametrize("entry", ["mcp", "rest", "cli", "loader"])
def test_version_writes_embed_outside_the_lock(versioned, entry):
    out = ADAPTERS[entry](
        versioned.env, batch(law_item("law:L:1", chunks=["c1", "c2"]), law_item("law:L:2", body="other"))
    )
    assert [item["result"] for item in out["items"]] == ["recorded", "recorded"]
    versioned.embedder.assert_outside(2)


def test_rest_node_and_source_embed_outside_the_lock(dep, rest):
    assert rest("/api/nodes", make_node()).status_code == 200
    assert rest("/api/ingest", {"text": "a text", "source_id": "s1"}).status_code == 200
    assert dep.node_ids() == {"n-1", "s1"}
    dep.embedder.assert_outside(2)


def test_the_first_write_without_a_default_pack_is_counted(dep, rest, caplog):
    """새 기본 팩의 id가 글에 들어가므로 미리 만들 수 없다. 저장은 되고 이유가 기록에 남는다."""
    caplog.set_level(logging.INFO, logger="opencrab.stores._prepared_embeddings")
    dep.rows("DELETE FROM packs WHERE pack_id <> 'p1'")
    assert rest("/api/ingest", {"text": "first text", "source_id": "s0"}).status_code == 200
    assert [held for _, held in dep.embedder.calls] == [True]
    assert any("under_lock=1 reasons=no_default_pack:1" in r.getMessage() for r in caplog.records)


def _cli_ingest(dep, tmp_path, pack_id=PACK, names="a"):
    from click.testing import CliRunner

    from opencrab import cli

    folder = tmp_path / "input"
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / f"{name}.txt").write_text("cli text", encoding="utf-8")
    stores = SimpleNamespace(graph=dep.graph, vector=dep.vec, doc=dep.docs, sql=dep.sql)
    with mock.patch.object(cli, "_make_stores", lambda *a, **k: stores), \
            mock.patch("opencrab.ontology.query.HybridQuery", dep.make_hybrid), \
            mock.patch("opencrab.auth.require_local_principal", lambda: dep.principal):
        return CliRunner().invoke(cli.main, ["ingest", str(folder), "--pack-id", pack_id])


def test_cli_ingest_embeds_the_text_and_the_lost_anchor_outside_the_lock(dep, tmp_path):
    got = _cli_ingest(dep, tmp_path)
    assert got.exit_code == 0, got.output
    assert dep.graph.get_nodes_by_id(f"dataset:{PACK}")
    dep.embedder.assert_outside(2)


def test_the_first_mcp_write_builds_the_context_and_embeds_outside_the_lock(five, monkeypatch):
    """컨텍스트가 없는 첫 쓰기도 잠금을 풀고 임베딩한다."""
    monkeypatch.setattr(tools, "_context", {})
    monkeypatch.setenv("EMBEDDING_BACKEND", "openai")
    monkeypatch.setenv("EMBED_DIM", str(DIM))
    from opencrab.config import get_settings

    get_settings.cache_clear()
    try:
        with principal_scope(five.principal):
            out = tools.dispatch_tool("ontology_add_node", make_node())
        assert out["stores"]["vector"] == "ok", out
        five.embedder.assert_outside(1)
    finally:
        tools.close_context(5.0)
        get_settings.cache_clear()


def test_the_seed_script_embeds_its_texts_outside_the_lock(dep, monkeypatch):
    from scripts import seed_ontology

    dep.seed(monkeypatch)
    dep.embedder.assert_outside(len(seed_ontology.INGEST_TEXTS))
    assert dep.vec.get_by_id(seed_ontology.INGEST_TEXTS[0][1]) is not None


def test_two_waits_of_one_request_share_the_bound(monkeypatch):
    """컨텍스트를 만드는 잠금에 쓴 시간을 쓰기 잠금의 상한에서 뺀다."""
    from opencrab import locking

    waits, clock = [], [10.0]

    @contextmanager
    def lock(*_args, timeout, **_kwargs):
        waits.append(timeout)
        clock[0] += 3.0
        yield

    monkeypatch.setattr(locking, "default_lock_wait_timeout", lambda: 5.0)
    monkeypatch.setattr(locking, "write_lock", lock)
    monkeypatch.setattr(tools, "_context", {})
    monkeypatch.setattr(tools, "_get_context", dict)
    monkeypatch.setattr(tools, "monotonic", lambda: clock[0])
    with tools._planned_write_lock("test", lambda context: context() or None):
        pass
    assert waits == [5.0, 2.0]


def test_a_version_preview_does_not_embed(versioned):
    out = versioned.mcp("ontology_record_versions", batch=batch(law_item(), dry_run=True))
    assert out["items"][0]["result"] == "recorded" and versioned.embedder.calls == []


# --- 임베딩하는 동안 팩을 다시 만들면 요청 전체를 거부한다 -----------------------------------------


def test_a_pack_recreated_during_embedding_refuses_the_mcp_write(single):
    single.embedder.before = lambda texts: single.recreate_pack()
    out = single.mcp("ontology_add_node", **make_node())
    assert out["error"] == "pack_write_rejected" and single.node_ids() == set()
    single.embedder.before = lambda texts: None
    assert single.mcp("ontology_add_node", **make_node())["stores"]["graph"] == "ok"


@pytest.mark.parametrize("dep", ["single"], indirect=True)
@pytest.mark.parametrize("path, body", [
    ("/api/nodes", make_node()), ("/api/ingest", {"text": "a text", "source_id": "s1"}),
])
@pytest.mark.parametrize("owner", ["same", "other"])
def test_a_pack_recreated_during_embedding_is_a_rest_conflict(dep, rest, path, body, owner):
    dep.rows("UPDATE packs SET is_default = 0")
    dep.rows(f"UPDATE packs SET is_default = 1 WHERE pack_id = '{PACK}'")  # 원문은 기본 팩에 들어간다.
    dep.embedder.before = lambda texts: dep.recreate_pack(owner=owner)
    out = rest(path, body)
    assert (out.status_code, out.json()["detail"]) == (409, {"error": api_module()._PACK_CHANGED, "stores": {}})
    assert dep.node_ids() == set()


@pytest.mark.parametrize("owner", ["same", "other"])
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli", "loader"])
def test_a_pack_recreated_during_embedding_refuses_the_version_write(versioned, entry, owner):
    from opencrab.stores._single_file import PackWriteRejectedError

    versioned.embedder.before = lambda texts: versioned.recreate_pack(owner=owner)
    with pytest.raises(PackWriteRejectedError):
        ADAPTERS[entry](versioned.env, batch(law_item()))
    assert versioned.rows("SELECT count(*) FROM versions") == [(0,)]


@pytest.mark.parametrize("dep", ["single"], indirect=True)
@pytest.mark.parametrize("owner", ["same", "other"])
def test_a_pack_recreated_during_embedding_refuses_the_cli_ingest(dep, tmp_path, owner):
    """첫 파일을 임베딩하는 동안 한 번 바뀐다. 다음 파일도 새 팩에 쓰지 않는다(#1001)."""
    def recreate_once(texts):
        dep.embedder.before = lambda texts: None
        dep.recreate_pack(owner=owner)

    dep.embedder.before = recreate_once
    got = _cli_ingest(dep, tmp_path, names="ab")
    assert got.exit_code == 3 and "Ingested 0/2" in got.output, got.output
    assert dep.rows("SELECT count(*) FROM doc_sources") == [(0,)]
    assert not dep.graph.get_nodes_by_id(f"dataset:{PACK}")


def test_a_pack_deleted_during_embedding_is_not_found(single):
    single.embedder.before = lambda texts: single.rows("DELETE FROM packs WHERE pack_id = 'p1'")
    out = single.mcp("ontology_add_node", **make_node())
    assert out["error"] == "pack not found; use pack_create first" and single.node_ids() == set()


def test_a_pack_given_to_another_user_during_embedding_is_not_written(dep):
    """권한은 잠금 안에서 다시 확인한다(#197)."""
    other = create_user(dep.sql, "other")
    dep.embedder.before = lambda texts: dep.rows(f"UPDATE packs SET owner_id = '{other}' WHERE pack_id = '{PACK}'")
    for tool, arguments in (
        ("ontology_add_node", make_node()), ("pack_ingest", {"pack_id": PACK, "text": "t", "source_id": "s1"}),
    ):
        assert "error" in dep.mcp(tool, **arguments)
        assert len(dep.embedder.calls) == 1 and dep.node_ids() == set()


def test_a_vector_slot_taken_by_another_pack_during_embedding_is_kept(dep):
    create_pack(dep.sql, dep.user_id, "p2")

    def take(texts):
        dep.embedder.before = lambda texts: None
        with principal_scope(dep.principal):
            dep.builder.add_node("resource", "Document", "n-1", {"title": "of p2"}, pack_id="p2")

    dep.embedder.before = take
    dep.mcp("ontology_add_node", **make_node())
    assert dep.vec.get_by_id("n-1")["metadata"]["pack_id"] == "p2"
    assert "of p2" in str(dep.graph.get_nodes_by_id("n-1"))


@pytest.mark.parametrize("fill_expected", [False, True])
def test_a_pack_recreated_between_loader_lines_stops_the_load(single, tmp_path, fill_expected):
    """줄 사이에는 잠금이 풀린다. 실행을 시작할 때의 세대를 끝까지 비교해 남은 줄이 새 팩에 들어가지 않는다."""
    from opencrab.pack import load_versions as loader
    from opencrab.versions import entry as version_entry

    build = {"id": "b1", "built_at": "2026-12-01T00:00:00Z"}
    lines = [loader_line(batch(law_item(f"law:L:{n}")), build) for n in range(3)]
    path = tmp_path / "versions.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    real, writes = version_entry.record, []

    def record(raw, **kwargs):
        out = real(raw, **kwargs)
        if not raw.get("dry_run"):
            writes.append(raw)
            if len(writes) == 1:
                single.recreate_pack()
        return out

    with mock.patch.object(version_entry, "record", record), principal_scope(single.principal):
        report = loader.load_versions(PACK, path, graph=single.graph, docs=single.docs, vec=single.vec,
                                      sql=single.sql, fill_expected=fill_expected)
    assert report["stopped"]["line"] == 2 and report["stopped"]["error"]["error"] == "pack_write_rejected"
    assert len(writes) == 1 and single.env.scalar("SELECT count(*) FROM versions") == 1


def test_a_loader_that_starts_without_a_generation_does_not_embed(versioned, tmp_path):
    """시작할 때 팩이 없었거나 저장소가 판본 쓰기를 받지 않으면 세대가 비어 있고 모든 줄이 거부된다(#1001)."""
    from opencrab.pack.load_versions import load_versions
    from opencrab.versions import entry as version_entry

    path = tmp_path / "versions.jsonl"
    build = {"id": "b1", "built_at": "2026-12-01T00:00:00Z"}
    path.write_text(json.dumps(loader_line(batch(law_item()), build)) + "\n", encoding="utf-8")
    with mock.patch.object(version_entry, "start_incarnation", lambda *a, **k: ""), \
            principal_scope(versioned.principal):
        report = load_versions(PACK, path, graph=versioned.graph, docs=versioned.docs, vec=versioned.vec,
                               sql=versioned.sql)
    assert report["stopped"]["error"]["error"] == "pack_write_rejected" and versioned.embedder.calls == []


def test_a_loader_line_that_another_write_overtakes_stops_the_load(versioned, tmp_path):
    """둘째 줄을 임베딩하는 동안 다른 쓰기가 같은 대상의 판본을 기록한다. 앞 줄은 남고 그 줄에서 멈춘다."""
    from opencrab.pack.load_versions import load_versions

    build = {"id": "b1", "built_at": "2026-12-01T00:00:00Z"}
    path = tmp_path / "versions.jsonl"
    path.write_text("".join(
        json.dumps(loader_line(batch(law_item(f"law:L:{n}", body=f"body {n}")), build)) + "\n" for n in range(3)
    ), encoding="utf-8")

    def overtake(texts):
        if len(versioned.embedder.calls) == 2:
            versioned.env.record(batch(law_item("law:L:1", "other-revision", body="other body")))

    versioned.embedder.before = overtake
    with principal_scope(versioned.principal):
        report = load_versions(PACK, path, graph=versioned.graph, docs=versioned.docs, vec=versioned.vec,
                               sql=versioned.sql)
    stopped = report["stopped"]
    assert (stopped["line"], stopped["error"]["error"]) == (2, "version_period_overlap"), report
    assert versioned.rows("SELECT count(*) FROM versions") == [(2,)]
    assert not any(held for _, held in versioned.embedder.calls)


# --- 임베딩 실패와 거부 ---------------------------------------------------------------------------


def _fail(texts):
    raise ConnectionError("private backend text")


def test_a_failed_embedding_keeps_the_result_of_each_deployment(dep):
    dep.embedder.before = _fail
    stores = dep.mcp("ontology_add_node", **make_node()).get("stores")
    assert stores["vector"] == "error: ConnectionError"
    dep.embedder.assert_outside(1)
    if dep.mode == "single":
        assert stores["graph"] == stores["docs"] == "error: rolled back" and dep.node_ids() == set()
    else:
        assert stores["graph"] == "ok" and dep.node_ids() == {"n-1"}


def test_a_failed_source_embedding_keeps_the_result_of_each_deployment(dep):
    dep.embedder.before = _fail
    with principal_scope(dep.principal):
        out = write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="t", source_id="s1",
                           pack_id=PACK)
    assert out["stores"]["vector"] == "error: ConnectionError"
    expected = set() if dep.mode == "single" else {"s1"}
    assert dep.node_ids() == expected


@pytest.mark.parametrize("as_node", [True, False])
def test_a_failed_text_embedding_reports_whether_the_text_is_saved(dep, as_node):
    """``text_ingested``는 저장된 본문만 참이다(#1011). 임베딩을 잠금 앞으로 옮겨도 같다."""
    dep.embedder.before = _fail
    out = dep.mcp("pack_ingest", pack_id=PACK, text="a text", source_id="s1", text_as_node=as_node)
    dep.embedder.assert_outside(2)  # 없는 팩 앵커와 본문
    saved = dep.mode != "single"  # 단일 파일은 모두 되돌리고, 나머지는 벡터만 빠진다.
    assert (out["status"], out["text_ingested"], out["retryable"]) == ("partial", saved, True), out
    assert "refused" not in out and dep.node_ids() == ({"s1"} if saved else set())


def test_a_source_over_the_free_limit_does_not_embed(dep, rest, monkeypatch):
    monkeypatch.setenv("OPENCRAB_TIER", "free")
    assert rest("/api/ingest", {"text": "first text", "source_id": "s0"}).status_code == 200
    dep.embedder.calls.clear()
    assert rest("/api/ingest", {"text": "a text", "source_id": "s1"}).status_code == 429
    assert dep.embedder.calls == [] and dep.node_ids() == set()


@pytest.mark.parametrize("change", [
    {"node_type": "NoSuchType"}, {"pack_id": "no-such-pack"}, {"node_id": "ver:x"}, {"properties": {"title": 7}},
])
def test_a_refused_request_does_not_embed(dep, change):
    out = dep.mcp("ontology_add_node", **make_node(**change))
    assert "error" in out and dep.embedder.calls == []


def test_a_version_write_that_the_store_does_not_support_does_not_embed(five):
    out = five.mcp("ontology_record_versions", batch=batch(law_item()))
    assert out["error"] == "version_write_unavailable" and five.embedder.calls == []


def test_a_version_write_stops_at_the_first_failed_embedding(versioned):
    versioned.embedder.before = _fail
    items = [law_item(f"law:L:{n}", body=f"body {n}") for n in range(3)]
    assert versioned.mcp("ontology_record_versions", batch=batch(*items))["error"] == "version_write_failed"
    versioned.embedder.assert_outside(1)
    assert versioned.rows("SELECT count(*) FROM versions") == [(0,)]


def test_a_source_of_another_pack_is_not_embedded(dep, rest, tmp_path):
    """남의 원문 자리다. REST는 임베딩하지 않고, CLI는 거부와 관계없이 복구하는 앵커만 임베딩한다."""
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="t", source_id="s1", pack_id=PACK)
    dep.embedder.calls.clear()
    assert rest("/api/ingest", {"text": "a text", "source_id": "s1"}).status_code >= 400
    assert dep.embedder.calls == []

    create_pack(dep.sql, dep.user_id, "p2")
    assert _cli_ingest(dep, tmp_path).exit_code == 0
    dep.embedder.calls.clear()
    assert _cli_ingest(dep, tmp_path, "p2").exit_code == 3
    assert dep.graph.get_nodes_by_id("dataset:p2")
    dep.embedder.assert_outside(1)


def test_a_malformed_embedding_response_is_not_requested_again(dep):
    """서버가 벡터를 덜 준 것도 임베딩 실패다. 첫 커밋 뒤에 다시 부르지 않는다."""
    calls = []
    dep.vec._ef = lambda texts: calls.append(dep.embedder.locked()) or []
    assert dep.mcp("ontology_add_node", **make_node())["stores"]["vector"].startswith("error: ")
    assert calls == [False]


def test_a_failed_plan_does_not_refuse_the_write(dep, caplog):
    from opencrab.pack import prepared_write

    caplog.set_level(logging.INFO, logger="opencrab")
    with mock.patch.object(prepared_write, "plan_nodes", side_effect=RuntimeError("private backend text")):
        out = dep.mcp("ontology_add_node", **make_node())
    assert out["stores"]["vector"] == "ok" and [held for _, held in dep.embedder.calls] == [True]
    assert "under_lock=1 reasons=prepare_failed:1" in caplog.text and "private backend text" not in caplog.text


def test_a_node_that_the_graph_refuses_does_not_embed(dep):
    assert dep.mcp("ontology_add_node", **make_node())["stores"]["graph"] == "ok"
    dep.embedder.calls.clear()
    out = dep.mcp("ontology_add_node", **make_node(properties={"title": "another title"}))
    assert "n-1: this pack already has this node; these properties differ: " in out["error"] and dep.embedder.calls == []


@pytest.mark.parametrize("failing, attempts", [(1, 2), (2, 1)])
def test_nodes_with_the_same_text_share_the_attempt_that_succeeds(dep, crabharness, failing, attempts):
    """id의 "-"와 "_"만 다른 두 노드는 임베딩할 글이 같다. 한 번이라도 성공하면 둘 다 그 벡터를 쓴다."""
    dep.embedder.before = lambda texts: _fail(texts) if len(dep.embedder.calls) == failing else None
    out = dep.mcp("harness_promotion_apply", package=_promotion("n-1", "n_1"), pack_id=PACK)
    assert [r["stores"]["vector"] for r in out["node_receipts"]] == ["ok", "ok"]
    dep.embedder.assert_outside(attempts)
    assert len({text for texts, _ in dep.embedder.calls for text in texts}) == 1


def test_a_refused_node_between_two_others_does_not_move_their_vectors(dep, crabharness):
    assert dep.mcp("ontology_add_node", **make_node("s1", properties={"title": "stored"}))["stores"]["graph"] == "ok"
    dep.embedder.calls.clear()
    package = _promotion("n-1", "s1", "other")
    out = dep.mcp("harness_promotion_apply", package=package, pack_id=PACK)
    assert [r["node_id"] for r in out["node_receipts"]] == ["n-1", "other"]
    assert [(e["node_id"], e["index"]) for e in out["errors"]] == [("s1", 1)]
    dep.embedder.assert_outside(2)
    for node_id, (texts, _) in zip(("n-1", "other"), dep.embedder.calls):
        assert dep.vec.get_by_id(node_id)["document"] == texts[0]


def test_the_table_does_not_outlive_a_failed_request(dep):
    with mock.patch.object(dep.builder, "add_node", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        dep.mcp("ontology_add_node", **make_node())
    assert embeddings._current.get() is None
    dep.embedder.calls.clear()
    assert dep.mcp("ontology_add_node", **make_node())["stores"]["vector"] == "ok"
    dep.embedder.assert_outside(1)


@pytest.fixture
def broken_log():
    """임베딩 기록 두 가지를 받는 핸들러가 예외를 올린다."""
    raised = []

    class Broken(logging.Handler):
        def emit(self, record):
            raised.append(record.name.rsplit(".", 1)[1])
            raise OSError("log")

    handler = Broken()
    loggers = [logging.getLogger(n) for n in ("opencrab.stores._prepared_embeddings", "opencrab.pack.prepared_write")]
    levels = [log.level for log in loggers]
    for log in loggers:
        log.setLevel(logging.INFO)
        log.addHandler(handler)
    yield raised
    for log, level in zip(loggers, levels):
        log.setLevel(level)
        log.removeHandler(handler)


def test_a_failed_log_does_not_change_the_result_of_the_write(dep, broken_log):
    from opencrab.pack import prepared_write

    assert dep.mcp("ontology_add_node", **make_node())["stores"]["vector"] == "ok"
    with mock.patch.object(prepared_write, "plan_nodes", side_effect=RuntimeError):
        assert dep.mcp("ontology_add_node", **make_node("n_1"))["stores"]["vector"] == "ok"
    assert dep.node_ids() == {"n-1", "n_1"}
    assert broken_log == ["_prepared_embeddings", "prepared_write", "_prepared_embeddings"]


def test_a_failed_log_does_not_replace_the_error_of_the_write(dep, broken_log):
    with mock.patch.object(dep.builder, "add_node", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        dep.mcp("ontology_add_node", **make_node())
    assert broken_log == ["_prepared_embeddings"]


# --- 저장소마다 커밋하는 배치의 순서(#934) --------------------------------------------------------


@pytest.fixture
def child_of(dep, monkeypatch):
    """fork한 자식이 쓸 배치. 부모의 연결은 쓰지 않는다."""
    def open_again() -> Deployment:
        if dep.mode == "pg":
            dep.env.engine.dispose(close=False)
            return dep
        return Deployment(dep.folder, monkeypatch, "five", new=False)

    return open_again


@pytest.mark.parametrize("dep", ["five", MODES[2]], indirect=True)
@pytest.mark.parametrize("entry", ["mcp", "direct"])
@pytest.mark.parametrize("write", ["node", "source"])
def test_a_process_killed_while_it_embeds_leaves_no_row(dep, child_of, entry, write):
    pid = os.fork()
    if pid == 0:
        try:
            child = child_of()
            child.embedder.before = lambda texts: os.kill(os.getpid(), signal.SIGKILL)
            node = make_node()
            if entry == "mcp" and write == "node":
                child.mcp("ontology_add_node", **node)
            elif entry == "mcp":
                child.mcp("pack_ingest", pack_id=PACK, text="t", source_id="s1", text_as_node=False)
            else:
                with principal_scope(child.principal):
                    if write == "node":
                        child.builder.add_node(node["space"], node["node_type"], node["node_id"], node["properties"],
                                               pack_id=PACK)
                    else:
                        write_source(child.sql, child.hybrid, child.docs, child.vec, graph=child.graph, text="t",
                                     source_id="s1", pack_id=PACK)
        finally:
            os._exit(3)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    for node_id in ("n-1", "s1", f"dataset:{PACK}"):
        assert not dep.graph.get_nodes_by_id(node_id) and not dep.docs.get_node_docs_by_id(node_id)
        assert dep.vec.get_by_id(node_id) is None and dep.docs.get_source(node_id) is None
    assert dep.rows("SELECT count(*) FROM ontology_nodes") == [(0,)]


# --- 표의 규칙 ------------------------------------------------------------------------------------


class _Store:
    available, _dim = True, 1

    def __init__(self, make) -> None:
        self._ef = make

    def prepare_upsert_vectors(self, texts):
        return embeddings.embed(self, texts, self._ef)


def test_a_copy_of_a_store_reads_the_prepared_vectors():
    """PostgreSQL의 판본 쓰기와 포크는 저장소의 사본으로 쓴다."""
    calls = []
    store = _Store(lambda texts: calls.append(texts) or [[1.0]] * len(texts))
    with embeddings.request_scope("test"):
        embeddings.prepare(store, [["a"]])
        assert copy.copy(store).prepare_upsert_vectors(["a"]) == [[1.0]]
    assert calls == [["a"]]


def test_a_store_does_not_read_the_vectors_of_another_store():
    one, two = _Store(lambda t: [[1.0]] * len(t)), _Store(lambda t: [[2.0]] * len(t))
    with embeddings.request_scope("test"):
        embeddings.prepare(one, [["same"]])
        assert two.prepare_upsert_vectors(["same"]) == [[2.0]]
        assert one.prepare_upsert_vectors(["same"]) == [[1.0]]


def test_a_failure_does_not_replace_a_vector():
    results = iter([[[1.0]], ConnectionError("x")])

    def make(texts):
        value = next(results)
        if isinstance(value, Exception):
            raise value
        return value

    store = _Store(make)
    with embeddings.request_scope("test"):
        embeddings.prepare(store, [["a"], ["a", "b"]])
        assert store.prepare_upsert_vectors(["a"]) == [[1.0]]
        with pytest.raises(ConnectionError):
            store.prepare_upsert_vectors(["b"])


def test_repeated_texts_keep_their_places():
    calls = []

    def make(texts):
        calls.append(texts)
        return [[float(len(t))] for t in texts]

    store = _Store(make)
    with embeddings.request_scope("test"):
        assert store.prepare_upsert_vectors(["bb", "a", "bb"]) == [[2.0], [1.0], [2.0]]
    assert calls == [["bb", "a"]]
    assert store.prepare_upsert_vectors(["a", "a"]) == [[1.0], [1.0]] and calls[-1] == ["a", "a"]


@pytest.mark.parametrize("entry", ["node", "edge", "promotion", "pack"])
def test_nul_refuses_only_the_bad_items(five, crabharness, monkeypatch, entry):
    """거부한 항목을 임베딩하지 않는다. 승격도 기본 팩을 만들지 않는다."""
    props = {"title": "제목", "extra": [{"private\x00": "secret"}]}
    node = make_node(properties=props)
    del node["pack_id"]
    edge = dict(from_space="resource", from_id="n-1", relation="cites", to_space="resource", to_id="n-2",
                properties=props)
    if entry == "pack":
        from opencrab.pack.lifecycle import ensure_anchor

        ensure_anchor(five.sql, five.builder, five.graph, five.docs, five.vec, PACK, principal=five.principal)
        five.embedder.calls.clear()
    else:
        five.rows("DELETE FROM packs")
    monkeypatch.setattr(five.vec if entry == "node" else five.graph, "refuses_nul", True, raising=False)
    before = five.rows("SELECT pack_id FROM packs")
    reason = "properties must not contain U+0000: PostgreSQL cannot store it"
    if entry == "pack":
        out = five.mcp("pack_ingest", pack_id=PACK, nodes=[node, dict(node, node_type="Unknown")], edges=[edge])
        assert out["status"] == "partial" and out["retryable"] is False and out["reject_codes"] == ["invalid_item"]
        errors = out["node_errors"] + out["edge_errors"]
        assert len(errors) == 3
    elif entry == "promotion":
        out = five.mcp("harness_promotion_apply", package={**_promotion(), "nodes": [node], "edges": [edge]})
        errors = [e["error"] for e in out["errors"]]
        assert len(errors) == 2
    else:
        out = five.mcp("ontology_add_" + entry, **(node if entry == "node" else edge))
        assert out["valid"] is False
        errors = [out["error"]]
    assert all(reason in error and "private" not in error for error in errors), out
    assert five.rows("SELECT pack_id FROM packs") == before and not five.embedder.calls
    assert not five.node_ids() and not five.docs.get_node_docs_by_id("n-1") and five.vec.get_by_id("n-1") is None


@pytest.mark.parametrize("as_node", [False, True])
def test_vector_nul_does_not_cancel_other_pack_items(five, monkeypatch, as_node):
    """같은 요청의 옳은 노드와 엣지는 저장한다."""
    monkeypatch.setattr(five.vec, "refuses_nul", True, raising=False)
    nodes = _promotion("n-1", "n-2")["nodes"]
    edge = dict(from_space="resource", from_id="n-1", relation="cites", to_space="resource", to_id="n-2")
    out = five.mcp("pack_ingest", pack_id="new-pack", create_if_missing=True, nodes=nodes, edges=[edge],
                   text="private\x00", source_id="s1", text_as_node=as_node)
    assert five.graph.get_nodes_by_id("dataset:new-pack")
    assert out["status"] == "partial" and out["retryable"] is False
    assert out["reject_codes"] == ["invalid_item" if as_node else "invalid_source_input"]
    assert out["added_nodes"] == 2 and out["added_edges"] == 1
    assert not five.graph.get_nodes_by_id("s1") and five.docs.get_source("s1") is None and five.vec.get_by_id("s1") is None
    assert all("private" not in text for texts, _ in five.embedder.calls for text in texts)


@pytest.mark.parametrize("kind", ["node", "edge"])
def test_nul_patch_stops_before_embedding(five, monkeypatch, kind):
    """노드 변경은 벡터 저장소도 본다. 엣지 변경은 그래프만 본다."""
    edge = dict(from_space="resource", from_id="n-1", relation="cites", to_space="resource", to_id="n-2")
    assert five.mcp("pack_ingest", pack_id=PACK, nodes=_promotion("n-1", "n-2")["nodes"], edges=[edge])["status"] == "ok"
    five.embedder.calls.clear()
    monkeypatch.setattr(five.vec if kind == "node" else five.graph, "refuses_nul", True, raising=False)
    key = {"node_id": "n-1"} if kind == "node" else {k: edge[k] for k in ("from_id", "relation", "to_id")}
    before = five.graph.get_node_digest("n-1"), five.graph.get_edge_digest("n-1", "cites", "n-2")
    out = five.mcp("ontology_update_" + kind, **key, set={"title": "private\x00"})
    assert out["error"] == "properties must not contain U+0000: PostgreSQL cannot store it"
    assert not five.embedder.calls
    assert before == (five.graph.get_node_digest("n-1"), five.graph.get_edge_digest("n-1", "cites", "n-2"))
