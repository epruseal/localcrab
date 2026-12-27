"""
CrabHarness → OpenCrab promotion apply.

Reads a PromotionPackage JSON file and writes each node and edge into
the OpenCrab ontology stores via OntologyBuilder.

Each operation returns a receipt_id + receipt_ts (Phase 1 feature).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .models import PromotionEdge, PromotionPackage

logger = logging.getLogger(__name__)


def _edge_label(edge: PromotionEdge) -> str:
    return f"{edge.from_id} -[{edge.relation}]-> {edge.to_id}"


def apply_promotion_package(
    package_path: str | Path,
    dry_run: bool = False,
    tenant_id: str = "default",
    subject_id: str | None = None,
    pack_id: str | None = None,
) -> dict[str, Any]:
    """
    Apply a PromotionPackage to OpenCrab.

    Parameters
    ----------
    package_path:
        Path to a JSON file containing a serialised PromotionPackage.
    dry_run:
        If True, validate without writing to any store.
    tenant_id:
        Tenant identifier for the ``harness_apply`` billing event fired on a
        live (non-dry-run) apply. No CLI flag exposes this yet — the
        crabharness CLI always applies as the default tenant; multi-tenant
        CLI usage is left for a follow-up (see opencrab issue #66's PR).
    subject_id:
        Optional actor for the same billing event.
    pack_id:
        Optional destination pack_id for the writes below. Defaults to the
        local principal's default pack (``resolve_write_pack``).

    Returns
    -------
    dict with keys:
        package_id, node_receipts, edge_receipts, errors, dry_run

        A live apply adds ``summary`` and ``billing``. A receipt records the
        builder call, not a stored item (#613): a write that the graph did not
        confirm keeps its receipt, is not counted in ``summary``, and has an
        entry in ``errors``. ``index`` in that entry is the position in the
        ``nodes`` or ``edges`` list: one id can occur more than once. Treat a
        non-empty ``errors`` as a failed apply.

    Notes
    -----
    Issue #66: this CLI/library path applies a whole PromotionPackage (many
    nodes/edges via OntologyBuilder) exactly like the MCP tool
    ``harness_promotion_apply`` — it is billed the same way, as a single
    ``harness_apply`` event whose count is the number of nodes that actually
    landed in the graph store (see ``graph_write_failed`` below: OntologyBuilder
    doesn't raise for a per-store failure, so "no exception" alone doesn't
    mean "written").
    """
    path = Path(package_path)
    if not path.exists():
        raise FileNotFoundError(f"Promotion package not found: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    package = PromotionPackage.model_validate(raw)

    # Import OpenCrab components — optional dependency
    try:
        from opencrab.auth import current_principal
        from opencrab.config import Settings
        from opencrab.locking import write_lock
        from opencrab.ontology.builder import (
            GRAPH_WRITE_NOT_CONFIRMED,
            OntologyBuilder,
            graph_write_failed,
        )
        from opencrab.pack.ownership import resolve_write_pack
        from opencrab.pack.request_items import (
            NothingToStoreError,
            admit_package,
            item_problems,
            package_problem,
        )
        from opencrab.pack.write_gate import reject_boundary_identity
        from opencrab.stores._single_file import reject_single_root
        from opencrab.stores.factory import (
            hold_single_file,
            make_billing_sql_store,
            make_doc_store,
            make_graph_store,
            make_sql_store,
            refuse_unready_folder,
        )
    except ImportError as exc:
        raise ImportError(
            "opencrab package is required for promotion apply. "
            "Install it with: pip install -e ../  (from the crabharness directory)"
        ) from exc

    settings = Settings()

    node_receipts: list[dict[str, Any]] = []
    edge_receipts: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    # #1166: the same checks as harness_promotion_apply. The model accepts a name that it
    # does not know and drops what is under it.
    if problem := package_problem(raw):
        return {
            "package_id": package.package_id, "node_receipts": [], "edge_receipts": [],
            "errors": [{"error": problem}], "dry_run": dry_run,
            "summary": {"nodes_written": 0, "edges_written": 0, "errors": 1},
        }
    refused_nodes = item_problems("node", raw.get("nodes", []))
    refused_edges = item_problems("edge", raw.get("edges", []))

    if dry_run:
        # Validate grammar + schema without writing
        from opencrab.grammar.validator import (
            validate_edge,
            validate_node,
            validate_node_properties,
        )
        for index, node in enumerate(package.nodes):
            if index in refused_nodes:
                errors.append({"index": index, "error": refused_nodes[index]})
                continue
            r = validate_node(node.space, node.node_type)
            if not r.valid:
                errors.append({"node_id": node.node_id, "error": r.error})
            else:
                pr = validate_node_properties(node.node_type, node.properties or {})
                if not pr.valid:
                    errors.append({"node_id": node.node_id, "error": pr.error})
                else:
                    node_receipts.append({
                        "node_id": node.node_id,
                        "space": node.space,
                        "node_type": node.node_type,
                        "status": "dry_run_valid",
                    })
        # #612: grammar only, as in the MCP twin (#40). This reads no store, so it
        # does not check endpoint existence, property rules or pack permission.
        for index, edge in enumerate(package.edges):
            if index in refused_edges:
                errors.append({"index": index, "error": refused_edges[index]})
                continue
            er = validate_edge(edge.from_space, edge.to_space, edge.relation)
            if not er.valid:
                errors.append({"edge": _edge_label(edge), "error": er.error})
            else:
                edge_receipts.append({
                    "from_id": edge.from_id,
                    "relation": edge.relation,
                    "to_id": edge.to_id,
                    "status": "dry_run_valid",
                })
        return {
            "package_id": package.package_id,
            "node_receipts": node_receipts,
            "edge_receipts": edge_receipts,
            "errors": errors,
            "dry_run": True,
        }

    # Live write. issue #141 항목 1: 스토어 생성부터 노드/엣지 쓰기까지
    # write.lock 으로 감싼다 — 이전에는 이 함수가 write.lock 을 전혀 잡지
    # 않아 harness_promotion_apply(MCP 트윈, 같은 잠금을 쥔다)와 동시에
    # 돌면 그래프/문서/SQL 스토어에 레이스가 났다. billing 이벤트 기록(#718)은
    # 데이터 쓰기와 같은 write.lock 구간 안에서 한다.
    #
    # B11: SINGLE_SQLITE_FILE 없이 단일 root를 받으면 잠금 파일이 생기기 전에 거부한다.
    # 단일 모드에서는 root의 write.lock이 정상 구성원이므로 건너뛴다. 대신 hold_single_file이
    # write.lock 앞에서 결속을 판정하고, 첫 factory 호출이 열린 공유 객체를 재사용하게 한다(#671).
    if not settings.single_sqlite_file:
        reject_single_root(settings.local_data_dir)
    if settings.is_local:
        # 저장소를 여는 것만으로 없어진 파일 자리에 빈 파일이 생긴다(#973).
        refuse_unready_folder(settings, need_user=False)
    with hold_single_file(settings), write_lock(settings.local_data_dir):
        graph = make_graph_store(settings)
        docs = make_doc_store(settings)
        sql = make_sql_store(settings)
        builder = OntologyBuilder(graph=graph, docs=docs, sql=sql)

        # #148: builder.add_node/add_edge require a bound principal (they call
        # current_principal() internally) and a pack_id.
        #
        # This function does NOT bind one itself. Picking require_local_principal()
        # here would be fail-open on identity: any caller that forgets to bind --
        # a server surface where the principal differs per request, say -- would
        # not fail, it would silently attribute the writes to the LOCAL user
        # instead of the requester. Binding is the entry point's job (the
        # crabharness CLI does it); a library call refuses instead.
        principal = current_principal()
        # #1169: a package whose items are all refused writes nothing. It needs no pack, so it does not create the
        # default pack, and the loops below only tell the reasons.
        target_pack_id = pack_id
        bad_nodes: dict[int, str] = {}
        bad_edges: dict[int, str] = {}
        if not 0 < len(package.nodes) + len(package.edges) == len(refused_nodes) + len(refused_edges):
            try:
                target_pack_id = resolve_write_pack(sql, principal, pack_id, admit=admit_package(
                    package, refused_nodes, refused_edges, principal=principal, reason=str,
                    graph=graph, docs=docs, vector=None))
            except NothingToStoreError as exc:
                bad_nodes, bad_edges = exc.nodes, exc.edges

        # #613: the builder reports a failed store in the receipt and does not raise.
        # Count and bill only what the graph confirmed (#66), and report the rest.
        nodes_written = 0
        edges_written = 0

        for index, node in enumerate(package.nodes):
            item = {"node_id": node.node_id, "index": index}
            if index in refused_nodes:
                errors.append({"index": index, "error": refused_nodes[index]})
                continue
            if index in bad_nodes:
                errors.append({**item, "error": bad_nodes[index]})
                continue
            try:
                result = builder.add_node(
                    space=node.space,
                    node_type=node.node_type,
                    node_id=node.node_id,
                    properties=node.properties or {},
                    pack_id=target_pack_id,
                )
                stores = result.get("stores")
                node_receipts.append({
                    "node_id": node.node_id,
                    "space": node.space,
                    "node_type": node.node_type,
                    "receipt_id": result.get("receipt_id"),
                    "receipt_ts": result.get("receipt_ts"),
                    "stores": stores,
                })
                if graph_write_failed(stores or {}):
                    errors.append({**item, "error": GRAPH_WRITE_NOT_CONFIRMED, "stores": stores})
                else:
                    nodes_written += 1
            except Exception as exc:
                errors.append({**item, "error": str(exc)})

        for index, edge in enumerate(package.edges):
            item = {"edge": _edge_label(edge), "index": index}
            if index in refused_edges:
                errors.append({"index": index, "error": refused_edges[index]})
                continue
            if index in bad_edges:
                errors.append({**item, "error": bad_edges[index]})
                continue
            try:
                # #39: edge properties are stored now, so apply the same
                # reserved identity key check the MCP dispatch applies to
                # package.edges[*].properties.
                reject_boundary_identity({"properties": edge.properties})
                result = builder.add_edge(
                    from_space=edge.from_space,
                    from_id=edge.from_id,
                    relation=edge.relation,
                    to_space=edge.to_space,
                    to_id=edge.to_id,
                    properties=edge.properties or {},
                    pack_id=target_pack_id,
                )
                stores = result.get("stores")
                edge_receipts.append({
                    "from_id": edge.from_id,
                    "relation": edge.relation,
                    "to_id": edge.to_id,
                    "receipt_id": result.get("receipt_id"),
                    "receipt_ts": result.get("receipt_ts"),
                    "stores": stores,
                    **({"warnings": result["warnings"]} if result.get("warnings") else {}),
                })
                if graph_write_failed(stores or {}):
                    errors.append({**item, "error": GRAPH_WRITE_NOT_CONFIRMED, "stores": stores})
                else:
                    edges_written += 1
            except Exception as exc:
                errors.append({**item, "error": str(exc)})

        # #718: the event write stays inside the write.lock hold of the data writes. A backup that
        # takes write.lock then cannot capture a state between the data and its event.
        # #66: this path had zero billing callers (see opencrab/billing/hooks.py's
        # module docstring) — bill it the same way harness_promotion_apply (the
        # MCP twin of this function) does, counting only nodes that actually
        # landed in the graph (nodes_written above).
        #
        # #66 codex re-review, finding [4]: on_harness_apply() itself never
        # raises (emit() is fire-and-forget by contract — see hooks.py), it
        # returns {"ok": False, "error": ...} on a failed persist instead. The
        # outer try/except below only catches actual exceptions (e.g. a broken
        # BillingHooks import/construction), so a soft ok=False was previously
        # discarded with zero visibility — not even a log line, since nothing
        # inspected the return value. `billing` in the returned dict (which
        # crabharness/cli.py's `_write()` prints as part of the command's own
        # JSON output, not just a log line #105 already flagged as insufficient
        # for this exact class of failure) makes both cases visible: how many
        # nodes were actually billed, and whether the persist itself failed.
        billing_status: dict[str, Any] = {"billed_node_count": 0, "ok": True}
        try:
            from opencrab.billing.hooks import BillingHooks

            billing_status["billed_node_count"] = nodes_written
            if nodes_written or edges_written:  # #115: the event keeps the edge count too
                # issue #105: billing gets its own SQLite file in sqlite mode
                # (no-op passthrough to `sql` in pg) -- see
                # make_billing_sql_store's docstring.
                billing_result = BillingHooks(make_billing_sql_store(settings, sql)).on_harness_apply(
                    tenant_id, subject_id, package.package_id, nodes_written, edges_written
                )
                if not billing_result.get("ok"):
                    billing_status["ok"] = False
                    billing_status["error"] = billing_result.get("error")
                    logger.warning(
                        "harness_apply billing event failed to persist (package_id=%s): %s",
                        package.package_id, billing_result.get("error_summary", "billing_write_failed"),
                    )
        except Exception as exc:  # noqa: BLE001 — billing is fire-and-forget, never blocks apply
            billing_status["ok"] = False
            billing_status["error"] = str(exc)
            logger.warning("harness_apply billing failed: %s", exc)

    return {
        "package_id": package.package_id,
        "mission_id": package.mission_id,
        "run_id": package.run_id,
        "node_receipts": node_receipts,
        "edge_receipts": edge_receipts,
        "errors": errors,
        "dry_run": False,
        "summary": {
            "nodes_written": nodes_written,
            "edges_written": edges_written,
            "errors": len(errors),
        },
        "billing": billing_status,
    }
