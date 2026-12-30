"""#1458: 질문에 적은 조문이 저장되어 있는데 답의 창에 없으면, 그 조문만 낱말 검색으로 찾아 낮은 자리에 넣는다.

저장소와 낱말 검색은 실제이고 임베딩은 가짜다. 법과 조문은 모두 지어낸 것이다.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
import zlib
from contextlib import contextmanager
from itertools import product
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _vec_helpers import build_vector_store

from opencrab.ontology import article_refs
from opencrab.ontology import query as query_module
from opencrab.ontology.leg_failure import BM25_FAILED, FTS_FAILED, LegFailedError
from opencrab.ontology.query import HybridQuery
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_env import PACK, batch, law_item
from tests.test_issue664_article_refs import _line, _lines
from tests.test_issue1258_similarity import versions as versions  # noqa: F401
from tests.test_issue1301_same_text import SECOND, _node
from tests.test_issue1301_same_text import dep as dep  # noqa: F401
from tests.test_issue1343_source_pack import _chunk, _load

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

# ───────────────────── 이슈의 표 ─────────────────────

TOPICS = "보온 급수 환기 난방 토양 비료 병해충 기록 출입 교육 비용 신고 표시 보관".split()
NAMED = {
    71: ("안전점검의 대상", "온실의 안전점검 대상은 면적의 기준을 넘는 시설로 한다. 다만 점검의 예외 시설은 제외한다."),
    72: ("점검기관의 업무범위", "점검기관은 위탁받은 업무를 스스로 수행하고 결과를 알린다."),
    73: ("점검기관의 등록", "점검기관으로 등록하려는 자는 인력과 장비를 갖추어 신청한다."),
    74: ("점검원의 자격", "점검원은 등급별로 정한 자격과 교육을 갖춘다."),
    75: ("점검원증의 발급", "점검원증을 받으려는 사람은 실적을 낸다."),
}
ASKED = [
    "온실관리법 시행령 제71조 안전점검 대상 시설",
    "온실관리법 시행령 제71조 안전점검 대상 시설 기준 면적 예외 제72조 제73조 온실 안전점검",
    "온실관리법 시행령 제71조 안전점검 대상 시설 기준 제72조 점검 예외 제73조 점검기관 등록 제74조 점검원 자격 제75조 점검원증 조문",
    "온실관리법 시행령 제71조 온실 안전점검 대상 시설 기준 면적 예외 시설 제72조",
    "온실 안전점검 기준 실시 시기 절차 계획서 보고서 시정조치 제13조 제14조 제16조 제17조 제18조",
    "제12조와 제105조를 비교해 줘",
    "제12조, 제31조, 제58조, 제90조, 제105조는 각각 무엇을 정하나",
    "온실 안전점검 대상 시설의 기준과 면적",
]


def _pairs(texts: list[str]) -> list[list[float]]:
    """두 글자 조각이 겹칠수록 가깝다."""
    out = []
    for text in texts:
        text, vector = re.sub(r"\s", "", text), [0.0] * 512
        for pair in zip(text, text[1:]):
            vector[zlib.crc32("".join(pair).encode()) % 512] += 1
        size = math.sqrt(sum(x * x for x in vector))
        out.append([x / size for x in vector] if size else [1.0, *vector[1:]])
    return out


def _article(n: int) -> str:
    title, body = NAMED.get(n) or (
        f"{TOPICS[n % 14]}의 {TOPICS[n * 5 % 14]}", f"온실의 관리자는 {TOPICS[n * 3 % 14]} 계획을 세우고 {TOPICS[n * 11 % 14]} 결과를 적는다.")
    return f"제{n}조({title})\n① 법 제{n % 60 + 1}조제1항에 따른 {body}\n② 그 밖에 필요한 사항은 부령으로 정한다."


def _guide(k: int) -> str:
    return (f"온실 안전점검 안내서 > {k // 6 + 1}장 {TOPICS[k % 14]} > {k % 6 + 1}절\n안전점검 대상 시설의 기준과 면적, 점검 예외 시설, "
            f"점검기관 등록 요건, 점검원 자격을 {TOPICS[k * 5 % 14]} 관점에서 설명한다. 온실 안전점검은 {TOPICS[k * 3 % 14]} 시기에 실시하고 "
            f"계획서와 보고서를 낸다. 시정조치 절차는 {k + 1}단계다.")


@pytest.fixture(params=["sources", "both"])
def law_pack(request, tmp_path):
    """제목은 노드에 있고, 글은 원문에만 있거나 둘 다에 있다."""
    vec = build_vector_store("sqlite-vec", tmp_path, 512, ef=_pairs)
    docs = LocalSQLDocStore(str(tmp_path / "doc.db"))
    texts = {f"a{n}": _article(n) for n in range(1, 121)} | {f"g{k}": _guide(k) for k in range(60)}
    for key, text in texts.items():
        label = ("온실관리법 시행령 " if key[0] == "a" else "") + text.split("\n")[0]
        docs.upsert_node_doc("evidence", "Evidence", key, {"label": label, "pack_id": "a", **({"text": text} if request.param == "both" else {})})
        docs.upsert_source(key, text, {"pack_id": "a", "space": "evidence", "node_id": key})
    vec.upsert_texts([*texts.values()], [{"pack_id": "a", "space": "evidence", "node_id": key} for key in texts], [*texts])
    docs.node_bm25_sync_pending()
    hq = HybridQuery(vec, MagicMock(available=False), doc_store=docs)
    yield hq
    hq.stop_bm25_worker(timeout=10)
    docs.close()
    vec.close()


def _nothing(_question: str, items: list[Any], *_rest: Any) -> tuple[list[Any], list[str]]:
    """고치기 전처럼 순위에서 자른 창을 그대로 준다."""
    return items, []


def _whole(outcome: Any) -> tuple[Any, ...]:
    return [(r.node_id, r.score, r.text) for r in outcome.results], outcome.warnings


def _ids(outcome: Any) -> list[str]:
    return [r.node_id for r in outcome.results]


def test_the_table_of_the_issue(law_pack, monkeypatch):
    lost = 0
    for question in ASKED:
        def ask(question: str = question) -> Any:
            return law_pack.query(question, pack_ids=["a"], limit=10)

        got = ask()
        with monkeypatch.context() as change:
            change.setattr(query_module, "_with_asked_articles", _nothing)
            before = ask()
        wanted = {f"a{n}" for n in re.findall(r"제(\d+)조", question)}
        assert wanted <= set(_ids(got)) and _lines(got) == [], question
        assert _ids(got)[0] == _ids(before)[0] and len(got.results) == 10
        scores = [r.score for r in got.results]
        assert scores == sorted(scores, reverse=True)
        missing = wanted - set(_ids(before))
        lost += len(missing)
        if not wanted:
            assert _whole(got) == _whole(before), question
    assert lost, "고치기 전에는 빠지는 조문이 있다"


def test_only_a_missing_article_costs_a_search(law_pack, monkeypatch):
    legs = [patch.object(law_pack, name, wraps=getattr(law_pack, name))
            for name in ("_vector_search", "_fts_search", "_bm25_search_with_warnings", "_read_node")]
    with legs[0] as vector, legs[1] as sources, legs[2] as nodes, legs[3] as reads:
        for question in (ASKED[0], ASKED[5], ASKED[7]):
            law_pack.query(question, pack_ids=["a"], limit=10)
            assert [vector.call_count, sources.call_count, nodes.call_count] == [1, 1, 1], question
            read = sorted(call.args[0] for call in reads.call_args_list)
            with monkeypatch.context() as change:
                change.setattr(query_module, "_with_asked_articles", _nothing)
                reads.reset_mock()
                law_pack.query(question, pack_ids=["a"], limit=10)
            assert read == sorted(call.args[0] for call in reads.call_args_list)
            for leg in (vector, sources, nodes, reads):
                leg.reset_mock()
        law_pack.query(ASKED[1], pack_ids=["a"], limit=10)
    assert vector.call_count == 1 and sources.call_count == nodes.call_count
    looked = [call.args[0] for call in sources.call_args_list[1:]]
    assert looked and looked in (["온실관리법 시행령 제72조"], ["온실관리법 시행령 제72조", "온실관리법 시행령 제73조"])


# ───────────────────── 저장소 셋 ─────────────────────

TOPIC = "온실 안전점검 대상 시설 면적 기준 검사 시기 절차 계획서 보고서"
GUIDES = {f"guide{i}": f"{TOPIC} 안내 {i}" for i in range(6)}


@contextmanager
def _first(hq: Any, *shown: str):
    """주제가 든 긴 질문의 순위를 ``shown``으로 정한다. 조문을 찾는 짧은 질문은 실제 순위 그대로다."""
    search = hq._search

    def ranked(question: str, *args: Any, **kw: Any) -> Any:
        found = search(question, *args, **kw)
        if question.startswith(TOPIC):
            by_id = {item["node_id"]: item for item in found.items}
            items = [by_id[key] for key in (shown or GUIDES) if key in by_id]
            # 실제 순위처럼 점수는 앞자리가 높다.
            scores = sorted((item.get("rerank_score") or item["score"] for item in items), reverse=True)
            found.items = [{**item, "score": score, "rerank_score": score} for item, score in zip(items, scores)]
        return found

    with patch.object(hq, "_search", ranked):
        yield


GUIDE_TITLES = {key: f"{TOPIC} {key}" for key in GUIDES}


@contextmanager
def _titles_only(hq: Any):
    """주제가 든 긴 질문에서는 노드 색인만 찾는다."""
    fts = hq._fts_search
    with patch.object(hq, "_vector_search", return_value=[]), patch.object(
            hq, "_fts_search", lambda question, *args, **kw: [] if question.startswith(TOPIC) else fts(question, *args, **kw)):
        yield


def _fill(dep: Any, tmp_path: Any, rows: dict[str, str], titles: dict[str, str] | None = None, pack: str = PACK) -> None:
    """원문 행과 그 노드. ``titles``가 있으면 그 노드에 제목만 둔다."""
    for key, title in (titles or {}).items():
        _node(dep, key, {"title": title}, pack)
    _load(dep, tmp_path, pack, [_chunk(key, text, key) for key, text in rows.items()])


def _query(dep: Any, question: str, **args: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    got = dep.mcp("ontology_query", question=f"{TOPIC} {question}", **{"pack_ids": [PACK], "limit": 4, **args})
    assert "error" not in got, got
    return {r["node_id"]: r for r in got["results"]}, [w for w in got.get("warnings", []) if w.startswith("question: ")]


LAWS = {"farm": "농장관리법", "green": "온실관리법", "plant": "재배관리법"}


@pytest.fixture
def laws(dep, tmp_path):  # noqa: F811
    """법 셋의 시행령에 같은 번호가 있다. 법의 이름은 노드의 제목에만 있고, 글은 원문에만 있다."""
    rows = {f"{key}{n}": f"제{n}조(위탁)\n신고일은 {len(law) * n + at}일이다." for at, (key, law) in enumerate(LAWS.items()) for n in (71, 72)} | {"farm73": "제73조(위탁)\n신고"}
    titles = {key: f"{LAWS[key[:-2]]} 시행령 제{key[-2:]}조(위탁)" for key in rows}
    _fill(dep, tmp_path, {**GUIDES, **rows}, titles)
    return dep


def test_the_article_of_the_asked_law_comes_in(laws):
    # 노드의 낱말 검색을 끄면 원문만 찾으므로, 법의 이름은 그 노드를 읽어야 안다.
    for (at, (key, law)), args in product(enumerate(LAWS.items()), ({}, {"use_bm25": False})):
        with _first(laws.hybrid):
            got, warnings = _query(laws, f"{law} 시행령 제71조와 제72조", **args)
        assert set(got) == {"guide0", "guide1", f"{key}71", f"{key}72"} and not warnings
        assert f"신고일은 {len(law) * 72 + at}일이다." in got[f"{key}72"]["text"]
    # 다른 법에만 있는 번호는 넣지 않는다.
    with _first(laws.hybrid):
        got, warnings = _query(laws, "온실관리법 시행령 제71조와 제73조")
    assert set(got) == {"guide0", "guide1", "guide2", "green71"} and warnings == [_line("제73조")]


def test_the_article_of_another_law_in_the_window_does_not_stand_for_it(laws):
    with _first(laws.hybrid, "guide0", "farm72", "guide1", "guide2"):
        got, warnings = _query(laws, "온실관리법 시행령 제71조와 제72조", limit=3)
    assert [*got][0] == "guide0" and {"green71", "green72"} <= set(got) and not warnings


def test_a_text_that_cites_the_number_does_not_stand_for_the_article(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "cites": "제80조(벌칙)\n제72조에 따른 점검을 하지 않은 자", "own": "제72조(점검)\n점검한다."})
    with _first(dep.hybrid, "cites", *GUIDES):
        got, _warnings = _query(dep, "제72조")
    assert [*got][0] == "cites" and "own" in got
    # 조문 자신이 없으면 답도 경고도 전과 같다.
    with _first(dep.hybrid, "cites", *GUIDES):
        got, warnings = _query(dep, "제80조", limit=3)
    assert [*got] == ["cites", "guide0", "guide1"] and not warnings


def test_the_search_keeps_the_packs_and_the_spaces(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, GUIDES)
    _fill(dep, tmp_path, {"outside": "제72조(신고)\n다른 팩"}, pack=SECOND)
    _load(dep, tmp_path, PACK, [{"id": "claim", "text": "제72조(신고)\n다른 공간", "metadata": {"space": "claim", "node_id": "claim"}}])
    for args in ({}, {"use_rerank": False}):
        with _first(dep.hybrid):
            got, warnings = _query(dep, "제72조", spaces=["evidence"], **args)
        assert set(got) <= GUIDES.keys() and warnings == [_line("제72조")]
        with _first(dep.hybrid):
            got, warnings = _query(dep, "제72조", **args)
        assert "claim" in got and "outside" not in got and not warnings


def test_a_source_of_another_packs_node_keeps_its_own_id(dep, tmp_path):  # noqa: F811
    _node(dep, "outside", {"text": "제72조(다른 팩)"}, SECOND)
    _fill(dep, tmp_path, GUIDES)
    _load(dep, tmp_path, PACK, [_chunk("inside", "제72조(신고)", "outside")])
    with _first(dep.hybrid):
        got, _warnings = _query(dep, "제72조")
    assert got["inside"]["text"] == "제72조(신고)" and "outside" not in got and "다른 팩" not in str(got)


def test_the_preferred_pack_comes_first_and_then_all_packs(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "own": "제72조(업무)\n업무"})
    _fill(dep, tmp_path, {"other": "제72조(신고)\n신고", "only": "제73조(신고)\n신고"}, pack=SECOND)
    dep.embedder.calls.clear()
    with patch.object(dep.hybrid, "_fts_search", wraps=dep.hybrid._fts_search) as search, _first(dep.hybrid):
        got = dep.hybrid.query(f"{TOPIC} 제72조 제73조", pack_ids=[PACK, SECOND], limit=4, prefer_pack=True)
    assert got.selected_packs[0]["pack_id"] == PACK and _ids(got)[2:] == ["own", "only"]  # 이름이 없으면 앞에 두지 않는다.
    assert [(call.args[0], call.kwargs["pack_ids"]) for call in search.call_args_list[2:]] == [
        ("시기 절차 계획서 보고서 제72조", [PACK]), ("시기 절차 계획서 보고서 제73조", [PACK]),
        ("제73조", [PACK]), ("시기 절차 계획서 보고서 제73조", [PACK, SECOND])]
    assert len(dep.embedder.calls) == 1
    # 어느 법인지 적히지 않은 조문은 팩 여럿을 함께 찾을 때 넣지 않는다.
    with _first(dep.hybrid):
        got = dep.hybrid.query(f"{TOPIC} 온실관리법 제72조 제73조", pack_ids=[PACK, SECOND], limit=4, prefer_pack=True)
    assert "own" in _ids(got) and "only" not in _ids(got) and _lines(got) == [_line("제73조")]


def test_a_named_article_of_another_pack_is_better_than_one_of_an_unknown_law(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "bare": "제72조(점검)\n점검한다."})
    _fill(dep, tmp_path, {"named": "온실관리법 제72조(등록)\n등록한다."}, pack=SECOND)
    with _first(dep.hybrid):
        got = dep.hybrid.query(f"{TOPIC} 온실관리법 제72조", pack_ids=[PACK, SECOND], limit=4, prefer_pack=True)
    assert got.selected_packs[0]["pack_id"] == PACK and _ids(got)[1] == "named" and "bare" not in _ids(got)


def test_an_unnamed_article_in_the_window_does_not_hide_the_named_one(dep, tmp_path):  # noqa: F811
    """팩이 여럿이면 창에 있는 이름 없는 조문이 어느 법의 것인지 모른다. 팩이 하나면 더 찾지 않는다."""
    _fill(dep, tmp_path, {**GUIDES, "bare": "제72조(점검)\n점검한다."})
    _fill(dep, tmp_path, {"named": "온실관리법 제72조(등록)\n등록한다."}, pack=SECOND)
    for prefer in (True, False):
        with _first(dep.hybrid, "bare", *GUIDES):
            got = dep.hybrid.query(f"{TOPIC} 온실관리법 제72조", pack_ids=[PACK, SECOND], limit=4, prefer_pack=prefer)
        assert _ids(got) == ["bare", "named", "guide0", "guide1"]
    with patch.object(dep.hybrid, "_fts_search", wraps=dep.hybrid._fts_search) as search, _first(dep.hybrid, "bare", *GUIDES):
        got = dep.hybrid.query(f"{TOPIC} 온실관리법 제72조", pack_ids=[PACK], limit=4)
    assert _ids(got) == ["bare", "guide0", "guide1", "guide2"] and search.call_count == 1


def test_the_pack_of_the_first_result_decides_between_equal_articles(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "near": "제72조(신고)\n" + "온실의 신고는 해마다 한다. " * 9})
    _fill(dep, tmp_path, {"far": "제72조(신고)\n신고"}, pack=SECOND)
    with _first(dep.hybrid):
        got, _warnings = _query(dep, "제72조", pack_ids=[PACK, SECOND], auto_pack=False)
    assert [*got][-1] == "near"


def test_a_source_that_only_the_answer_reads_counts(dep, tmp_path):  # noqa: F811
    """어느 검색도 원문을 찾지 않았어도, 답이 그 원문을 보이면 조문이 답에 있다."""
    _fill(dep, tmp_path, {**GUIDES, "own": "제72조(업무)\n업무"}, {**GUIDE_TITLES, "own": f"{TOPIC} 온실관리법"})
    _fill(dep, tmp_path, {"b73": "제73조(신고)\n신고"}, {"b73": "온실관리법 제73조(신고)"})
    with _first(dep.hybrid, "guide0", "guide1", "own"), _titles_only(dep.hybrid):
        got, _warnings = _query(dep, "제72조", limit=3)
        assert [*got] == ["guide0", "own", "guide1"] and "제72조(업무)" in got["own"]["text"]
        got, _warnings = _query(dep, "제72조 제73조", limit=3)
        assert [*got] == ["guide0", "own", "b73"]
        with patch.object(dep.hybrid, "_search", wraps=dep.hybrid._search) as search:
            _query(dep, "제72조", limit=3)
        assert search.call_count == 1


def test_a_node_of_another_space_does_not_tell_the_law(dep, tmp_path):  # noqa: F811
    """같은 id의 노드가 묻지 않은 공간에 있으면 그 제목으로 고르지 않는다."""
    from opencrab.auth import principal_scope

    _fill(dep, tmp_path, GUIDES)
    _fill(dep, tmp_path, {"x": "신고 안내"}, pack=SECOND)
    with principal_scope(dep.principal):
        dep.builder.add_node("claim", "Claim", "own", {"title": "온실관리법 제72조(관리)", "statement": "관리한다"}, pack_id=PACK)
    _load(dep, tmp_path, PACK, [_chunk("own", "제72조(관리)\n관리한다.", "own")])
    for spaces, wanted in ((None, True), (["evidence"], False)):
        with _first(dep.hybrid):
            got, _warnings = _query(dep, "온실관리법 제72조", pack_ids=[PACK, SECOND], **({"spaces": spaces} if spaces else {}))
        assert ("own" in got) == wanted


def test_many_citations_do_not_hide_the_article(dep, tmp_path):  # noqa: F811
    own = "온실관리법 제72조(점검)\n" + "온실의 관리자는 해마다 설비를 살피고 그 결과를 적어 보관한다. " * 12
    cites = {f"cite{n}": f"온실관리법 제72조 에 따라 {n}일에 신청한다" for n in range(70)}
    _fill(dep, tmp_path, {**GUIDES, **cites, "own": own})
    with _first(dep.hybrid):
        got, _warnings = _query(dep, "온실관리법 제72조")
    assert [*got][1] == "own"


def test_two_chunks_of_one_node_share_its_place(dep, tmp_path):  # noqa: F811
    chunks = [_chunk(f"book{n}", f"제{n}조(신고)\n{n}일", "book") for n in (71, 72, 73)]
    _node(dep, "book", {"title": "온실관리법"})
    _load(dep, tmp_path, PACK, [*(_chunk(key, text, key) for key, text in GUIDES.items()), *chunks])
    with _first(dep.hybrid):
        got, warnings = _query(dep, "온실관리법 제71조 제72조 제73조")
    assert [*got] == ["guide0", "book", "guide1", "guide2"] and not warnings
    assert all(f"제{n}조(신고)\n{n}일" in got["book"]["text"] for n in (71, 72, 73))


def test_an_article_already_here_keeps_its_place(dep, tmp_path):  # noqa: F811
    """창에 있는 노드에 조각을 더한 자리와, 이름을 못 맞춘 같은 번호의 자리는 다른 조문에 내주지 않는다."""
    long = "국토의 계획 및 이용에 관한 법률"
    _fill(dep, tmp_path, {**GUIDES, "q71": f"{long} 제71조(신고)\n신고", "a72": "온실관리법 제72조(점검)\n점검"}, GUIDE_TITLES)
    _node(dep, "book", {"title": "온실관리법"})
    _load(dep, tmp_path, PACK, [_chunk("book1", f"{TOPIC} 머리말", "book"), _chunk("book73", "제73조(등록)\n등록", "book")])
    with _first(dep.hybrid, "guide0", "guide1", "q71"):
        got, _warnings = _query(dep, "국토이용법 제71조, 온실관리법 제72조", limit=3)
    assert [*got] == ["guide0", "a72", "q71"]
    with _first(dep.hybrid, "guide0", "guide1", "book"), _titles_only(dep.hybrid):
        got, _warnings = _query(dep, "온실관리법 제73조 제72조", limit=3)
    assert [*got] == ["guide0", "book", "a72"] and "제73조(등록)" in got["book"]["text"]


def test_a_new_chunk_does_not_hide_the_source_of_its_node(dep, tmp_path):  # noqa: F811
    """답을 만들 때만 읽는 원문의 조문은, 그 노드에 다른 조각을 더해도 남는다."""
    _node(dep, "book", {"title": f"{TOPIC} 온실관리법"})
    _load(dep, tmp_path, PACK, [_chunk("book", "제72조(점검)\n점검", "book"), _chunk("book73", "제73조(등록)\n등록", "book")])
    with _first(dep.hybrid, "book"), _titles_only(dep.hybrid):
        got, warnings = _query(dep, "온실관리법 제72조와 제73조", limit=3)
    assert [*got] == ["book"] and not warnings and all(text in got["book"]["text"] for text in ("제72조(점검)", "제73조(등록)"))


def test_an_article_of_a_law_with_the_same_last_word_does_not_stop_the_warning(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "n3": "국가공무원 복무규정 제3조(근무)\n국가 근무", "l1": "지방공무원 복무규정 제1조(목적)\n지방 목적"})
    with _first(dep.hybrid, "guide0", "n3", "l1"):
        got, warnings = _query(dep, "지방공무원 복무규정 제3조")
        assert [*got] == ["guide0", "n3", "l1"] and "복무규정 제3조" in _line(warnings)
        assert not _query(dep, "국가공무원 복무규정 제3조")[1] and not _query(dep, "복무규정 제3조")[1]


def test_a_revision_of_the_asked_time_comes_in(versions):  # noqa: F811
    times = {"now": {}, "old": {"valid_from": "2020-01-01", "valid_to": "2021-01-01"}}
    now, old = (
        versions.record(batch(law_item(f"law:G:{key}", body="신고 본문", chunks=[f"제72조(신고) {key}", "다음 조각"], **span)))["items"][0]["content_id"]
        for key, span in times.items())
    for key, text in GUIDES.items():
        versions.seed_source(key, text, node_id=key)
    for args, wanted, other in (({}, now, old), ({"valid_at": "2020-06-01"}, old, now)):
        with _first(versions.hybrid):
            got = versions.query(f"{TOPIC} 제72조", limit=3, **args)
        found = {r["node_id"]: r for r in got["results"]}
        assert found[wanted]["version"] and other not in found, args


# ───────────────────── 자리와 상한 ─────────────────────


def test_the_first_result_stays_and_the_order_of_the_question_decides(dep, tmp_path):  # noqa: F811
    rows = {f"a{n}": f"제{n}조(신고)\n{n}일" for n in range(71, 76)} | {"annex": "[별표 13] 신고의 기준"}
    _fill(dep, tmp_path, {**GUIDES, **rows})
    with _first(dep.hybrid, "guide0", "guide1", "guide2", "a75", "guide3"):
        got, warnings = _query(dep, "별표13 제72조 제75조 제74조 제71조", limit=5)
    assert [*got] == ["guide0", "annex", "a72", "a75", "a74"]
    assert [r["score"] for r in got.values()] == sorted((r["score"] for r in got.values()), reverse=True)
    assert warnings == ["question: the search did not look for 제71조; use a larger limit or ask for fewer articles at a time"]


def test_one_question_looks_for_ten_articles_at_most(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, GUIDES)
    with patch.object(dep.hybrid, "_fts_search", wraps=dep.hybrid._fts_search) as search:
        _got, warnings = _query(dep, " ".join(f"제{n}조" for n in range(71, 83)), limit=50)
    assert search.call_count == 1 + 3 * 10  # 둘레의 낱말과 함께 한 번, 번호만으로 한 번, 띄어 쓴 번호로 한 번(#1475)
    assert warnings[1] == "question: the search did not look for 제81조, 제82조; use a larger limit or ask for fewer articles at a time"


def test_an_article_that_the_model_pushed_out_comes_back(dep, tmp_path, monkeypatch):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "law": "제72조(신고)\n신고"})
    model = MagicMock()
    model.scores.side_effect = lambda _question, texts: [0.0 if "제72조" in text else 1.0 for text in texts]
    monkeypatch.setattr(dep.hybrid, "_rerank_server", model)
    with _first(dep.hybrid, "guide0", "guide1", "law", "guide2", "guide3", "guide4"):
        got, warnings = _query(dep, "제72조", limit=3)
    assert model.scores.call_count == 1 and [*got] == ["guide0", "law", "guide1"] and "relevance" not in got["law"] and not warnings


def test_a_failed_word_search_leaves_the_answer(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "law": "제72조(신고)\n신고"})
    bm25, fts = dep.hybrid._bm25_search_with_warnings, dep.hybrid._fts_search

    def broken_nodes(question: str, *args: Any, **kw: Any) -> Any:
        return bm25(question, *args, **kw) if question.startswith(TOPIC) else ([], [BM25_FAILED])

    def broken_sources(question: str, *args: Any, **kw: Any) -> Any:
        if question.startswith(TOPIC):
            return fts(question, *args, **kw)
        raise LegFailedError(FTS_FAILED)

    with _first(dep.hybrid), patch.object(dep.hybrid, "_bm25_search_with_warnings", broken_nodes), \
            patch.object(dep.hybrid, "_fts_search", broken_sources):
        got, warnings = _query(dep, "제72조")
    assert [*got] == [*GUIDES][:4] and warnings == [_line("제72조")]
    with _first(dep.hybrid):  # 낱말 검색을 모두 끈 질문은 찾지 않는다.
        assert "law" not in _query(dep, "제72조", use_bm25=False, use_fts=False)[0]


# ───────────────────── 읽는 법 ─────────────────────


@pytest.mark.parametrize(("question", "queries"), [
    ("온실관리법 시행령 제71조 안전점검 제72조", ["온실관리법 시행령 제71조", "온실관리법 시행령 제72조"]),
    ("온실관리법 제12조, 시행령 제71조, 제72조와 법 제58조", ["온실관리법 제12조", "온실관리법 시행령 제71조", "온실관리법 시행령 제72조", "온실관리법 제58조"]),
    ("별표 2와 제72조, 온실관리법 시행령", ["온실관리법 시행령 별표 2", "온실관리법 시행령 제72조"]),
    ("「온실관리법」의 제9조와 농장관리법 제9조, 제9조", ["온실관리법 제9조", "농장관리법 제9조"]),
    ("건설기술 진흥법 제12조와 시행령 제71조", ["건설기술 진흥법 제12조", "건설기술 진흥법 시행령 제71조"]),
    ("온실관리법 제3조와 진흥법 제4조", ["온실관리법 제3조", "진흥법 제4조"]),
    ("감리기준 제3조, 제4조와 온실관리법 제71조", ["감리기준 온실관리법 제3조", "감리기준 온실관리법 제4조", "온실관리법 제71조"]),
    ("정보시스템 감리기준 점검 제3조", ["정보시스템 감리기준 제3조"]), ("온실관리법 안전점검기준 대상 제3조", ["온실관리법 제3조"]),
    ("건설기술 진흥법 제3조, 소방산업 진흥법 제3조", ["건설기술 진흥법 제3조", "소방산업 진흥법 제3조"]),
    ("제3조의 2가지 요건과 제3조", ["요건과 제3조"]),
    ("하나 둘째 셋째 넷째 다섯째 제60조 ④ 3년 이상 계속 근로한 근로자의 휴가 일수, 제61조", [
        "둘째 셋째 넷째 다섯째 이상 계속 근로한 근로자의 휴가 일수 제60조", "근로한 근로자의 휴가 일수 제61조"]),
    ("제60조 하나 둘째 셋째 넷째 다섯째 여섯째 일곱째 여덟째 아홉째", ["하나 둘째 셋째 넷째 다섯째 여섯째 일곱째 여덟째 제60조"]), ("예산은 3조, 안전점검 기준", []),
])
def test_the_articles_of_a_question(question, queries):
    assert [ref.queries[0] for ref in article_refs.references(question)] == queries


GONG = "공공기관의 운영에 관한 법률"


@pytest.mark.parametrize(("question", "body", "values", "fit"), [
    # 번호로 시작하는 글이 조문 자신이고, 인용은 아니다.
    ("제72조", "제72조(업무)\n① 한다.", (), 4), ("제72조", "제71조(대상)\n① 한다.\n제72조(업무)\n① 한다.", (), 4),
    ("제72조", "제72조 업무의 범위", (), 4), ("제72조", "온실관리법 제72조", (), 4), ("제72조", "안내서 > 온실관리법 제72조(업무)", (), 4),
    ("제72조", "제72조의2(업무)", (), 0), ("제72조", "제72조제1항에 따른 업무", (), 0), ("제72조", "제72조에 따른 업무", (), 0),
    ("제72조", "제72조 및 제73조의 업무", (), 0), ("제72조", "제72조(업무)에 따른 자", (), 0), ("제72조", "제72조(업무)를 어긴 자", (), 0),
    ("제72조", "제72조(업무) 및 제73조(등록)", (), 0), ("제72조", "① 법 제72조(업무) 참조", (), 0), ("제72조", "이 영 제72조(업무)", (), 0),
    ("제72조", "제172조(업무)", (), 0), ("별표 2", "[별표 21] 시설", (), 0),
    ("별표 2", "[별표 2] 시설의 기준(제71조 관련)", (), 4), ("제71조", "[별표 2] 시설의 기준(제71조 관련)", (), 0),
    # 제목만 늘어놓은 글은 조문 자신이 아니다(#1384).
    *((f"점검기준 제{n}조", "관련 법규\n온실관리법 시행령 제71조(대상)\n온실 점검기준 제3조(시기)\n온실 점검기준 제6조(발주)\n온실 점검기준 별표2", (), 0) for n in (3, 6)),
    *((f"제{n}조", "결과를 적어 낸다.\n\n온실 점검기준\n\n제8조(요구)\n\n제9조(설계) ... 12\n\n제10조(종료) ... 14", (), 0) for n in (8, 9, 10)),
    ("제4조", "제4조(대상) 제6조(시기)", (), 0), ("제6조", "제4조(대상) 제6조(시기)", (), 4), ("제4조", "제4조(대상), 제6조(시기)", (), 0),
    ("제5조", "제5조(구성)\n1. 위원장", (), 4), ("제5조", "제4조(대상)\n한다.\n제5조(구성) ① 위원장", (), 4),
    ("제5조", "제5조(구성)\n위원회는 제6조(시기)에 따라 모인다.", (), 4), ("제5조", "제5조(구성)\n제6조에 따라 모인다.", (), 4), ("제5조", "제5조(구성)\n위원회는 제6조(시기) 각 호의 일을 한다.", (), 4),
    ("제76조", "제76조(준용)\n제71조, 제72조의 규정은 임대에 준용한다.", (), 4), ("제76조", "제76조(벌칙) 제71조 각 호의 일을 한 자", (), 4),
    ("제76조", "제76조(신고) 제71조 제1항의 신고", (), 4), ("제76조", "제76조(벌칙) 제71조(대상) 제1항의 일을 한 자", (), 4),
    ("별표 1", "[별표 1]\n(제72조 관련)\n시설", (), 4), ("별표 1", "[별표 1] (제72조 관련)\n시설", (), 4), ("별표 1", "[별표 1]\n(제72조)\n시설", (), 4),
    ("온실관리법 시행령 제72조", "온실관리법 시행령\n제72조(업무)", (), 4), ("제72조", "온실관리법 제4장\n제72조(업무)", (), 4),
    ("제6조", "제4조(대상) 제5조(시기) 제6조(등록)", (), 4), ("제4조", "제4조(대상) 제5조(시기) 제6조(등록)", (), 0),
    # 줄의 처음에 번호가 와도 인용이면 조문 자신이 아니다.
    *(("제72조", f"제29조(신고)\n제72조{cites}", (), 0) for cites in (" 제1항의 신고는 온실에 한다.", " 제1항 제2호의 신고", " 각 호의 신고", " 단서의 신고", ", 제73조의 신고")),
    ("제72조", "제72조 제1항\n신고는 온실에 한다.", (), 4),
    # 물은 법의 조문인가.
    ("온실관리법 시행령 제72조", "온실관리법 시행령 제72조(업무)", (), 4), ("온실관리법 시행령 제72조", "온실관리법 제72조(업무)", (), 1),
    ("온실관리법 제72조", "온실관리법 시행령 제72조(업무)", (), 1), ("시행령 제72조", "온실관리법 시행령 제72조(업무)", (), 4),
    ("민법 제72조", "난민법 제72조(업무)", (), 1), ("난민법 제72조", "민법 제72조(업무)", (), 1), ("형법 제72조", "형사소송법 제72조(업무)", (), 1),
    ("주택법 제4조", "주택임대차보호법 제4조(해지)", (), 1), ("건설기술진흥법 제72조", "건설기술 진흥법 제72조(업무)", (), 4),
    ("점검 건설기술 진흥법 제72조", "건설기술 진흥법 제72조(업무)", (), 4), ("건설기술 진흥법 제72조", "소방산업 진흥법 제72조(업무)", (), 1),
    ("절차 지방공무원 복무규정 제3조", "지방공무원 복무규정 제3조(근무)", (), 4), ("절차 지방공무원 복무규정 제3조", "국가공무원 복무규정 제3조(근무)", (), 1),
    ("복무규정 제3조", "국가공무원 복무규정 제3조(근무)", (), 4), (f"{GONG} 제3조", f"{GONG} 제3조(정의)", (), 4),
    ("공공기관 운영에 관한 법률 제3조", f"{GONG} 제3조(정의)", (), 4),
    ("시설물의 안전 및 유지관리에 관한 특별법 제7조", "시설물의 안전 및 유지관리에 관한 특별법 제7조(점검)", (), 4),
    ("온실 안전에 관한 법률 제3조", f"{GONG} 제3조(정의)", (), 1),
    ("산업안전보건기준에 관한 규칙 제2조", "산업안전보건기준에 관한 규칙 제2조(적용)", (), 4),
    ("산업안전보건기준에 관한 규칙 제2조", "산업안전보건법 제2조(정의)", (), 1),
    ("산업안전보건법 제2조", "산업안전보건기준에 관한 규칙 제2조(적용)", (), 1),
    ("휴가 근로기준법 제60조", "현행 근로기준법 제60조(휴가)", (), 4), ("휴가 근로기준법 시행령 제60조", "현행 근로기준법 시행령 제60조(휴가)", (), 4),
    ("휴가 근로기준법 시행령 제60조", "현행 근로기준법 제60조(휴가)", (), 1), ("민법 제1조,형법 제72조", "형법 제72조(업무)", (), 4),
    # 줄인 이름은 확실하지 않다.
    ("산안법 제4조", "산업안전보건법 제4조(정부)", (), 2), ("산안법 제4조", "산업안전보건법 시행령 제4조(정부)", (), 1),
    ("산안법 시행령 제4조", "산업안전보건법 시행령 제4조(정부)", (), 2), ("중처법 제4조", "중대재해 처벌 등에 관한 법률 제4조(의무)", (), 2),
    ("공공기관운영법 시행령 제3조", f"{GONG} 시행령 제3조(정의)", (), 2), ("공공기관운영법 제3조", f"{GONG} 시행령 제3조(정의)", (), 1),
    ("공공기관운영법 제3조", "공공기관 회계법 제3조(정의)", (), 1),
    # 제목이 놓인 길과 위의 줄도 법을 말한다.
    ("온실관리법 제72조", "온실관리법 > 제4장 시설 > 제72조(업무)", (), 4), ("온실관리법 제72조", "온실관리법 시행령 > 제4장 시설 > 제72조(업무)", (), 1),
    ("온실관리법 시행령 제72조", "법령 > 온실관리법 > 온실관리법 시행령 > 제72조(업무)", (), 4),
    ("온실관리법 제72조", "법령 > 온실관리법 > 온실관리법 시행령 > 제72조(업무)", (), 1), ("온실관리법 제72조", "온실관리법 > 시설기준 > 제72조(업무)", (), 4),
    ("온실관리법 제72조", "온실관리법 시행령\n제4장 시설\n제72조(업무)\n한다.", (), 1), ("온실관리법 제72조", "온실관리법\n제72조(업무)\n한다.", (), 4),
    ("온실관리법 제72조", "온실관리법\n시설기준\n제72조(업무)\n한다.", (), 4),
    ("온실관리법 제72조", "온실관리법\n제71조(점검)\n농장관리법\n제72조(업무)\n한다.", (), 1), ("농장관리법 제72조", "온실관리법\n제71조(점검)\n농장관리법\n제72조(업무)\n한다.", (), 4),
    ("온실관리법 제72조", "제72조(업무)\n농장관리법\n한다.", (), 2), ("온실관리법 제72조", "온실관리법 제72조【업무】", (), 4),
    ("온실관리법 시행령 제71조와 동법 제72조", "온실관리법 제72조(업무)", (), 4), ("온실관리법 시행령 제71조와 동법 제72조", "온실관리법 시행령 제72조(업무)", (), 1),
    # 법이 글에 없으면 제목이나 다른 값이 말한다.
    ("온실관리법 제72조", "제72조(업무)", (), 2), ("온실관리법 제72조", "제72조(업무)", ("온실관리법",), 4), ("온실관리법 제72조", "제72조(업무)", ("농장관리법",), 1),
    ("민법 제3조", "제3조(목적)", ("민법",), 4), ("민법 제3조", "제3조(목적)", ("형법",), 1), ("건축법 제3조", "제3조(목적)", ("도로법",), 1),
    ("온실관리법 제72조", "제72조(업무)", ("안전점검기준",), 2),
    # "기준"은 이름일 수도 주제일 수도 있다.
    ("감리기준 제3조와 온실관리법", "정보시스템 감리기준 제3조(목적)", (), 4), ("감리기준 제3조와 온실관리법", "온실관리법 제3조(목적)", (), 3),
    ("안전점검기준 제3조", "온실관리법 제3조(목적)", (), 1),
])
def test_what_is_the_article_itself(question, body, values, fit):
    ref = article_refs.references(question)[-1]
    assert ref.fit([body], values) == fit
    assert ref.fit([body], values) >= ref.least(False) or fit < 2


@pytest.mark.parametrize("name", ["온실관리법 시행령에서", "온실관리법 시행령은", "온실관리법 시행령에 따른", "온실관리법 시행령상", "「온실관리법 시행령」의",
                                  "온실관리법과 그 시행령", "온실관리법과 같은 법 시행령에서는"])
def test_a_law_name_with_a_particle(name):
    [ref] = article_refs.references(f"안전점검은 {name} 제72조")
    assert ref.queries == ("온실관리법 시행령 제72조",)
    assert [ref.fit([f"{law} 제72조(업무)"], ()) for law in ("온실관리법 시행령", "온실관리법", "농장관리법 시행령")] == [4, 1, 1]


@pytest.mark.parametrize("unit", ["안전점검 시설기준은 온실관리법에서 정한 대상 ", "안전점검 시설기준은 온실관리법 제71조에서 정한 대상 ", "온실관리법 제71조, "])
def test_a_long_question_is_read_in_a_short_time(unit):
    """읽는 시간이 길이의 제곱으로 늘지 않는다."""
    def seconds(times: int) -> float:
        question = "온실관리법 제71조 " + unit * times
        start = time.perf_counter()
        assert len(article_refs.references(question)) == 1
        return time.perf_counter() - start

    assert min(seconds(2000) for _ in range(3)) < 20 * min(seconds(250) for _ in range(3))
