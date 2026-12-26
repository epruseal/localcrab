"""``ontology_get_node``가 같은 id의 원문과 그것을 읽을 위치자를 준다(#1296). 지어낸 자료만 쓴다."""

from __future__ import annotations

from unittest import mock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.mcp import tools
from opencrab.pack.build import Pack
from opencrab.pack.ownership import set_visibility
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT as LIMIT
from opencrab.stores._source_integrity import strict_utf8_digest
from opencrab.versions import read as version_read
from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1092_provenance import world as world  # noqa: F401
from tests.test_issue1149_evidence_parts import SQLITE

PLAIN = {"found", "node_id", "node_type", "space", "properties"}
SHORT = "전원을 끄고 나사를 푼다"
LONG = "a" + "긴 본문 " * LIMIT + "끝"
CUT = {"next_offset_bytes", "full_text_tool"}


def _node(world, node_id):  # noqa: F811
    return world.dep.mcp("ontology_get_node", node_id=node_id)


def _load(world, tmp_path, **texts):  # noqa: F811
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    for name, text in texts.items():
        pack.ev(f"ev-{name}", doc, f"{name} 절", text)
    world.load(pack)
    return doc


def test_evidence_that_an_edge_shows_can_be_read_to_the_end(world, tmp_path):  # noqa: F811
    doc = _load(world, tmp_path, long=LONG)
    made = world.dep.mcp("ontology_add_edge", from_space="resource", from_id=doc, relation="contains",
                         to_space="evidence", to_id="ev-long", pack_id=PACK)
    assert not made.get("error"), made
    [edge] = world.dep.mcp("ontology_list_edges", pack_id=PACK)["edges"]
    found = _node(world, edge["target_props"]["id"])
    assert set(found) == PLAIN | {"source"} and LONG not in found["properties"].values()
    source = found["source"]
    assert source["text"] == LONG[:LIMIT] and source["total_chars"] == len(LONG)
    rest = world.dep.mcp(source["full_text_tool"], source_locator=source["source_locator"],
                         offset_bytes=source["next_offset_bytes"], length_bytes=len(LONG.encode()))
    assert source["text"] + rest["text"] == LONG and "next_offset_bytes" not in rest


def test_only_a_text_over_the_limit_is_cut(world, tmp_path):  # noqa: F811
    texts = {"short": SHORT, "limit": "가" * LIMIT, "over": "가" * (LIMIT + 1)}
    _load(world, tmp_path, **texts)
    for name, text in texts.items():
        source = _node(world, f"ev-{name}")["source"]
        assert source["text"] == text[:LIMIT] and source["total_chars"] == len(text)
        assert CUT & set(source) == (CUT if name == "over" else set())
        read = world.dep.mcp("ontology_get_source_range", source_locator=source["source_locator"], offset_bytes=0,
                             length_bytes=len(text.encode()))
        assert read["text"] == text


def test_a_text_that_the_node_holds_is_not_given_twice(world, tmp_path):  # noqa: F811
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    pack.ev("ev-both", pack.resource("doc", "보기 설명서"), "분해 절", LONG, node_props={"quote": LONG})
    world.load(pack)
    found = _node(world, "ev-both")
    assert LONG in found["properties"].values()
    assert set(found["source"]) == {"total_chars", "source_locator"}
    assert found["source"]["total_chars"] == len(LONG)


def test_a_node_without_a_source_keeps_its_answer(world, tmp_path, monkeypatch):  # noqa: F811
    doc = _load(world, tmp_path, short=SHORT)
    assert set(_node(world, doc)) == PLAIN
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", _raise)
    assert _node(world, "absent") == {"found": False, "node_id": "absent"}


def _raise(*_args):
    raise RuntimeError("secret words of the store")


@pytest.mark.parametrize("change", [
    lambda row: {**row, "text": SHORT + "!"},
    lambda row: {**row, "_source_classification": {**row["_source_classification"], "complete": False}},
    lambda row: {**row, "metadata": {**row["metadata"], "pack_id": OTHER}},
    lambda row: {**row, "text": "", "_source_classification": {
        **row["_source_classification"], "text": "", "text_digest": strict_utf8_digest("")}},
], ids=["wrong digest", "incomplete", "other pack", "empty"])
def test_a_row_that_proves_nothing_is_not_shown(world, tmp_path, monkeypatch, change):  # noqa: F811
    _load(world, tmp_path, short=SHORT)
    read = world.dep.docs.get_source_scoped_exact
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", lambda key, packs: change(read(key, packs)))
    assert set(_node(world, "ev-short")) == PLAIN


def test_a_failed_read_is_told_without_the_words_of_the_store(world, tmp_path, monkeypatch):  # noqa: F811
    _load(world, tmp_path, short=SHORT)
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", _raise)
    found = _node(world, "ev-short")
    assert set(found) == PLAIN | {"warnings"} and found["properties"]["name"] == "short 절"
    [line] = found["warnings"]
    assert "could not be read" in line and "secret" not in line


@pytest.mark.parametrize("at", ["graph", "docs"])
def test_a_pack_withdrawn_between_the_reads_gives_the_absent_answer(world, tmp_path, monkeypatch, at):  # noqa: F811
    """노드를 읽은 뒤 비공개가 된 팩에 새로 적은 원문은 읽는 사람에게 공개된 적이 없다."""
    dep = world.dep
    _load(world, tmp_path, short=SHORT)
    set_visibility(dep.sql, dep.principal, PACK, "public-read")
    reader = Principal(user_id=create_user(dep.sql, "reader"), is_local=False, disabled=False)
    store, name = {"graph": (version_read, "node_snapshot"), "docs": (dep.docs, "get_source_scoped_exact")}[at]
    read, calls = getattr(store, name), []

    def withdraw(*args, **kwargs):
        out = read(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            set_visibility(dep.sql, dep.principal, PACK, "private")
        return out

    def ask():
        with mock.patch.object(tools, "_get_context", lambda: dep.context), principal_scope(reader):
            return tools.dispatch_tool("ontology_get_node", {"node_id": "ev-short"})

    assert ask()["source"]["text"] == SHORT
    monkeypatch.setattr(store, name, withdraw)
    assert ask() == {"found": False, "node_id": "ev-short"} and calls


@SQLITE
def test_the_source_of_another_pack_is_not_shown(tmp_path, monkeypatch):
    """두 팩을 모두 읽을 수 있어도 같은 id의 다른 팩 원문은 이 노드의 것이 아니다."""
    env = SearchEnv(tmp_path / "store", monkeypatch, install=False)
    try:
        env.seed_node("ev-1", pack=OTHER, space="evidence", node_type="TextUnit")
        env.seed_source("ev-1", SHORT, pack=PACK, space="evidence")
        env.seed_node("ev-2", pack=PACK, space="evidence", node_type="TextUnit")
        env.seed_source("ev-2", SHORT, pack=PACK, space="evidence")
        context = {"graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql}
        with mock.patch.object(tools, "_get_context", lambda: context), principal_scope(env.principal):
            other, own = (tools.dispatch_tool("ontology_get_node", {"node_id": key}) for key in ("ev-1", "ev-2"))
    finally:
        env.close()
    assert set(other) == PLAIN and own["source"]["text"] == SHORT
