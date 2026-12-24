"""질의마다 되풀이하던 확인 둘을 한 번으로 줄인다(#1235). 지어낸 자료만 쓴다.

- 팩 범위의 확인은 질의마다 한 번이다. 바르지 않은 id가 하나라도 있으면 전처럼 모두 거부한다.
- 노드 BM25의 정합 점검은 저장소의 판마다 한 번이다. 커밋이 있으면 다시 센다.
"""

from __future__ import annotations

import json
import sqlite3
from collections import UserString

import pytest

from opencrab.ontology.query import HybridQuery
from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import _source_integrity as shared
from opencrab.stores import _sql_doc_base as doc_base
from opencrab.stores._source_integrity import (
    PackScope,
    source_classification,
    validate_source_row_payload,
)
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_env import PACK
from tests.test_issue1149_evidence_parts import _ask, _evidence, _pack, world  # noqa: F401
from tests.test_node_bm25_index import _gold_key, _hybrid, _raw, _remove_gold_entry, _store

SQLITE = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                            reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
BAD = {"text": "pack", "bytes": b"pack", "mapping": {"pack": 1}, "none": None, "number": 7, "empty": [],
       "not a string": ["pack", 7], "broken text": ["pack", "\ud800"], "unhashable": ["pack", ["pack"]],
       "equal to an id": ["pack", UserString("pack")]}


# -- 1. 팩 범위 --------------------------------------------------------------------------


def _row(text="본문", pack="pack"):
    row = {"source_id": "s1", "text": text, "metadata": {"pack_id": pack}}
    row["_source_classification"] = source_classification(
        "s1", text, pack, None, helper_present=False, legacy_complete=True)
    return row


@pytest.mark.parametrize("packs", BAD.values(), ids=BAD)
def test_one_bad_id_refuses_the_whole_scope(tmp_path, packs):
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    store.upsert_source("s1", "본문", {"pack_id": "pack"})
    assert PackScope(packs) == frozenset()
    assert store.get_source_scoped_exact("s1", packs) is None
    assert validate_source_row_payload(_row(), permitted_packs=packs, expected_source_id="s1") is None
    # 대조: 바른 범위는 같은 행을 준다.
    assert store.get_source_scoped_exact("s1", ["pack"])["text"] == "본문"
    assert validate_source_row_payload(_row(), permitted_packs=["pack"], expected_source_id="s1")[0] == "s1"


def test_a_checked_scope_passes_as_it_is_and_a_part_of_it_is_checked_again():
    scope = PackScope({"a", "b"})
    assert PackScope(scope) is scope
    assert type(scope & {"a"}) is frozenset and type(scope | {7}) is frozenset
    assert PackScope(scope | {7}) == frozenset()


@pytest.mark.parametrize("source_id", [None, 7, "\ud800", "other"])
def test_a_wrong_source_id_proves_nothing(source_id):
    row = {**_row(), "source_id": source_id}
    row["_source_classification"] = {**row["_source_classification"], "source_id": source_id}
    expected = "s1" if source_id == "other" else source_id
    assert validate_source_row_payload(row, permitted_packs=["pack"], expected_source_id=expected) is None


def test_a_text_that_is_not_a_utf8_string_proves_nothing():
    body = UserString("본문")
    assert validate_source_row_payload(_row(), permitted_packs=["pack"], expected_source_id="s1", expected_text=body) is None
    row = _row(text="\ud800")
    row["_source_classification"].update(complete=True, text_digest=None)
    for more in ({}, {"expected_text": "\ud800"}):
        assert validate_source_row_payload(row, permitted_packs=["pack"], expected_source_id="s1", **more) is None


@pytest.mark.parametrize(("metadata", "found"), [
    ('{"pack_id": "in"}', True),
    ('{"pack_id": "out"}', False),
    ("{}", False),
    ('{"pack_id": null}', False),
    ('{"pack_id": 7}', False),
    ('{"pack_id": ["in"]}', False),
    ('{"pack_id": {"in": 1}}', False),
    ('{"source": "in"}', False),
    ('["in"]', False),
    ("", False),
    ("not json", False),
    ('{pack_id: "in"}', False),
    ('{"pack_id": "in", "x": NaN}', False),
    ('{"pack_id": "out", "pack_id": "in"}', False),
    ('{"pack_id": "in", "pack_id": "out"}', False),
    ('{"pack_id\\u0000": "in", "pack_id": "out"}', False),
    ('{"pack_id\\u0000": "out", "pack_id": "in"}', None),  # SQLite의 판에 따라 두 해석이 다르다.
])
def test_the_store_gives_only_a_row_of_the_scope(tmp_path, metadata, found):
    """SQL과 파이썬이 모두 범위 안이라고 읽은 행만 나간다."""
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    store.upsert_source("s1", "본문", {"pack_id": "in"})
    path = str(tmp_path / "docs.db")
    # JSON 식의 색인은 깨진 값의 쓰기를 막는다. 색인이 없던 때의 행을 만들려고 지운다.
    for (name,) in _raw_rows(path, "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='doc_sources' AND sql <> ''"):
        _raw(path, f"DROP INDEX {name}")
    _raw(path, "UPDATE doc_sources SET metadata=?", (metadata,))
    row = store.get_source_scoped_exact("s1", ["in", "more"])
    if found is None:
        found = _raw_rows(path, "SELECT json_extract(metadata, '$.pack_id') FROM doc_sources") == [("in",)]
    assert (row is not None) is found
    if found:
        assert row["metadata"] == json.loads(metadata) and row["_source_classification"]["complete"]


def test_the_text_of_a_row_outside_the_scope_is_not_read(tmp_path):
    """범위 밖의 행은 글이 깨져 있어도 오류 없이 없는 행이다. 오류 글에 그 행의 글이 실리지 않는다."""
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    store.upsert_source("s1", "본문", {"pack_id": "out"})
    _raw(str(tmp_path / "docs.db"), "UPDATE doc_sources SET text=CAST(x'61ff62' AS TEXT)")
    assert store.get_source_scoped_exact("s1", ["in"]) is None
    with pytest.raises(sqlite3.OperationalError):  # 대조: 범위 안이면 읽는다.
        store.get_source_scoped_exact("s1", ["out"])


def test_the_rows_of_one_scope_share_one_bind_value(tmp_path, monkeypatch):
    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    for i in range(3):
        store.upsert_source(f"s{i}", "본문", {"pack_id": f"pack-{i}"})
    made, real = [], doc_base._json_str_in
    encode = real(store._dialect, "s.metadata", "pack_id", ":x")[1]

    def counted(ids):
        made.append(list(ids))
        return encode(ids)

    monkeypatch.setattr(doc_base, "_json_str_in", lambda *args, **kw: (real(*args, **kw)[0], counted))
    scope = PackScope({"pack-1", "pack-0"})
    found = [store.get_source_scoped_exact(f"s{i}", scope) for i in range(3)]
    assert [row and row["source_id"] for row in found] == ["s0", "s1", None]
    assert made == [["pack-0", "pack-1"]]
    assert store.get_source_scoped_exact("s2", PackScope({"pack-2"}))["source_id"] == "s2"
    assert made[1:] == [["pack-2"]]


@pytest.mark.parametrize("more", [0, 60])
def test_a_query_checks_each_pack_id_once(world, tmp_path, monkeypatch, more):  # noqa: F811
    world.load(_pack(tmp_path))
    packs = [PACK, *(f"extra-{i}" for i in range(more))]
    strict, checked, scopes = shared._strict_utf8, [], []
    read = world.dep.docs.get_source_scoped_exact
    query = HybridQuery.query
    monkeypatch.setattr(HybridQuery, "query", lambda self, question, **options: query(
        self, question, **{**options, "pack_ids": packs, "full_scope": set(packs)}))
    monkeypatch.setattr(shared, "_strict_utf8", lambda value: checked.append(value) or strict(value))
    monkeypatch.setattr(world.dep.docs, "get_source_scoped_exact", lambda key, ids: scopes.append(ids) or read(key, ids))
    results = _ask(world, "source")
    assert len(_evidence(results)) == 5 <= len(scopes)
    assert all(ids is scopes[0] for ids in scopes) and scopes[0] == set(packs)
    assert sorted(value for value in checked if value in packs) == sorted(packs)


# -- 2. 정합 점검 ------------------------------------------------------------------------


COUNTS = (f"SELECT COUNT(*) FROM {nbm.DOCS}", f"SELECT COUNT(*) FROM {nbm.FTS}_docsize",
          "SELECT COUNT(*) FROM doc_nodes")


@pytest.fixture
def searched(tmp_path, monkeypatch):
    """(저장소, 검색 한 번이 보낸 세 표의 행 수 문장을 세는 함수)."""
    monkeypatch.delenv(cmod.SWITCH, raising=False)
    store = _store(tmp_path)
    for i in range(6):
        store.upsert_node_doc("evidence", "Note", f"d{i}", {"text": f"alpha beta{i}", "pack_id": "a"})
    seen: list[str] = []
    store._fts_read_conn().set_trace_callback(seen.append)

    def counts(question="alpha"):
        seen.clear()
        hits, _ = store.node_bm25_search(question, pack_ids=["a"], limit=10)
        assert hits
        return [sum(sql.strip() == count for sql in seen) for count in COUNTS]

    yield store, counts
    store.close()


ONCE, NONE = [1, 1, 1], [0, 0, 0]


@SQLITE
def test_the_second_search_of_a_version_counts_no_rows(searched):
    store, counts = searched
    assert [counts(), counts(), counts("beta1")] == [ONCE, NONE, NONE]


@SQLITE
@pytest.mark.parametrize("writer", ["store", "read", "other"])
def test_the_first_search_after_a_commit_counts_again(searched, tmp_path, writer):
    store, counts = searched
    assert [counts(), counts()] == [ONCE, NONE]
    sql = "UPDATE doc_nodes SET updated_at='2027' WHERE node_id='d0'"
    if writer == "other":
        _raw(str(tmp_path / "doc.db"), sql)
    else:
        conn = store._conn if writer == "store" else store._fts_read_conn()
        conn.execute(sql)
        conn.commit()
    assert [counts(), counts()] == [ONCE, NONE]


@SQLITE
def test_without_a_session_every_search_counts(searched, monkeypatch):
    store, counts = searched
    assert [counts(), counts()] == [ONCE, NONE]
    monkeypatch.setattr(cmod.Scope, "open", lambda self: None)  # 토큰이 스냅숏과 다른 때와 같다.
    assert [counts(), counts()] == [ONCE, ONCE]


@SQLITE
def test_a_fault_is_not_kept(searched, tmp_path):
    """손상된 판은 늘 다시 세어 경고하고, 고친 뒤에는 답한다."""
    store, counts = searched
    path = str(tmp_path / "doc.db")
    store.upsert_node_doc("evidence", "Note", "gold", {"text": "alpha omega", "pack_id": "a"})
    assert counts() == ONCE
    key = _gold_key(path)
    saved = _raw_rows(path, f"SELECT * FROM {nbm.DOCS} WHERE doc_key=?", key)
    _raw(path, f"DELETE FROM {nbm.DOCS} WHERE doc_key=?", (key,))
    for _ in range(3):
        with pytest.raises(nbm.IndexIntegrityError, match="index rows"):
            counts()
    _raw(path, f"INSERT INTO {nbm.DOCS} VALUES ({','.join('?' * len(saved[0]))})", saved[0])
    assert [counts(), counts()] == [ONCE, NONE]


def _raw_rows(path, sql, *params):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@SQLITE
def test_a_damage_after_many_reused_passes_is_reported(tmp_path, monkeypatch):
    monkeypatch.delenv(cmod.SWITCH, raising=False)
    store = _store(tmp_path)
    store.upsert_node_doc("evidence", "Note", "gold", {"text": "alpha omega", "pack_id": "a"})
    store.upsert_node_doc("evidence", "Note", "d1", {"text": "alpha", "pack_id": "a"})
    hq = _hybrid(store)
    for _ in range(3):
        hits, warnings = hq._bm25_search_with_warnings("alpha omega", None, 10, pack_ids=["a"])
        assert hits[0]["node_id"] == "gold" and warnings == []
    _remove_gold_entry(str(tmp_path / "doc.db"))
    assert hq._bm25_search_with_warnings("alpha omega", None, 10, pack_ids=["a"]) == ([], [nbm.UNAVAILABLE_WARNING])
    hq.shutdown_bm25()


def test_a_pass_belongs_to_one_version():
    cache = cmod.PostingCache()
    old = cache.open_session("t1", 1)
    assert not old.serving_ok()
    old.serving_passed()
    assert old.serving_ok() and cache.open_session("t1", 2).serving_ok()
    new = cache.open_session("t2", 3)
    assert not new.serving_ok() and not old.serving_ok()
    old.serving_passed()  # 옛 스냅숏의 통과를 새 판에 적지 않는다.
    assert not new.serving_ok()
    new.serving_passed()
    assert new.serving_ok() and not old.serving_ok()
