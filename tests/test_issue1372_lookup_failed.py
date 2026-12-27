"""결과를 꾸미는 읽기의 실패는 '없음'이 아니다(#1372). 경고 한 줄이 그 수를 알린다."""

import sqlite3

import pytest

from opencrab.ontology.leg_failure import rows_unread
from tests.test_issue1295_record_dates import _evidence, _row
from tests.test_query_text_1068 import _result
from tests.test_query_text_1068 import env as env  # noqa: F401

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5에는 SQLite 3.43 이상이 필요하다.")


def _break(e, store, name, *ids):
    read = getattr(store, name)

    def broken(key, *args, **kw):
        if key in ids:
            raise sqlite3.DatabaseError("disk image is malformed: secret")
        return read(key, *args, **kw)
    e.monkeypatch.setattr(store, name, broken)


def _lookup_lines(answer):
    return [line for line in answer.get("warnings", []) if line.startswith("lookup:")]


def test_an_unread_node_is_not_a_missing_one(env):
    for key in ("one", "two"):
        _evidence(env, key, {"name": f"zz-near {key}"})
    _row(env, "bare", "zz-near 노드가 없는 원문")
    before = env.query("zz-near")
    assert not _lookup_lines(before) and _result(before, "bare")["canonical"]["reason"] == "node_not_found"
    _break(env, env.graph, "get_node_by_id_scoped", "one", "two")
    answer = env.query("zz-near")
    assert [r["node_id"] for r in answer["results"]] == [r["node_id"] for r in before["results"]]
    assert {r["node_id"]: r["canonical"].get("reason") for r in answer["results"]} == {
        "one": "lookup_failed", "two": "lookup_failed", "bare": "node_not_found"}
    assert _lookup_lines(answer) == [rows_unread(2)] and "secret" not in str(answer)


def test_the_node_and_the_row_of_one_id_count_once(env):
    """노드와 원문을 읽다가 실패하면 ``canonical``이 없는 입구에도 줄이 하나 있다."""
    _evidence(env, "leaf", {"name": "zz-near 제목"})
    _row(env, "leaf", "본문", speaker="가람")
    env.monkeypatch.setattr(env.vec, "query", lambda **kw: [])
    _break(env, env.graph, "get_node_by_id_scoped", "leaf")
    _break(env, env.docs, "get_source_scoped_exact", "leaf")
    env.monkeypatch.setattr(env.docs, "get_sources_scoped_exact", lambda *_args: (_ for _ in ()).throw(sqlite3.DatabaseError()))
    for options in ({}, {"include_canonical_ids": False}):
        answer = env.query("zz-near 제목", use_fts=False, **options)
        assert _result(answer, "leaf") and _lookup_lines(answer) == [rows_unread(1)]


def test_a_document_that_only_the_entry_reads_is_told(env):
    """질의는 문서의 노드를 읽지 않는다. ``canonical``을 붙이는 입구의 실패도 같은 줄에 센다."""
    _evidence(env, "leaf", {"name": "zz-near 제목", "document_id": "book"})
    _evidence(env, "book", {"name": "책"})
    assert _result(env.query("제목", use_fts=False), "leaf")["canonical"]["document_id"] == "book"
    env.monkeypatch.setattr(env.vec, "query", lambda real=env.vec.query, **kw: [h for h in real(**kw) if h["id"] == "leaf"])
    _break(env, env.graph, "get_node_by_id_scoped", "book")
    answer = env.query("zz-near 제목")
    assert _result(answer, "leaf")["canonical"]["document_id"] is None and _lookup_lines(answer) == [rows_unread(1)]


def test_a_node_of_an_unreadable_pack_looks_absent(env):
    """읽을 수 없는 팩의 노드가 있다는 것을 알리지 않는다. 없는 노드와 답이 같다."""
    from opencrab.services.canonical_ids import enrich

    _evidence(env, "hidden", {"name": "제목"})
    answers = []
    for key in ("hidden", "ghost"):
        failed = set()
        [item] = enrich(env.graph, [{"node_id": key}], pack_ids=["another"], failed=failed)
        assert not failed and item["canonical"].pop("requested_node_id") == key
        answers.append(item["canonical"])
    assert answers[0] == answers[1] == {"resolved": False, "reason": "node_not_found"}
