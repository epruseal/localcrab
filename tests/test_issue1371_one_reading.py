"""원문이나 노드를 고쳐 쓰는 사이에 물어도 결과 하나는 한 때의 글, 날짜, 쪽만 보인다(#1371)."""

import json
import sqlite3
from collections import Counter

import pytest

from opencrab.ontology import query as query_mod
from opencrab.ontology.leg_failure import rows_unread
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1295_record_dates import _evidence, _row
from tests.test_query_text_1068 import _edge, _node, _only, _result
from tests.test_query_text_1068 import env as env  # noqa: F401

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5에는 SQLite 3.43 이상이 필요하다.")

OLD, NEW = "zz-near 요금은 9000원이다.", "zz-near 요금은 12000원이다."
FIRST = {"issued": "2024-01-01", "page": 3}
LAST = {"issued": "2025-01-01", "page": 7}


def _while_the_question_waits(e, write):
    """낱말 검색 뒤, 벡터 검색 앞에 한 번 쓴다. 쓴 뒤에 받은 목록이 빈다."""
    real, waiting = e.vec.query, [write]

    def query(**kw):
        if waiting:
            waiting[0]()
            waiting.clear()
        return real(**kw)
    e.monkeypatch.setattr(e.vec, "query", query)
    return waiting


def _told(result):
    return {key: result.get(key) for key in ("node_id", "text", "metadata", "canonical", "truncation")}


def _reads(e, name="get_node_by_id_scoped", store=None):
    store, count = store or e.graph, Counter()
    real = getattr(store, name)

    def read(key, *args, **kw):
        count[key] += 1
        return real(key, *args, **kw)
    e.monkeypatch.setattr(store, name, read)
    return count


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("new", [NEW, OLD + " 새해부터 12000원이다."])
def test_a_write_between_the_searches_gives_the_new_row(env, new, rerank):
    _row(env, "fee", OLD, note="옛 이름", **FIRST)
    reads = _reads(env, "get_source_scoped_exact", env.docs)
    _while_the_question_waits(env, lambda: _row(env, "fee", new, **LAST))
    during = _result(env.query("zz-near 요금", use_rerank=rerank), "fee")
    assert reads["fee"] == 1
    after = _result(env.query("zz-near 요금", use_rerank=rerank), "fee")
    assert _told(during) == _told(after)
    assert during["text"] == new and during["metadata"]["page"] == 7 and "note" not in during["metadata"]


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("fts", [True, False])
def test_an_old_vector_shows_the_stored_row(env, fts, rerank):
    """벡터 쓰기만 실패한 행이다(#1358). 저장된 행의 글과 위치자가 나온다."""
    _row(env, "fee", OLD, **FIRST)
    env.monkeypatch.setattr(env.vec, "upsert_texts", lambda *args, **kw: None)
    _row(env, "fee", NEW, **LAST)
    r = _result(env.query("zz-near 요금", use_fts=fts, use_rerank=rerank), "fee")
    assert r["text"] == NEW and r["metadata"]["issued"] == "2025-01-01"


def test_a_row_that_left_the_space_is_no_hit_and_no_start_of_the_graph(env):
    _evidence(env, "fee", {"name": "표지"})
    _node(env, "next", {"name": "이웃"}, "concept", "Concept")
    _edge(env, "evidence", "fee", "mentions", "concept", "next")
    _row(env, "fee#1", OLD, node_id="fee", space="evidence")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "fee#1"))
    options = {"spaces": ["evidence"], "use_bm25": False, "use_rerank": False}
    before = {r["node_id"] for r in env.query("zz-near", **options)["results"]}
    _while_the_question_waits(env, lambda: _row(env, "fee#1", NEW, node_id="fee", space="concept"))
    env.monkeypatch.setattr(env.hybrid, "_graph_expand", lambda ids, *args, **kw: seen.extend(ids) or [])
    seen: list[str] = []
    assert before == {"fee"} and not env.query("zz-near", **options)["results"] and not seen


def test_a_deleted_row_stays_as_it_was_found(env):
    """저장된 행이 없으면 바꿀 것이 없다. 위치자만 없다."""
    _row(env, "fee", OLD, **FIRST)

    def delete():
        with shared_write_unit(env.sql):
            env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
            env.shared._uow.requested_pack = PACK
            env.docs.delete_sources_with_state(["fee"])
    waiting = _while_the_question_waits(env, delete)
    r = _result(env.query("zz-near 요금"), "fee")
    assert not waiting and env.docs.get_source("fee") is None
    assert r["text"] == OLD and r["metadata"]["page"] == 3


def test_the_id_of_the_result_does_not_follow_the_new_row(env):
    """그래프와 다른 검색은 이미 앞에서 정한 id를 쓴다. 고친 행이 가리키는 노드는 다음 질의에서 바뀐다."""
    _row(env, "fee", OLD, node_id="first")
    _while_the_question_waits(env, lambda: _row(env, "fee", NEW, node_id="second"))
    env.monkeypatch.setattr(env.vec, "query", lambda real=env.vec.query, **kw: real(**kw) and [])
    [r] = env.query("zz-near 요금")["results"]
    assert (r["node_id"], r["metadata"]["node_id"], r["text"]) == ("first", "first", NEW)


@pytest.mark.parametrize("given", [False, True])
def test_a_question_about_a_time_keeps_what_the_searches_found(tmp_path, monkeypatch, given):
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        _row(e, "fee", OLD, **FIRST)
        _while_the_question_waits(e, lambda: _row(e, "fee", NEW, **LAST))
        e.monkeypatch.setattr(e.vec, "query", lambda real=e.vec.query, **kw: real(**kw) and [])
        found = e.query("zz-near 요금", **({"valid_at": "2026-01-01T00:00:00+00:00"} if given else {}))
        r = _result(found, "fee")
        assert (r["text"], r["metadata"]["page"]) == ((OLD, 3) if given else (NEW, 7))
    finally:
        e.close()


# ───────────────────── 원문과 id가 같은 노드 ─────────────────────


def _both(e, text, title, **meta):
    """노드와 원문을 처음 쓰거나, 적재기처럼 고쳐 쓴다."""
    old = e.graph.get_node_by_id("fee")
    if old is None:
        _evidence(e, "fee", {"text": text, "title": title})
    else:
        with shared_write_unit(e.sql):
            e.shared.validate_pack_writes({PACK: e.shared.pack_incarnation(PACK)})
            e.shared._uow.requested_pack = PACK
            digest = e.graph.get_node_digest("fee", node_type="TextUnit")
            e.graph.update_node("fee", digest, "TextUnit", {"text": text, "title": title, "pack_id": PACK}, "evidence")
    _row(e, "fee", text, **meta)


@pytest.mark.parametrize("model", [False, True])
def test_the_old_text_of_the_node_does_not_come_back(env, model):
    _both(env, OLD, "안내 1판", **FIRST)
    sent = []
    if model:
        class Model:
            def scores(self, question, texts):
                sent.append(list(texts))
                return [1.0] * len(texts)
        env.hybrid._rerank_server = Model()
    waiting = _while_the_question_waits(env, lambda: _both(env, NEW, "안내 2판", **LAST))
    during = _result(env.query("zz-near 요금"), "fee")
    assert not waiting
    after = _result(env.query("zz-near 요금"), "fee")
    assert _told(during) == _told(after) and "9000" not in json.dumps(during, ensure_ascii=False)
    assert {"안내 2판"} <= set(during["text"].splitlines())
    assert not model or (sent[0] == sent[1] and "9000" not in str(sent))


@pytest.mark.parametrize("model", [False, True])
def test_a_node_that_says_another_thing_stays_and_costs_one_read(env, model):
    """쓰기가 없으면 답이 같다. 답에 든 노드는 관계를 붙일 때도 읽으므로 읽는 수가 그대로이고, 모델만 읽은 것은 하나 는다."""
    _evidence(env, "same", {"text": "zz-near 같은 글이다."})
    _row(env, "same", "zz-near 같은 글이다.")
    for key in ("part", "piece"):
        _evidence(env, key, {"text": f"발췌한 글 {key}", "name": f"zz-near 제목 {key}"})
        _row(env, key, f"zz-near 온 글 {key}")
    if model:
        class Model:
            def scores(self, question, texts):
                return [1.0] * len(texts)
        env.hybrid._rerank_server = Model()
    options = {"include_canonical_ids": False, "limit": 1 if model else 5}
    counts, answers = [], []
    for patched in (True, False):
        with env.monkeypatch.context() as patch:
            if patched:
                patch.setattr(query_mod, "_with_current_node", lambda node_id, parts, read: parts)
            reads = Counter()
            real = env.graph.get_node_by_id_scoped
            patch.setattr(env.graph, "get_node_by_id_scoped", lambda key, *a, **kw: reads.update([key]) or real(key, *a, **kw))
            answers.append(env.query("zz-near", **options))
        counts.append(reads)
    assert answers[0]["results"] == answers[1]["results"]
    shown = answers[1]["results"]
    assert counts[0] == Counter(r["node_id"] for r in shown)
    if model:
        assert len(shown) == 1 and counts[1] == Counter(["part", "piece", *counts[0]]) - Counter(counts[0].keys() & {"part", "piece"})
    else:
        assert counts[1] == Counter(same=1, part=1, piece=1) and "발췌한 글 part" in _result(answers[1], "part")["text"]


@pytest.mark.parametrize("how", ["gone", "failed", "third"])
def test_the_text_goes_when_the_node_cannot_tell(env, how):
    """노드가 없어졌거나 읽지 못하면 옛 글만 뺀다. 고친 노드의 글이 행과 다르면 그것도 뺀다. 실패만 경고에 센다."""
    _both(env, OLD, "안내 1판")
    read = env.graph.get_node_by_id_scoped

    def changed(key, *args, **kw):
        if how == "failed":
            raise sqlite3.DatabaseError("disk")
        found = read(key, *args, **kw)
        return None if how == "gone" else {**found, "text": "zz-near 또 다른 글이다.", "title": "안내 3판"}
    _while_the_question_waits(env, lambda: _row(env, "fee", NEW))
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", changed)
    answer = env.query("zz-near 요금", include_canonical_ids=False)
    lines = _result(answer, "fee")["text"].splitlines()
    assert lines == [NEW, "안내 3판" if how == "third" else "안내 1판"]
    assert [w for w in answer.get("warnings", []) if w.startswith("lookup:")] == ([rows_unread(1)] if how == "failed" else [])
