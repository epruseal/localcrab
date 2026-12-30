"""#1258, #1257: 결합 점수에 질문과의 유사도를 섞고, 낱말 점수는 글의 앞부분만 나눈다.

저장소는 진짜이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import dataclasses
import math
import sqlite3
from collections import Counter
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _vec_helpers import build_vector_store

from opencrab.ontology import query as query_module
from opencrab.ontology import reranker
from opencrab.ontology.query import _EMBED_FALLBACK_WARNING, _MODEL_FAILED, HybridQuery, QueryResult
from opencrab.ontology.rerank_server import RerankFailedError
from opencrab.ontology.reranker import _CROSS_CHARS, Reranker, mix_similarity
from opencrab.stores import _prepared_embeddings, resilient_embedding
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.versions.search import VersionEpochMismatchError
from tests._version_env import PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests._version_search_env import SearchEnv
from tests.test_vector_store_parity import _drop_pg_table

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

QUESTION = "이사할 때 전세금을 돌려받는 절차"
NEAR = ("near", "임대차가 끝나면 세입자는 보증금 반환을 청구하고 전세권 등기를 말소하는 절차를 밟는다", 0.66)
FAR = ("far", "지금이 이사할 때? 봄 분양 시장 전망이 엇갈린다", 0.32)
OTHER = ("other", "포장 이사 업체를 고르는 방법", 0.45)
# 의미 검색은 limit 40까지 40개, 저장소의 조회를 다시 할 때 160개를 찾는다. 그 자리를 채워 far와 other를 밖으로 민다. 질문과 겹치는 낱말은 없다.
CROWD = [(f"crowd{n:02d}", f"zz{n:02d} qq{n:02d}", 0.5) for n in range(170)]


class _Embed:
    """글마다 질문과의 코사인이 정해진 벡터를 준다. 요청한 글을 센다."""

    def __init__(self) -> None:
        self.cosine = {QUESTION: 1.0}
        self.asked: Counter[str] = Counter()
        self.broken = False
        self.first: float | None = None  # 첫 요청만 받는 질문의 다른 벡터

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.asked.update(texts)
        if self.broken:
            raise RuntimeError("no embedding server")
        if self.first is not None:
            first, self.first = self.first, None
            return [[first, -math.sqrt(1 - first * first)] for _ in texts]
        return [[c := self.cosine[text], math.sqrt(1 - c * c)] for text in texts]


class _Env:
    def __init__(self, tmp_path: Any, backend: str = "sqlite-vec") -> None:
        self.embed = _Embed()
        self.vec = build_vector_store(backend, tmp_path, 2, ef=self.embed)
        self.docs = LocalSQLDocStore(str(tmp_path / "doc.db"))
        self.hybrid = HybridQuery(self.vec, MagicMock(available=False), doc_store=self.docs)
        self.reads: list[tuple[list[str], list[str]]] = []
        read = self.vec.distances_of

        def watched(vector: list[float], ids: list[str], packs: list[str], **kw: Any) -> list[dict[str, Any]]:
            self.reads.append((list(ids), list(packs)))
            return read(vector, ids, packs, **kw)

        self.vec.distances_of = watched

    def add(self, node: str, text: str, cosine: float | None, *, pack: str = "a", row: str | None = None,
            doc: str = "source", space: str = "evidence", stands_for: str | None = None) -> None:
        """글 하나와 그 벡터. ``doc``은 어느 낱말 검색이 찾는지이고, ``row``는 노드와 다른 원문 id다.

        ``stands_for``는 벡터 행의 메타데이터가 가리키는 노드다."""
        meta = {"pack_id": pack, "space": space, "node_id": node}
        if doc in ("source", "both"):
            self.docs.upsert_source(row or node, text, meta)
        if doc in ("node", "both"):
            self.docs.upsert_node_doc("evidence", "Evidence", node, {"pack_id": pack, "text": text})
        if cosine is not None:
            self.embed.cosine[text] = cosine
            self.vec.upsert_texts([text], [{**meta, "node_id": stands_for or node}], [row or node])

    def add_crowd(self) -> None:
        self.embed.cosine.update({text: cosine for _, text, cosine in CROWD})
        self.vec.upsert_texts([text for _, text, _ in CROWD],
                              [{"pack_id": "a", "space": "evidence", "node_id": node} for node, *_ in CROWD], [node for node, *_ in CROWD])

    def ask(self, *, packs: tuple[str, ...] = ("a",), limit: int = 3, **kw: Any) -> Any:
        self.embed.asked.clear()
        self.reads.clear()
        return self.hybrid.query(QUESTION, pack_ids=list(packs), limit=limit, **kw)

    def close(self) -> None:
        self.hybrid.stop_bm25_worker(timeout=10)
        self.docs.close()


@pytest.fixture(params=["sqlite-vec", "pg"])
def env(request, tmp_path):
    e = _Env(tmp_path, request.param)
    yield e
    e.close()
    _drop_pg_table(e.vec) if request.param == "pg" else e.vec.close()


@pytest.fixture
def seeded(env):
    env.add(*NEAR)
    env.add(*FAR, doc="both")
    env.add(*OTHER, doc="node")
    env.add_crowd()
    return env


def _shape(outcome: Any) -> tuple[Any, ...]:
    return [(r.node_id, r.score, r.text) for r in outcome.results], outcome.warnings


def _ids(outcome: Any) -> list[str]:
    return [r.node_id for r in outcome.results]


@pytest.fixture
def unmixed(monkeypatch):
    """섞기가 없는 제품의 답을 준다. 대조군이다."""
    def ask(env: _Env, **kw: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(query_module, "mix_similarity", lambda items, _similarity, _cover: items)
            return env.ask(**kw)

    return ask


@pytest.fixture
def before(unmixed, monkeypatch):
    """섞지도 않고 낱말 점수가 온 글을 나누는 제품의 답을 준다. 두 이슈 앞의 계산이다."""
    def ask(env: _Env, **kw: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(reranker, "_CROSS_CHARS", 10**9)
            return unmixed(env, **kw)

    return ask


# ───────────────────── 차례 ─────────────────────


# (문서 수, 낱말마다 그 낱말이 든 문서 수). 때와 절차는 흔하고 먼 글이 맞은 이사할은 드물다. 가까운 글에 가장 불리하다.
COUNTS = (1000, {"때": 400, "절차": 100, "이사": 30, "이사할": 5, "사할": 5, "전세금을": 5, "전세": 20, "세금": 60, "금을": 100, "돌려받는": 3,
                 "돌려": 20, "려받": 3, "받는": 80})


@pytest.mark.parametrize(("counts", "scores"), [((0, {}), (0.7121, 0.68, 0.5336)), (COUNTS, (0.6893, 0.68, 0.5366))])
def test_the_example_of_the_issue(counts, scores):
    def leg(source: str, *rows: tuple[str, str, float]) -> list[dict[str, Any]]:
        return [{"node_id": n, "text": t, "metadata": {}, "source": source, "score": 1.0} for n, t, _ in rows]

    ranked = Reranker().rerank(QUESTION, [leg("vector", NEAR), leg("bm25", FAR, OTHER, NEAR), leg("keyword", FAR, OTHER)],
                               top_k=None, counts=counts)
    assert [i["node_id"] for i in ranked] == ["far", "near", "other"]
    mixed = mix_similarity(ranked, {n: c for n, _, c in (NEAR, FAR, OTHER)})
    assert [(i["node_id"], i["rerank_score"]) for i in mixed] == [*zip(("near", "far", "other"), scores)]


def _add_common_word(env: _Env) -> None:
    """가까운 글에 맞은 낱말(절차)을 흔하게 한다. 그러면 표현이 겹친 먼 글의 낱말 점수가 더 높다(#1305)."""
    env.add(*NEAR, doc="both")
    for n in range(6):
        env.add(f"paper{n}", f"서류 {n} 절차", 0.1, doc="node")


def test_a_near_text_goes_before_a_text_that_shares_only_an_expression(seeded, unmixed):
    _add_common_word(seeded)
    assert _ids(unmixed(seeded))[0] == "far", "섞지 않으면 먼 글이 첫 자리다"
    got = seeded.ask()
    assert _ids(got)[0] == "near"
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True) and all(0 < s <= 1.5 for s in scores)


def _ask_and_weight(env: _Env, **kw: Any) -> tuple[Any, float]:
    """답과, 그 답의 점수에서 유사도가 받은 몫을 준다(#1338)."""
    with patch.object(query_module, "mix_similarity", wraps=mix_similarity) as mix:
        outcome = env.ask(**kw)
    cover = mix.call_args.args[2]
    assert 0 < cover < 1, "질문의 낱말 일부만 글에 있다"
    return outcome, 1 + 6 * (1 - cover)


def _mean(rank: float, cosine: float, weight: float) -> Any:
    return pytest.approx((rank + weight * cosine) / (1 + weight), abs=1e-3)


def test_the_score_is_a_mean_of_the_rank_score_and_the_similarity(seeded, unmixed):
    before = {r.node_id: r.score for r in unmixed(seeded, limit=8).results}
    outcome, weight = _ask_and_weight(seeded, limit=8)
    after = {r.node_id: r.score for r in outcome.results}
    assert {"near", "far", "other"} <= before.keys() & after.keys()
    for node, _, cosine in (NEAR, FAR, OTHER):
        assert after[node] == _mean(before[node], cosine, weight)


def test_a_result_without_a_vector_counts_as_one_in_the_middle():
    items = [{"node_id": n, "rerank_score": s} for n, s in (("a", 0.8), ("bare", 0.7), ("b", 0.6), ("c", 0.5))]
    mixed = mix_similarity(items, {"a": 0.2, "b": 0.9, "c": 0.4, "unknown": 1.0})
    assert [(i["node_id"], i["rerank_score"]) for i in mixed] == [("b", 0.75), ("bare", 0.55), ("a", 0.5), ("c", 0.45)]
    assert [i["rerank_score"] for i in items] == [0.8, 0.7, 0.6, 0.5], "받은 것을 고치지 않는다"


def test_a_similarity_of_zero_is_a_similarity():
    items = [{"node_id": n, "rerank_score": 0.5} for n in "abc"]
    assert [i["rerank_score"] for i in mix_similarity(items, {"a": 0.4, "b": 0.0, "c": 0.6})] == [0.55, 0.45, 0.25]


def test_equal_means_keep_the_order_and_no_similarity_changes_nothing():
    items = [{"node_id": "a", "rerank_score": 0.5}, {"node_id": "b", "rerank_score": 0.25}]
    assert [i["node_id"] for i in mix_similarity(items, {"a": 0.25, "b": 0.5})] == ["a", "b"]
    assert mix_similarity(items, {}) is items and mix_similarity(items, {"c": 0.5}) is items


# ───────────────────── 무엇을 읽는가 ─────────────────────


def test_only_the_candidates_without_a_distance_are_read(seeded):
    seeded.ask()
    [(ids, packs)] = seeded.reads
    assert ids == ["far", "other"] and packs == ["a"]


def test_the_row_that_the_keyword_search_found_is_read(env):
    """노드의 id와 원문 행의 id가 다르면 의미 검색이 그 노드로 돌려줄 행을 읽는다."""
    env.add(*NEAR)
    env.add_crowd()
    env.add("far", FAR[1], 0.32, row="far-chunk")
    got, weight = _ask_and_weight(env, limit=8)
    assert env.reads == [(["far", "far-chunk"], ["a"])]
    [far] = [r for r in got.results if r.node_id == "far"]
    assert far.score == _mean(_rank_score(env, "far"), 0.32, weight)


def _rank_score(env: _Env, node: str, **kw: Any) -> float:
    env.vec.distances_of = None  # 읽지 못하는 저장소의 점수는 지금의 점수다
    return next(r.score for r in env.ask(limit=8, **kw).results if r.node_id == node)


@pytest.mark.parametrize(("other", "kw"), [
    ({"pack": "secret"}, {}),                                   # 찾는 팩이 아니다
    ({"pack": "b"}, {"packs": ("a", "b")}),                     # 찾는 팩이지만 후보의 팩이 아니다
    ({"space": "claim"}, {"spaces": ["evidence"]}),             # 의미 검색이 거르는 공간이다
    ({"stands_for": "someone-else"}, {}),                       # id는 같지만 다른 노드의 조각이다
], ids=["private", "pack", "space", "node"])
def test_a_row_that_is_not_of_the_candidate_is_as_no_row(env, other, kw):
    """같은 id의 벡터가 그 후보의 것이 아니면 답은 그 행이 없을 때와 같다."""
    env.add(*NEAR)
    env.add_crowd()
    env.add("far", FAR[1], None, doc="both")
    without = env.ask(limit=8, **kw)
    assert "far" in _ids(without)
    env.add("far", "감춘 글", 0.49, doc="", **other)
    assert _shape(env.ask(limit=8, **kw)) == _shape(without) and env.reads[-1][0] == ["far"]
    env.vec.delete(["far"])
    env.add("far", FAR[1], 0.49, doc="")
    assert _shape(env.ask(limit=8, **kw)) != _shape(without), "후보의 행이면 점수가 바뀐다"


def test_non_text_target_keeps_the_distance_of_the_row(seeded):
    """뒤늦게 읽은 벡터도 노드 id가 목록이면 원문 id를 쓴다."""
    read = seeded.vec.distances_of

    def old_rows(*args, **kw):
        rows = read(*args, **kw)
        for row in rows:
            row["metadata"]["node_id"] = ["other"]
        return rows

    expected = seeded.ask()
    assert seeded.reads == [(["far", "other"], ["a"])]
    with patch.object(seeded.vec, "distances_of", old_rows):
        assert _shape(seeded.ask()) == _shape(expected)


@pytest.mark.parametrize("cosine", [0.95, 0.9])
def test_a_hit_of_another_pack_is_not_the_similarity_of_the_candidate(env, cosine):
    """두 팩의 결과가 갈린다. 벡터가 없는 원문은 두 벡터의 가운데 점수를 쓴다."""
    env.add(*NEAR)
    env.add("far", "다른 팩의 글", cosine, pack="b", row="far-of-b", doc="")
    env.add("far", FAR[1], None)
    outcome, weight = _ask_and_weight(env, limit=8, packs=("a", "b"))
    rows = outcome.results
    results = {r.node_id: r for r in rows}
    assert len(rows) == len(results) == 3
    assert results["far"].metadata["pack_id"] == "a" and results["far-of-b"].metadata["pack_id"] == "b"
    rank = _rank_score(env, "far", packs=("a", "b"))
    assert results["far"].score == _mean(rank, (NEAR[2] + cosine) / 2, weight)


@pytest.mark.parametrize("first", [True, False], ids=["vector-first", "vector-last"])
@pytest.mark.parametrize("pack", [None, "", "missing", "7", 7])
def test_a_leg_without_a_pack_keeps_the_similarity_of_the_hit(seeded, first, pack):
    """의미 검색의 적중에는 늘 팩이 있다. 병합은 빈 값으로 덮지 않으므로, 다른 레그에 팩이 없어도 후보의 팩은 적중의 팩이다."""
    hit = QueryResult(source="vector", node_id="n", score=0.8, text="글", metadata={"pack_id": "7"})
    other = {"node_id": "n", "text": "글", "source": "bm25", "score": 1.0, "metadata": {} if pack == "missing" else {"pack_id": pack}}
    ranked = Reranker().rerank(QUESTION, [[hit.to_dict()], [other]] if first else [[other], [hit.to_dict()]], top_k=None)
    with _prepared_embeddings.reused():
        seeded.vec._embed([QUESTION])
        found = seeded.hybrid._similarities(QUESTION, ranked, [hit], [], pack_ids=["7"], spaces=None, version=None)
    assert found == {"n": 0.8} and seeded.reads == []


def test_the_nearest_hit_counts_and_a_similarity_is_never_negative(env):
    env.add("near", "멀리 있는 조각", 0.3, row="near-2", doc="")
    env.add(*NEAR)
    env.add("back", "이사할 때의 다른 이야기", -0.4)
    outcome, weight = _ask_and_weight(env, limit=8)
    got = {r.node_id: r.score for r in outcome.results}
    assert got["near"] == _mean(_rank_score(env, "near"), NEAR[2], weight)
    assert got["back"] == _mean(_rank_score(env, "back"), 0, weight)


def test_a_row_far_behind_the_question_is_as_far_as_one_at_a_right_angle(env):
    env.add(*NEAR)
    env.add_crowd()
    env.add("back", "이사할 때의 다른 이야기", -0.4)
    outcome, weight = _ask_and_weight(env, limit=8)
    got = {r.node_id: r.score for r in outcome.results}
    assert env.reads == [(["back"], ["a"])]
    assert got["back"] == _mean(_rank_score(env, "back"), 0, weight)


# ───────────────────── 섞지 않는 질의 ─────────────────────


def _add_long(env: _Env) -> None:
    """앞 4,000자 뒤에만 질문의 낱말이 있는 글. 낱말 검색은 온 글에서 찾는다."""
    env.add("long", "가 " * (_CROSS_CHARS // 2) + "전세금을 돌려받는 절차 " * 5, 0.2)


def test_a_failed_vector_search_leaves_the_ranking(seeded, before):
    """글이 모두 4,000자 안이면 의미 검색이 실패한 질의의 차례, 점수, 경고가 전과 같다."""
    seeded.embed.broken = True
    plain = before(seeded)
    asked = seeded.embed.asked[QUESTION]
    got = seeded.ask()
    assert _shape(got) == _shape(plain) and _ids(got)[0] == "far"
    assert any("vector" in w for w in got.warnings)
    assert seeded.reads == [] and seeded.embed.asked[QUESTION] == asked


def test_a_long_text_changes_only_what_the_word_score_reads(seeded, unmixed, before):
    """의미 검색이 실패해도 자르기는 그대로다. 전과 다른 것은 낱말 점수가 보는 범위뿐이다."""
    _add_long(seeded)
    seeded.embed.broken = True
    got, whole = seeded.ask(limit=8), before(seeded, limit=8)
    assert _shape(got) == _shape(unmixed(seeded, limit=8)) and seeded.reads == []
    assert sorted((r.node_id, r.text) for r in got.results) == sorted((r.node_id, r.text) for r in whole.results)
    assert got.warnings == whole.warnings
    [cut], [uncut] = ([r.score for r in answer.results if r.node_id == "long"] for answer in (got, whole))
    assert cut < uncut


def test_without_reranking_nothing_changes(seeded, before):
    _add_long(seeded)
    got = seeded.ask(limit=8, use_rerank=False)
    assert seeded.reads == [] and "long" in _ids(got)
    assert _shape(got) == _shape(before(seeded, limit=8, use_rerank=False))


@pytest.mark.parametrize("prefer", [False, True])
def test_a_failed_read_leaves_the_ranking(seeded, unmixed, caplog, prefer):
    plain = unmixed(seeded, packs=("a", "b"), prefer_pack=prefer)

    def fail(*_: Any, **__: Any) -> None:
        raise sqlite3.OperationalError("the words of the question")

    seeded.vec.distances_of = fail
    got = seeded.ask(packs=("a", "b"), prefer_pack=prefer)
    assert _shape(got) == _shape(plain)
    lines = [r.getMessage() for r in caplog.records if "similarity" in r.getMessage()]
    assert lines and all("OperationalError" in line and "words" not in line for line in lines)


def test_a_store_without_the_read_leaves_the_ranking(seeded, unmixed):
    plain = unmixed(seeded)
    seeded.vec.distances_of = None
    assert _shape(seeded.ask()) == _shape(plain)


@pytest.mark.parametrize("error", [MemoryError, VersionEpochMismatchError])
def test_an_error_that_ends_the_query_passes_through(seeded, error):
    seeded.vec.distances_of = MagicMock(side_effect=error)
    with pytest.raises(error):
        seeded.ask()


# ───────────────────── 임베딩 요청, 두 번 찾는 질의, 재정렬 서버 ─────────────────────


@pytest.mark.parametrize("prefer", [False, True])
def test_one_request_embeds_the_question(seeded, prefer):
    seeded.add("b0", "다른 팩의 이야기", 0.1, pack="b")
    got = seeded.ask(packs=("a", "b"), prefer_pack=prefer)
    assert len(seeded.reads) == 1 + prefer and _ids(got)[0] == "near"
    assert seeded.embed.asked == {QUESTION: 1}


@pytest.mark.parametrize("rerank", [True, False])
def test_a_repeated_search_embeds_the_question_again(seeded, monkeypatch, rerank):
    """저장소의 조회만 실패한 재시도는 전처럼 새 벡터로 찾는다. 유사도도 그 벡터의 것이다."""
    find, calls = seeded.vec.query, []

    def fails_once(*args: Any, **kw: Any) -> Any:
        calls.append(find(*args, **kw))
        if len(calls) % 2:
            raise sqlite3.OperationalError
        return calls[-1]

    monkeypatch.setattr(seeded.vec, "query", fails_once)
    plain = seeded.ask(use_rerank=rerank)
    seeded.embed.first = 0.1  # 첫 요청만 다른 모델이 처리했다
    got = seeded.ask(use_rerank=rerank)
    assert _shape(got) == _shape(plain) and seeded.embed.asked == {QUESTION: 2}
    assert [ids for ids, _ in seeded.reads] == [["far", "other"]] * rerank


def test_a_search_that_failed_after_the_embedding_leaves_the_ranking(seeded, unmixed, monkeypatch):
    """질문의 벡터가 있어도 의미 검색이 답하지 못했으면 섞지 않는다."""
    find = seeded.vec.query

    def fails(*args: Any, **kw: Any) -> None:
        find(*args, **kw)
        raise sqlite3.OperationalError

    monkeypatch.setattr(seeded.vec, "query", fails)
    plain, got = unmixed(seeded), seeded.ask()
    assert _shape(got) == _shape(plain) and _ids(got)[0] == "far" and seeded.reads == []


def test_an_open_table_of_the_caller_is_used(seeded):
    with _prepared_embeddings.reused():
        seeded.vec._embed([QUESTION])
        got = seeded.ask()
        assert not seeded.embed.asked
    assert _shape(got) == _shape(seeded.ask()) and _ids(got)[0] == "near" and seeded.embed.asked == {QUESTION: 1}


def test_the_fallback_model_is_told_when_only_the_similarity_uses_it(seeded, monkeypatch):
    """의미 검색의 결과가 비어도 대체 모델의 벡터가 순위에 들면 알린다."""
    find = seeded.vec.query

    def empty(*args: Any, **kw: Any) -> list[Any]:
        find(*args, **kw)
        resilient_embedding._record_backend(True)
        return []

    monkeypatch.setattr(seeded.vec, "query", empty)
    got = seeded.ask()
    assert got.warnings.count(_EMBED_FALLBACK_WARNING) == 1
    seeded.vec.distances_of = None
    plain = seeded.ask()
    assert _shape(got)[0] != _shape(plain)[0] and _EMBED_FALLBACK_WARNING not in plain.warnings


def test_the_fallback_model_is_told_once(seeded, monkeypatch):
    find = seeded.vec.query

    def by_the_fallback(*args: Any, **kw: Any) -> list[Any]:
        hits = find(*args, **kw)
        resilient_embedding._record_backend(True)
        return hits

    monkeypatch.setattr(seeded.vec, "query", by_the_fallback)
    got = seeded.ask()
    assert seeded.reads and got.warnings.count(_EMBED_FALLBACK_WARNING) == 1


def test_nothing_is_embedded_or_read_without_the_vector_of_the_question(seeded):
    seeded.embed.asked.clear()
    assert seeded.hybrid._similarities(QUESTION, [{"node_id": "far"}], [], [], pack_ids=["a"], spaces=None, version=None) == {}
    assert seeded.reads == [] and not seeded.embed.asked


@pytest.mark.parametrize("failing", [0, 1])
def test_one_of_the_two_searches_without_the_similarity(seeded, failing):
    """한 검색만 유사도를 읽지 못해도 번갈아 싣는 차례와 내려가는 점수가 그대로다."""
    _add_common_word(seeded)
    seeded.add("b0", "다른 팩의 이야기", 0.1, pack="b")
    read, calls = seeded.vec.distances_of, []

    def sometimes(*args: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) - 1 == failing:
            raise sqlite3.OperationalError
        return read(*args, **kw)

    seeded.vec.distances_of = sometimes
    got = seeded.ask(packs=("a", "b"), prefer_pack=True)
    assert len(calls) == 2 and _ids(got)[:2] == (["far", "near"] if failing == 0 else ["near", "far"])
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True)


def test_both_rankings_of_a_preferred_pack_have_the_similarity(seeded, monkeypatch):
    seeded.add("b0", "다른 팩의 이야기", 0.1, pack="b")
    rankings: list[list[str]] = []
    mix = query_module.mix_similarity

    def watched(items: list[dict[str, Any]], similarity: Any, cover: float) -> list[dict[str, Any]]:
        out = mix(items, similarity, cover)
        rankings.append([i["node_id"] for i in out if i["node_id"] in ("near", "far")])
        assert similarity["far"] == pytest.approx(0.32, abs=1e-6)
        return out

    monkeypatch.setattr(query_module, "mix_similarity", watched)
    got = seeded.ask(packs=("a", "b"), prefer_pack=True)
    assert got.selected_packs[0]["pack_id"] == "a" and rankings == [["near", "far"]] * 2
    assert [packs for _, packs in seeded.reads] == [["a", "b"], ["a"]]


def test_the_rerank_server_reads_the_mixed_ranking(seeded):
    seeded.hybrid._rerank_server = model = MagicMock()
    model.scores.side_effect = lambda _question, texts: [0.0] * len(texts)
    got = seeded.ask()
    assert model.scores.call_args.args[1][0] == NEAR[1] and _ids(got)[0] == "near"
    model.scores.side_effect = RerankFailedError
    failed = seeded.ask()
    seeded.hybrid._rerank_server = None
    assert _shape(failed)[0] == _shape(seeded.ask())[0] and _MODEL_FAILED in failed.warnings


def test_a_folded_member_has_the_mixed_score(env):
    """본문이 같은 두 노드에서 대표는 섞은 순위의 앞이고, 접힌 노드의 점수도 섞은 점수다."""
    env.add_crowd()
    env.add("far", FAR[1], 0.32)
    env.add("twin", FAR[1], 0.32)
    env.embed.cosine["다른 색인 글"] = 0.45
    env.vec.upsert_texts(["다른 색인 글"], [{"pack_id": "a", "space": "evidence", "node_id": "twin"}], ["twin"])
    [found] = [r for r in env.ask(limit=8).results if r.node_id in ("far", "twin")]
    [member] = found.folded_members
    assert (found.node_id, member.node_id) == ("twin", "far") and 0 < member.score < found.score


# ───────────────────── 판본 ─────────────────────


@pytest.fixture(params=["sqlite", "pg"])
def versions(request, tmp_path, monkeypatch):
    if request.param == "pg":
        if not PG_URL:
            pytest.skip("OPENCRAB_PG_TEST_URL not set")
        from tests._version_search_pg_env import PgSearchEnv

        e = PgSearchEnv(tmp_path / "s", monkeypatch)
    else:
        e = SearchEnv(tmp_path / "s", monkeypatch)
    yield e
    e.close()


@pytest.mark.parametrize("spaces", [None, ["resource"]])
def test_a_revision_has_the_similarity_of_its_nearest_source(versions, monkeypatch, spaces):
    """개정본의 원문 행은 메타데이터에 공간이 없고, 조각 여럿이 한 개정본으로 합쳐진다."""
    item = law_item(body="zz-far 본문", chunks=["zz-mid alpha 조각"])
    revision = versions.record(batch(item))["items"][0]["content_id"]
    versions.seed_source("plain", "zz-close alpha", node_id="plain")
    search, mix, seen = versions.hybrid._vector_search, query_module.mix_similarity, []
    monkeypatch.setattr(versions.hybrid, "_vector_search",
                        lambda *a, **kw: [r for r in search(*a, **kw) if r.node_id != revision])
    monkeypatch.setattr(query_module, "mix_similarity", lambda items, found, cover: seen.append(found) or mix(items, found, cover))
    answer = versions.query("zz-near alpha", spaces=spaces)
    assert revision in [r["node_id"] for r in answer["results"]], answer
    assert seen[0][revision] == pytest.approx(0.8, abs=1e-5) and seen[0]["plain"] == pytest.approx(0.98, abs=1e-3)


def test_the_read_checks_the_record_line(versions):
    """읽는 스냅숏의 기록선이 해석한 값과 다르면 다른 레그처럼 질의를 끝낸다."""
    revision = versions.record(batch(law_item(body="zz-far 본문", chunks=["zz-mid 조각"])))["items"][0]["content_id"]
    store, scope = versions.vec, versions.scope()
    vector = store._ef(["zz-near"])[0]
    assert [row["id"] for row in store.distances_of(vector, [revision], [PACK], version=scope)] == [revision]
    with pytest.raises(VersionEpochMismatchError):
        store.distances_of(vector, [revision], [PACK], version=dataclasses.replace(scope, epoch="other"))
    assert not getattr(getattr(store, "_conn", None), "in_transaction", False), "스냅숏을 닫는다"


# ───────────────────── 저장소의 읽기 ─────────────────────


@pytest.fixture(params=["sqlite-vec", "pg"])
def store(request, tmp_path):
    s = build_vector_store(request.param, tmp_path, 8)
    yield s
    _drop_pg_table(s) if request.param == "pg" else s.close()


def _near(store: Any, ids: list[str], packs: list[str]) -> dict[str, float]:
    return {row["id"]: row["distance"] for row in store.distances_of(store._ef(["질문"])[0], ids, packs)}


def test_the_distances_are_those_of_a_search(store):
    rows = [(f"r{n}", f"글 {n}", "ab"[n % 2]) for n in range(12)]
    store.upsert_texts([t for _, t, _ in rows], [{"pack_id": p, "node_id": f"n-{i}"} for i, _, p in rows], [i for i, *_ in rows])
    found = {h["id"]: h["distance"] for h in store.query("질문", n_results=12, where={"pack_id": "a"})}
    got = _near(store, [i for i, *_ in rows] + ["r0", "none"], ["a"])
    assert got == pytest.approx(found, abs=1e-5) and set(got) == {i for i, _, p in rows if p == "a"}
    assert _near(store, ["r0", "r1"], ["a", "b", "it's"]).keys() == {"r0", "r1"}
    assert _near(store, [], ["a"]) == _near(store, ["r0"], []) == {}
    [row] = store.distances_of(store._ef(["질문"])[0], ["r1"], ["b"])
    assert row["metadata"] == {"pack_id": "b", "node_id": "n-r1"}


def test_a_zero_vector_has_no_distance(store):
    with patch("opencrab.stores._vector_base.validate_vector_values"):  # 옛 영벡터를 재현한다.
        store.import_vectors([{"id": "zero", "embedding": [0.0] * 8}], pack_id="a")
    store.upsert_texts(["글"], [{"pack_id": "a"}], ["text"])
    assert _near(store, ["zero", "text"], ["a"]).keys() == {"text"}


def test_a_row_is_read_by_its_key(tmp_path):
    """모든 벡터를 훑지 않는다. 범위 밖의 행은 거리를 셈하기 전에 걸러진다."""
    store = build_vector_store("sqlite-vec", tmp_path, 4)
    store.upsert_texts(["하나", "둘"], [{"pack_id": "a"}, {"pack_id": "b"}], ["r1", "r2"])
    statements: list[str] = []
    store._conn.set_trace_callback(statements.append)
    _near(store, ["r1", "r2"], ["a"])
    store._conn.set_trace_callback(None)
    [sql] = [s for s in statements if "AS wanted" in s]
    plan = " ".join(str(row[3]) for row in store._conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert plan.startswith("SCAN wanted") and "SEARCH r USING" in plan and "(id=?)" in plan, plan
    assert all(f"SEARCH {alias} USING INTEGER PRIMARY KEY" in plan for alias in ("c", "a")), plan
    assert "value00" not in sql  # 본문은 읽지 않는다.
    assert sum("vec_distance_cosine" in s for s in statements) == 1
    store._conn.create_function("vec_distance_cosine", 2, lambda *_: pytest.fail("the vector was read"))
    assert _near(store, ["r2"], ["a"]) == {}
    store.close()


# ───────────────────── 낱말 점수가 읽는 양 (#1257) ─────────────────────


def _leg(*texts: str) -> list[dict[str, Any]]:
    return [{"node_id": f"n{i}", "text": t, "metadata": {}, "source": "vector", "score": 1.0} for i, t in enumerate(texts)]


def test_the_cross_score_reads_only_the_start_of_a_text(monkeypatch):
    lengths: list[int] = []
    real = reranker.count_terms
    monkeypatch.setattr(reranker, "count_terms", lambda text, want: lengths.append(len(text)) or real(text, want))
    texts = ["짧은 글", "가 나 " * 50_000, "다" * _CROSS_CHARS]
    ranked = Reranker().rerank("짧은 글", [_leg(*texts)], top_k=None)
    assert lengths == [4, _CROSS_CHARS, _CROSS_CHARS] and _CROSS_CHARS == 4000
    assert {i["node_id"]: i["text"] for i in ranked} == {f"n{i}": t for i, t in enumerate(texts)}, "답의 글은 온전하다"


def test_words_after_the_start_do_not_change_the_score():
    head = ("이사 " * _CROSS_CHARS)[:_CROSS_CHARS]

    def score(first: str) -> float:
        return Reranker().rerank(QUESTION, [_leg(first, "전세금 절차")], top_k=None)[-1]["rerank_score"]

    assert score(head + " 전세금" * 9) == score(head) != score("전세금 " + head)
