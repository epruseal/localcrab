"""자동 id에 저장한 원문을 고친 뒤 처음 요청이 다시 와도 고친 글을 지킨다."""

import sqlite3
from contextlib import ExitStack, closing, contextmanager
from itertools import islice
from unittest.mock import patch

import pytest

from opencrab.mcp.tools import pack
from opencrab.stores.sql_store import shared_write_unit
from tests._pack_dates_env import raw_write
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import (  # noqa: F401
    OTHER,
    _foreign,
    dep,
    final,
    ingest,
    stored,
    topic,
)

FIRST = [{"text": "처음 글"}, {"title": "처음 제목", "text": "처음 글"}]
first = pytest.mark.parametrize("args", FIRST, ids=["untitled", "titled"])


def send(app, **arguments):
    answer = ingest(app, text_as_node=False, **arguments)
    assert answer["status"] == "ok" and answer["text_ingested"], answer
    return answer


def sources(app):
    return {row["source_id"]: (row["metadata"].get("title"), row["text"])
            for row in app.docs.list_sources_scoped([PACK], 10)}


def slots(args):
    """이 요청이 차례로 쓰는 자동 id 셋."""
    title = args.get("title")
    framed = pack._framed_text_ids(PACK, title, args["text"])
    return [*([] if title else [pack._text_source_id(PACK, None, args["text"])]), *islice(framed, 3)][:3]


@contextmanager
def store_write(app):
    """도구를 거치지 않고 저장소 하나에만 쓴다. 단일 파일은 쓰기 단위 안에서만 받는다."""
    if app.mode != "single":
        yield
        return
    with shared_write_unit(app.sql):
        shared = app.env.shared
        shared.validate_pack_writes({PACK: shared.pack_incarnation(PACK)})
        shared._uow.requested_pack = PACK
        yield


def text_node(node_id, text, **extra):
    return {"space": "evidence", "node_type": "TextUnit", "node_id": node_id, "properties": {"text": text, **extra}}


@first
def test_an_old_request_does_not_undo_a_correction(dep, args):  # noqa: F811
    key, other, _ = slots(args)
    assert send(dep, **args)["evidence_node"] == key
    assert "warnings" not in send(dep, source_id=key, title="고친 제목", text="고친 글")
    for _ in range(2):
        dep.embedder.calls.clear()
        again = send(dep, **args)
        assert again["evidence_node"] == other
        [warning] = again["warnings"]
        assert warning.startswith(f"{key}: ") and other in warning
        assert not any(word in warning for word in ("처음", "고친"))
        assert sources(dep) == {key: ("고친 제목", "고친 글"), other: (args.get("title", ""), args["text"])}
        assert (stored(dep, key)["title"], stored(dep, key)["text"]) == ("고친 제목", "고친 글")
        assert stored(dep, other)["text"] == args["text"]
        dep.embedder.assert_outside(1)
    for word, expected in (("고친", key), ("처음", other)):
        assert expected in {row["source_id"] for row in dep.docs.keyword_search(word, pack_ids=[PACK])}


def test_an_untitled_text_does_not_replace_a_titled_one(dep):  # noqa: F811
    """제목 없는 글의 id는 그 글의 지문이고, 옛 규칙에서는 제목 '가'와 본문 '나'의 id도 같았다(#1344)."""
    old, other, _ = slots({"text": "가나"})
    send(dep, source_id=old, title="가", text="나")
    answer = send(dep, text="가나")
    assert sources(dep) == {old: ("가", "나"), other: ("", "가나")}
    assert len(answer["warnings"]) == 1


@first
@pytest.mark.parametrize("title", ["고친 제목", ""])
def test_a_retry_keeps_a_corrected_title(dep, args, title):  # noqa: F811
    if title == args.get("title", ""):
        pytest.skip("제목을 고치지 않은 경우다.")
    key = send(dep, **args)["evidence_node"]
    send(dep, source_id=key, title=title, text=args["text"])
    with store_write(dep):
        dep.vec.delete(ids=[key])
    again = send(dep, **args)
    assert again["evidence_node"] == key and sources(dep) == {key: (title, args["text"])}
    assert (stored(dep, key).get("title") or "") == title
    [warning] = again["warnings"]
    assert "stored title did not change" in warning and "제목" not in warning
    assert dep.vec.get_by_id(key), "다시 보내기가 빠진 벡터를 채운다"


@first
@pytest.mark.parametrize("as_node", [True, False])
def test_an_unchanged_text_keeps_its_id(dep, args, as_node):  # noqa: F811
    for _ in range(2):
        answer = ingest(dep, text_as_node=as_node, **args)
        assert (answer["status"], answer["evidence_node"]) == ("ok", slots(args)[0]) and "warnings" not in answer
    assert len(sources(dep)) == (0 if as_node else 1)
    assert [row["node_type"] for row in dep.graph.export_nodes_scoped([PACK], 9)].count("TextUnit") == 1


def test_the_ids_of_stored_texts_do_not_change():
    """이미 저장된 글을 다시 보냈을 때 찾아야 하는 id다. 꼴이 바뀌면 모든 글이 한 벌씩 더 생긴다."""
    assert pack._text_source_id("reed", None, "점검 기록") == "reed:doc:5e099a601a5b"
    assert pack._text_source_id("reed", "등대", "점검 기록") == "reed:doc:dc3586c78c13"
    assert list(islice(pack._framed_text_ids("reed", None, "점검 기록"), 2)) == ["reed:doc:d6d2af7a3cb9", "reed:doc:527042d949f9"]


def test_without_a_document_store(dep, monkeypatch):  # noqa: F811
    if dep.mode != "five":
        pytest.skip("문서 저장소만 없을 수 있는 배치가 아니다.")
    key, other, _ = slots(FIRST[0])
    monkeypatch.setattr(type(dep.docs), "available", False)
    monkeypatch.setattr(dep.docs, "get_source", None)
    send(dep, source_id=key, text="고친 글")
    assert send(dep, **FIRST[0])["evidence_node"] == other and stored(dep, key)["text"] == "고친 글"


@first
def test_a_corrected_copy_also_survives(dep, args):  # noqa: F811
    """옮긴 글도 돌려받은 id로 고칠 수 있다."""
    ids = slots(args)
    for number, key in enumerate(ids[:2]):
        assert send(dep, **args)["evidence_node"] == key
        send(dep, source_id=key, text=f"교정 {number}")
    for _ in range(2):
        assert send(dep, **args)["evidence_node"] == ids[2]
    assert {key: text for key, (_, text) in sources(dep).items()} == dict(zip(ids, ("교정 0", "교정 1", "처음 글"), strict=True))


@pytest.mark.parametrize("state", ["row", "node", "different"])
def test_a_text_in_only_one_store_also_stays(dep, state):  # noqa: F811
    """원문 행만 있거나, 노드만 있거나, 둘의 글이 달라도 어느 쪽도 덮지 않는다."""
    key, other, _ = slots(FIRST[0])
    if state != "row":
        assert ingest(dep, nodes=[text_node(key, "노드의 글")])["status"] == "ok"
    if state != "node":
        with store_write(dep):
            dep.docs.upsert_source(key, "처음 글" if state == "different" else "행의 글", {"pack_id": PACK})
    before = dep.docs.get_source(key), stored(dep, key)
    answer = send(dep, **FIRST[0])
    assert (dep.docs.get_source(key), stored(dep, key)) == before
    assert answer["evidence_node"] == other and len(answer["warnings"]) == 1


@pytest.mark.parametrize(("node", "row", "warned"), [("고친 제목", "처음 제목", 1), ("처음 제목", "고친 제목", 0)])
def test_the_title_of_the_node_is_the_newest_one(dep, node, row, warned):  # noqa: F811
    """제목을 고치거나 되돌리던 쓰기가 노드에만 닿고 끝난 상태다. 노드를 먼저 쓰므로 노드의 제목이 새것이다."""
    if dep.mode == "single":
        pytest.skip("단일 파일은 한 번에 쓰므로 생기지 않는 상태다.")
    key = slots(FIRST[1])[0]
    send(dep, source_id=key, title=row, text="처음 글")
    with patch.object(dep.docs, "upsert_source", side_effect=RuntimeError("비밀")):
        assert ingest(dep, source_id=key, title=node, text="처음 글", text_as_node=False)["status"] == "partial"
    assert len(send(dep, **FIRST[1]).get("warnings", [])) == warned
    assert sources(dep) == {key: (node, "처음 글")} and stored(dep, key)["title"] == node


def test_a_named_source_is_still_corrected(dep):  # noqa: F811
    """자동 id와 글자가 같아도 요청이 적은 id면 그 글을 고친다."""
    key = send(dep, **FIRST[0])["evidence_node"]
    send(dep, source_id=key, text="고친 글")
    assert "warnings" not in send(dep, source_id=key, **FIRST[0])
    assert sources(dep) == {key: ("", "처음 글")}


def test_the_default_path_still_derives_a_node(dep):  # noqa: F811
    key = send(dep, **FIRST[0])["evidence_node"]
    send(dep, source_id=key, text="고친 글")
    answer = ingest(dep, **FIRST[0])
    assert answer["evidence_node"] == f"{key}#text" and "warnings" not in answer
    assert sources(dep) == {key: ("", "고친 글")} and stored(dep, key)["text"] == "고친 글"


@pytest.mark.parametrize("held", ["foreign-topic", "foreign-text", "own-topic"])
def test_an_id_that_a_text_cannot_take_is_still_refused(dep, held):  # noqa: F811
    key = slots(FIRST[0])[0]
    if held == "own-topic":
        ingest(dep, nodes=[topic(key)])
    else:
        _foreign(dep, topic(key) if held == "foreign-topic" else text_node(key, "남의 글"))
    answer = ingest(dep, text_as_node=False, **FIRST[0])
    final(answer, "node_identity_conflict" if held == "own-topic" else "foreign_pack_identity")
    assert "warnings" not in answer and not sources(dep)


@pytest.mark.parametrize("state", ["foreign", "topic", "damaged"])
def test_a_half_stored_node_is_still_refused(dep, state):  # noqa: F811
    """노드가 그래프에만 있거나 다른 글의 행이 함께 있어도, 다음 id로 넘어가지 않고 전처럼 거부한다."""
    if dep.mode == "pg" and state == "damaged":
        pytest.skip("SQLite 파일을 직접 고쳐 만드는 상태다.")
    key = slots(FIRST[0])[0]
    if state == "foreign":
        _foreign(dep, text_node(key, "남의 글"))
        raw_write(dep.sql, lambda: dep.docs.delete_node_doc("evidence", key), OTHER)
        raw_write(dep.sql, lambda: dep.vec.delete(ids=[key]), OTHER)
        assert not dep.docs.get_node_doc("evidence", key) and not dep.vec.get_by_id(key)
    elif state == "topic":
        ingest(dep, nodes=[topic(key)])
        with store_write(dep):
            dep.docs.upsert_source(key, "행의 글", {"pack_id": PACK})
    else:
        send(dep, source_id=key, text="고친 글")
        path = dep.env.path if dep.mode == "single" else dep.folder / "graph.db"
        with closing(sqlite3.connect(path)) as other, other:
            assert other.execute("UPDATE graph_nodes SET properties = '[1]' WHERE node_id = ?", (key,)).rowcount == 1
        assert stored(dep, key)["property_decode_error"]
    before = sources(dep)
    answer = ingest(dep, text_as_node=False, **FIRST[0])
    if state == "damaged":
        assert (answer["status"], answer["retryable"]) == ("partial", True)
        assert "cannot verify existing ownership" in answer["node_errors"][0]
        assert stored(dep, key)["property_decode_error"]
    else:
        final(answer, "node_identity_conflict" if state == "topic" else "foreign_pack_identity")
    assert "warnings" not in answer and sources(dep) == before


@first
@pytest.mark.parametrize("broken", ["docs", "graph", "graph-once"])
def test_an_unreadable_text_is_not_replaced(dep, args, broken):  # noqa: F811
    """새 id에 쓰면 읽기가 돌아온 뒤 같은 글이 두 벌이 된다. 본문만 다시 보내게 한다."""
    key, other, _ = slots(args)
    send(dep, **args)
    send(dep, source_id=key, text="고친 글")
    store, name = (dep.docs, "get_source") if broken == "docs" else (dep.graph, "get_nodes_by_id")
    real, failed = getattr(store, name), []

    def read(node_id, *rest, **options):
        if node_id == key and not (failed and broken == "graph-once"):
            failed.append(node_id)
            raise RuntimeError("비밀")
        return real(node_id, *rest, **options)

    with patch.object(store, name, read), patch.object(pack.logger, "warning") as log:
        answer = ingest(dep, nodes=[topic("reed")], text_as_node=False, **args)
    assert (answer["status"], answer["retryable"], answer["text_ingested"]) == ("partial", True, False)
    assert stored(dep, "reed") and "비밀" not in str(answer) + str(log.call_args_list)
    assert sources(dep) == {key: ("", "고친 글")}
    assert send(dep, **args)["evidence_node"] == other and len(sources(dep)) == 2


@pytest.mark.parametrize("text", ["처음 글", "다른 글"])
def test_a_node_of_the_request_at_the_next_id_stays(dep, text):  # noqa: F811
    key, other, last = slots(FIRST[0])
    send(dep, source_id=key, text="고친 글")
    answer = send(dep, nodes=[text_node(other, text, author="lee")], **FIRST[0])
    assert answer["evidence_node"] == last and stored(dep, other)["author"] == "lee"
    assert stored(dep, other)["text"] == text and stored(dep, last)["text"] == "처음 글"


def test_a_refused_node_of_the_request_keeps_the_next_id(dep):  # noqa: F811
    """본문이 그 id를 차지하면 노드를 고쳐 다시 보내도 저장할 수 없다(#1184)."""
    key, other, last = slots(FIRST[0])
    send(dep, source_id=key, text="고친 글")
    answer = ingest(dep, nodes=[{**text_node(other, "노드"), "node_type": "NoSuchType"}], text_as_node=False, **FIRST[0])
    assert answer["evidence_node"] == last and not stored(dep, other)
    assert send(dep, nodes=[text_node(other, "노드")], **FIRST[0])["evidence_node"] == last


def test_a_refused_node_at_a_stored_text_does_not_move_it(dep):  # noqa: F811
    key = send(dep, **FIRST[0])["evidence_node"]
    answer = ingest(dep, nodes=[{**text_node(key, "노드"), "node_type": "NoSuchType"}], text_as_node=False, **FIRST[0])
    assert answer["evidence_node"] == key and "warnings" not in answer and len(sources(dep)) == 1


def test_a_failed_write_tells_only_what_is_stored(dep):  # noqa: F811
    """단일 파일은 모두 되돌린다. 저장소가 따로인 배치는 원문의 행이 실패해도 노드에 글이 남고, 다시 보내면 채워진다."""
    key, other, _ = slots(FIRST[0])
    send(dep, source_id=key, text="고친 글")
    with patch.object(dep.docs, "upsert_source", side_effect=RuntimeError("비밀")):
        answer = ingest(dep, text_as_node=False, **FIRST[0])
    landed = dep.mode != "single"
    assert (answer["status"], answer["retryable"], answer["text_ingested"]) == ("partial", True, landed)
    assert ("warnings" in answer) is landed is bool(stored(dep, other)) and sources(dep) == {key: ("", "고친 글")}
    assert send(dep, **FIRST[0])["evidence_node"] == other
    assert sources(dep) == {key: ("", "고친 글"), other: ("", "처음 글")}


@pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
def test_an_unfinished_creation_goes_on(dep, tool):  # noqa: F811
    if dep.mode == "pg":
        pytest.skip("PostgreSQL은 끊긴 생성을 이어 가지 않는다.")
    args = dict(pack_id="reed", text="처음 글", text_as_node=False,
                **({"title": "갈대"} if tool == "pack_create" else {"create_if_missing": True}))
    with patch.object(pack, "_promote_loaded_pack", return_value={"error": "stop"}):
        assert "error" in dep.mcp(tool, **args)
    [row] = dep.docs.list_sources_scoped(["reed"], 2)
    again = dep.mcp(tool, **args)
    assert (again["status"], again["resumed"], again["evidence_node"]) == ("ok", True, row["source_id"])
    assert len(dep.docs.list_sources_scoped(["reed"], 2)) == 1
    if tool == "pack_ingest":
        dep.mcp(tool, **{**args, "source_id": row["source_id"], "text": "고친 글"})
        retry = dep.mcp(tool, **args)
        assert retry["created"] is False and retry["evidence_node"] != row["source_id"] and retry["warnings"]


def test_pack_create_keeps_what_an_unfinished_pack_has(dep):  # noqa: F811
    """끊긴 생성이 같은 id에 다른 제목으로 저장한 글을 pack_create가 이어 가도 그 제목을 지킨다."""
    if dep.mode == "pg":
        pytest.skip("PostgreSQL은 끊긴 생성을 이어 가지 않는다.")
    args = dict(pack_id="reed", text="처음 글", text_as_node=False)
    key = pack._text_source_id("reed", "갈대", "처음 글")
    with patch.object(pack, "_promote_loaded_pack", return_value={"error": "stop"}):
        dep.mcp("pack_ingest", create_if_missing=True, create_title="갈대", source_id=key, title="고친 제목", **args)
    answer = dep.mcp("pack_create", title="갈대", **args)
    assert answer["resumed"] and answer["evidence_node"] == key and len(answer["warnings"]) == 1
    [row] = dep.docs.list_sources_scoped(["reed"], 2)
    assert (row["metadata"]["title"], row["text"]) == ("고친 제목", "처음 글")


def test_two_retries_prepare_before_either_writes(dep):  # noqa: F811
    """첫 요청이 임베딩을 준비하는 동안 둘째 요청이 같은 글을 먼저 쓴다."""
    key, other, _ = slots(FIRST[0])
    send(dep, source_id=key, text="고친 글")
    answers = []

    def retry(_texts):
        dep.embedder.before = lambda texts: None
        answers.append(send(dep, **FIRST[0]))

    dep.embedder.before = retry
    answers.append(send(dep, **FIRST[0]))
    assert [answer["evidence_node"] for answer in answers] == [other, other]
    assert sources(dep) == {key: ("", "고친 글"), other: ("", "처음 글")}


def test_an_automatic_id_adds_two_reads(dep):  # noqa: F811
    """같은 글을 id를 적어 다시 쓸 때와 견준다. 준비와 쓰기를 함께 센다."""
    key = send(dep, **FIRST[0])["evidence_node"]

    def reads(**extra):
        with ExitStack() as stack:
            probes = [
                stack.enter_context(patch.object(store, name, wraps=getattr(store, name)))
                for store, name in (
                    (dep.docs, "get_source"), (dep.docs, "get_source_scoped_exact"), (dep.docs, "foreign_node_ids"),
                    (dep.graph, "get_nodes_by_id"), (dep.graph, "get_node_by_id_scoped"), (dep.vec, "get_by_id"),
                )
            ]
            assert send(dep, **FIRST[0], **extra)["evidence_node"] == key
            return sum(probe.call_count for probe in probes)

    assert reads() == reads(source_id=key) + 2
