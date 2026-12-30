"""#1485: ``limit``을 40까지 늘려도 첫 결과와 앞세운 팩이 바뀌지 않는다. 자료는 지어낸 것이다."""

from __future__ import annotations

import math
from contextlib import nullcontext

import pytest

from opencrab.ontology.query import HybridQuery, _profile_for_query
from opencrab.ontology.text_cues import RARE_NAME, SURE_NAMES
from opencrab.pack.ownership import create_pack
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import PACK
from tests.test_issue1218_rare_names import _ask as _ask_legs
from tests.test_issue1218_rare_names import _fusion, _ids, _legs
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_query_lexical_reservation import _hybrid

WORD = "꽃잎"
PLAIN, RELATED = "온실 여과기", "why connect chain"


@pytest.fixture
def shelf(world, monkeypatch):  # noqa: F811
    """낱말이 맞는 글 둘은 벡터로 40번째와 41번째이고, 낱말 검색의 차례는 그 반대다."""
    dep = world().dep  # noqa: F811
    create_pack(dep.sql, dep.user_id, SECOND)
    texts = {f"r{n:02d}": f"온실 기록 {n}" for n in range(39)}
    texts |= {"near": f"{WORD} 기록 가", "far": f"{WORD} 기록 나"}
    # 질문과의 유사도다. 낱말이 맞는 둘은 0보다 작다.
    near = {text: 0.15 - n / 300 for n, text in enumerate(texts.values())} | {texts["near"]: -0.1, texts["far"]: -0.2, WORD: 1.0}
    monkeypatch.setattr(dep.vec, "_ef", lambda asked: [
        [near[text], math.sqrt(1 - near[text] ** 2)] + [0.0] * (dep.vec._dim - 2) for text in asked])
    packs = {key: SECOND if key == "far" or key in {"r00", "r03", "r05", "r06"} else PACK for key in texts}
    shared = getattr(dep.sql, "shared_file", None)
    for pack in (SECOND, PACK):  # 점수가 같으면 먼저 넣은 글이 낱말 검색의 앞이다.
        rows = [key for key in texts if packs[key] == pack]
        metas = [{"pack_id": pack, "source": pack, "space": "evidence", "node_id": key} for key in rows]
        with nullcontext() if shared is None else shared_write_unit(dep.sql):
            if shared is not None:
                shared.validate_pack_writes({pack: shared.pack_incarnation(pack)})
                shared._uow.requested_pack = pack
            for key, meta in zip(rows, metas):
                dep.docs.upsert_source(key, texts[key], meta)
            dep.vec.upsert_texts(texts=[texts[key] for key in rows], metadatas=metas, ids=rows)
    return dep


@pytest.mark.parametrize("scope", [{}, {"pack_ids": [PACK, SECOND]}])
def test_the_first_results_and_the_pack_stay(shelf, scope):
    def ask(limit):
        answer = shelf.mcp("ontology_query", question=WORD, limit=limit, **scope)
        assert "error" not in answer, answer
        return [row["node_id"] for row in answer["results"]], answer["selected_packs"]

    assert [hit["source_id"] for hit in shelf.docs.keyword_search(WORD, pack_ids=[PACK, SECOND])] == ["far", "near"]
    assert [hit["id"] for hit in shelf.vec.query(WORD, 41)][-2:] == ["near", "far"]
    ids, packs = ask(40)
    assert ids[0] == "near" and len(ids) == 40
    assert [pack["pack_id"] for pack in packs] == ([] if scope else [PACK])
    for limit in (1, 5, 10, 20, 25):
        assert ask(limit) == (ids[:limit], packs), limit


@pytest.mark.parametrize("prefer", [True, False])
def test_the_kept_hits_do_not_move_with_the_limit(prefer):
    """창이 ``limit``을 따라가면 드문 이름이 든 글이 10에서는 열째, 20에서는 스무째에 온다."""
    hq = _legs(bm25=[("gold", True)])
    whole = _ask_legs(hq, prefer=prefer, limit=40)
    assert _ids(whole)[9] == "gold" and len(whole.results) > 10
    for limit in (10, 11, 20):
        got = _ask_legs(hq, prefer=prefer, limit=limit)
        assert _ids(got) == _ids(whole)[:limit] and got.selected_packs == whole.selected_packs, limit


def test_a_kept_hit_votes_the_same_for_every_limit():
    """드문 이름이 든 글은 투표가 보는 앞 열 개에 든다."""
    votes = []
    for limit in (10, 20, 40):
        hq = _legs(bm25=[("b1", True), ("b2", True)], fts=[("f1", True), ("f2", True)])
        votes.append(_ask_legs(hq, limit=limit).selected_packs)
    assert votes[0] == votes[1] == votes[2] and votes[0][0]["score"] < 1


def test_the_line_counts_the_whole_answer():
    """이름이 든 글 넷과 BM25의 1위가 자리를 다 쓴다. FTS의 1위는 열째 뒤에 있고, 그것까지 돌려주면 줄이 없다."""
    hq = _legs(bm25=[(key, False) for key in ("b1", "n1", "n2")], fts=[(key, False) for key in ("f1", "n3", "n4")])
    for name in ("_bm25_search", "_fts_search"):
        find = getattr(hq, name)
        setattr(hq, name, lambda *args, find=find, **kw: [
            {**hit, **({SURE_NAMES: ("qx1400r",)} if hit["node_id"][0] == "n" else {})} for hit in find(*args, **kw)])
    ten, twenty = (_ask_legs(hq, prefer=False, limit=limit) for limit in (10, 20))
    assert "b1" in _ids(ten) and "f1" not in _ids(ten) and len(_fusion(ten)) == 1
    assert "f1" in _ids(twenty)[10:] and _fusion(twenty) == []


@pytest.mark.parametrize("prefer", [True, False])
@pytest.mark.parametrize("rerank", [True, False])
def test_the_scores_go_down_after_a_kept_hit(rerank, prefer):
    """벡터의 앞 열은 점수가 높고, 지킨 글은 낮다. 열한째부터 점수가 다시 오르지 않는다."""
    hq = _hybrid(vector=[*((f"n{i}", 1.0 - i / 100) for i in range(20)), ("gold", 0.01)], bm25=[("gold", 9.0)])
    for hit in hq._bm25_search.return_value:
        hit[RARE_NAME] = True
    got = {limit: hq.query(PLAIN, pack_ids=["pack-a", "pack-b"], limit=limit, use_rerank=rerank, prefer_pack=prefer).results
           for limit in (10, 11, 21)}
    scores = [row.score for row in got[21]]
    assert len(scores) == 21 and scores == sorted(scores, reverse=True)
    for limit in (10, 11):
        assert [(row.node_id, row.score) for row in got[limit]] == [(row.node_id, row.score) for row in got[21]][:limit]
    if not rerank and not prefer:
        assert [row.node_id for row in got[21]][8:11] == ["n8", "gold", "n9"]


@pytest.mark.parametrize("question, narrow", [(PLAIN, (40, 60, 60)), (RELATED, (80, 100, 100))])
def test_there_are_two_widths(question, narrow, monkeypatch):
    """40까지는 10의 폭이고 재정렬이 그만큼 매긴다. 40을 넘으면 모든 검색이 가장 넓다."""
    assert _profile_for_query(question, 10, 1).rerank_limit == 40
    graph = []
    monkeypatch.setattr(HybridQuery, "_graph_expand", lambda self, ids, depth, limit, **kw: graph.append(limit) or [])
    for limit in (1, 9, 10, 11, 40, 41, 400):
        hq = _hybrid(vector=[("a", 1.0)])
        hq.query(question, pack_ids=["pack-a"], limit=limit)
        vector, bm25, fts = (getattr(hq, f"_{name}_search").call_args.args[2] for name in ("vector", "bm25", "fts"))
        assert bm25 == fts and (vector, bm25, graph[-1]) == (narrow if limit <= 40 else (80, 180, 220)), limit


@pytest.mark.parametrize("rerank", [True, False])
def test_each_limit_is_filled(rerank):
    """한 검색만 돌아도 40개까지 채운다. 재정렬의 상한도 알릴 것이 없다."""
    hits = [(f"n{i}", 300.0 - i) for i in range(400)]
    for limit in (10, 20, 40, 41, 80):
        hq = _hybrid()
        hq._vector_search = lambda _q, _s, rows, **_kw: _hybrid(vector=hits[:rows])._vector_search()
        got = hq.query(PLAIN, pack_ids=["pack-a"], limit=limit, use_rerank=rerank)
        assert _ids(got) == [node for node, _score in hits[:limit]] and not [w for w in got.warnings if "limit: " in w], limit


@pytest.mark.parametrize("limit, width", [(4, 60), (50, 180)])
def test_the_search_for_an_article_keeps_its_width(limit, width):
    """조문을 찾는 검색은 ``limit``과 상관없이 20의 폭이다. 번호를 인용한 글이 많아서다."""
    hq = _hybrid(bm25=[(f"n{i}", 60.0 - i) for i in range(60)])
    hq.query("제99조", pack_ids=["pack-a"], limit=limit)
    first, *others = [call.args[2] for call in hq._fts_search.call_args_list]
    assert first == width and {*others} == {120}
