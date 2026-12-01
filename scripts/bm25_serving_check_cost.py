"""Cost of the node BM25 serving check (#554) on a synthetic index.

The script builds a synthetic SQLite doc store (or reuses one), then measures:

- the serving check alone, on the store connection and on a new connection;
- the warm latency of the BM25 leg over a fixed query mix, with the check on and with
  the check replaced by a no-op. The leg is ``HybridQuery._bm25_search_with_warnings``
  with the BM25 limit of the query profile, the call that
  ``scripts/search_baseline.py`` times against the 500 ms leg requirement.

Usage:
    bm25_serving_check_cost.py --db <path> [--build <rows>] [--repeat <n>]

``--build`` makes a new file and refuses an existing path. Run it on a scratch disk,
one run at a time, inside the repository's resource wrapper on a shared device.
The design is ``docs/issue-554-bm25-serving-check.md``.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from opencrab.ontology import query as qmod
from opencrab.ontology.query import HybridQuery
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

_SEED = 554
_WORDS = 6000
_KO = ["건축", "설계", "변경이유", "구조물", "안전관리"]
_PACKS = 7
_REQUEST_LIMIT = 10  # the request limit; the leg limit comes from the query profile

# Rare terms, two-term queries, a Korean term, and a term that every document holds
# (the indexed node text carries the property key "pack id").
QUERIES = [
    "w17", "w2048", "w5999", "w333",
    "w10 w20", "w4000 w4001", "w123 w5432",
    "건축",
    "w1 건축 w2",
    "text pack w77",
]


def build(path: Path, rows: int) -> None:
    if path.exists():
        raise SystemExit(f"refusing to build over an existing file: {path}")
    rng = random.Random(_SEED)
    vocab = [f"w{i}" for i in range(_WORDS)] + _KO
    store = LocalSQLDocStore(str(path))
    if not store.supports_node_bm25:
        raise SystemExit("this SQLite build has no node BM25 index support")
    batch = 5000
    for start in range(0, rows, batch):
        with store._tx() as conn:
            for i in range(start, min(rows, start + batch)):
                words = " ".join(rng.choice(vocab) for _ in range(rng.randint(10, 60)))
                props = json.dumps({"text": words, "pack_id": f"p{i % _PACKS}"})
                conn.execute(
                    "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                    "VALUES (?, ?, 'Note', ?, '2026-01-01T00:00:00+00:00')",
                    ("evidence", f"n{i:07d}", props),
                )
        store.node_bm25_sync_pending()
    store.close()


def _summary(values: list[float]) -> dict[str, float]:
    values = sorted(values)
    p95 = values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]
    return {"n": len(values), "p50_ms": round(statistics.median(values), 3),
            "p95_ms": round(p95, 3), "max_ms": round(values[-1], 3)}


def check_cost(store: LocalSQLDocStore, path: Path, repeat: int) -> dict[str, Any]:
    fault = getattr(nbm, "serving_fault", None)
    if fault is None:
        return {"available": False}
    warm: list[float] = []
    conn = store._conn
    for _ in range(repeat):
        conn.execute("BEGIN")
        try:
            pending = nbm.has_pending(conn)
            t = time.perf_counter()
            result = fault(conn, pending=pending)
            warm.append((time.perf_counter() - t) * 1000)
        finally:
            conn.commit()
        if result is not None:
            raise SystemExit(f"the synthetic index fails the serving check: {result}")
    fresh: list[float] = []
    for _ in range(max(5, repeat // 5)):
        other = sqlite3.connect(path)
        try:
            other.execute("BEGIN")
            pending = nbm.has_pending(other)
            t = time.perf_counter()
            fault(other, pending=pending)
            fresh.append((time.perf_counter() - t) * 1000)
            other.commit()
        finally:
            other.close()
    return {"available": True, "warm": _summary(warm), "new_connection": _summary(fresh)}


class _NoGraph:
    available = False


class _NoVector:
    available = False

    def query(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


def search_latency(store: LocalSQLDocStore, repeat: int) -> dict[str, Any]:
    packs = [f"p{i}" for i in range(_PACKS)]
    real = getattr(nbm, "serving_fault", None)
    modes = ["on", "off"] if real is not None else ["off"]
    samples: dict[str, list[float]] = {m: [] for m in modes}
    per_query: dict[str, dict[str, list[float]]] = {q: {m: [] for m in modes} for q in QUERIES}
    limits = {q: qmod._profile_for_query(q, _REQUEST_LIMIT, 1).bm25_limit for q in QUERIES}
    hq = HybridQuery(_NoVector(), _NoGraph())
    hq._doc_store = store
    # Every leg call must answer from the DB index. A memory-path answer (kill switch,
    # index not ready) would time something else and would first build the memory index
    # of the whole corpus, so the run stops before that path starts.
    db_search = store.node_bm25_search
    answered: list[int] = [0]

    def counted(question: str, **kwargs: Any) -> Any:
        result = db_search(question, **kwargs)
        if result is None:  # SystemExit passes through the leg's ``except Exception``
            raise SystemExit(f"the DB index is not ready for {question!r}")
        answered[0] += 1
        return result

    store.node_bm25_search = counted  # type: ignore[method-assign]

    def leg(q: str) -> list[str]:
        if hq._node_index_store() is None:
            raise SystemExit(f"the DB index path is off for {q!r} (kill switch or not ready)")
        before = answered[0]
        hits, warnings = hq._bm25_search_with_warnings(q, None, limits[q], pack_ids=packs)
        if answered[0] != before + 1:
            raise SystemExit(f"the DB index did not answer {q!r}; the leg took another path")
        if any(w == nbm.UNAVAILABLE_WARNING for w in warnings):
            raise SystemExit(f"the synthetic index reports unavailable for {q!r}")
        return hits

    for q in QUERIES:  # warm-up: page cache and the posting cache
        leg(q)
    try:
        for _ in range(repeat):
            for q in QUERIES:
                for mode in modes:  # interleaved, so drift hits both modes alike
                    if real is not None:
                        nbm.serving_fault = real if mode == "on" else (lambda conn, *, pending: None)
                    t = time.perf_counter()
                    leg(q)
                    ms = (time.perf_counter() - t) * 1000
                    samples[mode].append(ms)
                    per_query[q][mode].append(ms)
    finally:
        if real is not None:
            nbm.serving_fault = real
        store.node_bm25_search = db_search  # type: ignore[method-assign]
        hq.shutdown_bm25()
    return {
        "leg": "HybridQuery._bm25_search_with_warnings",
        "bm25_limit": sorted(set(limits.values())),
        "modes": {m: _summary(v) for m, v in samples.items()},
        "per_query_p95_ms": {q: {m: _summary(v)["p95_ms"] for m, v in d.items()} for q, d in per_query.items()},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--build", type=int, default=None)
    ap.add_argument("--repeat", type=int, default=20)
    args = ap.parse_args(argv)
    path = Path(args.db).resolve()
    if args.build is not None:
        started = time.perf_counter()
        build(path, args.build)
        build_s = round(time.perf_counter() - started, 1)
    else:
        build_s = None
    store = LocalSQLDocStore(str(path))
    if not store.node_bm25_ready():
        raise SystemExit("the node BM25 index is not ready")
    status = store.node_bm25_status()
    report = {
        "sqlite": sqlite3.sqlite_version,
        "rows": status["doc_count"],
        "build_s": build_s,
        "check": check_cost(store, path, args.repeat * 5),
        "search": search_latency(store, args.repeat),
        "leg_budget_ms": 500,
    }
    store.close()
    json.dump(report, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
