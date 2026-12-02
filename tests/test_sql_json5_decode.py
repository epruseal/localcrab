"""#763: 키워드 검색은 메타데이터를 읽지 못한 행만 빼고 나머지 결과를 낸다.

SQLite 3.45 이상에서 SQL 선별(`json_valid_expr`)은 JSON5 텍스트도 정상 행으로
고른다. 검색은 고른 행의 메타데이터를 표준 `json.loads`로 읽으므로 그런 행
하나가 예외를 내고 키워드 검색 전체가 멈췄다. 이 파일은 읽지 못한 행만 결과에서
빠지고, 뺀 건수가 경고로 남고, 나머지 행은 그대로 나오는지를 건다.
"""
from __future__ import annotations

import json
import logging
import sys
import types

import pytest

from opencrab.stores import local_sql_doc_store
from opencrab.stores._sql_dialect import sqlite_json5_valid_supported
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

pytestmark = pytest.mark.skipif(
    not sqlite_json5_valid_supported(),
    reason="this SQLite build does not accept JSON5, so SQL never selects a JSON5 row",
)

_OK_META = {"pack_id": "packA", "space": "s1", "node_id": "n-ok"}
# SQLite는 고르지만 표준 json.loads는 읽지 못하는 두 형태다. 작은따옴표와 끝
# 쉼표의 JSON5는 ValueError를 낸다. 정수 자릿수 한도(4300자리)를 넘는 정수도
# ValueError를 낸다. SQLite가 받는 깊이의 중첩 배열은 보통 깊이의 호출 스택에서
# RecursionError를 내지 않으므로 이 목록에 넣지 않는다.
_UNREADABLE_META = {
    "j5-0": "{pack_id:'packA',space:'s1',node_id:'n-j5',}",
    "big-0": '{"pack_id":"packA","space":"s1","v":' + "1" * 4301 + "}",
}


def _warnings(caplog, needle: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and needle in r.getMessage()]


def _set_raw_metadata(store: LocalSQLDocStore, source_id: str, raw: str) -> None:
    store._conn.execute("UPDATE doc_sources SET metadata=? WHERE source_id=?", (raw, source_id))
    store._conn.commit()


@pytest.fixture(autouse=True)
def _default_int_digit_limit():
    # big-0 행은 파이썬 기본 정수 자릿수 한도에 기댄다. PYTHONINTMAXSTRDIGITS가
    # 다른 값이어도 같은 결과가 나오도록 한도를 기본값으로 고정하고 복원한다.
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(previous)


@pytest.fixture()
def doc_store(tmp_path):
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    store.upsert_source("ok-0", "keyword alpha", dict(_OK_META))
    for sid, raw in _UNREADABLE_META.items():
        store.upsert_source(sid, f"keyword {sid}", {"pack_id": "packA", "space": "s1"})
        _set_raw_metadata(store, sid, raw)
    yield store
    store.close()


def test_sqlite_selects_every_unreadable_fixture_row(doc_store):
    # 시험의 전제: 디코드에 실패하는 픽스처 행 모두가 SQL 선별을 통과하고 파이썬 디코드는 실패한다.
    pack_expr = doc_store._dialect.json_truthy_text("metadata", "pack_id")
    for sid, raw in _UNREADABLE_META.items():
        row = doc_store._conn.execute(
            f"SELECT {pack_expr} FROM doc_sources WHERE source_id=?", (sid,)).fetchone()
        assert row[0] == "packA", sid
        with pytest.raises((ValueError, RecursionError)):
            json.loads(raw)


@pytest.mark.parametrize("spaces", [None, ["s1"]])
def test_keyword_search_skips_unreadable_rows_and_returns_the_rest(doc_store, caplog, spaces):
    with caplog.at_level(logging.WARNING):
        hits = doc_store.keyword_search("keyword", pack_ids=["packA"], limit=20, spaces=spaces)

    assert [hit["source_id"] for hit in hits] == ["ok-0"]
    assert hits[0]["metadata"] == _OK_META
    assert hits[0]["node_id"] == "n-ok"
    msgs = _warnings(caplog, "reason=metadata_unreadable")
    assert len(msgs) == 1 and "skipped=2" in msgs[0], msgs


@pytest.mark.parametrize("spaces", [None, ["s1"]])
def test_keyword_search_per_pack_skips_unreadable_rows_and_returns_the_rest(
        doc_store, caplog, spaces):
    with caplog.at_level(logging.WARNING):
        out = doc_store.keyword_search_per_pack(
            "keyword", pack_ids=["packA"], per_pack_limit=20, spaces=spaces)

    assert list(out) == ["packA"]
    assert [hit["source_id"] for hit in out["packA"]] == ["ok-0"]
    assert out["packA"][0]["metadata"] == _OK_META
    msgs = _warnings(caplog, "reason=metadata_unreadable")
    assert len(msgs) == 1 and "skipped=2" in msgs[0], msgs


def test_keyword_search_per_pack_drops_a_pack_whose_only_hit_is_unreadable(doc_store):
    doc_store.upsert_source("other-0", "keyword gamma", {"pack_id": "packB", "space": "s1"})
    _set_raw_metadata(doc_store, "other-0", "{pack_id:'packB',space:'s1',}")

    out = doc_store.keyword_search_per_pack(
        "keyword", pack_ids=["packA", "packB"], per_pack_limit=20)

    assert sorted(out) == ["packA"]


def test_keyword_search_without_unreadable_rows_logs_nothing(tmp_path, caplog):
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    store.upsert_source("ok-0", "keyword alpha", dict(_OK_META))
    try:
        with caplog.at_level(logging.WARNING):
            hits = store.keyword_search("keyword", pack_ids=["packA"], limit=20)
            per_pack = store.keyword_search_per_pack(
                "keyword", pack_ids=["packA"], per_pack_limit=20)
    finally:
        store.close()
    assert [hit["metadata"] for hit in hits] == [_OK_META]
    assert [hit["metadata"] for hit in per_pack["packA"]] == [_OK_META]
    assert _warnings(caplog, "reason=metadata_unreadable") == []


def test_keyword_search_skips_a_row_whose_decode_overflows_the_stack(
        tmp_path, caplog, monkeypatch):
    # SQLite가 받는 깊이에서 json.loads는 보통 스택에서 RecursionError를 내지 않는다.
    # 깊은 호출 스택에서 나는 경우를 대역 디코더로 만든다.
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    store.upsert_source("ok-0", "keyword alpha", dict(_OK_META))
    store.upsert_source("deep-0", "keyword deep", {"pack_id": "packA", "node_id": "n-deep"})

    def loads(raw):
        if "n-deep" in raw:
            raise RecursionError("maximum recursion depth exceeded")
        return json.loads(raw)

    monkeypatch.setattr(local_sql_doc_store, "json", types.SimpleNamespace(loads=loads))
    try:
        with caplog.at_level(logging.WARNING):
            hits = store.keyword_search("keyword", pack_ids=["packA"], limit=20)
            per_pack = store.keyword_search_per_pack(
                "keyword", pack_ids=["packA"], per_pack_limit=20)
    finally:
        store.close()
    assert [hit["source_id"] for hit in hits] == ["ok-0"]
    assert [hit["source_id"] for hit in per_pack["packA"]] == ["ok-0"]
    msgs = _warnings(caplog, "reason=metadata_unreadable")
    assert len(msgs) == 2 and all("skipped=1" in m for m in msgs), msgs
