"""#663: 바깥의 재정렬 서버가 앞의 결과를 다시 매긴다.

서버가 없거나 실패하면 답은 지금과 같다. 서버는 루프백의 흉내이고 자료는 지어낸 것이다.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import pytest

from opencrab.config import Settings
from opencrab.ontology import rerank_server as rs
from opencrab.ontology.leg_failure import SEARCH_FAILED
from opencrab.ontology.query import (
    _LOW_RELEVANCE,
    _MODEL_FAILED,
    _PREFERRED_PACK_FAILED,
    HybridQuery,
    _Found,
    _take_turns,
    query_options,
)
from opencrab.versions.coords import ReadError
from tests._rerank_env import fake_server
from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1205_preferred_pack import ROWS, _ask, _Hq, _ids
from tests.test_issue1218_rare_names import _ask as _ask_legs
from tests.test_issue1218_rare_names import _fusion, _legs

needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                               reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
GRAPH_CLOSED = "graph: the store is not available; related nodes are missing"
_VARIABLES = ("RERANK_API_BASE", "RERANK_MODEL", "RERANK_API_KEY", "RERANK_TIMEOUT", "RERANK_MIN_RELEVANCE",
              "QUERY_REFERENCE_WARNING")


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in _VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def server():
    with fake_server() as fake:
        yield fake


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rs.time, "monotonic", lambda: now[0])
    return now


# ───────────────────── 서버 부르기 ─────────────────────


@pytest.mark.parametrize("shape", ["list", "results"])
def test_both_answer_shapes_give_the_scores_in_the_order_of_the_texts(server, shape):
    server.shape = shape
    server.score = lambda _place, text: float(len(text))
    client = rs.RerankServer(server.base + "/", model="nano", api_key="secret")
    assert client.scores("질문", ["둘째", "a", "셋째 글"]) == [2.0, 1.0, 4.0]
    [body] = server.requests
    assert body == {"query": "질문", "model": "nano", "truncate": True,
                    "documents": ["둘째", "a", "셋째 글"], "texts": ["둘째", "a", "셋째 글"]}
    assert server.paths == ["/rerank"] and server.headers[0]["Authorization"] == "Bearer secret"


def test_a_server_without_a_name_and_a_key_gets_neither(server):
    rs.RerankServer(server.base).scores("질문", ["글"])
    assert "model" not in server.requests[0] and "Authorization" not in server.headers[0]


def _row(index: Any, score: Any) -> dict[str, Any]:
    return {"index": index, "score": score}


@pytest.mark.parametrize("answer", [
    b"", b"ok", b"null", b"{}", b'{"error": "no route"}', b"[1, 2]",
    json.dumps([_row(0, 1.0)]).encode(),
    json.dumps([_row(0, 1.0), _row(0, 0.5)]).encode(),
    json.dumps([_row(0, 1.0), _row(2, 0.5)]).encode(),
    json.dumps([_row(0, 1.0), _row(1, 0.5), _row(2, 0.1)]).encode(),
    json.dumps([_row(0, 1.0), _row(1, 0.5), _row(1, 0.1)]).encode(),
    json.dumps([_row(0, 1.0), _row(1, None)]).encode(),
    json.dumps([_row(0, 1.0), _row(1, "0.5")]).encode(),
    json.dumps([_row(0, 1.0), _row(True, 0.5)]).encode(),
    json.dumps([_row(0, 1.0), _row(1, float("nan"))]).encode(),
    json.dumps([_row(0, 1.0), _row(1, float("inf"))]).encode(),
    b'[{"index": 0, "score": 1.0}, {"index": 1, "score": 1' + b"0" * 400 + b"}]",
    json.dumps([{"score": 1.0}, {"score": 0.5}]).encode(),
])
def test_an_answer_that_does_not_match_the_texts_is_a_failure(server, answer):
    server.answer = (200, answer)
    with pytest.raises(rs.RerankFailedError):
        rs.RerankServer(server.base).scores("질문", ["가", "나"])


@pytest.mark.parametrize("status", [500, 503, 302])
def test_a_failure_starts_a_pause_without_requests(server, clock, status):
    server.answer = (status, b"")
    client = rs.RerankServer(server.base)
    for _ in range(3):
        with pytest.raises(rs.RerankFailedError):
            client.scores("질문", ["글"])
    assert len(server.requests) == 1
    server.answer = None
    clock[0] += rs.PAUSE_SECONDS - 0.1
    with pytest.raises(rs.RerankFailedError):
        client.scores("질문", ["글"])
    clock[0] += 0.2
    assert client.scores("질문", ["글"]) == [0.0] and len(server.requests) == 2


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_refused_question_does_not_stop_the_next_one(server, status):
    """긴 질문 하나를 서버가 거부해도 다른 질문은 계속 묻는다."""
    client = rs.RerankServer(server.base)
    server.answer = (status, b"")
    with pytest.raises(rs.RerankFailedError):
        client.scores("긴 질문", ["글"])
    server.answer = None
    assert client.scores("질문", ["글"]) == [0.0]


def test_a_slow_server_and_a_closed_one_fail(server):
    server.hold.clear()
    begun = time.monotonic()
    with pytest.raises(rs.RerankFailedError):
        rs.RerankServer(server.base, timeout=0.2).scores("질문", ["글"])
    assert time.monotonic() - begun < 10
    with pytest.raises(rs.RerankFailedError):
        rs.RerankServer("http://127.0.0.1:9", timeout=2).scores("질문", ["글"])
    with pytest.raises(rs.RerankFailedError):
        rs.RerankServer("not an address").scores("질문", ["글"])


def test_a_lone_surrogate_does_not_stop_the_request(server):
    assert rs.RerankServer(server.base).scores("질\ud800문", ["글\udfff"]) == [0.0]


@pytest.mark.parametrize("answer", [None, (500, b"SECRETANSWER"), (200, b"SECRETANSWER"), (422, b"SECRETANSWER")])
def test_the_log_has_no_address_no_text_and_no_answer(server, caplog, answer):
    server.answer = answer
    with caplog.at_level(logging.INFO):
        try:
            rs.RerankServer(server.base, api_key="SECRETKEY").scores("SECRETQUESTION", ["SECRETTEXT"])
        except rs.RerankFailedError as exc:
            assert not str(exc) and exc.__cause__ is None
    assert "SECRET" not in caplog.text and "127.0.0.1" not in caplog.text
    assert caplog.text


# ───────────────────── 순서 ─────────────────────


class _Model:
    """점수를 글로 정하는 서버의 자리. 서버와 같은 예외를 낸다."""

    def __init__(self, score=lambda text: 0.0) -> None:
        self.score, self.asked, self.fails = score, [], False

    def scores(self, question: str, texts: list[str]) -> list[float]:
        self.asked.append((question, texts))
        if self.fails:
            raise rs.RerankFailedError
        return [self.score(text) for text in texts]


def _hq(rows, model=None, **options) -> _Hq:
    hq = _Hq(rows)
    hq._rerank_server = model
    for name, value in options.items():
        setattr(hq, f"_{name}", value)
    return hq


def _mixed(texts: list[str]) -> float:
    """글마다 다른, 앞의 순위와 상관없는 점수."""
    return float(sum(ord(c) * 37 ** n for n, c in enumerate(texts)) % 1009)


def _expected(before: list[str], score: dict[str, float], limit: int) -> list[str]:
    head = before[:20]
    by_model = sorted(head, key=lambda node: (-score[node], head.index(node)))
    total = {node: 1 / (61 + head.index(node)) + 1 / (61 + by_model.index(node)) for node in head}
    return (sorted(head, key=lambda node: (-total[node], head.index(node))) + before[20:])[:limit]


@pytest.mark.parametrize("prefer", [True, False])
@pytest.mark.parametrize("limit", [1, 2, 3, 10, 19, 20, 21, 25])
def test_half_of_the_rank_comes_from_the_model(limit, prefer):
    model = _Model(_mixed)
    plain = _ask(_hq(ROWS), limit=limit, prefer=prefer, use_rerank=True)
    got = _ask(_hq(ROWS, model), limit=limit, prefer=prefer, use_rerank=True)
    [(question, texts)] = model.asked
    before = [text.removeprefix("글 ") for text in texts]
    assert question == "질의" and len(before) == 20
    assert before[:limit] == _ids(plain)[:20], "후보의 앞부분은 모델이 없는 답이다"
    before += _ids(plain)[20:]
    assert _ids(got) == _expected(before, {node: _mixed(f"글 {node}") for node in before}, limit)
    assert got.selected_packs == plain.selected_packs
    assert [r.relevance for r in got.results[:20]] == [_mixed(r.text) for r in got.results[:20]]
    assert all(r.relevance is None for r in got.results[20:])
    scores = [r.score for r in got.results]
    assert scores == sorted(scores, reverse=True) and scores[0] == plain.results[0].score


def test_equal_scores_of_the_model_change_nothing():
    plain, got = _ask(_hq(ROWS), use_rerank=True), _ask(_hq(ROWS, _Model()), use_rerank=True)
    assert _ids(got) == _ids(plain)


@pytest.mark.parametrize("prefer", [True, False])
@pytest.mark.parametrize("limit", [1, 3, 10, 20, 25])
def test_a_failure_gives_the_answer_without_the_model_and_one_line(limit, prefer):
    model = _Model()
    model.fails = True
    plain = _ask(_hq(ROWS), limit=limit, prefer=prefer, use_rerank=True)
    got = _ask(_hq(ROWS, model), limit=limit, prefer=prefer, use_rerank=True)
    assert len(model.asked) == 1 and got.warnings == [*plain.warnings, _MODEL_FAILED]
    assert got.results == plain.results and got.selected_packs == plain.selected_packs
    assert all("relevance" not in r.to_dict() for r in got.results)


@pytest.mark.parametrize("fails", [True, False])
def test_the_failed_search_of_the_preferred_pack_is_told_once(fails):
    model = _Model()
    model.fails = fails
    hq = _hq(ROWS, model)
    hq.fail = ReadError(SEARCH_FAILED, "detail")
    got = _ask(hq, use_rerank=True)
    assert got.warnings == [GRAPH_CLOSED, _PREFERRED_PACK_FAILED, *([_MODEL_FAILED] if fails else [])]
    assert _ids(got) == _ids(_ask(_hq(ROWS), prefer=False, use_rerank=True))


def test_the_model_is_not_asked_without_reranking_or_results():
    model = _Model()
    assert _ask(_hq(ROWS, model), use_rerank=False).results == _ask(_hq(ROWS), use_rerank=False).results
    assert not _ask(_hq([], model), use_rerank=True).results
    assert not _ask(_hq(ROWS, model), packs=[], use_rerank=True).results
    assert model.asked == []


def test_only_the_start_of_a_text_goes_out_and_an_empty_one_does_not():
    rows = [("a", "long", "가" * 5000), ("a", "blank", "  "), ("a", "short", "나")]
    model = _Model(lambda text: 1.0 if text == "나" else 0.0)
    got = _ask(_hq(rows, model), packs=["a"], use_rerank=True)
    assert [texts for _q, texts in model.asked] == [["가" * 1000, "나"]]
    shown = {r.node_id: r for r in got.results}
    assert shown["long"].text == "가" * 5000 or len(shown["long"].text) >= 4000
    assert shown["blank"].relevance is None and "relevance" not in shown["blank"].to_dict()
    assert shown["short"].to_dict()["relevance"] == 1.0 and shown["long"].to_dict()["relevance"] == 0.0


def test_results_without_a_text_need_no_model_and_no_line():
    rows, model = [("a", "x", " "), ("a", "y", "")], _Model()
    got, plain = _ask(_hq(rows, model), use_rerank=True), _ask(_hq(rows), use_rerank=True)
    assert model.asked == [] and got.results == plain.results and got.warnings == plain.warnings


def test_an_item_without_a_text_is_last_for_the_model():
    items = [{"node_id": n, "rerank_score": s, "text": t} for n, s, t in [("a", 0.9, ""), ("b", 0.5, "b"), ("c", 0.7, "c")]]
    got = HybridQuery._ranked_by_model(_hq([]), _Model(lambda text: {"b": -9.0, "c": -5.0}[text]), "q", items,
                                       lambda item: item["text"])
    # a: 1위와 3위, b: 2위와 2위, c: 3위와 1위. 합이 같으면 앞의 순위다. 점수는 큰 것부터 자리에 붙는다.
    assert [i["node_id"] for i in got] == ["a", "c", "b"] and [i["rerank_score"] for i in got] == [0.9, 0.7, 0.5]


def test_a_wider_window_keeps_the_places_of_the_answer():
    """앞세운 팩의 답에 지키는 상위가 있어도 앞부분은 창의 넓이를 모른다."""
    def found(ids: str, **kw: Any) -> _Found:
        return _Found([{"node_id": n, "rerank_score": 1 - i / 10} for i, n in enumerate(ids)], [], most=20, **kw)

    whole, own = found("ABCDX", tops=["X"]), found("EF")
    narrow, wide = _take_turns(whole, own, 2), _take_turns(whole, own, 2, 20)
    assert [i["node_id"] for i in narrow.items] == ["A", "X"]
    assert [i["node_id"] for i in wide.items] == ["A", "X", "E", "B", "F", "C", "D"]
    assert [i["node_id"] for i in _take_turns(whole, _Found([], []), 2, 20).items] == ["A", "X", "B", "C", "D"]


@pytest.mark.parametrize("prefer", [True, False])
def test_a_top_hit_that_the_model_read_is_not_counted_as_outside(prefer):
    def legs() -> HybridQuery:
        return _legs(bm25=[("b1", True), ("b2", True)], fts=[("f1", True), ("f2", True)])

    plain = _ask_legs(legs(), prefer=prefer, limit=3)
    assert _fusion(plain)
    hq = legs()
    hq._rerank_server = _Model()
    got = _ask_legs(hq, prefer=prefer, limit=3)
    assert len(got) == 3 and _fusion(got) == []
    hq._rerank_server.fails = True
    assert _ask_legs(hq, prefer=prefer, limit=3).warnings == [*plain.warnings, _MODEL_FAILED]


def test_a_top_hit_after_the_texts_of_the_model_is_counted():
    from opencrab.ontology.query import QueryResult

    nodes = [f"d{n:02d}" for n in range(25)]

    def legs(top: str) -> HybridQuery:
        """``top``은 BM25만 1위로 찾는다. 나머지는 세 레그가 모두 찾아 ``top``이 스물 뒤에 온다."""
        hq = _legs()
        hq._vector_search = lambda *_, **__: [
            QueryResult(source="vector", node_id=n, score=0.9 - i / 100, text=f"글 {n}", metadata={"pack_id": "a"})
            for i, n in enumerate(["v1", *nodes] if top == "d00" else nodes)]
        for leg, found in (("bm25", [*dict.fromkeys([top, *nodes])]), ("fts", nodes)):
            setattr(hq, f"_{leg}_search", lambda *_, leg=leg, found=found, **__: [
                {"source": "keyword", "node_id": n, "score": 50.0 - i, "text": f"글 {n}", "metadata": {"pack_id": "a"}}
                for i, n in enumerate(found)])
        return hq

    line = "fusion: 1 top keyword hit(s) fall outside the returned results; a larger limit can show them"
    hq = legs("gold")
    assert _fusion(_ask_legs(hq, prefer=False, limit=1)) == [line]
    hq._rerank_server = _Model()
    assert _fusion(_ask_legs(hq, prefer=False, limit=1)) == [line]
    assert len(hq._rerank_server.asked[0][1]) == 20 and "글 gold" not in hq._rerank_server.asked[0][1]
    # 자리가 둘이면 1위는 모델이 읽는 글에 든다.
    assert _fusion(_ask_legs(hq, prefer=False, limit=4)) == [] and "글 gold" in hq._rerank_server.asked[1][1]
    # 의미 검색 1위가 스물 뒤에 있는 것은 세지 않는다(#1275).
    hq = legs("d00")
    hq._rerank_server = _Model()
    assert _fusion(_ask_legs(hq, prefer=False, limit=1)) == [] and "글 v1" not in hq._rerank_server.asked[0][1]


def test_a_low_relevance_gives_a_line_only_below_the_threshold():
    def warned(threshold: float | None, *, fails: bool = False, server: bool = True) -> bool:
        model = _Model(lambda text: 0.5)
        model.fails = fails
        got = _ask(_hq(ROWS, model if server else None, min_relevance=threshold), use_rerank=True)
        assert _ids(got)
        return _LOW_RELEVANCE in got.warnings

    assert warned(0.6) and not warned(0.5) and not warned(None)
    # 답에 들지 않은 후보도 모델이 읽었다. 문턱은 ``limit``에 따라 달라지지 않는다.
    last = _ids(_ask(_hq(ROWS), limit=20, use_rerank=True))[-1]
    for limit in (1, 20):
        got = _ask(_hq(ROWS, _Model(lambda text: 0.9 if text == f"글 {last}" else 0.5), min_relevance=0.6),
                   limit=limit, use_rerank=True)
        assert _LOW_RELEVANCE not in got.warnings and got.results[0].relevance == 0.5
    assert not warned(0.6, fails=True) and not warned(0.6, server=False)


# ───────────────────── 설정과 세 입구 ─────────────────────


def test_the_settings_make_the_options(monkeypatch):
    def options(**env: str) -> dict[str, Any]:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return query_options(Settings(_env_file=None))

    assert options() == {"rerank_server": None, "min_relevance": None, "reference_warning": True}
    assert options(RERANK_API_BASE=" ", RERANK_MIN_RELEVANCE="")["rerank_server"] is None
    got = options(RERANK_API_BASE="http://host:1/v1/", RERANK_MODEL="m", RERANK_API_KEY="k", RERANK_TIMEOUT="1.5",
                  RERANK_MIN_RELEVANCE="-0.5", QUERY_REFERENCE_WARNING="0")
    server = got["rerank_server"]
    assert (server._url, server._model, server._timeout) == ("http://host:1/v1/rerank", "m", 1.5)
    assert server._headers == {"Authorization": "Bearer k"}
    assert got["min_relevance"] == -0.5 and got["reference_warning"] is False
    for name, value in (("RERANK_TIMEOUT", "0"), ("RERANK_TIMEOUT", "nan"), ("RERANK_MIN_RELEVANCE", "nan")):
        with monkeypatch.context() as patch, pytest.raises(ValueError):
            patch.setenv(name, value)
            Settings(_env_file=None)


@pytest.fixture
def env(tmp_path, monkeypatch, request):
    from opencrab.config import get_settings

    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    for n in range(4):
        e.seed_source(f"src:p{n}", f"신고 기한 {n}", node_id=f"x{n}")
    for n in range(25):
        e.seed_source(f"src:o{n}", f"신고 기한과 다른 이야기가 이어지는 글 {n}", pack=OTHER, node_id=f"o{n}")
    get_settings.cache_clear()
    yield e
    e.close()
    get_settings.cache_clear()


def _entries(e: SearchEnv, **kw: Any) -> list[dict[str, Any]]:
    from opencrab.config import get_settings

    get_settings.cache_clear()
    old, e.hybrid = e.hybrid, HybridQuery(e.vec, e.graph, doc_store=e.docs, **query_options(get_settings()))
    try:
        cli = e.cli("신고 기한", "--limit", str(kw["limit"]), "--offset", str(kw.get("offset", 0)), pack=None)
        assert cli.exit_code == 0, cli.output
        return [e.query("신고 기한", pack_ids=None, **kw), e.rest("신고 기한", pack_ids=None, **kw), json.loads(cli.stdout)]
    finally:
        assert e.hybrid.stop_bm25_worker(timeout=10)
        e.hybrid = old


def _shown(response: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(r["node_id"], r.get("relevance"), r["score"]) for r in response["results"]]


@needs_fts
def test_the_three_entries_ask_the_same_and_give_the_same_order(env, server, monkeypatch):
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(env.principal):  # MCP만 이 노드의 document_id를 글에서 빼고 따로 싣는다.
        OntologyBuilder(env.graph, env.docs, env.sql, env.vec).add_node(
            "concept", "Concept", "k0", {"name": "신고 기한의 뜻", "document_id": "문서 7"}, pack_id=PACK)
    plain = _entries(env, limit=6)
    assert server.requests == [] and all("relevance" not in r for p in plain for r in p["results"])
    monkeypatch.setenv("RERANK_API_BASE", server.base)
    server.score = lambda _place, text: _mixed(text) / 1009
    got = _entries(env, limit=6)
    assert _shown(got[0]) == _shown(got[1]) == _shown(got[2]) != _shown(plain[0])
    assert len(server.requests) == 3 and server.requests[0] == server.requests[1] == server.requests[2]
    sent = json.dumps(server.requests, ensure_ascii=False)
    assert PACK not in sent and OTHER not in sent and "src:" not in sent and "x0" not in sent
    assert "신고 기한의 뜻" in sent and "문서 7" not in sent
    rest = _entries(env, limit=6, offset=2)
    assert [_shown(r) for r in rest] == [_shown(g)[2:] for g in got]


@needs_fts
def test_a_failed_server_leaves_the_three_answers_as_they_are(env, server, monkeypatch):
    plain = _entries(env, limit=6)
    monkeypatch.setenv("RERANK_API_BASE", server.base)
    server.answer = (500, b"")
    got = _entries(env, limit=6)
    for before, after in zip(plain, got, strict=True):
        assert after["results"] == before["results"]
    for response in got[:2]:
        assert response["warnings"] == [*plain[0].get("warnings", []), _MODEL_FAILED]


def test_the_mcp_context_reads_the_settings(env, server, monkeypatch):
    from opencrab.config import get_settings
    from opencrab.mcp import tools

    monkeypatch.setenv("RERANK_API_BASE", server.base)
    get_settings.cache_clear()
    monkeypatch.setattr(tools, "_context", {})
    ctx = tools._assemble_context(env.graph, env.vec, env.docs, env.sql, env.sql)
    assert ctx["hybrid"]._rerank_server._url == f"{server.base}/rerank"
    assert ctx["hybrid"].stop_bm25_worker(timeout=10)


def test_the_evaluation_refuses_a_question_that_the_server_failed():
    """실패한 질의의 답은 재정렬 없는 순위다. 평가의 한 실행에 두 순위가 섞이면 안 된다."""
    from scripts import query_eval

    def problem(warnings: list[str]) -> str | None:
        seen = SimpleNamespace(errors=[], anchors=False, calls=["vector", "bm25", "fts"],
                               outcome=SimpleNamespace(warnings=warnings))
        return query_eval.Legs.problem(seen)

    assert problem([_MODEL_FAILED]) == "rerank_error" and problem([_LOW_RELEVANCE]) is None


# ───────────────────── 다른 단계와의 자리 ─────────────────────


@needs_fts
def test_the_text_of_a_session_is_what_the_model_reads(env):
    """세션 기록의 자리에 든 글(#1217)을 모델이 읽고, 답도 그 글을 보인다."""
    from opencrab.ontology.builder import OntologyBuilder
    from tests.test_issue1217_session_text import _body, _save

    env.builder = OntologyBuilder(env.graph, env.docs, env.sql, env.vec)
    for key in ("s1", "s2"):
        _save(env, key, _body(key))
    model = _Model(lambda text: 1.0 if text.startswith("대화 s2") else 0.0)
    env.hybrid._rerank_server = model
    out = env.query("zz-near project", limit=2, use_bm25=False, use_fts=False)
    [(_question, texts)] = model.asked
    assert {text[:5] for text in texts} >= {"대화 s1", "대화 s2"} and all(len(text) <= 1000 for text in texts)
    relevant = {r["node_id"]: r["relevance"] for r in out["results"]}
    assert relevant.get("s2#text") == 1.0 and "s1" not in relevant and "s2" not in relevant


def _found_nodes(e: SearchEnv, *ids: str) -> None:
    """검색이 이 노드들을 이 차례로 찾은 것으로 한다. 레그는 글을 싣지 않는다."""
    from opencrab.ontology.result_text import ResultParts

    e.hybrid._search = lambda *_, **__: _Found(
        [{"node_id": i, "metadata": {"pack_id": PACK}, "score": 1 - n / 100, "source": "bm25"} for n, i in enumerate(ids)],
        [], parts={i: ResultParts(from_node=True) for i in ids})


SESSIONS = [f"s{n}" for n in range(1, 7)]


@pytest.fixture
def sessions(env):
    """기록 여섯이 앞에 있고 그 본문 여섯이 뒤에 따로 있다."""
    from opencrab.ontology.builder import OntologyBuilder
    from tests.test_issue1217_session_text import _save

    env.builder = OntologyBuilder(env.graph, env.docs, env.sql, env.vec)
    for key in SESSIONS:
        _save(env, key, f"{key}의 본문")
    _found_nodes(env, *SESSIONS, *(f"{key}#text" for key in SESSIONS))
    return env


@needs_fts
@pytest.mark.parametrize("limit", [1, 3, 10, 25])
def test_the_first_texts_of_the_model_are_the_answer_without_it(sessions, limit):
    """기록과 본문이 접히지 않고 따로 있어도, 넓힌 창이 앞의 ``limit``개를 바꾸지 않는다."""
    env = sessions

    def ask() -> list[tuple[str, str]]:
        return [(r.node_id, r.text) for r in env.hybrid.query("질의", pack_ids=[PACK], limit=limit)]

    plain, model = ask(), _Model()
    env.hybrid._rerank_server = model
    assert ask() == plain
    [(_question, texts)] = model.asked
    # 답은 노드의 시각을 metadata로 옮기고, 모델의 글에는 남긴다(#1295).
    env.monkeypatch.setattr("opencrab.ontology.result_text.dates", lambda _props: {})
    env.hybrid._rerank_server = None
    assert texts[:limit] == [text for _node, text in ask()]
    if limit == 1:  # s1의 자리에 본문이 들었으므로 그 본문은 다시 나가지 않는다.
        assert plain[0][0] == "s1#text" and sum("s1의 본문" in text for text in texts) == 1 and len(texts) == 6


@needs_fts
@pytest.mark.parametrize("limit", [1, 3, 5, 10, 25])
def test_the_model_reads_the_text_of_each_session_once(sessions, limit):
    """기록과 본문이 따로 순위에 들어도 한 자리다. 모델은 제목이 아니라 본문으로 차례를 정한다."""
    sessions.hybrid._rerank_server = model = _Model(lambda text: 1.0 if "s4의 본문" in text else 0.0)
    got = sessions.hybrid.query("질의", pack_ids=[PACK], limit=limit)
    ids = [r.node_id for r in got]
    [(_question, texts)] = model.asked
    assert [text.split("의")[0] for text in texts] == SESSIONS
    assert len(set(ids)) == len(ids) == min(limit, 6) and ids[0] == "s1#text"
    assert limit == 1 or ids[1] == "s4#text"
    assert all(r.relevance == (r.node_id == "s4#text") for r in got)
    assert all(each["score"] for r in got for each in r.metadata["folded_duplicates"]["versions"])


@needs_fts
def test_a_pack_that_becomes_private_while_the_model_reads_is_not_in_the_answer(tmp_path, monkeypatch):
    """글은 이미 서버로 나갔다. 답은 남은 범위로 다시 만든다(#826)."""
    from tests.test_query_scope_withdrawal import ReaderEnv

    e = ReaderEnv(tmp_path / "w", monkeypatch)
    try:
        for pack, word in ((PACK, "kept"), (OTHER, "gone")):
            e.seed_source(f"src:{word}", f"zz-close omega {word}", pack=pack)
        model = _Model()

        def scores(question: str, texts: list[str]) -> list[float]:
            if not model.asked:
                e.withdraw("private")
            return _Model.scores(model, question, texts)

        model.scores = scores
        e.hybrid._rerank_server = model
        got = json.dumps(e.ask("mcp"), ensure_ascii=False)
    finally:
        e.close()
    first, second = ("".join(texts) for _question, texts in model.asked)
    assert "gone" in first and "gone" not in second and "kept" in got and "gone" not in got and OTHER not in got


@needs_fts
def test_the_answer_after_a_failure_reads_no_node_again(env):
    """모델이 답하지 못하는 사이에 그래프도 멈추면, 앞에서 읽은 글로 답한다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder

    with principal_scope(env.principal):
        for n in range(3):
            OntologyBuilder(env.graph, env.docs, env.sql, env.vec).add_node(
                "concept", "Concept", f"c{n}", {"name": f"개념 {n}"}, pack_id=PACK)
    _found_nodes(env, "c0", "c1", "c2")

    def ask() -> Any:
        return env.hybrid.query("제99조", pack_ids=[PACK], limit=3)

    plain, read = ask(), env.graph.get_node_by_id_scoped
    assert all("개념" in r.text for r in plain) and len(plain.warnings) == 1
    seen: set[str] = set()

    def once(node_id: str, *args: Any, **kw: Any) -> Any:
        if node_id in seen:
            raise OSError("closed")
        seen.add(node_id)
        return read(node_id, *args, **kw)

    env.graph.get_node_by_id_scoped = once
    env.hybrid._rerank_server = model = _Model()
    model.fails = True
    got = ask()
    assert len(model.asked) == 1 and got.results == plain.results
    assert sorted(got.warnings) == sorted([*plain.warnings, _MODEL_FAILED])


@needs_fts
def test_an_edge_is_given_only_between_results_of_the_answer(env):
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder
    from tests.test_query_text_1068 import _only

    builder = OntologyBuilder(env.graph, env.docs, env.sql, env.vec)
    with principal_scope(env.principal):
        for n, mark in enumerate(("zz-near", "zz-close", "zz-mid")):
            builder.add_node("concept", "Concept", f"c{n}", {"name": f"{mark} 개념 {n}"}, pack_id=PACK)
        builder.add_edge("concept", "c0", "related_to", "concept", "c2", {}, pack_id=PACK)
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "c0", "c1", "c2"))
    env.monkeypatch.setattr(env.hybrid, "_graph_expand", lambda *a, **k: [])

    def ask(first: str, second: str) -> dict[str, Any]:
        env.hybrid._rerank_server = _Model(lambda text: 2.0 * (f"개념 {first}" in text) + (f"개념 {second}" in text))
        out = env.query("zz-near 개념", limit=2, use_bm25=False, use_fts=False)
        return {r["node_id"]: r["graph_context"] for r in out["results"]}

    joined, apart = ask("2", "0"), ask("0", "1")
    assert set(joined) == {"c0", "c2"} and all(joined.values())
    assert apart == {"c0": None, "c1": None}
