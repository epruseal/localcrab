"""자동 id는 제목과 본문을 구분한다. 한 요청의 노드와 본문을 모두 지킨다."""

import hashlib
from unittest.mock import patch

import pytest

from opencrab.mcp.tools import pack
from opencrab.pack.fork_remap import own_text_id, own_text_root
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import dep, ingest, one, stored  # noqa: F401


def test_title_boundary(dep):  # noqa: F811
    plain = "등대점검 기록"
    original = own_text_id(PACK, hashlib.sha1(plain.encode()).hexdigest())
    for _ in range(2):
        assert ingest(dep, text=plain, text_as_node=False)["evidence_node"] == original
        other = ingest(dep, title="등대", text="점검 기록", text_as_node=False)["evidence_node"]
        assert other != original and own_text_root(other, PACK)
    assert len(dep.docs.list_sources_scoped([PACK], 3)) == 2
    assert pack._text_source_id(PACK, None, '["등대","점검 기록"]') != other
    for word, expected in (("등대점검", original), ("점검", other)):
        assert expected in {r["source_id"] for r in dep.docs.keyword_search(word, pack_ids=[PACK])}


@pytest.mark.parametrize("as_node", [True, False])
def test_legacy_title_and_text_must_match(one, as_node):  # noqa: F811
    old = own_text_id(PACK, hashlib.sha1(b"abacus").hexdigest())
    args = dict(title="ab", text="acus", text_as_node=as_node)
    ingest(one, source_id=old, **args)
    assert ingest(one, **args)["evidence_node"] == old
    other = ingest(one, title="a", text="bacus", text_as_node=as_node)["evidence_node"]
    assert other != old and "#text" not in other and stored(one, old)["text"] == "acus"


def test_two_titled_texts_with_the_same_letters(dep):  # noqa: F811
    first = ingest(dep, title="ab", text="acus", text_as_node=False)["evidence_node"]
    second = ingest(dep, title="a", text="bacus", text_as_node=False)["evidence_node"]
    assert first != second
    assert {r["source_id"]: r["text"] for r in dep.docs.list_sources_scoped([PACK], 3)} == {
        first: "acus", second: "bacus"}


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("again", [True, False])
def test_legacy_text_beside_a_node_is_not_stored_twice(dep, again, as_node):  # noqa: F811
    """옛 id를 노드가 차지해 앞 판이 파생 id에 둔 글도, 다시 보내면 그 자리를 쓴다."""
    old = own_text_id(PACK, hashlib.sha1(b"abacus").hexdigest())
    node = {"space": "evidence", "node_type": "TextUnit", "node_id": old, "properties": {"text": "buttercup"}}
    ingest(dep, nodes=[node])
    first = ingest(dep, source_id=old, title="ab", text="acus")["evidence_node"]
    assert first and first != old and first.startswith(old)
    answer = ingest(dep, nodes=[node] if again else None, title="ab", text="acus", text_as_node=as_node)
    assert answer["status"] == "ok" and answer["evidence_node"] == first
    assert stored(dep, old)["text"] == "buttercup"
    nodes = {r["props"]["id"] for r in dep.graph.export_nodes_scoped([PACK], 9) if r["props"].get("text") == "acus"}
    sources = {r["source_id"] for r in dep.docs.list_sources_scoped([PACK], 9) if r["text"] == "acus"}
    assert nodes | sources == {first}


@pytest.mark.parametrize(("title", "text"), [("other", "acus"), ("ab", "other")])
def test_legacy_id_with_one_different_field(one, title, text):  # noqa: F811
    old = own_text_id(PACK, hashlib.sha1(b"abacus").hexdigest())
    ingest(one, source_id=old, title=title, text=text, text_as_node=False)
    answer = ingest(one, title="ab", text="acus", text_as_node=False)
    assert answer["evidence_node"] != old
    assert stored(one, old)["title"] == title and stored(one, old)["text"] == text


@pytest.mark.parametrize("as_node", [True, False])
def test_resume_legacy_creation(one, as_node):  # noqa: F811
    old = own_text_id("reed", hashlib.sha1(b"abacus").hexdigest())
    args = dict(pack_id="reed", title="ab", text="acus", text_as_node=as_node)
    with patch.object(pack, "_text_source_id", return_value=old), patch.object(
        pack, "_promote_loaded_pack", return_value={"error": "stop"}
    ):
        one.mcp("pack_create", **args)
    assert stored(one, old)["text"] == "acus"
    result = one.mcp("pack_create", **args)
    assert result["resumed"] and result["pack_id"] == "reed" and result["evidence_node"] == old


@pytest.mark.parametrize("same", [False, True])
def test_same_request_keeps_node(dep, same):  # noqa: F811
    text = "daffodil" if same else "buttercup"
    node = {"space": "evidence", "node_type": "TextUnit", "node_id": "note",
            "properties": {"text": text, "author": "lee"}}
    answer = ingest(dep, nodes=[node], text="daffodil", source_id="note", text_as_node=False)
    assert answer["status"] == "ok" and answer["text_ingested"]
    assert dep.embedder.calls and not any(held for _, held in dep.embedder.calls)
    assert answer["evidence_node"] == ("note" if same else "note#text")
    assert stored(dep, "note")["text"] == text and stored(dep, "note")["author"] == "lee"
    assert stored(dep, answer["evidence_node"])["text"] == "daffodil"
    if same:
        assert answer["added_nodes"] == 1 and "already has this text" in answer["warnings"][0]
    else:
        assert stored(dep, "note#text")["source_id"] == "note"


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("extra", [{}, {"author": "lee"}])
def test_a_node_that_already_is_the_text_counts_once(one, extra, as_node):  # noqa: F811
    node = {"space": "evidence", "node_type": "TextUnit", "node_id": "note",
            "properties": {"text": "reed", "source": "pack_ingest", **extra}}
    answer = ingest(one, nodes=[node], text="reed", source_id="note", text_as_node=as_node)
    assert (answer["status"], answer["added_nodes"], answer["evidence_node"]) == ("ok", 1, "note")
    assert stored(one, "note").items() >= extra.items()


def test_resume_creation_with_derived_text(one):  # noqa: F811
    key = pack._text_source_id("reed", "morning", "daffodil")
    node = {"space": "evidence", "node_type": "TextUnit", "node_id": key, "properties": {"text": "buttercup"}}
    args = dict(pack_id="reed", nodes=[node], title="morning", text="daffodil", text_as_node=False)
    with patch.object(pack, "_promote_loaded_pack", return_value={"error": "stop"}):
        one.mcp("pack_create", **args)
    answer = one.mcp("pack_create", **args)
    assert answer["resumed"] and answer["evidence_node"] == f"{key}#text"
    assert stored(one, key)["text"] == "buttercup"


def test_source_only_update(dep):  # noqa: F811
    for body in ("first", "second"):
        answer = ingest(dep, text=body, source_id="note", text_as_node=False)
        assert answer["status"] == "ok" and answer["text_ingested"] and answer["evidence_node"] == "note"
        assert dep.docs.get_source("note")["text"] == stored(dep, "note")["text"] == body


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("broken", ["docs", "graph"])
def test_an_unreadable_legacy_id_does_not_stop_the_request(dep, caplog, broken, as_node):  # noqa: F811
    """옛 id를 읽지 못하면 새 id로 쓴다. 함께 보낸 노드도 잃지 않고, 옛 id의 다른 글도 덮지 않는다."""
    old = own_text_id(PACK, hashlib.sha1(b"abacus").hexdigest())
    ingest(dep, source_id=old, title="a", text="bacus", text_as_node=broken == "graph")
    name = {"docs": "get_source_scoped_exact", "graph": "get_node_by_id_scoped"}[broken]
    node = {"space": "concept", "node_type": "Topic", "node_id": "fern", "properties": {"name": "fern"}}
    with patch.object(getattr(dep, broken), name, side_effect=RuntimeError("secret")):
        answer = ingest(dep, nodes=[node], title="ab", text="acus", text_as_node=as_node)
    assert answer["evidence_node"] not in (None, old) and stored(dep, "fern") and stored(dep, old)["text"] == "bacus"
    assert "legacy text id not checked error_type=RuntimeError" in caplog.text and "secret" not in caplog.text
