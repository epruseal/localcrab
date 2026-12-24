"""그래프가 쓰는 속성 이름은 저장소마다 다르게 적히지 않는다(#1169).

클라이언트의 다른 값은 저장소와 팩을 건드리기 전에 이름과 함께 거부한다. 팩 파일의 값은 노드의 공간으로 바꿔 적고
요약이 건수를 알린다. 합성 자료와 실제 저장소를 쓴다.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from opencrab.auth import principal_scope
from opencrab.grammar.manifest import SPACES
from opencrab.pack.source_writer import validate_source_input
from tests._version_env import PACK, embed
from tests.test_embed_outside_write_lock import crabharness, dep, rest  # noqa: F401 -- fixture
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue613_promotion_failures import _package, cli  # noqa: F401 -- fixture
from tests.test_issue973_new_install import new  # noqa: F401
from tests.test_issue1159_vault_links import _vault, folder  # noqa: F401 -- fixture
from tests.test_issue1165_vector_slot import full, loads, node_slot, slots, sync, words  # noqa: F401 -- fixture
from tests.test_issue1166_item_shapes import one  # noqa: F401 -- fixture
from tests.test_load_receipts import load, mode  # noqa: F401 -- fixture
from tests.test_load_report_1168 import _chunks, _incremental
from tests.test_single_incremental_load import _chunk, _node

RULE = "the graph writes it, so put your value under another name"
REFUSED = f"reserved graph property 'space': {RULE}"
WORD = "고유한낱말"


def _document(node_id="n-1", **properties):
    return {"space": "resource", "node_type": "Document", "node_id": node_id, "properties": {"title": WORD, **properties}}


def _stored(dep, node_id="n-1"):  # noqa: F811
    """그래프, 문서와 벡터의 행."""
    docs = [{key: value for key, value in row.items() if key != "updated_at"} for row in dep.docs.get_node_docs_by_id(node_id)]
    return dep.graph.get_nodes_by_id(node_id), docs, dep.vec.get_by_id(node_id)


def _packs(dep):  # noqa: F811
    return dep.rows("SELECT pack_id FROM packs ORDER BY pack_id")


# --- 클라이언트의 쓰기 -----------------------------------------------------------------------


@pytest.mark.parametrize("given", ["claim", "", None])
def test_every_entry_refuses_another_space_and_stores_nothing(dep, rest, crabharness, given):  # noqa: F811
    node, before = _document(space=given), _packs(dep)
    answers = {
        "tool": dep.mcp("ontology_add_node", pack_id=PACK, **node)["error"],
        "promotion": dep.mcp("harness_promotion_apply", package=_package([node]), pack_id=PACK)["errors"][0]["error"],
        "pack_ingest": dep.mcp("pack_ingest", pack_id=PACK, nodes=[node])["node_errors"][0],
        "pack_create": dep.mcp("pack_create", title="새 팩", pack_id="new-1169", nodes=[node])["node_errors"][0],
        "create_if_missing": dep.mcp("pack_ingest", pack_id="new-1169", create_if_missing=True, nodes=[node])["node_errors"][0],
    }
    answer = rest("/api/nodes", {**node, "pack_id": PACK})
    assert answer.status_code == 422
    answers["rest"] = answer.json()["detail"]
    assert all(REFUSED in text for text in answers.values()), answers
    assert _stored(dep) == ([], [], None) and _packs(dep) == before
    assert not any(WORD in text for texts, _ in dep.embedder.calls for text in texts)


def test_a_refused_value_leaves_the_stored_node_as_it_was(dep, rest):  # noqa: F811
    assert dep.mcp("ontology_add_node", pack_id=PACK, **_document())["stores"]["graph"] == "ok"
    before = _stored(dep)
    assert before[0] and before[1] and before[2]
    assert REFUSED in dep.mcp("ontology_add_node", pack_id=PACK, **_document(space="claim"))["error"]
    assert rest("/api/nodes", {**_document(space="claim"), "pack_id": PACK}).status_code == 422
    assert _stored(dep) == before


def test_the_same_value_is_the_same_node(dep, rest):  # noqa: F811
    assert dep.mcp("ontology_add_node", pack_id=PACK, **_document())["stores"]["graph"] == "ok"
    graph = _stored(dep)[0]
    assert dep.mcp("ontology_add_node", pack_id=PACK, **_document(space="resource"))["stores"]["graph"] == "ok"
    assert rest("/api/nodes", {**_document(space="resource"), "pack_id": PACK}).status_code == 200
    assert _stored(dep)[0] == graph
    assert dep.mcp("ontology_add_node", pack_id=PACK, **_document("n-2", space="resource"))["stores"]["graph"] == "ok"
    assert [row["space"] for row in _stored(dep, "n-2")[0]] == ["resource"]


def test_what_a_read_gives_can_be_sent_again_without_the_type(dep):  # noqa: F811
    dep.mcp("ontology_add_node", pack_id=PACK, **_document())
    read = dep.mcp("ontology_get_node", node_id="n-1")["properties"]
    assert f"reserved graph property 'node_type': {RULE}" in dep.mcp(
        "ontology_add_node", pack_id=PACK, **_document(**read))["error"]
    del read["node_type"]
    answer = dep.mcp("ontology_add_node", pack_id=PACK, **_document(**read))
    assert "error" not in answer and answer["stores"]["graph"] == "ok"


def test_a_refused_edge_names_the_property(dep, rest):  # noqa: F811
    for node_id in ("n-1", "n-2"):
        dep.mcp("ontology_add_node", pack_id=PACK, **_document(node_id))
    edge = {"from_space": "resource", "from_id": "n-1", "relation": "cites", "to_space": "resource", "to_id": "n-2",
            "properties": {"edge_key": WORD}, "pack_id": PACK}
    text = f"reserved graph property 'edge_key': {RULE}"
    assert text in dep.mcp("ontology_add_edge", **edge)["error"]
    answer = rest("/api/edges", edge)
    assert (answer.status_code, text in answer.json()["detail"]) == (422, True)
    assert dep.graph.export_edges_scoped([PACK], 10) == []


# --- 거부된 요청은 기본 팩을 만들지 않는다 ------------------------------------------------------


def test_a_refused_request_makes_no_default_pack(dep, rest, crabharness):  # noqa: F811
    dep.rows("DELETE FROM packs")
    bad = _document(space="claim")
    edge = {"from_space": "resource", "from_id": "n-1", "relation": "cites", "to_space": "resource", "to_id": "n-2",
            "properties": {"edge_key": "x"}}
    assert rest("/api/nodes", bad).status_code == 422
    assert rest("/api/edges", edge).status_code == 422
    assert rest("/api/ingest", {"text": "글", "source_id": "s-1", "metadata": {"space": "Evidence"}}).status_code == 422
    answer = dep.mcp("harness_promotion_apply", package=_package([bad], [edge]))
    assert len(answer["errors"]) == 2 and REFUSED in answer["errors"][0]["error"]
    assert _packs(dep) == [] and dep.embedder.calls == []

    # 문법만으로 거부되는 것도 같다. 까닭은 항목마다 답한다.
    unknown, reserved = {**_document(), "node_type": "NoSuchType"}, _document("ver:x")
    promoted = {"space": "claim", "node_type": "Claim", "node_id": "c-1", "properties": {"statement": "글", "status": "promoted"}}
    wrong = {**edge, "relation": "no_such_relation", "properties": {}}
    for node in (unknown, reserved, promoted):
        assert rest("/api/nodes", node).status_code == 422
        assert dep.mcp("ontology_add_node", **node)["valid"] is False
    assert rest("/api/edges", wrong).status_code == 422
    assert dep.mcp("ontology_add_edge", **wrong)["valid"] is False
    answer = dep.mcp("harness_promotion_apply", package=_package([bad, unknown, reserved, promoted], [edge, wrong]))
    assert [item["index"] for item in answer["errors"]] == [0, 1, 2, 3, 0, 1]
    refused = answer["errors"]
    assert all(text in item["error"] for text, item in zip(
        (REFUSED, "NoSuchType", "ver:", "cannot be promoted", "'edge_key'", "no_such_relation"), answer["errors"], strict=True)), answer
    # 문법으로 거부한 항목은 기본 팩이 있을 때처럼 id도 싣는다(#613).
    assert [item.get("node_id") or item.get("edge") for item in answer["errors"]] == [
        None, "n-1", "ver:x", "c-1", None, "n-1-[no_such_relation]->n-2"]
    assert _packs(dep) == [] and dep.embedder.calls == []

    # 하나라도 바르면 기본 팩을 만들어 저장한다.
    answer = dep.mcp("harness_promotion_apply", package=_package([bad, unknown, _document("n-2")]))
    assert len(answer["errors"]) == 2 and len(_packs(dep)) == 1 and _stored(dep, "n-2")[0]
    # 기본 팩이 있을 때의 답도 같다.
    again = dep.mcp("harness_promotion_apply", package=_package([bad, unknown, reserved, promoted], [edge, wrong]))
    assert again["errors"] == refused


def test_a_refused_package_does_not_look_at_the_default_pack(one, crabharness):  # noqa: F811
    """삭제를 기다리는 기본 팩이 있어도 모양이 틀린 항목의 까닭을 답한다."""
    one.rows("DELETE FROM packs")
    assert one.mcp("harness_promotion_apply", package=_package([_document()]))["errors"] == []
    one.rows("INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
             "SELECT 'op', pack_id, incarnation, 'pending' FROM packs")
    answer = one.mcp("harness_promotion_apply", package=_package([_document("n-2", space="claim")]))
    assert [REFUSED in item["error"] for item in answer["errors"]] == [True], answer


def test_a_refused_package_of_the_command_makes_no_default_pack(crabharness, cli):  # noqa: F811
    registry = cli.data / "opencrab.db"
    with closing(sqlite3.connect(registry)) as conn:
        conn.execute("DELETE FROM packs")
        conn.commit()

    def packs():
        with closing(sqlite3.connect(registry)) as conn:
            return conn.execute("SELECT count(*) FROM packs").fetchone()[0]

    code, result, _line = cli(_package([_document(space="claim"), {**_document(), "node_type": "NoSuchType"}]))
    assert code != 0 and REFUSED in result["errors"][0]["error"] and "NoSuchType" in result["errors"][1]["error"]
    assert [item.get("node_id") for item in result["errors"]] == [None, "n-1"]
    assert packs() == 0
    assert cli(_package([_document()]))[0] == 0 and packs() == 1


# --- 팩 파일의 적재 ---------------------------------------------------------------------------


def test_another_space_of_a_file_is_not_stored(load, mode, capsys):  # noqa: F811
    rows = [_node("a1", properties={"space": "claim", "note": "글"}), _node("a2", properties={"space": None}),
            _node("a3", properties={"space": "resource"}), _node("a4")]
    assert load.nodes(rows, mode) == (4, 0, 0)
    line = "노드 행 2건의 속성 `space`를 저장하지 않았다(노드의 공간과 다르다)"
    assert line in capsys.readouterr().out
    env = load.env
    for node_id in ("a1", "a2", "a3", "a4"):
        assert [row["space"] for row in env.graph.get_nodes_by_id(node_id)] == ["resource"]
        [kept] = env.docs.get_node_docs_by_id(node_id)
        assert kept["properties"].get("space") == ("resource" if node_id == "a3" else None)
        assert "claim" not in env.vec.get_by_id(node_id)["document"]

    # 다시 적재하면 바뀐 노드가 없다. 속성을 지운 파일도 같은 노드다.
    assert _incremental(load, rows)[:5] == (0, 0, 4, 0, 0)
    assert line in capsys.readouterr().out
    assert _incremental(load, [_node("a1", properties={"note": "글"}), *map(_node, ("a2", "a3", "a4"))])[:5] == (0, 0, 4, 0, 0)
    assert "`space`" not in capsys.readouterr().out


def test_the_slot_of_a_removed_chunk_gets_the_text_that_the_node_is_written_with(loads):  # noqa: F811
    """#1165의 다시 쓰기는 그래프의 속성에서 글을 만든다. 다른 ``space``를 적은 노드도 바로 쓴 글과 같다."""
    node = _node("c1", label="펌프 안내", properties={"space": "claim"})
    full(loads, [node], [_chunk(1), _chunk(9)])
    assert sync(loads, [node], [_chunk(9)])[2]["chunk_del"] == 1
    kept = slots(loads)["c1"]
    assert (words(kept), kept[2]) == node_slot(loads, node)


def test_a_chunk_space_that_is_no_space_is_counted_and_stored_as_before(load, mode, capsys):  # noqa: F811
    given = {11: "Evidence", 12: "Evidence", 13: "claim", 14: 7, 15: None, 17: "7", 18: ""}
    rows = [_chunk(16), *({**_chunk(i), "metadata": {"space": space}} for i, space in given.items())]
    assert _chunks(load, rows, mode) == (8, 0, 0)
    assert '청크 행의 metadata.space가 공간의 이름이 아니다: "Evidence" x2; 7 x1; "7" x1; "" x1\n' in capsys.readouterr().out
    kept = {i: load.env.docs.get_source(f"c{i}")["metadata"]["space"] for i in range(11, 19)}
    assert kept == {11: "Evidence", 12: "Evidence", 13: "claim", 14: "evidence", 15: "evidence", 16: "evidence",
                    17: "7", 18: "evidence"}


# --- 원문의 메타데이터 -------------------------------------------------------------------------

BAD_METADATA = [({"source_id": given}, "metadata.source_id must equal the source id") for given in ("other", False, 0, [])] + [
    ({"space": given}, "metadata.space must be the name of a space") for given in ("Evidence", "", 7, ["evidence"])]


def test_a_wrong_source_metadata_is_refused_before_the_limit(dep, rest, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENCRAB_TIER", "free")
    assert rest("/api/ingest", {"text": "첫 글", "source_id": "s-0"}).status_code == 200
    dep.embedder.calls.clear()
    assert rest("/api/ingest", {"text": "글", "source_id": "s-1"}).status_code == 429
    for metadata, text in BAD_METADATA:
        for source_id in ("s-0", "s-1"):
            answer = rest("/api/ingest", {"text": "글", "source_id": source_id, "metadata": metadata})
            assert (answer.status_code, text in answer.json()["detail"]) == (422, True), (metadata, answer.text)
    assert dep.embedder.calls == [] and dep.docs.get_source("s-1") is None
    assert dep.docs.get_source("s-0")["text"] == "첫 글"


@pytest.mark.parametrize("metadata", [{}, {"source_id": None, "space": None}, {"source_id": ""}, {"source_id": "s-1", "space": "claim"}])
def test_a_source_has_one_id_and_one_space_in_every_store(dep, rest, metadata):  # noqa: F811
    assert rest("/api/ingest", {"text": "글", "source_id": "s-1", "metadata": metadata}).status_code == 200
    want = ("s-1", metadata.get("space") or "evidence")
    for kept in (dep.docs.get_source("s-1")["metadata"], dep.vec.get_by_id("s-1")["metadata"]):
        assert (kept["source_id"], kept["space"]) == want


def test_only_the_metadata_of_a_client_is_checked(dep):  # noqa: F811
    asked = {"source_id": "s-1", "principal": dep.principal, "pack_id": PACK}
    for metadata, text in BAD_METADATA:
        with pytest.raises(ValueError, match=text):
            validate_source_input(metadata, **asked)
        kept = validate_source_input(metadata, origin="server", **asked)
        assert {key: kept[key] for key in metadata} == metadata
    assert all(validate_source_input({"space": space}, **asked)["space"] == space for space in SPACES)


def test_an_imported_note_is_found_in_its_space(folder, monkeypatch):  # noqa: F811
    """노드의 발췌문에 없는 낱말로 찾는다. 원문의 행이 공간을 적어야 나온다."""
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores import factory
    from scripts.import_obsidian_vault import import_vault

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: embed)
    vault = _vault(folder, a="채움말 " * 600 + WORD)
    assert import_vault(vault, folder)["notes_failed"] == 0
    settings = get_settings()
    stores = [getattr(factory, f"make_{name}_store")(settings) for name in ("graph", "doc", "vector", "sql")]
    graph, docs, vec, _sql = stores
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    try:
        source_id = str((vault / "a.md").resolve())
        pack_id = docs.get_source(source_id)["metadata"]["pack_id"]
        with principal_scope(require_local_principal(settings)):
            for spaces, found in ((["evidence"], True), (["claim"], False)):
                out = hybrid.query(WORD, pack_ids=[pack_id], spaces=spaces, limit=20)
                assert (source_id in {item.node_id for item in out}) is found, (spaces, list(out))
    finally:
        assert hybrid.stop_bm25_worker(timeout=10)
        for store in reversed(stores):
            store.close()
