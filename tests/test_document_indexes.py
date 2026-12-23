"""#975, #1056: 팩 하나의 문서 조회와 사용자 하나의 집계가 선택 색인을 쓴다.

색인은 접근 경로만 바꾼다. 실행 계획은 제품이 실제로 실행한 문장을 잡아 확인하고, 색인이 있을 때와 없을 때의
답을 같은 자료에서 비교한다. 있는 저장소의 색인은 운영자의 명령만 만들고 지운다.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from apps.api import main as api
from opencrab.auth import Principal
from opencrab.pack import load as pack_load
from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA, DOCUMENT_INDEXES
from opencrab.stores._sqlite_base import optional_index_names
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._document_indexes import CREATE, NAMES, drop_document_indexes, present
from tests.test_factory_single_file import (
    _close_all,
    _make_four,
    _single_settings,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _isolate_single_registry,  # noqa: F401  (autouse 고정물이다)
)
from tests.test_issue948_rest_source_write_status import _rest
from tests.test_issue960_usage_counts import pg_store as pg_store  # noqa: PLC0414  (고정물이다)
from tests.test_issue1033_incoming_edge_index import _bytes_read, _in_file
from tests.test_issue1033_incoming_edge_index import root as root  # noqa: PLC0414  (고정물이다)
from tests.test_store_bootstrap_lock_timeout_578 import _Holder

PACK_NAMES, USER_NAMES = NAMES[:3], NAMES[3:]
GUIDE = Path(__file__).parent.parent / "docs" / "migrations.md"
SQL_JSON5 = sqlite3.sqlite_version_info >= (3, 45)


@pytest.fixture
def docs(tmp_path):
    store = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    yield store
    store.close()


# 태그 하나에 들어갈 수 있는 JSON 값. 파일을 밖에서 고친 행까지 넣는다.
_VALUES = ['"p"', '"q"', '"5"', "5", "5.0", "true", '"True"', "false", "null", "0", '""', '["p"]', '{"x": "p"}',
           '"1.5"', "1.5", "1e400", '"[\\"p\\"]"', "9007199254740993", '"가"']
_ASKED = ["p", "q", "5", "5.0", "True", "1.5", "1", '["p"]', "9007199254740993", "가", "0", "false", ""]


def _odd_rows(store, *, broken: bool = False, json5: bool = SQL_JSON5) -> None:
    conn = store._conn
    metas = [f'{{"pack_id": {value}}}' for value in _VALUES]
    metas += [f'{{"source": {value}}}' for value in _VALUES]
    metas += [f'{{"pack_id": {value}, "source": "p"}}' for value in ("null", '""', "0", '"q"', "7", '["q"]')]
    metas += [f'{{"KEY": {value}, "pack_id": "bg"}}' for value in _VALUES]
    metas += ["{}", "[]", '"p"', '{"pack_id": "p", "pack_id": "q"}', '{"KEY": "q", "KEY": "p"}']
    if json5:
        metas += ["{pack_id: 'p'}", "{KEY: 'p',}"]
    if broken:
        metas += ["{bad", '{"pack_id": "p"', '{"KEY": "p"']
    for i, raw in enumerate(metas):
        # 노드 문서에는 원문의 ``user_id``가 없고 원문에는 ``owner_id``가 없다. 서로의 열을 보지 않는지도 본다.
        conn.execute("INSERT INTO doc_nodes VALUES (?, ?, 'T', ?, ?)",
                     ("s" if i % 2 else "r", f"n{i}", raw.replace("KEY", "owner_id"), f"2026-{i // 3:03}"))
        conn.execute("INSERT INTO doc_sources VALUES (?, 't', ?, ?)",
                     (f"c{i}", raw.replace("KEY", "user_id"), f"2026-{i // 3:03}"))
    # 같은 시각의 기록 여럿. 종류와 id의 순서가 서로 거꾸로다.
    for i in range(60):
        conn.execute("INSERT INTO audit_log VALUES (?, ?, ?, '{}', ?)",
                     (f"e{99 - i:02}", ("query", "ingest", "api_meter")[i % 3], ("p", "q", "", None)[i // 3 % 4],
                      f"2026-{i // 24}"))
    conn.commit()


def _answers(store) -> dict[str, object]:
    out: dict[str, object] = {}
    for name in _ASKED:
        out[f"owner {name}"] = store.count_nodes_by_owner(name)
        out[f"user {name}"] = store.count_sources_by_user(name)
        out[f"nodes {name}"] = store.count_nodes_scoped([name])
        out[f"nodes in s {name}"] = store.count_nodes_scoped([name], space="s")
        out[f"sources {name}"] = store.count_sources_scoped([name])
        out[f"source rows {name}"] = store.list_sources_scoped([name], 1000)
        out[f"first sources {name}"] = store.list_sources_scoped([name], 3)
        out[f"used {name}"] = store.has_pack_rows(name)
    for scope in (["p", "q"], ["p", "p", "5", "none"], []):
        out[f"nodes {scope}"] = store.count_nodes_scoped(scope)
        out[f"sources {scope}"] = store.count_sources_scoped(scope)
    for subject in ("p", "q", "", "nobody", None):
        for event in ("query", None):
            for limit in (3, 8, 500):
                out[f"audit {subject} {event} {limit}"] = store.get_audit_log(limit, event, subject)
        if subject is not None:
            out[f"events {subject}"] = store.count_audit_events(subject, "query")
    out["fingerprints"] = pack_load._doc_node_fingerprints(store, "p")
    return out


# ---------------------------------------------------------------------------
# 답은 그대로다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("analyzed", [False, True])
def test_answers_do_not_depend_on_the_indexes(docs, analyzed):
    _odd_rows(docs, broken=False)
    if analyzed:
        docs._conn.execute("ANALYZE main")
    built = _answers(docs)
    assert built["owner p"] and built["user p"] and built["sources p"] and built["events p"]
    for left_out in ([], PACK_NAMES, USER_NAMES, NAMES):
        for name in left_out:
            docs._conn.execute(f"DROP INDEX {name}")
        assert _answers(docs) == built, left_out
        for name in left_out:
            docs._conn.execute(CREATE[name])


def test_a_count_of_node_documents_agrees_with_the_list(docs):
    """목록은 색인을 쓰지 않는 옛 술어다. 숫자, ``true``와 배열을 글자로 읽는 규칙까지 수가 같아야 한다."""
    _odd_rows(docs, broken=False)
    for scope in (*([name] for name in _ASKED), ["p", "q", "p", "", "5"]):
        for space in (None, "s"):
            listed = docs.list_nodes_scoped(scope, limit=10_000, space=space)
            assert docs.count_nodes_scoped(scope, space=space) == len(listed), (scope, space)
    assert docs.count_nodes_scoped(["True"]) == 2 and docs.count_nodes_scoped(["5"]) == 2


def test_a_row_that_is_not_json_changes_no_answer(docs):
    """그런 행이 있는 저장소에는 색인이 없다. 앞의 시험들이 고정한 답에서 그 행만 빠진다."""
    drop_document_indexes(docs._conn)
    _odd_rows(docs, broken=True)
    with_broken = _answers(docs)
    docs._conn.execute("DELETE FROM doc_nodes WHERE NOT json_valid(properties)" + (
        " AND NOT json_valid(properties, 3)" if SQL_JSON5 else ""))
    docs._conn.execute("DELETE FROM doc_sources WHERE NOT json_valid(metadata)" + (
        " AND NOT json_valid(metadata, 3)" if SQL_JSON5 else ""))
    assert docs._conn.execute("SELECT count(*) FROM doc_nodes").fetchone()[0] > 50
    assert _answers(docs) == with_broken


def test_equal_times_have_one_order(docs):
    """상한이 같은 시각의 가운데에 걸려도 색인과 무관하게 같은 행이다."""
    _odd_rows(docs, broken=False)
    rows = docs.get_audit_log(8, None, "p")
    everything = docs.get_audit_log(500, None, "p")
    assert rows == everything[:8] and everything[7]["timestamp"] == everything[8]["timestamp"]
    assert everything == sorted(sorted(everything, key=lambda r: r["event_id"]), key=lambda r: r["timestamp"], reverse=True)


# ---------------------------------------------------------------------------
# 접근 경로
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _asked(store, monkeypatch):
    """저장소가 실행한 문장과 값. 다른 스레드의 연결에서 실행한 것도 남는다."""
    seen: list[tuple[str, dict]] = []
    with monkeypatch.context() as patch:
        for method in ("_fetch_one", "_fetch_all"):
            real = getattr(store, method)
            patch.setattr(store, method, lambda sql, params, real=real: (seen.append((sql, params)), real(sql, params))[1])
        yield seen


def _plan(path, sql: str, params) -> list[str]:
    # 파이썬은 준비한 문장을 다시 쓰고 SQLite는 DROP 뒤에도 그 문장의 옛 계획을 내므로 새 연결에서 본다.
    with contextlib.closing(sqlite3.connect(path)) as conn:
        steps = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    return [step for step in steps if "json_each" not in step]


def _scans(path, seen) -> list[str]:
    """표를 처음부터 끝까지 읽는 단계. ``rowid``로 나눠 읽는 조회는 묶음을 모두 더하면 표 전체다."""
    return [step for sql, params in seen for step in _plan(path, sql, params)
            if step.startswith("SCAN") or step.endswith("USING INTEGER PRIMARY KEY (rowid>?)")]


def _product_reads(store, graph) -> None:
    """문서 저장소와 감사 기록을 읽는 제품의 길. 표에서 고르는 조건이 다른 것마다 하나씩 부른다."""
    store.count_nodes_by_owner("p"), store.count_sources_by_user("p"), store.count_audit_events("p", "query")
    store.count_nodes_scoped(["p"]), store.count_sources_scoped(["p"]), store.list_sources_scoped(["p"], 10)
    store.count_nodes_scoped(["p"], space="s")
    store.list_nodes_scoped(["p"], limit=10), store.list_nodes_scoped(["p"], limit=10, space="s")
    store.has_pack_rows("p"), store.has_pack_rows("absent")
    for event in ("query", None):
        for subject in ("p", None):
            store.get_audit_log(8, event, subject)
    store.list_nodes(limit=10), store.list_nodes("s", limit=10), store.list_sources(limit=10)
    store.get_node_doc("s", "n1"), store.get_node_docs_by_id("n1")
    store.get_source("c1"), store.get_source_scoped_exact("c1", ["p"]), store.list_node_updated_at("s", ["n1"])
    store.read_source_state_exact("c1"), store.bm25_fingerprint(), store.collection_stats()
    list(store.iter_node_identities("s")), list(store.iter_node_identities()), store.list_nodes_within_budget(10)
    store.count_malformed_properties()
    pack_load.live_pack_state("p", graph, store, SimpleNamespace(available=False))
    pack_load._doc_node_fingerprints(store, "p")
    pack_load.fallback_tag_without_pack_id_counts(graph, store)


@pytest.mark.parametrize("analyzed", [False, True])
def test_only_the_meant_reads_use_a_new_index(docs, tmp_path, monkeypatch, analyzed):
    """새 색인을 고른 조회는 정한 조건을 가진 것과, 표의 행을 모두 세는 것뿐이다."""
    _odd_rows(docs, json5=False)  # 적재의 조회는 파이썬이 읽지 못하는 JSON5 행에서 멈춘다. 색인과 무관하다.
    for i in range(400):
        docs._conn.execute("INSERT INTO doc_nodes VALUES ('s', ?, 'T', '{\"pack_id\": \"bg\", \"owner_id\": \"bg\"}', ?)",
                           (f"bg{i}", f"2027-{i}"))
        docs._conn.execute("INSERT INTO audit_log VALUES (?, 'query', 'bg', '{}', ?)", (f"bg{i}", f"2027-{i}"))
    docs._conn.commit()
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        with _asked(docs, monkeypatch) as seen:
            _product_reads(docs, graph)
    finally:
        graph.close()
    if analyzed:
        docs._conn.execute("ANALYZE main")
    path = docs._db_path
    built = [_plan(path, *one) for one in seen]
    drop_document_indexes(docs._conn)
    # 원래 있던 색인으로 읽던 조회. 새 색인이 그 자리를 빼앗지 않는지 본다.
    bare = [_plan(path, *one) for one in seen]
    meant = {
        "idx_doc_nodes_pack": "json_extract(properties, '$.pack_id') = ",
        "idx_doc_sources_pack": "json_extract(metadata, '$.pack_id') ",
        "idx_doc_sources_source": "json_extract(metadata, '$.source') ",
        "idx_doc_nodes_owner": "json_extract(properties, '$.owner_id') IN",
        "idx_doc_sources_user": "json_extract(metadata, '$.user_id') IN",
        "idx_audit_subject": "subject_id=:subject_id",
    }
    used = set()
    for (sql, _params), after, before in zip(seen, built, bare, strict=True):
        new = {name for name in NAMES if any(name in step for step in after)}
        counts_every_row = "COUNT(*)" in sql and " WHERE " not in sql
        for name in new:
            assert counts_every_row or meant[name] in sql, (name, sql, after)
        if not new:
            assert after == before, sql
        if not counts_every_row:
            used |= new
    assert analyzed or used == set(NAMES)


def test_one_count_reads_one_state(docs, monkeypatch):
    """팩을 옮기는 쓰기가 사이에 끼어도 한 행을 두 번 세거나 빠뜨리지 않는다."""
    docs.upsert_node_doc("s", "T", "n", {"pack_id": "a"})
    with _asked(docs, monkeypatch) as seen:
        assert docs.count_nodes_scoped(["a", "b"]) == docs.count_nodes_scoped(["b", "a"], space="s") == 1
    assert len(seen) == 2


def test_the_fingerprints_read_every_row_number(docs, monkeypatch):
    """병합 도구는 행 번호를 보존한다. 가장 작은 값과 가장 큰 값도 묶음의 경계에 걸리지 않고 읽는다."""
    monkeypatch.setattr(pack_load, "_DOC_FP_BATCH", 2)
    numbers = [-(2**63), -(2**63) + 1, -1, 0, 1, 2**63 - 1]
    for number in numbers:
        docs._conn.execute("INSERT INTO doc_nodes(rowid, space, node_id, node_type, properties, updated_at) "
                           "VALUES (?, 's', ?, 'T', '{\"pack_id\": \"p\"}', '')", (number, str(number)))
    docs._conn.commit()
    assert set(pack_load._doc_node_fingerprints(docs, "p")) == {("s", str(number)) for number in numbers}


def _fill_users(path, others: int, start: int = 0) -> None:
    text = "본문 " * 700  # 원문의 메타데이터는 본문 뒤에 있다.
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for i in range(start, start + others):
            tag = json.dumps({"pack_id": f"bg{i % 7}", "owner_id": "other", "user_id": "other", "source": f"f{i}"})
            conn.execute("INSERT INTO doc_nodes VALUES ('s', ?, 'T', ?, ?)", (f"o{i}", tag, f"2026-{i:06}"))
            conn.execute("INSERT INTO doc_sources VALUES (?, ?, ?, ?)", (f"o{i}", text, tag, f"2026-{i:06}"))
            conn.execute("INSERT INTO audit_log VALUES (?, 'query', 'other', ?, ?)", (f"o{i}", tag, f"2026-{i:06}"))
        conn.commit()


@pytest.mark.skipif(not os.path.exists("/proc/self/io"), reason="읽은 양을 /proc/self/io로 잰다")
def test_the_usage_of_one_user_does_not_follow_the_rows_of_the_others(tmp_path):
    path = str(tmp_path / "doc_store.db")
    LocalSQLDocStore(path).close()

    def pages() -> int:
        store = LocalSQLDocStore(path)
        try:
            store.get_source("nothing")
            before = _bytes_read()
            assert store.count_nodes_by_owner("me") == store.count_sources_by_user("me") == 0
            assert store.count_audit_events("me", "query") == 0
            assert store.get_audit_log(8, None, "me") == []
            return (_bytes_read() - before) // 4096
        finally:
            store.close()

    _fill_users(path, 300)
    small = pages()
    _fill_users(path, 1500, 300)
    assert pages() < small + 40
    # 센 행이 많아도 색인의 항목만 읽는다. 원문은 한 행이 한 페이지를 넘는다.
    store = LocalSQLDocStore(path)
    try:
        store.get_source("nothing")
        before = _bytes_read()
        assert store.count_sources_by_user("other") == 1800
        assert (_bytes_read() - before) // 4096 < 200
    finally:
        store.close()
    drop_document_indexes(path)
    # 대조군: 색인이 없으면 같은 계측이 원문마다 한 페이지가 넘는 증가를 본다.
    assert pages() > small + 1500


def test_the_newest_rows_of_a_user_are_not_all_read(docs):
    """시각이 둘째 열이라 상한만큼만 읽는다. 종류가 둘째 열이면 그 사용자의 기록을 모두 읽어 정렬한다."""
    def fill(rows: int) -> None:
        docs._conn.executemany("INSERT INTO audit_log VALUES (?, ?, 'me', '{}', ?)", [
            (f"{rows}-{i}", ("query", "ingest")[i % 2], f"{rows:06}-{i:06}") for i in range(rows)])
        docs._conn.commit()

    def steps() -> int:
        ticks = [0]
        docs._conn.set_progress_handler(lambda: ticks.__setitem__(0, ticks[0] + 1), 1)
        try:
            assert len(docs.get_audit_log(8, None, "me")) == 8
        finally:
            docs._conn.set_progress_handler(None, 0)
        return ticks[0]

    fill(50)
    few = steps()
    fill(2000)
    assert steps() < few * 2
    docs._conn.execute("DROP INDEX idx_audit_subject")
    docs._conn.execute("CREATE INDEX other_order ON audit_log(subject_id, event_type, timestamp DESC)")
    docs._conn.execute("DROP INDEX idx_audit_ts")
    assert steps() > few * 10, "대조군"


def test_the_free_limit_does_not_scan_inside_the_write_lock(tmp_path, monkeypatch):
    """무료 등급의 요청이 실제로 낸 집계 문장. 잠금 안의 것과 밖의 것을 모두 본다."""
    for single in (False, True):
        folder = tmp_path / f"single-{single}"
        folder.mkdir()
        rested = contextlib.contextmanager(_rest)(monkeypatch, folder, single=single)
        with rested as rest:
            path = str(folder / ("single.db" if single else "doc_store.db"))
            assert present(path) == NAMES
            principal = Principal(user_id="test-user", is_local=True, disabled=False)
            api.app.dependency_overrides[api.require_auth] = lambda who=principal: api.AuthContext(
                user_id="test-user", tier="free", principal=who)
            locked, held = [], []
            real_lock = api.write_lock

            @contextlib.contextmanager
            def lock(*args, _real=real_lock, _held=held, **kwargs):
                with _real(*args, **kwargs) as value:
                    _held.append(True)
                    try:
                        yield value
                    finally:
                        _held.pop()

            with monkeypatch.context() as patch, _asked(rest.docs, monkeypatch) as seen:
                patch.setattr(api, "write_lock", lock)
                real = rest.docs.count_sources_by_user
                patch.setattr(rest.docs, "count_sources_by_user",
                              lambda user, real=real, held=held, locked=locked: (locked.append(bool(held)), real(user))[1])
                assert rest.ingest().status_code == 200
            counted = [one for one in seen if "COUNT(*)" in one[0] and "$.user_id" in one[0]]
            assert locked.count(True) == 1 and len(counted) == len(locked)
            assert _scans(path, counted) == []
            drop_document_indexes(path)
            assert len(_scans(path, counted)) == len(counted), "대조군"


@pytest.mark.parametrize("ids", ["p", "5", "True"])
def test_the_reads_of_one_pack_do_not_scan_the_document_tables(docs, tmp_path, monkeypatch, ids):
    _odd_rows(docs, json5=False)
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        with _asked(docs, monkeypatch) as seen:
            docs.count_nodes_scoped([ids]), docs.count_sources_scoped([ids]), docs.list_sources_scoped([ids], 5)
            docs.has_pack_rows(ids), docs.has_pack_rows("none")
            pack_load.pack_live_counts(ids, graph, docs, SimpleNamespace(available=False))
            pack_load.live_pack_state(ids, graph, docs, SimpleNamespace(available=False))
            pack_load._doc_node_fingerprints(docs, ids)
    finally:
        graph.close()
    assert len(seen) >= 9
    assert _scans(docs._db_path, seen) == []
    drop_document_indexes(docs._conn)
    assert len(_scans(docs._db_path, seen)) >= len(seen), "대조군"


def test_the_fingerprint_pages_do_not_sort_the_pack_again(docs, monkeypatch):
    """팩 색인의 항목은 ``rowid`` 순서다. 다른 키로 나누면 묶음마다 팩의 모든 행을 읽고 정렬한다."""
    for i in range(10):
        docs.upsert_node_doc(f"s{i % 3}", "T", f"n{9 - i}", {"pack_id": "p", "i": i})
    monkeypatch.setattr(pack_load, "_DOC_FP_BATCH", 3)
    with _asked(docs, monkeypatch) as seen:
        got = pack_load._doc_node_fingerprints(docs, "p")
    assert set(got) == {(f"s{i % 3}", f"n{9 - i}") for i in range(10)} and None not in got.values()
    assert len(seen) == 4
    for one in seen:
        assert _plan(docs._db_path, *one) == ["SEARCH doc_nodes USING INDEX idx_doc_nodes_pack (<expr>=? AND rowid>?)"]
    drop_document_indexes(docs._conn)
    assert _plan(docs._db_path, *seen[1]) == ["SEARCH doc_nodes USING INTEGER PRIMARY KEY (rowid>?)"]
    assert pack_load._doc_node_fingerprints(docs, "p") == got


# ---------------------------------------------------------------------------
# 만드는 때와 명령
# ---------------------------------------------------------------------------


def test_the_indexes_stay_out_of_the_required_schema():
    assert not set(NAMES) & {index.name for index in DOC_STORE_SCHEMA.indexes}
    assert len(DOCUMENT_INDEXES) == 6


def test_a_new_store_has_the_indexes_and_an_old_one_does_not_get_them_by_itself(tmp_path):
    path = str(tmp_path / "doc_store.db")
    LocalSQLDocStore(path).close()
    assert present(path) == NAMES
    drop_document_indexes(path)
    store = LocalSQLDocStore(path)
    try:
        store.upsert_node_doc("s", "T", "n", {"pack_id": "p"})
        store.upsert_source("c", "text", {"pack_id": "p"})
        store.log_event("query", "p", {})
        assert store.count_sources_scoped(["p"]) == store.count_nodes_scoped(["p"]) == 1
        assert present(store._conn) == []
    finally:
        store.close()


def test_a_store_with_the_indexes_refuses_a_row_that_is_not_json(docs):
    for sql in ("INSERT INTO doc_nodes VALUES ('s', 'n', 'T', '{bad', '1')",
                "INSERT INTO doc_sources VALUES ('c', 't', '{bad', '1')"):
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            docs._conn.execute(sql)


@pytest.fixture(params=["five", "single"])
def store_file(request, tmp_path, monkeypatch):
    """색인이 없는 옛 저장소의 문서 DB 파일. 명령은 환경 변수로 이 저장소를 찾는다."""
    from opencrab.config import get_settings

    if request.param == "single":
        path = request.getfixturevalue("root").root / "single.db"
    else:
        monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.delenv("STORAGE_MODE", raising=False)
        monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
        path = tmp_path / "data" / "doc_store.db"
        path.parent.mkdir()
        LocalSQLDocStore(str(path)).close()
    get_settings.cache_clear()
    drop_document_indexes(path)
    _fill_users(path, 20)
    yield path
    get_settings.cache_clear()


def _run(*args: str, code: int = 0) -> dict:
    from opencrab.cli import main

    result = CliRunner().invoke(main, ["packs", "document-indexes", *args])
    assert result.exit_code == code, result.output
    return json.loads(result.output.strip().splitlines()[-1])


def test_plan_reports_and_changes_nothing(store_file):
    before = store_file.read_bytes()
    with _Holder(str(store_file.parent)) as holder:
        plan = _run()
        assert _run("--drop") == plan
        assert _run("idx_audit_subject") == {"mode": "plan", "indexes": {"idx_audit_subject": False}, "names": []}
        assert holder.alive()
    assert plan == {"mode": "plan", "indexes": dict.fromkeys(NAMES, False), "names": []}
    assert store_file.read_bytes() == before


def test_apply_builds_and_drops_and_a_repeat_does_nothing(store_file):
    for args, changed in ((["--apply"], NAMES), (["--apply"], []), (["--drop", "--apply"], NAMES), (["--drop", "--apply"], [])):
        out = _run(*args)
        assert out["changed"] == changed
        assert present(store_file) == ([] if "--drop" in args else NAMES)
        assert out["indexes"] == _run()["indexes"] == dict.fromkeys(NAMES, "--drop" not in args)
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_the_operator_can_choose_the_indexes(store_file):
    """감사 기록의 색인이 가장 크다. 팩 색인만 만들거나 감사 기록의 것만 지울 수 있어야 한다."""
    assert _run(*PACK_NAMES, "--apply")["changed"] == PACK_NAMES
    assert present(store_file) == PACK_NAMES
    assert _run("--apply")["changed"] == USER_NAMES
    assert _run("idx_audit_subject", "--drop", "--apply")["changed"] == ["idx_audit_subject"]
    assert present(store_file) == NAMES[:-1]


@pytest.mark.parametrize("store_file", ["five"], indirect=True)
def test_a_store_that_the_service_has_not_opened_yet_is_accepted(store_file):
    """옛 저장소에는 ``doc_source_integrity``가 없을 수 있다. 이 색인들은 그 표를 쓰지 않는다."""
    _in_file(store_file, "DROP TABLE doc_source_integrity")
    assert _run()["indexes"] == dict.fromkeys(NAMES, False)
    assert _run("--apply")["changed"] == NAMES


def test_an_unknown_name_is_refused(store_file):
    from opencrab.cli import main

    result = CliRunner().invoke(main, ["packs", "document-indexes", "idx_doc_nodes_updated", "--drop", "--apply"])
    assert result.exit_code == 2 and "idx_doc_nodes_updated" in result.output and NAMES[0] in result.output
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_doc_nodes_updated'").fetchone()


def test_an_index_built_by_hand_is_accepted(store_file):
    """문서의 SQL로 만든 것과, 이름과 띄어쓰기가 다른 것. 같은 색인을 하나 더 만들지 않는다."""
    _in_file(store_file, CREATE["idx_doc_nodes_pack"],
             'create index "my sources" on doc_sources (json_extract("metadata",\'$.pack_id\'))',
             "CREATE INDEX second_one ON doc_sources(JSON_EXTRACT(metadata, '$.pack_id'))",
             "CREATE INDEX another_key ON doc_sources(json_extract(metadata, '$.PACK_ID'))",
             # SQLite는 경로의 글자가 다르면 이 색인을 제품의 조회에 쓰지 않는다.
             "CREATE INDEX another_path ON doc_sources(json_extract(metadata, '$.\"source\"'))",
             "CREATE INDEX with_space ON doc_sources(json_extract(metadata, '$.pack_ id'))",
             "CREATE INDEX some_rows ON doc_sources(json_extract(metadata, '$.pack_id')) WHERE source_id > 'a'",
             "CREATE UNIQUE INDEX one_each ON doc_sources(json_extract(metadata, '$.source'))",
             CREATE["idx_doc_nodes_owner"].replace("idx_doc_nodes_owner", '"on ""disk"""'))
    assert [name for name, held in _run()["indexes"].items() if held] == [*PACK_NAMES[:2], "idx_doc_nodes_owner"]
    made = _run("--apply")["changed"]
    assert made == [name for name in NAMES[2:] if name != "idx_doc_nodes_owner"]
    held = _run("--drop")["names"]
    by_hand = ["idx_doc_nodes_pack", "my sources", "second_one", 'on "disk"']
    assert sorted(held) == sorted([*by_hand, *made])
    assert _run("--drop", "--apply")["changed"] == held
    after = _run()
    assert after["indexes"] == dict.fromkeys(NAMES, False) and after["names"] == []
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        left = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert left >= {"another_key", "another_path", "with_space", "some_rows", "one_each"}
    assert not left & {*by_hand, *NAMES}


@pytest.mark.parametrize("statement", [
    "CREATE INDEX idx_doc_sources_user ON doc_sources(json_extract(metadata, '$.user_id'))",
    "CREATE INDEX IDX_DOC_SOURCES_USER ON doc_sources(json_extract(metadata, '$.User_id'), json_type(metadata, '$.user_id'))",
    "CREATE INDEX idx_doc_sources_user ON doc_nodes(node_type)",
    "CREATE UNIQUE INDEX idx_doc_sources_source ON doc_sources(json_extract(metadata, '$.source'))",
])
def test_a_name_with_another_definition_is_refused(store_file, statement):
    _in_file(store_file, statement)
    taken = re.search(r"idx_\w+", statement.lower()).group()
    for args in ((), ("--apply",), ("--drop", "--apply")):
        assert taken in _run(*args, code=1)["error"]
    assert [name for name in present(store_file) if name != taken] == []
    # 저장소는 그대로 쓰이고, 다른 색인은 고를 수 있다.
    assert _run("idx_audit_subject", "--apply")["changed"] == ["idx_audit_subject"]


@pytest.mark.parametrize("table", ["doc_nodes", "doc_sources"])
def test_a_row_that_is_not_json_stops_the_command_and_nothing_else(store_file, table):
    column = "properties" if table == "doc_nodes" else "metadata"
    _in_file(store_file, f"UPDATE {table} SET {column} = '{{bad' WHERE rowid = (SELECT max(rowid) FROM {table})")
    assert table in _run("--apply", code=1)["error"]
    assert present(store_file) == []
    assert _run("idx_audit_subject", "--apply")["changed"] == ["idx_audit_subject"]


@pytest.mark.parametrize("build", [True, False])
@pytest.mark.parametrize("failure", ["interrupted", "after_ddl"])
def test_a_failure_leaves_the_earlier_state(store_file, monkeypatch, build, failure):
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores import _sqlite_base as module

    if not build:
        _run("--apply")
    original = guard.kept_over_ddl

    @contextlib.contextmanager
    def failing(conn, indexes):
        with original(conn, indexes):
            if failure == "interrupted":
                conn.set_progress_handler(lambda: 1, 1)
            try:
                yield
            finally:
                conn.set_progress_handler(None, 0)
            assert present(conn) == (NAMES if build else [])
            raise OSError("late failure")

    monkeypatch.setattr(guard, "kept_over_ddl", failing)
    error = _run(*(() if build else ("--drop",)), "--apply", code=1)["error"]
    assert error == ("interrupted" if failure == "interrupted" else "late failure")
    assert present(store_file) == ([] if build else NAMES)
    monkeypatch.setattr(guard, "kept_over_ddl", original)
    if build:
        monkeypatch.setattr(module, "sort_file_dir_writable", lambda: False)
        assert "temporary directory" in _run("--apply", code=1)["error"]
        assert present(store_file) == []


def test_a_busy_write_lock_ends_the_command_without_a_change(store_file, monkeypatch):
    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.2")
    with _Holder(str(store_file.parent)) as holder:
        assert _run("--apply", code=1)["error"]
        assert holder.alive()
    assert present(store_file) == []


def test_the_command_holds_the_write_lock_while_it_builds(store_file, monkeypatch):
    from opencrab.locking import file_lock
    from opencrab.stores import _fts_rowid_guard as guard

    original, waited = guard.kept_over_ddl, []

    @contextlib.contextmanager
    def watched(conn, indexes):
        def other() -> None:
            try:
                with file_lock("write.lock", str(store_file.parent), timeout=0.2):
                    waited.append(False)
            except TimeoutError:
                waited.append(True)

        with original(conn, indexes):
            yield
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(30)

    monkeypatch.setattr(guard, "kept_over_ddl", watched)
    assert _run("--apply")["changed"] == NAMES
    assert waited == [True]


def test_a_missing_or_other_store_is_refused(tmp_path, monkeypatch):
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    path = tmp_path / "data" / "doc_store.db"
    try:
        assert _run("--apply", code=1)["error"] == "store_not_found"
        assert not path.exists()
        path.parent.mkdir(exist_ok=True)
        _in_file(path, "CREATE TABLE doc_nodes (x)")
        assert _run("--apply", code=2)["error"] == _run(code=2)["error"] == "unsupported_layout"
        monkeypatch.setenv("STORAGE_MODE", "pg")
        get_settings.cache_clear()
        assert _run("--apply", code=2)["error"] == "unsupported_backend"
    finally:
        get_settings.cache_clear()


def test_the_command_renews_the_statistics_that_exist(store_file):
    has = "SELECT count(*) FROM sqlite_master WHERE name = 'sqlite_stat1'"
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        if conn.execute(has).fetchone() == (0,):
            _run("--apply")
            assert conn.execute(has).fetchone() == (0,), "통계가 없는 저장소에는 만들지 않는다"
            _run("--drop", "--apply")
        conn.execute("ANALYZE main")
        conn.commit()
    _fill_users(store_file, 500, 20)
    _run("--apply")
    with contextlib.closing(sqlite3.connect(store_file)) as conn:
        for table in ("doc_nodes", "doc_sources", "audit_log"):
            rows = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            stats = conn.execute("SELECT idx, stat FROM sqlite_stat1 WHERE tbl = ?", (table,)).fetchall()
            assert {int(stat.split()[0]) for _name, stat in stats} == {rows}
            assert {index.name for index in DOCUMENT_INDEXES if index.table == table} <= {name for name, _stat in stats}


@pytest.mark.parametrize("store_file", ["five"], indirect=True)
@pytest.mark.parametrize("packs", [1, 7])
def test_the_statistics_do_not_turn_the_reads_back_into_scans(store_file, tmp_path, monkeypatch, packs):
    """``ANALYZE``는 값 하나의 평균 행 수를 적는다. 팩과 사용자가 적고 ``source``가 없으면 SQLite가 표를 훑는다."""
    path = store_file
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for table in ("doc_nodes", "doc_sources", "audit_log"):
            conn.execute(f"DELETE FROM {table}")
        for i in range(3000):
            tag = json.dumps({"pack_id": f"bg{i % packs}", "owner_id": "other", "user_id": "other"})
            conn.execute("INSERT INTO doc_nodes VALUES ('s', ?, 'T', ?, ?)", (f"n{i}", tag, f"{i:06}"))
            conn.execute("INSERT INTO doc_sources VALUES (?, 't', ?, ?)", (f"c{i}", tag, f"{i:06}"))
            conn.execute("INSERT INTO audit_log VALUES (?, 'query', 'other', '{}', ?)", (f"e{i}", f"{i:06}"))
        conn.execute("ANALYZE main")
        conn.commit()
    # 하나씩 만든다. 뒤의 색인이 다시 만든 통계가 앞의 색인을 되돌리지 않아야 한다.
    for name in NAMES:
        assert _run(name, "--apply")["changed"] == [name]
    docs = LocalSQLDocStore(str(path))
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    try:
        with _asked(docs, monkeypatch) as seen:
            for pack in ("bg0", "none"):
                docs.count_nodes_scoped([pack]), docs.count_sources_scoped([pack]), docs.list_sources_scoped([pack], 5)
                docs.has_pack_rows(pack)
                pack_load.live_pack_state(pack, graph, docs, SimpleNamespace(available=False))
                pack_load._doc_node_fingerprints(docs, pack)
            for user in ("other", "none"):
                docs.count_nodes_by_owner(user), docs.count_sources_by_user(user)
                docs.count_audit_events(user, "query"), docs.get_audit_log(8, None, user)
    finally:
        graph.close()
        docs.close()
    assert _scans(path, seen) == []
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("ANALYZE main")
        conn.commit()
    assert len(_scans(path, seen)) >= 4, "대조군: 평균을 적은 통계"


def test_an_open_single_store_reads_and_writes_after_the_command(root):
    path = root.root / "single.db"
    drop_document_indexes(path)
    stores = _make_four(_single_settings(root.root))
    try:
        graph, docs, vec, _sql = stores
        shared = docs.shared_file

        def write(text: str) -> None:
            incarnation = shared.pack_incarnation(root.pack_id)
            with shared.unit_of_work():
                shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
                shared.validate_pack_writes({root.pack_id: incarnation})
                graph.upsert_node("Entity", text, {"pack_id": root.pack_id, "name": text})
                docs.upsert_node_doc("space1", "Entity", text, {"pack_id": root.pack_id, "name": text})
                docs.upsert_source(text, text, {"pack_id": root.pack_id})

        write("first")
        before = docs.count_nodes_scoped([root.pack_id]), docs.count_sources_scoped([root.pack_id])
        for n, args in enumerate(((), ("--drop",)), 1):
            # 서비스가 연 채로 운영자가 다른 프로세스에서 실행하는 모양이다.
            done = subprocess.run([sys.executable, "-m", "opencrab.cli", "packs", "document-indexes", *args, "--apply"],
                                  capture_output=True, text=True, timeout=120)
            assert done.returncode == 0 and json.loads(done.stdout.strip().splitlines()[-1])["changed"], done.stderr
            write(f"after{n}")
            assert (docs.count_nodes_scoped([root.pack_id]), docs.count_sources_scoped([root.pack_id])) == (
                before[0] + n, before[1] + n)
            assert docs.keyword_search(f"after{n}", limit=5, pack_ids=[root.pack_id])
            hits, _warnings = docs.node_bm25_search("first", pack_ids=[root.pack_id], limit=5)
            assert [hit["node_id"] for hit in hits] == ["first"]
    finally:
        _close_all(stores)


@pytest.mark.parametrize("valid", [True, False])
def test_a_valid_certificate_goes_on_and_an_invalid_one_does_not_come_back(root, valid):
    from opencrab.stores import _fts_rowid_guard as guard
    from opencrab.stores import _node_bm25_sqlite as nbm
    from opencrab.stores import _source_fts_sqlite as sfts
    from tests.test_fts_rowid_guard import _assert_certificates_hold

    path = root.root / "single.db"
    drop_document_indexes(path)
    both = [nbm.FTS, sfts.FTS]
    stores = _make_four(_single_settings(root.root))
    try:
        graph, docs, vec, _sql = stores
        shared = graph.shared_file
        incarnation = shared.pack_incarnation(root.pack_id)
        for text in ("first", "second"):
            with shared.unit_of_work():
                shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
                shared.validate_pack_writes({root.pack_id: incarnation})
                graph.upsert_node("Entity", text, {"pack_id": root.pack_id, "name": text})
                docs.upsert_node_doc("space1", "Entity", "n1", {"pack_id": root.pack_id, "name": text})
                docs.upsert_source("src1", text, {"pack_id": root.pack_id})
        assert _assert_certificates_hold(shared.connection()) == both
    finally:
        _close_all(stores)
    if not valid:
        with contextlib.closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _in_file(path, f"PRAGMA schema_version = {version - 3}")
    for args in ((), ("--drop",)) * 2:
        assert _run(*args, "--apply")["changed"]
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert [fts for fts in both if guard.load(conn, fts) is not None] == (both if valid else [])


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------


def _guide_statements() -> list[str]:
    guide = GUIDE.read_text(encoding="utf-8")
    return re.findall(r"^(CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_(?:doc|audit)_\w+ ON [^;]+);$", guide, re.MULTILINE)


def test_the_guide_gives_every_index(docs):
    assert [sql.split()[6] for sql in _guide_statements()] == NAMES
    guide = GUIDE.read_text(encoding="utf-8")
    local = re.findall(r"^CREATE INDEX IF NOT EXISTS idx_(?:doc|audit)_[^;]+;$", guide, re.MULTILINE)
    drop_document_indexes(docs._conn)
    for sql in local:
        docs._conn.execute(sql)
    # 정의가 다르면 이 함수가 거부한다.
    assert list(optional_index_names(docs._conn, DOCUMENT_INDEXES)) == NAMES


def test_the_pg_statements_serve_the_reads_and_change_no_answer(pg_store, monkeypatch):
    from sqlalchemy import text

    engine, schema = pg_store._engine, pg_store._schema

    def execute(sql: str, params=None) -> list:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'SET search_path TO "{schema}"'))
            result = conn.execute(text(sql), params or {})
            return [tuple(row) for row in result] if result.returns_rows else []

    for i in range(6000):
        if i % 1000 == 0:
            tag = f"'bg' || (n % 50 + {i})"
            made = f"json_build_object('pack_id', {tag}, 'owner_id', {tag}, 'user_id', {tag}, 'source', {tag})::jsonb"
            rows = "generate_series(1, 1000) AS n"
            execute(f"INSERT INTO doc_nodes SELECT 's', 'n{i}-' || n, 'T', {made}, now() FROM {rows}")
            execute(f"INSERT INTO doc_sources SELECT 'c{i}-' || n, 't', {made}, now() FROM {rows}")
            execute(f"INSERT INTO audit_log SELECT 'e{i}-' || n, 'query', {tag}, '{{}}'::jsonb, now() FROM {rows}")
    for i, value in enumerate(['"p"', "5", '["p"]', '"q"', "true"]):
        for table, column, key in (("doc_nodes", "properties", "owner_id"), ("doc_sources", "metadata", "user_id")):
            raw = f'{{"pack_id": {value}, "{key}": {value}}}'
            values = "('s', :id, 'T', CAST(:raw AS jsonb), now())" if column == "properties" else (
                "(:id, 't', CAST(:raw AS jsonb), now())")
            execute(f"INSERT INTO {table} VALUES {values}", {"id": f"odd{i}", "raw": raw})
    same = datetime(2026, 1, 1, tzinfo=UTC)  # 상한이 같은 시각의 가운데에 걸린다.
    for i in range(12):
        pg_store.log_event(("query", "ingest")[i % 2], "p", {}, same)

    def reads() -> list:
        return [pg_store.count_nodes_by_owner("p"), pg_store.count_sources_by_user("p"),
                pg_store.count_audit_events("p", "query"), pg_store.get_audit_log(8, None, "p"),
                pg_store.count_sources_scoped(["p"]), pg_store.list_sources_scoped(["p"], 5),
                pack_load._doc_node_fingerprints(pg_store, "p"),
                *(pg_store.count_nodes_scoped([name]) for name in ("p", "5", "True")),
                *(pg_store.has_pack_rows(name) for name in ("p", "none"))]

    with _asked(pg_store, monkeypatch) as seen:
        without = reads()
    assert without[:3] == [1, 1, 6]
    for sql in _guide_statements():
        execute(sql)
    for table in ("doc_nodes", "doc_sources", "audit_log"):
        execute(f"ANALYZE {table}")
    assert reads() == without
    used, scanned = set(), set()
    for sql, params in seen:
        plan = "\n".join(row[0] for row in execute("EXPLAIN " + sql, params))
        used |= {name for name in NAMES if name in plan}
        scanned |= {params.get("pack_tag")} if "Seq Scan on" in plan else set()
    # 기본 설정의 계획이다. 순차 훑기를 끄지 않는다. 숫자와 참으로 읽히는 팩 id는 JSON의 값으로도 견주므로
    # (``pack_tag_where``) 이 색인으로 찾지 못한다.
    assert used == set(NAMES) and scanned <= {"5", "True"}
