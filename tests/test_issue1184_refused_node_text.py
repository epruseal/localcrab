"""문법이 거부한 노드의 id를 같은 요청의 본문이 차지하지 않는다(#1184).

읽지 못한 ``promoted`` 주장은 재시도이고, 포크의 이름은 받은 그대로 저장하거나 거부한다. 실제 저장소와 공개
입구(``dispatch_tool``)를 쓴다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

from unittest import mock

import pytest

from opencrab.auth import principal_scope
from opencrab.mcp.tools import pack
from opencrab.pack import ownership
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET
from opencrab.pack.ownership import anchor_node_id
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import (  # noqa: F401 -- the fixtures
    _foreign,
    dep,
    final,
    ingest,
    one,
    stored,
    topic,
)

ID, TEXT = "s-1184", "세션의 글"
SENT = {"text": TEXT, "source_id": ID, "title": "세션"}
LOG = {"space": "evidence", "node_type": "LogEntry", "node_id": ID, "properties": {"title": "기록"}}
CLAIM = {"space": "claim", "node_type": "Claim", "node_id": ID, "properties": {"statement": "밸브는 닫혀 있다"}}
REFUSED = {
    "type": ({**LOG, "node_type": "SessionLog"}, LOG),
    "property": ({**CLAIM, "properties": {"name": "이름뿐"}}, CLAIM),
    "promoted": ({**CLAIM, "properties": {**CLAIM["properties"], "status": "promoted"}}, CLAIM),
}


NEEDED = "needs the id; correct the node, and send the text with a source_id that no node has"


def nodes_of(dep):  # noqa: F811
    return {row["props"]["id"] for row in dep.graph.export_nodes_scoped([PACK], 100)} - {anchor_node_id(PACK)}


def embedded(dep):  # noqa: F811
    return any(TEXT in text for texts, _held in dep.embedder.calls for text in texts)


@pytest.mark.parametrize("name", REFUSED)
def test_the_text_leaves_the_id_to_the_corrected_node(dep, name):  # noqa: F811
    wrong, right = REFUSED[name]
    for _ in range(2):  # 다시 보내도 겹쳐 쌓이지 않는다.
        answer = ingest(dep, nodes=[wrong], **SENT)
        final(answer, "grammar_rejected")
        assert len(answer["node_errors"]) == 1 and (answer["text_ingested"], answer["evidence_node"]) == (True, f"{ID}#text")
        assert stored(dep, ID) is None and nodes_of(dep) == {f"{ID}#text"}
    kept = stored(dep, f"{ID}#text")
    assert (kept["text"], kept["title"], kept["source_id"]) == (TEXT, "세션", ID)
    answer = ingest(dep, nodes=[right], **SENT)
    assert answer["status"] == "ok" and (answer["text_ingested"], answer["evidence_node"]) == (True, f"{ID}#text"), answer
    assert stored(dep, ID)["node_type"] == right["node_type"] and nodes_of(dep) == {ID, f"{ID}#text"}


def test_another_text_goes_to_the_second_place(one):  # noqa: F811
    wrong, right = REFUSED["type"]
    ingest(one, nodes=[wrong], **SENT)
    second = ingest(one, nodes=[wrong], **{**SENT, "text": "이어진 글"})["evidence_node"]
    assert second.startswith(f"{ID}#text-") and stored(one, second)["text"] == "이어진 글"
    assert ingest(one, nodes=[right], **{**SENT, "text": "이어진 글"})["evidence_node"] == second
    assert nodes_of(one) == {ID, f"{ID}#text", second}


@pytest.mark.parametrize("name", REFUSED)
def test_a_source_waits_for_the_correction(dep, name):  # noqa: F811
    wrong, _right = REFUSED[name]
    answer = ingest(dep, nodes=[wrong, topic("a")], text_as_node=False, **SENT)
    final(answer, "grammar_rejected")
    assert answer["node_errors"][1].endswith(NEEDED)
    assert (answer["text_ingested"], answer["evidence_node"], dep.docs.get_source(ID)) == (False, None, None)
    assert nodes_of(dep) == {"a"} and not embedded(dep)


@pytest.mark.parametrize("as_node", [True, False])
def test_an_id_that_a_node_has_already(one, as_node):  # noqa: F811
    """이 변경 전에 본문이 차지한 id다. 전과 같이 답한다."""
    ingest(one, text_as_node=as_node, **SENT)
    for text, place in ((TEXT, ID), ("고친 글", f"{ID}#text" if as_node else ID)):
        answer = ingest(one, nodes=[REFUSED["type"][0]], text_as_node=as_node, **{**SENT, "text": text})
        final(answer, "grammar_rejected")
        assert answer["evidence_node"] == place and stored(one, place)["text"] == text


@pytest.mark.parametrize("as_node", [True, False])
def test_an_id_of_another_node(dep, as_node):  # noqa: F811
    _foreign(dep, topic("theirs"))
    ingest(dep, nodes=[topic("mine")])
    for node_id, code in (("theirs", "foreign_pack_identity"), ("mine", "node_identity_conflict")):
        wrong = {**topic(node_id), "node_type": "NoSuchType"}
        final(ingest(dep, nodes=[wrong], **{**SENT, "source_id": node_id}, text_as_node=as_node), "grammar_rejected", code)
        assert stored(dep, node_id)["node_type"] == "Topic" and stored(dep, f"{node_id}#text") is None


@pytest.mark.parametrize("as_node", [True, False])
def test_an_id_that_cannot_be_read_is_a_retry(one, monkeypatch, as_node):  # noqa: F811
    real = one.graph.get_nodes_by_id
    with monkeypatch.context() as m:
        m.setattr(one.graph, "get_nodes_by_id", mock.Mock(side_effect=RuntimeError("down")))
        answer = ingest(one, nodes=[REFUSED["type"][0]], text_as_node=as_node, **SENT)
    assert answer["retryable"] is True and "reject_codes" not in answer
    assert answer["text_ingested"] is False and real(ID) == real(f"{ID}#text") == []
    # 노드를 볼 때만 읽지 못하고 본문을 쓸 때는 읽힌다. 본문이 id를 차지하면 안 된다.
    monkeypatch.setattr(pack, "_id_is_free", lambda *_: None)
    answer = ingest(one, nodes=[REFUSED["type"][0]], text_as_node=as_node, **SENT)
    assert answer["retryable"] is True and real(ID) == real(f"{ID}#text") == []
    if as_node:  # 그 id는 비어 있고 파생 자리를 읽지 못한다.
        monkeypatch.setattr(pack, "_id_is_free", lambda *_: True)
        monkeypatch.setattr(pack, "_same_text_node", mock.Mock(side_effect=pack._TextUnreadableError(ID)))
        answer = ingest(one, nodes=[REFUSED["type"][0]], **SENT)
        assert answer["retryable"] is True and answer["node_errors"][1].endswith("could not be read; resend the request")


def test_an_id_too_long_for_a_place_next_to_it(one):  # noqa: F811
    long_id = "s" * SOURCE_NODE_ID_BUDGET
    wrong = {**REFUSED["type"][0], "node_id": long_id}
    answer = ingest(one, nodes=[wrong], **{**SENT, "source_id": long_id})
    final(answer, "grammar_rejected")
    assert answer["node_errors"][1].endswith(NEEDED) and answer["text_ingested"] is False and nodes_of(one) == set()
    assert ingest(one, nodes=[{**LOG, "node_id": long_id}])["status"] == "ok"


def test_the_longest_id_of_a_source_node(one):  # noqa: F811
    long_id = "s" * SOURCE_NODE_ID_BUDGET
    answer = ingest(one, nodes=[{**REFUSED["type"][0], "node_id": long_id}], text=TEXT, source_id=long_id, text_as_node=False)
    assert answer["node_errors"][1].endswith(NEEDED) and one.docs.get_source(long_id) is None


def test_a_source_that_makes_no_node_is_stored(one):  # noqa: F811
    """이 길이의 id로 보낸 원문은 노드를 만들지 않으므로 노드의 id를 차지하지 않는다."""
    long_id = "s" * (SOURCE_NODE_ID_BUDGET + 1)
    for text in ("옛 글", TEXT):
        sent = {"text": text, "source_id": long_id, "text_as_node": False}
        final(ingest(one, nodes=[{**REFUSED["type"][0], "node_id": long_id}], **sent), "grammar_rejected")
        assert one.docs.get_source(long_id)["text"] == text and nodes_of(one) == set()


@pytest.mark.parametrize("first", [LOG, REFUSED["type"][0]])
def test_the_text_leaves_the_derived_id_too(one, first):  # noqa: F811
    """본문이 갈 ``<id>#text``를 같은 요청의 다른 노드가 쓰려고 했다."""
    second = {**LOG, "node_id": f"{ID}#text"}
    place = ingest(one, nodes=[first, {**second, "node_type": "NoSuchType"}], **SENT)["evidence_node"]
    assert place.startswith(f"{ID}#text-") and stored(one, place)["text"] == TEXT
    answer = ingest(one, nodes=[LOG, second], **SENT)
    assert answer["status"] == "ok" and answer["evidence_node"] == place and nodes_of(one) == {ID, f"{ID}#text", place}


def test_a_node_that_waits_for_a_resend_keeps_the_derived_id(one, monkeypatch):  # noqa: F811
    second = {**LOG, "node_id": f"{ID}#text"}
    real = one.builder.add_node

    def fail_once(*args, **kw):
        if kw.get("node_id") == second["node_id"]:
            raise RuntimeError("down")
        return real(*args, **kw)

    with monkeypatch.context() as m:
        m.setattr(one.builder, "add_node", fail_once)
        answer = ingest(one, nodes=[LOG, second], **SENT)
    assert answer["retryable"] is True and answer["evidence_node"].startswith(f"{ID}#text-")
    assert ingest(one, nodes=[LOG, second], **SENT)["status"] == "ok" and stored(one, f"{ID}#text")["node_type"] == "LogEntry"


@pytest.mark.parametrize("nodes", [[REFUSED["type"][0]], [LOG, {**LOG, "node_id": f"{ID}#text", "node_type": "NoSuchType"}]])
def test_a_derived_id_of_another_pack_refuses_the_text(dep, nodes):  # noqa: F811
    _foreign(dep, topic(f"{ID}#text"))
    answer = ingest(dep, nodes=nodes, **SENT)
    final(answer, "derived_id_conflict", "grammar_rejected")
    assert (answer["text_ingested"], answer["evidence_node"]) == (False, None)
    told = f"{ID}: identity is already attributed to a different pack"
    if nodes[0] != LOG:  # 노드가 거부돼 id가 비어 있다. 다른 팩이 쓰는 id와 할 일을 알린다.
        told += f" (derived id '{ID}#text'); " + NEEDED.partition("; ")[2]
    assert answer["node_errors"][1] == told


@pytest.mark.parametrize("earlier", [0, 1])  # 임베딩을 준비할 때의 읽기와 쓸 때의 읽기
def test_an_owner_that_cannot_be_read_leaves_the_id_to_the_node(one, monkeypatch, earlier):  # noqa: F811
    second = {**LOG, "node_id": f"{ID}#text"}
    real, left = one.graph.get_node, [False] * earlier + [True]

    def fail_once(node_type, node_id, *args, **kw):
        if (node_type, node_id) == ("TextUnit", second["node_id"]) and left:
            if left.pop(0):
                raise RuntimeError("down")
        return real(node_type, node_id, *args, **kw)

    monkeypatch.setattr(one.graph, "get_node", fail_once)
    answer = ingest(one, nodes=[LOG, {**second, "node_type": "NoSuchType"}], **SENT)
    assert not left and answer["evidence_node"].startswith(f"{ID}#text-")
    assert ingest(one, nodes=[LOG, second], **SENT)["status"] == "ok"


def test_a_fork_keeps_the_source_of_the_text(dep):  # noqa: F811
    """거부된 노드는 팩에 없으므로 포크의 id 매핑에도 없다."""
    ingest(dep, nodes=[REFUSED["type"][0]], **SENT)
    others = [
        {**LOG, "node_id": "x", "properties": {"source_id": ID}},
        {**LOG, "node_id": "other#text", "properties": {"source_id": "other"}},  # 본문이 아니다.
        {**LOG, "node_id": "dest#text", "node_type": "TextUnit", "properties": {"text": "글", "source_id": PACK}},
    ]
    assert ingest(dep, nodes=others)["status"] == "ok"
    made = dep.mcp("pack_fork", pack_id=PACK, new_pack_id="dest")
    assert made["status"] == "ok", made
    copies = {row["props"]["id"]: row["props"] for row in dep.graph.export_nodes_scoped(["dest"], 100)}
    [text_id] = [key for key in copies if key.startswith(f"{ID}#text")]
    salt = text_id.removeprefix(f"{ID}#text")
    expected = {text_id: f"{ID}{salt}", f"x{salt}": ID, f"other#text{salt}": "other", f"dest#text{salt}": "dest"}
    assert {key: copies[key]["source_id"] for key in expected} == expected
    assert not any("source_id" in row["metadata"] for row in dep.vec.export_pack_vectors("dest"))  # 벡터에는 이 속성이 없다.
    right = {**LOG, "node_id": f"{ID}{salt}"}
    answer = dep.mcp("pack_ingest", pack_id="dest", nodes=[right], **{**SENT, "source_id": f"{ID}{salt}"})
    assert answer["status"] == "ok" and answer["evidence_node"] == text_id


def test_no_place_is_left_for_the_text(one):  # noqa: F811
    """첫 자리는 노드의 것이고 둘째 자리는 만들 수 없는 길이다."""
    long_id = "s" * (SOURCE_NODE_ID_BUDGET - len("#text"))
    nodes = [{**REFUSED["type"][0], "node_id": key} for key in (long_id, f"{long_id}#text")]
    answer = ingest(one, nodes=nodes, **{**SENT, "source_id": long_id})
    final(answer, "grammar_rejected")
    assert answer["node_errors"][2].endswith(NEEDED) and nodes_of(one) == set() and not embedded(one)


def test_another_item_that_is_stored_decides(one):  # noqa: F811
    wrong, right = REFUSED["type"]
    answer = ingest(one, nodes=[wrong, right], text_as_node=False, **SENT)
    final(answer, "grammar_rejected")
    assert answer["evidence_node"] == f"{ID}#text" and stored(one, ID)["node_type"] == "LogEntry"
    answer = ingest(one, nodes=[right, wrong], **SENT)
    assert answer["evidence_node"] == f"{ID}#text" and stored(one, ID)["node_type"] == "LogEntry"


@pytest.mark.parametrize("name", REFUSED)
def test_the_embeddings_are_made_before_the_lock(one, name):  # noqa: F811
    wrong, right = REFUSED[name]
    for node in (wrong, right):
        one.embedder.calls.clear()
        ingest(one, nodes=[node], **SENT)
        assert one.embedder.calls and not any(held for _texts, held in one.embedder.calls), one.embedder.calls


def test_a_text_that_is_not_next_to_the_node_is_refused_as_before(one):  # noqa: F811
    ingest(one, nodes=[CLAIM])
    answer = ingest(one, **SENT)
    final(answer, "node_identity_conflict")
    assert stored(one, f"{ID}#text") is None


def test_an_unfinished_pack_continues_only_with_its_own_text(one, monkeypatch):  # noqa: F811
    """거부된 노드의 본문도 이 요청의 것이다. 다른 요청이 파생 id를 자기 id로 쓴 본문은 아니다."""
    def make(pack_id, **sent):
        return one.mcp("pack_ingest", pack_id=pack_id, create_if_missing=True, text=TEXT, **sent)

    wrong = REFUSED["type"][0]
    with monkeypatch.context() as m:
        m.setattr(ownership, "mark_pack_ready", mock.Mock(side_effect=RuntimeError("down")))
        assert "error" in make("own", nodes=[wrong], source_id=ID)
        assert "error" in make("near", source_id="n-1184#text")
    assert make("own", nodes=[wrong], source_id=ID)["evidence_node"] == f"{ID}#text"
    refused = make("near", nodes=[{**wrong, "node_id": "n-1184"}], source_id="n-1184")
    assert "error" in refused and "evidence_node" not in refused


# --- 읽지 못한 주장 --------------------------------------------------------------------------


def test_a_stored_promoted_claim_that_cannot_be_read_is_a_retry(dep, monkeypatch):  # noqa: F811
    promoted = REFUSED["promoted"][0]
    with principal_scope(dep.principal):  # 적재기가 쓴 것처럼 넣는다.
        assert dep.builder.add_node(**promoted, pack_id=PACK, origin="server")["stores"]["graph"] == "ok"
    sent = {"nodes": [promoted]}
    with monkeypatch.context() as m:
        m.setattr(dep.graph, "get_node_by_id_scoped", mock.Mock(side_effect=RuntimeError("down")))
        answer = ingest(dep, **sent)
        assert answer["retryable"] is True and "reject_codes" not in answer and answer["added_nodes"] == 0
        assert "grammar" not in answer["node_errors"][0] and "cannot be promoted" not in answer["node_errors"][0]
    assert ingest(dep, **sent)["status"] == "ok"


# --- 포크의 이름 ------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["title", "description", "new_pack_id"])
def test_a_fork_refuses_a_name_that_it_cannot_store(one, name):  # noqa: F811
    ingest(one, nodes=[topic("a")])
    before = one.rows("SELECT pack_id FROM packs")
    one.embedder.calls.clear()
    answer = one.mcp("pack_fork", pack_id=PACK, **{name: "이름\ud800"})
    assert answer == {"error": f"{name}: must not contain a lone surrogate code point"}
    assert one.rows("SELECT pack_id FROM packs") == before and one.embedder.calls == []
    made = one.mcp("pack_fork", pack_id=PACK, title="새 이름", description="")
    assert made["status"] == "ok"


# --- 원문 쓰기가 바꾼 노드 -----------------------------------------------------------------------


def test_a_source_that_replaces_the_text_of_the_refused_node(one):  # noqa: F811
    """재시도 표가 적는 예외다. 저장된 결과는 옳고, 같은 요청을 다시 보내면 성공한다."""
    ingest(one, text_as_node=False, text="옛 글", source_id=ID)
    node = {"space": "evidence", "node_type": "TextUnit", "node_id": ID, "properties": {"text": "새 글", "source": "pack_ingest"}}
    sent = {"nodes": [node], "text": "새 글", "source_id": ID, "text_as_node": False}
    final(ingest(one, **sent), "node_identity_conflict")
    assert stored(one, ID)["text"] == "새 글"
    assert ingest(one, **sent)["status"] == "ok"
