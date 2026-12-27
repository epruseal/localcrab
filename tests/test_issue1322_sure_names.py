"""#1322: 질문의 확실한 식별자가 두 낱말 검색 모두에서 드물면, 그것이 든 글을 찾아 앞에 둔다.

저장소는 실제이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest
from _vec_helpers import build_vector_store

from opencrab.common.pack_anchor import CREATOR, FORK_CREATOR, FORK_SOURCE
from opencrab.ontology import query as query_module
from opencrab.ontology.query import HybridQuery, _with_sure_names
from opencrab.ontology.reranker import raise_sure
from opencrab.ontology.text_cues import RARE_NAME, SURE_NAMES, WordHits, sure_names
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_env import batch, law_item
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

QUESTION = "창고 이송 벨트가 KT4417 때문에 멈추면 담당자는 점검표에 무엇을 기록하고 전원과 안전문을 순서대로 다시 켜기 전에 무엇을 보나?"
WORDS = ["창고", "이송", "벨트가", "때문에", "멈추면", "담당자는", "점검표에", "기록하고", "전원과", "안전문을", "순서대로", "다시"]
RIGHT = "KT4417 표시는 장력이 풀린 것이다. 나사를 두 바퀴 조인다."
OTHER = {f"other{i}": f"고양이 사료 {i}번 봉투를 햇볕에 말린다" for i in range(500)}
NEAR = {f"near{i:02d}": " ".join(WORDS[(i + 5 * k) % 12] for k in range(5)) + f" 안내 {i}" for i in range(80)}
BASE = {**OTHER, **NEAR}


def _cosine(text: str) -> float:
    """정답은 다른 안내보다 질문에 조금 가깝다. 의미 검색의 자리는 낱말이 하나도 맞지 않는 글이 채운다."""
    return 1.0 if text == QUESTION else 0.7 if "사료" in text else 0.5 if "장력" in text else 0.4


def _embed(texts: list[str]) -> list[list[float]]:
    return [[c := _cosine(text), math.sqrt(1 - c * c)] for text in texts]


@pytest.fixture
def make(tmp_path):
    made: list[Any] = []

    def _make(nodes: dict[str, str], sources: dict[str, str] | None = None, *, memory: bool = False) -> HybridQuery:
        path = tmp_path / str(len(made))
        path.mkdir()
        vec = build_vector_store("sqlite-vec", path, 2, ef=_embed)
        hq = HybridQuery(vec, MagicMock(available=False), doc_store=LocalSQLDocStore(str(path / "doc.db")))
        made.append((hq, vec))
        _add(hq, nodes, sources)
        if memory:
            hq._node_index_store = lambda: None  # type: ignore[method-assign]
        return hq

    yield _make
    for hq, vec in made:
        hq.stop_bm25_worker(timeout=10)
        hq._doc_store.close()
        vec.close()


def _add(hq: Any, nodes: dict[str, str], sources: dict[str, str] | None = None, *, pack: str = "a", space: str = "evidence") -> None:
    docs = hq._doc_store
    for key, text in nodes.items():
        docs.upsert_node_doc(space, "Evidence", key, {"text": text, "pack_id": pack})
    for key, text in (sources or {}).items():
        docs.upsert_source(key, text, {"pack_id": pack, "space": space, "node_id": key})
    texts = {**nodes, **(sources or {})}
    if texts:
        hq._vector.upsert_texts([*texts.values()], [{"pack_id": pack, "space": space, "node_id": key} for key in texts], [*texts])
    assert docs.node_bm25_sync_pending() == 0


def _ask(hq: HybridQuery, question: str = QUESTION, **kw: Any) -> Any:
    return hq.query(question, **{"pack_ids": ["a"], "limit": 10, "prefer_pack": False, **kw})


def _shape(outcome: Any) -> list[tuple[str | None, float]]:
    return [(r.node_id, r.score) for r in outcome.results]


def _without_the_rule(monkeypatch: Any, ask: Any) -> Any:
    with monkeypatch.context() as patch:
        patch.setattr(query_module, "_with_sure_names", lambda bm25, fts: (bm25, fts, []))
        return ask()


@pytest.mark.parametrize("text, names", [
    ("KT4417 때문에", {"kt4417"}), ("M8x40을 조인다", {"m8x40"}), ("lantern_sync가 멈춤", {"lantern_sync"}),
    ("lanternSync는", {"lanternsync"}), ("KT4417 or ZQ9", {"kt4417", "zq9"}),
    ("API query 2024 Lantern HTTP", set()), ("_private 1_000 _9", set()), ("벨트가 멈춤", set()),
    ("220V 10kg 24h 1080p 20mAh", set()), ("16GB 3.5kHz 60fps 300DPI 4K", set()),
    ("2SC1815와 10x20", {"2sc1815", "10x20"}), ("7Zip 2FA 3dPrinter", {"7zip", "2fa", "3dprinter"}), ("KT4417" + "_" * 8000, set()),
])
def test_only_a_name_that_no_common_word_looks_like_is_sure(text, names):
    assert sure_names(text) == names


@pytest.mark.parametrize("kind", ["node", "source", "memory"])
@pytest.mark.parametrize("packs", [["a"], ["a", "b"]])
def test_the_only_text_with_the_identifier_comes_first(make, monkeypatch, kind, packs):
    one = {"right": RIGHT}
    hq = make(BASE, {**BASE, **one}) if kind == "source" else make({**BASE, **one}, memory=kind == "memory")
    _add(hq, {"b0": "고양이"}, pack="b")
    ask = lambda: _ask(hq, pack_ids=packs, prefer_pack=len(packs) > 1)  # noqa: E731
    assert "right" not in dict(_shape(_without_the_rule(monkeypatch, ask))), "낱말 검색의 목록에 없던 글이다"
    outcome = ask()
    got = _shape(outcome)
    assert got[0][0] == "right" and len(got) == 10
    assert [score for _, score in got] == sorted((score for _, score in got), reverse=True)
    assert SURE_NAMES not in json.dumps([r.to_dict() for r in outcome.results])


@pytest.mark.parametrize("common", ["node", "source"])
def test_an_identifier_that_one_search_finds_often_changes_nothing(make, monkeypatch, common):
    few = {f"few{i}": f"{RIGHT} {i}" for i in range(3)}
    many = {f"many{i}": f"KT4417 점검 일지 {i}" for i in range(11)}
    hq = make({**BASE, **(many if common == "node" else few)}, {**NEAR, **(few if common == "node" else many)})
    assert _shape(_ask(hq)) == _shape(_without_the_rule(monkeypatch, lambda: _ask(hq)))


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("asked", ["KT4417인데", "KT4417이면", "KT4417고장", "KT4417이", "KT4417 인데"])
def test_the_source_search_counts_an_identifier_joined_to_any_hangul(make, monkeypatch, asked, memory):
    """조사가 아닌 말이 붙은 이름도 원문에서 흔하면 노드 쪽의 글을 올리지 않는다."""
    many = {f"many{i}": f"KT4417 점검 일지 {i}" for i in range(11)}
    hq = make({**NEAR, "few": RIGHT}, {**NEAR, **many}, memory=memory)
    ask = lambda: _ask(hq, f"{asked} {QUESTION.replace('KT4417', '')}")  # noqa: E731
    assert _shape(ask()) == _shape(_without_the_rule(monkeypatch, ask))
    beside = make({**NEAR, "few": RIGHT}, {**NEAR, "many": many["many0"]}, memory=memory)
    assert "few" in dict(_shape(_ask(beside, f"{asked} {QUESTION.replace('KT4417', '')}"))), "원문에서도 드물면 규칙이 듣는다"


@pytest.mark.parametrize("memory", [False, True])
def test_a_text_that_the_node_search_adds_is_one_of_its_hits(make, memory):
    """더 찾은 글도 본래의 결과와 같은 출처와 점수를 받는다. 관계를 묻는 질문은 노드 검색의 결과에 무게를 더 준다(#404)."""
    hq = make({**BASE, "right": RIGHT}, memory=memory)
    question = f"{QUESTION} 이유"
    hits, _ = hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=None, limit=10)
    every, _ = hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=None, limit=200)
    assert [*hits.more] == [hit for hit in every if hit["node_id"] == "right"] and hits.more[0]["source"] == "bm25"
    [right] = [r for r in _ask(hq, question).results if r.node_id == "right"]
    assert right.source == "bm25"


@pytest.mark.parametrize("memory", [False, True])
def test_an_old_fork_anchor_takes_no_place_of_an_identifier(make, memory):
    """원본 팩 id로만 표시가 붙은 옛 분기 닻은 결과에서 빠지거나 표시를 잃는다. 그 자리를 다음 글이 채운다(#1171)."""
    hq = make({**BASE, "right": RIGHT, "asked": QUESTION})
    hq._doc_store.upsert_node_doc("evidence", "Evidence", "anchor", {
        "text": QUESTION.replace("KT4417", ""), "pack_id": "a", FORK_SOURCE: "KT4417", CREATOR: FORK_CREATOR})
    assert hq._doc_store.node_bm25_sync_pending() == 0
    if memory:
        hq._node_index_store = lambda: None  # type: ignore[method-assign]
    assert "right" in dict(_shape(_ask(hq)))


@pytest.mark.parametrize("sources", [NEAR, {}])
def test_an_identifier_common_in_another_space_is_common(make, monkeypatch, sources):
    """흔한지는 찾는 팩 전체로 정한다. 찾는 공간에 맞는 원문이 하나도 없어도 같다."""
    hq = make({**BASE, "right": RIGHT}, sources)
    _add(hq, {}, {f"log{i}": f"KT4417 점검 일지 {i}" for i in range(11)}, space="resource")
    assert _shape(_ask(hq, spaces=["evidence"])) == _shape(_without_the_rule(monkeypatch, lambda: _ask(hq, spaces=["evidence"])))


@pytest.mark.parametrize("word", ["API", "query", "2024", "220V"])
def test_a_word_that_is_not_sure_changes_nothing(make, monkeypatch, word):
    nodes = {**BASE, "right": RIGHT.replace("KT4417", word)}
    hq = make(nodes, nodes)
    question = QUESTION.replace("KT4417", word)
    assert _shape(_ask(hq, question)) == _shape(_without_the_rule(monkeypatch, lambda: _ask(hq, question)))


def test_the_texts_with_the_identifier_do_not_take_every_place(make):
    same = {f"same{i}": RIGHT + " 참고" * i for i in range(10)}
    hq = make({**BASE, **same}, {**NEAR, **same})
    got = [node for node, _ in _shape(_ask(hq))]
    assert got[:2] == ["same0", "same1"] and len(got) == 10 and not any(node.startswith("same") for node in got[2:])


@pytest.mark.parametrize("memory", [False, True])
def test_a_pack_outside_the_scope_does_not_change_the_answer(make, memory):
    one = {"right": RIGHT}
    hq = make({**BASE, **one}, {**NEAR, **one}, memory=memory)
    before = _shape(_ask(hq))
    beside = make({**BASE, **one}, {**NEAR, **one}, memory=memory)
    secret = {f"secret{i}": f"KT4417 비밀 {i}" for i in range(30)}
    _add(beside, secret, secret, pack="secret")
    assert before[0][0] == "right" and _shape(_ask(beside)) == before


def test_a_search_in_a_space_finds_no_text_of_another_space(make):
    hq = make({**NEAR, "right": RIGHT}, NEAR)
    _add(hq, {"away": f"{RIGHT} 공간"}, {"away": f"{RIGHT} 공간"}, space="resource")
    got = [node for node, _ in _shape(_ask(hq, spaces=["evidence"]))]
    assert got[0] == "right" and "away" not in got


def test_every_way_to_search_finds_and_marks_the_same_texts(make, monkeypatch, caplog):
    """질문의 낱말이 다 든 글 하나가 두 이름 가운데 하나를 이미 담았다. 다른 하나는 뒤에 있다."""
    both = f"{QUESTION} ZX90R을 함께 본다"
    hq = make({**BASE, "top": QUESTION, "k1": RIGHT, "k2": f"{RIGHT} 둘째", "z": "ZX90R 표시는 다르다", "zjoin": "ZX90R과 KT4417", **{f"m{i}": f"QW77E {i}" for i in range(11)}})
    _add(hq, {"away": "ZX90R 다른 공간"}, space="resource")
    _add(hq, {"secret": "ZX90R 다른 팩"}, pack="secret")
    question = f"{both} QW77E"
    pruned: list[int] = []
    select = prune.select
    monkeypatch.setattr(prune, "select", lambda *a, **kw: pruned.append(1) or select(*a, **kw))

    def shape(limit: int) -> Any:
        hits, _ = hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=["evidence"], limit=limit)
        return [[(h["node_id"], h.get(SURE_NAMES), h.get(RARE_NAME)) for h in part] for part in (hits, hits.more)], hits.common_names

    with monkeypatch.context() as patch:
        patch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
        cut = shape(3)
    assert pruned and "fell back" not in caplog.text, "찾는 범위 밖의 노드는 처음부터 읽지 않는다"
    with monkeypatch.context() as patch:
        patch.setenv("OPENCRAB_BM25_PRUNE", "0")
        whole, everything = shape(3), shape(200)
    monkeypatch.setattr(hq, "_node_index_store", lambda: None)
    assert cut == whole == shape(3)
    (first, more), common = cut
    assert common == {"qw77e"} and [mark for mark in more if mark[1] is None] == []
    held = {node: names for node, names, _ in first + more if names}
    assert held["zjoin"] == ("kt4417", "zx90r") and held.keys() == {"top", "k1", "k2", "z", "zjoin"}
    (all_hits, nothing), _ = everything
    assert nothing == [] and {node: names for node, names, _ in all_hits if names} == held


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_the_source_search_gives_the_other_texts_behind_the_limit(make, limit):
    hq = make({}, {"k1": RIGHT, "k2": f"{RIGHT} 둘째", "k3": f"{RIGHT} 셋째 글", "z": "나사 하나"})
    hits = hq._fts_search("KT4417 나사", None, limit, pack_ids=["a"])
    assert [h["node_id"] for h in hits] == ["k1", "k2", "k3"][:limit]
    assert [h["node_id"] for h in hits.more] == ["k1", "k2", "k3"][limit:]


def test_a_node_that_waits_for_the_index_is_not_added(make, monkeypatch):
    """색인이 밀린 노드의 글은 지금 저장된 것과 다를 수 있다. 본래의 검색처럼 그 노드를 뺀다."""
    hq = make({**BASE, "right": RIGHT, "second": f"{RIGHT} 둘째"})
    docs = hq._doc_store
    monkeypatch.setattr(docs, "_node_bm25_try_drain", lambda *_, **__: None)
    with contextlib.closing(sqlite3.connect(docs._db_path)) as outside, outside:
        outside.execute("UPDATE doc_nodes SET properties=? WHERE node_id='right'", (json.dumps({"text": "새 글", "pack_id": "a"}),))
    assert docs.node_bm25_status()["pending"] == 1
    hits, _ = docs.node_bm25_search(QUESTION, pack_ids=["a"], limit=10)
    assert [h["node_id"] for h in hits.more] == ["second"]


def test_a_cut_memory_index_marks_nothing(make, monkeypatch):
    """상한에 걸린 메모리 색인에 어느 노드가 남는지는 다른 팩의 행이 바꾼다."""
    monkeypatch.setattr(query_module, "_BM25_NODE_LIMIT", 4)
    hq = make({**{f"n{i}": f"벨트가 멈춤 {i}" for i in range(5)}, "right": RIGHT}, memory=True)
    hits, warnings = hq._bm25_search_with_warnings(QUESTION, pack_ids=["a"], spaces=None, limit=1)
    assert any("partial rows" in line for line in warnings)
    assert hits and not isinstance(hits, WordHits) and all(SURE_NAMES not in h for h in hits)


def test_the_source_id_of_an_old_fork_anchor_is_no_identifier():
    """색인에는 옛 분기 닻의 원본 팩 id가 남아 있다. 결과에서 그 글을 빼면 표시도 뺀다(#1171)."""
    def hit(node: str, **props: str) -> dict[str, Any]:
        return {"node_id": node, "node_type": "T", "space": "s", "text": "", "properties": props, RARE_NAME: True, SURE_NAMES: ("kt4417",)}

    old = {FORK_SOURCE: "KT4417", CREATOR: FORK_CREATOR}
    hits = WordHits([hit("kept", name="벨트", **old), hit("plain", name="KT4417")], (3, {}), frozenset({"qx1"}),
                    [hit("gone", name="등대", **old), hit("behind", name="KT4417")], frozenset({"zx90r"}))
    got = query_module._without_fork_sources("KT4417 벨트", hits)
    assert [(h["node_id"], SURE_NAMES in h) for h in got] == [("kept", False), ("plain", True)]
    assert [h["node_id"] for h in got.more] == ["behind"] and (got.counts, got.absent_names, got.common_names) == ((3, {}), {"qx1"}, {"zx90r"})


def test_a_query_without_reranking_stays_the_same(make, monkeypatch):
    hq = make({**BASE, "right": RIGHT}, {**NEAR, "right": RIGHT})
    ask = lambda: _ask(hq, use_rerank=False)  # noqa: E731
    assert _shape(ask()) == _shape(_without_the_rule(monkeypatch, ask))


@pytest.mark.parametrize("off", ["use_bm25", "use_fts"])
def test_one_search_alone_decides_when_the_other_is_off(make, off):
    hq = make({**BASE, "right": RIGHT}, {**NEAR, "right": RIGHT})
    if off == "use_fts":
        hq._fts_search = lambda *_, **__: []  # type: ignore[method-assign]
        assert _shape(_ask(hq))[0][0] == "right"
    else:
        assert _shape(_ask(hq, use_bm25=False))[0][0] == "right"


def _hit(node: str, *names: str) -> dict[str, Any]:
    return {"node_id": node, **({SURE_NAMES: names} if names else {})}


def test_each_search_gives_two_texts_and_the_common_name_of_either_does_not_count():
    bm25 = WordHits([_hit("a", "x1"), _hit("b"), _hit("c", "y2")], more=[_hit("d", "y2"), _hit("e", "x1"), _hit("f", "x1", "y2")])
    fts = WordHits([_hit("g", "x1"), _hit("a", "x1"), _hit("h", "x1")], more=[_hit("i", "x1")], common_names=frozenset({"y2"}))
    wider, same, named = _with_sure_names(bm25, fts)
    assert [h["node_id"] for h in wider] == ["a", "b", "c", "e"] and same == list(fts)
    assert [hit["node_id"] for hit in named] == ["a", "g", "e", "a"]
    assert _with_sure_names([_hit("a")], []) == ([_hit("a")], [], [])


def test_a_raised_text_gets_its_share_once_and_equal_scores_keep_their_order():
    items = [{"node_id": n, "rerank_score": s} for n, s in (("a", 0.8), ("b", 0.5), ("c", 0.4))]
    assert raise_sure(items, ["b", "b"]) == [items[0], {"node_id": "b", "rerank_score": 0.8}, items[2]]
    assert raise_sure(items, []) is items


def test_the_named_texts_get_the_kept_places_first(make, monkeypatch):
    """지킬 자리가 하나뿐이면 1위 낱말 결과가 아니라 식별자가 든 글이 받는다."""
    monkeypatch.setattr(query_module, "raise_sure", lambda items, _named: items)
    hq = make({**BASE, "right": RIGHT})
    assert "right" in dict(_shape(_ask(hq, limit=2)))


def test_a_version_store_finds_only_the_revision_that_is_valid(tmp_path, monkeypatch):
    """목록 밖에서 더 찾은 개정본의 원문도 그 개정본의 자리로 온다. 효력이 끝난 개정본은 나오지 않는다."""
    env = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        now, old = (env.record(batch(law_item(key, body=f"본문 {key}", chunks=[f"{RIGHT} {key}"], **times)))["items"][0]["content_id"]
                    for key, times in (("law:L:art3", {}), ("law:L:art4", {"valid_from": "2020-01-01", "valid_to": "2021-01-01"})))
        monkeypatch.setattr(env.hybrid, "_vector_search", lambda *_, **__: [])
        for key, text in BASE.items():
            env.seed_source(key, text, node_id=key)
        ask = lambda: [r["node_id"] for r in env.query(QUESTION, limit=10)["results"]]  # noqa: E731
        assert now not in _without_the_rule(monkeypatch, ask)
        got = ask()
        assert now in got and old not in got and sum(node in NEAR for node in got) == 9
    finally:
        env.close()
