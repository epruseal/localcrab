"""근거 노드와 그 원문 행은 어느 쪽이 맞아도 같은 본문과 출처를 준다(#1149). 지어낸 자료만 쓴다.

- 제목으로 물으면 노드만, 본문 문장으로 물으면 원문만 맞는다. 두 답의 본문, 이어 읽기, 출처, 문서가 같다.
- 결과의 id, 순서, 점수는 바뀌지 않고, 읽기는 결과마다 한 번이다.
"""

from __future__ import annotations

import sqlite3

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology import query as query_mod
from opencrab.ontology.query import HybridQuery
from opencrab.pack.build import Pack
from opencrab.pack.source_writer import write_source
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT as LIMIT
from opencrab.stores._source_integrity import strict_utf8_digest
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_search_env import SearchEnv
from tests.test_issue1092_provenance import FULL, MODES, _World
from tests.test_versioned_search_response import revisions

LEGS = {
    "node": ({"_vector_search", "_fts_search", "_graph_expand"}, {}),
    "source": ({"_graph_expand"}, {"use_bm25": False}),
}
LONG = "전원을 끄고 나사를 푼다. " + "긴 본문 " * LIMIT
SQLITE = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                            reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
FROM_NODE = {"source_ref": "node.pdf", "location": {"page": 7}}


@pytest.fixture(params=MODES)
def world(request, tmp_path, monkeypatch):
    from tests._write_entry_env import Deployment

    dep = Deployment(tmp_path / "store", monkeypatch, request.param)
    try:
        yield _World(dep, tmp_path)
    finally:
        dep.close()


def _pack(tmp_path):
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    pack.ev("ev-both", doc, "설치 절", "전원을 끄고 나사를 푼다", provenance=FULL)
    pack.ev("ev-row", doc, "점검 절", "압력을 점검하고 기록한다", {"url": "https://example.org/a", "page": 3})
    pack.ev("ev-node", doc, "보관 절", "그늘에 보관하고 습기를 막는다", node_props={"provenance": FROM_NODE})
    pack.ev("ev-none", doc, "폐기 절", "부품을 나눠서 버린다")
    pack.ev("ev-long", doc, "분해 절", LONG.strip(), {"doi": "10.1000/ab.1"})
    return pack


def _only(found_by, ask, **options):
    """``found_by`` 쪽의 갈래만 답하게 하고 물은 답. 나머지 갈래는 아무것도 찾지 못한다."""
    silent, legs = LEGS[found_by]
    with pytest.MonkeyPatch.context() as patch:
        for leg in silent:
            patch.setattr(HybridQuery, leg, lambda *_args, **_kwargs: [])
        return ask(**{**legs, **options})


def _ask(world, found_by, question="설치 점검 보관 폐기 분해 절 나사 압력 습기 부품", packs=(PACK,), **options):
    found = _only(found_by, lambda **legs: world.dep.mcp(
        "ontology_query", question=question, pack_ids=list(packs), limit=20, **legs), **options)
    assert "error" not in found, found
    return found["results"]


def _evidence(results):
    return {item["node_id"]: item for item in results if item["node_id"].startswith("ev-")}


@pytest.mark.parametrize("rerank", [True, False])
def test_the_title_and_the_body_get_the_same_evidence(world, tmp_path, rerank):
    pack = _pack(tmp_path)
    world.load(pack)
    by_node, by_source = (_evidence(_ask(world, side, use_rerank=rerank)) for side in ("node", "source"))
    assert set(by_node) == set(by_source) == {c["id"] for c in pack.chunks}
    want = {"ev-both": FULL, "ev-row": {"source_ref": "https://example.org/a", "location": {"page": 3}},
            "ev-node": FROM_NODE, "ev-none": None, "ev-long": {"source_ref": "doi:10.1000/ab.1"}}
    for chunk in pack.chunks:
        key, body = chunk["id"], chunk["text"]
        node, source = by_node[key], by_source[key]
        assert source["text"] == body[:LIMIT]
        assert node["text"].startswith(source["text"])
        assert node["metadata"].get("provenance") == source["metadata"].get("provenance") == want[key], key
        assert node["metadata"]["document_id"] == source["metadata"]["document_id"] == chunk["document_id"]
        assert node["canonical"] == source["canonical"]
        assert node["canonical"]["document_id"] == chunk["document_id"]
        assert node.get("truncation") == source.get("truncation")
        if key != "ev-long":  # 300바이트가 글자의 가운데에서 끝난다.
            assert world.range(key).get("provenance") == want[key], key
    cut = by_node["ev-long"]["truncation"]
    assert cut["full_text_tool"] == "ontology_get_source_range"
    read = world.dep.mcp("ontology_get_source_range", source_locator=cut["source_locator"], offset_bytes=0,
                         length_bytes=len(LONG[:20].encode()))
    assert read["text"] == LONG[:20] and read["provenance"] == want["ev-long"]


@pytest.mark.parametrize("side", LEGS)
@pytest.mark.parametrize("rerank", [True, False])
def test_the_rank_does_not_change_and_each_result_reads_once(world, tmp_path, monkeypatch, side, rerank):
    world.load(_pack(tmp_path))
    rows, nodes = [], []
    read_row, read_node, own = world.dep.docs.get_source_scoped_exact, HybridQuery._read_node, query_mod._with_own_source
    monkeypatch.setattr(query_mod, "_with_own_source", lambda *args, **kw: rows.append(args[0]) or own(*args, **kw))
    monkeypatch.setattr(HybridQuery, "_read_node", lambda self, key, packs: nodes.append(key) or read_node(self, key, packs))
    exact = []
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", lambda key, packs: exact.append(key) or read_row(key, packs))
    read_rows = world.dep.docs.get_sources_scoped_exact  # 접기가 한 번에 읽은 것을 답도 쓴다(#1301).
    monkeypatch.setattr(world.dep.docs, "get_sources_scoped_exact", lambda keys, packs: exact.extend(keys) or read_rows(keys, packs))

    def ranking():
        return [(r["node_id"], r["score"], r["raw_score"], r["source"]) for r in _ask(world, side, use_rerank=rerank)]

    after = ranking()
    evidence = [key for key, *_ in after if key.startswith("ev-")]
    assert len(evidence) == 5
    if side == "node":
        assert set(rows) == {key for key, *_ in after}
        # 근거가 아닌 노드의 원문 행은 찾지 않는다.
        assert sorted(exact) == sorted(evidence)
    else:
        assert not [key for key in rows if key.startswith("ev-")]
        # 원문 행에 주소가 있어도 노드의 시각을 읽는다(#1295).
        assert sorted(key for key in nodes if key.startswith("ev-")) == sorted(evidence)
    assert len(nodes) == len(set(nodes)) and len(exact) == len(set(exact))
    monkeypatch.setattr(query_mod, "_with_own_source", lambda _key, parts, *args, **kw: parts)
    monkeypatch.setattr(HybridQuery, "_read_node", lambda *_args: None)
    assert ranking() == after


def _change_hits(monkeypatch, change):
    """벡터 갈래가 찾은 것을 고친다."""
    search = HybridQuery._vector_search
    monkeypatch.setattr(HybridQuery, "_vector_search", lambda *args, **kwargs: change(search(*args, **kwargs)))


def test_a_node_without_its_space_in_the_hit_is_read_once(world, monkeypatch):
    """옛 벡터 행에는 공간이 없다. 공간을 알려고 읽은 노드를 글과 출처에도 쓴다."""
    world.dep.mcp("ontology_add_node", node_id="ev-alone", space="evidence", node_type="Evidence", pack_id=PACK,
                  properties={"name": "밸브 사진", "provenance": FROM_NODE})
    read_node, nodes = HybridQuery._read_node, []
    read_row, rows = world.dep.docs.get_source_scoped_exact, []
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", lambda key, packs: rows.append(key) or read_row(key, packs))

    def without_space(hits):
        for hit in hits:
            hit.metadata = {key: value for key, value in hit.metadata.items() if key != "space"}
        return hits

    _change_hits(monkeypatch, without_space)
    monkeypatch.setattr(HybridQuery, "_read_node", lambda self, key, packs: nodes.append(key) or read_node(self, key, packs))
    [found] = _ask(world, "source", "밸브 사진")
    assert found["text"] == "밸브 사진" and found["metadata"]["provenance"] == FROM_NODE
    assert nodes == rows == ["ev-alone"]  # 벡터 갈래의 증명과 본문의 보충이 한 번 읽은 행을 함께 쓴다.


def test_a_row_with_any_origin_hides_the_origin_of_the_node(world, tmp_path, monkeypatch):
    """두 원문 행의 출처가 다르면 함께 가진 값이 없다. 그래도 노드의 출처로 바꾸지 않는다."""
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    for page, body in ((1, "나사를 푼다"), (2, "나사를 조인다")):
        pack.ev(f"part-{page}", doc, f"{page}쪽", body, {"node_id": "ev-whole"}, provenance={"source_ref": f"{page}.pdf"})
    pack.node("ev-whole", "전체", "TextEvidence", "evidence", {"provenance": FROM_NODE})
    world.load(pack)
    _change_hits(monkeypatch, lambda hits: [hit for hit in hits if hit.source_id != "ev-whole"])  # 노드의 벡터를 뺀다.
    assert "provenance" not in _evidence(_ask(world, "source", "나사"))["ev-whole"]["metadata"]
    for chunk in pack.chunks:
        del chunk["metadata"]["provenance"]
    world.load(pack, incremental=True)
    assert _evidence(_ask(world, "source", "나사"))["ev-whole"]["metadata"]["provenance"] == FROM_NODE
    # 이어 읽기도 그 결과의 노드에서 채운다.
    assert world.range("part-1")["provenance"] == world.range("part-2")["provenance"] == FROM_NODE
    # 쪽이 달라 버린 위치를 노드의 위치로 채우지 않는다. 두 행에서 같은 조는 남는다.
    for old, want in (({}, {}), ({"article": "제3조"}, {"location": {"article": "제3조"}})):
        for page, chunk in enumerate(pack.chunks, 1):
            chunk["metadata"].update(page=page, **old)
        world.load(pack, incremental=True)
        assert _evidence(_ask(world, "source", "나사"))["ev-whole"]["metadata"]["provenance"] == {
            "source_ref": "node.pdf", **want}


NODE = {"provenance": FULL}


@pytest.mark.parametrize("row, node, want", [
    ({"page": 3}, {"url": "https://example.org/a"}, {"source_ref": "https://example.org/a", "location": {"page": 3}}),
    ({"section_title": "점검"}, {"source_url": "https://example.org/b"},
     {"source_ref": "https://example.org/b", "location": {"section_title": "점검"}}),
    ({"page": 3}, NODE, {**FULL, "location": {"page": 3}}),
    ({}, NODE, FULL),
    ({"provenance": {"retrieved_at": "2026-01-01"}}, NODE, {**FULL, "retrieved_at": "2026-01-01"}),
    ({"url": "https://example.org/a"}, NODE, {"source_ref": "https://example.org/a"}),
])
def test_a_row_without_an_address_gets_the_other_fields_from_its_node(world, tmp_path, row, node, want):
    """쪽 번호만 적은 행의 출처는 아무것도 가리키지 못한다. 행이 적은 필드는 행의 것이다."""
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    pack.ev("ev-1", pack.resource("doc", "보기 설명서"), "설치 절", "나사를 푼다", row, node_props=node)
    world.load(pack)
    for side in LEGS:
        assert _evidence(_ask(world, side, "설치 절 나사를 푼다"))["ev-1"]["metadata"]["provenance"] == want, side
    assert _evidence(world.dep.mcp("ontology_query", question="설치 절 나사를 푼다", pack_ids=[PACK])["results"])[
        "ev-1"]["metadata"]["provenance"] == want
    assert world.range("ev-1")["provenance"] == want


def test_the_document_of_the_row_resolves_when_the_one_of_the_node_does_not(world, tmp_path):
    """그래프로 찾아도 원문을 붙이면 그 행의 문서가 두 자리에 나온다."""
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    pack.ev("ev-1", doc, "설치 절", "나사를 푼다", node_props={"document_id": "archive-key"})
    world.load(pack)
    made = world.dep.mcp("ontology_add_edge", from_space="resource", from_id=doc, relation="contains",
                         to_space="evidence", to_id="ev-1", pack_id=PACK)
    assert not made.get("error"), made
    with pytest.MonkeyPatch.context() as patch:
        for leg in ("_vector_search", "_fts_search"):
            patch.setattr(HybridQuery, leg, lambda *_args, **_kwargs: [])
        found = world.dep.mcp("ontology_query", question="보기 설명서", pack_ids=[PACK])
    found = _evidence(found["results"])["ev-1"]
    assert found["source"] == "graph" and found["metadata"]["document_id"] == doc
    assert found["canonical"]["document_id"] == doc
    assert "_query_row_document_id" not in found
    for side in LEGS:
        assert _evidence(_ask(world, side, "설치 절 나사를 푼다"))["ev-1"]["canonical"]["document_id"] == doc


def test_an_unproven_row_does_not_get_the_origin_of_the_node(world, tmp_path, monkeypatch):
    """원문 저장소가 답하지 않으면 행이 출처를 적지 않은 것인지 알 수 없다."""
    world.load(_pack(tmp_path))
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", _raise)
    found = _evidence(_ask(world, "source"))
    assert found["ev-node"]["text"] and "provenance" not in found["ev-node"]["metadata"]


@SQLITE
@pytest.mark.parametrize("packs", [(OTHER,), (PACK, OTHER)])
def test_the_row_and_the_node_of_another_pack_are_not_joined(tmp_path, monkeypatch, packs):
    """같은 id의 원문 행과 노드가 다른 팩의 것이다. 두 팩을 함께 읽을 수 있어도 섞지 않는다.

    쓰기 도구는 이런 짝을 거부하므로 저장소에 바로 쓴다.
    """
    env = SearchEnv(tmp_path / "store", monkeypatch, install=False)
    try:
        env.seed_node("ev-1", pack=OTHER, space="evidence", node_type="TextUnit",
                      props={"name": "omega 폐기 절", "provenance": FROM_NODE})
        env.seed_source("ev-1", "zz-near omega 부품을 버린다", pack=PACK, space="evidence")
        node, source = (_evidence(_only(side, lambda **legs: env.query("omega", limit=20, pack_ids=list(packs), **legs))
                                  ["results"]).get("ev-1") for side in LEGS)
        assert node["text"] == "omega 폐기 절" and node["metadata"]["provenance"] == FROM_NODE
        assert (source is not None) == (PACK in packs)
        both = _evidence(env.query("omega", limit=20, pack_ids=list(packs))["results"])["ev-1"]
        assert both["metadata"].get("provenance") == (None if PACK in packs else FROM_NODE)
        if source is not None:
            assert both["text"] == source["text"]
            assert both["canonical"]["resolved"] is False
            assert source["text"] == "zz-near omega 부품을 버린다" and "provenance" not in source["metadata"]
    finally:
        env.close()


@SQLITE
def test_only_the_row_in_the_nodes_pack_gets_its_origin(tmp_path, monkeypatch):
    env = SearchEnv(tmp_path / "store", monkeypatch, install=False)
    try:
        env.seed_node("ev-1", space="evidence", node_type="TextUnit", props={"name": "x", "provenance": FROM_NODE})
        env.seed_source("row-a", "zz-near omega alpha", node_id="ev-1", space="evidence")
        env.seed_source("row-b", "zz-near omega beta", node_id="ev-1", space="evidence", pack=OTHER)
        for packs in ([PACK], [PACK, OTHER]):
            rows = _only("source", lambda packs=packs, **legs: env.query("omega", limit=20, pack_ids=packs, **legs))["results"]
            want = {"ev-1": FROM_NODE, "row-b": None} if OTHER in packs else {"ev-1": FROM_NODE}
            assert len(rows) == len(want)
            assert {r["node_id"]: r["metadata"].get("provenance") for r in rows} == want
    finally:
        env.close()


@SQLITE
def test_a_filter_of_spaces_also_limits_what_is_added(tmp_path, monkeypatch):
    env = SearchEnv(tmp_path / "store", monkeypatch, install=False)
    try:
        env.seed_node("ev-1", space="evidence", node_type="TextUnit", props={"name": "omega 제목"})
        env.seed_source("ev-1", "zz-near omega 주장", space="claim")
        env.seed_node("ev-3", space="evidence", node_type="TextUnit", props={"name": "omega 옛것"})
        env.seed_source("ev-3", "zz-near omega 공간 없는 행", space="")
        env.seed_node("ev-2", space="concept", node_type="Concept", props={"name": "x", "provenance": FROM_NODE})
        env.seed_source("ev-2", "zz-near omega 근거", space="evidence")

        def ask(side, **args):
            return _evidence(_only(side, lambda **legs: env.query("omega", limit=20, **legs), **args)["results"])

        assert ask("node")["ev-1"]["text"] == "zz-near omega 주장\nomega 제목"
        assert ask("node", spaces=["evidence"])["ev-1"]["text"] == "omega 제목"
        assert ask("node")["ev-3"]["text"] == "zz-near omega 공간 없는 행\nomega 옛것"
        assert ask("node", spaces=["evidence"])["ev-3"]["text"] == "omega 옛것"  # 원문 검색도 이런 행을 거른다.
        assert ask("source")["ev-2"]["metadata"]["provenance"] == FROM_NODE
        assert "provenance" not in ask("source", spaces=["evidence"])["ev-2"]["metadata"]
    finally:
        env.close()


def _raise(*_args, **_kwargs):
    raise RuntimeError("injected")


@pytest.mark.parametrize("change", [
    None, _raise,
    lambda row: {**row, "metadata": {**row["metadata"], "pack_id": "other"}},
    lambda row: {**row, "source_id": "ev-other"},
    lambda row: {**row, "text": "", "_source_classification": {
        **row["_source_classification"], "text": "", "text_digest": strict_utf8_digest("")}},
    lambda row: {**row, "text": None},
], ids=["no row", "failed read", "other pack", "other id", "empty", "no text"])
def test_a_row_that_proves_nothing_leaves_the_answer_of_the_node(world, tmp_path, monkeypatch, change):
    world.load(_pack(tmp_path))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(query_mod, "_with_own_source", lambda _key, parts, *args, **kw: parts)
        before = _ask(world, "node")
    read = world.dep.docs.get_source_scoped_exact

    def changed(key, packs):
        if change is None or change is _raise:
            return None if change is None else change()
        return change(read(key, packs))

    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", changed)
    monkeypatch.setattr(world.dep.docs, "get_sources_scoped_exact", lambda keys, packs: {key: changed(key, packs) for key in keys})
    assert _ask(world, "node") == before
    assert _evidence(before)["ev-node"]["metadata"]["provenance"] == FROM_NODE


def test_a_node_without_a_row_and_a_node_of_another_space_stay_as_they_are(world):
    dep = world.dep
    dep.mcp("ontology_add_node", node_id="ev-alone", space="evidence", node_type="Evidence", pack_id=PACK,
            properties={"name": "밸브 사진", "document_id": "archive-key"})
    dep.mcp("ontology_add_node", node_id="ev-concept", space="concept", node_type="Concept", pack_id=PACK,
            properties={"name": "밸브"})
    rows = world.file([{"id": "ev-concept", "text": "밸브를 연다", "metadata": {"url": "https://example.org/a"}}])
    from opencrab.pack import load as pack_load

    with principal_scope(dep.principal):
        assert pack_load.load_chunks(PACK, rows, dep.vec, dep.docs, sql=dep.sql)
    found = _evidence(_ask(world, "node", "밸브 사진"))
    assert found["ev-alone"]["text"] == "밸브 사진"  # 문서의 id가 아닌 값은 canonical에 없다(#1150).
    assert found["ev-alone"]["canonical"]["document_id"] is None
    assert found["ev-concept"]["text"] == "밸브" and "provenance" not in found["ev-concept"]["metadata"]


def test_a_single_write_gives_the_same_answer_on_both_sides(world):
    dep = world.dep
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="나사를 조인다", source_id="ev-1",
                     metadata={"title": "조립", "pmid": 123}, pack_id=PACK)
    by_node, by_source = (_evidence(_ask(world, side, "조립 나사를 조인다"))["ev-1"] for side in ("node", "source"))
    assert by_node["text"].startswith("나사를 조인다") and by_source["text"] == "나사를 조인다"
    assert by_node["metadata"]["provenance"] == by_source["metadata"]["provenance"] == {"source_ref": "pmid:123"}


@SQLITE
@pytest.mark.parametrize("space, kind", [("evidence", "TextUnit"), ("resource", "Document")])
def test_a_revision_gives_its_body_on_both_sides(tmp_path, monkeypatch, space, kind):
    env = SearchEnv(tmp_path / "store", monkeypatch)
    try:
        body = "zz-near omega " + "긴 조문 " * LIMIT
        entry = law_item(body=body.strip())
        entry["target"].update(space=space, node_type=kind)
        entry["content"]["node_type"] = kind
        entry["content"]["properties"].update({"title": "omega 조문", "provenance": FULL})
        revision = env.record(batch(entry))["items"][0]["content_id"]
        node, source = (revisions(_only(side, lambda **legs: env.query("omega", limit=20, **legs)))[revision]
                        for side in LEGS)
        assert node["text"] == source["text"] == body[:LIMIT]
        assert node["truncation"] == source["truncation"]
        assert node["truncation"]["full_text_tool"] == "ontology_get_source_range"
        assert node["metadata"]["provenance"] == source["metadata"]["provenance"] == FULL
        assert node["version"] == source["version"]
    finally:
        env.close()
