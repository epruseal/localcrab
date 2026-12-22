#!/usr/bin/env python3
"""큰 범위 벡터 질의의 지연과 재현율을 합성 DB로 잰다 (#705).

설계: ``docs/issue-705-ann-scope-freshness.md``. 측정 기록: ``docs/records/issue-705-ann-scope-2026-12-01.md``.
이 스크립트는 지정한 파일만 열고 라이브 데이터를 건드리지 않는다. 측정 대상 코드는 실행한
인터프리터가 import하는 ``opencrab``이며 그 경로를 결과에 남긴다.

하위 명령:

- ``schema``: 임시 DB에서 vec0 shadow 표의 정의와 rowid 발급을 출력한다. ``{table}_rowids``가
  ``AUTOINCREMENT``이고 가장 큰 rowid를 지운 뒤 넣은 행이 더 큰 rowid를 받는다는 사실을 보인다.
- ``build <db> <rows>``: 팩 60개, 군집 64개, 공간 6개(+ 희소 공간 ``rare`` 약 0.5%)인 합성 DB를 만든다.
  같은 인자는 같은 DB를 만든다.
- ``measure <db> <label> <out.json> [--reference] [--ann binary|off] [--kinds a,b]``: 질의 종류마다
  지연을 재고, ``--reference``이면 팩별 정확 KNN 정답과 비교한 재현율과 같은 후보 규칙의 시뮬레이션
  재현율을 더한다. ``--kinds``는 잴 질의 종류를 고른다(기본은 전부).

질의 종류: ``global``(필터 없음), ``scope``(팩 60개), ``scope_common``(팩 60개 + 질의 군집의 공간),
``scope_offcluster``(팩 60개 + 다른 군집의 공간), ``scope_rare``, ``scope_absent``(맞는 행 없음),
``scope33``(팩 33개 + 질의 군집의 공간), ``scope33_pack``(팩 33개만), ``residual_only``(공간 조건만,
팩 조건 없음), ``residual_offcluster``(다른 군집의 공간만), ``residual_rare``(희소 공간만).

실행 예:
    python scripts/qa/bench_ann_scope.py build /tmp/synth.db 180000
    python scripts/qa/bench_ann_scope.py measure /tmp/synth.db after /tmp/after.json --reference
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import tempfile
import time
import zlib

import numpy as np

DIM = 1024
PACKS = [f"pack{i:02d}" for i in range(60)]
CLUSTERS = 64
N_RESULTS = 24
RUNS = 15
WARMUP = 3
REFERENCE_RUNS = 5


def _centers():
    rng = np.random.default_rng(7)
    return rng.standard_normal((CLUSTERS, DIM)).astype(np.float32)


CENTERS = _centers()


def embed(texts):
    """질의 문장 ``c<군집>:<이름>``을 그 군집 중심 근처의 벡터로 바꾼다."""
    out = []
    for text in texts:
        cluster = int(text.split(":")[0][1:])
        rng = np.random.default_rng(zlib.crc32(text.encode()))
        out.append((CENTERS[cluster] + 0.3 * rng.standard_normal(DIM)).astype(np.float32).tolist())
    return out


def _where(kind, cluster):
    from opencrab.ontology.query import _build_chroma_where

    common = [f"sp{cluster % 6}"]
    return {
        "global": None,
        "scope": _build_chroma_where(spaces=None, pack_ids=PACKS),
        "scope_common": _build_chroma_where(spaces=common, pack_ids=PACKS),
        "scope_offcluster": _build_chroma_where(spaces=[f"sp{(cluster + 1) % 6}"], pack_ids=PACKS),
        "scope_rare": _build_chroma_where(spaces=["rare"], pack_ids=PACKS),
        "scope_absent": _build_chroma_where(spaces=["nosuch"], pack_ids=PACKS),
        "scope33": _build_chroma_where(spaces=common, pack_ids=PACKS[:33]),
        "scope33_pack": _build_chroma_where(spaces=None, pack_ids=PACKS[:33]),
        "residual_only": _build_chroma_where(spaces=common, pack_ids=None),
        "residual_offcluster": _build_chroma_where(spaces=[f"sp{(cluster + 1) % 6}"], pack_ids=None),
        "residual_rare": _build_chroma_where(spaces=["rare"], pack_ids=None),
    }[kind]


KINDS = [
    "global", "scope", "scope_common", "scope_offcluster", "scope_rare", "scope_absent",
    "scope33", "scope33_pack", "residual_only", "residual_offcluster", "residual_rare",
]


def cmd_schema(_args):
    import sqlite_vec

    with tempfile.TemporaryDirectory() as tmp:
        conn = sqlite3.connect(os.path.join(tmp, "schema.db"))
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute(
            "CREATE VIRTUAL TABLE v USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT partition key, "
            "embedding float[8] distance_metric=cosine, embedding_bit bit[8], +document TEXT, +metadata TEXT)"
        )
        print("sqlite_vec", sqlite_vec.__version__ if hasattr(sqlite_vec, "__version__") else "?")
        for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE name LIKE 'v%' ORDER BY name"):
            print(name, "|", sql)
        for i in range(5):
            vec = [float(i + 1)] * 8
            conn.execute(
                "INSERT INTO v(node_id, pack_id, embedding, embedding_bit, document, metadata)"
                " VALUES (?, ?, ?, vec_quantize_binary(?), ?, ?)",
                (f"n{i}", "AB"[i % 2], json.dumps(vec), json.dumps(vec), f"d{i}", "{}"),
            )
        conn.commit()
        print("rowids", conn.execute("SELECT rowid, id FROM v_rowids ORDER BY rowid").fetchall())
        conn.execute("DELETE FROM v WHERE node_id = 'n4'")
        conn.execute(
            "INSERT INTO v(node_id, pack_id, embedding, embedding_bit, document, metadata)"
            " VALUES ('n9', 'A', ?, vec_quantize_binary(?), 'd9', '{}')",
            (json.dumps([9.0] * 8), json.dumps([9.0] * 8)),
        )
        conn.commit()
        print("after deleting the largest rowid and inserting",
              conn.execute("SELECT rowid, id FROM v_rowids ORDER BY rowid").fetchall())
        print("stamp", conn.execute("SELECT max(rowid), count(*) FROM v_rowids").fetchone())
        conn.close()


def cmd_build(args):
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    store = SqliteVecStore(args.db, embedding_function=lambda texts: [], dim=DIM, ann="binary")
    rng = np.random.default_rng(11)
    insert_sql = store._insert_sql()
    t0 = time.perf_counter()
    done = 0
    while done < args.rows:
        size = min(5000, args.rows - done)
        cluster = rng.integers(0, CLUSTERS, size)
        vecs = CENTERS[cluster] + 0.8 * rng.standard_normal((size, DIM)).astype(np.float32)
        rare = rng.random(size) < 0.005
        packs = rng.integers(0, len(PACKS), size)
        with store._tx() as conn:
            for j in range(size):
                i = done + j
                meta = {
                    "pack_id": PACKS[packs[j]],
                    "space": "rare" if rare[j] else f"sp{cluster[j] % 6}",
                    "node_id": f"node-{i:07d}",
                    "node_type": "Concept",
                    "source_id": f"src-{i // 7:07d}",
                    "source_path": f"docs/section-{i % 997}/file-{i % 31}.md",
                    "chunk": int(i % 13),
                    "title": f"synthetic title {i}",
                }
                conn.execute(
                    insert_sql,
                    store._insert_params(f"id-{i:07d}", f"document text {i}", meta, vecs[j].tolist()),
                )
        done += size
        print(f"inserted {done} in {time.perf_counter() - t0:.1f}s", flush=True)
    store.close()
    print(json.dumps({"rows": args.rows, "seconds": round(time.perf_counter() - t0, 1)}))


class _Truth:
    """팩별 정확 KNN(팩마다 k=4096, 팩당 행 수보다 크다)으로 모든 행의 정확한 거리를 얻는다."""

    def __init__(self, store, text):
        from opencrab.stores import sqlite_vec_store

        self.qvec = embed([text])[0]
        self.rows = []
        for pack in PACKS:
            self.rows.extend(store._knn(self.qvec, sqlite_vec_store._VEC0_K_MAX, pack=pack))
        self.rows.sort(key=lambda r: r["distance"])
        self.distance = {r["id"]: r["distance"] for r in self.rows}
        self.metadata = {r["id"]: r["metadata"] for r in self.rows}

    def top(self, where, n=N_RESULTS):
        from opencrab.stores.sqlite_vec_store import _build_predicate

        pred = _build_predicate(where)
        return [r["id"] for r in self.rows if pred is None or pred(r["metadata"])][:n]


def _simulate(cache, truth, where, budget):
    """설계 A3, A4의 후보 규칙을 이 스크립트 안에서 따로 계산한 재현율. 제품 코드의 도우미를 부르지 않는다.

    범위 행(팩 값이 범위 안)을 hamming 순서로 처리한다. 첫 블록은 상위 ``budget``개이고 그 뒤 블록은
    직전 크기의 두 배다. 블록에서 조건에 맞는 행을 모두 후보로 두고 맞은 수가 ``budget`` 이상이면 멈춘다.
    그 뒤 int8 상위 R개를 정확한 거리로 정렬해 상위 n개를 낸다.
    """
    from opencrab.stores.sqlite_vec_store import _build_predicate, _extract_pack_values, _sign_bits

    pred = _build_predicate(where)
    scope = set(_extract_pack_values(where) or PACKS)
    qbits = np.frombuffer(_sign_bits(truth.qvec), dtype=np.uint8)
    bits = cache.bits.view(np.uint8) if cache.bits.dtype != np.uint8 else cache.bits
    slots = getattr(cache, "slots", None)  # None: code before #956, a row is its own slot
    slots = np.arange(len(cache.ids)) if slots is None else slots
    ham = np.bitwise_count(bits ^ qbits).sum(axis=1, dtype=np.uint32)[slots]
    scoped = np.array([i for i, nid in enumerate(cache.ids) if truth.metadata[nid].get("pack_id") in scope])
    order = scoped[np.argsort(ham[scoped], kind="stable")]
    matched, offset, size = [], 0, budget
    while offset < len(order):
        block = order[offset:offset + size]
        offset += len(block)
        matched.extend(int(i) for i in block if pred(truth.metadata[cache.ids[i]]))
        if len(matched) >= budget:
            break
        size = min(size * 2, 65536)
    if not matched:
        return []
    cand = np.array(matched)
    q = np.asarray(truth.qvec, dtype=np.float32)
    sub = cache.q8[slots[cand]].astype(np.float32) * cache.scale[slots[cand], None]
    den = np.linalg.norm(sub, axis=1) * (np.linalg.norm(q) or 1.0)
    den[den == 0] = 1.0
    sims = (sub @ q) / den
    r = min(len(cand), max(3 * N_RESULTS, N_RESULTS + 20))
    top = cand[np.argsort(-sims, kind="stable")[:r]]
    return sorted((cache.ids[i] for i in top), key=lambda nid: truth.distance[nid])[:N_RESULTS]


def _recall(got, ref):
    if not ref:
        return 1.0 if not got else 0.0
    return len(set(got) & set(ref)) / len(ref)


def cmd_measure(args):
    import opencrab
    from opencrab.stores import sqlite_vec_store
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    ann = "" if args.ann == "off" else "binary"
    report = {"label": args.label, "ann": args.ann, "opencrab": opencrab.__file__}
    store = SqliteVecStore(args.db, embedding_function=embed, dim=DIM, ann=ann)
    conn = store._conn
    t0 = time.perf_counter()
    store.query("c0:warm", n_results=N_RESULTS)
    report["first_query_with_build_s"] = round(time.perf_counter() - t0, 2)
    micro = {}
    for name, sql in (
        ("data_version", "PRAGMA data_version"),
        ("stamp", f"SELECT max(rowid), count(*) FROM {store._table}_rowids"),
    ):
        times = []
        for _ in range(30):
            t = time.perf_counter()
            conn.execute(sql).fetchone()
            times.append((time.perf_counter() - t) * 1000)
        micro[name + "_ms_median"] = round(statistics.median(times), 3)
    report["micro"] = micro
    cache = store._ann_cache if ann else None
    budget = max(store._ann_coarse_k, sqlite_vec_store._VEC0_K_MAX)
    results = {}
    kinds = args.kinds.split(",") if args.kinds else KINDS
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        raise SystemExit(f"unknown kinds: {unknown}")
    for kind in kinds:
        times, counts, recalls, simulated = [], [], [], []
        for run in range(RUNS + WARMUP):
            cluster = run % CLUSTERS
            text = f"c{cluster}:q{run}"
            where = _where(kind, cluster)
            t = time.perf_counter()
            hits = store.query(text, n_results=N_RESULTS, where=where)
            elapsed = (time.perf_counter() - t) * 1000
            if run < WARMUP:
                continue
            times.append(elapsed)
            counts.append(len(hits))
            if args.reference and run < WARMUP + REFERENCE_RUNS and kind != "global":
                truth = _Truth(store, text)
                ref = truth.top(where)
                recalls.append(_recall([h["id"] for h in hits], ref))
                if cache is not None and kind.startswith("scope"):
                    simulated.append(_recall(_simulate(cache, truth, where, budget), ref))
        times.sort()
        entry = {
            "median_ms": round(statistics.median(times), 1),
            "p95_ms": round(times[int(0.95 * (len(times) - 1))], 1),
            "max_ms": round(times[-1], 1),
            "mean_hits": round(statistics.mean(counts), 1),
            "min_hits": min(counts),
        }
        if recalls:
            entry["recall_vs_exact"] = round(statistics.mean(recalls), 3)
        if simulated:
            entry["recall_simulated_rule"] = round(statistics.mean(simulated), 3)
        results[kind] = entry
        print(kind, entry, flush=True)
    report["queries"] = results
    if ann and hasattr(store, "_ann_seen") and store._ann_cache is not None:
        fresh = []
        for _ in range(30):
            t = time.perf_counter()
            store._ann_cache_fresh(store._ann_cache)
            fresh.append((time.perf_counter() - t) * 1000)
        report["micro"]["fresh_fast_path_ms_median"] = round(statistics.median(fresh), 3)
    store.close()
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("schema")
    build = sub.add_parser("build")
    build.add_argument("db")
    build.add_argument("rows", type=int)
    measure = sub.add_parser("measure")
    measure.add_argument("db")
    measure.add_argument("label")
    measure.add_argument("out")
    measure.add_argument("--reference", action="store_true")
    measure.add_argument("--ann", choices=["binary", "off"], default="binary")
    measure.add_argument("--kinds", default="", help="comma-separated subset of the query kinds")
    args = parser.parse_args()
    {"schema": cmd_schema, "build": cmd_build, "measure": cmd_measure}[args.command](args)


if __name__ == "__main__":
    main()
