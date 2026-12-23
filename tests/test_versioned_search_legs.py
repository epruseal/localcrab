"""레그별 판본 수용(#842, #810 계약 HS1 H-T01, H-T01b, H-T10, H-T17, H-T19, H-T20).

오라클은 6절의 성질이다. 같은 레그를 판본 조건 없이 넉넉한 한도로 불러 같은 통계의 전체 순위를 얻고, 시험이 정한
수용 개정본만 남긴 뒤 상위 ``k``를 자른다. 혼잡 자료는 만료와 미래 판본이 질의에 더 가깝고 현재 판본은 점수가
낮다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from opencrab.ontology import query as query_mod
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import sqlite_vec_store as vec_mod
from opencrab.versions.search import DEGRADED_WARNING
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_search_env import SearchEnv, oracle

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

CROWD = "zz-near alpha alpha alpha beta crowd"
CURRENT = "zz-mid alpha gamma delta epsilon zeta eta theta iota current"
# (version_key, valid_from, valid_to, body). 고정 시각(2030-01-01)에 cur만 유효하다.
SPECS = [
    ("e1", "2020-01-01", "2021-01-01", CROWD + " one"),
    ("e2", "2021-01-01", "2022-01-01", CROWD + " two"),
    ("e3", "2022-01-01", "2023-01-01", CROWD + " three"),
    ("cur", "2023-01-01", "2031-01-01", CURRENT),
    ("f1", "2031-01-01", "2032-01-01", CROWD + " four"),
    ("f2", "2032-01-01", None, CROWD + " five"),
]


def rev(logical: str, vk: str, vf: str, vt: str | None, body: str, *, space: str = "resource") -> dict:
    item = law_item(logical, vk, body=body, valid_from=vf, valid_to=vt)
    item["content"]["properties"]["summary"] = body
    item["target"]["space"] = space
    if space == "evidence":
        item["target"]["node_type"] = item["content"]["node_type"] = "TextUnit"
    return item


def crowded(env: SearchEnv, *, pack: str = PACK, logical: str = "law:L:art3", space: str = "resource",
            specs=SPECS) -> dict[str, str]:
    out = env.record(batch(*(rev(logical, *s, space=space) for s in specs), pack=pack))
    return {s[0]: item["content_id"] for s, item in zip(specs, out["items"])}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch)
    yield e
    e.close()


def plain(env: SearchEnv, n: int = 1, *, pack: str = PACK) -> None:
    for i in range(n):
        env.seed_node(f"plain:{pack}:{i}", pack=pack, props={"summary": f"alpha plain words {i}"})
        env.seed_source(f"doc:{pack}:{i}", f"zz-far alpha plain words {i}", pack=pack, node_id=f"plain:{pack}:{i}")


# -- 벡터 ---------------------------------------------------------------------

def _vector_ids(env, version, k, packs=(PACK,), spaces=None):
    hits = env.hybrid._vector_search("zz-near alpha", spaces, k, pack_ids=list(packs), warnings=[],
                                     **({"version": version} if version is not None else {}))
    return [h.source_id for h in hits]


@pytest.mark.parametrize("path", ["cut", "fallback", "global"])
def test_vector_leg_matches_oracle_under_crowding(env, monkeypatch, path):
    """H-T01 벡터: 잘린 KNN 안, 잘림 뒤 정확 대체(#739), 33팩 넘는 전역 경로 모두 오라클과 같다."""
    ids = crowded(env)
    plain(env, 2)
    packs = [PACK] + ([f"zz{i:02d}" for i in range(40)] if path == "global" else [])
    calls = {"matching": 0}
    real = vec_mod.SqliteVecStore._knn_matching

    def spy(self, *a, **k):
        calls["matching"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(vec_mod.SqliteVecStore, "_knn_matching", spy)
    if path == "fallback":
        monkeypatch.setattr(vec_mod, "_version_fetch_k", lambda n: max(int(n), 1))
    scope = env.scope()
    k = 2
    full = _vector_ids(env, None, 100, packs)
    expected = oracle(full, env.keep({ids["cur"]}), k)
    got = _vector_ids(env, scope, k, packs)
    assert got == expected
    assert ids["cur"] in got
    if path == "fallback":
        assert calls["matching"] >= 1
    if path == "cut":
        assert calls["matching"] == 0


def test_vector_ann_scope_candidates_take_accepted_rows_only(tmp_path, monkeypatch):
    """H-T01 ANN 범위 후보: 비트 열과 ``ann="binary"`` 저장소의 전역 경로가 만료와 미래 판본을 내지 않는다."""
    e = SearchEnv(tmp_path / "ann", monkeypatch, ann=True)
    try:
        ids = crowded(e)
        plain(e, 2)
        packs = [PACK] + [f"zz{i:02d}" for i in range(40)]
        calls = {"scoped": 0}
        real = vec_mod.SqliteVecStore._scoped_candidates

        def spy(self, *a, **k):
            calls["scoped"] += 1
            return real(self, *a, **k)

        monkeypatch.setattr(vec_mod.SqliteVecStore, "_scoped_candidates", spy)
        got = _vector_ids(e, e.scope(), 3, packs)
        assert calls["scoped"] >= 1
        keep = e.keep({ids["cur"]})
        assert all(keep(i) for i in got)
        assert ids["cur"] in got
    finally:
        e.close()


def test_vector_leg_without_versions_in_scope_only_drops_revision_prefix(env):
    """표식이 거짓인 범위(판본 0)는 접두사 조건뿐이고 결과가 판본 조건 없는 호출과 같다."""
    plain(env, 3)
    scope = env.scope()
    assert scope is not None and scope.present is False
    assert _vector_ids(env, scope, 3) == _vector_ids(env, None, 3)


# -- 노드 BM25(DB 색인) ------------------------------------------------------

def _ready(env) -> None:
    # 단일 파일의 쓰기는 색인 항목을 같은 단위에서 고친다(보호 단위 밖 채우기는 거부된다).
    assert env.docs.node_bm25_ready() is True


def _bm25_ids(env, version, k, *, per_pack=False, packs=(PACK,)):
    res = env.docs.node_bm25_search("alpha", pack_ids=list(packs), limit=k, per_pack=per_pack,
                                    **({"version": version} if version is not None else {}))
    assert res is not None
    hits, _ = res
    if per_pack:
        return {p: [h["node_id"] for h in hs] for p, hs in hits.items()}
    return [h["node_id"] for h in hits]


@pytest.mark.parametrize("mode", ["full", "prune"])
def test_node_bm25_db_leg_matches_oracle_under_crowding(env, monkeypatch, caplog, mode):
    """H-T01 BM25: DB 전체 계산과 가지치기 모두 오라클과 같다."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    monkeypatch.setenv("OPENCRAB_BM25_CACHE", "0")
    selected = {"n": 0}
    if mode == "prune":
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
        monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
        real = prune.select

        def spy(*a, **k):
            selected["n"] += 1
            return real(*a, **k)

        monkeypatch.setattr(prune, "select", spy)
    else:
        monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    ids = crowded(env)
    plain(env, 1)
    _ready(env)
    scope = env.scope()
    full = _bm25_ids(env, None, 100)
    k = 2
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=nbm.__name__):
        got = _bm25_ids(env, scope, k)
    assert got == oracle(full, env.keep({ids["cur"]}), k)
    assert ids["cur"] in got
    if mode == "prune":
        assert selected["n"] >= 1
        # 가지치기가 후보 조건을 자르기 전에 걸면 일관성 검사의 대체(전체 계산)가 없다.
        assert not [r for r in caplog.records if "fell back to the full scan" in r.getMessage()]


def test_node_bm25_score_does_not_depend_on_coordinates(env, monkeypatch):
    """H-T17: 좌표만 다른 두 질의가 같은 개정본 문서를 내면 그 점수가 같다(10.1절)."""
    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    specs = [("old", "2020-01-01", "2025-01-01", "alpha shared words"),
             ("new", "2025-01-01", None, "alpha other words")]
    ids = crowded(env, specs=specs)
    other = crowded(env, logical="law:L:art9", specs=[("x", "2020-01-01", None, "alpha stable text")])
    _ready(env)

    def scores(scope):
        res = env.docs.node_bm25_search("alpha", pack_ids=[PACK], limit=10, version=scope)
        return {h["node_id"]: h["score"] for h in res[0]}

    now = scores(env.scope())
    past = scores(env.scope(valid_at="2022-06-01"))
    assert ids["new"] in now and ids["old"] in past
    assert ids["old"] not in now and ids["new"] not in past
    assert now[other["x"]] == past[other["x"]]


# -- FTS -----------------------------------------------------------------------

def _fts_ids(env, version, k, *, per_pack=False, packs=(PACK,)):
    kw = {"version": version} if version is not None else {}
    if per_pack:
        got = env.docs.keyword_search_per_pack("alpha", pack_ids=list(packs), per_pack_limit=k, **kw)
        return {p: [h["source_id"] for h in hs] for p, hs in got.items()}
    return [h["source_id"] for h in env.docs.keyword_search("alpha", pack_ids=list(packs), limit=k, **kw)]


def test_fts_leg_matches_oracle_under_crowding(env):
    """H-T01 FTS 단일 호출."""
    ids = crowded(env)
    plain(env, 1)
    scope = env.scope()
    full = _fts_ids(env, None, 100)
    got = _fts_ids(env, scope, 2)
    assert got == oracle(full, env.keep({ids["cur"]}), 2)
    assert ids["cur"] in {env.content_of().get(g) for g in got}


def test_fts_per_pack_leg_matches_oracle_under_crowding(env):
    """H-T01 FTS 팩별 호출. 팩마다 같은 통계의 전체 순위에서 수용 행만 남겨 자른 목록과 같다."""
    ids_a = crowded(env)
    ids_b = crowded(env, pack=OTHER, logical="law:L:art5")
    plain(env, 1)
    plain(env, 1, pack=OTHER)
    packs = (PACK, OTHER)
    scope = env.scope()
    full = _fts_ids(env, None, 100, per_pack=True, packs=packs)
    got = _fts_ids(env, scope, 2, per_pack=True, packs=packs)
    keep = env.keep({ids_a["cur"], ids_b["cur"]})
    for pack in packs:
        assert got[pack] == oracle(full[pack], keep, 2)
    content = env.content_of()
    assert ids_a["cur"] in {content.get(i) for i in got[PACK]}
    assert ids_b["cur"] in {content.get(i) for i in got[OTHER]}


# -- 메모리 BM25 창(H-T01b) ---------------------------------------------------

def _memory_leg(env, scope, monkeypatch, *, case, limit=3):
    """DB 색인을 못 쓰는 경우 하나를 만들고 BM25 레그를 부른다."""
    if case == "env_off":
        monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    elif case == "not_ready":
        monkeypatch.setattr(type(env.docs), "node_bm25_ready", lambda self: False)
    elif case == "not_ready_error":
        def raise_not_ready(*a, **k):
            raise nbm.NotReadyError

        monkeypatch.setattr(nbm, "search", raise_not_ready)
    elif case == "search_error":
        def boom(*a, **k):
            raise RuntimeError("synthetic search failure")

        monkeypatch.setattr(nbm, "search", boom)
    kw = {"version": scope} if scope is not None else {}
    return env.hybrid._bm25_search_with_warnings("alpha", None, limit, pack_ids=[PACK], **kw)


def _window_env(env, monkeypatch):
    """현재 판본을 먼저 쓰고 미래와 만료 판본을 뒤에 써서 메모리 창(#506)을 넘긴다."""
    first = crowded(env, specs=[SPECS[3]])
    later = crowded(env, specs=[s for s in SPECS if s[0] != "cur"])
    plain(env, 2)
    # 창 예산은 현재 판본 앞(최근 쪽) 행들의 속성 길이 합이다. 그래서 창이 현재 판본에서 끊긴다.
    rows = env.conn.execute("SELECT node_id, COALESCE(LENGTH(CAST(properties AS TEXT)), 0) FROM doc_nodes "
                            "ORDER BY updated_at DESC, space, node_id").fetchall()
    order = [r[0] for r in rows]
    budget = sum(r[1] for r in rows[:order.index(first["cur"])])
    window = {n["node_id"] for n in env.docs.list_nodes_within_budget(limit=1000, max_chars=budget)}
    assert first["cur"] not in window and later["e1"] in window and f"plain:{PACK}:0" in window
    monkeypatch.setattr(query_mod, "_bm25_window_limits", lambda: (budget, None))
    return {**first, **later}


@pytest.mark.parametrize("case", ["env_off", "not_ready", "not_ready_error"])
def test_memory_bm25_path_drops_revisions_and_warns(env, monkeypatch, case):
    """H-T01b: DB 색인을 못 쓰면 개정본 적중이 없고 저하 경고가 하나다. 개정본이 아닌 적중은 판본 조건 없는
    메모리 경로와 같다."""
    _window_env(env, monkeypatch)
    scope = env.scope()
    hits, warns = _memory_leg(env, scope, monkeypatch, case=case)
    assert not any(h["node_id"].startswith("vrev:") for h in hits)
    assert warns.count(DEGRADED_WARNING) == 1
    base, base_warns = _memory_leg(env, None, monkeypatch, case=case, limit=100)
    ranked = [h["node_id"] for h in base]
    # 혼잡 대조: 판본 조건 없는 메모리 순위의 상위 3은 개정본이 차지한다.
    assert all(i.startswith("vrev:") for i in ranked[:3]), ranked
    assert hits and [h["node_id"] for h in hits] == oracle(ranked, lambda i: not i.startswith("vrev:"), 3)
    assert DEGRADED_WARNING not in base_warns


def test_memory_bm25_db_index_keeps_current_revision_past_the_window(env, monkeypatch):
    """H-T01b: DB 색인이 있으면 창을 넘겨 쓴 현재 판본이 BM25 결과에 있고 오라클과 같다."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    ids = _window_env(env, monkeypatch)
    _ready(env)
    scope = env.scope()
    hits, warns = env.hybrid._bm25_search_with_warnings("alpha", None, 3, pack_ids=[PACK], version=scope)
    got = [h["node_id"] for h in hits]
    assert ids["cur"] in got
    assert got == oracle(_bm25_ids(env, None, 100), env.keep({ids["cur"]}), 3)
    assert DEGRADED_WARNING not in warns


def test_memory_bm25_search_error_keeps_the_unavailable_warning_only(env, monkeypatch):
    """H-T01b: DB 색인 검색 예외는 지금처럼 적중 없음과 ``UNAVAILABLE_WARNING`` 하나다. 저하 경고는 없다."""
    _window_env(env, monkeypatch)
    _ready(env)
    hits, warns = _memory_leg(env, env.scope(), monkeypatch, case="search_error")
    assert hits == []
    assert warns == [nbm.UNAVAILABLE_WARNING]


def test_memory_bm25_without_versions_has_no_warning(env, monkeypatch):
    """H-T01b 대조군: 판본 없는 범위는 경고 없이 지금과 같다."""
    plain(env, 3)
    scope = env.scope()
    assert scope.present is False
    hits, warns = _memory_leg(env, scope, monkeypatch, case="env_off")
    base, base_warns = _memory_leg(env, None, monkeypatch, case="env_off")
    assert [h["node_id"] for h in hits] == [h["node_id"] for h in base]
    assert warns == base_warns and DEGRADED_WARNING not in warns


# -- 자동 선택(H-T10) ----------------------------------------------------------

def test_auto_pack_selection_picks_the_pack_with_the_current_version(env, monkeypatch):
    """H-T10: 팩 X에는 맞는 만료 판본만, 팩 Y에는 맞는 현재 판본이 있으면 탐침이 Y를 고른다."""
    from opencrab.services.pack_selection import resolve_packs

    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    crowded(env, pack=PACK, specs=[("old", "2020-01-01", "2021-01-01", "zz-near omega omega omega")])
    crowded(env, pack=OTHER, logical="law:L:art7",
            specs=[("now", "2025-01-01", None, "zz-near omega current")])
    _ready(env)
    from opencrab.pack.read_scope import read_scope

    def pick(version):
        sel = resolve_packs("omega", None, True, False, str(env.d), scope=read_scope(env.sql, env.principal),
                            raise_on_error=True, sql=env.sql, principal=env.principal, hybrid=env.hybrid,
                            graph=env.graph,
                            **({"version": version} if version is not None else {}))
        return [p["pack_id"] for p in sel.selected_packs]

    got = pick(env.scope())
    assert OTHER in got and PACK not in got
    # 대조: 판본 조건이 없으면 만료 판본의 높은 점수로 X를 고른다.
    assert PACK in pick(None)


# -- space(H-T19) --------------------------------------------------------------

def _two_spaces(env):
    s_ids = crowded(env)
    t_ids = crowded(env, logical="law:L:art4", space="evidence",
                    specs=[("t-cur", "2023-01-01", None, "zz-close alpha alpha evidence current")])
    for i in range(3):
        env.seed_source(f"doc:t:{i}", f"zz-near alpha alpha alpha evidence plain {i}", space="evidence")
    env.seed_source("doc:s:0", "zz-far alpha resource plain", space="resource")
    return s_ids, t_ids


def test_space_filter_keeps_accepted_revisions_of_the_space_in_every_leg(env, monkeypatch):
    """H-T19: ``spaces=[S]``이면 S의 수용 개정본이 벡터, FTS, BM25에 나오고 T의 개정본은 어디에도 없다."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    s_ids, t_ids = _two_spaces(env)
    scope = env.scope()
    content = env.content_of()
    spaces = ["resource"]
    vec = [h.source_id for h in env.hybrid._vector_search("zz-near alpha", spaces, 3, pack_ids=[PACK],
                                                          warnings=[], version=scope)]
    fts = [h["source_id"] for h in env.docs.keyword_search("alpha", pack_ids=[PACK], limit=3, spaces=spaces,
                                                           version=scope)]
    _ready(env)
    bm25 = [h["node_id"] for h in env.docs.node_bm25_search("alpha", pack_ids=[PACK], spaces=spaces, limit=3,
                                                            version=scope)[0]]
    for name, got in (("vector", vec), ("fts", fts), ("bm25", bm25)):
        cids = {content.get(i, i) for i in got}
        assert s_ids["cur"] in cids, name
        assert t_ids["t-cur"] not in cids, name
        assert not any(str(i).startswith("doc:t:") for i in got), name


def test_vector_retry_path_keeps_the_space_rule_of_revisions(env, monkeypatch):
    """H-T19 재시도 경로: 첫 저장소 조회의 예외 뒤 재시도의 상위 n이 정상 경로의 상위 n과 같고 경고가 있다."""
    s_ids, t_ids = _two_spaces(env)
    scope = env.scope()
    spaces = ["resource"]
    normal = [h.source_id for h in env.hybrid._vector_search("zz-near alpha", spaces, 3, pack_ids=[PACK],
                                                             warnings=[], version=scope)]
    real = env.vec.query
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("synthetic where rejection")
        return real(*a, **k)

    monkeypatch.setattr(env.vec, "query", flaky)
    warns: list[str] = []
    retry = [h.source_id for h in env.hybrid._vector_search("zz-near alpha", spaces, 3, pack_ids=[PACK],
                                                            warnings=warns, version=scope)]
    assert calls["n"] == 2
    assert any("initial search failed" in w for w in warns)
    assert retry[:len(normal)] == normal
    assert s_ids["cur"] in {env.content_of().get(i) for i in retry}


def test_graph_arrivals_follow_the_space_filter(env):
    """H-T19 그래프 도착: ``spaces=[S]``이면 T의 고정 참조 개정본과 T의 논리 대상 도착이 결과와 해석에 없다."""
    pins = env.record(batch(rev("law:P:s", "s", "2025-01-01", None, "pinned resource"),
                            rev("law:P:t", "t", "2025-01-01", None, "pinned evidence", space="evidence")))
    cid_s, cid_t = (i["content_id"] for i in pins["items"])
    # 문법(manifest): resource에서 resource는 cites, resource에서 evidence는 contains다.
    edges = [{"relation": "cites", "to_id": cid_s}, {"relation": "contains", "to_id": cid_t},
             {"relation": "cites", "to_id": "law:P:s"}, {"relation": "contains", "to_id": "law:P:t"}]
    anchor_item = rev("law:X:9", "x", "2025-01-01", None, "zz-near omega anchor")
    anchor_item["content"]["edges"] = edges
    anchor = env.record(batch(anchor_item))["items"][0]["content_id"]

    def expand(spaces):
        table: dict = {}
        hits = env.hybrid._graph_expand([anchor], 1, 20, pack_ids=[PACK], spaces=spaces, version=env.scope(),
                                        arrivals=table)
        return {h.node_id for h in hits}, set(table)

    got, arrived = expand(["resource"])
    assert {cid_s, "law:P:s"} <= got
    assert cid_t not in got and "law:P:t" not in got and "law:P:t" not in arrived
    # 대조: space 조건이 없으면 T의 도착이 결과에 있다.
    got_all, _ = expand(None)
    assert {cid_t, "law:P:t"} <= got_all


def test_auto_pack_selection_follows_the_space_filter(env, monkeypatch):
    """H-T19 자동 선택: 팩 X에는 T의 맞는 개정본만, 팩 Y에는 S의 맞는 개정본만 있으면 ``spaces``가 고를 팩을 정한다."""
    from opencrab.pack.read_scope import read_scope
    from opencrab.services.pack_selection import resolve_packs

    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    env.record(batch(rev("law:A:t", "t", "2025-01-01", None, "zz-near omega omega omega evidence",
                         space="evidence"), pack=PACK))
    env.record(batch(rev("law:A:s", "s", "2025-01-01", None, "zz-near omega resource"), pack=OTHER))
    _ready(env)

    def pick(spaces):
        sel = resolve_packs("omega", None, True, False, str(env.d), scope=read_scope(env.sql, env.principal),
                            raise_on_error=True, sql=env.sql, principal=env.principal, hybrid=env.hybrid,
                            graph=env.graph,
                            spaces=spaces, version=env.scope())
        return [p["pack_id"] for p in sel.selected_packs]

    resource = pick(["resource"])
    assert OTHER in resource and PACK not in resource
    evidence = pick(["evidence"])
    assert PACK in evidence and OTHER not in evidence


# -- REST 대체 검색(H-T20) ------------------------------------------------------

def test_rest_keyword_fallback_returns_only_the_current_revision_node(env):
    """H-T20: 주 결과가 빈 REST 질의의 대체 검색은 현재 판본의 개정본 노드만 낸다."""
    ids = crowded(env, specs=[("old", "2020-01-01", "2025-01-01", "omega old words"),
                              ("now", "2025-01-01", "2031-01-01", "omega now words"),
                              ("next", "2031-01-01", None, "omega next words")])
    resp = env.rest("omega", pack_ids=[OTHER])
    assert resp["results"] == []
    nodes = [str((item.get("node") or {}).get("id")) for item in resp["keyword_fallback"]]
    revs = [n for n in nodes if n.startswith("vrev:")]
    assert revs == [ids["now"]]
    block = next(i["version"] for i in resp["keyword_fallback"] if (i.get("node") or {}).get("id") == ids["now"])
    assert block["version_key"] == "now" and block["inclusion"] == "definite"


@pytest.mark.parametrize("valid_at,picked", [("2022-01-01", "old"), ("2032-01-01", "next")])
def test_rest_keyword_fallback_uses_the_given_valid_at(env, valid_at, picked):
    """H-T20(#868): REST의 ``valid_at``이 대체 검색까지 간다. 대체 결과의 개정본 노드는 그 시점 판본 것뿐이다."""
    ids = crowded(env, specs=[("old", "2020-01-01", "2025-01-01", "omega old words"),
                              ("now", "2025-01-01", "2031-01-01", "omega now words"),
                              ("next", "2031-01-01", None, "omega next words")])
    resp = env.rest("omega", pack_ids=[OTHER], valid_at=valid_at)
    assert resp["results"] == []
    revs = [n for n in (str((i.get("node") or {}).get("id")) for i in resp["keyword_fallback"])
            if n.startswith("vrev:")]
    assert revs == [ids[picked]]
    assert resp["as_of"]["valid_at_source"] == "given"


def test_rest_keyword_fallback_without_versions_is_unchanged(tmp_path, monkeypatch):
    """H-T20 대조군: 판본 표가 없는 저장소의 대체 검색은 판본 조건 없이 지금과 같다."""
    e = SearchEnv(tmp_path / "nv", monkeypatch, install=False)
    try:
        e.seed_node("vrev:legacy", props={"summary": "omega legacy words"})
        e.seed_node("plain:x", props={"summary": "omega plain words"})
        resp = e.rest("omega", pack_ids=[OTHER])
        nodes = sorted(str((i.get("node") or {}).get("id")) for i in resp["keyword_fallback"])
        assert nodes == ["plain:x", "vrev:legacy"]
        assert all("version" not in i for i in resp["keyword_fallback"])
        assert "as_of" not in resp
    finally:
        e.close()
