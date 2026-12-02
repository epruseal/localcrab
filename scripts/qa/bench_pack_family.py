#!/usr/bin/env python3
"""팩 수에 따른 질의 지연과 계열 지정(``pack_family``) 결과 동등을 합성 DB로 잰다 (#585).

설계와 해석: ``docs/issue-585-pack-family.md``. 이 스크립트는 지정한 폴더 안의 파일만 만들고
열며 라이브 데이터를 건드리지 않는다. 측정 대상 코드는 실행한 인터프리터가 import하는
``opencrab``이며 그 경로를 결과에 남긴다.

하위 명령:

- ``build <dir> <packs> <nodes>``: ``<dir>``에 실제 로컬 저장소(등록부, 그래프, 문서, sqlite-vec)를
  만든다. 사용자 alice가 계열 ``fam``의 팩 ``<packs>``개를 갖고 노드 ``<nodes>``개를 팩마다 고르게
  나눈다. 대조군으로 사용자 bob이 같은 접두의 비공개 팩 ``fam-ctrl``을 갖는다. 임베딩은 문장에서
  정해지는 의사 난수 벡터다. 같은 인자는 같은 DB를 만든다.
- ``measure <dir> <out.json> [--runs N] [--warmup N]``: alice로 아래 세 형태를 질문마다 재고
  중앙값과 최댓값을 낸다. 계열 질의와 ``pack_ids`` 질의는 번갈아 부른다.
  - ``family``: ``ontology_query(pack_family="fam")``
  - ``pack_ids``: ``ontology_query(pack_ids=<alice의 계열 팩 전부>)``
  - ``list_nodes``: ``ontology_list_nodes()``(읽기 범위 전체)
  질문마다 모든 반복에서 두 질의가 오류 없이 같은 ``results``를 냈는지, 결과가 비지 않았는지,
  대조군 팩이 결과와 유효 팩 목록에 없었는지, 유효 팩 수가 몇이었는지도 낸다.

실행 예:
    python scripts/qa/bench_pack_family.py build /tmp/pf-10 10 6000
    python scripts/qa/bench_pack_family.py measure /tmp/pf-10 /tmp/pf-10.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np

DIM = 1024
FAMILY = "fam"
CONTROL_PACK = "fam-ctrl"
CONTROL_NODES = 30
VOCAB = [f"w{i:03d}" for i in range(400)]
QUESTIONS = ["w007 w123", "w042", "w250 w251 w252", "w399 w001", "w100 w300"]
SPACE = "resource"


class HashEmbedding:
    """문장에서 정해지는 단위 벡터. 같은 문장은 같은 벡터다."""

    def __call__(self, input: list[str]) -> list[list[float]]:  # noqa: A002 -- EF 규약의 인자 이름
        out = []
        for text in input:
            seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
            vec = np.random.default_rng(seed).standard_normal(DIM).astype(np.float32)
            out.append((vec / np.linalg.norm(vec)).tolist())
        return out

    def embed_query(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        return self(input)

    def name(self) -> str:
        return "bench_hash"


def _stores(root: Path):
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    return (
        SQLStore(f"sqlite:///{root / 'registry.db'}"),
        LocalGraphStore(str(root / "graph.db")),
        LocalSQLDocStore(str(root / "doc.db")),
        SqliteVecStore(
            db_path=str(root / "vectors.db"),
            embedding_function=HashEmbedding(),
            dim=DIM,
            collection_name="bench",
        ),
    )


def _pack_ids(packs: int) -> list[str]:
    return [f"{FAMILY}-{i:04d}" for i in range(packs)]


def _text(index: int) -> str:
    rng = np.random.default_rng(index)
    words = rng.choice(VOCAB, size=12, replace=True)
    return "body " + " ".join(words)


def _write_nodes(graph, docs, vec, pack_id: str, node_ids: list[str], first: int) -> None:
    texts = []
    metas = []
    for offset, node_id in enumerate(node_ids):
        text = _text(first + offset)
        props = {"pack_id": pack_id, "node_id": node_id, "title": f"title {node_id}", "text": text}
        graph.upsert_node("Document", node_id, dict(props), space_id=SPACE)
        docs.upsert_node_doc(SPACE, "Document", node_id, dict(props))
        texts.append(text)
        metas.append({"pack_id": pack_id, "node_id": node_id, "space": SPACE})
    vec.upsert_texts(texts, metas, [f"v-{node_id}" for node_id in node_ids])


def cmd_build(args) -> None:
    from opencrab.auth import create_user
    from opencrab.pack.ownership import create_pack

    root = Path(args.dir)
    root.mkdir(parents=True, exist_ok=False)
    sql, graph, docs, vec = _stores(root)
    alice = create_user(sql, "Alice")
    bob = create_user(sql, "Bob")
    packs = _pack_ids(args.packs)
    per_pack = args.nodes // args.packs
    t0 = time.perf_counter()
    index = 0
    for pack_id in packs:
        create_pack(sql, alice, pack_id, title=f"pack {pack_id}")
        node_ids = [f"n-{index + j:07d}" for j in range(per_pack)]
        _write_nodes(graph, docs, vec, pack_id, node_ids, index)
        index += per_pack
    create_pack(sql, bob, CONTROL_PACK, title="control")
    control_ids = [f"ctrl-{j:04d}" for j in range(CONTROL_NODES)]
    _write_nodes(graph, docs, vec, CONTROL_PACK, control_ids, 10_000_000)
    (root / "meta.json").write_text(json.dumps({
        "alice": alice, "bob": bob, "packs": args.packs, "nodes": per_pack * args.packs,
        "per_pack": per_pack, "control_nodes": CONTROL_NODES, "dim": DIM,
    }))
    for store in (graph, docs, vec):
        store.close()
    sql._engine.dispose()
    print(json.dumps({"packs": args.packs, "nodes": per_pack * args.packs,
                      "seconds": round(time.perf_counter() - t0, 1)}))


def _timed(fn):
    start = time.perf_counter()
    value = fn()
    return (time.perf_counter() - start) * 1000.0, value


def _summary(samples: list[float]) -> dict[str, float]:
    return {"median_ms": round(statistics.median(samples), 1), "max_ms": round(max(samples), 1)}


def cmd_measure(args) -> None:
    import opencrab
    from opencrab.auth import Principal, principal_scope
    from opencrab.mcp import tools

    root = Path(args.dir)
    meta = json.loads((root / "meta.json").read_text())
    sql, graph, docs, vec = _stores(root)
    tools._context = {}
    ctx = tools._assemble_context(graph, vec, docs, sql, sql)
    alice = Principal(user_id=meta["alice"], is_local=False, disabled=False)
    members = _pack_ids(meta["packs"])

    def family(question):
        return tools.ontology_query(question=question, pack_family=FAMILY)

    def listed(question):
        return tools.ontology_query(question=question, pack_ids=members)

    report = {
        "opencrab": os.path.realpath(opencrab.__file__),
        "packs": meta["packs"], "nodes": meta["nodes"], "per_pack": meta["per_pack"],
        "dim": meta["dim"], "runs": args.runs, "warmup": args.warmup, "questions": [],
    }
    with principal_scope(alice), patch.object(tools, "_get_context", return_value=ctx):
        for question in QUESTIONS:
            for _ in range(args.warmup):
                family(question)
                listed(question)
            fam_ms, ids_ms = [], []
            # Every flag below holds for every measured run, not for one of them.
            equal = True
            nonempty = True
            control_leak = False
            control_in_effective = False
            effective_counts: set[int] = set()
            for _ in range(args.runs):
                ms, fam_resp = _timed(lambda: family(question))
                fam_ms.append(ms)
                ms, ids_resp = _timed(lambda: listed(question))
                ids_ms.append(ms)
                answered = all(
                    "error" not in r and isinstance(r.get("results"), list)
                    for r in (fam_resp, ids_resp)
                )
                equal = equal and answered and fam_resp["results"] == ids_resp["results"]
                nonempty = nonempty and answered and bool(fam_resp["results"])
                ids = [r["node_id"] for resp in (fam_resp, ids_resp)
                       for r in resp.get("results", [])]
                control_leak = control_leak or any(i.startswith("ctrl-") for i in ids)
                effective = fam_resp.get("pack_filter", {}).get("pack_ids", [])
                control_in_effective = control_in_effective or CONTROL_PACK in effective
                effective_counts.add(len(effective))
            report["questions"].append({
                "question": question,
                "family": _summary(fam_ms),
                "pack_ids": _summary(ids_ms),
                "results_equal": equal,
                "results_nonempty": nonempty,
                "control_in_results": control_leak,
                "control_in_effective_pack_ids": control_in_effective,
                "effective_pack_counts": sorted(effective_counts),
            })
        list_ms = []
        totals: set[int] = set()
        control_visible = False
        for _ in range(args.warmup):
            tools.ontology_list_nodes()
        for _ in range(args.runs):
            ms, listing = _timed(lambda: tools.ontology_list_nodes())
            list_ms.append(ms)
            totals.add(listing["total"])
            control_visible = control_visible or any(
                n["node_id"].startswith("ctrl-") for n in listing["nodes"]
            )
        # The default page holds only the first rows, so also ask for the control
        # pack by id: alice must see none of it, whatever the page order.
        direct = tools.ontology_list_nodes(pack_id=CONTROL_PACK)
        control_visible = control_visible or bool(direct.get("nodes")) or bool(direct.get("total"))
        report["list_nodes"] = _summary(list_ms)
        report["list_nodes_totals"] = sorted(totals)
        report["list_nodes_total_is_own_nodes"] = totals == {meta["nodes"]}
        report["list_nodes_control_visible"] = control_visible
    # 양성 대조: 대조군 팩은 소유자 bob의 같은 계열 질의에는 들어간다. 그래야 위의
    # "대조군이 결과에 없다"가 빈 대조군 때문이 아니라는 것이 보인다.
    bob = Principal(user_id=meta["bob"], is_local=False, disabled=False)
    with principal_scope(bob), patch.object(tools, "_get_context", return_value=ctx):
        owner_view = tools.ontology_query(question=QUESTIONS[0], pack_family=FAMILY)
        owner_list = tools.ontology_list_nodes(pack_id=CONTROL_PACK)
    report["control_pack_in_owner_family"] = CONTROL_PACK in owner_view["pack_filter"]["pack_ids"]
    # Positive control for the direct list check above: the owner sees the rows.
    report["control_pack_listed_for_owner"] = owner_list.get("total") == CONTROL_NODES
    for store in (graph, docs, vec):
        store.close()
    sql._engine.dispose()
    Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps(report, ensure_ascii=False))


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    build = sub.add_parser("build")
    build.add_argument("dir")
    build.add_argument("packs", type=int)
    build.add_argument("nodes", type=int)
    build.set_defaults(fn=cmd_build)
    measure = sub.add_parser("measure")
    measure.add_argument("dir")
    measure.add_argument("out")
    measure.add_argument("--runs", type=int, default=7)
    measure.add_argument("--warmup", type=int, default=2)
    measure.set_defaults(fn=cmd_measure)
    args = parser.parse_args(argv)
    os.environ.setdefault("OPENCRAB_BM25_DEBOUNCE", "0")
    args.fn(args)


if __name__ == "__main__":
    main(sys.argv[1:])
