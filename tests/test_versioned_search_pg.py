"""PostgreSQL 혼합 검색의 시점 판본(#882, #810 계약 HS2 H-T15, H-T01b, H-T19, H-T20, H-T13).

SQLite 시험 본문(``test_versioned_search_response``, ``test_versioned_search_legs``)을 PostgreSQL 환경에서
그대로 다시 돌린다(H-T15). PostgreSQL에만 있는 경로(HNSW 후보, 원문 SQL 두 개, 설치 판정, 저장소 결속)는
이 파일의 시험이 따로 본다. 오라클은 6절의 성질이다. 같은 레그를 판본 조건 없이 넉넉한 한도로 불러 전체 순위를
얻고, 시험이 정한 수용 개정본만 남긴 뒤 상위 ``k``를 자른다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import math
import re
from contextlib import contextmanager

import pytest

from opencrab.versions import search
from opencrab.versions.coords import ReadError
from opencrab.versions.search import DEGRADED_WARNING, VersionEpochMismatchError
from tests import test_issue1120_migration_attributes as origin_tests
from tests import test_versioned_search_graph as graph_tests
from tests import test_versioned_search_legs as legs
from tests import test_versioned_search_response as response
from tests import test_versioned_search_window as window
from tests._version_env import PACK, batch, law_item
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



def _pg_edge(env, from_id: str, to_id: str) -> None:
    env.graph.upsert_edge("Document", from_id, "mentions", "Document", to_id, {"pack_id": PACK})


@pytest.fixture
def world(env):
    return graph_tests.build_world(env, _pg_edge)


# H-T02 그래프 결과의 엣지와 H-T09 도착: SQLite 시험 본문을 그대로 쓴다.
test_pinned_arrivals_pass_the_acceptance_condition = graph_tests.test_pinned_arrivals_pass_the_acceptance_condition
test_pinned_never_effective_revision_is_not_a_result = graph_tests.test_pinned_never_effective_revision_is_not_a_result
test_past_coordinates_change_the_pinned_arrivals = graph_tests.test_past_coordinates_change_the_pinned_arrivals
test_logical_target_with_two_jurisdictions_is_one_result_with_two_arrivals = (
    graph_tests.test_logical_target_with_two_jurisdictions_is_one_result_with_two_arrivals)
test_mixed_anchors_give_the_same_arrivals_in_both_orders = (
    graph_tests.test_mixed_anchors_give_the_same_arrivals_in_both_orders)
test_plain_anchor_does_not_reach_revisions = graph_tests.test_plain_anchor_does_not_reach_revisions
test_revision_anchor_expands_one_step_only = graph_tests.test_revision_anchor_expands_one_step_only
test_the_answer_has_the_arrivals_of_both_searches = graph_tests.test_the_answer_has_the_arrivals_of_both_searches
test_query_attaches_arrivals_after_the_merge = graph_tests.test_query_attaches_arrivals_after_the_merge
test_each_folded_revision_gives_its_own_origin = origin_tests.test_each_folded_revision_gives_its_own_origin
test_old_names_on_a_revision_follow_the_rule_of_its_space = (
    origin_tests.test_old_names_on_a_revision_follow_the_rule_of_its_space)


def test_plain_rows_with_a_reserved_name_do_not_get_an_origin(tmp_path, monkeypatch):
    env = PgSearchEnv(tmp_path / "plain", monkeypatch, install=False)
    try:
        origin_tests.check_plain_rows_with_a_reserved_name(env)
    finally:
        env.close()


def _read_range(env, locator: str) -> dict:
    from opencrab.auth import principal_scope
    from opencrab.mcp import tools

    env.monkeypatch.setattr(tools, "_get_context", env.context)
    with principal_scope(env.principal):
        return tools.dispatch_tool("ontology_get_source_range", {"source_locator": locator, "offset_bytes": 0,
                                                                 "length_bytes": 8000})


def test_past_coordinates_give_the_locator_bytes_of_the_revision_chosen_then(env):
    """H-T02: 과거 기록 시점 결과의 locator로 읽은 바이트가 그 좌표에서 고른 개정본의 원문이다."""
    words = " ".join(f"word{i}" for i in range(900))
    first = env.record(batch(law_item("law:R:2", "a", body=f"zz-near omega draft {words}", valid_from="2025-01-01")))
    vid = first["items"][0]["version_id"]
    seq1 = env.scalar("SELECT last_seq FROM record_clock")
    epoch = env.scalar("SELECT epoch FROM record_clock")
    env.record(batch(law_item("law:R:2", "a", body=f"zz-near omega fixed {words}", valid_from="2025-01-01",
                              expected=response.expected(env, vid))))
    for args, want, other in (({"known_seq": seq1, "epoch": epoch}, "draft", "fixed"), ({}, "fixed", "draft")):
        revs = response.revisions(env.query("omega", limit=5, **args))
        assert len(revs) == 1, revs
        locator = (next(iter(revs.values())).get("truncation") or {}).get("source_locator")
        assert locator, revs
        got = _read_range(env, locator)
        assert "error" not in got, got
        assert f"omega {want}" in got["text"] and f"omega {other}" not in got["text"]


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
    """#882 공개 개방: 각 공개 입구로 쓴 판본을 같은 저장소의 MCP, REST, CLI 검색이 모두 현재 판본으로 낸다."""
    from tests._version_entry import ADAPTERS

    old = ADAPTERS[entry](env, batch(law_item("law:E:1", "old", body="zz-near omega old entry",
                                              valid_from="2020-01-01", valid_to="2021-01-01")))
    cur = ADAPTERS[entry](env, batch(law_item("law:E:1", "cur", body="zz-mid omega current entry",
                                              valid_from="2021-01-01")))
    want = {cur["items"][0]["content_id"]}
    res = env.cli("omega", "--limit", "5")
    assert res.exit_code == 0, res.output
    for via, resp in (("mcp", env.query("omega", limit=5)), ("rest", env.rest("omega", limit=5)),
                      ("cli", json.loads(res.stdout))):
        assert window.rev_ids(resp) == want, via
    assert old["items"][0]["content_id"] not in window.rev_ids(env.query("omega", limit=5))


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


def _angle_embed(texts: list[str]) -> list[list[float]]:
    """표지어 ``zz-a<각도>``의 단위 벡터. 각도가 다르면 질의(각도 0)와의 코사인 거리가 모두 다르다."""
    out = []
    for text_ in texts:
        m = re.search(r"zz-a(\d+)", text_)
        r = math.radians(int(m.group(1)) if m else 89)
        out.append([math.cos(r), math.sin(r), 0.0])
    return out


def _exact_rank(env, question: str) -> list[str]:
    """색인을 쓰지 않는 정확 순위. 팩의 모든 벡터 행을 거리와 id 순으로 낸다."""
    from sqlalchemy import text

    from opencrab.stores.pg_vector_store import _to_pgvector_literal

    q = _to_pgvector_literal(env.vec._embed([question])[0])
    with env.engine.connect() as conn:
        conn.exec_driver_sql("SET LOCAL enable_indexscan = off")
        conn.exec_driver_sql("SET LOCAL enable_bitmapscan = off")
        plan = "\n".join(r[0] for r in conn.execute(text(
            f'EXPLAIN SELECT node_id FROM "{env.schema}".search_vecs WHERE pack_id = :p '
            "ORDER BY embedding <=> (:q)::vector, node_id"), {"p": PACK, "q": q}))
        assert "hnsw" not in plan, plan
        return [r[0] for r in conn.execute(text(
            f'SELECT node_id FROM "{env.schema}".search_vecs WHERE pack_id = :p '
            "ORDER BY embedding <=> (:q)::vector, node_id"), {"p": PACK, "q": q})]


@contextmanager
def _forced_index(env, **gucs: str):
    """이 엔진의 연결이 순차 탐색, 비트맵 탐색과 정렬 대신 색인을 쓰게 한다. 끝나면 설정을 되돌린다."""
    from sqlalchemy import event

    settings = {"enable_seqscan": "off", "enable_bitmapscan": "off", "enable_sort": "off", **gucs}

    def on(dbapi, record, proxy):
        with dbapi.cursor() as cur:
            for name, value in settings.items():
                cur.execute(f"SET {name} = {value}")
        dbapi.commit()

    def off(dbapi, record):
        if dbapi is None:
            return
        with dbapi.cursor() as cur:
            for name in settings:
                cur.execute(f"RESET {name}")
        dbapi.commit()

    env.engine.dispose()
    event.listen(env.engine.pool, "checkout", on)
    event.listen(env.engine.pool, "checkin", off)
    try:
        yield
    finally:
        event.remove(env.engine.pool, "checkout", on)
        event.remove(env.engine.pool, "checkin", off)
        env.engine.dispose()


@pytest.mark.parametrize("case", ["iterative", "scan_limit", "no_iterative"])
def test_vector_crowding_beyond_the_index_candidates_matches_an_exact_oracle(env, monkeypatch, case):
    """H-T15 HNSW 혼잡: 질의에 더 가까운 만료 판본 30개와 다른 space의 일반 행 200개가 색인 후보를 채운다.

    실제 질의가 HNSW 색인을 쓰도록 강제하고 계획에서 확인한다. 오라클은 색인을 쓰지 않는 정확 순위다.
    ``spaces=["resource"]``의 일반 행 다섯은 걸러지는 행 230개보다 멀다. 반복 탐색은 그 다섯을 색인에서 얻는다.
    탐색 상한(``hnsw.max_scan_tuples`` 1)이나 반복 탐색 없음에서는 색인이 ``n``개보다 적게 낼 수 있고, 그때
    정확 대체가 돈다. 모든 경우에 결과가 오라클과 같다.
    """
    from sqlalchemy import event

    with env.engine.connect() as conn:
        iterative = env.vec._iterative_scan(conn)
    if case != "no_iterative" and not iterative:
        pytest.skip("pgvector before 0.8 has no iterative index scan")
    monkeypatch.setattr(env.vec, "_ef", _angle_embed)
    specs = [(f"e{i:02d}", f"{1990 + i}-01-01", f"{1991 + i}-01-01", f"zz-a{i + 1} alpha crowd {i}")
             for i in range(30)]
    specs.append(("cur", "2023-01-01", "2031-01-01", "zz-a35 alpha current"))
    ids = crowded(env, specs=specs)
    for i in range(200):
        env.seed_source(f"doc:ev:{i:03d}", f"zz-a{36 + i % 4} alpha evidence {i}", space="evidence")
    for i in range(5):
        env.seed_source(f"doc:g:{i}", f"zz-a{40 + i} alpha general {i}")
    monkeypatch.setattr(env.vec, "_ef_search", 1)
    if case == "no_iterative":
        monkeypatch.setattr(type(env.vec), "_iterative_scan", lambda self, conn: False)
    full = _exact_rank(env, "zz-a0 alpha")
    assert all(i.startswith("vrev:") for i in full[:30]), full
    accepted = env.keep({ids["cur"]})

    def keep(row_id: str) -> bool:
        return not row_id.startswith("doc:ev:") and accepted(row_id)

    calls = _judge_calls(env, monkeypatch)
    scope = env.scope()
    indexed: list[tuple[str, dict, int]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "<=>" in statement and "MATERIALIZED" not in statement and not statement.startswith("EXPLAIN"):
            indexed.append((statement, parameters, cursor.rowcount))

    gucs = {"hnsw.max_scan_tuples": "1"} if case == "scan_limit" else {}
    ks = (1, 3, 5)
    with _forced_index(env, **gucs):
        event.listen(env.engine, "after_cursor_execute", capture)
        try:
            for k in ks:
                got = [h.source_id for h in env.hybrid._vector_search("zz-a0 alpha", ["resource"], k,
                                                                       pack_ids=[PACK], warnings=[], version=scope)]
                assert got == oracle(full, keep, k), (k, got)
        finally:
            event.remove(env.engine, "after_cursor_execute", capture)
        assert len(indexed) == len(ks), [r[2] for r in indexed]
        with env.engine.connect() as conn:
            plan = "\n".join(r[0] for r in conn.exec_driver_sql("EXPLAIN " + indexed[-1][0], indexed[-1][1]))
        assert "search_vecs_hnsw_idx" in plan, plan
    # 대체는 색인 질의가 n개보다 적은 행을 낸 호출에서만 돈다. 탐색 상한과 반복 탐색 없음에서 색인이 몇 행을
    # 내는지는 pgvector 판과 색인 구조에 따라 다르다. 그래서 그 두 경우는 행 수를 고정하지 않고, 관측한 행 수와
    # 대체 실행이 맞는지와 결과가 오라클과 같은지만 본다.
    with env.engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT extversion FROM pg_extension WHERE extname = 'vector'").scalar()
    counts = [r[2] for r in indexed]
    exact = [c["exact"] for c in calls]
    assert exact == [int(n < k) for n, k in zip(counts, ks)], (version, counts, exact)
    if case == "iterative":
        assert counts == list(ks), (version, counts)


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


# -- H-T01 원문 검색 --------------------------------------------------------

def _fts(env, question, version, k, spaces=None):
    kw = {"version": version} if version is not None else {}
    return [h["source_id"] for h in env.docs.keyword_search(question, pack_ids=[PACK], limit=k, spaces=spaces, **kw)]


@pytest.mark.parametrize("question", ["alpha", "alpha zz"])
def test_the_keyword_search_matches_the_oracle(env, question):
    """수용 조건이 ``LIMIT`` 앞에 있다."""
    ids = crowded(env)
    plain(env, 1)
    scope = env.scope()
    full = _fts(env, question, None, 100)
    for k in (1, 2, 3):
        assert _fts(env, question, scope, k) == oracle(full, env.keep({ids["cur"]}), k)


def test_a_revision_out_of_the_answer_still_counts_for_the_weight_of_a_word(env):
    """수용되지 않은 개정본을 빼고 세면 ``alpha``가 ``omega``보다 드물어져 순서가 뒤집힌다(H-04, #1113)."""
    ids = crowded(env)
    for i in range(2):
        env.seed_node(f"omega:{i}", pack=PACK, props={"summary": f"omega {i}"})
        env.seed_source(f"doc:omega:{i}", f"omega words {i}", pack=PACK, node_id=f"omega:{i}")
    full = _fts(env, "alpha omega", None, 100)
    assert set(full[:2]) == {"doc:omega:0", "doc:omega:1"} and len(full) > 5
    for k in (1, 2, 3):
        assert _fts(env, "alpha omega", env.scope(), k) == oracle(full, env.keep({ids["cur"]}), k)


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


def test_node_bm25_window_overflow_drops_revisions_and_keeps_plain_hits(env, monkeypatch):
    """H-T01b 창 초과: 현재 판본을 먼저 쓰고 만료와 미래 판본이 메모리 창(#506)을 채워 현재 판본을 창 밖으로 민다.

    판본 범위의 결과에는 개정본 적중이 없고 저하 경고가 하나다. 개정본이 아닌 적중은 판본 조건 없는 메모리 순위에서
    개정본을 뺀 오라클과 같다.
    """
    from opencrab.ontology import query as query_mod

    first = crowded(env, specs=[SPECS[3]])
    later = crowded(env, specs=[x for x in SPECS if x[0] != "cur"])
    plain(env, 2)
    rows = env.q(f'SELECT node_id, COALESCE(LENGTH(CAST(properties AS TEXT)), 0) FROM "{env.schema}".doc_nodes '
                 "ORDER BY updated_at DESC, space, node_id")
    order = [r[0] for r in rows]
    budget = sum(r[1] for r in rows[:order.index(first["cur"])])
    win = {n["node_id"] for n in env.docs.list_nodes_within_budget(limit=1000, max_chars=budget)}
    assert first["cur"] not in win and later["e1"] in win and f"plain:{PACK}:0" in win
    monkeypatch.setattr(query_mod, "_bm25_window_limits", lambda: (budget, None))
    hits, warns = env.hybrid._bm25_search_with_warnings("alpha", None, 3, pack_ids=[PACK], version=env.scope())
    base, base_warns = env.hybrid._bm25_search_with_warnings("alpha", None, 100, pack_ids=[PACK])
    ranked = [h["node_id"] for h in base]
    assert all(i.startswith("vrev:") for i in ranked[:3]), ranked
    assert first["cur"] not in ranked
    assert not any(h["node_id"].startswith("vrev:") for h in hits)
    assert warns.count(DEGRADED_WARNING) == 1 and DEGRADED_WARNING not in base_warns
    assert hits and [h["node_id"] for h in hits] == oracle(ranked, lambda i: not i.startswith("vrev:"), 3)


# -- 리터럴 조각과 같은 스냅숏 -------------------------------------------------

def test_space_value_with_a_colon_is_a_literal_in_every_leg(env):
    """space 값의 콜론은 바인드 자리가 아니다. 없는 space ``a :b``를 더해도 세 레그의 결과가 같다."""
    crowded(env)
    plain(env, 1)
    scope = env.scope()

    def legs_(spaces):
        return {
            "vector": [h.source_id for h in env.hybrid._vector_search("zz-near alpha", spaces, 3, pack_ids=[PACK],
                                                                      warnings=[], version=scope)],
            "fts": _fts(env, "alpha", scope, 3, spaces=spaces),
            "keyword": [r["props"].get("id") for r in
                        env.graph.search_nodes("alpha", pack_ids=[PACK], spaces=spaces, limit=5, version=scope)],
        }

    want = legs_(["resource"])
    assert any(str(i).startswith("vrev:") for got in want.values() for i in got), want
    assert legs_(["resource", "a :b"]) == want


@pytest.mark.parametrize("leg", ["vector", "fts", "keyword"])
def test_each_leg_reads_the_snapshot_of_its_record_line_check(env, monkeypatch, leg):
    """레그의 기록선 확인과 검색은 한 연결의 한 스냅숏이다. 확인 직후 다른 연결이 커밋한 행은 그 레그에 없다."""
    crowded(env)
    scope = env.scope()
    real = search.VersionScope.check_epoch
    done: list[bool] = []

    def check_then_write(self, conn):
        real(self, conn)
        if not done:
            done.append(True)
            env.seed_node("plain:late", props={"summary": "zz-near alpha alpha alpha late"})
            env.seed_source("doc:late", "zz-near alpha alpha alpha late", node_id="plain:late")

    monkeypatch.setattr(search.VersionScope, "check_epoch", check_then_write)
    if leg == "vector":
        got = [h["id"] for h in env.vec.query("zz-near alpha", 10, {"pack_id": {"$in": [PACK]}},
                                               version=scope.source_judge([PACK], None))]
    elif leg == "fts":
        got = _fts(env, "alpha", scope, 10)
    else:
        got = [r["props"].get("id") for r in
               env.graph.search_nodes("alpha", pack_ids=[PACK], limit=10, version=scope)]
    assert done
    assert "plain:late" not in got and "doc:late" not in got, got
    monkeypatch.setattr(search.VersionScope, "check_epoch", real)
    late = {"vector": [h["id"] for h in env.vec.query("zz-near alpha", 10, {"pack_id": {"$in": [PACK]}},
                                                       version=env.scope().source_judge([PACK], None))],
            "fts": _fts(env, "alpha", env.scope(), 10),
            "keyword": [r["props"].get("id") for r in
                        env.graph.search_nodes("alpha", pack_ids=[PACK], limit=10, version=env.scope())]}[leg]
    assert {"plain:late", "doc:late"} & set(late), late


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


def _admin(env, sql: str) -> None:
    from sqlalchemy import text

    with env._admin.begin() as conn:
        conn.execute(text(sql))


@contextmanager
def _extra_schema(env, prefix: str):
    """시험 DB에 고유 이름 스키마 하나를 만들고 끝나면 지운다."""
    import uuid

    schema = f"{prefix}_{uuid.uuid4().hex[:10]}"
    _admin(env, f'CREATE SCHEMA "{schema}"')
    try:
        yield schema
    finally:
        _admin(env, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.mark.parametrize("swap", ["graph", "docs"])
def test_store_swapped_to_another_schema_refuses_search(env, swap):
    """판본을 기록한 저장소의 한 저장소만 미설치 스키마로 바꾸면 만료와 미래 판본을 내지 않고 검색을 거부한다."""
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    crowded(env)
    with _extra_schema(env, "t882x") as schema:
        store = {"graph": PGGraphStore, "docs": PgDocStore}[swap](env.engine, schema=schema)
        assert store.available
        setattr(env, swap, store)
        env.hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
        with pytest.raises(ReadError, match="version_read_unavailable"):
            env.scope()
        resp = env.query("alpha", limit=10)
        assert resp.get("error") == "version_read_unavailable", resp


def test_shadow_vector_table_earlier_in_the_search_path_refuses_search(env):
    """검색 경로 앞 스키마의 같은 이름 벡터 표는 판본 배치가 아니다. 그 표를 읽지 않고 검색을 거부한다."""
    from sqlalchemy import create_engine, event

    from opencrab.ontology.query import HybridQuery
    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from opencrab.stores.sql_store import SQLStore

    crowded(env)
    with _extra_schema(env, "t882s") as shadow:
        _admin(env, f'CREATE TABLE "{shadow}".search_vecs (LIKE "{env.schema}".search_vecs INCLUDING ALL)')
        engine = create_engine(normalize_pg_url(env.url), connect_args=pg_connect_args(env.url))

        def path(dbapi, record):
            with dbapi.cursor() as cur:
                cur.execute(f'SET search_path = "{shadow}", "{env.schema}", public')
            dbapi.commit()

        event.listen(engine, "connect", path)
        try:
            env.vec = PgVectorStore(engine, env.vec._ef, dim=env.vec._dim, collection_name="search_vecs")
            env.vec.upsert_texts(["zz-near alpha shadow"], [{"pack_id": PACK, "space": "resource"}], ["doc:shadow"])
            env.graph = PGGraphStore(engine, schema=env.schema)
            env.docs = PgDocStore(engine, schema=env.schema)
            env.sql = SQLStore(env.url, engine=engine)
            env.hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
            assert all(s.available for s in (env.vec, env.graph, env.docs, env.sql))
            with pytest.raises(ReadError, match="version_read_unavailable"):
                env.scope()
            resp = env.query("alpha", limit=10)
            assert resp.get("error") == "version_read_unavailable", resp
        finally:
            engine.dispose()


def test_missing_vector_protection_trigger_refuses_search(env):
    """벡터 보호 트리거 하나가 없으면 판본 배치가 아니다. 판본 행이 있으므로 검색을 거부한다."""
    crowded(env)
    name = env.q("SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n "
                 "ON n.oid = c.relnamespace WHERE n.nspname = :s AND c.relname = 'search_vecs' "
                 "AND NOT t.tgisinternal ORDER BY t.tgname LIMIT 1", s=env.schema)[0][0]
    env.q(f'DROP TRIGGER "{name}" ON search_vecs')
    with pytest.raises(ReadError, match="version_read_unavailable"):
        env.scope()


def test_dropped_versions_table_with_other_version_rows_refuses_search(env):
    """``versions`` 표만 없어진 불완전 설치에도 다른 판본 표의 행이 있으면 검색을 거부한다(판정 P4 재현)."""
    crowded(env)
    env.q("DROP TABLE versions CASCADE")
    assert env.state() == "partial"
    with pytest.raises(ReadError, match="version_read_unavailable"):
        env.scope()
    resp = env.query("alpha", limit=10)
    assert resp.get("error") == "version_read_unavailable", resp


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
    real = env.hybrid._bm25_search_with_warnings
    written: dict = {}

    def inject(*a, **k):
        if not written:
            out = env.record(batch(law_item("law:Z:1", "z", body="zz-near omega raced", valid_from="2025-01-01")))
            written["cid"] = out["items"][0]["content_id"]
        return real(*a, **k)

    env.hybrid._bm25_search_with_warnings = inject
    resp = env.query("zz-near omega", limit=10)
    assert written and "error" not in resp
    assert not any(str(i["node_id"]).startswith("vrev:") for i in resp["results"])
    env.hybrid._bm25_search_with_warnings = real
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


def test_epoch_change_before_a_failed_vector_search_fails_the_whole_query(env, monkeypatch):
    """낱말 검색이 먼저 읽고(#1254), 그 뒤에 기록선이 바뀌고, 의미 검색은 임베딩이 없어 아무것도 읽지 못한다."""
    crowded(env)
    env.seed_node("plain:kappa", props={"summary": "kappa plain words"})

    def no_embedding(texts):
        raise RuntimeError("no embedding server")

    monkeypatch.setattr(env.vec, "_ef", no_embedding)
    assert [r["node_id"] for r in env.query("kappa", limit=5)["results"]] == ["plain:kappa"]
    real = env.hybrid._vector_search

    def rotate_then_search(*a, **k):
        _rotate(env)
        return real(*a, **k)

    monkeypatch.setattr(env.hybrid, "_vector_search", rotate_then_search)
    resp = env.query("kappa", limit=5)
    assert resp.get("error") == "epoch_mismatch", resp


def test_epoch_change_fails_the_whole_query(env, monkeypatch):
    crowded(env)
    real = env.hybrid._vector_search

    def rotate_then_search(*a, **k):
        _rotate(env)
        return real(*a, **k)

    monkeypatch.setattr(env.hybrid, "_vector_search", rotate_then_search)
    resp = env.query("alpha", limit=5)
    assert resp.get("error") == "epoch_mismatch", resp
