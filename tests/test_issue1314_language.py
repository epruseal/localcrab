"""#1314: 한글이 없는 질문에서 한국어 글은 유사도로 자리를 받는다.

저장소는 실제이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest
from _vec_helpers import build_vector_store

from opencrab.ontology import query as query_module
from opencrab.ontology.query import HybridQuery
from opencrab.ontology.reranker import _is_korean, by_similarity
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

QUESTION = "Why does the lantern keeper hide the key before the harbor festival?"
KOREAN = "등대지기는 항구 축제 전날 밤에 열쇠를 모래 속에 묻는다. 바람의 신이 등불을 끄지 못하게 하려는 풍습이다."
COMMON = ["Why the river rises before the rain", "The key of the map is before the index", "Hide the ladder before the storm",
          "Does the bakery close before the holiday", "The festival of the lakes and the boats"]
ENGLISH = {f"en{i:02d}": (f"{COMMON[i % 5]} {i}", 0.45 - i / 200) for i in range(30)}


class _Env:
    def __init__(self, path: Any) -> None:
        self.cosine = {QUESTION: 1.0}
        self.vec = build_vector_store("sqlite-vec", path, 2, ef=lambda texts: [[c := self.cosine[t], math.sqrt(1 - c * c)] for t in texts])
        self.docs = LocalSQLDocStore(str(path / "doc.db"))
        self.hybrid = HybridQuery(self.vec, MagicMock(available=False), doc_store=self.docs)

    def add(self, texts: dict[str, tuple[str, float | None]]) -> None:
        for node, (text, cosine) in texts.items():
            meta = {"pack_id": "a", "space": "evidence", "node_id": node}
            self.docs.upsert_source(node, text, meta)
            self.docs.upsert_node_doc("evidence", "Evidence", node, {"pack_id": "a", "text": text})
            if cosine is not None:
                self.cosine[text] = cosine
                self.vec.upsert_texts([text], [meta], [node])
        assert self.docs.node_bm25_sync_pending() == 0

    def ask(self, question: str = QUESTION, **kw: Any) -> list[tuple[str | None, float]]:
        self.cosine.setdefault(question, 1.0)
        found = self.hybrid.query(question, pack_ids=["a"], **{"limit": 10, "prefer_pack": False, **kw}).results
        return [(r.node_id, r.score) for r in found]


@pytest.fixture
def env(tmp_path):
    e = _Env(tmp_path)
    yield e
    e.hybrid.stop_bm25_worker(timeout=10)
    e.docs.close()
    e.vec.close()


@pytest.fixture
def before(monkeypatch):
    """규칙이 없는 답."""
    def _ask(ask: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(query_module, "by_similarity", lambda items, *_: items)
            return ask()
    return _ask


def test_the_only_answer_is_a_korean_text(env, before):
    env.add({**ENGLISH, "ko": (KOREAN, 0.6)})
    assert "ko" not in dict(before(env.ask))
    got = env.ask()
    assert got[0][0] == "ko"
    assert [score for _, score in got] == sorted((score for _, score in got), reverse=True)
    others = [node for node, _ in got if node != "ko"]
    assert others == [node for node, _ in before(env.ask) if node in others], "나머지 글의 차례는 그대로다"


def test_a_question_with_hangul_and_a_store_without_korean_stay_the_same(env, before):
    env.add(ENGLISH)
    assert env.ask() == before(env.ask)
    env.add({"ko": (KOREAN, 0.6)})
    asked = lambda: env.ask(f"{QUESTION} 까닭")  # noqa: E731
    assert asked() == before(asked)


def test_an_english_text_with_the_identifier_stays_before_a_korean_text(env):
    """질문의 이름이 든 글은 낱말 검색이 찾는다. 그 몫은 한국어 글의 자리를 정한 뒤에 더한다."""
    env.add({**ENGLISH, "ko": (KOREAN, 0.6), "code": ("KT4417 is the spare lamp", 0.3)})
    question = f"{QUESTION[:-1]} with KT4417?"
    env.cosine[question] = 1.0
    assert [node for node, _ in env.ask(question)[:2]] == ["code", "ko"]


KO, EN = "한국어로 적은 글", "a text in English"


def _items(*rows: tuple[str, float, str]) -> list[dict[str, Any]]:
    return [{"node_id": node, "rerank_score": score, "text": text} for node, score, text in rows]


def _placed(items: list[dict[str, Any]], similarity: dict[str, float], question: str = "why") -> list[tuple[str, float]]:
    return [(item["node_id"], item["rerank_score"]) for item in by_similarity(items, question, similarity)]


def test_a_korean_text_goes_before_the_first_text_that_is_not_more_similar():
    items = _items(("e1", 0.9, EN), ("e2", 0.7, EN), ("e3", 0.5, EN), ("k1", 0.2, KO), ("k2", 0.1, KO))
    alike = {"e1": 0.8, "e2": 0.5, "e3": 0.3}
    # 유사도가 같은 글보다도 앞이고, 한 자리에 온 글끼리는 유사도의 차례다.
    assert _placed(items, {**alike, "k1": 0.5, "k2": 0.6}) == [("e1", 0.9), ("k2", 0.7), ("k1", 0.7), ("e2", 0.7), ("e3", 0.5)]
    # 모든 글보다 멀면 제자리다.
    assert _placed(items, {**alike, "k1": 0.2, "k2": 0.1}) == [(i["node_id"], i["rerank_score"]) for i in items]
    assert _placed(items, {**alike, "k1": 0.9, "k2": 0.9}, "까닭 why") == [(i["node_id"], i["rerank_score"]) for i in items]


def test_texts_with_one_score_keep_their_order():
    """점수가 같아도 유사도가 더 높거나 모르는 앞의 글을 넘지 않는다."""
    items = _items(("e1", 0.7, EN), ("e2", 0.7, EN), ("k1", 0.7, KO), ("k2", 0.4, KO))
    want = [("e1", 0.7), ("k2", 0.7), ("k1", 0.7), ("e2", 0.7)]
    assert _placed(items, {"e1": 0.8, "e2": 0.5, "k1": 0.55, "k2": 0.6}) == want
    assert _placed(items, {"e2": 0.5, "k1": 0.55, "k2": 0.6}) == want


def test_a_better_place_and_an_unknown_similarity_stay():
    items = _items(("k1", 0.9, KO), ("e1", 0.7, EN), ("e2", 0.5, EN), ("k2", 0.4, KO), ("k3", 0.3, KO))
    # k1은 e2의 앞이 제자리보다 낮다. e1과 k2는 유사도를 모른다.
    assert _placed(items, {"k1": 0.6, "e2": 0.5, "k3": 0.55}) == [("k1", 0.9), ("e1", 0.7), ("k3", 0.5), ("e2", 0.5), ("k2", 0.4)]


@pytest.mark.parametrize("text, korean", [
    (KO, True), (EN, False), ("", False), ("2024 / 11", False), ("가나 ab", False), ("가나다 ab", True), ("가" * 10 + "a" * 9, True),
    ("a" * 4000 + "가" * 5000, False),
])
def test_a_korean_text_has_more_hangul_than_latin_letters(text, korean):
    assert _is_korean(text) is korean
