"""CrabHarness execution tool: apply a PromotionPackage to the ontology stores.

See graph.py's module docstring for why ``_get_context`` is imported at
function scope rather than at module level.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from opencrab.pack.request_items import (
    NothingToStoreError,
    admit_package,
    item_problems,
    package_problem,
)

from ._registry import AccessTier, client_error_text, safe_tool_error, tool

logger = logging.getLogger(__name__)

# #613: some of the package is not stored. The server marks a result that has a
# top-level "error" as a tool failure (isError, #694).
_APPLY_INCOMPLETE_ERROR = (
    "one or more nodes or edges of this promotion package are not confirmed as stored; see errors for each "
    "item and its reason. Correct the failed items and apply a package that contains only them"
)


def _refusal_text(exc: Exception) -> str:
    """The reason the builder refused an item, without a property value (#613).

    A property schema message quotes the value, so build the text from the safe
    summary that the validator keeps. It names the first refused property. The
    other refusals name only identifiers and the rule."""
    from opencrab.grammar.validator import GrammarValidationError, property_refusal

    if isinstance(exc, GrammarValidationError) and exc.reason[0] == "property":
        return property_refusal(exc.reason)
    return client_error_text("harness_promotion_apply", exc)


def _plan_promotion(
    get_context: Callable[[], dict[str, Any]],
    package: dict[str, Any],
    dry_run: bool = False,
    pack_id: str | None = None,
) -> Any:
    if dry_run or package_problem(package):
        return None
    from crabharness.models import PromotionPackage

    from opencrab.auth import current_principal
    from opencrab.pack.prepared_write import plan_nodes

    promo = PromotionPackage.model_validate(package)
    refused = item_problems("node", package.get("nodes", []))
    ctx = get_context()
    return plan_nodes(
        graph=ctx["graph"], docs=ctx["docs"], vector=ctx["vector"], sql=ctx["sql"], principal=current_principal(),
        pack_id=pack_id,
        nodes=[
            {"space": n.space, "node_type": n.node_type, "node_id": n.node_id, "properties": n.properties or {}}
            for index, n in enumerate(promo.nodes) if index not in refused
        ],
    )


@tool(
    "harness_promotion_apply",
    {
        "description": (
            "Write the nodes and edges of a CrabHarness PromotionPackage to the ontology stores. "
            "dry_run=true only validates it. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "package": {
                    "type": "object",
                    "description": "Serialised PromotionPackage (from crabharness promotion-stub or run output).",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Validate without writing to stores.",
                    "default": False,
                },
                "pack_id": {
                    "type": "string",
                    "description": "Optional destination pack_id. Defaults to the caller's default pack. Ignored when dry_run=true.",
                },
            },
            "required": ["package"],
        },
    },
    details=(
        "Apply a CrabHarness PromotionPackage to the OpenCrab ontology stores. "
        "Writes each node and edge, returning receipt_id + receipt_ts per operation. "
        "If a node or edge is not stored, the result is a tool failure: errors names each "
        "such item with its reason, and summary counts only the items that the graph confirmed. "
        "Use dry_run=true to validate grammar and schema without writing."
    ),
    order=15,
    # #150: ADMIN (confirmed design decision, not derived from the handler
    # body alone) -- unlike pack_create/pack_ingest, this writes an arbitrary
    # space/node_type/node_id with no owning-pack scope at all, i.e. no
    # per-pack boundary a remote principal's ownership could be checked
    # against. Grouped with schema_pack_install/uninstall as the ADMIN tier
    # (see opencrab.mcp.tools._registry.allowed_access_tiers): withheld from
    # remote (non-local) principals.
    access=AccessTier.ADMIN,
    writes=True,
    plan=_plan_promotion,
)
def harness_promotion_apply(
    package: dict[str, Any],
    dry_run: bool = False,
    pack_id: str | None = None,
) -> dict[str, Any]:
    """
    Apply a CrabHarness PromotionPackage directly to the OpenCrab ontology stores.

    Accepts the promotion package as a JSON object (not a file path) so it can
    be called inline from Claude or any MCP client without file I/O.

    Each node and edge write returns a receipt_id + receipt_ts for provenance.
    A receipt records the builder call, not a stored item (#613): a write that
    the graph did not confirm keeps its receipt, is not counted in ``summary``,
    and has an entry in ``errors``. ``index`` in that entry is the position in
    ``package.nodes`` or ``package.edges``: one id can occur more than once.
    Any entry in ``errors`` of a live apply adds a top-level ``error``.

    Parameters
    ----------
    package:
        A serialised PromotionPackage object (from CrabHarness promotion-stub output).
    dry_run:
        If True, validate grammar + schema without writing to any store.
    pack_id:
        Optional destination pack_id. Defaults to the caller's default pack
        (``resolve_write_pack``). Not read at all when dry_run=True.

    The apply's subject is the caller's server-derived ``current_principal()``
    (#145) -- never a client argument; tenant_id stays fixed at 'default'.
    Not read at all when dry_run=True — nothing is written, so nothing is
    billed.
    """
    try:
        from crabharness.models import PromotionPackage
    except ImportError:
        return {"error": "crabharness package not installed. Run: pip install -e crabharness/"}

    from opencrab.grammar.validator import validate_edge, validate_node

    try:
        promo = PromotionPackage.model_validate(package)
    except Exception as exc:
        return {"error": safe_tool_error("harness_promotion_apply", exc)}
    # #1166: the model accepts a name that it does not know and drops what is under it.
    if problem := package_problem(package):
        return {"error": problem}
    refused_nodes = item_problems("node", package.get("nodes", []))
    refused_edges = item_problems("edge", package.get("edges", []))

    node_receipts: list[dict[str, Any]] = []
    edge_receipts: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if dry_run:
        for index, node in enumerate(promo.nodes):
            if index in refused_nodes:
                errors.append({"index": index, "error": refused_nodes[index]})
                continue
            r = validate_node(node.space, node.node_type, node.properties or {})
            if not r.valid:
                errors.append({"node_id": node.node_id, "error": r.error})
            else:
                node_receipts.append({
                    "node_id": node.node_id,
                    "space": node.space,
                    "node_type": node.node_type,
                    "status": "dry_run_valid",
                })
        # #40: grammar only. Like the node loop above, this reads no store.
        # The live write checks endpoint existence, property rules and pack
        # permission; this branch does not.
        for index, edge in enumerate(promo.edges):
            if index in refused_edges:
                errors.append({"index": index, "error": refused_edges[index]})
                continue
            er = validate_edge(edge.from_space, edge.to_space, edge.relation)
            if not er.valid:
                errors.append({
                    "edge": f"{edge.from_id}-[{edge.relation}]->{edge.to_id}",
                    "error": er.error,
                })
            else:
                edge_receipts.append({
                    "from_id": edge.from_id,
                    "relation": edge.relation,
                    "to_id": edge.to_id,
                    "status": "dry_run_valid",
                })
        return {
            "package_id": promo.package_id,
            "dry_run": True,
            "node_receipts": node_receipts,
            "edge_receipts": edge_receipts,
            "errors": errors,
        }

    from opencrab.auth import current_principal
    from opencrab.common.graph_identity import EdgeIdentityConflict, NodeIdentityConflict
    from opencrab.mcp.tools import _get_context
    from opencrab.ontology.builder import GRAPH_WRITE_NOT_CONFIRMED, graph_write_failed
    from opencrab.pack.ownership import (
        PackForbiddenError,
        PackNotFoundError,
        assert_writable,
        resolve_write_pack,
    )

    ctx = _get_context()
    builder = ctx["builder"]
    principal = current_principal()
    tenant_id = "default"
    subject_id = principal.user_id
    # #1169: a package whose items are all refused writes nothing. It needs no pack, so it does not create the
    # default pack, and the loops below only tell the reasons.
    target_pack_id = pack_id
    bad_nodes: dict[int, str] = {}
    bad_edges: dict[int, str] = {}
    if not 0 < len(promo.nodes) + len(promo.edges) == len(refused_nodes) + len(refused_edges):
        try:
            target_pack_id = resolve_write_pack(ctx["sql"], principal, pack_id, admit=admit_package(
                promo, refused_nodes, refused_edges, principal=principal, reason=_refusal_text,
                graph=ctx.get("graph"), docs=ctx.get("docs"), vector=ctx.get("vector")))
        except NothingToStoreError as exc:
            bad_nodes, bad_edges = exc.nodes, exc.edges

    # Fail the whole apply up front rather than once per node/edge below --
    # every item targets the same pack_id, so a bad pack_id fails identically
    # for all of them. Same wording as pack_ingest (opencrab/mcp/tools/pack.py)
    # -- #143 invariant 7 folds "doesn't exist" and "someone else's private
    # pack" into one indistinguishable response.
    try:
        if target_pack_id:
            assert_writable(ctx["sql"], principal, target_pack_id)
    except PackNotFoundError:
        return {"error": "pack not found; use pack_create first", "pack_id": target_pack_id}
    except PackForbiddenError:
        # This hint matches pack_ingest's hint (see its comment in pack.py).
        # pack_fork (#201) writes only into a new pack that the caller owns.
        # It cannot make this pack writable, so the hint does not name it.
        return {
            "error": "PACK_NOT_WRITABLE: not the pack owner",
            "pack_id": target_pack_id,
            "hint": (
                "this pack is readable but not writable by you; "
                "create your own with pack_create and ingest into that"
            ),
        }

    # #613: the builder reports a failed store in the receipt and does not raise.
    # Count and bill only what the graph confirmed (#66), and report the rest.
    nodes_written = 0
    edges_written = 0

    for index, node in enumerate(promo.nodes):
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
                "receipt_id": result.get("receipt_id"),
                "receipt_ts": result.get("receipt_ts"),
                "stores": stores,
            })
            if graph_write_failed(stores or {}):
                errors.append({**item, "error": GRAPH_WRITE_NOT_CONFIRMED, "stores": stores})
            else:
                nodes_written += 1
        except (ValueError, NodeIdentityConflict) as exc:
            errors.append({**item, "error": _refusal_text(exc)})
        except Exception as exc:
            errors.append({**item, "error": safe_tool_error("harness_promotion_apply", exc)})

    for index, edge in enumerate(promo.edges):
        item = {"edge": f"{edge.from_id}-[{edge.relation}]->{edge.to_id}", "index": index}
        if index in refused_edges:
            errors.append({"index": index, "error": refused_edges[index]})
            continue
        if index in bad_edges:
            errors.append({**item, "error": bad_edges[index]})
            continue
        try:
            result = builder.add_edge(
                from_space=edge.from_space,
                from_id=edge.from_id,
                relation=edge.relation,
                to_space=edge.to_space,
                to_id=edge.to_id,
                # #39: same properties handling as ontology_add_edge; the
                # builder and graph store apply the shared validation.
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
        except (ValueError, NodeIdentityConflict, EdgeIdentityConflict) as exc:
            errors.append({**item, "error": _refusal_text(exc)})
        except Exception as exc:
            errors.append({**item, "error": safe_tool_error("harness_promotion_apply", exc)})

    # #44: mark the BM25 index stale after a write, as the other write tools
    # do. Skipped when no builder call returned a receipt: an empty or fully
    # rejected package changes nothing, and each invalidation makes the
    # background rebuild discard its candidate. A failure here must not hide
    # the receipts of an applied package.
    if node_receipts or edge_receipts:
        try:
            ctx["hybrid"].invalidate_bm25_cache()
        except Exception as exc:
            logger.warning(
                "invalidate_bm25_cache failed after promotion: %s", type(exc).__name__
            )

    # #66, #115: record only what landed in the graph, the system of record.
    if nodes_written or edges_written:
        billing_result = ctx["billing"].on_harness_apply(
            tenant_id, subject_id, promo.package_id, nodes_written, edges_written
        )
        if not billing_result.get("ok"):
            # #105: don't discard emit()'s result — surface a failed persist
            # here too, without failing the (already-applied) promotion
            # package.
            logger.warning(
                "on_harness_apply billing event failed to persist (package_id=%s): %s",
                promo.package_id, billing_result.get("error_summary", "billing_write_failed"),
            )

    response = {
        "package_id": promo.package_id,
        "mission_id": promo.mission_id,
        "run_id": promo.run_id,
        "dry_run": False,
        "node_receipts": node_receipts,
        "edge_receipts": edge_receipts,
        "errors": errors,
        "summary": {
            "nodes_written": nodes_written,
            "edges_written": edges_written,
            "errors": len(errors),
        },
    }
    return {"error": _APPLY_INCOMPLETE_ERROR, **response} if errors else response
