from __future__ import annotations

from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.query import HybridQuery
from opencrab.ontology.reranker import Reranker


def test_bm25_handles_korean_relation_questions() -> None:
    nodes = [
        {
            "node_id": "fireproof-reason",
            "space": "claim",
            "node_type": "Claim",
            "properties": {
                "pack_id": "p1",
                "title": "가구표면 방염 변경 사유",
                "description": "방염공사 시 가구표면 방염으로 변경된 이유와 사내 기준 배경.",
            },
        },
        {
            "node_id": "balcony-waterproofing",
            "space": "resource",
            "node_type": "Document",
            "properties": {
                "pack_id": "p1",
                "title": "발코니 바닥 방수 시공 기준",
                "description": "난방 발코니의 방수 시공 기준과 체크사항.",
            },
        },
    ]

    hits = BM25Index.build(nodes).search(
        "방염공사 시 가구표면 방염으로 변경된 이유 알려줘",
        pack_ids=["p1"],
        limit=2,
    )

    assert hits
    assert hits[0]["node_id"] == "fireproof-reason"


def test_hybrid_query_expands_graph_from_bm25_anchor_for_relation_intent() -> None:
    class FakeVector:
        available = False

    class FakeDocStore:
        def list_nodes(self, limit: int = 100):
            assert limit >= 50000
            return [
                {
                    "node_id": "rock-panel",
                    "space": "claim",
                    "node_type": "Claim",
                    "properties": {
                        "pack_id": "p1",
                        "title": "Rock Panel 적용 불가 사유",
                        "description": "Rock Panel을 우리회사에서 적용 불가능한 이유와 관련 기준.",
                    },
                }
            ]

    class FakeGraph:
        available = True

        def __init__(self) -> None:
            self.calls: list[dict[str, int | str]] = []

        def find_neighbors(
            self, node_id: str, direction: str = "both", depth: int = 1, limit: int = 50,
            pack_ids=None, include_unpackaged: bool = False, spaces=None,
        ):
            self.calls.append({"node_id": node_id, "depth": depth, "limit": limit})
            return [
                {
                    "properties": {
                        "id": "rock-panel-standard",
                        "title": "Rock Panel 사내 적용 제한 기준",
                        "reason": "내화성능과 유지관리 리스크 때문에 적용 불가로 관리한다.",
                    },
                    "labels": ["Claim"],
                    "relation_type": "supports",
                    "relationship_types": ["supports"],
                    "depth": 1,
                }
            ]

    graph = FakeGraph()
    hybrid = HybridQuery(FakeVector(), graph)  # type: ignore[arg-type]
    hybrid._doc_store = FakeDocStore()

    results = hybrid.query(
        "Rock Panel을 우리회사에서 적용 불가능한 이유 알려줘", pack_ids=["p1"], limit=3,
    )

    assert graph.calls
    assert graph.calls[0]["node_id"] == "rock-panel"
    assert graph.calls[0]["depth"] >= 2
    assert any(result.node_id == "rock-panel-standard" for result in results)


def test_reranker_boosts_consensus_and_relation_evidence() -> None:
    reranked = Reranker().rerank(
        "호이스트 편성기준 개정 이유 알려줘",
        [
            [
                {
                    "source": "bm25",
                    "node_id": "revision-reason",
                    "score": 3.0,
                    "text": "호이스트 편성기준 개정 이유와 기준 변경 배경",
                    "metadata": {},
                }
            ],
            [
                {
                    "source": "graph",
                    "node_id": "revision-reason",
                    "score": 0.6,
                    "text": "개정 배경을 supports 관계로 설명",
                    "metadata": {},
                    "graph_context": {"relation_type": "supports"},
                },
                {
                    "source": "vector",
                    "node_id": "generic-hoist",
                    "score": 0.9,
                    "text": "호이스트 일반 설치 기준",
                    "metadata": {},
                },
            ],
        ],
        top_k=2,
    )

    assert reranked[0]["node_id"] == "revision-reason"
    assert set(reranked[0]["sources"]) == {"bm25", "graph"}


def test_decomposed_query_matches_node_and_source(tmp_path):
    """자모를 합친 질문과 나눈 질문은 같은 노드와 원문을 같은 점수로 찾는다."""
    from types import SimpleNamespace
    from unicodedata import normalize

    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    word = "구름다리"
    docs = LocalSQLDocStore(str(tmp_path / "docs.db"))
    off = SimpleNamespace(available=False)
    hybrid = HybridQuery(off, off, doc_store=docs)
    try:
        docs.upsert_node_doc("resource", "Document", "n", {"pack_id": "p", "title": word})
        docs.upsert_source("s", word, {"pack_id": "p", "node_id": "m"})
        expected = hybrid.query(word, pack_ids=["p"])
        assert {r.source for r in expected} == {"bm25", "keyword"}
        assert hybrid.query(normalize("NFD", word), pack_ids=["p"]).results == expected.results
    finally:
        docs.close()


def test_only_the_jamo_of_the_question_are_joined():
    """호환용 한자와 단위 기호는 NFC에서 다른 글자가 된다. 저장한 글과 같은 글자로 물은 질문을 바꾸지 않는다."""
    from unicodedata import normalize

    from opencrab.ontology.text_cues import join_jamo

    kept = "\uf967動産 \u212b 10\u2126 cafe\u0301 ㄱㄴ \u119e"
    assert normalize("NFC", kept) != kept and join_jamo(kept) == kept
    assert join_jamo(normalize("NFD", "값과 구름다리") + " \uf967") == "값과 구름다리 \uf967"
    assert join_jamo("가\u11a8") == "각"


def test_decomposed_keyword_fallback(tmp_path):
    """REST가 빈 결과 뒤에 찾는 그래프에도 질문을 합쳐서 보낸다."""
    from unicodedata import normalize

    from opencrab.stores.local_graph_store import LocalGraphStore

    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        graph.upsert_node("Document", "n", {"pack_id": "p", "title": "구름다리"}, space_id="resource")
        hybrid = HybridQuery(None, graph)
        assert hybrid.keyword_search(normalize("NFD", "구름다리"), pack_ids=["p"])
    finally:
        graph.close()


def test_decomposed_pack_title_query():
    """팩 제목을 자모로 나눠 물어도 점수와 맞은 낱말이 같다."""
    from unicodedata import normalize

    from opencrab.ontology.pack_registry import PackInfo, score_packs

    packs = [PackInfo("p", title="구름다리")]
    expected = score_packs("구름다리", packs)
    assert expected
    assert score_packs(normalize("NFD", "구름다리"), packs) == expected
