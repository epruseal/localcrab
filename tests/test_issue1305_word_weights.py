"""#1305: 재정렬의 낱말 점수도 드문 낱말을 무겁게, 낱말 하나를 한 번만 센다.

문서 빈도는 노드 낱말 검색이 그 질의에서 셈한 것이다. 저장소는 실제이고 의미 검색만 없다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.ontology import query as query_module
from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.leg_failure import BM25_FAILED
from opencrab.ontology.query import HybridQuery, _without_fork_sources, _word_counts
from opencrab.ontology.reranker import Reranker, _cross_scores
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

QUESTION = "가온 창고에서 짐을 옮길 때 먼저 확인해야 할 것은?"
RIGHT = "가온 창고는 바닥이 젖으면 미끄럽다. 짐을 옮기기 전에 불을 켜고 문을 끝까지 연다."
TEXTS = {
    "right": RIGHT,
    "car": "차를 고칠 때 먼저 확인해야 할 점. 부품을 살 때 확인해야 하고, 맡길 때도 먼저 확인해야 한다.",
    "paper": "서류를 낼 때 먼저 확인해야 한다. 이름을 적을 때 확인해야 할 것은 철자다.",
}
COMMON = ["밥을 지을 때 물을 먼저 붓는다", "문을 닫을 때 확인해야 할 것은 자물쇠다", "나갈 때 먼저 확인해야 한다", "책을 읽을 때 불을 켠다"]


class _Words(HybridQuery):
    """낱말 검색만 하는 검색. 재정렬이 받은 문서 빈도를 적는다."""

    def __init__(self, docs: Any) -> None:
        super().__init__(MagicMock(), SimpleNamespace(available=False), doc_store=docs)  # type: ignore[arg-type]

    def _vector_search(self, *_: Any, **__: Any) -> list[Any]:
        return []

    def _similarities(self, *_: Any, **__: Any) -> dict[str, float]:
        return {}


@pytest.fixture
def seen(monkeypatch):
    counts: list[Any] = []
    real = Reranker.rerank

    def watched(self: Any, *args: Any, **kw: Any) -> Any:
        counts.append(kw["counts"])
        return real(self, *args, **kw)

    monkeypatch.setattr(Reranker, "rerank", watched)
    return counts


@pytest.fixture
def make(tmp_path):
    made: list[Any] = []

    def _make(nodes: dict[str, str], sources: dict[str, str] | None = None, *, name: str = "doc") -> _Words:
        docs = LocalSQLDocStore(str(tmp_path / f"{name}.db"))
        hq = _Words(docs)
        made.append(hq)
        for key, text in nodes.items():
            docs.upsert_node_doc("evidence", "Evidence", key, {"text": text, "pack_id": "a"})
        for key, text in (sources or {}).items():
            docs.upsert_source(key, text, {"pack_id": "a", "space": "evidence", "node_id": key})
        assert docs.node_bm25_sync_pending() == 0
        return hq

    yield _make
    for hq in made:
        hq.stop_bm25_worker(timeout=10)
        hq._doc_store.close()


def _common(count: int = 80) -> dict[str, str]:
    return {f"common{i}": f"{COMMON[i % len(COMMON)]} {i}번" for i in range(count)}


def _ask(hq: HybridQuery, question: str = QUESTION, **kw: Any) -> Any:
    return hq.query(question, **{"pack_ids": ["a"], "limit": 5, "prefer_pack": False, **kw})


def _shape(outcome: Any) -> list[tuple[str, float]]:
    return [(r.node_id, r.score) for r in outcome.results]


def test_the_rare_name_beats_the_common_words():
    index = BM25Index.build([{"node_id": key, "space": "evidence", "node_type": "Evidence", "properties": {"text": text, "pack_id": "a"}}
                             for key, text in {**TEXTS, **_common()}.items()])
    scores = _cross_scores(QUESTION, TEXTS, index.search(QUESTION, pack_ids=["a"]).counts)
    assert scores["right"] == 1 and max(scores["car"], scores["paper"]) < 0.8


def test_the_answer_with_the_rare_name_comes_first(make):
    assert _shape(_ask(make({**_common(), **TEXTS})))[0][0] == "right"


def test_a_word_that_no_node_has_gets_the_largest_weight(make, seen):
    """원문에만 있는 이름은 노드의 문서 빈도가 0이다. 그런 낱말도 센다."""
    others = {key: text for key, text in TEXTS.items() if key != "right"}
    [(first, _score), *_] = _shape(_ask(make({**_common(), **others}, {"right": RIGHT, **others})))
    [(documents, df)] = seen
    assert first == "right" and documents == 82 and not df.get("가온")
    asked = {"name": "가온", "word": "먼저"}
    assert _cross_scores("가온 먼저", asked, (documents, df))["name"] == 1 > _cross_scores("가온 먼저", asked, (documents, df))["word"]


@pytest.mark.parametrize("memory", [False, True])
def test_a_search_without_a_hit_tells_the_counts(make, seen, memory):
    """찾는 공간에 노드가 없어도 원문은 답이 된다. 빈도는 공간으로 좁히지 않는다."""
    hq = make(_common())
    if memory:
        hq._node_index_store = lambda: None  # type: ignore[method-assign]
    hq._doc_store.upsert_source("s", RIGHT, {"pack_id": "a", "space": "resource"})
    assert _ask(hq, spaces=["resource"]).results
    assert seen[0][0] == 80 and seen[0][1]["먼저"] == 40


LONG = "긴이름" * 400  # 색인에는 해시로 들어간다.


@pytest.mark.parametrize("question", [QUESTION, "ZX90R에서 먼저", f"{LONG} 먼저"])
def test_every_way_to_search_gives_the_same_weights(make, seen, monkeypatch, question):
    nodes = {**_common(), **TEXTS, "code": "ZX90R 설명서", "long": f"{LONG} 안내"}
    hq = make(nodes, TEXTS)
    pruned: list[int] = []
    select = prune.select
    monkeypatch.setattr(prune, "select", lambda *a, **kw: pruned.append(1) or select(*a, **kw))
    with monkeypatch.context() as patch:
        patch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
        answers = [_shape(_ask(hq, question))]
    assert pruned
    with monkeypatch.context() as patch:
        patch.setenv("OPENCRAB_BM25_PRUNE", "0")
        answers.append(_shape(_ask(hq, question)))
    with monkeypatch.context() as patch:
        patch.setattr(hq, "_node_index_store", lambda: None)
        answers.append(_shape(_ask(hq, question)))
    terms = {term for _, df in seen for term in df}
    weights = [(documents, {term: df.get(term, 0) for term in terms}) for documents, df in seen]
    assert len(weights) == 3 and weights[0] == weights[1] == weights[2] and weights[0][0] == len(nodes)
    # 점수가 같은 결과끼리의 차례는 두 색인이 다를 수 있다.
    assert answers[0] == answers[1] and [score for _, score in answers[0]] == [score for _, score in answers[2]]
    if question.startswith(LONG):
        assert weights[0][1][LONG] == 1


@pytest.mark.parametrize("memory", [False, True])
def test_a_pack_outside_the_scope_does_not_change_the_answer(make, seen, memory):
    answers = []
    for name in ("alone", "beside"):
        hq = make({**_common(), **TEXTS}, TEXTS, name=name)
        if memory:
            hq._node_index_store = lambda: None  # type: ignore[method-assign]
        if name == "beside":
            for i in range(300):
                hq._doc_store.upsert_node_doc("evidence", "Evidence", f"secret{i}", {"text": "가온 창고에서", "pack_id": "secret"})
            hq._doc_store.node_bm25_sync_pending()
        answers.append(_shape(_ask(hq)))
    assert answers[0] == answers[1] and seen[0] == seen[1] and seen[0][0] == 83


def test_a_cut_memory_index_tells_no_counts(make, seen, monkeypatch):
    """상한에 걸린 메모리 색인에 어느 노드가 남는지는 다른 팩의 행이 바꾼다. 그 빈도는 원문의 차례를 바꾸지 못한다."""
    monkeypatch.setattr(query_module, "_BM25_NODE_LIMIT", 4)
    answers = []
    for name in ("alone", "beside"):
        hq = make({f"n{i}": word for i, word in enumerate(("앞글", "가온", "먼저", "다른", "공통"))}, name=name)
        hq._node_index_store = lambda: None  # type: ignore[method-assign]
        for word in ("먼저", "가온"):
            hq._doc_store.upsert_source(word, word, {"pack_id": "a", "space": "resource"})
        if name == "beside":
            hq._doc_store.upsert_node_doc("evidence", "Evidence", "secret", {"text": "무관", "pack_id": "secret"})
        outcome = _ask(hq, "가온 먼저", spaces=["resource"])
        assert any("partial rows" in line for line in outcome.warnings)
        answers.append(_shape(outcome))
    assert answers[0] == answers[1] and len(answers[0]) == 2 and seen == [(0, {})] * 2


def test_each_search_of_auto_pack_uses_its_own_counts(make, seen):
    hq = make({**_common(), **TEXTS}, TEXTS)
    for i in range(7):
        hq._doc_store.upsert_node_doc("evidence", "Evidence", f"other{i}", {"text": "딴 이야기", "pack_id": "b"})
    hq._doc_store.node_bm25_sync_pending()
    outcome = _ask(hq, pack_ids=["a", "b"], prefer_pack=True)
    assert outcome.selected_packs[0]["pack_id"] == "a"
    assert [documents for documents, _df in seen] == [90, 83]


@pytest.mark.parametrize("how", ["off", "failed", "empty"])
def test_a_question_without_counts_weighs_each_word_alike(make, seen, how):
    hq = make({} if how == "empty" else {**_common(), **TEXTS}, TEXTS)
    if how == "failed":
        hq._doc_store.node_bm25_search = MagicMock(side_effect=RuntimeError("broken"))
    outcome = _ask(hq, use_bm25=how != "off")
    assert {r.node_id for r in outcome.results} == set(TEXTS)
    assert seen == [(0, {})]
    assert bool([line for line in outcome.warnings if "BM25" in line or line == BM25_FAILED]) == (how == "failed")
    same = _cross_scores("가온 먼저", {"name": "가온", "word": "먼저"}, seen[0])
    assert same == {"name": 1, "word": 1}


def test_the_hits_without_an_old_fork_anchor_keep_the_counts():
    index = BM25Index.build([{"node_id": "n", "space": "s", "node_type": "T", "properties": {"text": "사과", "pack_id": "a"}}])
    hits = index.search("사과", pack_ids=["a"])
    assert _word_counts(_without_fork_sources("사과", hits)) == hits.counts == (1, {"사과": 1})
    assert index.search("사과", pack_ids=["b"]).counts == (0, {})
    assert _word_counts([]) == (0, {})


def test_a_question_without_a_word_gives_no_word_score():
    assert _cross_scores("!!!", TEXTS, (3, {})) == dict.fromkeys(TEXTS, 0.0) and _cross_scores("가온", {}, (0, {})) == {}
