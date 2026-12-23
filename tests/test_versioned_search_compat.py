"""판본 없는 범위의 하위 호환, 권한, 캐시(#842, #810 계약 HS1 H-T04, H-T11, H-T12, 도구 스키마).

합성 자료만 쓴다.
"""

from __future__ import annotations

import ast
import json
import pathlib
import sqlite3

import pytest

from opencrab.auth import Principal, create_user
from opencrab.pack.ownership import create_pack
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions.coords import ReadError
from opencrab.versions.write import record_versions
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

REPO = pathlib.Path(__file__).resolve().parent.parent


def make_env(tmp_path, monkeypatch, name: str, state: str) -> SearchEnv:
    """``state``: ``absent``(판본 표 없음), ``partial``(표는 있으나 설치 상태가 아님), ``installed``."""
    e = SearchEnv(tmp_path / name, monkeypatch, install=False)
    seed_plain(e)
    if state != "absent":
        e.install()
    if state == "partial":
        with shared_write_unit(e.sql) as conn:
            trig = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'ver_trg_%' "
                                "ORDER BY name LIMIT 1").fetchone()[0]
            conn.execute(f'DROP TRIGGER "{trig}"')
    return e


def seed_plain(e: SearchEnv) -> None:
    """일반 행과 예약 접두사를 가진 기존 일반 행(``vrev:legacy``). 판본 쓰기를 켜기 전에만 쓸 수 있다."""
    for i in range(3):
        e.seed_node(f"plain:{i}", props={"summary": f"omega plain words {i}"})
        e.seed_source(f"doc:{i}", f"zz-mid omega plain source {i}", node_id=f"plain:{i}")
    # 예약 접두사 입구 검사(#808 W-07) 전에 쓴 기존 행을 흉내 낸다. 검사만 잠시 끈다.
    from opencrab.versions import owned

    with e.monkeypatch.context() as m:
        m.setattr(owned, "is_reserved", lambda value: False)
        e.seed_node("vrev:legacy", props={"summary": "omega legacy node"})
        e.seed_source("vrev:legacy", "zz-near omega legacy source", node_id="vrev:legacy")


def shape(resp: dict) -> list:
    """사용자 id처럼 환경마다 다른 값을 뺀 결과 목록."""
    def clean(v):
        if isinstance(v, dict):
            return {k: clean(x) for k, x in v.items() if k not in ("owner_id",)}
        if isinstance(v, list):
            return [clean(x) for x in v]
        if isinstance(v, str) and "owner id" in v:
            return v.split(" owner id ")[0]
        return v

    return clean(resp["results"])


def whole(resp: dict) -> str:
    """응답 전체의 직렬화. 환경마다 다른 호출자 id와 결과의 소유자 id만 가린다."""
    rest = {k: v for k, v in resp.items() if k != "subject_id"}
    return json.dumps({**rest, "results": shape(resp)}, sort_keys=True, ensure_ascii=False)


# -- H-T11 판본 없는 범위 ------------------------------------------------------

@pytest.mark.parametrize("state", ["absent", "partial"])
def test_non_version_store_keeps_every_reserved_prefix_row_and_adds_nothing(tmp_path, monkeypatch, state):
    """판본 저장소가 아닌 배치는 응답에 새 키가 없고 ``vrev:legacy``가 모든 레그에 지금처럼 나온다."""
    e = make_env(tmp_path, monkeypatch, "s", state)
    try:
        from opencrab.versions import search

        assert e.scope() is None
        resp = e.query("omega", limit=10)
        assert "as_of" not in resp and "error" not in resp
        assert all("version" not in i and "arrivals" not in i for i in resp["results"])
        hits = {
            "vector": [h.source_id for h in e.hybrid._vector_search("zz-near omega", None, 5, pack_ids=[PACK])],
            "fts": [h["source_id"] for h in e.docs.keyword_search("omega", pack_ids=[PACK], limit=10)],
            "bm25": [h["node_id"] for h in e.hybrid._bm25_search_with_warnings("omega", None, 10,
                                                                                  pack_ids=[PACK])[0]],
            "keyword": [i["node"].get("id") for i in e.hybrid.keyword_search("omega", pack_ids=[PACK], limit=10)],
        }
        for leg, ids in hits.items():
            assert "vrev:legacy" in ids, leg
        assert search.resolve(graph=e.graph, docs=e.docs, vec=e.vec, sql=e.sql, full_scope={PACK}, args={}) is None
    finally:
        e.close()


def test_non_version_stores_answer_the_same(tmp_path, monkeypatch):
    """판본 표가 없는 배치와 표는 있으나 설치 상태가 아닌 배치의 응답이 같다. 판본 인자 없는 기존 경로와도 같다."""
    a = make_env(tmp_path, monkeypatch, "a", "absent")
    b = make_env(tmp_path, monkeypatch, "b", "partial")
    try:
        ra, rb = a.query("omega", limit=10), b.query("omega", limit=10)
        assert shape(ra) == shape(rb)
        assert set(ra) == set(rb)
        # #893: 응답 전체의 직렬화도 같다. 환경마다 다른 사용자 id만 가린다.
        assert whole(ra) == whole(rb)
        direct = a.hybrid.query("omega", pack_ids=[PACK], limit=10)
        assert [r.node_id for r in direct.results] == [i["node_id"] for i in ra["results"]]
    finally:
        a.close()
        b.close()


def test_version_store_without_versions_answers_like_a_plain_store(tmp_path, monkeypatch):
    """판본 저장소에서 범위의 판본이 0이면 결과는 같은 자료의 판본 없는 배치와 같다(접두사 조건만 다르다)."""
    plain = SearchEnv(tmp_path / "plain", monkeypatch, install=False)
    ver = SearchEnv(tmp_path / "ver", monkeypatch, install=True)
    try:
        for e in (plain, ver):
            for i in range(3):
                e.seed_node(f"plain:{i}", props={"summary": f"omega plain words {i}"})
                e.seed_source(f"doc:{i}", f"zz-mid omega plain source {i}", node_id=f"plain:{i}")
        rp, rv = plain.query("omega", limit=10), ver.query("omega", limit=10)
        assert shape(rp) == shape(rv)
        assert "as_of" not in rv
    finally:
        plain.close()
        ver.close()


def test_first_version_written_between_resolution_and_legs_is_not_returned(tmp_path, monkeypatch):
    """표식이 거짓으로 정해진 뒤 레그 전에 첫 판본을 쓰는 경쟁: 그 개정본 행이 결과에 없다."""
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        for i in range(2):
            e.seed_node(f"plain:{i}", props={"summary": f"omega plain {i}"})
        real = e.hybrid._vector_search
        written: dict = {}

        def inject(*a, **k):
            if not written:
                out = e.record(batch(law_item("law:Z:1", "z", body="zz-near omega raced", valid_from="2025-01-01")))
                written["cid"] = out["items"][0]["content_id"]
            return real(*a, **k)

        e.hybrid._vector_search = inject
        resp = e.query("zz-near omega", limit=10)
        assert written and "error" not in resp
        assert not any(str(i["node_id"]).startswith("vrev:") for i in resp["results"])
        e.hybrid._vector_search = real
        assert written["cid"] in {i["node_id"] for i in e.query("zz-near omega", limit=10)["results"]}
    finally:
        e.close()


def _vector_calls(e: SearchEnv, version, packs: list[str], k: int,
                  scoped: list[list[str]] | None = None) -> tuple[list[str], list[int], int]:
    """벡터 레그 결과와 그 호출이 낸 KNN 크기 목록, 메타데이터 블록 읽기 수.

    ``scoped``를 주면 ANN 범위 후보 단계가 낸 후보 행 id 목록을 호출마다 더한다.
    """
    from opencrab.stores import sqlite_vec_store as vec_mod

    sizes: list[int] = []
    reads = {"n": 0}
    real_knn, real_rows = vec_mod.SqliteVecStore._knn, vec_mod.SqliteVecStore._matching_rows
    real_scoped = vec_mod.SqliteVecStore._scoped_candidates

    def candidates(self, cache, *a, **kw):
        out = real_scoped(self, cache, *a, **kw)
        if scoped is not None:
            scoped.append([str(cache.ids[i]) for i in out.tolist()])
        return out

    def knn(self, qvec, size, pack):
        sizes.append(size)
        return real_knn(self, qvec, size, pack)

    def rows(self, *a, **kw):
        reads["n"] += 1
        return real_rows(self, *a, **kw)

    with e.monkeypatch.context() as m:
        m.setattr(vec_mod.SqliteVecStore, "_knn", knn)
        m.setattr(vec_mod.SqliteVecStore, "_matching_rows", rows)
        m.setattr(vec_mod.SqliteVecStore, "_scoped_candidates", candidates)
        hits = e.hybrid._vector_search("zz-near omega", None, k, pack_ids=packs, warnings=[],
                                       **({"version": version} if version is not None else {}))
    return [h.source_id for h in hits], sizes, reads["n"]


@pytest.mark.parametrize("path", ["pack", "global", "ann"])
def test_version_store_without_versions_keeps_the_vector_cost(tmp_path, monkeypatch, path):
    """5.4절 둘째 행(H-05): 범위의 판본이 0이면 벡터 레그는 판본 없는 호출과 같은 KNN과 같은 읽기를 한다.

    ``pack``은 팩별 KNN, ``global``은 팩 수가 상한을 넘는 전역 정확 경로, ``ann``은 그 경로의 ANN 범위 후보다.
    """
    e = SearchEnv(tmp_path / "s", monkeypatch, ann=path == "ann")
    try:
        for i in range(6):
            e.seed_source(f"doc:{i}", f"zz-far omega plain source {i}", node_id=f"plain:{i}")
        packs = [PACK] + ([f"zz{i:02d}" for i in range(40)] if path != "pack" else [])
        scope = e.scope()
        assert not scope.present
        plain_scoped: list[list[str]] = []
        got_scoped: list[list[str]] = []
        plain_ids, plain_sizes, plain_reads = _vector_calls(e, None, packs, 2, plain_scoped)
        got_ids, got_sizes, got_reads = _vector_calls(e, scope, packs, 2, got_scoped)
        assert got_ids == plain_ids
        assert got_sizes == plain_sizes
        assert got_reads == plain_reads
        # ann은 실제로 범위 후보 단계를 지나야 이 비교가 그 경로를 본다.
        assert bool(got_scoped) == bool(plain_scoped) == (path == "ann")
    finally:
        e.close()


@pytest.mark.parametrize("path", ["pack", "global", "ann"])
def test_first_version_raced_into_the_vector_cut_is_dropped_and_the_cut_is_refilled(tmp_path, monkeypatch, path):
    """표식이 거짓으로 정해진 뒤 가장 가까운 개정본 행이 생겨도 벡터 레그는 일반 행으로 k개를 채운다."""
    e = SearchEnv(tmp_path / "s", monkeypatch, ann=path == "ann")
    try:
        for i in range(6):
            e.seed_source(f"doc:{i}", f"zz-far omega plain source {i}", node_id=f"plain:{i}")
        packs = [PACK] + ([f"zz{i:02d}" for i in range(40)] if path != "pack" else [])
        scope = e.scope()
        assert not scope.present
        e.record(batch(law_item("law:Z:1", "z", body="zz-near omega raced", valid_from="2025-01-01")))
        full, _, _ = _vector_calls(e, None, packs, 50)
        assert any(i.startswith("vrev:") for i in full[:2])
        scoped: list[list[str]] = []
        got, _, _ = _vector_calls(e, scope, packs, 2, scoped)
        assert got == [i for i in full if not i.startswith("vrev:")][:2]
        if path == "ann":
            # 해석 뒤 생긴 개정본 행은 ANN 범위 후보에서 빠진다(뒤의 거르기에 맡기지 않는다).
            assert scoped and all(scoped)
            assert not any(i.startswith("vrev:") for ids in scoped for i in ids)
    finally:
        e.close()


def _fts_calls(e: SearchEnv, version, spaces=None) -> tuple[list[str], int]:
    """원문 FTS 레그의 결과 원문 id와 그 호출의 SQL space 거르기 횟수."""
    from opencrab.stores import _source_fts_rank as frank

    filters = {"n": 0}
    real = frank._space_filter

    def spy(conn, scope, rowids):
        filters["n"] += 1
        return real(conn, scope, rowids)

    with e.monkeypatch.context() as m:
        m.setattr(frank, "_space_filter", spy)
        hits = e.docs.keyword_search("omega", pack_ids=[PACK], limit=20, spaces=spaces,
                                     **({"version": version} if version is not None else {}))
    return [h["source_id"] for h in hits], filters["n"]


def test_version_store_without_versions_keeps_the_fts_cost(tmp_path, monkeypatch):
    """5.4절 둘째 행(#842 M1): 범위의 판본이 0이면 원문 FTS는 판본 없는 호출처럼 SQL 거르기를 하지 않는다.

    개정본 행은 스냅숏 세대의 캐시 집합으로 뺀다. 해석 뒤 생긴 개정본 행도 새 세대에서 빠진다.
    """
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        for i in range(6):
            e.seed_source(f"doc:{i}", f"zz-far omega plain source {i}", node_id=f"plain:{i}",
                          space="resource" if i % 2 else "other")
        scope = e.scope()
        assert not scope.present
        plain, _ = _fts_calls(e, None)
        _fts_calls(e, scope)  # 캐시를 채운다.
        got, filters = _fts_calls(e, scope)
        assert got == plain
        assert filters == 0
        # space 조건이 있으면 그 조건만 SQL로 거르고 결과는 판본 없는 호출과 같다.
        plain_s, plain_filters = _fts_calls(e, None, ["resource"])
        got_s, got_filters = _fts_calls(e, scope, ["resource"])
        assert got_s == plain_s and got_filters == plain_filters == 1
        # 해석 뒤 생긴 첫 개정본 행은 결과에 없다.
        e.record(batch(law_item("law:Z:1", "z", body="zz-near omega raced", valid_from="2025-01-01")))
        full, _ = _fts_calls(e, None)
        assert any(i.startswith("vrev:") for i in full)
        raced, _ = _fts_calls(e, scope)
        assert raced == [i for i in full if not i.startswith("vrev:")]
    finally:
        e.close()


def _node_bm25(e: SearchEnv, version, statements: list[str] | None = None) -> list[str]:
    conn = e.docs._fts_read_conn()  # #851: 노드 검색은 스레드의 읽기 연결에서 읽는다.
    if statements is not None:
        conn.set_trace_callback(statements.append)
    try:
        res = e.docs.node_bm25_search("omega", pack_ids=[PACK], limit=20,
                                      **({"version": version} if version is not None else {}))
    finally:
        conn.set_trace_callback(None)
    assert res is not None
    return [h["node_id"] for h in res[0]]


def test_version_store_without_versions_checks_node_bm25_results_without_sql(tmp_path, monkeypatch):
    """5.4절 둘째 행(#842 M1): 범위의 판본이 0이면 노드 BM25의 결과 검사는 접두사 조건을 SQL 없이 본다.

    결과는 판본 없는 호출과 같고, 해석 뒤 생긴 개정본 노드는 빠진다.
    """
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        for i in range(5):
            e.seed_node(f"plain:{i}", props={"summary": f"omega plain words {i}"})
        scope = e.scope()
        assert not scope.present
        plain = _node_bm25(e, None)
        statements: list[str] = []
        got = _node_bm25(e, scope, statements)
        assert got == plain and plain
        assert any("doc_nodes_bm25" in s for s in statements)  # 추적이 검색 문장을 본다.
        assert not any("SELECT 1 WHERE" in s for s in statements)
        # 노드 BM25는 개정본 노드의 속성을 색인한다. 본문은 원문 FTS와 벡터에만 들어간다.
        item = law_item("law:Z:1", "z", body="omega raced words", valid_from="2025-01-01")
        item["content"]["properties"]["summary"] = "omega raced words"
        e.record(batch(item))
        # 단일 파일의 쓰기는 색인 항목을 같은 단위에서 고친다.
        assert e.docs.node_bm25_ready() is True
        full = _node_bm25(e, None)
        assert any(i.startswith("vrev:") for i in full)
        assert _node_bm25(e, scope) == [i for i in full if not i.startswith("vrev:")]
    finally:
        e.close()


def test_resolution_uses_the_idle_thread_connection(tmp_path, monkeypatch):
    """#842 M1: 해석은 쉬는 스레드 연결에서 읽기 트랜잭션 하나로 끝내고 새 읽기 연결을 열지 않는다.

    호출자 트랜잭션이 열려 있으면 그 트랜잭션을 건드리지 않고 별도 읽기 트랜잭션을 쓴다.
    """
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        e.record(batch(law_item("law:R:1", "a", body="zz-near omega words", valid_from="2025-01-01")))
        opened = {"n": 0}
        real = type(e.shared).read_transaction

        def spy(self):
            opened["n"] += 1
            return real(self)

        monkeypatch.setattr(type(e.shared), "read_transaction", spy)
        conn = e.shared.connection()
        scope = e.scope()
        assert scope.present and opened["n"] == 0
        assert not conn.in_transaction
        conn.execute("BEGIN")
        try:
            inner = e.scope()
            assert conn.in_transaction
        finally:
            conn.execute("ROLLBACK")
        assert opened["n"] == 1
        assert (inner.epoch, inner.b, inner.present) == (scope.epoch, scope.b, scope.present)
    finally:
        e.close()


@pytest.mark.parametrize("fault", ["read_error", "schema_raises"])
def test_resolution_leaves_no_open_transaction_after_an_error(tmp_path, monkeypatch, fault):
    """#842: 해석이 스레드 연결에서 BEGIN 뒤 실패해도 연결은 트랜잭션에 남지 않고 같은 스레드가 바로 쓴다."""
    from opencrab.versions import schema as vschema

    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        conn = e.shared.connection()
        if fault == "read_error":
            with pytest.raises(ReadError):
                e.scope(known_at="2031-01-01T00:00:00Z")
        else:
            def boom(c):
                raise RuntimeError("injected")

            with monkeypatch.context() as m:
                m.setattr(vschema, "schema_state", boom)
                with pytest.raises(RuntimeError, match="injected"):
                    e.scope()
        assert not conn.in_transaction
        e.record(batch(law_item("law:E:1", "a", body="zz-near omega words", valid_from="2025-01-01")))
        assert e.scope().present
    finally:
        e.close()


def test_resolution_reads_one_snapshot_while_another_thread_writes(tmp_path, monkeypatch):
    """5.1절(#842): 해석의 읽기는 한 스냅숏이다. 기록선을 읽은 뒤 다른 스레드가 판본을 써도 해석 안의 읽기는
    그 쓰기를 보지 않고, 다음 해석은 본다."""
    import threading

    from opencrab.versions import read

    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        real = read._clock
        seen: dict = {}

        def clock_then_write(r):
            out = real(r)
            if not seen:
                t = threading.Thread(target=lambda: e.record(batch(law_item(
                    "law:T:1", "a", body="zz-near omega words", valid_from="2025-01-01"))))
                t.start()
                t.join()
                seen["h"] = out[1]
                seen["max_seq"] = r.conn.execute("SELECT max(seq) FROM record_tx").fetchone()[0]
                seen["versions"] = r.conn.execute("SELECT count(*) FROM versions").fetchone()[0]
            return out

        monkeypatch.setattr(read, "_clock", clock_then_write)
        scope = e.scope()
        assert seen["max_seq"] == seen["h"] == scope.b
        assert seen["versions"] == 0 and not scope.present
        after = e.scope()
        assert after.b > scope.b and after.present
    finally:
        e.close()


@pytest.mark.parametrize("path", ["global", "ann"])
def test_large_scope_version_call_keeps_the_candidate_width_of_a_call_without_a_version(
        tmp_path, monkeypatch, path):
    """6.1절과 #705: 팩 수가 상한을 넘으면 판본 호출은 판본 없는 호출과 같은 KNN 크기와 ANN 후보 예산을 쓴다.

    fetch 배수(M3)는 팩별 정확 경로의 비용 값이다. ANN 경로에서는 그 크기가 1단계 후보 예산이 된다. 예산이
    줄면 판본 없는 호출이 후보로 보는 수용 행을 판본 호출이 놓친다.
    """
    from opencrab.stores import sqlite_vec_store as vec_mod

    e = SearchEnv(tmp_path / "s", monkeypatch, ann=path == "ann")
    try:
        # 수용 행이 판본 배수의 크기보다 많아야 후보 포함 단언이 예산 차이를 본다. ANN 기본 예산은
        # 1로 낮춰 1단계 예산이 KNN 크기로 정해지게 한다. 만료 판본은 표지어 없는 기본 벡터라 해밍
        # 순서의 맨 뒤에 있다. 그래서 작은 예산의 걷기는 첫 블록의 수용 행만으로 멈춘다.
        monkeypatch.setattr(e.vec, "_ann_coarse_k", 1)
        for i in range(40):
            e.seed_source(f"doc:{i}", f"zz-far omega plain source {i}", node_id=f"plain:{i}")
        out = e.record(batch(
            law_item("law:W:1", "old", body="omega expired words", valid_from="2020-01-01",
                     valid_to="2021-01-01"),
            law_item("law:W:1", "now", body="zz-near omega current words", valid_from="2021-01-01"),
        ))
        now = out["items"][1]["content_id"]
        packs = [PACK] + [f"zz{i:02d}" for i in range(40)]
        scope = e.scope()
        assert scope.present
        budgets: list[int] = []
        real_bit = vec_mod.SqliteVecStore._knn_bit_rerank

        def bit(self, qvec, coarse_k, n_results, **kw):
            budgets.append(coarse_k)
            return real_bit(self, qvec, coarse_k, n_results, **kw)

        monkeypatch.setattr(vec_mod.SqliteVecStore, "_knn_bit_rerank", bit)
        plain_scoped: list[list[str]] = []
        got_scoped: list[list[str]] = []
        _, plain_sizes, _ = _vector_calls(e, None, packs, 2, plain_scoped)
        plain_budgets = list(budgets)
        budgets.clear()
        got, got_sizes, _ = _vector_calls(e, scope, packs, 2, got_scoped)
        assert got_sizes == plain_sizes
        assert budgets == plain_budgets
        # ann은 실제로 ANN 후보 단계를 지나야 이 비교가 그 경로를 본다.
        assert bool(budgets) == bool(got_scoped) == bool(plain_scoped) == (path == "ann")
        # 판본 없는 호출의 후보 가운데 수용 행은 모두 판본 호출의 후보다.
        ok = e.keep({now})
        for plain_ids, got_ids in zip(plain_scoped, got_scoped):
            accepted = {i for i in plain_ids if ok(i)}
            assert len(accepted) > vec_mod._version_fetch_k(2)
            assert accepted <= set(got_ids)
        assert got and all(ok(i) for i in got)
    finally:
        e.close()


def test_result_unit_is_judged_once_per_call(tmp_path, monkeypatch):
    """8.2절: 같은 결과 단위의 개정본이 여럿 결과에 있어도 단위 판정은 호출 하나에서 한 번이다."""
    from opencrab.versions import read

    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        e.record(batch(*(law_item("law:U:1", f"v{i}", body=f"zz-near omega unit member {i}",
                                  valid_from="2025-01-01", source_key=f"src-{i}") for i in range(4))))
        e.record(batch(law_item("law:U:2", "a", body="zz-near omega other unit", valid_from="2025-01-01")))
        calls: list[tuple] = []
        real = read._judge_unit

        def spy(ctx, recs, zone):
            calls.append(tuple(sorted({(r["logical_id"], r["jurisdiction"]) for r in recs})))
            return real(ctx, recs, zone)

        monkeypatch.setattr(read, "_judge_unit", spy)
        resp = e.query("omega", limit=20)
        assert "error" not in resp, resp
        units = {(i["version"]["logical_id"], i["version"]["jurisdiction"])
                 for i in resp["results"] if "version" in i}
        assert ("law:U:1", "KR") in units and ("law:U:2", "KR") in units
        members = [i for i in resp["results"] if (i.get("version") or {}).get("logical_id") == "law:U:1"]
        assert len(members) >= 2
        assert sorted(calls) == sorted({c for c in calls})
        assert len(calls) == len(units)
    finally:
        e.close()


def test_cli_keeps_the_version_scope_when_the_doc_store_is_unavailable(tmp_path, monkeypatch):
    """CLI 입구도 MCP, REST처럼 문서 저장소를 쓸 수 없을 때 판본 조건을 잃지 않는다."""
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        out = e.record(batch(
            law_item("law:Q:1", "old", body="zz-near omega expired words", valid_from="2020-01-01",
                     valid_to="2021-01-01"),
            law_item("law:Q:1", "now", body="zz-far omega current words", valid_from="2021-01-01"),
        ))
        old, now = (i["content_id"] for i in out["items"])
        monkeypatch.setattr(e.docs, "_available", False)
        res = e.cli("zz-near omega", "--limit", "10")
        assert res.exit_code == 0, res.output
        ids = {i["node_id"] for i in json.loads(res.stdout)["results"]}
        assert now in ids
        assert old not in ids
    finally:
        e.close()


# -- H-T12 권한 ----------------------------------------------------------------

def test_versions_outside_the_read_scope_never_appear(tmp_path, monkeypatch):
    from opencrab.stores import _node_bm25_sqlite as nbm

    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        mine = e.record(batch(law_item("law:L:art3", "a", body="zz-mid omega mine", valid_from="2025-01-01")))
        e.seed_node("plain:0", props={"summary": "omega plain"})
        before = {h["node_id"]: h["score"] for h in e.docs.node_bm25_search("omega", pack_ids=[PACK], limit=10,
                                                                             version=e.scope())[0]}
        other_id = create_user(e.sql, "other", is_local=False)
        create_pack(e.sql, other_id, "p9")
        other = Principal(user_id=other_id, is_local=False, disabled=False)
        # 논리 대상은 한 팩이 소유한다. 같은 이름은 쓰기 계약이 막으므로 다른 id에 같은 제목을 쓴다.
        theirs = record_versions(batch(law_item("law:L:art3:other", "a", body="zz-near omega omega theirs",
                                                valid_from="2025-01-01"), pack="p9"),
                                 graph=e.graph, docs=e.docs, vec=e.vec, sql=e.sql, principal=other, channel="loader")
        side = e.record(batch(law_item("law:L:art8", "b", body="zz-near omega side", valid_from="2025-01-01"),
                              pack=OTHER))
        outside = {theirs["items"][0]["content_id"], side["items"][0]["content_id"]}
        resp = e.query("zz-near omega", limit=20, pack_ids=[PACK])
        text = json.dumps(resp)
        assert all(cid not in text for cid in outside)
        assert mine["items"][0]["content_id"] in {i["node_id"] for i in resp["results"]}
        whole = e.query("zz-near omega", limit=20, pack_ids=None)
        assert theirs["items"][0]["content_id"] not in json.dumps(whole)
        after = {h["node_id"]: h["score"] for h in e.docs.node_bm25_search("omega", pack_ids=[PACK], limit=10,
                                                                            version=e.scope())[0]}
        assert after == before
    finally:
        e.close()


# -- H-T04 캐시 ----------------------------------------------------------------

MODULES = (
    "opencrab/ontology/query.py",
    "opencrab/ontology/bm25.py",
    "opencrab/ontology/pack_registry.py",
    "opencrab/services/pack_selection.py",
    "opencrab/services/result_caps.py",
    "opencrab/mcp/tools/query.py",
    "opencrab/stores/sqlite_vec_store.py",
    "opencrab/stores/local_sql_doc_store.py",
    "opencrab/stores/_sql_doc_base.py",
    "opencrab/stores/_node_bm25_sqlite.py",
    "opencrab/stores/_node_bm25_prune.py",
    "opencrab/stores/_node_bm25_cache.py",
    "opencrab/stores/_sql_graph_base.py",
    "opencrab/stores/local_graph_store.py",
    "opencrab/versions/search.py",
    "opencrab/versions/judge.py",
    "opencrab/versions/read.py",
    "opencrab/versions/read_tx.py",
    "opencrab/versions/coords.py",
)

_CACHE_WORDS = ("cache", "memo", "_seen", "_index", "state", "_base", "_bm25")
_CACHE_DECORATORS = ("lru_cache", "cache", "cached_property")


def _collect(module: str) -> set[tuple[str, str]]:
    """프로세스 수명 상태 후보: ``global``로 바꾸는 모듈 이름, 캐시 장식 함수, 캐시 이름의 인스턴스 속성."""
    tree = ast.parse((REPO / module).read_text(encoding="utf-8"))
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            found.update((module, f"global:{n}") for n in node.names)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
                if name in _CACHE_DECORATORS:
                    found.add((module, f"func:{node.name}"))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"
                        and any(w in t.attr.lower() for w in _CACHE_WORDS)):
                    found.add((module, f"self:{t.attr}"))
    return found


# (모듈, 이름) -> 시간과 무관한 이유. 새 캐시는 이 표에 분류할 때까지 시험이 실패한다(10.2절).
CLASSIFIED: dict[tuple[str, str], str] = {
    ("opencrab/ontology/query.py", "global:_BM25Index"): "lazy class reference, no data",
    ("opencrab/ontology/query.py", "global:_Reranker"): "lazy class reference, no data",
    ("opencrab/ontology/query.py", "global:_libc"): "C library handle for freeing memory, no data",
    ("opencrab/ontology/query.py", "self:_bm25"): (
        "memory BM25 window of all nodes; a version scope drops every revision hit before the cut (6.3)"),
    ("opencrab/ontology/query.py", "self:_bm25_invalidation_lock"): "lock, no data",
    ("opencrab/ontology/query.py", "self:_bm25_invalidation_skipped"): "flag of a skipped invalidation, no data",
    ("opencrab/ontology/query.py", "self:state"): (
        "immutable memory BM25 state; same rule as self:_bm25, revision hits never leave it in a version scope"),
    ("opencrab/stores/sqlite_vec_store.py", "self:_ann_base"): (
        "bit matrix of every vector row; the candidates are cut from the accepted set of the call snapshot"),
    ("opencrab/stores/sqlite_vec_store.py", "self:_ann_cache"): "same as self:_ann_base",
    ("opencrab/stores/sqlite_vec_store.py", "self:_ann_cache_lock"): "lock, no data",
    ("opencrab/stores/sqlite_vec_store.py", "self:_ann_seen"): "thread-local freshness stamp of the ANN cache",
    ("opencrab/stores/local_sql_doc_store.py", "self:_bm25_cache"): (
        "node BM25 postings and statistics; statistics do not depend on acceptance (10.1) and the candidate "
        "entry applies the acceptance condition in SQL"),
    ("opencrab/stores/local_sql_doc_store.py", "self:_bm25_token"): "generation token of the posting cache",
    ("opencrab/stores/local_sql_doc_store.py", "self:_fts_scope_cache"): (
        "FTS5 row map, scope statistics and the revision flag of each source; none depends on acceptance or time "
        "(10.1)"),
    ("opencrab/stores/local_sql_doc_store.py", "self:_node_bm25_ok"): "capability flag, no rows",
    ("opencrab/stores/_node_bm25_cache.py", "self:_cache"): "same as local_sql_doc_store self:_bm25_cache",
    ("opencrab/stores/_sql_graph_base.py", "self:_graph_tx_state"): "transaction state of this thread, no rows",
    ("opencrab/stores/local_graph_store.py", "self:_schema_state"): "schema check result, no rows",
    ("opencrab/stores/local_graph_store.py", "self:_edge_pack_index_failed"): (
        "flag of a failed index build, no rows; only the write path reads it, and the index changes the access "
        "path of a read, not its rows or order (#822)"),
    ("opencrab/versions/coords.py", "global:_zones"): (
        "time zone provider; the response reports its tzdata_version and the window is resolved per call"),
}


def test_query_path_caches_are_classified():
    found: set[tuple[str, str]] = set()
    for module in MODULES:
        found |= _collect(module)
    assert found - set(CLASSIFIED) == set(), "classify the new query-path cache (#810 10.2)"
    assert set(CLASSIFIED) - found == set(), "drop the stale cache entry"


def test_interleaved_coordinates_match_fresh_stores(tmp_path, monkeypatch):
    """H-T04: 한 프로세스에서 좌표를 번갈아 쓰고 사이에 판본을 써도 각 응답이 새 저장소 객체의 응답과 같다.

    메모리 BM25 경로(DB 색인 끔)를 함께 쓴다. 그 색인은 쓰기 뒤 재구축 대기 중일 수 있다.
    """
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    e = SearchEnv(tmp_path / "s", monkeypatch)
    try:
        e.record(batch(law_item("law:L:1", "a", body="zz-near omega a", valid_from="2020-01-01",
                                valid_to="2026-01-01")))
        e.seed_node("plain:0", props={"summary": "omega plain"})
        steps = []
        for coords in ({"valid_at": "2022-01-01"}, {}, {"valid_at": "2022-01-01"}):
            steps.append((coords, e.query("zz-near omega", limit=10, **coords)))
        e.record(batch(law_item("law:L:1", "b", body="zz-near omega b", valid_from="2026-01-01")))
        for coords in ({}, {"valid_at": "2022-01-01"}):
            steps.append((coords, e.query("zz-near omega", limit=10, **coords)))
        b1 = steps[0][1]["as_of"]
        replay = {"known_seq": b1["known_seq"], "epoch": b1["epoch"]}
        steps.append((replay, e.query("zz-near omega", limit=10, **replay)))
        for coords, resp in steps:
            fresh = SearchEnv.__new__(SearchEnv)
            fresh.__dict__.update({k: v for k, v in e.__dict__.items()
                                   if k in ("monkeypatch", "billing", "ann", "dim", "d", "path", "user_id")})
            fresh.open()
            try:
                args = dict(coords)
                if "known_seq" not in args:
                    args.update(known_seq=resp["as_of"]["known_seq"], epoch=resp["as_of"]["epoch"])
                if "valid_at" in coords:
                    args.pop("valid_at")
                    args["valid_window"] = resp["as_of"]["valid_window"]
                again = fresh.query("zz-near omega", limit=10, **args)
                assert [i["node_id"] for i in again["results"]] == [i["node_id"] for i in resp["results"]], coords
            finally:
                fresh.close()
    finally:
        e.close()


# -- 도구 스키마 ---------------------------------------------------------------

def test_ontology_query_schema_adds_only_the_five_coordinate_arguments():
    from opencrab.mcp.tools import TOOLS

    tool = next(t for t in TOOLS if t["name"] == "ontology_query")
    props = tool["inputSchema"]["properties"]
    assert list(props)[-5:] == ["valid_at", "known_at", "known_seq", "epoch", "valid_window"]
    assert props["known_seq"] == {"type": "integer", "minimum": 0, "description": props["known_seq"]["description"]}
    assert props["valid_window"]["type"] == "object"
    assert props["valid_at"]["type"] == "string" and props["known_at"]["type"] == "string"
    assert props["epoch"]["type"] == "string"
    assert tool["inputSchema"].get("required") == ["question"]
