"""#1301, #1303: 글자까지 같은 글은 노드로만 저장됐어도, 다른 팩에 있어도 결과의 한 자리만 차지한다.

쓰기와 읽기는 MCP 도구로 한다. 저장소는 실제이고 임베딩만 가짜다. 계약은 docs/ARCHITECTURE.md 10절에 있다.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology import leg_failure
from opencrab.ontology.query import (
    HybridQuery,
    QueryResult,
    _collect_parts,
    _Found,
    _SourceRows,
    _take_turns,
)
from opencrab.ontology.result_text import ResultParts
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import create_pack
from opencrab.stores._source_integrity import PackScope
from opencrab.stores.local_graph_store import LocalGraphStore
from tests._version_env import PACK
from tests._write_entry_env import Deployment
from tests.issue80_migration import FixtureHandle
from tests.test_issue1092_provenance import MODES, _World
from tests.test_query_result_links_1151 import A, B, _raw, _seed, _set_props
from tests.test_query_result_links_1151 import store as store  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

SAME = "zz-near 펌프를 고치기로 정했다."
COPIES = {"t1", "t2", "t3"}
SECOND = "second"
VECTOR = {"use_bm25": False, "use_fts": False}


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    try:
        create_pack(made.sql, made.user_id, SECOND)
        yield made
    finally:
        made.close()


def _node(dep: Any, node_id: str, properties: dict[str, Any], pack: str = PACK) -> None:
    out = dep.mcp("ontology_add_node", space="evidence", node_type="TextUnit", node_id=node_id, pack_id=pack, properties=properties)
    assert "error" not in out and out["stores"]["vector"] == "ok", out


def _row(dep: Any, key: str, text: str, pack: str = PACK, *, node: bool = False) -> str:
    """노드 없는 원문 행. ``node``이면 원문 행 없이 근거 노드로만 저장한다(도구의 기본)."""
    out = dep.mcp("pack_ingest", pack_id=pack, text=text, source_id=key, text_as_node=node)
    assert out["status"] == "ok" and (dep.docs.get_source(key) is None) == node, out
    return key


def _ask(dep: Any, **args: Any) -> list[dict[str, Any]]:
    out = dep.mcp("ontology_query", question="zz-near 펌프 고치기", **{"pack_ids": [PACK], "limit": 10, **args})
    assert "error" not in out and not [w for w in out.get("warnings", []) if "fusion: " not in w], out
    return [r for r in out["results"] if not r["node_id"].startswith("dataset:")]


def _members(result: dict[str, Any]) -> list[str]:
    return [m["node_id"] for m in result["metadata"].get("folded_duplicates", {}).get("members", [])]


def _group(results: list[dict[str, Any]], *node_ids: str) -> dict[str, Any]:
    """``node_ids``가 모두 든 한 자리. 다른 자리에는 그 노드가 없어야 한다."""
    [found] = [r for r in results if {r["node_id"], *_members(r)} & set(node_ids)]
    assert {found["node_id"], *_members(found)} == set(node_ids)
    assert found["metadata"]["folded_duplicates"]["count"] == len(node_ids) - 1 == len(_members(found))
    return found


# ───────────────────── 원문 행이 없는 노드 (#1301) ─────────────────────


@pytest.mark.parametrize("args", [{}, VECTOR, {"use_bm25": True, "use_fts": False}, {"use_rerank": False}, {**VECTOR, "use_rerank": False}],
                         ids=["all", "vector", "bm25", "flat", "flat-vector"])
def test_nodes_with_one_text_take_one_place(dep, monkeypatch, args):
    for n, node_id in enumerate(sorted(COPIES)):
        _node(dep, node_id, {"text": SAME, "document_id": f"doc{n}"})
    _node(dep, "far", {"text": "zz-far 펌프의 다른 기록"})
    if args.get("use_bm25"):  # BM25만 찾은 사본이다.
        monkeypatch.setattr(dep.vec, "query", lambda **_kw: [])
    results = _ask(dep, **args)
    assert _group(results, *COPIES)["text"].startswith(SAME)
    assert "far" in [r["node_id"] for r in results]
    assert COPIES.isdisjoint([r["node_id"] for r in results[1:]])


@pytest.mark.parametrize("rerank", [True, False])
def test_a_row_and_a_node_with_its_text_take_one_place(dep, rerank):
    ids = {_row(dep, "r1", SAME), _row(dep, "r2", SAME)}
    _node(dep, "t1", {"text": SAME, "document_id": "doc"})
    _group(_ask(dep, use_rerank=rerank), "t1", *ids)


def test_other_nodes_keep_their_places(dep, monkeypatch):
    """글이 한 글자라도 다르거나, 글이 없거나 빈 노드는 접지 않는다."""
    nodes = {"a": {"text": SAME}, "b": {"text": f"{SAME} "}, "c": {"text": SAME[:-1]},
             "d-1": {"name": SAME}, "d_1": {"name": SAME}, "f": {"name": SAME, "text": "  "}, "g": {"name": SAME, "text": "  "}}
    for node_id, properties in nodes.items():
        _node(dep, node_id, properties)
    for args in ({}, VECTOR, {"use_rerank": False}, "bm25"):
        if args == "bm25":  # BM25의 글은 id의 이음표와 밑줄을 가리지 않는다.
            monkeypatch.setattr(dep.vec, "query", lambda **_kw: [])
            args = {}
        results = _ask(dep, **args)
        assert {r["node_id"] for r in results} == set(nodes) and not any(_members(r) for r in results)


def test_only_the_nodes_without_properties_are_read_and_at_once(dep, monkeypatch):
    for node_id in sorted(COPIES):
        _node(dep, node_id, {"text": SAME, "document_id": node_id})
    row = _row(dep, "r1", "zz-near 펌프 고치기 다른 원문")
    asked = []
    read = dep.graph.read_nodes_scoped
    monkeypatch.setattr(dep.graph, "read_nodes_scoped", lambda ids, packs: asked.append((set(ids), list(packs))) or read(ids, packs))
    _group(_ask(dep, use_bm25=False), *COPIES)  # 원문 행은 FTS가 찾는다.
    [(ids, packs)] = asked
    assert COPIES <= ids and row not in ids and packs == [PACK]
    asked.clear()
    _group(_ask(dep, use_fts=False), *COPIES)
    assert not asked or COPIES.isdisjoint(asked[0][0]), "BM25의 결과는 속성을 이미 갖고 있다"


def test_the_properties_of_a_graph_result_are_not_read_again(dep, monkeypatch):
    monkeypatch.setattr(dep.graph, "read_nodes_scoped", lambda ids, _packs: pytest.fail(f"read {ids}"))
    hits = [{"node_id": "g", "source": "graph", "metadata": {"text": SAME, "pack_id": PACK}},
            {"node_id": "k", "source": "bm25", "properties": {"text": SAME, "pack_id": PACK}}]
    HybridQuery(dep.vec, dep.graph, doc_store=dep.docs)._tag_shown_bodies(
        hits, _collect_parts([hits], first_only=False), [PACK], _SourceRows(dep.docs), PackScope([PACK]), None, None)
    assert [item["_fold_bodies"] for item in hits] == [{SAME}, {SAME}]


def _evidence(dep: Any, tmp_path: Any, node_id: str, text: str, source: str, pack: str = PACK, space: str = "evidence") -> None:
    """근거 노드와, id가 같은 원문."""
    _node(dep, node_id, {"title": "zz-near 펌프 고치기", "text": text}, pack)
    rows = _World(dep, tmp_path).file([{"id": node_id, "text": source, "metadata": {"space": space}}])
    with principal_scope(dep.principal):
        assert pack_load.load_chunks(pack, rows, dep.vec, dep.docs, sql=dep.sql)


@pytest.mark.parametrize("args", [{}, {"use_rerank": False}], ids=["rerank", "flat"])
def test_the_source_of_the_node_is_its_body(dep, tmp_path, monkeypatch, args):
    """답은 노드만 찾아도 id가 같은 원문을 본문으로 보인다(#1149). 접기도 그 글을 본다."""
    _evidence(dep, tmp_path, "e1", "개요 하나", "원문 가")
    _evidence(dep, tmp_path, "e2", "개요 둘", "원문 가", SECOND)
    _evidence(dep, tmp_path, "e3", "개요 하나", "원문 나")
    _evidence(dep, tmp_path, "e4", "개요 넷", "원문 가", space="resource")
    _node(dep, "t1", {"title": "zz-near 펌프 고치기", "text": "원문 가"})
    monkeypatch.setattr(dep.vec, "query", lambda **_kw: [])  # BM25가 제목으로 노드만 찾는다.
    read, asked = dep.docs.get_sources_scoped_exact, []
    monkeypatch.setattr(dep.docs, "get_sources_scoped_exact", lambda ids, packs: asked.append(set(ids)) or read(ids, packs))
    results = _ask(dep, pack_ids=[PACK, SECOND], auto_pack=False, **args)
    assert _group(results, "e1", "e2", "e4", "t1")["text"].startswith("원문 가")
    assert [r["text"].splitlines()[0] for r in results if r["node_id"] == "e3"] == ["원문 나"]
    assert asked == [{"e1", "e2", "e3", "e4", "t1"}]
    # ``spaces`` 밖의 원문은 답이 보이지 않으므로 열쇠도 아니다(#1249).
    results = _ask(dep, pack_ids=[PACK, SECOND], auto_pack=False, spaces=["evidence"], **args)
    assert [r["text"].splitlines()[0] for r in results if r["node_id"] == "e4"] == ["개요 넷"]


@pytest.mark.parametrize("rerank", [True, False])
def test_an_old_vector_row_without_its_space_folds_by_the_source_too(dep, tmp_path, monkeypatch, rerank):
    for node_id, text, source in (("e1", "개요 하나", "원문 가"), ("e2", "개요 하나", "원문 나"), ("e3", "개요 둘", "원문 가")):
        _evidence(dep, tmp_path, node_id, text, source)
    found = [QueryResult(source="vector", node_id=node_id, score=1 - n / 10, text=f"zz-near {n}", metadata={"pack_id": PACK, "node_id": node_id, "source": "node"})
             for n, node_id in enumerate(("e1", "e2", "e3"))]
    monkeypatch.setattr(HybridQuery, "_vector_search", lambda *_args, **_kw: found)
    monkeypatch.setattr("opencrab.ontology.query._result_text.is_node_document", lambda *_args: True)
    results = _ask(dep, use_bm25=False, use_fts=False, use_rerank=rerank)
    assert _group(results, "e1", "e3")["text"].startswith("원문 가")
    assert [r["text"].splitlines()[0] for r in results if r["node_id"] == "e2"] == ["원문 나"]


def test_the_sources_of_one_read_are_those_of_single_reads(dep):
    for source_id, pack in (("a", PACK), ("b", PACK), ("c", SECOND)):
        _row(dep, source_id, f"글 {source_id}", pack)
    ids = ["b", "a", "c", "a", "missing"]
    for packs, want in (([PACK], "ab"), ([PACK, SECOND], "abc"), ([SECOND], "c"), (["none"], ""), ([], "")):
        got = dep.docs.get_sources_scoped_exact(ids, packs)
        assert got == {source_id: dep.docs.get_source_scoped_exact(source_id, packs) for source_id in want}
    assert dep.docs.get_sources_scoped_exact([], [PACK]) == {}


def _fail(*_args: Any) -> Any:
    raise RuntimeError("private detail")


def _fold_lines(dep: Any, **args: Any) -> tuple[list[str], list[str]]:
    """결과의 id와, 접기의 읽기가 실패했다는 줄(#1395)."""
    out = dep.mcp("ontology_query", question="zz-near 펌프 고치기", **{"pack_ids": [PACK], "limit": 10, **args})
    assert "error" not in out and "private detail" not in str(out), out
    lines = [w for w in out.get("warnings", []) if "fusion: " not in w]
    return [r["node_id"] for r in out["results"] if not r["node_id"].startswith("dataset:")], lines


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("store", ["graph", "docs"])
def test_a_failed_read_folds_nothing_and_tells_it(dep, monkeypatch, store, rerank):
    """한 번에 읽는 두 읽기의 하나만 실패한다. 하나씩 읽는 것은 성공하므로 다른 줄은 없다."""
    for node_id in sorted(COPIES):
        _node(dep, node_id, {"text": SAME, "document_id": node_id})
    if store == "docs":  # 벡터 갈래는 이미 읽은 원문을 쓴다. BM25만 찾게 한다.
        monkeypatch.setattr(dep.vec, "query", lambda **_kw: [])
    args = {**(VECTOR if store == "graph" else {}), "use_rerank": rerank}
    _group(_ask(dep, **args), *COPIES)
    with monkeypatch.context() as patch:
        patch.setattr(*((dep.graph, "read_nodes_scoped") if store == "graph" else (dep.docs, "get_sources_scoped_exact")), _fail)
        ids, lines = _fold_lines(dep, **args)
    assert sorted(ids) == sorted(COPIES) and lines == [leg_failure.FOLD_FAILED]


@pytest.mark.parametrize("first", [True, False])
def test_two_searches_tell_a_failed_read_once(dep, monkeypatch, first):
    """앞세운 팩을 다시 찾는 질의는 접기를 두 번 한다(#1205)."""
    for node_id in sorted(COPIES):
        _node(dep, node_id, {"text": SAME, "document_id": node_id})
    _node(dep, "other", {"text": "zz-near 펌프의 다른 기록"}, SECOND)
    read, calls = dep.graph.read_nodes_scoped, []

    def broken(ids: list[str], packs: list[str]) -> Any:
        calls.append(packs)
        return read(ids, packs) if len(calls) == 1 and not first else _fail()

    monkeypatch.setattr(dep.graph, "read_nodes_scoped", broken)
    ids, lines = _fold_lines(dep, pack_ids=None, **VECTOR)
    assert COPIES & set(ids) and [len(packs) > 1 for packs in calls] == [True, False]
    assert lines == [leg_failure.FOLD_FAILED if first else f"in the preferred pack: {leg_failure.FOLD_FAILED}"]


@pytest.mark.parametrize("closed", [True, False])
def test_a_closed_store_gets_no_line_of_the_fold(dep, monkeypatch, closed):
    """닫힌 문서 저장소는 다른 줄이 알린다. 그래프만 찾은 근거 노드의 원문은 접기가 처음 읽는다."""
    out = dep.mcp("ontology_add_node", space="concept", node_type="Concept", node_id="pump", pack_id=PACK, properties={"name": "zz-near 펌프"})
    assert "error" not in out, out
    for node_id in ("t1", "t2"):
        _node(dep, node_id, {"text": "zz-far 이웃의 글"})
        out = dep.mcp("ontology_add_edge", from_space="evidence", from_id=node_id, relation="mentions", to_space="concept", to_id="pump", pack_id=PACK)
        assert "error" not in out, out
    query = dep.vec.query
    monkeypatch.setattr(dep.vec, "query", lambda **kw: [hit for hit in query(**kw) if hit["id"] == "pump"])
    _group(_ask(dep, **VECTOR), "t1", "t2")
    if closed:
        monkeypatch.setattr(dep.docs, "_available", False)
    else:
        monkeypatch.setattr(dep.docs, "get_sources_scoped_exact", _fail)
    ids, lines = _fold_lines(dep, **VECTOR)
    assert set(ids) == {"pump", "t1", "t2"}
    assert [line.split(":")[0] for line in lines] == (["lookup"] if closed else ["fold"])


def test_an_answer_without_copies_is_the_same(dep, monkeypatch):
    for n in range(4):
        _node(dep, f"n{n}", {"text": f"{SAME} {n}", "page": n})
        _row(dep, f"r{n}", f"zz-close 펌프 {n}")
    asks = ({}, VECTOR, {"use_rerank": False}, {"pack_ids": None})
    after = [_ask(dep, **args) for args in asks]
    monkeypatch.setattr("opencrab.ontology.query.HybridQuery._tag_shown_bodies", lambda *_args: None)
    assert after == [_ask(dep, **args) for args in asks] and all(len(results) == 8 for results in after)


def test_the_nodes_of_one_read_are_those_of_single_reads(dep):
    for node_id, pack in (("a", PACK), ("b", PACK), ("c", SECOND)):
        _node(dep, node_id, {"text": f"글 {node_id}", "page": 1}, pack)
    ids = ["b", "a", "c", "a", "missing"]
    for packs, want in (([PACK], "ab"), ([PACK, SECOND], "abc"), ([SECOND], "c"), (["none"], ""), ([], "")):
        got = dep.graph.read_nodes_scoped(ids, packs)
        assert got == {node_id: dep.graph.get_node_by_id_scoped(node_id, packs) for node_id in want}
    assert dep.graph.read_nodes_scoped([], [PACK]) == {}


def test_a_corrupted_node_is_left_out(store):  # noqa: F811
    if store._dialect.name == "postgres":
        pytest.skip("jsonb rejects malformed JSON and keeps one value for a key")
    _seed(store, [(node_id, A, "concept") for node_id in ("n1", "n2", "n3")], [])
    _set_props(store, "graph_nodes", "node_id='n2'", f'{{"id": "n2", "pack_id": "{A}", "pack_id": "{B}"}}')
    _raw(store, "DROP INDEX idx_nodes_pack")  # 이 색인이 있으면 깨진 JSON을 쓸 수 없다.
    _raw(store, "UPDATE graph_nodes SET properties='{bad' WHERE node_id='n3'")
    assert set(store.read_nodes_scoped(["n1", "n2", "n3"], [A, B])) == {"n1"}


def test_an_id_of_two_nodes_is_left_out():
    """한 id에 노드가 둘일 수 있던 옛 저장소다. 어느 쪽이 결과의 노드인지 모른다."""
    with FixtureHandle.create() as fixture:
        fixture.create_legacy()
        fixture.seed(nodes=[(kind, node_id, None, {"text": kind, "pack_id": PACK}) for kind, node_id in (("Person", "n1"), ("Agent", "n1"), ("Agent", "n2"))])
        legacy = LocalGraphStore(str(fixture.db_path))
        try:
            assert set(legacy.read_nodes_scoped(["n1", "n2"], [PACK])) == {"n2"}
        finally:
            legacy.close()


# ───────────────────── 다른 팩의 같은 글 (#1303) ─────────────────────


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("packs", [[PACK, SECOND], None], ids=["named", "auto"])
def test_the_same_text_of_two_packs_takes_one_place(dep, packs, rerank):
    ids = {_row(dep, "r1", SAME): PACK, _row(dep, "r2", SAME, SECOND, node=True): SECOND}
    _node(dep, "t1", {"text": SAME}, SECOND)
    ids["t1"] = SECOND
    others = {_row(dep, f"o{n}", f"zz-close 펌프 {n}", pack) for n, pack in enumerate((PACK, SECOND, PACK))}
    results = _ask(dep, pack_ids=packs, use_rerank=rerank)
    found = _group(results, *ids)
    members = found["metadata"]["folded_duplicates"]["members"]
    assert {each["node_id"]: each["metadata"]["pack_id"] for each in (found, *members)} == ids
    assert found["text"].startswith(SAME)
    assert all(each.get("text", SAME).startswith(SAME) and each["score"] <= found["score"] for each in members)
    assert {r["node_id"] for r in results} == {found["node_id"], *others}
    if rerank:  # 접어서 빈 자리는 다음 결과가 채운다. 재정렬이 없으면 갈래마다 limit개만 찾는다.
        assert len(_ask(dep, pack_ids=packs, use_rerank=rerank, limit=3)) == 3


def test_a_small_limit_gives_the_first_results_of_a_larger_one(dep):
    """두 순위의 뒤쪽에 있는 사본도 앞자리의 구성원이다. 낱말 검색은 드문 이름의 자리를 창마다 지키므로(#1218) 끈다."""
    for n, pack in enumerate((PACK, PACK, PACK, SECOND)):
        _row(dep, f"p{n}", f"zz-near 펌프 고치기 {n}", pack)
    for key, pack in (("r1", PACK), ("r2", SECOND)):
        _row(dep, key, "zz-close 펌프", pack)
    answers = {limit: _ask(dep, pack_ids=None, limit=limit, **VECTOR) for limit in range(1, 11)}
    assert ["r1", "r2"] in [sorted([r["node_id"], *_members(r)]) for r in answers[10]]
    for limit, got in answers.items():
        assert got == answers[10][:len(got)]


def test_an_answer_of_one_pack_is_the_same(dep):
    _row(dep, "r1", SAME)
    before = _ask(dep)
    _row(dep, "r2", SAME, SECOND)
    assert _ask(dep) == before and not _members(before[0])


# ───────────────────── 두 순위를 합칠 때 (#1303) ─────────────────────


def _item(node: str, body: str, score: float, *, members: tuple[Any, ...] = (), versions: tuple[Any, ...] = (), **metadata: Any) -> dict[str, Any]:
    return {"node_id": node, "score": score, "metadata": {"pack_id": node[0], **metadata}, "_fold_bodies": frozenset((body,)),
            **({"_folded_members": list(members)} if members else {}), **({"_folded_versions": list(versions)} if versions else {})}


def _found(*items: dict[str, Any]) -> _Found:
    return _Found(list(items), [], parts={each["node_id"]: ResultParts() for item in items for each in (
        item, *item.get("_folded_members", ()), *item.get("_folded_versions", ()))})


def _places(found: _Found) -> list[tuple[Any, ...]]:
    """자리마다 대표와 구성원, 그리고 판이 있으면 판의 목록."""
    return [(i["node_id"], *(m["node_id"] for m in i.get("_folded_members", ())),
             *([[v["node_id"] for v in i["_folded_versions"]]] if i.get("_folded_versions") else [])) for i in found.items]


def _of(session: str, item: dict[str, Any]) -> dict[str, Any]:
    return {**item, "_fold_session": session}


def test_a_copy_in_the_other_ranking_joins_the_listed_result():
    whole = _found(_item("b1", "S", 0.8), _item("a2", "T", 0.5))
    own = _found(_item("a1", "S", 0.9, members=(_item("a3", "S", 0.7),)), _item("a5", "V", 0.4))
    before = repr((whole, own))
    for limit in (1, 10):
        out = _take_turns(whole, own, limit)
        assert _places(out) == [("b1", "a1", "a3"), ("a5",), ("a2",)][:limit] and repr((whole, own)) == before
        assert {"b1", "a1", "a3"} <= out.parts.keys()


def test_the_other_versions_of_a_joined_copy_take_one_place():
    session = _of("s", _item("a1", "S", 0.9, versions=(_of("s", _item("a4", "U", 0.6)), _of("s", _item("a6", "V", 0.5)))))
    out = _take_turns(_found(_item("b1", "S", 0.8)), _found(session, _item("a5", "W", 0.4)), 10)
    assert _places(out) == [("b1", "a1"), ("a4", ["a6"]), ("a5",)]
    assert [i["score"] for i in out.items] == [0.8, 0.6, 0.4]


def test_a_copy_of_another_pack_is_named_when_the_preferred_pack_came_first():
    whole = _found(_item("c1", "X", 0.9), _item("b1", "S", 0.8, members=(_item("a1", "S", 0.8),)))
    own = _found(_item("a1", "S", 0.8), _item("a2", "T", 0.5))
    assert _places(_take_turns(whole, own, 10)) == [("c1",), ("a1", "b1"), ("a2",)]


def test_a_node_that_is_already_listed_hides_only_itself():
    whole = _found(_item("b1", "S", 0.9), _item("c1", "T", 0.5, members=(_item("a4", "T", 0.4),)), _item("a1", "W", 0.3), _item("a2", "X", 0.2))
    own = _found(_of("s", _item("a1", "S", 0.8, versions=(_of("s", _item("a4", "T", 0.7)),))))
    # a1은 b1의 구성원이다. a4가 자기 자리를 얻고 c1이 그 구성원이 된다. 이미 실은 a1은 다시 나오지 않는다.
    assert _places(_take_turns(whole, own, 10)) == [("b1", "a1"), ("a4", "c1"), ("a2",)]
    # 판으로 접힌 a4는 자리를 대표하지 않는다. 글이 같은 다른 팩의 c1이 자리를 얻는다.
    whole = _found(_item("b1", "R", 0.9), *whole.items[1:])
    assert _places(_take_turns(whole, own, 10)) == [("b1",), ("a1", ["a4"]), ("c1",), ("a2",)]


def test_a_session_that_only_one_ranking_knows_takes_one_place():
    whole = _found(_item("a1", "S", 0.9), _item("b1", "W", 0.2))
    own = _found(_of("s", _item("a4", "T", 0.8, versions=(_of("s", _item("a1", "S", 0.7)),))))
    assert _places(_take_turns(whole, own, 10)) == [("a1", ["a4"]), ("b1",)]


def test_the_folded_ones_have_no_higher_score_than_their_place(monkeypatch):
    """접은 뒤에 자리의 점수가 내려갈 수 있다. 두 순위를 합칠 때(#1205)와 모델이 차례를 바꿀 때(#663)다."""
    place = _item("a1", "S", 0.5, members=(_item("b1", "S", 0.8), _item("c1", "S", 0.3)), versions=(_item("a2", "T", 0.8),))
    monkeypatch.setattr(HybridQuery, "_search", lambda *_args, **_kw: _found(place))
    [got] = HybridQuery(SimpleNamespace(), SimpleNamespace(available=False)).query("q", pack_ids=["a", "b", "c"]).results
    fold = got.to_dict()["metadata"]["folded_duplicates"]
    assert [m["score"] for m in fold["members"]] == [0.5, 0.3] and [v["score"] for v in fold["versions"]] == [0.5]


def test_a_value_that_a_caller_wrote_is_not_overwritten():
    whole = _found(_item("b1", "S", 0.9, folded_duplicates="caller"))
    assert _places(_take_turns(whole, _found(_item("a1", "S", 0.8)), 10)) == [("b1",), ("a1",)]
    no_text = [{**_item(node, "", 0.5), "_fold_bodies": None} for node in ("b1", "a1")]
    assert _places(_take_turns(_found(no_text[0]), _found(no_text[1]), 10)) == [("b1",), ("a1",)]
