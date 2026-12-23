"""검색의 한 단계가 실패하면 응답이 그 사실을 말한다(#1128)."""

from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace

import pytest

from opencrab.ontology import leg_failure
from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.query import HybridQuery
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.versions.search import VersionEpochMismatchError, VersionScope
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests._write_entry_env import Deployment
from tests.test_issue1092_provenance import MODES, SQLITE_MODES, _pack, _World
from tests.test_versioned_search_legs import crowded, plain

QUESTION = "나사 점검 습기 부품"
MARK = "secret-mark"
DB_INDEX_FAILED = nbm.UNAVAILABLE_WARNING


def _boom(*_args, **_kwargs):
    raise RuntimeError(f"{MARK} {QUESTION}")


@pytest.fixture
def quiet(monkeypatch):
    """느린 장치의 지연 경고는 이 시험의 대상이 아니다."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)


def _world(mode, tmp_path, monkeypatch):
    dep = Deployment(tmp_path / "store", monkeypatch, mode)
    try:
        world = _World(dep, tmp_path)
        world.load(_pack(tmp_path))
        yield world
    finally:
        dep.close()


@pytest.fixture(params=MODES)
def world(request, tmp_path, monkeypatch, quiet):
    yield from _world(request.param, tmp_path, monkeypatch)


@pytest.fixture(params=SQLITE_MODES)
def sqlite_world(request, tmp_path, monkeypatch, quiet):
    yield from _world(request.param, tmp_path, monkeypatch)


def ask(world, question=QUESTION, **args):
    args.setdefault("pack_ids", [PACK])
    return world.dep.mcp("ontology_query", question=question, limit=20, **args)


def rest(world, monkeypatch, question=QUESTION, **args):
    import apps.api.main as api

    dep = world.dep
    for name, store in (("make_graph_store", dep.graph), ("make_vector_store", dep.vec),
                        ("make_doc_store", dep.docs), ("make_sql_store", dep.sql)):
        monkeypatch.setattr(api, name, lambda _settings, store=store: store)
    monkeypatch.setattr(api, "HybridQuery", dep.make_hybrid)
    ctx = api._build_context()
    try:
        auth = api.AuthContext(user_id=dep.user_id, tier="free", principal=dep.principal)
        return api.query_ontology(api.QueryRequest(question=question, pack_ids=[PACK], **args), auth, ctx)
    finally:
        ctx.records.close()


def cli(world, monkeypatch, question=QUESTION, *options):
    from click.testing import CliRunner

    import opencrab.auth as auth_mod
    import opencrab.cli as cli_mod

    dep = world.dep
    stores = SimpleNamespace(vector=dep.vec, graph=dep.graph, doc=dep.docs, sql=dep.sql)
    monkeypatch.setattr(cli_mod, "_make_stores", lambda _cfg, **_kwargs: stores)
    monkeypatch.setattr(auth_mod, "require_local_principal", lambda: dep.principal)
    monkeypatch.setattr("opencrab.ontology.query.HybridQuery", dep.make_hybrid)
    return CliRunner().invoke(cli_mod.main, ["query", question, "--pack-id", PACK, "--json-envelope", *options])


def _said(done):
    """CLI가 쓴 글이다. 표준 오류의 서버 기록 줄은 뺀다(그 규칙은 docs/observability-rules.md에 있다)."""
    logged = ("search failed (", "search error: ")
    return done.stdout + "\n".join(line for line in done.stderr.splitlines() if not any(w in line for w in logged))


def _without_lines(response):
    return {key: value for key, value in response.items() if key not in ("warnings", "spaces_filter_warnings")}


def _memory_index(world, patch):
    patch.setenv("OPENCRAB_BM25_DB_INDEX", "0")


def _no_nodes(world, patch):
    patch.setattr(world.dep.docs, "list_nodes", _boom)
    patch.setattr(world.dep.docs, "list_nodes_within_budget", _boom)
    patch.setattr(BM25Index, "search", _boom)  # 이미 만든 색인도 쓰지 못한다.
    patch.setattr(BM25Index, "search_per_pack", _boom)


# 이름: (준비, 실패를 일으킴, 그 단계가 정상으로 빈 결과를 줌, 응답의 줄)
def _set(store, name, value):
    return lambda world, patch: patch.setattr(getattr(world.dep, store), name, value)


def _empty_bm25(world, patch):
    patch.setattr(HybridQuery, "_bm25_search_with_warnings", lambda *_args, **_kwargs: ([], []))


_NO_VECTOR = _set("vec", "query", lambda **_kwargs: [])
_NO_TEXT = _set("docs", "keyword_search", lambda *_args, **_kwargs: [])
_NO_GRAPH = _set("graph", "find_neighbors", lambda **_kwargs: [])
FAILURES = {
    "vector-twice": (None, _set("vec", "query", _boom), _NO_VECTOR, leg_failure.VECTOR_FAILED),
    "vector-closed": (None, _set("vec", "_available", False), _NO_VECTOR, leg_failure.VECTOR_FAILED),
    "bm25-memory": (_memory_index, _no_nodes, _empty_bm25, leg_failure.BM25_FAILED),
    "text": (None, _set("docs", "keyword_search", _boom), _NO_TEXT, leg_failure.FTS_FAILED),
    "graph": (None, _set("graph", "find_neighbors", _boom), _NO_GRAPH, "graph: neighbour search failed for "),
    "graph-closed": (None, _set("graph", "_available", False), _NO_GRAPH, leg_failure.GRAPH_UNAVAILABLE),
}


@pytest.mark.parametrize("name", FAILURES)
def test_one_failed_leg_gives_one_line_and_the_other_results(world, monkeypatch, name):
    prepare, fail, empty, line = FAILURES[name]
    if prepare:
        prepare(world, monkeypatch)
    with monkeypatch.context() as patch:
        empty(world, patch)
        expected = ask(world)
    assert expected["results"] and "warnings" not in expected
    with monkeypatch.context() as patch:
        fail(world, patch)
        found = ask(world)
    [only] = found["warnings"]
    assert only.startswith(line) and found["spaces_filter_warnings"] == [only]
    if name == "graph-closed":  # 닫힌 그래프에서는 노드의 글과 canonical도 읽지 못한다. 결과와 순서만 견준다.
        for answer in (expected, found):
            answer["results"] = [(item["source"], item["node_id"], item["score"]) for item in answer["results"]]
    assert _without_lines(found) == _without_lines(expected)
    assert MARK not in json.dumps(found, ensure_ascii=False)


def test_the_database_index_keeps_its_line(sqlite_world, monkeypatch):
    world = sqlite_world
    assert world.dep.docs.node_bm25_ready()
    with monkeypatch.context() as patch:
        _empty_bm25(world, patch)
        expected = ask(world)
    monkeypatch.setattr(world.dep.docs, "node_bm25_search", _boom)
    found = ask(world)
    assert found["warnings"] == [DB_INDEX_FAILED] and _without_lines(found) == _without_lines(expected)
    # 이 줄도 실패다. 함께 찾은 벡터까지 실패하면 답이 아니라 오류다.
    monkeypatch.setattr(world.dep.vec, "query", _boom)
    assert ask(world, use_fts=False)["error"] == leg_failure.SEARCH_FAILED


def test_a_vector_retry_that_works_keeps_its_line(world, monkeypatch):
    calls, query = [], world.dep.vec.query

    def once(**kwargs):
        calls.append(kwargs)
        return _boom() if len(calls) == 1 else query(**kwargs)

    monkeypatch.setattr(world.dep.vec, "query", once)
    found = ask(world)
    assert found["warnings"] == [leg_failure.VECTOR_FALLBACK] and len(calls) == 2


def test_a_graph_that_fails_for_one_anchor_keeps_the_others(world, monkeypatch, caplog):
    plain, find = ask(world), world.dep.graph.find_neighbors
    seen = []

    def first_fails(**kwargs):
        seen.append(kwargs["node_id"])
        return _boom() if len(seen) == 1 else find(**kwargs)

    monkeypatch.setattr(world.dep.graph, "find_neighbors", first_fails)
    with caplog.at_level(logging.WARNING, logger="opencrab.ontology.query"):
        found = ask(world)
    assert len(seen) > 1
    assert found["warnings"] == [leg_failure.graph_failed(1, len(seen))]
    assert {item["node_id"] for item in found["results"]} == {item["node_id"] for item in plain["results"]}
    lines = [record.getMessage() for record in caplog.records if "Graph" in record.getMessage()]
    assert len(lines) == 1 and "RuntimeError" in lines[0] and MARK not in lines[0]


def _fail(world, monkeypatch, *names):
    for name in names:
        prepare, fail, _empty, _line = FAILURES[name]
        if prepare:
            prepare(world, monkeypatch)
        fail(world, monkeypatch)


def test_two_failed_legs_give_two_lines(world, monkeypatch):
    _fail(world, monkeypatch, "vector-twice", "bm25-memory")
    found = ask(world, question="압력을 점검하고 기록한다")  # 원문 검색만으로 맞는 글이다.
    assert found["results"] and found["warnings"] == [leg_failure.VECTOR_FAILED, leg_failure.BM25_FAILED]


def test_a_closed_document_store_fails_both_of_its_legs(world, monkeypatch):
    _memory_index(world, monkeypatch)
    monkeypatch.setattr(world.dep.docs, "_available", False)
    found = ask(world)
    lines = [leg_failure.BM25_FAILED, leg_failure.FTS_FAILED]
    assert found["results"] and found["warnings"] == lines
    done = cli(world, monkeypatch)
    assert done.exit_code == 0 and all(line in done.stderr for line in lines), done.output


def test_an_empty_leg_that_worked_is_an_answer(world, monkeypatch):
    _fail(world, monkeypatch, "vector-twice", "bm25-memory")
    _NO_TEXT(world, monkeypatch)
    found = ask(world)
    assert found["results"] == [] and len(found["warnings"]) == 2


@pytest.mark.parametrize("closed", [False, True])
def test_every_entry_says_that_nothing_was_searched(world, monkeypatch, closed):
    from fastapi import HTTPException

    if closed:  # 저장소가 열리지 않은 것도 실패다. CLI는 그런 문서 저장소도 연결한다.
        _memory_index(world, monkeypatch)
        monkeypatch.setattr(world.dep.vec, "_available", False)
        monkeypatch.setattr(world.dep.docs, "_available", False)
    else:
        _fail(world, monkeypatch, "vector-twice", "bm25-memory", "text")
    billing = world.dep.context["billing"].on_query
    billing.reset_mock()
    wanted = {"error": leg_failure.SEARCH_FAILED, "detail": leg_failure.SEARCH_FAILED_DETAIL}
    assert ask(world) == wanted
    billing.assert_not_called()

    monkeypatch.setattr(HybridQuery, "keyword_search", lambda *_args, **_kwargs: pytest.fail("no wider search"))
    with pytest.raises(HTTPException) as refused:
        rest(world, monkeypatch)
    assert (refused.value.status_code, refused.value.detail) == (503, wanted)

    done = cli(world, monkeypatch)
    assert done.exit_code == 1 and json.loads(done.stdout) == wanted, done.output
    assert MARK not in _said(done)


def test_the_other_entries_give_the_line_of_one_failure(world, monkeypatch):
    _fail(world, monkeypatch, "text")
    assert rest(world, monkeypatch)["warnings"] == [leg_failure.FTS_FAILED]
    done = cli(world, monkeypatch)
    assert done.exit_code == 0 and leg_failure.FTS_FAILED in done.stderr and MARK not in _said(done), done.output


def test_one_leg_that_was_asked_for_and_failed_is_an_error(world, monkeypatch):
    _fail(world, monkeypatch, "vector-twice")
    assert ask(world, use_bm25=False, use_fts=False)["error"] == leg_failure.SEARCH_FAILED
    assert "error" not in ask(world, use_bm25=True, use_fts=False)


def test_a_store_without_text_search_is_not_a_failure(world, monkeypatch):
    monkeypatch.setattr(type(world.dep.docs), "supports_keyword", property(lambda _self: False))
    assert "warnings" not in ask(world)
    # 없는 단계는 "찾았다"로도 세지 않는다.
    _fail(world, monkeypatch, "vector-twice", "bm25-memory")
    assert ask(world)["error"] == leg_failure.SEARCH_FAILED


def test_an_answer_without_a_failure_is_as_before(world, monkeypatch):
    found = ask(world)
    assert found["results"] and not {"warnings", "spaces_filter_warnings", "error"} & found.keys()
    _NO_VECTOR(world, monkeypatch)
    empty = ask(world, question="qqqzzz")
    assert empty["results"] == [] and set(empty) == set(found)
    nothing = ask(world, pack_ids=["not-there"])
    assert nothing["results"] == [] and set(nothing) == set(found)


def _probe_lines(world):
    answer = ask(world, pack_ids=None, auto_pack=True)
    assert MARK not in json.dumps(answer, ensure_ascii=False)
    lines = [line for line in answer["pack_filter"].get("warnings", []) if "content probe" in line]
    return [re.sub(r"for (\d+) of \1 packs", "for all packs", line) for line in lines]


def _probe_line(detail):
    return [f"auto_pack content probe failed: {detail}; the choice can differ"]


def test_the_content_probe_says_that_it_could_not_search(world, monkeypatch):
    # PostgreSQL에는 원문을 한꺼번에 찾는 길이 없다. 없는 것은 실패가 아니다.
    assert _probe_lines(world) == []
    for name in ("keyword_search_per_pack", "keyword_search"):
        monkeypatch.setattr(world.dep.docs, name, _boom, raising=False)
    assert _probe_lines(world) == _probe_line("FTS for all packs")
    _memory_index(world, monkeypatch)
    _no_nodes(world, monkeypatch)
    assert _probe_lines(world) == _probe_line("BM25 for all packs, FTS for all packs")


def test_a_probe_over_all_packs_that_failed_is_told(sqlite_world, monkeypatch):
    world = sqlite_world
    monkeypatch.setattr(world.dep.docs, "keyword_search_per_pack", _boom)
    assert _probe_lines(world) == _probe_line("FTS over all packs at once")
    _memory_index(world, monkeypatch)
    assert _probe_lines(world) == _probe_line("FTS over all packs at once")
    monkeypatch.setattr(BM25Index, "search_per_pack", _boom)
    assert _probe_lines(world) == _probe_line("BM25 over all packs at once, FTS over all packs at once")


def test_a_failed_text_probe_is_not_a_coverage_problem(sqlite_world, monkeypatch):
    world = sqlite_world

    def warnings():
        return ask(world, pack_ids=None, auto_pack=True)["pack_filter"].get("warnings", [])

    before = warnings()
    monkeypatch.setattr(world.dep.docs, "keyword_search_per_pack", _boom)
    assert sorted(warnings()) == sorted(before + _probe_line("FTS over all packs at once"))


def test_the_choice_differs_when_the_packs_are_scored_alone(monkeypatch):
    """한꺼번에 찾으면 aa, 팩마다 찾으면 bb를 고르는 자료다. 뒤의 것에는 경고가 있다."""
    from unittest.mock import MagicMock

    from opencrab.ontology.pack_registry import PackInfo, _choose_by_content_with_warnings
    from tests.test_bm25_fingerprint import _hybrid, _node

    docs = MagicMock(available=True, supports_keyword=False, supports_node_bm25=False)
    docs.list_nodes = MagicMock(return_value=[
        _node("a1", pack_id="aa", text="needle needle"), _node("b1", pack_id="bb", text="needle"),
        _node("b2", pack_id="bb", text="paper")])
    docs.bm25_fingerprint = MagicMock(return_value=(3, ""))
    hybrid = _hybrid(docs)
    # cc에는 낱말이 없다. 모든 팩에 있는 낱말로는 고르지 않는다(#1064).
    packs = [PackInfo(pack_id="aa"), PackInfo(pack_id="bb"), PackInfo(pack_id="cc")]

    def choose():
        chosen, _cut, warnings = _choose_by_content_with_warnings("needle", packs, hybrid, None, min_score=1)
        return [pack.pack_id for pack, _score, _words in chosen], warnings

    try:
        assert choose() == (["aa"], [])
        monkeypatch.setattr(hybrid._bm25.state.index, "search_per_pack", _boom)
        assert choose() == (["bb"], [leg_failure.PROBE_FAILED_PREFIX + "BM25 over all packs at once"])
    finally:
        hybrid.shutdown_bm25()


@pytest.fixture
def versions(tmp_path, monkeypatch, quiet):
    env = SearchEnv(tmp_path / "s", monkeypatch)
    yield env
    env.close()


def test_a_failed_read_of_the_revision_ids_fails_its_legs(versions, monkeypatch):
    crowded(versions)
    plain(versions, 2)
    monkeypatch.setattr(VersionScope, "content_ids", _boom)
    found = versions.query("zz-near alpha plain")
    assert found["results"] and MARK not in json.dumps(found, ensure_ascii=False)
    assert [line for line in found["warnings"] if line in (leg_failure.VECTOR_FAILED, leg_failure.FTS_FAILED)] == [
        leg_failure.VECTOR_FAILED, leg_failure.FTS_FAILED]


def test_a_failed_revision_expansion_keeps_the_other_anchors(versions, monkeypatch):
    revision = next(iter(crowded(versions).values()))
    versions.seed_node("plain:x", props={"summary": "x"})
    neighbour = {"properties": {"id": "plain:y", "pack_id": PACK}, "labels": ["Document"],
                 "relationship_types": ["CITES"], "relation_type": "cites", "depth": 1}
    monkeypatch.setattr(versions.graph, "find_neighbors", lambda **_kwargs: [neighbour])

    def expand(anchors):
        lines: list[str] = []
        found = versions.hybrid._graph_expand(anchors, 1, 20, pack_ids=[PACK], version=versions.scope(), warnings=lines)
        return [item.node_id for item in found], lines

    assert expand(["plain:x"]) == (["plain:y"], [])
    monkeypatch.setattr(VersionScope, "expand", _boom)
    assert expand(["plain:x", revision]) == (["plain:y"], [leg_failure.graph_failed(1, 2)])


@pytest.mark.parametrize("step", ["_fts_search", "_fts_search_per_pack", "_graph_expand"])
@pytest.mark.parametrize("error", [MemoryError, RecursionError, VersionEpochMismatchError])
def test_an_error_of_the_whole_query_is_not_a_failed_step(versions, monkeypatch, step, error):
    revision = next(iter(crowded(versions).values()))

    def fail(*_args, **_kwargs):
        raise error()

    for name in ("content_ids", "expand"):
        monkeypatch.setattr(VersionScope, name, fail)
    first = ([revision], 1, 5) if step == "_graph_expand" else ("zz-near alpha", None, 5)
    with pytest.raises(error):
        getattr(versions.hybrid, step)(*first, pack_ids=[PACK], version=versions.scope())


def test_a_failed_keyword_step_of_a_version_scope_has_one_line(versions, monkeypatch):
    crowded(versions)
    plain(versions)
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    monkeypatch.setattr(BM25Index, "search", _boom)
    found = versions.query("zz-near alpha plain")
    assert found["results"] and [line for line in found["warnings"] if "bm25" in line.lower()] == [leg_failure.BM25_FAILED]


def test_a_revision_whose_node_could_not_be_read_says_so(versions, monkeypatch):
    crowded(versions)
    plain(versions)
    options = {"use_bm25": False}  # 노드 색인을 끄면 개정본은 원문 행으로만 맞는다.
    before = versions.query("zz-near alpha", **options)
    revision, = [hit["node_id"] for hit in before["results"] if "version" in hit]
    read = versions.graph.get_node_by_id_scoped
    monkeypatch.setattr(versions.graph, "get_node_by_id_scoped",
                        lambda node_id, *args, **kwargs: _boom() if node_id == revision else read(node_id, *args, **kwargs))
    found = versions.query("zz-near alpha", **options)
    assert [hit["node_id"] for hit in found["results"]] == [hit["node_id"] for hit in before["results"]]
    assert found["warnings"] == [*before.get("warnings", []), leg_failure.revisions_unread(1)]
    monkeypatch.setattr(versions.graph, "_available", False)
    assert [line for line in versions.query("zz-near alpha", **options)["warnings"] if line.startswith("graph")] == [
        leg_failure.GRAPH_UNAVAILABLE]


def test_a_graph_that_the_baseline_turned_off_is_not_a_failure():
    from scripts.search_baseline import NoGraph

    lines: list[str] = []
    hybrid = HybridQuery(SimpleNamespace(available=False), NoGraph())
    assert hybrid._graph_expand(["a"], 1, 5, pack_ids=[PACK], warnings=lines) == [] and lines == []
    pair = [{"node_id": "a"}, {"node_id": "b"}]  # 결과가 둘이면 서로의 엣지도 읽는다(#1151).
    assert hybrid._result_links(pair, [PACK], None, lines) == {} and lines == []
