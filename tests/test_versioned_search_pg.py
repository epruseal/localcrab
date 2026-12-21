"""PostgreSQL 혼합 검색의 시점 판본(#882, #810 계약 HS2 H-T15, H-T01b, H-T19, H-T20, H-T13).

SQLite 시험 본문(``test_versioned_search_response``, ``test_versioned_search_legs``)을 PostgreSQL 환경에서
그대로 다시 돌린다(H-T15). PostgreSQL에만 있는 경로(HNSW 후보, 원문 SQL 두 개, 설치 판정, 저장소 결속)는
이 파일의 시험이 따로 본다. 오라클은 6절의 성질이다. 같은 레그를 판본 조건 없이 넉넉한 한도로 불러 전체 순위를
얻고, 시험이 정한 수용 개정본만 남긴 뒤 상위 ``k``를 자른다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import pytest

from opencrab.versions import search
from opencrab.versions.coords import ReadError
from opencrab.versions.search import DEGRADED_WARNING, VersionEpochMismatchError
from tests import test_versioned_search_legs as legs
from tests import test_versioned_search_response as response
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests._version_search_env import SearchEnv, oracle
from tests._version_search_pg_env import PgSearchEnv

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")

crowded, plain, rev, SPECS = legs.crowded, legs.plain, legs.rev, legs.SPECS


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = PgSearchEnv(tmp_path / "pg", monkeypatch)
    try:
        yield e
    finally:
        e.close()


# -- H-T15: SQLite 시험 본문을 PostgreSQL에서 ---------------------------------

history_env = response.history_env
test_default_query_returns_the_current_version_only = response.test_default_query_returns_the_current_version_only
test_past_valid_at_returns_the_version_valid_then = response.test_past_valid_at_returns_the_version_valid_then
test_past_known_seq_returns_the_content_before_the_correction = (
    response.test_past_known_seq_returns_the_content_before_the_correction)
test_past_known_at_returns_the_content_before_the_correction = (
    response.test_past_known_at_returns_the_content_before_the_correction)
test_valid_axis_results_agree_with_the_versions_tool = response.test_valid_axis_results_agree_with_the_versions_tool
test_event_results_agree_with_history = response.test_event_results_agree_with_history
test_versions_never_merge_into_one_result_and_folds_keep_each_block = (
    response.test_versions_never_merge_into_one_result_and_folds_keep_each_block)
test_plain_chunk_with_revision_node_id_metadata_stays_a_separate_result = (
    response.test_plain_chunk_with_revision_node_id_metadata_stays_a_separate_result)
test_source_locator_of_a_revision_reads_the_same_bytes_after_correction_and_retraction = (
    response.test_source_locator_of_a_revision_reads_the_same_bytes_after_correction_and_retraction)
test_event_evidence_bytes_follow_the_correction = response.test_event_evidence_bytes_follow_the_correction

test_fts_leg_matches_oracle_under_crowding = legs.test_fts_leg_matches_oracle_under_crowding
test_vector_leg_without_versions_in_scope_only_drops_revision_prefix = (
    legs.test_vector_leg_without_versions_in_scope_only_drops_revision_prefix)
test_vector_retry_path_keeps_the_space_rule_of_revisions = legs.test_vector_retry_path_keeps_the_space_rule_of_revisions
test_graph_arrivals_follow_the_space_filter = legs.test_graph_arrivals_follow_the_space_filter
test_rest_keyword_fallback_returns_only_the_current_revision_node = (
    legs.test_rest_keyword_fallback_returns_only_the_current_revision_node)
test_rest_keyword_fallback_uses_the_given_valid_at = legs.test_rest_keyword_fallback_uses_the_given_valid_at


def _revisions(resp: dict) -> set[str]:
    return set(response.revisions(resp))


def test_same_data_gives_the_same_revisions_as_sqlite(tmp_path, monkeypatch, env):
    """H-T15: 같은 자료와 같은 좌표에서 PostgreSQL과 SQLite가 같은 개정본과 같은 벡터 레그 순위를 낸다.

    결과 본문은 비교하지 않는다. SQLite는 노드 BM25 DB 색인의 개정본 적중을 본문에 더하고 PostgreSQL은 저하
    경로라 그 적중이 없다(H-T01b).
    """
    lite = SearchEnv(tmp_path / "lite", monkeypatch)
    try:
        got: dict[str, dict] = {}
        for name, e in (("pg", env), ("lite", lite)):
            ids = crowded(e)
            plain(e, 1)
            e.seed_source("doc:mixed", "zz-close alpha resource plain mixed")
            out = {"ids": ids}
            for args in ({}, {"valid_at": "2022-06-01"}, {"valid_at": "2031-06-01"}):
                out[str(args)] = _revisions(e.query("alpha", limit=10, **args))
            out["vector"] = [h.source_id for h in e.hybrid._vector_search("zz-near alpha", None, 3, pack_ids=[PACK],
                                                                          warnings=[], version=e.scope())]
            got[name] = out
        assert got["pg"] == got["lite"]
        assert set(got["pg"]["{}"]) == {got["pg"]["ids"]["cur"]}
    finally:
        lite.close()


@pytest.mark.parametrize("entry", ["mcp", "rest", "cli", "loader"])
def test_versions_written_through_each_public_entry_are_searchable(env, entry):
    """#882 공개 개방: 각 공개 입구로 쓴 판본을 같은 저장소의 검색이 현재 판본으로 낸다."""
    from tests._version_entry import ADAPTERS

    old = ADAPTERS[entry](env, batch(law_item("law:E:1", "old", body="zz-near omega old entry",
                                              valid_from="2020-01-01", valid_to="2021-01-01")))
    cur = ADAPTERS[entry](env, batch(law_item("law:E:1", "cur", body="zz-mid omega current entry",
                                              valid_from="2021-01-01")))
    revs = response.revisions(env.query("omega", limit=5))
    assert set(revs) == {cur["items"][0]["content_id"]}
    assert old["items"][0]["content_id"] not in revs


# -- H-T01 벡터: HNSW 후보와 정확 순위 ----------------------------------------

def _vector_ids(env, version, k, spaces=None):
    hits = env.hybrid._vector_search("zz-near alpha", spaces, k, pack_ids=[PACK], warnings=[],
                                     **({"version": version} if version is not None else {}))
    return [h.source_id for h in hits]


def _judge_calls(env, monkeypatch) -> list[dict]:
    seen: list[dict] = []
    real = search.VersionScope.source_judge

    def spy(self, packs, spaces):
        judge = real(self, packs, spaces)
        seen.append(judge.calls)
        return judge

    monkeypatch.setattr(search.VersionScope, "source_judge", spy)
    return seen


@pytest.mark.parametrize("ef_search", [1, 40])
def test_vector_crowding_beyond_the_index_candidates_matches_the_oracle(env, monkeypatch, ef_search):
    """만료와 미래 판본이 색인 후보 수보다 많고 질의에 더 가까워도 현재 판본이 오라클 위치에 있다."""
    specs = [(f"e{i:02d}", f"{1990 + i}-01-01", f"{1991 + i}-01-01", f"{legs.CROWD} {i}") for i in range(30)]
    specs.append(("cur", "2023-01-01", "2031-01-01", legs.CURRENT))
    ids = crowded(env, specs=specs)
    plain(env, 1)
    monkeypatch.setattr(env.vec, "_ef_search", ef_search)
    scope = env.scope()
    full = _vector_ids(env, None, 100)
    for k in (1, 2, 3):
        assert _vector_ids(env, scope, k) == oracle(full, env.keep({ids["cur"]}), k)


def test_current_revision_closer_than_n_general_rows_is_kept(env):
    """일반 행이 ``n``개를 채워도 더 가까운 현재 개정본을 잃지 않는다."""
    ids = crowded(env, specs=[("old", "2020-01-01", "2021-01-01", "zz-near alpha old"),
                              ("cur", "2021-01-01", None, "zz-near alpha current")])
    for i in range(5):
        env.seed_source(f"doc:close:{i}", f"zz-close alpha plain {i}")
    scope = env.scope()
    got = _vector_ids(env, scope, 3)
    assert got == oracle(_vector_ids(env, None, 100), env.keep({ids["cur"]}), 3)
    assert env.content_of()[got[0]] == ids["cur"]


def test_general_rows_short_after_the_index_scan_use_the_exact_fallback(env, monkeypatch):
    """조건이 거르는 일반 행이 색인 후보를 채워 결과가 ``n``보다 적으면 같은 스냅숏의 정확 순위로 바꾼다."""
    crowded(env, specs=[("cur", "2021-01-01", None, "zz-far alpha current")])
    for i in range(20):
        env.seed_source(f"doc:t:{i}", f"zz-near alpha evidence {i}", space="evidence")
    for i in range(2):
        env.seed_source(f"doc:s:{i}", f"zz-mid alpha resource {i}", space="resource")
    monkeypatch.setattr(env.vec, "_ef_search", 1)
    monkeypatch.setattr(type(env.vec), "_iterative_scan", lambda self, conn: False)
    calls = _judge_calls(env, monkeypatch)
    scope = env.scope()
    got = _vector_ids(env, scope, 3, spaces=["resource"])
    assert calls and calls[-1]["exact"] == 1
    assert [i for i in got if not i.startswith("vrev:")] == ["doc:s:0", "doc:s:1"]
    assert len(got) == 3


def test_vector_plan_uses_the_index_for_general_rows_only(env, monkeypatch):
    """실행 계획: 일반 행 질의는 HNSW 색인을 쓸 수 있고, 정확 대체와 개정본 후보는 색인 순서를 쓰지 않는다."""
    from sqlalchemy import event

    crowded(env)
    plain(env, 3)
    statements: list[tuple[str, dict]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "<=>" in statement and not statement.startswith("EXPLAIN"):
            statements.append((statement, parameters))

    monkeypatch.setattr(type(env.vec), "_iterative_scan", lambda self, conn: False)
    event.listen(env.engine, "before_cursor_execute", capture)
    try:
        monkeypatch.setattr(env.vec, "_ef_search", 1)
        _vector_ids(env, env.scope(), 5)
    finally:
        event.remove(env.engine, "before_cursor_execute", capture)
    kinds = {"indexed": None, "exact": None, "accepted": None}
    for statement, params in statements:
        key = "accepted" if "JOIN a ON" in statement else "exact" if "MATERIALIZED" in statement else "indexed"
        kinds[key] = (statement, params)
    assert all(kinds.values()), list(kinds)
    with env.engine.connect() as conn:
        # 작은 표라 비용으로는 색인을 고르지 않는다. 정렬을 막아 색인 순서를 쓸 수 있는 질의만 색인을 쓰게 한다.
        conn.exec_driver_sql("SET enable_seqscan = off")
        conn.exec_driver_sql("SET enable_bitmapscan = off")
        conn.exec_driver_sql("SET enable_sort = off")
        plans = {k: "\n".join(r[0] for r in conn.exec_driver_sql("EXPLAIN " + s, p))
                 for k, (s, p) in kinds.items()}
    assert "search_vecs_hnsw_idx" in plans["indexed"]
    for key in ("exact", "accepted"):
        assert "search_vecs_hnsw_idx" not in plans[key], plans[key]


# -- H-T01 원문 검색: 짧은 토큰과 일반 토큰 ----------------------------------

def _fts(env, question, version, k, spaces=None):
    kw = {"version": version} if version is not None else {}
    return [h["source_id"] for h in env.docs.keyword_search(question, pack_ids=[PACK], limit=k, spaces=spaces, **kw)]


@pytest.mark.parametrize("question", ["alpha", "alpha zz"])
def test_both_keyword_sql_paths_match_the_oracle(env, question):
    """일반 토큰 SQL과 짧은 토큰 SQL 모두 수용 조건이 ``LIMIT`` 앞에 있다."""
    ids = crowded(env)
    plain(env, 1)
    scope = env.scope()
    full = _fts(env, question, None, 100)
    for k in (1, 2, 3):
        assert _fts(env, question, scope, k) == oracle(full, env.keep({ids["cur"]}), k)


@pytest.mark.parametrize("question", ["alpha", "alpha zz"])
def test_keyword_condition_reads_the_outer_row(env, question):
    """수용 조건은 바깥 행의 id로 판정한다. 같은 범위에 수용 개정본이 있어도 만료본과 다른 space 개정본은 없다."""
    s_ids, t_ids = legs._two_spaces(env)
    scope = env.scope()
    content = env.content_of()
    got = {content.get(i, i) for i in _fts(env, question, scope, 50, spaces=["resource"])}
    assert s_ids["cur"] in got
    assert not ({s_ids[k] for k in ("e1", "e2", "e3", "f1", "f2")} & got)
    assert t_ids["t-cur"] not in got


# -- H-T19 space -----------------------------------------------------------

def test_space_filter_keeps_accepted_revisions_of_the_space_in_every_leg(env):
    """``spaces=[S]``: 벡터와 원문에 S의 현재 개정본이 있고 T의 개정본은 없다. BM25는 저하 경로다."""
    s_ids, t_ids = legs._two_spaces(env)
    scope = env.scope()
    content = env.content_of()
    spaces = ["resource"]
    vec = [h.source_id for h in env.hybrid._vector_search("zz-near alpha", spaces, 3, pack_ids=[PACK],
                                                          warnings=[], version=scope)]
    fts = _fts(env, "alpha", scope, 3, spaces=spaces)
    for name, got in (("vector", vec), ("fts", fts)):
        cids = {content.get(i, i) for i in got}
        assert s_ids["cur"] in cids, name
        assert t_ids["t-cur"] not in cids, name
        assert not any(str(i).startswith("doc:t:") for i in got), name
    bm25, warnings = env.hybrid._bm25_search_with_warnings("alpha", spaces, 3, pack_ids=[PACK], version=scope)
    assert not any(str(h["node_id"]).startswith("vrev:") for h in bm25)
    assert warnings.count(DEGRADED_WARNING) == 1


def test_auto_pack_selection_follows_versions_and_spaces(env):
    """자동 선택의 탐침이 같은 좌표와 space 조건을 쓴다."""
    from opencrab.pack.read_scope import read_scope
    from opencrab.services.pack_selection import resolve_packs

    env.record(batch(rev("law:A:t", "t", "2025-01-01", None, "zz-near omega omega omega evidence",
                         space="evidence"), pack=PACK))
    env.record(batch(rev("law:A:s", "s", "2025-01-01", None, "zz-near omega resource"), pack=OTHER))

    def pick(spaces):
        sel = resolve_packs("omega", None, True, False, str(env.d), scope=read_scope(env.sql, env.principal),
                            raise_on_error=True, sql=env.sql, principal=env.principal, hybrid=env.hybrid,
                            spaces=spaces, version=env.scope())
        return [p["pack_id"] for p in sel.selected_packs]

    assert OTHER in pick(["resource"]) and PACK not in pick(["resource"])
    assert PACK in pick(["evidence"]) and OTHER not in pick(["evidence"])


# -- H-T01b 노드 BM25 저하 경로 ------------------------------------------------

def test_node_bm25_degrades_and_drops_revisions_only_with_versions(env, tmp_path, monkeypatch):
    """PostgreSQL에는 DB 노드 색인이 없다. 판본 범위는 개정본 적중이 없고 저하 경고 하나다. 판본 없는 범위는 경고가 없다."""
    ids = crowded(env)
    plain(env, 2)
    hits, warnings = env.hybrid._bm25_search_with_warnings("alpha", None, 5, pack_ids=[PACK], version=env.scope())
    assert hits and not any(str(h["node_id"]).startswith("vrev:") for h in hits)
    assert warnings.count(DEGRADED_WARNING) == 1
    assert ids["cur"] not in {h["node_id"] for h in hits}
    empty = PgSearchEnv(tmp_path / "plain", monkeypatch)
    try:
        plain(empty, 2)
        scope = empty.scope()
        assert scope is not None and scope.present is False
        _hits, warns = empty.hybrid._bm25_search_with_warnings("alpha", None, 5, pack_ids=[PACK], version=scope)
        assert DEGRADED_WARNING not in warns
    finally:
        empty.close()


# -- H-T11 판본 없는 범위와 설치 판정 ------------------------------------------

def _seed_legacy(e: PgSearchEnv) -> None:
    from opencrab.versions import owned

    for i in range(2):
        e.seed_node(f"plain:{i}", props={"summary": f"omega plain words {i}"})
        e.seed_source(f"doc:{i}", f"zz-mid omega plain source {i}", node_id=f"plain:{i}")
    with e.monkeypatch.context() as m:
        m.setattr(owned, "is_reserved", lambda value: False)
        e.seed_node("vrev:legacy", props={"summary": "omega legacy node"})
        e.seed_source("vrev:legacy", "zz-near omega legacy source", node_id="vrev:legacy")


def _legs(e: PgSearchEnv) -> dict[str, list]:
    return {
        "vector": [h.source_id for h in e.hybrid._vector_search("zz-near omega", None, 5, pack_ids=[PACK])],
        "fts": _fts(e, "omega", None, 10),
        "keyword": [i["node"].get("id") for i in e.hybrid.keyword_search("omega", pack_ids=[PACK], limit=10)],
    }


@pytest.mark.parametrize("state", ["absent", "partial"])
def test_store_without_version_rows_keeps_legacy_rows(tmp_path, monkeypatch, state):
    """판본 행이 없는 저장소(판본 표 없음, 설치가 불완전함)는 판본 저장소가 아니고 ``vrev:legacy``가 지금처럼 나온다."""
    e = PgSearchEnv(tmp_path / "s", monkeypatch, install=False)
    try:
        _seed_legacy(e)
        if state == "partial":
            # 판본 표 하나만 있고 판본 행은 없다. 예약 id가 있는 저장소는 설치가 거부한다.
            e.q("CREATE TABLE record_clock (id integer PRIMARY KEY)")
            assert e.state() == "partial"
        assert e.scope() is None
        with pytest.raises(ReadError, match="version_read_unavailable"):
            e.scope(valid_at="2025-01-01")
        resp = e.query("omega", limit=10)
        assert "as_of" not in resp and "error" not in resp
        for leg, got in _legs(e).items():
            assert "vrev:legacy" in got, leg
    finally:
        e.close()


def test_partial_install_with_version_rows_refuses_search(env):
    """판본을 기록한 뒤 보호 트리거 하나가 바뀐 불완전 설치는 검색을 거부한다. 조건 없는 검색으로 돌아가지 않는다."""
    crowded(env)
    env.q("DROP TRIGGER ver_trg_unit_upd ON result_units")
    with pytest.raises(ReadError, match="version_read_unavailable"):
        env.scope()
    resp = env.query("alpha", limit=10)
    assert resp.get("error") == "version_read_unavailable", resp


def test_unbound_stores_with_version_rows_refuse_search(env):
    """판본 행이 있는 저장소의 네 저장소가 한 저장소로 묶이지 않으면 검색을 거부한다."""
    from sqlalchemy import create_engine

    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
    from opencrab.stores.pg_vector_store import PgVectorStore

    crowded(env)
    other = create_engine(normalize_pg_url(env.url), connect_args=pg_connect_args(env.url))
    try:
        env.vec = PgVectorStore(other, env.vec._ef, dim=env.vec._dim, collection_name=env.vec._table)
        with pytest.raises(ReadError, match="version_read_unavailable"):
            env.scope()
    finally:
        other.dispose()


def test_installed_store_without_versions_answers_like_a_plain_store(tmp_path, monkeypatch):
    """판본을 설치했지만 범위의 판본이 0이면 결과가 같은 자료의 미설치 저장소와 같다."""
    a = PgSearchEnv(tmp_path / "a", monkeypatch, install=False)
    b = PgSearchEnv(tmp_path / "b", monkeypatch, install=True)
    try:
        for e in (a, b):
            for i in range(3):
                e.seed_node(f"plain:{i}", props={"summary": f"omega plain words {i}"})
                e.seed_source(f"doc:{i}", f"zz-mid omega plain source {i}", node_id=f"plain:{i}")
        ra, rb = a.query("omega", limit=10), b.query("omega", limit=10)
        assert [i["node_id"] for i in ra["results"]] == [i["node_id"] for i in rb["results"]]
        assert "as_of" not in rb
        assert b.scope().present is False
    finally:
        a.close()
        b.close()


def test_first_version_written_between_resolution_and_legs_is_not_returned(env):
    """표식이 거짓으로 정해진 뒤 레그 전에 쓴 첫 판본의 개정본 행이 결과에 없다."""
    for i in range(2):
        env.seed_node(f"plain:{i}", props={"summary": f"omega plain {i}"})
    real = env.hybrid._vector_search
    written: dict = {}

    def inject(*a, **k):
        if not written:
            out = env.record(batch(law_item("law:Z:1", "z", body="zz-near omega raced", valid_from="2025-01-01")))
            written["cid"] = out["items"][0]["content_id"]
        return real(*a, **k)

    env.hybrid._vector_search = inject
    resp = env.query("zz-near omega", limit=10)
    assert written and "error" not in resp
    assert not any(str(i["node_id"]).startswith("vrev:") for i in resp["results"])
    env.hybrid._vector_search = real
    assert written["cid"] in {i["node_id"] for i in env.query("zz-near omega", limit=10)["results"]}


# -- H-T13 기록선 변경 --------------------------------------------------------

def _rotate(env) -> None:
    env.q("ALTER TABLE record_clock DISABLE TRIGGER USER")
    env.q("UPDATE record_clock SET epoch = 'rotated-epoch'")
    env.q("ALTER TABLE record_clock ENABLE TRIGGER USER")


@pytest.mark.parametrize("leg", ["vector", "fts", "keyword", "expand", "blocks"])
def test_epoch_change_after_resolution_fails_every_leg(env, leg):
    """해석 뒤 레그 전에 기록선이 바뀌면 그 레그가 ``epoch_mismatch``다(REST 대체 검색 포함)."""
    ids = crowded(env)
    scope = env.scope()
    _rotate(env)
    with pytest.raises(VersionEpochMismatchError):
        if leg == "vector":
            env.vec.query("zz-near alpha", 3, {"pack_id": {"$in": [PACK]}}, version=scope.source_judge([PACK], None))
        elif leg == "fts":
            _fts(env, "alpha", scope, 3)
        elif leg == "keyword":
            env.graph.search_nodes("alpha", pack_ids=[PACK], limit=5, version=scope)
        elif leg == "expand":
            scope.expand([ids["cur"]], packs=[PACK], spaces=None, limit=3)
        else:
            scope.blocks([ids["cur"]])


def test_epoch_change_fails_the_whole_query(env, monkeypatch):
    crowded(env)
    real = env.hybrid._vector_search

    def rotate_then_search(*a, **k):
        _rotate(env)
        return real(*a, **k)

    monkeypatch.setattr(env.hybrid, "_vector_search", rotate_then_search)
    resp = env.query("alpha", limit=5)
    assert resp.get("error") == "epoch_mismatch", resp
