"""팩을 만들고 채우고 복사하는 입구가 임베딩을 write.lock 앞에서 끝낸다(#331).

팩 id, 앵커, 파생 id는 저장된 상태가 정한다. 준비 단계가 그 결정을 미리 읽는다. 빗나가면 잠금 안에서 다시
정하고, 저장 결과는 같다.
"""

from __future__ import annotations

import logging

import pytest

from opencrab.auth import create_user, principal_scope
from opencrab.mcp.tools import ToolArgumentError
from opencrab.pack import ownership
from opencrab.pack.lifecycle import repair_missing_anchors
from opencrab.pack.ownership import begin_pack_creation, create_pack, get_pack
from tests._version_env import PACK
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment, make_node

MODES = ("five", "single", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")))
NODES = [{k: v for k, v in make_node(n).items() if k != "pack_id"} for n in ("n-1", "n_2")]
CREATE = {"title": "Pack 331", "pack_id": "p331", "nodes": NODES, "text": "one text"}


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="opencrab.stores._prepared_embeddings")
    built = Deployment(tmp_path / "store", monkeypatch, request.param)
    yield built
    built.close()


@pytest.fixture
def anchored(dep):
    """앵커가 있는 팩. 적재가 앵커를 다시 만들지 않는다."""
    with principal_scope(dep.principal):
        dep.builder.add_node("resource", "Dataset", f"dataset:{PACK}", {"title": "t"}, pack_id=PACK)
    dep.embedder.calls.clear()
    return dep


def _stored_text(dep, node_id: str) -> str:
    row = dep.vec.get_by_id(node_id)
    assert row is not None, node_id
    return row["document"]


def _reasons(caplog) -> list[str]:
    return [r.getMessage().split("under_lock=")[1] for r in caplog.records if "write embeddings" in r.getMessage()]


# --- 새 팩 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("text_as_node", [True, False])
def test_pack_create_embeds_outside_the_lock(dep, text_as_node):
    out = dep.mcp("pack_create", **CREATE, text_as_node=text_as_node)
    assert (out["status"], out["pack_id"]) == ("ok", "p331"), out
    dep.embedder.assert_outside(4)
    assert _stored_text(dep, "dataset:p331") == dep.embedder.calls[0][0][0]
    assert _stored_text(dep, out["evidence_node"]) == dep.embedder.calls[3][0][0]


@pytest.mark.parametrize("holder", ["row", "content"])
def test_pack_create_with_a_taken_id_embeds_outside_the_lock(dep, holder):
    """접미사가 붙은 id를 준비 단계가 뽑고 예약이 같은 id를 쓴다."""
    if holder == "row":
        create_pack(dep.sql, create_user(dep.sql, "other"), "p331")
    else:
        create_pack(dep.sql, dep.user_id, "p331")
        with principal_scope(dep.principal):
            dep.builder.add_node("resource", "Document", "stray", {"title": "t"}, pack_id="p331")
        dep.rows("DELETE FROM packs WHERE pack_id = 'p331'")
        dep.embedder.calls.clear()
    out = dep.mcp("pack_create", **CREATE)
    assert out["status"] == "ok" and out["pack_id"].startswith("p331-"), out
    dep.embedder.assert_outside(4)
    assert out["pack_id"] in _stored_text(dep, out["evidence_node"])


def test_an_id_taken_while_the_request_embeds_is_not_used(dep, caplog):
    """준비한 id를 다른 쓰기가 먼저 차지했다. 다음 후보로 저장하고 잠금 안에서 임베딩한 이유를 남긴다."""
    other = create_user(dep.sql, "other")

    def take(texts):
        dep.embedder.before = lambda texts: None
        create_pack(dep.sql, other, "p331")

    dep.embedder.before = take
    out = dep.mcp("pack_create", **CREATE)
    assert out["status"] == "ok" and out["pack_id"].startswith("p331-"), out
    assert get_pack(dep.sql, "p331")["owner_id"] == other
    assert f"pack id {out['pack_id']} " in _stored_text(dep, f"dataset:{out['pack_id']}")
    under_lock = [texts for texts, held in dep.embedder.calls if held]
    assert under_lock and _reasons(caplog) == [f"{len(under_lock)} reasons=state_changed:{len(under_lock)}"]


@pytest.mark.parametrize("dep", ["five", "single"], indirect=True)
def test_a_continued_creation_embeds_outside_the_lock(dep):
    """이어갈 팩의 앵커는 요청의 제목이 아니라 저장된 제목으로 만든다."""
    begin_pack_creation(dep.sql, dep.user_id, "p331", "stored title", "stored description")
    out = dep.mcp("pack_ingest", pack_id="p331", nodes=NODES, create_if_missing=True, create_title="other title")
    assert out["status"] == "ok" and out["resumed"] is True, out
    dep.embedder.assert_outside(3)
    assert "stored title" in _stored_text(dep, "dataset:p331")


@pytest.mark.parametrize("dep", ["five", "single"], indirect=True)
def test_a_continued_creation_with_a_suffix_embeds_outside_the_lock(dep):
    create_pack(dep.sql, create_user(dep.sql, "other"), "p331")
    first = begin_pack_creation(dep.sql, dep.user_id, "p331", CREATE["title"], "")
    out = dep.mcp("pack_create", **CREATE)
    assert out["resumed"] is True and out["pack_id"] == first
    dep.embedder.assert_outside(4)


def test_create_if_missing_embeds_outside_the_lock(dep):
    request = {"pack_id": "p331", "nodes": NODES, "text": "one text", "create_if_missing": True}
    out = dep.mcp("pack_ingest", **request)
    assert out["status"] == "ok" and out["created"] is True, out
    dep.embedder.assert_outside(4)


@pytest.mark.parametrize("request_change", [
    {"pack_id": "held"}, {"pack_id": "bad id"}, {"create_if_missing": False}, {"nodes": None, "text": None},
])
def test_a_refused_creation_does_not_embed(dep, request_change):
    create_pack(dep.sql, create_user(dep.sql, "other"), "held")
    request = {"pack_id": "p331", "nodes": NODES, "text": "t", "create_if_missing": True, **request_change}
    assert "pack not found" in dep.mcp("pack_ingest", **request)["error"]
    assert dep.embedder.calls == []


@pytest.mark.parametrize("change", [{"pack_id": ""}, {"pack_id": "bad id"}])
def test_a_refused_pack_create_does_not_embed(dep, change):
    assert "error" in dep.mcp("pack_create", **{**CREATE, **change})
    assert dep.embedder.calls == []


def test_an_item_that_is_not_an_object_does_not_embed(dep):
    with pytest.raises(ToolArgumentError, match="'nodes' item 1 must be object"):
        dep.mcp("pack_create", **{**CREATE, "nodes": [*NODES[:1], "bad"]})
    assert dep.embedder.calls == []


# --- 있는 팩에 적재 --------------------------------------------------------------------------------


@pytest.mark.parametrize("text_as_node", [True, False])
def test_pack_ingest_embeds_outside_the_lock(anchored, text_as_node):
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=NODES, text="one text", title="T", text_as_node=text_as_node)
    assert out["status"] == "ok" and out["added_nodes"] == 3, out
    anchored.embedder.assert_outside(3)
    assert _stored_text(anchored, out["evidence_node"]) == anchored.embedder.calls[2][0][0]


def test_only_the_items_that_the_write_accepts_are_embedded(anchored):
    bad = [
        {**NODES[0], "node_type": "NoSuchType"}, {**NODES[0], "node_id": "ver:x"}, {**NODES[0], "properties": ["x"]},
    ]
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=[*bad, NODES[1]])
    assert out["added_nodes"] == 1 and len(out["node_errors"]) == 3, out
    anchored.embedder.assert_outside(1)


def test_a_lost_anchor_is_embedded_outside_the_lock(dep):
    assert dep.mcp("pack_ingest", pack_id=PACK, nodes=NODES)["status"] == "ok"
    dep.embedder.assert_outside(3)
    assert _stored_text(dep, f"dataset:{PACK}") == dep.embedder.calls[0][0][0]


def test_the_repair_command_embeds_a_lost_anchor_outside_the_lock(dep):
    report = repair_missing_anchors(
        dep.sql, dep.graph, dep.docs, dep.vec, builder=dep.builder, pack_ids=[PACK], apply=True,
        data_dir=str(dep.folder),
    )
    assert report["counts"]["created"] == 1, report
    dep.embedder.assert_outside(1)


def test_a_text_whose_source_id_is_taken_embeds_only_the_id_that_it_gets(anchored):
    """원문 id, 첫 파생 id, 둘째 파생 id의 순서다. 거부될 자리의 글은 임베딩하지 않는다."""
    got = []
    for text in ("first", "second", "third"):
        anchored.embedder.calls.clear()
        out = anchored.mcp("pack_ingest", pack_id=PACK, text=text, source_id="s1")
        assert out["status"] == "ok", out
        anchored.embedder.assert_outside(1)
        assert _stored_text(anchored, out["evidence_node"]) == anchored.embedder.calls[0][0][0]
        got.append(out["evidence_node"])
    assert got[:2] == ["s1", "s1#text"] and got[2].startswith("s1#text-")


@pytest.mark.parametrize("log", [False, True])
def test_a_stored_text_with_another_title_embeds_the_text_of_its_node(anchored, log):
    """그 노드를 저장된 속성 그대로 다시 쓴다. 새 파생 id의 글을 임베딩하지 않는다(#1152)."""
    nodes = [{"space": "evidence", "node_type": "LogEntry", "node_id": "s1", "properties": {"title": "log"}}] * log
    for text in ("first", "second", "third"):
        anchored.mcp("pack_ingest", pack_id=PACK, nodes=nodes, text=text, source_id="s1", title="t1")
    for text in ("first", "second", "third"):
        anchored.embedder.calls.clear()
        out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=nodes, text=text, source_id="s1", title="t2")
        assert out["status"] == "ok" and out["added_nodes"] == len(nodes), out
        anchored.embedder.assert_outside(1 + len(nodes))
        assert anchored.embedder.calls[-1][0] == [_stored_text(anchored, out["evidence_node"])]


def test_a_node_of_the_same_request_takes_the_source_id(anchored):
    log = {"space": "evidence", "node_type": "LogEntry", "node_id": "s1", "properties": {"title": "log"}}
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=[log], text="a text", source_id="s1")
    assert out["evidence_node"] == "s1#text", out
    anchored.embedder.assert_outside(2)


def test_a_text_that_no_id_can_hold_is_not_embedded(anchored):
    assert anchored.mcp("pack_ingest", pack_id=PACK, nodes=[NODES[0]])["status"] == "ok"
    anchored.embedder.calls.clear()
    out = anchored.mcp("pack_ingest", pack_id=PACK, text="a text", source_id="n-1")
    assert out["text_ingested"] is False and anchored.embedder.calls == []
    again = {**NODES[1], "node_id": "s1"}
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=[again], text="a text", source_id="s1")
    assert out["text_ingested"] is False
    anchored.embedder.assert_outside(1)


def test_a_source_id_taken_while_the_request_embeds_moves_the_text(anchored, caplog):
    def take(texts):
        anchored.embedder.before = lambda texts: None
        with principal_scope(anchored.principal):
            anchored.builder.add_node("evidence", "TextUnit", "s1", {"text": "other"}, pack_id=PACK)

    anchored.embedder.before = take
    out = anchored.mcp("pack_ingest", pack_id=PACK, text="a text", source_id="s1")
    assert out["evidence_node"] == "s1#text", out
    assert "a text" in _stored_text(anchored, "s1#text")
    assert _reasons(caplog)[-1] == "1 reasons=state_changed:1"


@pytest.mark.parametrize("dep", ["single"], indirect=True)
def test_a_pack_recreated_during_embedding_refuses_the_whole_ingest(dep):
    dep.embedder.before = lambda texts: dep.recreate_pack()
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=NODES, text="one text", source_id="s1")
    assert out["error"] == "pack_write_rejected" and dep.node_ids() == set()
    assert not dep.graph.get_nodes_by_id(f"dataset:{PACK}")


@pytest.mark.parametrize("dep", ["single"], indirect=True)
@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize("state", ["ready", "creating"])
def test_a_create_if_missing_request_does_not_bring_a_deleted_pack_back(dep, state, back):
    """임베딩하는 동안 팩이 지워지거나 다시 만들어졌다. 있던 팩에 보낸 요청이 새 팩에 들어가지 않는다."""
    if state == "ready":
        create_pack(dep.sql, dep.user_id, "p331")
    else:
        begin_pack_creation(dep.sql, dep.user_id, "p331", "p331", "")

    def change(texts):
        dep.embedder.before = lambda texts: None
        if back:
            dep.recreate_pack("p331")
        else:
            dep.rows("DELETE FROM packs WHERE pack_id = 'p331'")

    dep.embedder.before = change
    request = {"pack_id": "p331", "nodes": NODES, "create_if_missing": True}
    assert dep.mcp("pack_ingest", **request)["error"] == "pack_write_rejected"
    assert dep.node_ids() == set() and (get_pack(dep.sql, "p331") is not None) is back
    assert dep.mcp("pack_ingest", **request)["status"] == "ok"


def test_request_nodes_are_compared_as_the_graph_stores_them(anchored):
    """근거 글과 같은 내용의 노드가 요청에 함께 있다. 그래프는 둘을 같은 노드로 보므로 파생 id를 쓰지 않는다."""
    same = {"space": "evidence", "node_type": "TextUnit", "node_id": "s1",
            "properties": {"id": "s1", "text": "hello", "source": "pack_ingest"}}
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=[same], text="hello", source_id="s1")
    assert out["evidence_node"] == "s1", out
    anchored.embedder.assert_outside(2)


def test_the_second_of_two_different_nodes_with_one_id_is_not_embedded(anchored):
    other = {**NODES[0], "properties": {"title": "another title"}}
    out = anchored.mcp("pack_ingest", pack_id=PACK, nodes=[NODES[0], other])
    assert out["added_nodes"] == 1 and len(out["node_errors"]) == 1, out
    anchored.embedder.assert_outside(1)


# --- 포크 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("taken", "texts"), [(False, {"title": "copy"}), (True, {"title": "copy"}), (False, {})])
def test_pack_fork_embeds_its_anchor_outside_the_lock(anchored, taken, texts):
    assert anchored.mcp("pack_ingest", pack_id=PACK, nodes=NODES)["status"] == "ok"
    if taken:
        create_pack(anchored.sql, create_user(anchored.sql, "other"), f"{PACK}-fork")
    anchored.embedder.calls.clear()
    out = anchored.mcp("pack_fork", pack_id=PACK, **texts)
    assert out["status"] == "ok" and (out["pack_id"] == f"{PACK}-fork") is not taken, out
    anchored.embedder.assert_outside(1)
    assert _stored_text(anchored, f"dataset:{out['pack_id']}") == anchored.embedder.calls[0][0][0]


@pytest.mark.parametrize("change", [{"pack_id": "no-such-pack"}, {"new_pack_id": ""}, {"new_pack_id": "bad id"}])
def test_a_refused_fork_does_not_embed(anchored, change):
    assert "error" in anchored.mcp("pack_fork", **{"pack_id": PACK, **change})
    assert anchored.embedder.calls == []


# --- 후보 id의 규칙 --------------------------------------------------------------------------------


def test_candidates_are_the_same_inside_one_request_only():
    def draw():
        return list(ownership._pack_id_candidates("p"))

    with ownership.same_pack_id_candidates():
        first = draw()
        assert draw() == first
    with ownership.same_pack_id_candidates():
        assert draw() != first
    assert draw() != draw()
