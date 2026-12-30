"""찾는 행의 상한에 닿아 결과가 ``limit``보다 적으면 알린다(#1365). 합성 자료와 가짜 임베딩만 쓴다."""

import json
from contextlib import nullcontext

import pytest

from opencrab.ontology.query import _Found, _take_turns
from opencrab.pack.ownership import create_pack
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import PACK
from tests.test_issue1090_claim_status import _rest, _run
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_query_lexical_reservation import _hybrid

MORE = "limit: the search stopped before it had {} results; a narrower question or a limit above 40 can find more"
NARROW = "limit: the search stopped before it had {} results; more can match, so ask a narrower question"
RERANK = "limit: a query with reranking returns at most 80 results; more can match"
WORD = "여과기"
OTHERS = {f"d{i}" for i in range(9)}


def _limits(warnings):
    return [line for line in warnings or [] if "limit: " in line]


@pytest.fixture
def shelf(world, monkeypatch):  # noqa: F811
    """문서 열에 낱말이 있다. 설명서 하나는 조각이 여럿이고, 세 검색 모두에서 다른 문서보다 앞선다."""
    def make(fragments):
        dep = world().dep
        dep.patch = monkeypatch
        create_pack(dep.sql, dep.user_id, SECOND)

        def near(texts):
            return [([1.0, 0.0] if "설명서" in text or text == WORD else [0.5, 1.0]) + [0.1] * (dep.vec._dim - 2)
                    for text in texts]

        monkeypatch.setattr(dep.vec, "_ef", near)
        rows = [(f"m{i}", "manual", f"{WORD} {WORD} {WORD} 설명서 {i}") for i in range(fragments)]
        rows += [(key, key, f"{WORD} 교체 기록 {key} 이 문서는 낱말이 한 번만 나오는 긴 글이다") for key in sorted(OTHERS)]
        metas = [{"pack_id": PACK, "source": PACK, "space": "evidence", "node_id": node} for _key, node, _text in rows]
        shared = getattr(dep.sql, "shared_file", None)
        with nullcontext() if shared is None else shared_write_unit(dep.sql):
            if shared is not None:
                shared.validate_pack_writes({PACK: shared.pack_incarnation(PACK)})
                shared._uow.requested_pack = PACK
            for (key, _node, text), meta in zip(rows, metas):
                dep.docs.upsert_source(key, text, meta)
            dep.vec.upsert_texts(texts=[text for *_, text in rows], metadatas=metas, ids=[key for key, *_ in rows])
        return dep
    return make


def _ask(dep, **options):
    answer = dep.mcp("ontology_query", question=WORD, **options)
    assert "error" not in answer, answer
    return {row["node_id"] for row in answer["results"]}, _limits(answer.get("warnings"))


@pytest.mark.parametrize("rerank", [True, False])
def test_the_fragments_of_one_document_can_fill_the_search(shelf, rerank):
    dep = shelf(60)
    # 팩을 정하지 않으면 앞세운 팩에서 한 번 더 찾는다(#1205). 줄은 하나다.
    for scope in ({"pack_ids": [PACK]}, {}):
        assert _ask(dep, limit=10, use_rerank=rerank, **scope) == ({"manual"}, [MORE.format(10)])
        # 알린 대로 하면 모두 나온다. 이때는 줄이 없다.
        assert _ask(dep, limit=41, use_rerank=rerank, **scope) == ({"manual", *OTHERS}, [])
        # 결과가 limit만큼 찼다.
        assert _ask(dep, limit=1, use_rerank=rerank, **scope) == ({"manual"}, [])


def test_a_search_below_its_rows_gives_no_line(shelf):
    dep = shelf(30)
    for limit in (10, 100):
        for rerank in (True, False):
            assert _ask(dep, limit=limit, use_rerank=rerank, pack_ids=[PACK]) == ({"manual", *OTHERS}, [])


def test_rest_and_the_command_give_the_same_line(shelf):
    dep = shelf(60)
    answer = _rest(dep, lambda api, *args: api._answer_query(api.QueryRequest(question=WORD, pack_ids=[PACK]), *args))
    assert _limits(answer["warnings"]) == [MORE.format(10)] and len(answer["results"]) == 1
    out = _run(dep, "query", WORD, "--pack-id", PACK, "--limit", "10", "--json-envelope")
    assert json.loads(out.stdout)["total"] == 1 and _limits(out.stderr.splitlines()) == [f"warning: {MORE.format(10)}"]


def test_the_highest_row_limit_does_not_ask_for_a_larger_limit(shelf):
    dep = shelf(200)
    assert _ask(dep, limit=40, pack_ids=[PACK]) == ({"manual"}, [MORE.format(40)])
    assert _ask(dep, limit=41, pack_ids=[PACK]) == ({"manual"}, [NARROW.format(41)])


def test_a_large_limit_without_reranking_tells_that_the_search_stopped():
    hits = [(f"n{i}", 300.0 - i) for i in range(180)]
    ask = _hybrid(bm25=hits).query
    outcome = ask("q", pack_ids=["pack-a"], limit=400, use_rerank=False)
    assert len(outcome) == 180 and _limits(outcome.warnings) == [NARROW.format(400)]
    outcome = ask("q", pack_ids=["pack-a"], limit=400)
    assert len(outcome) == 80 and _limits(outcome.warnings) == [RERANK]
    outcome = _hybrid(bm25=hits[:-1]).query("q", pack_ids=["pack-a"], limit=400, use_rerank=False)
    assert len(outcome) == 179 and _limits(outcome.warnings) == []


@pytest.mark.parametrize("leg, rows", [("vector", 40), ("bm25", 60), ("fts", 60)])
def test_each_search_counts_its_own_rows(leg, rows):
    for given, lines in ((rows, [MORE.format(10)]), (rows - 1, [])):
        outcome = _hybrid(**{leg: [("one", 1.0)] * given}).query("q", pack_ids=["pack-a"], limit=10)
        assert len(outcome) == 1 and _limits(outcome.warnings) == lines


@pytest.mark.parametrize("whole, own, joined", [
    (None, None, None), (None, True, True), (True, None, True), (False, None, False), (None, False, False),
    (False, True, True), (True, False, True), (False, False, False)])
def test_two_searches_together_grow_when_one_of_them_does(whole, own, joined):
    assert _take_turns(_Found([], [], grows=whole), _Found([], [], grows=own), 10).grows is joined
