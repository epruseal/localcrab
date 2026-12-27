"""청크와 근거가 어느 원본의 어디에서 왔는지 적는 ``provenance``(#1092). 지어낸 자료만 쓴다.

- 적은 값이 검색 결과, 원문 구간, 단건 조회, 내보내기, 포크에서 같다. 세 저장 배치에서 같다.
- 적지 않은 팩의 저장 결과와 증분 비교는 바뀌지 않는다.
- 옛 이름으로 적은 주소와 위치는 읽을 때 같은 모양으로 나온다.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.common import provenance
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.query import HybridQuery, _collect_parts, _property_text
from opencrab.ontology.reranker import _item_text
from opencrab.ontology.result_text import ResultParts, origin, show
from opencrab.pack import load as pack_load
from opencrab.pack.build import Pack
from opencrab.pack.fork_remap import remap_props
from opencrab.pack.gates.score import grade_pack
from opencrab.pack.move import _retag
from opencrab.pack.neo4j_export import export_neo4j_opencrab_ingest
from opencrab.pack.normalize import transform_chunk_meta, transform_node
from opencrab.pack.ownership import create_pack
from opencrab.pack.schema import PackSchemaError
from opencrab.pack.source_writer import write_source
from opencrab.services.result_caps import cap_query_item
from opencrab.stores._source_integrity import strict_utf8_digest
from opencrab.stores._vector_base import sanitize_metadata
from tests._version_env import PACK
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment

FULL = {
    "source_ref": "https://example.org/manual.pdf",
    "location": {"page": 12, "section": "3.2 설치", "char_start": 480, "char_end": 612, "box": [1.5, 2, 30, 4]},
    "retrieved_at": "2026-12-01T09:00:00Z",
    "extracted_by": {"name": "example-ocr", "version": "1.4"},
    "source_version": {"id": "2판", "modified_at": "2026-11-20", "sha256": "ab" * 32},
}
SQLITE_MODES = ["five", "single"]
MODES = [*SQLITE_MODES, pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))]


# ───────────────────── 모양과 읽기 규칙 ─────────────────────


def test_a_full_object_has_no_problem():
    assert provenance.problems(FULL) == []
    assert provenance.filled(FULL) == set(provenance.FIELDS)
    assert provenance.problems({}) == []


@pytest.mark.parametrize("value, words", [
    ("p. 3", "must be an object"),
    ({"url": "x"}, "unknown field 'url'"),
    ({"source_ref": 3}, "source_ref must be a string"),
    ({"retrieved_at": 20261201}, "retrieved_at must be a string"),
    ({"retrieved_at": "어제"}, "retrieved_at must be an ISO 8601"),
    ({"location": "p. 3"}, "location must be an object"),
    ({"location": {"page": True}}, "location.page must be int or str"),
    ({"location": {"section": 3}}, "location.section must be str"),
    ({"location": {"char_start": 9, "char_end": 3}}, "must be a range"),
    ({"location": {"char_start": -1, "char_end": 3}}, "must be a range"),
    ({"location": {"char_start": -1}}, "must be a range"),
    ({"location": None}, "location must be an object"),
    ({"extracted_by": "ocr"}, "extracted_by must be an object"),
    ({"extracted_by": {"tool": "ocr"}}, "unknown field extracted_by.tool"),
    ({"source_version": {"modified_at": "작년"}}, "source_version.modified_at must be an ISO 8601"),
])
def test_a_wrong_shape_is_named(value, words):
    [found] = provenance.problems(value)
    assert words in found


@pytest.mark.parametrize("name", ["source_url", "url", "source_ref", "source_doc", "source", "source_id", "source_key",
                                  "sourceKey"])
def test_each_old_name_of_the_address(name):
    assert provenance.read({name: "docs/a.md"}, "p", "c1") == {"source_ref": "docs/a.md"}


def test_the_address_names_have_an_order():
    names = list(provenance.ADDRESS_NAMES)
    metadata = {name: f"by-{name}" for name in reversed(names)}
    for name in names:
        assert provenance.read(metadata) == {"source_ref": f"by-{name}"}
        del metadata[name]


@pytest.mark.parametrize("metadata", [
    {"source": "p"}, {"source_id": "c1"}, {"source_id": "n", "node_id": "n"}, {"source": "pack_ingest"}, {"source": "obsidian"}, {"url": ""}, {"url": "  "}, {"url": None}, {"url": 3}, {"url": ["a"]},
    {"doi": ""}, {"doi": "10"}, {"doi": "['10.1/x', '10.2/y']"}, {"doi": ["10.1/x"]}, {"pmid": "PMC9"}, {"pmcid": 9},
    {"pmid": 0.5}, {"pmid": True}, {"doi": "c1"}, {"page": 1.5}, {"page": [1]}, {"page": True},
    {"char_start": 0, "char_end": 40}, {"date": "2026-01-01", "text_sha256": "ab"}, {},
])
def test_what_is_not_an_origin(metadata):
    assert provenance.read(metadata, "p", "c1") is None


def test_old_places_keep_their_names_and_values():
    places = {"locator": {"line": 3}, "article": "제3조", "hang": 0, "section": "1", "pages": [1, 2], "sec_index": 0,
              "part": "가", "turn_index": 7, "segment_id": "s1", "section_title": "설치", "page": 12}
    assert provenance.read({**places, "char_start": 0, "title": "x"}) == {"location": places}
    assert provenance.read({"article": "", "hang": None, "pages": []}) is None


@pytest.mark.parametrize("metadata, want", [
    ({"doi": "10.1000/ab.1"}, "doi:10.1000/ab.1"),
    ({"doi": "https://doi.org/10.1000/ab.1"}, "doi:10.1000/ab.1"),
    ({"doi": "doi.org/10.1000/ab.1"}, "doi:10.1000/ab.1"),
    ({"pmid": "https://example.org/123"}, "https://example.org/123"),
    ({"doi": "unknown", "pmid": 123}, "pmid:123"),
    ({"doi": "doi:10.1000/ab.1"}, "doi:10.1000/ab.1"),
    ({"doi": "DOI: 10.1000/ab.1"}, "doi:10.1000/ab.1"),
    ({"pmid": 123}, "pmid:123"),
    ({"pmid": " 123 "}, "pmid:123"),
    ({"pmcid": "PMC9"}, "pmcid:PMC9"),
    ({"pmcid": "PMC9", "pmid": "1", "doi": "10.1/x"}, "doi:10.1/x"),
    ({"pmid": "1", "doi": ""}, "pmid:1"),
    ({"doi": "10.1/x", "sourceKey": "archive"}, "archive"),  # 주소가 있으면 번호는 쓰지 않는다.
])
def test_the_number_of_a_paper_is_an_address_when_no_other_is(metadata, want):
    """#1156. 번호는 이름을 앞에 붙여야 무엇의 번호인지 안다."""
    assert provenance.read(metadata, "p", "c1") == {"source_ref": want}
    assert provenance.read({**metadata, "provenance": {"source_ref": "a.pdf"}}, "p", "c1") == {"source_ref": "a.pdf"}


def test_the_stored_object_wins_field_by_field():
    old = {"url": "https://example.org/old", "article": "제3조"}
    assert provenance.read({"provenance": FULL, **old}) == FULL
    assert provenance.read({"provenance": {"source_ref": "new"}, **old}) == {
        "source_ref": "new", "location": {"article": "제3조"}}
    assert provenance.read({"provenance": {"source_ref": "", "x": 1}, **old}) == {
        "source_ref": "https://example.org/old", "x": 1, "location": {"article": "제3조"}}
    # 객체가 아닌 값은 출처가 아니다. 옛 이름은 그대로 채운다.
    for other in ("p. 3", ["a"], 3, True):
        assert provenance.read({"provenance": other}) is None
        assert provenance.read({"provenance": other, **old}) == {
            "source_ref": "https://example.org/old", "location": {"article": "제3조"}}


# ───────────────────── 저장 규칙과 색인용 글 ─────────────────────


def test_only_the_object_is_kept_and_other_nested_values_change_as_before():
    values = {"a": {"b": 1}, "xs": [1, 2], "none": None, "n": 1.5}
    chunk = {"id": "c1", "document_id": "d", "metadata": {**values, "provenance": FULL}}
    assert transform_chunk_meta("p", chunk) == {
        "a": "{'b': 1}", "xs": "[1, 2]", "n": 1.5, "provenance": FULL, "pack_id": "p", "source": "p", "document_id": "d"}
    node = {"id": "n1", "label": "근거", "node_type": "Evidence", "space": "evidence"}
    kept = transform_node("p", {**node, "properties": {**values, "provenance": FULL}})[3]
    plain = transform_node("p", {**node, "properties": values})[3]
    assert kept == {**plain, "provenance": FULL}
    assert (plain["a"], plain["xs"], plain["none"]) == ('{"b": 1}', [1, 2], "")
    # 옛 생산자처럼 최상위에 펼친 것도 같다.
    assert transform_node("p", {**node, "provenance": FULL})[3]["provenance"] == FULL


@pytest.mark.parametrize("value, stored", [
    ("p. 3", "p. 3"), (["a"], "['a']"), (3, 3), ({"location": {"x": float("nan")}}, "{'location': {'x': nan}}"),
])
def test_a_value_that_cannot_stay_an_object_changes_as_before(value, stored):
    assert transform_chunk_meta("p", {"metadata": {"provenance": value}})["provenance"] == stored


def test_the_index_text_has_no_origin():
    node = {"node_id": "n1", "node_type": "Evidence", "properties": {"name": "근거", "provenance": FULL}}
    assert _node_text(node) == _node_text({**node, "properties": {"name": "근거"}})
    # 객체가 아닌 값은 전에 색인한 글과 같아야 한다.
    assert "p. 3" in _node_text({**node, "properties": {"name": "근거", "provenance": "p. 3"}})


# ───────────────────── 만드는 쪽과 적재 전 검사 ─────────────────────


def _pack(tmp_path, full=FULL):
    """근거 넷: 다섯 필드를 모두 적은 것, 옛 이름 둘, 아무것도 없는 것."""
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서", props={"article": "문서의 조"})
    pack.ev("ev-full", doc, "설치 절", "전원을 끄고 나사를 푼다", provenance=full)
    pack.ev("ev-law", doc, "점검 절", "압력을 점검하고 기록한다", {"source_url": "https://example.org/a", "article": "제3조"})
    pack.ev("ev-file", doc, "보관 절", "그늘에 보관하고 습기를 막는다", {"source": "docs/b.md", "locator": "p. 4"})
    pack.ev("ev-none", doc, "폐기 절", "부품을 나눠서 버린다")
    return pack


def test_the_builder_writes_both_rows_and_refuses_a_wrong_shape(tmp_path):
    pack = _pack(tmp_path)
    [chunk] = [c for c in pack.chunks if c["id"] == "ev-full"]
    [node] = [n for n in pack.nodes if n["id"] == "ev-full"]
    assert chunk["metadata"]["provenance"] == node["properties"]["provenance"] == FULL
    assert all(not {"char_start", "char_end"} & c["metadata"].keys() for c in pack.chunks)
    before = len(pack.nodes), len(pack.chunks), len(pack.edges)
    with pytest.raises(PackSchemaError, match="unknown field 'url'"):
        pack.ev("ev-bad", "doc", "틀린 절", "글", provenance={"url": "x"})
    assert (len(pack.nodes), len(pack.chunks), len(pack.edges)) == before


def test_the_builder_copies_the_object(tmp_path):
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    base = {"source_ref": "a.pdf", "location": {}}
    for page in (1, 2):
        base["location"]["page"] = page
        pack.ev(f"ev-{page}", doc, f"{page}쪽", f"글 {page}", provenance=base)
    assert [c["metadata"]["provenance"]["location"]["page"] for c in pack.chunks] == [1, 2]
    assert [n["properties"]["provenance"]["location"]["page"] for n in pack.nodes if n["id"].startswith("ev-")] == [1, 2]


def _write(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


CHUNK_COUNTS = {"source_ref": (1, 2), "location": (1, 2), "retrieved_at": (1, 0), "extracted_by": (1, 0),
                "source_version": (1, 0)}
NODE_COUNTS = {name: (1, 0) for name in provenance.FIELDS}


def _counts(part):
    return {name: (count["stored"], count["old_names"]) for name, count in part["fields"].items()}


def test_the_grade_reports_the_counts_and_keeps_the_score(tmp_path):
    pack = _pack(tmp_path)
    folder = tmp_path / "files"
    folder.mkdir()
    for name, rows in (("nodes", pack.nodes), ("edges", pack.edges), ("chunks", pack.chunks)):
        _write(folder / f"{name}.jsonl", rows)
    with_origin = grade_pack(folder)
    found = with_origin["provenance"]
    assert (found["chunks"]["rows"], found["evidence_nodes"]["rows"]) == (4, 4)
    assert _counts(found["chunks"]) == CHUNK_COUNTS and _counts(found["evidence_nodes"]) == NODE_COUNTS
    assert any("source_ref 1+2/4" in line for line in with_origin["report"])
    for rows, key in ((pack.nodes, "properties"), (pack.chunks, "metadata")):
        for row in rows:
            (row.get(key) or {}).pop("provenance", None)
    pack.chunks[0]["metadata"]["provenance"] = {"url": "x"}
    _write(folder / "nodes.jsonl", pack.nodes)
    _write(folder / "chunks.jsonl", pack.chunks)
    without = grade_pack(folder)
    assert without["provenance"]["chunks"]["invalid"] == 1
    assert {k: without[k] for k in ("total", "sections", "gaps")} == {k: with_origin[k] for k in ("total", "sections", "gaps")}
    # 속성이 객체가 아닌 노드도 센다. 보고서는 끝까지 나온다.
    for broken in (["x"], "bad", 3):
        next(n for n in pack.nodes if n["id"] == "ev-none")["properties"] = broken
        _write(folder / "nodes.jsonl", pack.nodes)
        assert grade_pack(folder)["provenance"]["evidence_nodes"]["rows"] == 4


# ───────────────────── 저장부터 읽기까지 ─────────────────────


class _World:
    def __init__(self, dep, tmp_path):
        self.dep, self.tmp_path, self.count = dep, tmp_path, 0

    def file(self, rows):
        self.count += 1
        return _write(self.tmp_path / f"in{self.count}.jsonl", rows)

    def load(self, pack, *, incremental=False):
        """노드와 청크를 적재하고 (노드의 반환값, 청크의 반환값)을 준다."""
        dep = self.dep
        nodes, chunks = self.file(pack.nodes), self.file(pack.chunks)
        with principal_scope(dep.principal):
            if not incremental:
                return (pack_load.load_nodes(PACK, nodes, dep.builder, {}),
                        pack_load.load_chunks(PACK, chunks, dep.vec, dep.docs, sql=dep.sql))
            live = pack_load.live_pack_state(PACK, dep.graph, dep.docs, dep.vec)
            return (pack_load.load_nodes_incremental(PACK, nodes, dep.builder, {}, live["nodes"], dep.graph, dep.docs,
                                                     live["doc_node_spaces"], vec=dep.vec, sql=dep.sql),
                    pack_load.load_chunks_incremental(PACK, chunks, dep.vec, dep.docs, live["chunks"], sql=dep.sql))

    def results(self, question, pack=PACK, **options):
        found = self.dep.mcp("ontology_query", question=question, pack_ids=[pack], limit=20, **options)
        return {item["node_id"]: item["metadata"] for item in found["results"]}

    def range(self, source_id, pack=PACK):
        row = self.dep.docs.get_source_scoped_exact(source_id, [pack])
        locator = {"version": "1", "source_id": source_id, "pack_id": pack, "source_digest": strict_utf8_digest(row["text"])}
        return self.dep.mcp("ontology_get_source_range", source_locator=locator, offset_bytes=0, length_bytes=300)

    def exported(self, pack=PACK):
        out = self.tmp_path / "ingest.jsonl"
        export_neo4j_opencrab_ingest(self.dep.graph, out, pack_id=pack, scope=frozenset({pack}))
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        return {row["payload"]["id"]: row["payload"]["properties"] for row in rows if row["kind"] == "node"}


@pytest.fixture(params=MODES)
def world(request, tmp_path, monkeypatch):
    dep = Deployment(tmp_path / "store", monkeypatch, request.param)
    try:
        yield _World(dep, tmp_path)
    finally:
        dep.close()


@pytest.mark.parametrize("incremental", [False, True])
def test_every_reader_gives_the_written_value(world, tmp_path, incremental):
    world.load(_pack(tmp_path), incremental=incremental)
    for rerank in (True, False):
        found = world.results("나사 점검 습기 부품", use_rerank=rerank)
        assert found["ev-full"]["provenance"] == FULL
        assert found["ev-law"]["provenance"] == {"source_ref": "https://example.org/a", "location": {"article": "제3조"}}
        assert found["ev-file"]["provenance"] == {"source_ref": "docs/b.md", "location": {"locator": "p. 4"}}
        assert "provenance" not in found["ev-none"]
        assert found["ev-law"]["article"] == "제3조"  # 옛 이름은 그대로 둔다.
        assert all("provenance" not in meta for node, meta in found.items() if not node.startswith("ev-"))
    assert world.range("ev-full")["provenance"] == FULL
    assert world.range("ev-law")["provenance"]["location"] == {"article": "제3조"}
    assert "provenance" not in world.range("ev-none")
    assert world.dep.mcp("ontology_get_node", node_id="ev-full")["properties"]["provenance"] == FULL
    assert "provenance" not in world.dep.mcp("ontology_get_node", node_id="ev-law")["properties"]
    assert world.exported()["ev-full"]["provenance"] == FULL


def test_a_node_without_a_source_row_gives_its_own_origin(world):
    add = {"space": "evidence", "node_type": "Evidence", "pack_id": PACK}
    world.dep.mcp("ontology_add_node", node_id="ev-node", properties={"name": "밸브 사진", "provenance": FULL}, **add)
    world.dep.mcp("ontology_add_node", node_id="ev-old", properties={"name": "밸브 도면", "url": "https://example.org/v"}, **add)
    world.dep.mcp("ontology_add_node", node_id="con", space="concept", node_type="Concept", pack_id=PACK,
                  properties={"name": "밸브", "section": "정비", "url": "https://example.org/w"})
    # 원문 행이 없는 노드를 두 다리가 함께, 벡터만, BM25만 찾은 경우와 재정렬하지 않은 경우다.
    legs_and_options = [((), {}), ((), {"use_bm25": False}), (("_vector_search", "_graph_expand"), {}),
                        ((), {"use_rerank": False})]
    for silent, legs in legs_and_options:
        with pytest.MonkeyPatch.context() as patch:
            for leg in silent:
                patch.setattr(HybridQuery, leg, lambda *_args, **_kwargs: [])
            found = world.results("밸브", **legs)
        assert found["ev-node"]["provenance"] == FULL, legs
        assert found["ev-old"]["provenance"] == {"source_ref": "https://example.org/v"}, legs
        assert "provenance" not in found["con"], legs
    text = {i["node_id"]: i["text"] for i in world.dep.mcp("ontology_query", question="밸브", pack_ids=[PACK])["results"]}
    assert "example-ocr" not in text["ev-node"]


def test_a_node_that_only_the_graph_found_gives_its_origin(world):
    add = {"node_type": "Evidence", "space": "evidence", "pack_id": PACK}
    world.dep.mcp("ontology_add_node", node_id="ev-a", properties={"name": "밸브"}, **add)
    world.dep.mcp("ontology_add_node", node_id="doc", space="resource", node_type="Document", pack_id=PACK,
                  properties={"title": "도면", "provenance": {"source_ref": "doc.pdf"}})
    made = world.dep.mcp("ontology_add_edge", from_space="resource", from_id="doc", relation="contains",
                         to_space="evidence", to_id="ev-a", pack_id=PACK)
    assert not made.get("error"), made
    with pytest.MonkeyPatch.context() as patch:
        real = HybridQuery._vector_search
        patch.setattr(HybridQuery, "_vector_search",
                      lambda *args, **kwargs: [hit for hit in real(*args, **kwargs) if hit.node_id == "ev-a"])
        found = world.results("밸브", use_bm25=False)
    assert found["doc"]["provenance"] == {"source_ref": "doc.pdf"} and "provenance" not in found["ev-a"]


def test_the_same_pack_again_changes_no_row(world, tmp_path):
    pack = _pack(tmp_path)
    for chunk in pack.chunks:  # 전의 함수가 만든 파일
        chunk["metadata"].update(char_start=0, char_end=len(chunk["text"]))
    world.load(pack)
    calls = len(world.dep.embedder.calls)
    nodes, chunks = world.load(pack, incremental=True)
    assert tuple(nodes[:2]) == (0, 0) and tuple(chunks[:5]) == (0, 0, 0, 4, 0)
    # 새 함수로 다시 만든 파일은 청크의 속성을 한 번 다시 쓰고, 임베딩은 하지 않는다.
    for changed, same in ((4, 0), (0, 4)):
        nodes, chunks = world.load(_pack(tmp_path), incremental=True)
        assert tuple(nodes[:2]) == (0, 0) and tuple(chunks[:5]) == (0, 0, changed, same, 0)
    assert len(world.dep.embedder.calls) == calls


def test_a_new_origin_is_a_change_without_a_new_embedding(world, tmp_path):
    world.load(_pack(tmp_path))
    calls = len(world.dep.embedder.calls)
    moved = {**FULL, "location": {"page": 13}}
    nodes, chunks = world.load(_pack(tmp_path, moved), incremental=True)
    assert tuple(chunks[:5]) == (0, 0, 1, 3, 0)
    assert len(world.dep.embedder.calls) == calls
    assert world.results("나사")["ev-full"]["provenance"] == moved
    assert world.dep.mcp("ontology_get_node", node_id="ev-full")["properties"]["provenance"] == moved


def test_a_fork_keeps_the_origin(world, tmp_path):
    world.load(_pack(tmp_path))
    made = world.dep.mcp("pack_fork", pack_id=PACK, new_pack_id="p-fork")
    assert not made.get("error"), made
    found = [meta for meta in world.results("나사", pack="p-fork").values() if meta.get("provenance") == FULL]
    assert len(found) == 1
    assert [p["provenance"] for p in world.exported("p-fork").values() if "provenance" in p] == [FULL]


def _origins(rows, node=None, space="evidence", limit=4000):
    """원문 행 (행 id, 글, 출처)와 함께 맞은 노드의 속성으로 결과의 출처를 고른다."""
    parts = ResultParts(from_node=node is not None, props=node, space=space)
    for row, body, found in rows:
        parts.bodies.append((body, None))
        parts.rows[row, body] = {"provenance": found}
    return origin("e", parts, node, "p", limit)


def test_the_shown_rows_give_the_origin():
    a, b = {"source_ref": "A.pdf", "location": {"page": 1}}, {"source_ref": "A.pdf", "location": {"page": 2}}
    node = {"provenance": {"source_ref": "B.pdf"}, "section": "B-2"}
    assert _origins([("r1", "글 하나", a)], node) == a
    assert _origins([("r1", "글 하나", a), ("r2", "글 둘", b)], node) == {"source_ref": "A.pdf"}
    assert _origins([("r1", "글 하나", a), ("r2", "글 둘", {"source_ref": "C.pdf"})], node) is None
    assert _origins([("r1", "글 하나", a), ("r2", "글 둘", None)], node) is None
    # 다른 글에 들어 있어 따로 보이지 않는 글의 행은 보지 않는다.
    assert _origins([("r1", "글 하나, 둘", a), ("r2", "글 하나", b)], node) == a
    assert _origins([("r1", "글 하나와 둘", a), ("r2", "글 하나", b)], node) == {"source_ref": "A.pdf"}
    assert _origins([("r1", "글 하나", None)], node) == {"source_ref": "B.pdf", "location": {"section": "B-2"}}
    assert _origins([], {"section": "B-2"}) == {"location": {"section": "B-2"}}
    assert _origins([], {"section": "B-2"}, space="concept") is None
    assert _origins([], node, space="concept") == {"source_ref": "B.pdf"}
    assert _origins([], {"provenance": "p. 3"}, space="concept") is None
    assert _origins([], {"space": "evidence", "section": "B-2"}, space=None) == {"location": {"section": "B-2"}}


def test_only_the_rows_that_the_text_shows_count():
    a, b, short, long = {"source_ref": "A.pdf"}, {"source_ref": "B.pdf"}, "나사", "가" * 40
    # 온 낱말로 들어 있는 짧은 글은 순서와 관계없이 한 번만 보인다.
    assert _origins([("r1", short, a), ("r2", "나사 조립", b)]) == b
    assert _origins([("r1", "나사 조립", a), ("r2", short, b)]) == a
    # 상한 뒤로 잘려 보이지 않는 글의 행은 세지 않는다.
    assert _origins([("r1", long, a), ("r2", long + " 꼬리말", b)], limit=40) == b
    # 긴 글이 짧은 글을 다 보이지 못하고 잘리면 짧은 글을 보인다(#1357).
    assert _origins([("r1", long, a), ("r2", "머리말 " + long, b)], limit=40) == a
    assert _origins([("r1", long, a), ("r2", "다른 글", b)], limit=40) == a
    assert _origins([("r1", long, a), ("r2", "다른 글", b)], limit=42) is None
    assert _origins([("r1", long, a), ("r2", "다른 글", b)], {"name": "x"}, limit=40) == a


def test_the_node_keeps_its_own_space():
    """같은 id의 원문 행은 evidence, 노드는 concept이다."""
    row = {"source": "vector", "node_id": "e", "text": "글", "metadata": {"space": "evidence", "pack_id": "p"}}
    node = {"source": "bm25", "node_id": "e", "text": "색인용 글", "space": "concept", "properties": {"url": "node.pdf"}}
    parts = _collect_parts([[row], [node]], first_only=False)["e"]
    assert origin("e", parts, parts.props, "p", 4000) is None
    parts = _collect_parts([[{**row, "metadata": {"space": "claim"}}], [{**node, "space": "evidence"}]], first_only=False)["e"]
    assert origin("e", parts, parts.props, "p", 4000) == {"source_ref": "node.pdf"}


@pytest.mark.parametrize("stored", [FULL, None])
def test_a_node_with_the_same_id_does_not_change_the_origin_of_the_text(world, tmp_path, stored):
    """원문 행과 노드가 id를 나눠 쓴다. 병합은 뒤에 온 노드의 속성으로 앞의 것을 덮는다."""
    pack = _pack(tmp_path)
    [node] = [n for n in pack.nodes if n["id"] == "ev-full"]
    node["properties"] = {"provenance": {"source_ref": "B.pdf"}, "section": "B-2"}
    [chunk] = [c for c in pack.chunks if c["id"] == "ev-full"]
    if stored is None:
        del chunk["metadata"]["provenance"]
        chunk["metadata"]["url"] = "https://example.org/chunk"
    world.load(pack)
    [doc] = [n["id"] for n in pack.nodes if n["label"] == "보기 설명서"]
    made = world.dep.mcp("ontology_add_edge", from_space="resource", from_id=doc, relation="contains",
                         to_space="evidence", to_id="ev-full", pack_id=PACK)
    assert not made.get("error"), made
    expand = HybridQuery._graph_expand
    for rerank in (True, False):
        with pytest.MonkeyPatch.context() as patch:
            # 확장은 앞의 몇 개에서만 시작한다. 뒤로 밀린 행의 노드는 그래프가 다시 찾는다. 문서에서만 시작한 경우로 만든다.
            patch.setattr(HybridQuery, "_graph_expand",
                          lambda self, _anchors, *args, **options: expand(self, [doc], *args, **options))
            found = world.results("보기 설명서 설치 절 나사를 푼다", use_rerank=rerank)["ev-full"]
        # 재정렬하면 그래프가 찾은 노드의 속성이 합쳐지고, 하지 않으면 먼저 찾은 것만 남는다.
        # 원문 행이 ``provenance``에 절을 적었으면 노드의 절은 결과의 값이 아니다(#1362).
        assert found.get("section") == ("B-2" if rerank and stored is None else None), found
        assert found["provenance"] == (stored or {"source_ref": "https://example.org/chunk"})
    # 원문 행에 출처가 없으면 함께 맞은 노드의 것이다.
    del chunk["metadata"]["url" if stored is None else "provenance"]
    world.load(pack, incremental=True)
    assert world.results("설치 절 나사를 푼다")["ev-full"]["provenance"] == {
        "source_ref": "B.pdf", "location": {"section": "B-2"}}


@pytest.mark.parametrize("second", ["나사를 조인다", "나사를 푼다"])
def test_two_rows_of_one_node_give_what_they_share(world, tmp_path, second):
    """두 원문 행이 한 결과로 합쳐진다. 행의 id는 결과의 id와 다르다. 쪽마다 되풀이되는 글이면 글도 같다."""
    pack = Pack(PACK, "보기 팩", out_root=tmp_path / "out")
    doc = pack.resource("doc", "보기 설명서")
    for page, body in ((1, "나사를 푼다"), (2, second)):
        pack.ev(f"part-{page}", doc, f"{page}쪽", body, {"node_id": "whole"},
                provenance={"source_ref": "a.pdf", "location": {"page": page}})
    world.load(pack)
    assert world.results("나사")["whole"]["provenance"] == {"source_ref": "a.pdf"}
    for chunk in pack.chunks:
        chunk["metadata"]["provenance"] = {"source_ref": chunk["id"]}
    world.load(pack, incremental=True)
    assert "provenance" not in world.results("나사")["whole"]


def test_a_single_source_write_gives_its_node_the_origin(world):
    dep = world.dep
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="나사를 조인다", source_id="src-1",
                     metadata={"title": "조립", "provenance": FULL}, pack_id=PACK)
    assert world.dep.mcp("ontology_get_node", node_id="src-1")["properties"]["provenance"] == FULL
    assert world.results("나사")["src-1"]["provenance"] == FULL


@pytest.mark.parametrize("silent, rerank", [((), True), ((), False), (("_fts_search",), True)])
def test_the_stored_row_gives_the_origin(world, silent, rerank):
    """벡터 행의 값은 저장된 원문 행과 다를 수 있다. SQLite의 벡터 행은 목록을 글로 바꿔 둔다."""
    dep = world.dep
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="나사를 조인다", source_id="src-1",
                     metadata={"url": "https://example.org/a", "pages": [1, 2]}, pack_id=PACK)
    search = HybridQuery._vector_search

    def with_other_pages(*args, **kwargs):
        hits = search(*args, **kwargs)
        [hit] = [hit for hit in hits if hit.source_id == "src-1"]
        hit.metadata = {**hit.metadata, "pages": "[1, 2]"}
        return hits

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HybridQuery, "_vector_search", with_other_pages)
        for leg in silent:
            patch.setattr(HybridQuery, leg, lambda *_args, **_kwargs: [])
        found = world.results("나사를 조인다", use_rerank=rerank)
    assert found["src-1"]["provenance"] == {
        "source_ref": "https://example.org/a", "location": {"pages": [1, 2]}}


def test_the_result_and_the_range_name_one_address(world):
    """행의 id와 metadata의 node_id가 다르다. 둘 다 주소가 아니다."""
    dep, metadata = world.dep, {"node_id": "whole", "source_id": "whole", "source_key": "archive"}
    rows = world.file([{"id": "c1", "text": "밸브를 연다", "metadata": metadata}])
    with principal_scope(dep.principal):
        assert pack_load.load_chunks(PACK, rows, dep.vec, dep.docs, sql=dep.sql)
    origins = [meta.get("provenance") for meta in world.results("밸브를 연다").values()]
    assert world.range("c1")["provenance"] == {"source_ref": "archive"} and {"source_ref": "archive"} in origins


def test_the_name_of_a_write_tool_is_not_an_address(world):
    dep, tools = world.dep, {"pack_create": ["made-0", "made-1"], "pack_ingest": ["into"]}
    with principal_scope(dep.principal):
        create_pack(dep.sql, dep.user_id, "into")
    for key, as_node in enumerate((True, False)):
        made = dep.mcp("pack_create", pack_id=f"made-{key}", title="새 팩", text="밸브를 연다", text_as_node=as_node)
        done = dep.mcp("pack_ingest", pack_id="into", text=f"밸브를 연다 {key}", source_id=f"in-{key}", text_as_node=as_node)
        assert not made.get("error") and not done.get("error"), (made, done)
    for tool, packs in tools.items():
        for pack in packs:
            found = world.results("밸브를 연다", pack=pack)
            assert found and not [key for key, meta in found.items() if "provenance" in meta]
            written = world.exported(pack)
            assert tool in [props.get("source") for props in written.values()], written
    assert dep.docs.get_source_scoped_exact("in-1", ["into"])["metadata"]["source"] == "pack_ingest"
    assert "provenance" not in world.range("in-1", "into")


def test_a_huge_origin_does_not_stop_the_read_of_the_text(world):
    dep = world.dep
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="나사를 조인다", source_id="src-1",
                     metadata={"url": "data:" + "a" * 500_000}, pack_id=PACK)
    found = world.range("src-1")
    assert found["text"] == "나사를 조인다" and "provenance" not in found


def test_a_long_origin_is_not_cut():
    long = "https://example.org/" + "a" * 5000
    item = {"node_id": "e", "text": "글", "metadata": {"provenance": {"source_ref": long}, "note": "나" * 5000}}
    capped = cap_query_item(item)
    assert capped["metadata"]["provenance"]["source_ref"] == long and len(capped["metadata"]["note"]) == 4000
    folded = {"node_id": "r", "text": "글", "metadata": {"folded_duplicates": {"count": 1, "members": [item]}}}
    [member] = cap_query_item(folded, folded=True)["metadata"]["folded_duplicates"]["members"]
    assert member["metadata"]["provenance"]["source_ref"] == long and len(member["metadata"]["note"]) == 4000


def test_the_origin_does_not_change_the_rank():
    item = {"text": "글", "metadata": {"title": "가"}}
    told = {"text": "글", "metadata": {"title": "가", "provenance": {"source_ref": "depends on 원인 관계"}}}
    assert _item_text(told) == _item_text(item)
    assert "p. 3" in _item_text({"metadata": {"provenance": "p. 3"}})  # 객체가 아닌 값은 전과 같다.
    # 그래프 다리는 이름도 본문도 없는 노드의 속성 전체를 계산용 글로 쓴다.
    props = {"article": "제3조"}
    assert _property_text({**props, "provenance": FULL}) == _property_text(props)
    assert "p. 3" in _property_text({**props, "provenance": "p. 3"})


def test_a_fork_and_a_move_do_not_make_the_old_pack_an_address():
    old = {"source": "manual", "source_doc": "manual", "source_id": "D-123", "pack_id": "manual"}
    copied = remap_props(old, {}, src_pack="manual", dst_pack="copy")
    assert (copied["source"], copied["source_doc"]) == ("copy", "copy")
    assert provenance.read(copied, "copy") == {"source_ref": "D-123"}
    moved = json.loads(_retag(json.dumps(old), "manual", "copy"))
    assert moved == {**old, "source": "copy", "source_doc": "copy", "pack_id": "copy"}
    kept = {**old, "source_doc": "docs/a.md"}
    assert remap_props(kept, {}, src_pack="manual", dst_pack="copy")["source_doc"] == "docs/a.md"
    assert json.loads(_retag(json.dumps(kept), "manual", "copy"))["source_doc"] == "docs/a.md"
    for name in provenance.ADDRESS_NAMES:
        row = {"pack_id": "manual", name: "manual"}
        copied = remap_props(row, {}, src_pack="manual", dst_pack="copy")
        assert copied[name] == "copy" and provenance.read(copied, "copy") is None
        # 이동은 행의 id를 바꾸지 않는다. 행을 가리킬 수 있는 이름은 그대로 둔다.
        moved = json.loads(_retag(json.dumps(row), "manual", "copy"))
        assert moved == {"pack_id": "copy", name: "manual" if name in ("source_id", "source_key", "sourceKey") else "copy"}


def test_the_vector_row_keeps_only_this_object():
    assert sanitize_metadata({"provenance": FULL, "other": {"a": 1}}) == {"provenance": FULL, "other": "{'a': 1}"}
    assert sanitize_metadata({"provenance": ["a"]}) == {"provenance": "['a']"}


# ───────────────────── 결과의 글에 붙는 지문과 식별자(#1116) ─────────────────────

SHA = "0123456789abcdef" * 4


def _text(props, *bodies, metadata=None, canonical=True):
    return show("n:1", ResultParts([(body, None) for body in bodies], True, props), metadata or {}, lambda: props, 4000,
                canonical).text


@pytest.mark.parametrize("digest", [SHA, SHA.upper(), f"sha256:{SHA}", SHA[:32], f"  {SHA}\n"])
def test_a_digest_is_not_in_the_text(digest):
    props = {"text": "글", "some_name": digest, "page": 3}
    assert _text(props) == "글\npage: 3"
    assert _text({"some_name": digest, "page": 3}) == "page: 3"
    assert _text({"some_name": digest}, "원문") == "원문"
    # 보일 것이 지문뿐이면 빈 글로 두지 않는다.
    assert _text({"some_name": digest}) == f"some_name: {digest.strip()}"
    # 본문 속성의 이름이어도 같다.
    assert _text({"text": "글", "title": digest, "source": digest, "page": 3}) == "글\npage: 3"
    assert _text({"title": digest}) == f"title: {digest.strip()}"
    assert _text({"title": digest}, "원문") == "원문"


@pytest.mark.parametrize("value", [
    SHA[:31], "00000000-0000-4000-8000-000000000000", f"https://example.org/{SHA}", f"{SHA} 뒤", "resource:session:example",
    "제3조", 7, 12345678901234567890123456789012345, [SHA],
])
def test_other_values_stay(value):
    shown = value if isinstance(value, str) else json.dumps(value)
    assert _text({"text": "글", "some_name": value}) == f"글\nsome_name: {shown}"


def test_a_day_goes_to_the_metadata():
    props = {"text": "글", "some_name": "2026-12-23"}
    shown = show("n:1", ResultParts([], True, props), {}, lambda: props, 4000)
    assert (shown.text, shown.dates) == ("글", {"some_name": "2026-12-23"})


def test_the_document_id_stays_without_the_canonical_block():
    props = {"text": "글", "document_id": "resource:session:example", "session_id": "s-1"}
    assert _text(props) == "글\nsession_id: s-1"
    assert _text(props, canonical=False) == "글\ndocument_id: resource:session:example\nsession_id: s-1"
    assert _text({"document_id": "d-1"}) == "document_id: d-1"


def test_only_the_text_of_a_result_changes(world):
    add = {"space": "evidence", "node_type": "Evidence", "pack_id": PACK}
    world.dep.mcp("ontology_add_node", node_id="ev-1", properties={"name": "밸브", "digest": SHA, "document_id": "d-1", "kind": "사진"}, **add)
    [item] = world.dep.mcp("ontology_query", question="밸브", pack_ids=[PACK])["results"]
    # 그 id의 노드가 없으므로 문서로 내지 않는다(#1150).
    assert item["text"] == "밸브\nkind: 사진" and item["canonical"]["unresolved_fields"] == ["document_id"]
    [item] = world.dep.mcp("ontology_query", question="밸브", pack_ids=[PACK], include_canonical_ids=False)["results"]
    # PostgreSQL은 속성의 순서를 지키지 않는다.
    assert sorted(item["text"].split("\n")) == sorted(["밸브", "document_id: d-1", "kind: 사진"])
    assert world.dep.mcp("ontology_get_node", node_id="ev-1")["properties"]["digest"] == SHA


def test_a_string_with_this_name_is_a_plain_property(world, tmp_path):
    """이 자리가 생기기 전에 같은 이름을 다른 뜻의 글로 쓴 팩이다."""
    pack = _pack(tmp_path)
    for rows, key in ((pack.nodes, "properties"), (pack.chunks, "metadata")):
        for row in rows:
            if row["id"] in ("ev-law", "ev-none"):
                row.setdefault(key, {})["provenance"] = "curated"
    world.load(pack)
    calls = len(world.dep.embedder.calls)
    nodes, chunks = world.load(pack, incremental=True)
    assert tuple(nodes[:2]) == (0, 0) and tuple(chunks[:5]) == (0, 0, 0, 4, 0)
    assert len(world.dep.embedder.calls) == calls
    assert world.dep.mcp("ontology_get_node", node_id="ev-law")["properties"]["provenance"] == "curated"
    assert world.dep.docs.get_source_scoped_exact("ev-law", [PACK])["metadata"]["provenance"] == "curated"
    law = {"source_ref": "https://example.org/a", "location": {"article": "제3조"}}
    for rerank in (True, False):
        found = world.results("점검 절 폐기 절 압력 부품", use_rerank=rerank)
        assert found["ev-law"]["provenance"] == law and "provenance" not in found["ev-none"]
    assert world.range("ev-law")["provenance"] == law and "provenance" not in world.range("ev-none")
    # 노드가 맞은 결과의 글에는 보통 속성으로 나온다.
    world.dep.mcp("ontology_add_node", node_id="con", space="concept", node_type="Concept", pack_id=PACK,
                  properties={"name": "밸브", "provenance": "curated"})
    [text] = [item["text"] for item in world.dep.mcp("ontology_query", question="밸브", pack_ids=[PACK])["results"]
              if item["node_id"] == "con"]
    assert text == "밸브\nprovenance: curated"
    counts = provenance.Coverage()
    for chunk in pack.chunks:
        counts.add("chunks", chunk["metadata"], PACK, chunk["id"])
    assert _counts(counts.report(["chunks"])["chunks"]) == CHUNK_COUNTS
    assert counts.report(["chunks"])["chunks"]["invalid"] == 0


# ───────────────────── 채워진 수 ─────────────────────


@pytest.mark.parametrize("mode", SQLITE_MODES)
def test_the_audit_counts_each_field(mode, tmp_path, monkeypatch, request):
    from opencrab import cli
    from opencrab.config import get_settings

    dep = Deployment(tmp_path / "store", monkeypatch, mode)
    try:
        _World(dep, tmp_path).load(_pack(tmp_path))
        create_pack(dep.sql, dep.user_id, "empty")
    finally:
        dep.close()
    # 단일 파일은 백업 세트처럼 파일로 준다.
    source = ("--file", str(tmp_path / "store" / "single.db")) if mode == "single" else ()
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)

    def audit(*args):
        ran = CliRunner().invoke(cli.main, ["packs", "audit", *args, *source])
        assert ran.exit_code in (0, 1), ran.output
        return json.loads(ran.stdout)

    one, every, plain = audit(PACK, "--provenance"), audit("--all", "--provenance"), audit(PACK)
    assert one["provenance"]["sources"]["rows"] == one["provenance"]["evidence_nodes"]["rows"] == 4
    assert _counts(one["provenance"]["sources"]) == CHUNK_COUNTS
    assert _counts(one["provenance"]["evidence_nodes"]) == NODE_COUNTS
    assert every["provenance_by_pack"][PACK] == one["provenance"]
    # 근거도 원문도 없는 팩은 0으로 나온다.
    assert every["provenance_by_pack"]["empty"] == audit("empty", "--provenance")["provenance"]
    assert "provenance" not in plain and "provenance" in {item["name"] for item in plain["not_checked"]}
    assert (plain["gate"], plain["checks"]) == (one["gate"], one["checks"])


# ───────────────────── 표준 이름 ─────────────────────


def test_the_manifest_explains_the_fields():
    from opencrab import cli
    from opencrab.grammar.meanings import describe_meanings

    found = describe_meanings(space="evidence")
    assert tuple(found["provenance"]) == provenance.FIELDS
    assert found["provenance"]["source_ref"]["standard"] == "prov:wasDerivedFrom"
    assert {"prov", "pav"} <= found["prefixes"].keys()
    assert "provenance" not in describe_meanings(space="claim")
    assert "provenance" not in describe_meanings("evidence", "cites")
    assert "provenance.location (prov:atLocation)" in CliRunner().invoke(cli.main, ["manifest", "--space", "evidence"]).output
