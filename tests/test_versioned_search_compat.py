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
        "FTS5 scope statistics; statistics do not depend on acceptance (10.1)"),
    ("opencrab/stores/local_sql_doc_store.py", "self:_node_bm25_ok"): "capability flag, no rows",
    ("opencrab/stores/_node_bm25_cache.py", "self:_cache"): "same as local_sql_doc_store self:_bm25_cache",
    ("opencrab/stores/_sql_graph_base.py", "self:_graph_tx_state"): "transaction state of this thread, no rows",
    ("opencrab/stores/local_graph_store.py", "self:_schema_state"): "schema check result, no rows",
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
