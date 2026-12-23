#!/usr/bin/env python3
"""새 프로세스의 첫 넓은 범위 벡터 질의가 걸리는 시간과 그 프로세스의 메모리를 합성 DB로 잰다 (#956).

설계: ``docs/issue-956-ann-cold-start.md``. 이 스크립트는 지정한 폴더의 합성 DB만 연다. 임베딩을 부르지
않고 난수 벡터를 쓴다. 측정 대상은 인터프리터가 import하는 ``opencrab``이며 그 경로를 결과에 남긴다.
#956 이전 코드도 같은 명령으로 잴 수 있다(``PYTHONPATH``를 그 체크아웃으로 둔다).

하위 명령:

- ``build <db> <행 수> [--packs N]``: 팩마다 벡터 덩이가 따로 생기는 DB를 만든다. 기본 팩 수와 행 수의
  비율에서 덩이의 절반쯤이 빈 자리다.
- ``first <db> <out.json> [--cold] [--hold 초] [--evict]``: 저장소를 열고 첫 질의와 둘째 질의를 잰 뒤 메모리를 적는다.
  ``--cold``이면 먼저 DB, WAL과 행 파일을 페이지 캐시에서 내린다. ``--hold``이면 메모리를 적기 전과 뒤에
  그만큼 기다린다. 두 프로세스를 함께 띄워 나눈 몫(PSS)을 볼 때 쓴다. ``crc_s``는 첫 질의 가운데 행 파일의 CRC를
  확인한 시간이다. ``--evict``이면 메모리를 적은 뒤 커널에 캐시 배열의 회수를 요청하고(``MADV_PAGEOUT``)
  다음 질의를 잰다. ``first_query_cpu_s``는 첫 질의의 CPU 시간이다. 수정 전 코드의 배열은 swap으로 가고, 행 파일의 배열은 버려진다. Linux 전용이다.
- ``writes <db> <out.json>``: 삽입, 덮어쓰기, 삭제 뒤의 첫 질의를 되풀이해 잰다. 끝으로 팩의 3분의 1에 한
  행씩 더한 뒤의 첫 질의를 잰다(``wide_s``). 이 질의가 행 파일을 다시 쓴다. DB를 바꾼다.
- ``change <db> <행 수> <팩 수>``: 질의 없이 행을 더해, 행 파일이 모르는 쓰기를 남긴다.

실행 예:
    python scripts/qa/bench_ann_cold_start.py build /tmp/bench/v.db 180000
    python scripts/qa/bench_ann_cold_start.py first /tmp/bench/v.db /tmp/bench/first.json --cold
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import json
import mmap
import os
import statistics
import time

import numpy as np

DIM = 1024
N_RESULTS = 24
MEMORY_KEYS = ("Rss", "Pss", "Pss_Anon", "Pss_File", "Anonymous", "Shared_Clean", "Private_Clean", "Private_Dirty", "Swap")


def _vectors(rng, count):
    return rng.standard_normal((count, DIM)).astype(np.float32)


def _embed(texts):
    return [_vectors(np.random.default_rng(len(text)), 1)[0].tolist() for text in texts]


def _open(db):
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    return SqliteVecStore(db, embedding_function=_embed, dim=DIM, ann="binary")


def _packs(store):
    rows = store._conn.execute(f"SELECT DISTINCT partition00 FROM {store._table}_chunks ORDER BY 1")
    return [row[0] for row in rows]


def _insert(store, first, vectors, packs):
    for start in range(0, len(packs), 500):
        numbered = list(enumerate(packs[start:start + 500], first + start))
        store.upsert_precomputed(
            [f"document text {i}" for i, _ in numbered],
            [{"pack_id": pack, "space": f"sp{i % 6}", "node_id": f"node-{i:07d}", "title": f"title {i}"}
             for i, pack in numbered],
            [f"id-{i:07d}" for i, _ in numbered],
            vectors[start:start + 500].tolist(),
        )


def cmd_build(args):
    store = _open(args.db)
    rng = np.random.default_rng(11)
    names = np.array([f"pack{i:04d}" for i in range(args.packs)])
    started = time.perf_counter()
    for first in range(0, args.rows, 5000):
        size = min(5000, args.rows - first)
        _insert(store, first, _vectors(rng, size), names[rng.integers(0, args.packs, size)].tolist())
        print(f"inserted {first + size} in {time.perf_counter() - started:.0f}s", flush=True)
    chunks = store._conn.execute(f"SELECT count(*) FROM {store._table}_chunks").fetchone()[0]
    store.close()
    print(json.dumps({"rows": args.rows, "packs": args.packs, "chunks": chunks}))


def cmd_change(args):
    store = _open(args.db)
    rng = np.random.default_rng(args.rows)
    first = store._conn.execute(f"SELECT max(rowid) FROM {store._table}_rowids").fetchone()[0] + 1_000_000
    names = _packs(store)[: args.packs]
    _insert(store, first, _vectors(rng, args.rows), [names[i % len(names)] for i in range(args.rows)])
    store.close()


def _drop_page_cache(db):
    for path in glob.glob(glob.escape(db) + "*"):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def _memory():
    out = {}
    with open("/proc/self/smaps_rollup", encoding="ascii") as handle:
        for line in handle:
            key, _, value = line.partition(":")
            if key in MEMORY_KEYS:
                out[key + "_mb"] = round(int(value.split()[0]) / 1024, 1)
    with open("/proc/self/status", encoding="ascii") as handle:
        for line in handle:
            if line.startswith("VmHWM"):
                out["peak_rss_mb"] = round(int(line.split()[1]) / 1024, 1)
    return out


def _evict(cache):
    """캐시 배열의 페이지를 메모리에서 내린다. 커널은 요청을 덜 따를 수 있으므로 RSS의 변화를 함께 적는다."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.madvise.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int)
    pageout = 21  # MADV_PAGEOUT, not in the mmap module
    before = _memory()["Rss_mb"]
    for array in (cache.bits, cache.q8, cache.scale):
        start = -(-array.ctypes.data // mmap.PAGESIZE) * mmap.PAGESIZE
        length = (array.ctypes.data + array.nbytes - start) // mmap.PAGESIZE * mmap.PAGESIZE
        if length > 0 and libc.madvise(start, length, pageout):
            raise OSError(ctypes.get_errno(), "madvise")
    return round(before - _memory()["Rss_mb"], 1)


def _time_crc():
    """행 파일의 CRC 확인에 든 시간을 모으는 목록. #956 이전 코드에서는 빈 목록이다."""
    spent = []
    try:
        from opencrab.stores import _ann_rows
    except ImportError:
        return spent
    check = _ann_rows._region_crc

    def timed(*args):
        started = time.perf_counter()
        try:
            return check(*args)
        finally:
            spent.append(time.perf_counter() - started)

    _ann_rows._region_crc = timed
    return spent


def _query_seconds(store, text, scope):
    started = time.perf_counter()
    hits = store.query(text, n_results=N_RESULTS, where=scope)
    seconds = time.perf_counter() - started
    assert len(hits) == N_RESULTS
    return seconds, [(hit["id"], hit["distance"]) for hit in hits]


def _report(args, store, **fields):
    import opencrab

    cache = store._ann_cache
    fields = {
        "opencrab": opencrab.__file__, "vectors": len(cache.ids),
        "rows_on_file": bool(getattr(cache.buffer, "on_file", False)), **fields,
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(fields, handle, indent=2)
    print(json.dumps({k: v for k, v in fields.items() if k != "answers"}), flush=True)


def cmd_first(args):
    if args.cold:
        _drop_page_cache(args.db)
    store = _open(args.db)
    before = _memory()
    crc = _time_crc()
    scope = {"pack_id": {"$in": _packs(store)}}
    cpu = time.process_time()
    first, answer = _query_seconds(store, "first question", scope)
    cpu = time.process_time() - cpu
    second, _ = _query_seconds(store, "first question", scope)
    more = [_query_seconds(store, "x" * (20 + i), scope) for i in range(10)]
    time.sleep(args.hold)
    memory = _memory()
    time.sleep(args.hold)  # the other process of a pair still reads its memory
    evicted = {}
    if args.evict:
        evicted["evicted_mb"] = _evict(store._ann_cache)
        evicted["after_evict_s"] = round(_query_seconds(store, "first question", scope)[0], 3)
    _report(
        args, store, first_query_s=round(first, 3), first_query_cpu_s=round(cpu, 3), load=os.getloadavg()[0], second_query_s=round(second, 3),
        warm_median_s=round(statistics.median(s for s, _ in more), 3), memory_before=before,
        memory=memory, crc_s=round(sum(crc), 3), **evicted, answers=[answer, *(a for _, a in more)],
    )
    store.close()


def cmd_writes(args):
    store = _open(args.db)
    names = _packs(store)
    scope = {"pack_id": {"$in": names}}
    _query_seconds(store, "first question", scope)
    rng = np.random.default_rng(5)
    base = store._conn.execute(f"SELECT max(rowid) FROM {store._table}_rowids").fetchone()[0] + 2_000_000
    old = [row[0] for row in store._conn.execute(
        f"SELECT id FROM {store._table}_rowids ORDER BY rowid LIMIT ?", (args.repeat,))]
    times = {"none": [], "insert": [], "upsert": [], "delete": []}
    for i in range(args.repeat):
        node, meta = f"id-{base + i:07d}", {"pack_id": names[i % 3], "space": "sp1"}
        for kind in times:
            if kind in ("insert", "upsert"):
                store.upsert_precomputed(["text"], [meta], [node], [_vectors(rng, 1)[0].tolist()])
            elif kind == "delete":
                store.delete([old[i]])
            times[kind].append(_query_seconds(store, "first question", scope)[0])
    memory = _memory()
    buffer = store._ann_cache.buffer  # a write clears the cache
    wide = names[: len(names) // 3]
    _insert(store, base + 1_000_000, _vectors(rng, len(wide)), wide)
    seconds, _ = _query_seconds(store, "first question", scope)
    _report(
        args, store, memory=memory, wide_s=round(seconds, 3), wide_chunks=len(wide),
        wide_moved_rows=store._ann_cache.buffer is not buffer,
        median_s={kind: round(statistics.median(values), 3) for kind, values in times.items()},
        max_s={kind: round(max(values), 3) for kind, values in times.items()},
    )
    store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(required=True)
    build = sub.add_parser("build")
    build.add_argument("db", type=os.path.expanduser)
    build.add_argument("rows", type=int)
    build.add_argument("--packs", type=int, default=300)
    build.set_defaults(run=cmd_build)
    change = sub.add_parser("change")
    change.add_argument("db", type=os.path.expanduser)
    change.add_argument("rows", type=int)
    change.add_argument("packs", type=int)
    change.set_defaults(run=cmd_change)
    first = sub.add_parser("first")
    first.add_argument("db", type=os.path.expanduser)
    first.add_argument("out", type=os.path.expanduser)
    first.add_argument("--cold", action="store_true")
    first.add_argument("--hold", type=float, default=0.0)
    first.add_argument("--evict", action="store_true")
    first.set_defaults(run=cmd_first)
    writes = sub.add_parser("writes")
    writes.add_argument("db", type=os.path.expanduser)
    writes.add_argument("out", type=os.path.expanduser)
    writes.add_argument("--repeat", type=int, default=5)
    writes.set_defaults(run=cmd_writes)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
