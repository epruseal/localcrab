#!/usr/bin/env python3
"""혼합 검색 시점 판본의 측정(#842, #810 계약 12절 M1~M6).

합성 단일 SQLite 파일만 만들고 연다. 라이브 데이터를 건드리지 않는다. 측정 대상 코드는 실행한
인터프리터가 import하는 ``opencrab``이며 그 경로를 결과에 남긴다.

하위 명령:

- ``build <dir> [--articles N] [--versions V] [--chunks C] [--events E] [--plain P] [--ann]
  [--accepted-only] [--no-install]``: ``<dir>``에 실제 이관기로 단일 파일을 만들고 일반 행과 판본을
  쓴다. 조문마다 판본 ``V``개가 이어지는 유효 구간을 갖고, 지금 시각을 담은 판본은 하나다. 판본
  본문은 서로 비슷하다(혼잡). ``--accepted-only``는 지금 판본만 쓴다(시점 통계 대조 말뭉치).
  ``--no-install``은 판본 표 없는 파일에 일반 행만 쓴다(M1).
- ``measure <dir> <out.json> [--runs N] [--queries Q] [--accepted DIR] [--scope-packs S]``: M2~M6을
  잰다. ``--accepted``는 같은 ``--articles``, ``--versions``, ``--chunks``, ``--ann``으로 만든
  ``--accepted-only`` 말뭉치다. 모양이 다르면 시점 말뭉치 대조를 건너뛴다. 판본 없는 호출에 자체
  상한이 있어 오라클이 앞부분만 알면(``oracle_prefix_only``) 그 앞부분만 대조한다.
  ``--scope-packs``는 행이 없는 팩 이름을 더해 레그의 팩 목록을 ``S``개로 늘린다. 팩 목록 하나는
  정확한 팩 KNN을 쓴다. ``S``가 ``_PACK_KNN_MAX``를 넘으면 ``--ann`` 말뭉치의 벡터 레그는 ANN 범위
  후보 경로를 쓴다. ``scoped_candidate_calls``는 판본 호출이 그 경로를 지난 횟수다. ANN 경로는
  근사이므로 ``M2_ann_recall``이 실제 팩 하나의 정확 KNN을 정답으로 판본 호출과 판본 없는 호출의
  재현율을 함께 낸다.
- ``plain <dir> <out.json> [--runs N] [--queries Q]``: 판본 표 없는 파일에서 ``ontology_query``
  입구의 지연과 결과 요약을 잰다(M1). 변경 전 코드에도 있는 API만 쓰므로 변경 전후 코드로 같은
  명령을 돌려 ``compare``로 비교한다.
- ``compare <base.json> <head.json>``: ``plain`` 결과 둘의 결과 요약이 같은지와 지연 분포를 낸다.

실행 예:
    python scripts/qa/bench_versioned_search.py build <dir> --articles 400 --versions 5
    python scripts/qa/bench_versioned_search.py measure <dir> <out.json>
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np

REPO = Path(__file__).resolve().parents[2]
# 뒤에 붙인다. PYTHONPATH로 다른 트리의 opencrab을 앞세운 측정(M1의 변경 전 코드)을 가리지 않는다.
if str(REPO) not in sys.path:
    sys.path.append(str(REPO))

DIM = 64
PACK = "p1"
VOCAB = [f"t{i:04d}" for i in range(3000)]
_WEIGHTS = np.array([1.0 / (r + 1) ** 0.9 for r in range(len(VOCAB))])
_WEIGHTS /= _WEIGHTS.sum()
_WORD_VECS: dict[str, np.ndarray] = {}


def _word_vec(word: str) -> np.ndarray:
    vec = _WORD_VECS.get(word)
    if vec is None:
        seed = int.from_bytes(hashlib.sha256(word.encode()).digest()[:8], "big")
        vec = np.random.default_rng(seed).standard_normal(DIM).astype(np.float32)
        _WORD_VECS[word] = vec
    return vec


def embed(texts: list[str]) -> list[list[float]]:
    """단어 벡터 합의 단위 벡터. 단어를 많이 공유하는 본문이 가깝다."""
    out = []
    for text in texts:
        total = np.zeros(DIM, dtype=np.float32)
        for word in text.split():
            total += _word_vec(word)
        norm = float(np.linalg.norm(total)) or 1.0
        out.append((total / norm).tolist())
    return out


def _words(rng: np.random.Generator, n: int) -> list[str]:
    return list(rng.choice(VOCAB, size=n, p=_WEIGHTS))


def _fixture(directory: Path, *, ann: bool) -> Path:
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore
    from opencrab.stores.sqlite_vec_store import SqliteVecStore
    from scripts.merge_sqlite_stores import FILES, finalize, merge, plan

    source = directory / "fixture-source"
    source.mkdir(parents=True)
    extra = {"ann": "binary"} if ann else {}
    stores = [LocalGraphStore(str(source / "graph.db")), LocalSQLDocStore(str(source / "doc_store.db")),
              SqliteVecStore(str(source / "vectors.db"), embedding_function=embed, dim=DIM,
                             collection_name="vectors_kure", **extra),
              SQLStore(f"sqlite:///{source / 'opencrab.db'}"), SQLStore(f"sqlite:///{source / 'billing.db'}")]
    for store in reversed(stores):
        store.close()
    output = directory / "single.db"
    layout = plan(source, FILES, immutable=True)
    result = merge(source, output, FILES, layout, immutable=True, cache_kib=4096, min_free_gib=0,
                   log=lambda _: None)
    finalize(Path(result["partial"]), output)
    return output


class World:
    def __init__(self, path: Path, *, ann: bool) -> None:
        from opencrab.ontology.query import HybridQuery
        from opencrab.stores._single_file import SharedSqliteFile, reject_published_root
        from opencrab.stores.local_graph_store import LocalGraphStore
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
        from opencrab.stores.sql_store import SQLStore
        from opencrab.stores.sqlite_vec_store import SqliteVecStore

        reject_published_root(path)
        self.path = path
        self.shared = SharedSqliteFile(str(path))
        kw: dict[str, Any] = {"shared": self.shared}
        self.graph = LocalGraphStore(str(path), **kw)
        self.docs = LocalSQLDocStore(str(path), **kw)
        self.vec = SqliteVecStore(str(path), embedding_function=embed, dim=DIM, **kw,
                                  **({"ann": "binary"} if ann else {}))
        self.sql = SQLStore(f"sqlite:///{path}", **kw)
        self.hybrid = HybridQuery(self.vec, self.graph, doc_store=self.docs)

    def close(self) -> None:
        for store in (self.vec, self.docs, self.graph, self.sql):
            store.close()

    def principal(self):
        from opencrab.auth import Principal

        row = self.shared.connection().execute("SELECT user_id FROM users WHERE is_local = 1").fetchone()
        return Principal(user_id=str(row[0]), is_local=True, disabled=False)

    def context(self) -> dict[str, Any]:
        class Billing:
            def on_query(self, *a: Any) -> dict[str, Any]:
                return {"ok": True}

        return {"graph": self.graph, "docs": self.docs, "vector": self.vec, "sql": self.sql,
                "hybrid": self.hybrid, "billing": Billing()}


def _unit(world: World, pack: str):
    from opencrab.stores.sql_store import shared_write_unit

    @contextlib.contextmanager
    def unit():
        with shared_write_unit(world.sql):
            world.shared.validate_pack_writes({pack: world.shared.pack_incarnation(pack)})
            world.shared._uow.requested_pack = pack
            yield

    return unit()


def _write_plain(world: World, owner: str, n: int, rng: np.random.Generator) -> None:
    for start in range(0, n, 200):
        with _unit(world, PACK):
            texts, metas, ids = [], [], []
            for i in range(start, min(n, start + 200)):
                text = " ".join(_words(rng, 30))
                node = f"plain:{i}"
                props = {"pack_id": PACK, "owner_id": owner, "name": node, "summary": text}
                world.graph.upsert_node("Document", node, props, "resource")
                world.docs.upsert_node_doc("resource", "Document", node, props)
                world.sql.register_node("resource", "Document", node)
                meta = {"pack_id": PACK, "space": "resource", "node_id": node}
                world.docs.upsert_source(f"doc:{i}", text, dict(meta))
                texts.append(text)
                metas.append(meta)
                ids.append(f"doc:{i}")
            world.vec.upsert_texts(texts, metas, ids)


def _law_item(logical: str, vk: str, body: str, chunks: list[str], vf: str, vt: str | None) -> dict[str, Any]:
    vf_b = {"kind": "value", "value": vf}
    vt_b = {"kind": "unbounded"} if vt is None else {"kind": "value", "value": vt}
    origin = {"valid_from": {"kind": "operator"}}
    if vt is not None:
        origin["valid_to"] = {"kind": "operator"}
    return {"op": "record",
            "target": {"logical_id": logical, "space": "resource", "node_type": "Document",
                       "properties": {"title": logical}},
            "version": {"jurisdiction": "KR", "source_key": "src", "version_key": vk,
                        "jurisdiction_time_zone": "Asia/Seoul"},
            "content": {"node_type": "Document", "properties": {"title": logical, "summary": body}, "body": body,
                        "chunks": chunks, "edges": []},
            "time": {"valid_from": vf_b, "valid_to": vt_b, "time_origin": origin}}


def _event_item(key: str, body: str, at: str) -> dict[str, Any]:
    return {"op": "record",
            "target": {"event_key": key, "space": "resource", "node_type": "Document", "axis_kind": "event",
                       "properties": {"title": key}},
            "version": {"source_key": "events"},
            "content": {"node_type": "Document", "properties": {"title": key}, "body": body},
            "time": {"event_at": at, "time_origin": {"event_at": {"kind": "source_field", "field": "ts"}}}}


def article_body(a: int, k: int) -> tuple[str, list[str]]:
    """조문 ``a``의 ``k``번째 판본 본문과 청크. 판본마다 단어의 20%만 바뀐다."""
    base = _words(np.random.default_rng(a), 40)
    rng = np.random.default_rng(a * 1000 + k)
    words = [w if rng.random() > 0.2 else str(rng.choice(VOCAB)) for w in base]
    body = " ".join(words)
    return body, [" ".join(words[i:i + 15]) for i in range(0, 30, 15)]


def cmd_build(args) -> None:
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.sql_store import shared_write_unit
    from opencrab.versions import schema as vschema
    from opencrab.versions.write import record_versions

    root = Path(args.dir)
    root.mkdir(parents=True, exist_ok=False)
    started = time.time()
    path = _fixture(root, ann=args.ann)
    world = World(path, ann=args.ann)
    owner = create_user(world.sql, "owner", is_local=True)
    create_pack(world.sql, owner, PACK)
    principal = Principal(user_id=owner, is_local=True, disabled=False)
    _write_plain(world, owner, args.plain, np.random.default_rng(7))
    recorded = 0
    if not args.no_install:
        with shared_write_unit(world.sql) as conn:
            vschema.install(conn)
        cur = args.versions // 2
        first_year = 2026 - 2 * cur
        items: list[dict[str, Any]] = []

        def flush() -> None:
            nonlocal recorded
            if items:
                record_versions({"pack_id": PACK, "items": list(items)}, graph=world.graph, docs=world.docs,
                                vec=world.vec, sql=world.sql, principal=principal, channel="loader")
                recorded += len(items)
                items.clear()

        for a in range(args.articles):
            for k in range(args.versions):
                if args.accepted_only and k != cur:
                    continue
                body, chunks = article_body(a, k)
                vf = f"{first_year + 2 * k}-01-01"
                vt = None if k == args.versions - 1 else f"{first_year + 2 * k + 2}-01-01"
                items.append(_law_item(f"law:B:{a}", f"v{k}", body, chunks[:args.chunks], vf, vt))
            if len(items) >= 50:
                flush()
        rng = np.random.default_rng(11)
        for e in range(args.events):
            items.append(_event_item(f"ev:{e}", " ".join(_words(rng, 30)), f"2025-{1 + e % 12:02d}-01T00:00:00Z"))
            if len(items) >= 50:
                flush()
        flush()
    world.close()
    meta = {"articles": args.articles, "versions": args.versions, "chunks": args.chunks, "events": args.events,
            "plain": args.plain, "ann": args.ann, "accepted_only": args.accepted_only, "installed": not args.no_install,
            "recorded_items": recorded, "build_seconds": round(time.time() - started, 1), "path": "single.db"}
    (root / "bench.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    print(json.dumps(meta))


def _queries(n: int, articles: int) -> list[str]:
    rng = np.random.default_rng(99)
    out = []
    for _ in range(n):
        a = int(rng.integers(0, max(articles, 1)))
        body, _ = article_body(a, 0)
        words = body.split()
        start = int(rng.integers(0, len(words) - 6))
        out.append(" ".join(words[start:start + 5]))
    return out


def _dist(samples: list[float]) -> dict[str, float]:
    s = sorted(samples)
    return {"p50_ms": round(statistics.median(s), 2), "p95_ms": round(s[min(len(s) - 1, int(0.95 * len(s)))], 2),
            "max_ms": round(s[-1], 2), "n": len(s)}


def _timed(fn, runs: int) -> tuple[Any, list[float]]:
    out = fn()
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        out = fn()
        times.append((time.perf_counter() - t0) * 1000)
    return out, times


def _accepted(world: World, scope) -> tuple[set[str], set[str]]:
    """수용 원문 id와 수용 개정본 id(집합 형태)."""
    judge = scope.source_judge([PACK], None)
    with world.shared.read_transaction() as conn:
        judge.bind(conn)
        judge.load_all()
        judge.seal()
    sources = {i for i, ok in judge.decided.items() if ok}
    content = scope.content_ids(sources)
    return sources, set(content.values())


def _oracle(ids: list[str], ok, k: int) -> list[str]:
    return [i for i in ids if not str(i).startswith("vrev:") or ok(i)][:k]


def _scope_packs(size: int) -> list[str]:
    """The real pack, then pack names without rows (the scope size changes the vector path)."""
    return [PACK] + [f"pad-{i}" for i in range(max(size, 1) - 1)]


def _count_scoped(vec_mod, counter: dict[str, int]):
    """Count the calls of the ANN scope candidate stage (#705)."""
    real = vec_mod.SqliteVecStore._scoped_candidates

    def spy(self, *a, **kw):
        counter["n"] += 1
        return real(self, *a, **kw)

    return patch.object(vec_mod.SqliteVecStore, "_scoped_candidates", spy)


def cmd_measure(args) -> None:
    import opencrab
    from opencrab.pack.read_scope import read_scope
    from opencrab.stores import sqlite_vec_store as vec_mod
    from opencrab.versions import judge as judge_mod
    from opencrab.versions import search

    root = Path(args.dir)
    meta = json.loads((root / "bench.json").read_text(encoding="utf-8"))
    world = World(root / "single.db", ann=meta["ann"])
    principal = world.principal()
    scope = search.resolve(graph=world.graph, docs=world.docs, vec=world.vec, sql=world.sql,
                           full_scope=read_scope(world.sql, principal), args={})
    queries = _queries(args.queries, meta["articles"])
    acc_sources, acc_nodes = _accepted(world, scope)
    report: dict[str, Any] = {"opencrab": str(Path(opencrab.__file__).parent), "corpus": meta,
                              "present": scope.present, "accepted_sources": len(acc_sources),
                              "accepted_revisions": len(acc_nodes)}
    k = 10
    packs = _scope_packs(args.scope_packs)
    report["scope_packs"] = len(packs)
    scoped = {"n": 0}
    count_scoped = _count_scoped(vec_mod, scoped)
    count_scoped.start()

    from opencrab.ontology import query as query_mod

    def vector(version, limit=k, scope_packs=None):
        kw = {"version": version} if version is not None else {}
        # The oracle call lifts the leg cap (_VECTOR_LIMIT_MAX) so that it sees the full ranking.
        lift = patch.object(query_mod, "_VECTOR_LIMIT_MAX", limit) if limit > k else contextlib.nullcontext()
        with lift:
            hits = world.hybrid._vector_search(q, None, limit, pack_ids=scope_packs or packs, warnings=[], **kw)
        return [h.source_id for h in hits]

    def bm25(version, limit=k):
        kw = {"version": version} if version is not None else {}
        res = world.docs.node_bm25_search(q, pack_ids=packs, limit=limit, **kw)
        return [h["node_id"] for h in res[0]] if res is not None else None

    def fts(version, limit=k):
        kw = {"version": version} if version is not None else {}
        return [h["source_id"] for h in world.docs.keyword_search(q, pack_ids=packs, limit=limit, **kw)]

    legs = {"vector": (vector, lambda i: i in acc_sources), "bm25_db": (bm25, lambda i: i in acc_nodes),
            "fts": (fts, lambda i: i in acc_sources)}
    m2: dict[str, Any] = {}
    for name, (fn, ok) in legs.items():
        with_v, without = [], []
        mismatches = 0
        short = 0
        scoped_calls = 0
        for q in queries:
            before = scoped["n"]
            got, t1 = _timed(lambda fn=fn: fn(scope), args.runs)
            scoped_calls += scoped["n"] - before
            full, t2 = _timed(lambda fn=fn: fn(None, 500), 1)
            with_v += t1
            without += t2
            if got is None or full is None:
                continue
            expected = _oracle(full, ok, k)
            if len(expected) < k and len(full) < 500:
                # The call without a version has its own cap (the vector leg stops at
                # _VECTOR_LIMIT_MAX). The oracle then only knows a prefix of the answer.
                short += 1
                if got[: len(expected)] != expected:
                    mismatches += 1
            elif got != expected:
                mismatches += 1
        m2[name] = {"with_version": _dist(with_v), "oracle_call_limit_500": _dist(without),
                    "oracle_mismatches": mismatches, "oracle_prefix_only": short, "queries": len(queries),
                    "scoped_candidate_calls": scoped_calls}
    report["M2"] = m2
    if meta["ann"] and len(packs) > vec_mod._PACK_KNN_MAX:
        # The ANN path is approximate (#705). Its truth is the exact pack KNN of the one real
        # pack. The call without a version gives the recall of the existing ANN contract.
        recall: dict[str, Any] = {}
        for label, version in (("with_version", scope), ("without_version", None)):
            hit, same = 0, 0
            for q in queries:
                exact = vector(version, scope_packs=[PACK])
                approx = vector(version)
                hit += len(set(exact) & set(approx))
                same += exact == approx
            recall[label] = {"recall_at_k": round(hit / (k * len(queries)), 4), "same_order": same,
                             "queries": len(queries)}
        report["M2_ann_recall"] = recall
    other_meta = None
    if args.accepted:
        other_meta = json.loads((Path(args.accepted) / "bench.json").read_text(encoding="utf-8"))
        same_shape = all(other_meta[key] == meta[key] for key in ("articles", "versions", "chunks", "ann"))
        if not (other_meta["accepted_only"] and same_shape):
            # The current version index depends on --versions. Another shape compares other texts.
            report["M2_point_in_time_corpus"] = {"skipped": "the accepted corpus has another shape"}
            other_meta = None
    if other_meta is not None:
        other = World(Path(args.accepted) / "single.db", ann=meta["ann"])
        try:
            o_scope = search.resolve(graph=other.graph, docs=other.docs, vec=other.vec, sql=other.sql,
                                     full_scope=read_scope(other.sql, other.principal()), args={})

            def key_of(w: World, ids: list[str]) -> list[str]:
                conn = w.shared.connection()
                out = []
                for i in ids:
                    row = conn.execute("SELECT v.logical_id, v.version_key FROM content_sources cs JOIN "
                                       "content_revisions cr ON cr.content_id = cs.content_id JOIN versions v "
                                       "ON v.version_id = cr.version_id WHERE cs.source_id = ?", (i,)).fetchone()
                    out.append(f"{row[0]}/{row[1]}" if row else i)
                return out

            overlap = []
            for q in queries:
                a = key_of(world, [h.source_id for h in world.hybrid._vector_search(
                    q, None, k, pack_ids=packs, warnings=[], version=scope)])
                b = key_of(other, [h.source_id for h in other.hybrid._vector_search(
                    q, None, k, pack_ids=packs, warnings=[], version=o_scope)])
                fa = key_of(world, [h["source_id"] for h in world.docs.keyword_search(q, pack_ids=packs, limit=k,
                                                                                    version=scope)])
                fb = key_of(other, [h["source_id"] for h in other.docs.keyword_search(q, pack_ids=packs, limit=k,
                                                                                    version=o_scope)])
                overlap.append({"vector_same_order": a == b, "fts_same_order": fa == fb,
                                "fts_overlap": len(set(fa) & set(fb)) / max(len(fa), 1)})
            report["M2_point_in_time_corpus"] = {
                "vector_same_order": sum(o["vector_same_order"] for o in overlap),
                "fts_same_order": sum(o["fts_same_order"] for o in overlap),
                "fts_mean_overlap": round(statistics.mean(o["fts_overlap"] for o in overlap), 3),
                "queries": len(overlap)}
        finally:
            other.close()

    # M3: fetch_k 후보.
    m3: dict[str, Any] = {}
    real_fetch = vec_mod._version_fetch_k
    baseline = None
    def times(mult):
        return lambda n: min(max(int(n), 1) * mult, vec_mod._VEC0_K_MAX)

    candidates = [("n", lambda n: max(int(n), 1)), ("current", real_fetch)]
    candidates += [(f"x{mult}", times(mult)) for mult in (2, 8, 16, 32)]
    candidates.append(("k_max", lambda n: vec_mod._VEC0_K_MAX))
    if len(packs) > vec_mod._PACK_KNN_MAX:
        # The version fetch size serves the per-pack exact path only. Above the pack limit the
        # call keeps the size of a call without a version, so the candidates would all be equal.
        candidates = []
        m3["skipped"] = "the scope is above the pack limit; the version fetch size does not apply"
    for label, fn in candidates:
        calls = {"fallback": 0}
        real_match = vec_mod.SqliteVecStore._knn_matching

        def spy(self, *a, **kw):
            calls["fallback"] += 1
            return real_match(self, *a, **kw)

        times, results = [], []
        before = scoped["n"]
        with patch.object(vec_mod, "_version_fetch_k", fn), patch.object(vec_mod.SqliteVecStore, "_knn_matching",
                                                                         spy):
            for q in queries:
                got, t = _timed(lambda: vector(scope), args.runs)
                times += t
                results.append(got)
        if baseline is None:
            baseline = results
        m3[label] = {"latency": _dist(times), "fallback_calls": calls["fallback"],
                     "calls": len(queries) * (args.runs + 1), "same_results_as_n": results == baseline,
                     "scoped_candidate_calls": scoped["n"] - before}
    m3["current_value"] = {"mult": vec_mod._VERSION_FETCH_MULT, "k_for_request": real_fetch(
        __import__("opencrab.ontology.query", fromlist=["_vector_request_size"])._vector_request_size(
            k, overfetch=False))}
    report["M3"] = m3

    # M4: 수용 집합 계산 비용.
    times = []
    for _ in range(max(args.runs, 3)):
        t0 = time.perf_counter()
        _accepted(world, scope)
        times.append((time.perf_counter() - t0) * 1000)
    report["M4"] = {"accepted_set": _dist(times), "size": len(acc_sources)}

    # M5: 실행 계획.
    conn = world.shared.connection()
    set_sql = judge_mod.accepted_ids_query(b_param=str(scope.b), window_sql=scope.wsql,
                                           pack_condition=f"cv.pack_id = '{PACK}'")
    row_sql = ("SELECT j.value FROM json_each('[\"x\"]') j WHERE "
               + judge_mod.acceptance_condition("j.value", "source", b_param=str(scope.b), window_sql=scope.wsql))
    report["M5"] = {name: [str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                    for name, sql in (("set_form", set_sql), ("row_form", row_sql))}

    # M6: 노드 BM25 경로.
    m6: dict[str, Any] = {}
    no_scope = search.VersionScope(**{**scope.__dict__, "present": False})
    import os

    for label, env_off, version in (("db_index_version", False, scope), ("memory_degraded", True, scope),
                                    ("memory_without_versions", True, no_scope)):
        os.environ["OPENCRAB_BM25_DB_INDEX"] = "0" if env_off else "1"
        times, warns = [], set()
        for q in queries:
            (hits, w), t = _timed(lambda: world.hybrid._bm25_search_with_warnings(q, None, k, pack_ids=[PACK],
                                                                                   version=version), args.runs)
            times += t
            warns |= set(w)
        m6[label] = {"latency": _dist(times), "warnings": sorted(warns)}
    os.environ.pop("OPENCRAB_BM25_DB_INDEX", None)
    report["M6"] = m6
    count_scoped.stop()
    world.close()
    Path(args.out).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False)[:4000])


def cmd_plain(args) -> None:
    import opencrab
    from opencrab.auth import principal_scope
    from opencrab.mcp import tools

    root = Path(args.dir)
    world = World(root / "single.db", ann=False)
    principal = world.principal()
    queries = _queries(args.queries, 200)
    times, digests = [], []
    with patch.object(tools, "_get_context", world.context), principal_scope(principal):
        for q in queries:
            resp, t = _timed(lambda q=q: tools.dispatch_tool("ontology_query", {"question": q, "limit": 10,
                                                                                "pack_ids": [PACK]}), args.runs)
            times += t
            digests.append(hashlib.sha256(json.dumps(
                {k: v for k, v in resp.items() if k not in ("subject_id",)}, sort_keys=True,
                ensure_ascii=False).encode()).hexdigest())
    world.close()
    report = {"opencrab": str(Path(opencrab.__file__).parent), "latency": _dist(times), "digests": digests}
    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "digests"}))


def cmd_compare(args) -> None:
    base = json.loads(Path(args.base).read_text(encoding="utf-8"))
    head = json.loads(Path(args.head).read_text(encoding="utf-8"))
    same = base["digests"] == head["digests"]
    print(json.dumps({"results_equal": same, "base": base["latency"], "head": head["latency"]}))
    raise SystemExit(0 if same else 1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("dir", type=os.path.expanduser)
    b.add_argument("--articles", type=int, default=400)
    b.add_argument("--versions", type=int, default=5)
    b.add_argument("--chunks", type=int, default=2)
    b.add_argument("--events", type=int, default=200)
    b.add_argument("--plain", type=int, default=2000)
    b.add_argument("--ann", action="store_true")
    b.add_argument("--accepted-only", action="store_true")
    b.add_argument("--no-install", action="store_true")
    m = sub.add_parser("measure")
    m.add_argument("dir", type=os.path.expanduser)
    m.add_argument("out", type=os.path.expanduser)
    m.add_argument("--runs", type=int, default=5)
    m.add_argument("--queries", type=int, default=30)
    m.add_argument("--accepted", type=os.path.expanduser)
    m.add_argument("--scope-packs", type=int, default=1)
    p = sub.add_parser("plain")
    p.add_argument("dir", type=os.path.expanduser)
    p.add_argument("out", type=os.path.expanduser)
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--queries", type=int, default=30)
    c = sub.add_parser("compare")
    c.add_argument("base", type=os.path.expanduser)
    c.add_argument("head", type=os.path.expanduser)
    args = parser.parse_args()
    {"build": cmd_build, "measure": cmd_measure, "plain": cmd_plain, "compare": cmd_compare}[args.command](args)


if __name__ == "__main__":
    main()
