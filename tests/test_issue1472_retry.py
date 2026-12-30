"""자동 id로 같은 글을 다시 보내면 노드와 원문이 각자 받은 속성을 지킨다."""

import json
import sqlite3
import unicodedata
from contextlib import closing
from unittest.mock import patch

import pytest

from opencrab.auth import principal_scope
from opencrab.mcp.tools import pack
from opencrab.pack import source_writer
from opencrab.pack.source_writer import write_source
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import dep, final, ingest, stored  # noqa: F401
from tests.test_issue1461_text import send, slots, sources, store_write, text_node

TEXT = "처음 글"
ORIGIN = {"source_ref": "대장 3쪽"}


@pytest.mark.parametrize("as_node", [False, True])
def test_retry_keeps_note(dep, as_node):  # noqa: F811
    request = {"text": TEXT, "text_as_node": as_node}
    key = ingest(dep, **request)["evidence_node"]
    dep.mcp("ontology_update_node", node_id=key, set={"note": "검토함"})
    assert stored(dep, key)["note"] == "검토함"
    again = ingest(dep, **request)
    assert (again["status"], again["evidence_node"]) == ("ok", key) and "warnings" not in again
    assert stored(dep, key).get("note") == "검토함"
    assert dep.docs.get_node_doc("evidence", key)["properties"]["note"] == "검토함"
    if not as_node:
        assert "note" not in dep.docs.get_source(key)["metadata"]
        send(dep, text=TEXT, source_id=key)
        assert "note" not in stored(dep, key)


def test_retry_keeps_rest_origin_until_named_write(dep):  # noqa: F811
    key = send(dep, text=TEXT)["evidence_node"]
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text=TEXT, source_id=key,
                     metadata={"source_id": key, "node_id": "", "space": "resource", "provenance": ORIGIN}, pack_id=PACK)
    before = dep.docs.get_source(key)["metadata"]
    node = dep.docs.get_node_doc("evidence", key)["properties"]
    assert before["provenance"] == ORIGIN
    assert "warnings" not in send(dep, text=TEXT)
    assert dep.docs.get_source(key)["metadata"] == before
    assert dep.docs.get_node_doc("evidence", key)["properties"] == node
    assert stored(dep, key)["provenance"] == ORIGIN
    send(dep, text=TEXT, source_id=key)
    assert "provenance" not in dep.docs.get_source(key)["metadata"]
    assert "provenance" not in stored(dep, key)


@pytest.mark.parametrize("missing", ["node", "row", "vector"])
def test_retry_repairs_only_missing_data(dep, missing):  # noqa: F811
    """없는 노드는 원문의 사본으로 만들고, 노드에만 있는 메모는 옮기지 않는다. 서버가 소유자를 다시 찍는다."""
    key = slots({"text": TEXT})[0]
    if missing == "vector":
        assert ingest(dep, nodes=[text_node(key, TEXT, note="검토함")])["status"] == "ok"
    with store_write(dep):
        if missing == "row":
            dep.graph.upsert_node("TextUnit", key, {"pack_id": PACK, "owner_id": "former", "text": TEXT,
                                                   "note": "검토함", "title": "고친 제목"}, "evidence")
        else:
            dep.docs.upsert_source(key, TEXT, {"pack_id": PACK, "user_id": "former", "title": "",
                                              "provenance": ORIGIN, "edition": 2})
        if missing == "vector":
            dep.vec.delete(ids=[key])
    again = send(dep, text=TEXT)
    assert again["evidence_node"] == key and ("warnings" in again) == (missing == "row")
    node, meta = stored(dep, key), dep.docs.get_source(key)["metadata"]
    assert dep.vec.get_by_id(key) and node["text"] == TEXT
    assert node["owner_id"] == meta["user_id"] == dep.user_id and meta["pack_id"] == PACK
    assert "note" not in meta and "edition" not in node
    assert node.get("provenance") == (ORIGIN if missing == "node" else None)
    if missing != "node":
        assert node["note"] == "검토함" and "source" not in node
    if missing == "row":
        assert meta["title"] == node["title"] == "고친 제목" and meta["source"] == "pack_ingest"
    else:
        assert meta["provenance"] == ORIGIN and meta["edition"] == 2 and "source" not in meta


def change(dep, key, field):  # noqa: F811
    """다른 프로세스의 쓰기처럼 노드 하나를 저장소에서 바로 고치거나 지운다."""
    if field == "deleted":
        assert dep.graph.delete_node("TextUnit", key)
        return
    node = stored(dep, key)
    node_type = node.pop("node_type")
    dep.graph.update_node(key, dep.graph.get_node_digest(key), node_type, {**node, field: "고친 값"}, "evidence")


def refused(answer, key):
    assert (answer["status"], answer.get("retryable"), answer["text_ingested"]) == ("partial", True, False)
    assert "reject_codes" not in answer and "warnings" not in answer
    assert answer["node_errors"] == [f"{key} (evidence/TextUnit): stale node update: {key}"]


OLD = [("node", {"node_type": "TextUnit"}), ("node", {"space": "resource"}), ("node", {"pack_id": ""}),
       ("node", {"pack": "former"}), ("node", {"property_decode_error": False}), ("node", {"node_digest": "former"}),
       ("node", {"space_id": "former"}), ("node", {"node_id": "former"}), ("row", {"pack": "former"}),
       ("row", {"source_id": "former", "node_id": "former"}), ("row", {"space": "former"})]


@pytest.mark.parametrize("place, old", OLD)
def test_retry_accepts_rows_of_an_old_version(dep, place, old):  # noqa: F811
    """지금은 받지 않는 이름이나 값이 옛 행에 남아 있어도 같은 요청을 받는다. 그 값만 버리고 나머지는 지킨다."""
    if dep.mode == "pg":
        pytest.skip("SQLite 파일을 직접 고쳐 만드는 상태다.")
    if dep.mode == "single" and "pack_id" in old:
        pytest.skip("단일 파일은 팩이 없는 행의 쓰기를 모두 거절한다.")
    key = send(dep, text=TEXT)["evidence_node"]
    table, column, name, file = (("graph_nodes", "properties", "node_id", "graph.db") if place == "node" else
                                 ("doc_sources", "metadata", "source_id", "doc_store.db"))
    path = dep.env.path if dep.mode == "single" else dep.folder / file
    with closing(sqlite3.connect(path)) as db, db:
        [[held]] = db.execute(f"SELECT {column} FROM {table} WHERE {name} = ?", (key,))
        db.execute(f"UPDATE {table} SET {column} = ? WHERE {name} = ?",
                   (json.dumps({**json.loads(held), **old, "note": "검토함"}, ensure_ascii=False), key))
    assert "warnings" not in send(dep, text=TEXT)
    after = dep.graph.get_node("TextUnit", key) if place == "node" else dep.docs.get_source(key)["metadata"]
    assert after["note"] == "검토함" and not old.items() & after.items()


@pytest.mark.parametrize("field", ["text", "title", "note", "deleted"])
def test_node_changes_after_slot_selection(dep, field):  # noqa: F811
    """자동 id를 고른 뒤 노드가 바뀌면 거부한다. 같은 요청을 다시 보내면 고친 값이 남는다."""
    key = send(dep, text=TEXT)["evidence_node"]
    choose = pack._auto_source_slot

    def late(*args):
        result = choose(*args)
        with store_write(dep):
            change(dep, key, field)
        return result

    before = dep.docs.get_source(key)
    with patch.object(pack, "_auto_source_slot", late):
        refused(ingest(dep, text=TEXT, text_as_node=False), key)
    assert dep.docs.get_source(key) == before
    again = send(dep, text=TEXT)
    assert (again["evidence_node"] != key) == (field == "text")
    assert ("warnings" in again) == (field in ("text", "title"))
    if field == "deleted":
        assert stored(dep, key)["text"] == TEXT
    else:
        assert stored(dep, key)[field] == "고친 값"


@pytest.mark.parametrize("text", [TEXT, "다른 글"])
def test_node_that_appears_after_slot_selection(dep, text):  # noqa: F811
    """고를 때 없던 노드가 그 사이에 생기면 그 노드를 덮지 않는다."""
    key = send(dep, text=TEXT)["evidence_node"]
    with store_write(dep):
        change(dep, key, "deleted")
    choose = pack._auto_source_slot

    def late(*args):
        result = choose(*args)
        with store_write(dep):
            dep.graph.upsert_node("TextUnit", key, {"pack_id": PACK, "owner_id": dep.user_id, "text": text,
                                                   "note": "검토함"}, "evidence")
        return result

    with patch.object(pack, "_auto_source_slot", late):
        answer = ingest(dep, text=TEXT, text_as_node=False)
    assert (answer["status"], answer.get("retryable"), answer["text_ingested"]) == ("partial", True, False)
    assert (stored(dep, key)["text"], stored(dep, key)["note"]) == (text, "검토함")
    assert (send(dep, text=TEXT)["evidence_node"] == key) == (text == TEXT)
    assert stored(dep, key)["note"] == "검토함"


def test_node_that_cannot_be_read_again(dep):  # noqa: F811
    """고를 때 읽은 속성으로 쓴다. 쓰기 앞의 읽기가 실패해도 메모를 지우지 않는다."""
    key = send(dep, text=TEXT)["evidence_node"]
    dep.mcp("ontology_update_node", node_id=key, set={"note": "검토함"})
    with patch.object(source_writer, "_existing_node_rows", lambda *_: None):
        send(dep, text=TEXT)
    assert stored(dep, key)["note"] == "검토함"


def test_text_that_changes_while_the_slot_is_read(dep):  # noqa: F811
    """글을 견준 읽기의 지문으로 쓴다. 견주지 않은 글의 노드에 이 요청의 원문이 붙지 않는다."""
    key = send(dep, text=TEXT)["evidence_node"]
    read = dep.graph.get_node_with_digest

    def late(slot, **kwargs):
        found = read(slot, **kwargs)
        with patch.object(dep.graph, "get_node_with_digest", read), store_write(dep):
            change(dep, key, "text")
        return found

    with patch.object(dep.graph, "get_node_with_digest", late):
        refused(ingest(dep, text=TEXT, text_as_node=False), key)
    assert stored(dep, key)["text"] == "고친 값" and dep.docs.get_source(key)["text"] == TEXT


def test_node_that_changes_after_its_properties_are_read(dep):  # noqa: F811
    """쓰기 직전에 지문을 다시 읽으면 그 사이에 더한 메모를 옛 속성으로 덮는다."""
    key = send(dep, text=TEXT)["evidence_node"]
    read = source_writer._existing_node_rows

    def late(graph, slot):
        rows = read(graph, slot)
        change(dep, key, "note")
        return rows

    with patch.object(source_writer, "_existing_node_rows", late):
        refused(ingest(dep, text=TEXT, text_as_node=False), key)


NFD = unicodedata.normalize("NFD", "처음 글")
TEXTS = {"spaces": " \n 처음 글 \n\n", "crlf": "처음\r\n글\r", "nfd": NFD, "tab": "\t처음\u00a0글\u3000"}


@pytest.mark.parametrize("title", [None, " 처음 제목 ", unicodedata.normalize("NFD", "제목\r\n")])
@pytest.mark.parametrize("name", TEXTS)
def test_retry_keeps_text_and_title(dep, name, title):  # noqa: F811
    args = {"text": TEXTS[name], **({"title": title} if title else {})}
    answers = [send(dep, **args) for _ in range(3)]
    assert len({answer["evidence_node"] for answer in answers}) == 1
    assert not any("warnings" in answer for answer in answers)
    assert list(sources(dep).values()) == [(title or "", TEXTS[name])]


@pytest.mark.parametrize("args", [{"text": "처음\ud800글"}, {"text": "처음 글", "title": "제목\ud800"}])
def test_retry_rejects_lone_surrogates(dep, args):  # noqa: F811
    field = "title" if "title" in args else "text"
    for _ in range(2):
        answer = ingest(dep, text_as_node=False, **args)
        final(answer, "invalid_item")
        assert answer["node_errors"] == [f"{field}: must not contain a lone surrogate code point"]
        assert not answer["text_ingested"] and not stored(dep, slots(args)[0])
        assert "warnings" not in answer and not sources(dep)
