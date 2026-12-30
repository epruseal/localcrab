"""Graph tools: manifest, node/edge writes, and node/edge reads.

Handlers here call ``_get_context``/``_clean_str`` via a
function-scope ``from opencrab.mcp.tools import ...`` inside each handler
body (not a module-level import). That is required for
``patch("opencrab.mcp.tools._get_context")`` (and friends) to keep working:
the patch replaces the attribute on the ``opencrab.mcp.tools`` package
object, and only a *late* import — resolved at call time — observes that
patched value. A module-level import here would bind a stale, unpatchable
reference to this module's own globals instead. See the package
``__init__.py`` docstring for the fuller mock.patch namespace-binding
rationale.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from opencrab.common.graph_identity import EdgeIdentityConflict, NodeIdentityConflict
from opencrab.grammar import causal
from opencrab.grammar.manifest import SPACES, node_space
from opencrab.ontology import property_patch
from opencrab.ontology.claim_status import CLAIM, NEXT, STALE
from opencrab.ontology.impact import node_name
from opencrab.pack.request_items import item_problem
from opencrab.pack.write_gate import public_properties
from opencrab.services import node_listing, result_caps
from opencrab.stores._source_integrity import validate_source_row_payload

from ._registry import AccessTier, client_error_text, safe_tool_error, tool

logger = logging.getLogger(__name__)

_DECODE_ERROR_NOTE = (
    "The tool withholds every row the store marked property_decode_error "
    "(for an edge: either endpoint or the edge itself). It never returns such "
    "a row as an empty entry. When the tool withheld any row, the response "
    "carries property_decode_error_count. The key is absent otherwise. (#428)"
)


def _drop_decode_errors(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The single rule for marker-bearing store rows in MCP list responses
    (#428): rows the store marked ``property_decode_error`` are removed, and
    the caller gets the number removed. A corrupt node row has no readable
    node_id (the id lives in its properties), so surfacing it would still
    hand back an unidentifiable entry.
    """
    clean = [row for row in rows if not row.get("property_decode_error")]
    return clean, len(rows) - len(clean)


@tool(
    "ontology_manifest",
    {
        "description": (
            "Return the MetaOntology OS grammar: spaces, node types, and the relations each "
            "space pair accepts. Pass space, relation, or both to get what they mean instead, "
            "with the direction of each relation. Use it before you choose between similar relations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "space": {
                    "type": ["string", "null"],
                    "description": "Space whose node types and relations to explain.",
                },
                "relation": {
                    "type": ["string", "null"],
                    "description": "Relation to explain in every space pair that accepts it.",
                },
            },
            "required": [],
        },
    },
    order=0,
    access=AccessTier.READ,
)
def ontology_manifest(space: str | None = None, relation: str | None = None) -> dict[str, Any]:
    """Return the full grammar, or the meanings for ``space`` and ``relation``."""
    from opencrab.grammar.meanings import GrammarNameError
    from opencrab.grammar.validator import describe_grammar

    try:
        return describe_grammar(space, relation)
    except GrammarNameError as exc:
        return exc.payload()


def _plan_add_node(
    get_context: Callable[[], dict[str, Any]],
    space: str,
    node_type: str,
    node_id: str,
    properties: dict[str, Any] | None = None,
    pack_id: str | None = None,
) -> Any:
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.prepared_write import plan_nodes

    node = {"space": space, "node_type": node_type, "node_id": node_id, "properties": properties or {}}
    if item_problem("node", node):
        return None
    ctx = get_context()
    return plan_nodes(
        graph=ctx["graph"], docs=ctx["docs"], vector=ctx["vector"], sql=ctx["sql"], principal=current_principal(),
        pack_id=_clean_str(pack_id) if pack_id else None, nodes=[node],
    )


@tool(
    "ontology_add_node",
    {
        "description": (
            "Add a node to the MetaOntology graph. The same content again is a success. A stored node with "
            "other content is refused and does not change. A new Claim cannot have the status promoted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "space": {
                    "type": "string",
                    "description": "MetaOntology space (e.g. subject, resource, concept).",
                },
                "node_type": {
                    "type": "string",
                    "description": "Node type within the space (e.g. User, Document).",
                },
                "node_id": {
                    "type": "string",
                    "description": "Stable unique identifier for the node.",
                },
                "properties": {
                    "type": "object",
                    "description": "Optional key/value properties, without node_type, space_id and node_digest.",
                },
                "pack_id": {
                    "type": "string",
                    "description": "Optional destination pack_id. Defaults to the caller's default pack.",
                },
            },
            "required": ["space", "node_type", "node_id"],
        },
    },
    order=1,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_add_node,
)
def ontology_add_node(
    space: str,
    node_type: str,
    node_id: str,
    properties: dict[str, Any] | None = None,
    pack_id: str | None = None,
) -> dict[str, Any]:
    """
    Add a node to the MetaOntology graph.

    The same content again is a success. When the pack already has the node with other
    content, ``error`` names the properties that differ and the node does not change (#1170).

    Parameters
    ----------
    space:
        MetaOntology space (e.g. "subject", "resource", "concept").
    node_type:
        Node type within that space (e.g. "User", "Document").
    node_id:
        Stable unique identifier.
    properties:
        Key/value properties for the node.
    pack_id:
        Optional destination pack_id. Defaults to the caller's default pack
        (``resolve_write_pack``).

    The writing subject is never a client-supplied argument (#145, #143
    invariant 2) -- it is the caller's server-derived ``current_principal()``,
    bound by dispatch_tool before this handler runs. tenant_id stays fixed at
    'default' -- multi-tenant scoping is out of scope for this fix (tracked
    separately, see opencrab/ontology/tenant.py's module docstring).
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.ontology.builder import (
        GRAPH_WRITE_NOT_CONFIRMED,
        graph_write_failed,
        refuse_new_node,
    )
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, resolve_write_pack

    # #1166: the node is stored as sent or not at all.
    problem = item_problem("node", {
        "space": space, "node_type": node_type, "node_id": node_id, "properties": properties,
    })
    if problem:
        return {"error": problem, "valid": False}
    ctx = _get_context()
    principal = current_principal()
    # Billing identifiers only -- NOT stamps. The builder writes the ownership
    # keys; these two just label the metering event.
    tenant_id = "default"
    subject_id = principal.user_id
    # #148: no stamping here. The builder is the single stamper -- a second
    # one in this handler is why the same node written over MCP carried
    # tenant_id/created_by and the same node written over REST did not.
    try:
        target_pack_id = resolve_write_pack(
            ctx["sql"], principal, _clean_str(pack_id) if pack_id else None,
            admit=lambda new_pack_id: refuse_new_node(
                space, node_type, node_id, properties, principal=principal, pack_id=new_pack_id,
                graph=ctx.get("graph"), docs=ctx.get("docs"), vector=ctx.get("vector")),
        )
    except ValueError as exc:
        return {"error": client_error_text("ontology_add_node", exc), "valid": False}
    try:
        result = ctx["builder"].add_node(
            space=space,
            node_type=node_type,
            node_id=node_id,
            properties=properties or {},
            pack_id=target_pack_id,
        )
        # #66 codex re-review (finding [8]): this sibling of
        # ontology_add_edge had the exact same fail-open bug — add_node()
        # never raises for a per-store failure (builder.py's module
        # docstring), so a bare "no exception -> bill" call here charged for
        # nodes that never landed in the graph. Same graph-only,
        # fail-closed gate as ontology_add_edge/harness_promotion_apply.
        landed = not graph_write_failed(result.get("stores") or {})
        if landed:
            billing_result = ctx["billing"].on_node_write(tenant_id, subject_id, space, node_type)
            if not billing_result.get("ok"):
                # #105: emit() is fire-and-forget by design and never raises,
                # but a failed persist must not vanish with only
                # BillingHooks' own internal log line — surface it here too
                # so this handler's own log context (tenant/space/node_type)
                # is attached. Does not fail the write: the node write
                # already succeeded above.
                logger.warning(
                    "on_node_write billing event failed to persist (tenant=%s, space=%s, node_type=%s): %s",
                    tenant_id, space, node_type, billing_result.get("error_summary", "billing_write_failed"),
                )
        ctx["hybrid"].invalidate_bm25_cache()
        return result if landed else {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
    except (ValueError, NodeIdentityConflict) as exc:
        return {"error": client_error_text("ontology_add_node", exc), "valid": False}
    except PackNotFoundError:
        # #148: same wording/contract as pack_ingest (opencrab/mcp/tools/pack.py)
        # -- #143 invariant 7 folds "doesn't exist" and "someone else's
        # private pack" into one indistinguishable response.
        return {"error": "pack not found; use pack_create first", "pack_id": target_pack_id}
    except PackForbiddenError:
        # A visible (public) pack owned by someone else -- existence is
        # already observable, so this can safely say more than "not found".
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
    except Exception as exc:
        logger.error("ontology_add_node failed: %s", exc)
        return {"error": safe_tool_error("ontology_add_node", exc)}


def _plan_claim_status(get_context: Callable[[], dict[str, Any]], node_id: str, status: str) -> Any:
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.prepared_write import plan_claim_status

    ctx = get_context()
    return plan_claim_status(ctx["builder"], vector=ctx["vector"], sql=ctx["sql"], node_id=_clean_str(node_id), status=status)


@tool(
    "ontology_set_claim_status",
    {
        "description": (
            "Change the status of a stored Claim. candidate goes to validated, validated to promoted, any status "
            "to rejected, rejected to candidate. promoted needs evidence with supports in the same pack. A Claim "
            "without a status is a candidate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "ID of the Claim node."},
                "status": {"type": "string", "enum": list(NEXT), "description": "The new status."},
            },
            "required": ["node_id", "status"],
        },
    },
    order=23,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_claim_status,
)
def ontology_set_claim_status(node_id: str, status: str) -> dict[str, Any]:
    """Change the status of a claim in a pack of the caller (#1090).

    The response has ``previous_status``, ``status`` and the state of each store. A refused
    change writes nothing, and ``error`` says what to do. ``partial`` means that a store
    does not have the new status yet: send the same request again.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.ontology.builder import GRAPH_WRITE_NOT_CONFIRMED, graph_write_failed
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    ctx = _get_context()
    node_id = _clean_str(node_id)
    try:
        result = ctx["builder"].set_claim_status(node_id, status)
        if graph_write_failed(result["stores"]):
            return {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
        billed = ctx["billing"].on_node_write("default", current_principal().user_id, "claim", CLAIM)
        if not billed.get("ok"):
            logger.warning("on_node_write billing event failed to persist (claim status): %s", billed.get("error_summary", "billing_write_failed"))
        ctx["hybrid"].invalidate_bm25_cache()
        return result
    except NodeIdentityConflict:
        return {"error": STALE, "node_id": node_id}
    except (PackForbiddenError, PackNotFoundError):
        return {"error": "PACK_NOT_WRITABLE: not the pack owner", "node_id": node_id}
    except ValueError as exc:
        return {"error": client_error_text("ontology_set_claim_status", exc), "node_id": node_id}
    except Exception as exc:
        logger.error("ontology_set_claim_status failed: %s", exc)
        return {"error": safe_tool_error("ontology_set_claim_status", exc)}


@tool(
    "ontology_add_edge",
    {
        "description": (
            "Add a directed edge between two nodes. Validates the relation "
            "against the MetaOntology grammar."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_space": {"type": "string", "description": "Source node space. It must be the space of the stored node."},
                "from_id": {"type": "string", "description": "Source node ID."},
                "relation": {"type": "string", "description": "Relation label."},
                "to_space": {"type": "string", "description": "Target node space. It must be the space of the stored node."},
                "to_id": {"type": "string", "description": "Target node ID."},
                "properties": {
                    "type": "object",
                    "description": "Give causal edges method and evidence_ids. Use ontology_update_edge for later changes.",
                },
                "pack_id": {
                    "type": "string",
                    "description": "Optional destination pack_id. Defaults to the caller's default pack.",
                },
            },
            "required": ["from_space", "from_id", "relation", "to_space", "to_id"],
        },
    },
    order=2,
    access=AccessTier.WRITE,
    writes=True,
)
def ontology_add_edge(
    from_space: str,
    from_id: str,
    relation: str,
    to_space: str,
    to_id: str,
    properties: dict[str, Any] | None = None,
    pack_id: str | None = None,
) -> dict[str, Any]:
    """
    Add a directed edge between two ontology nodes.

    The (from_space, to_space, relation) triple is validated against
    the MetaOntology grammar before the write is attempted.

    Parameters
    ----------
    from_space:
        Space of the source node.
    from_id:
        ID of the source node.
    relation:
        Relation label (must be valid for the space pair).
    to_space:
        Space of the target node.
    to_id:
        ID of the target node.
    properties:
        Optional edge properties.
    pack_id:
        Optional destination pack_id. Defaults to the caller's default pack
        (``resolve_write_pack``).

    The writing subject is never a client-supplied argument (#145) -- it is
    the caller's server-derived ``current_principal()``. tenant_id stays
    fixed at 'default', matching ontology_add_node.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.ontology.builder import (
        GRAPH_WRITE_NOT_CONFIRMED,
        graph_write_failed,
        refuse_new_edge,
    )
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, resolve_write_pack

    problem = item_problem("edge", {
        "from_space": from_space, "from_id": from_id, "relation": relation, "to_space": to_space, "to_id": to_id,
        "properties": properties,
    })
    if problem:
        return {"error": problem, "valid": False}
    ctx = _get_context()
    principal = current_principal()
    try:
        target_pack_id = resolve_write_pack(
            ctx["sql"], principal, _clean_str(pack_id) if pack_id else None,
            admit=lambda new_pack_id: refuse_new_edge(
                from_space, from_id, relation, to_space, properties, principal=principal, pack_id=new_pack_id,
                graph=ctx.get("graph")),
        )
    except ValueError as exc:
        return {"error": client_error_text("ontology_add_edge", exc), "valid": False}
    try:
        result = ctx["builder"].add_edge(
            from_space=from_space,
            from_id=from_id,
            relation=relation,
            to_space=to_space,
            to_id=to_id,
            properties=properties or {},
            pack_id=target_pack_id,
        )
        # #66 hardening: builder.add_edge() never raises for a per-store
        # failure (missing endpoint / store down all come back as a string
        # inside result["stores"], see builder.py's module docstring) — a
        # bare "no exception -> bill" would charge for edges that never
        # landed anywhere. graph_write_failed() reads the SAME store-status
        # map ontology_add_edge already returns to the caller, so a rejected
        # write ("no match (missing node: ...)" / "error: ..." / graph
        # "unavailable") is never billed. Optional-store-only failures
        # (docs) still bill — the edge exists in the graph either way.
        landed = not graph_write_failed(result.get("stores") or {})
        if landed:
            _bill_edge(ctx, principal.user_id, relation)
        ctx["hybrid"].invalidate_bm25_cache()
        return result if landed else {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
    except (ValueError, NodeIdentityConflict, EdgeIdentityConflict) as exc:
        return {"error": client_error_text("ontology_add_edge", exc), "valid": False}
    except PackNotFoundError:
        # #148: same wording/contract as pack_ingest (opencrab/mcp/tools/pack.py)
        # -- #143 invariant 7 folds "doesn't exist" and "someone else's
        # private pack" into one indistinguishable response.
        return {"error": "pack not found; use pack_create first", "pack_id": target_pack_id}
    except PackForbiddenError:
        # A visible (public) pack owned by someone else -- existence is
        # already observable, so this can safely say more than "not found".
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
    except Exception as exc:
        logger.error("ontology_add_edge failed: %s", exc)
        return {"error": safe_tool_error("ontology_add_edge", exc)}


def _bill_edge(ctx: dict[str, Any], subject_id: str, relation: str) -> None:
    # Report billing failures here and keep the edge write successful (#105).
    billed = ctx["billing"].on_edge_write("default", subject_id, relation)
    if not billed.get("ok"):
        logger.warning("on_edge_write billing event failed to persist (tenant=%s, relation=%s): %s",
                       "default", relation, billed.get("error_summary", "billing_write_failed"))


def _plan_node_update(get_context: Callable[[], dict[str, Any]], **fields: Any) -> Any:
    from opencrab.pack.prepared_write import plan_node_update

    ctx = get_context()
    return plan_node_update(ctx["builder"], vector=ctx["vector"], sql=ctx["sql"], **fields)


@tool(
    "ontology_update_node",
    {
        "description": (
            "Change properties of an existing node in your pack. Give set or unset with disjoint names. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "set": {"type": "object", "description": "Properties to add or replace."},
                "unset": {"type": "array", "items": {"type": "string"}, "description": "Names to remove."},
            },
            "required": ["node_id"],
        },
    },
    details=(
        "Change one node in your pack. Give at least one name in set or unset. "
        "changed maps each changed name to its previous value, or null for a new name. "
        "Unlike an unchanged edge, an unchanged node still refreshes the other stores. "
        "For partial, check retry. After a concurrent change, read the node again before retrying. "
        "The next incremental load restores file values. A full load reports a conflict and keeps the edited node."
    ),
    argument_details={
        "node_id": (
            "Use a stored node in your pack. Use opencrab packs set-title for the registry title and description. "
            "To change the anchor text, edit the pack file and run an incremental load. "
            "Version targets and revisions are protected. Use ontology_record_versions for a new revision."
        ),
        "set": (
            "Replace whole top-level values. Omit identity fields, pack, pack_id and server keys. "
            "Use ontology_set_claim_status for Claim status. An evidence/TextUnit mirrors a source in the same pack "
            "when both id and text match. The source controls text and any title, source or provenance it supplies. "
            "Replacing it with pack_ingest (source_id and text_as_node=false) removes extra properties. "
            "Resending the same text without source_id keeps them."
        ),
        "unset": "Remove optional properties only. The same restrictions apply as for set. A change also removes legacy pack and node_type properties.",
    },
    order=25,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_node_update,
)
def ontology_update_node(
    node_id: str, set: dict[str, Any] | None = None, unset: list[str] | None = None,
) -> dict[str, Any]:
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _get_context
    from opencrab.ontology.builder import GRAPH_WRITE_NOT_CONFIRMED, graph_write_failed
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    ctx = _get_context()
    try:
        result = ctx["builder"].update_node_properties(node_id, set, unset)
        if graph_write_failed(result["stores"]):
            return {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
        ctx["hybrid"].invalidate_bm25_cache()
        billed = ctx["billing"].on_node_write("default", current_principal().user_id, result["space"], result["node_type"])
        if not billed.get("ok"):
            logger.warning(
                "on_node_write billing event failed to persist (node update): %s",
                billed.get("error_summary", "billing_write_failed"),
            )
        return result
    except (property_patch.NodeNotFoundError, PackNotFoundError):
        return {"error": property_patch.NO_NODE}
    except PackForbiddenError:
        return {"error": property_patch.NOT_WRITABLE}
    except NodeIdentityConflict:
        return {"error": property_patch.STALE_NODE}
    except ValueError as exc:
        return {"error": client_error_text("ontology_update_node", exc)}
    except Exception as exc:
        return {"error": safe_tool_error("ontology_update_node", exc)}


@tool(
    "ontology_update_edge",
    {
        "description": (
            "Change properties of an existing edge in your pack. Give set or unset with disjoint names. "
            "Omit identity fields and pack_id. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_id": {"type": "string"},
                "relation": {"type": "string"},
                "to_id": {"type": "string"},
                "set": {"type": "object", "description": "Properties to add or replace."},
                "unset": {"type": "array", "items": {"type": "string"}, "description": "Names to remove."},
            },
            "required": ["from_id", "relation", "to_id"],
        },
    },
    details=(
        "Change an existing edge in your pack. Give at least one name in set or unset. Do not repeat a name across them. "
        "Do not supply pack, pack_id, identity fields or graph keys. "
        "A change also removes the retired alias 'pack' and includes its previous value in changed. "
        "For a causal edge, set method and evidence_ids. The response warns if the edge still lacks either. "
        "changed maps each changed name to its previous value, or null for a new name. "
        "An unchanged request writes nothing. If another writer changes the edge, read it again before retrying. "
        "For packs loaded from files, the next load restores the file values. Edit the files too."
    ),
    order=24,
    access=AccessTier.WRITE,
    writes=True,
)
def ontology_update_edge(
    from_id: str, relation: str, to_id: str, set: dict[str, Any] | None = None, unset: list[str] | None = None,
) -> dict[str, Any]:
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _get_context
    from opencrab.ontology.builder import GRAPH_WRITE_NOT_CONFIRMED, graph_write_failed
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    ctx = _get_context()
    try:
        result = ctx["builder"].update_edge_properties(from_id, relation, to_id, set, unset)
        if graph_write_failed(result["stores"]):
            return {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
        if not result.get("unchanged"):
            _bill_edge(ctx, current_principal().user_id, relation)
            ctx["hybrid"].invalidate_bm25_cache()
        return result
    except (property_patch.EdgeNotFoundError, PackNotFoundError):
        return {"error": property_patch.NO_EDGE}
    except PackForbiddenError:
        return {"error": property_patch.NOT_WRITABLE}
    except EdgeIdentityConflict:
        return {"error": property_patch.STALE_EDGE}
    except ValueError as exc:
        return {"error": client_error_text("ontology_update_edge", exc)}
    except Exception as exc:
        return {"error": safe_tool_error("ontology_update_edge", exc)}


# ---------------------------------------------------------------------------
# READ helpers (no grammar validation needed — pure reads)
# ---------------------------------------------------------------------------


_SOURCE_UNREAD = "docs: the source with this node_id could not be read; the response does not tell if there is one"


def _source_fields(docs: Any, node_id: str, packs: list[str], props: dict[str, Any]) -> dict[str, Any]:
    """The response fields for the stored source that has this id in one of ``packs`` (#1296).

    An evidence node or a version revision often keeps its text only there. ``props`` are the
    properties that the response already shows.
    """
    reader = getattr(docs, "get_source_scoped_exact", None)
    if not callable(reader):
        return {}
    try:
        row = reader(node_id, packs)
    except Exception as exc:  # The rest is still a good answer. The store text must not go out.
        logger.warning("Source read for ontology_get_node failed: %s", type(exc).__name__)
        return {"warnings": [_SOURCE_UNREAD]}
    proven = validate_source_row_payload(row, permitted_packs=packs, expected_source_id=node_id)
    if proven is None or not proven[2]:
        return {}
    _source_id, pack_id, text, digest = proven
    source: dict[str, Any] = {
        "total_chars": len(text),
        "source_locator": result_caps.source_locator(node_id, pack_id, digest),
    }
    if text not in props.values():
        shown = text[:result_caps.QUERY_FIELD_CHAR_LIMIT]
        source["text"] = shown
        if len(shown) < len(text):
            source["next_offset_bytes"] = len(shown.encode("utf-8"))
            source["full_text_tool"] = result_caps.FULL_TEXT_TOOL
    return {"source": source}


@tool(
    "ontology_get_node",
    {
        "description": (
            "Fetch one node by node_id, whatever its type or space. For a version revision id "
            "the response adds its version. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "The node_id to look up."},
            },
            "required": ["node_id"],
        },
    },
    details=(
        "Fetch a single node by node_id regardless of type or space. "
        "Suppose the row is readable in scope but its stored properties fail to "
        "decode. Then found stays true and the response adds "
        "property_decode_error=true at the top level. Its properties are not "
        "trustworthy. For a row so broken that its ownership cannot be read, "
        "the tool answers found=false, as for an absent node. (#428) "
        "When the text of the node is a stored source with the same id, the response adds source: "
        "text (its first 4000 characters), total_chars and source_locator. Pass that locator to "
        "ontology_get_source_range to read the text. When the text is cut, next_offset_bytes is "
        "where the rest starts. When a property of the node holds the same text, source has no "
        "text. A warnings line tells that the source could not be read. (#1296) "
        "found tells only if there is a node. An id that has a stored source and no node gives "
        "found=false with that source. (#1312) "
        "For a version revision id the response adds version_ref: the version, its "
        "logical target, epoch, known_seq, the latest recorded state that used this "
        "revision, current_use and closed_by. For a logical target id it adds "
        "version_axis (valid or event); read versions with ontology_versions. Both "
        "fields appear only when version rows exist. (#841)"
    ),
    order=4,
    access=AccessTier.READ,
)
def ontology_get_node(node_id: str) -> dict[str, Any]:
    """Fetch a single node by node_id regardless of type, within the
    caller's readable pack scope.

    #147: this calls ``get_node_by_id_scoped``, not ``get_node_by_id``. The
    scoped predicate must run in the store query before any result limit.
    All four backends implement the scoped form (see
    opencrab/stores/_graph_protocol.py).

    #841 (#809 10.2): when the store can do version reads, the same scoped
    query runs in one version read transaction with the version fields, so
    the node and its ``version_ref``/``version_axis`` come from one snapshot.
    Otherwise the plain lookup runs and the response is as before.

    #1296: ``source`` gives the stored text and the locator to read the rest. It is a
    second read, so a pack that leaves the scope between the two discards the answer.
    """
    from opencrab.mcp.tools import _clean_str, _get_context

    ctx = _get_context()
    node_id = _clean_str(node_id)
    return _settled_read(ctx, lambda scope: _read_node(ctx, node_id, scope))


def _settled_read(
    ctx: dict[str, Any], compute: Callable[[frozenset[str]], dict[str, Any]],
) -> dict[str, Any]:
    from opencrab.mcp.tools import _current_read_scope
    from opencrab.services.settled_scope import settle
    from opencrab.versions.coords import ReadError

    try:
        return settle(lambda: _current_read_scope(ctx), compute)
    except ReadError as exc:
        return exc.payload()


def _read_node(ctx: dict[str, Any], node_id: str, scope: frozenset[str]) -> dict[str, Any]:
    """The answer of ``ontology_get_node`` for one read scope."""
    from opencrab.versions import read

    graph = ctx["graph"]
    # #147: scope at the store, not after the lookup result has been chosen.
    snapshot = read.node_snapshot(node_id, sorted(scope), graph=graph, docs=ctx.get("docs"),
                                  vec=ctx.get("vector"), sql=ctx.get("sql"))
    if snapshot is None:
        result, version_fields = graph.get_node_by_id_scoped(node_id, sorted(scope)), {}
    else:
        result, version_fields = snapshot

    # A node outside the scope returns the response an absent node returns.
    # Identical apart from the node_id echoed back, which is the caller's own
    # input and carries no information they did not already have (#143
    # invariant 7). There is no second branch here to tell the two cases
    # apart, which is the point -- a distinct "not permitted" path would be
    # free to drift into a distinguishable one.
    # #1312: a source with this id can still be in a readable pack. The caller can read it
    # either way, so it tells nothing about a node outside the scope.
    if result is None:
        return {"found": False, "node_id": node_id, **_source_fields(ctx.get("docs"), node_id, sorted(scope), {})}
    # #55: the same normalised fields as a row of ontology_list_nodes. #1068: the
    # old "node" key held the same properties a second time and is gone.
    result = public_properties(result)
    node_type = result.get("node_type", "")
    n_space = result.get("space", "")
    response: dict[str, Any] = {
        "found": True,
        "node_id": node_id,
        "node_type": node_type,
        "space": n_space,
        "properties": result,
    }
    # #428: the store's marker also sits inside properties; surface it
    # at the top level so a caller does not read {} as a real empty node.
    if result.get("property_decode_error"):
        response["property_decode_error"] = True
    # #841 (#809 10.2): a revision id gets ``version_ref`` and a logical
    # target id gets ``version_axis``. Both appear only when version rows
    # exist, so other responses keep their keys and shape.
    response.update(version_fields)
    # Only the pack of the node is in the scope of this read, so a source of another pack
    # does not look like the text of this node.
    pack_id = result.get("pack_id")
    if isinstance(pack_id, str) and not result.get("property_decode_error"):
        response.update(_source_fields(ctx.get("docs"), node_id, [pack_id], result))
    return response


def _whole(limit: Any) -> Any:
    """JSON Schema counts 2.0 as an integer, and some clients send it."""
    return int(limit) if isinstance(limit, float) and limit.is_integer() else limit


def _checked_limit(limit: Any) -> int:
    limit = _whole(limit)
    if not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be an integer >= 0")
    return limit


def _pack_choice_fields(pack_family: str | None, warnings: list[Any]) -> dict[str, Any]:
    """The pack_family that a list call gave (#779), and the warnings of its pack choice (#1148)."""
    from opencrab.services.pack_selection import mcp_warning_text

    fields: dict[str, Any] = {} if pack_family is None else {"pack_family_filter": pack_family}
    if warnings:
        fields["warnings"] = [mcp_warning_text(w) for w in warnings]
    return fields


@tool(
    "ontology_list_nodes",
    {
        "description": (
            "List and count nodes by space, pack or exact property values. order_by sorts by a "
            "property before limit: the 10 latest records are order_by plus limit 10. total "
            "counts all matching nodes. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "space": {"type": "string", "enum": list(SPACES)},
                "pack_id": {"type": "string"},
                "pack_family": {
                    "type": ["string", "null"],
                    "description": "Union with pack_id. Use ontology_query family rules.",
                },
                "where": {
                    "type": ["object", "null"],
                    "description": "Match all property values and their types.",
                    "additionalProperties": {"type": ["string", "number", "boolean"]},
                    "maxProperties": 20,
                },
                "order_by": {
                    "type": ["string", "null"],
                    "description": "Sort by property. Use one date format. $updated_at means last write.",
                },
                "direction": {
                    "type": "string",
                    "enum": ["desc", "asc"],
                    "default": "desc",
                    "description": "Direction of order_by.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Matching rows to skip before limit.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Page size. Does not cap total.",
                    "default": 100,
                },
            },
            "required": [],
        },
    },
    details=(
        "List nodes, optionally filtered by space and/or pack_id. Always lists from the "
        "graph store, whether or not pack_id is given (issue #55: this used to fall back "
        "to a separate doc store without pack_id, which could disagree with "
        "ontology_get_node -- both now read the same store). `total` in the response is "
        "the TRUE count of all matching nodes -- it is NOT capped by `limit` and can be "
        "larger than the number of `nodes` actually returned. If `total` exceeds "
        "len(nodes), the response omits some matching rows. `limit` may have cut the "
        "page. A larger `limit` may then return more rows, but extra rows it fetches "
        "can be corrupt too, and the tool withholds those. Alternatively the tool "
        "withheld corrupt rows (see `property_decode_error_count`). A larger `limit` "
        "never returns those. Concurrent writes can also make them differ. Rows are ordered by node id unless order_by is given. Useful for inspecting a pack's contents after ingest. "
        "Version revision nodes (ids starting with vrev:) are left out of the rows and of "
        "total, so content_pack_list node_count can be larger; read versions with "
        "ontology_versions or ontology_get_node (#841). "
        "order_by and where read property values exactly, without a search, and apply "
        "before limit: the 10 latest records are order_by plus limit 10. "
    ) + _DECODE_ERROR_NOTE,
    argument_details={
        "space": "Filter by MetaOntology space. Omit to include all spaces.",
        "pack_id": "Filter by pack ID. Omit both pack filters to include all readable packs.",
        "pack_family": "Use the family rules of ontology_query. The filter takes the union with pack_id.",
        "where": (
            "Property names and values that must all be equal, for example "
            "{\"node_type\": \"LogEntry\", \"channel\": \"a\"}. The type counts: "
            "1 is not \"1\"."
        ),
        "order_by": (
            "Property to sort by. Text sorts as text, so dates are in time order "
            "only when all have one format like ISO 8601. $updated_at is the time "
            "this store last wrote the node, not the time of the record. "
            "Nodes without a value come last."
        ),
        "limit": (
            "Maximum number of `nodes` rows returned (default 100). Does NOT cap "
            "`total`, which is the full match count regardless of `limit`, whether "
            "or not pack_id is given. 0 returns an empty `nodes` page (issue #120). "
            "A negative value is an error (#1299)."
        ),
    },
    order=5,
    access=AccessTier.READ,
)
def ontology_list_nodes(
    space: str | None = None,
    pack_id: str | None = None,
    limit: int = 100,
    pack_family: str | None = None,
    where: dict[str, Any] | None = None,
    order_by: str | None = None,
    direction: str = "desc",
    offset: int = 0,
) -> dict[str, Any]:
    """List nodes filtered by space and/or pack_id.

    #583: ``where``, ``order_by`` and ``direction`` go through
    ``node_listing.select_nodes``. Without them the reads below are unchanged.
    #779: ``pack_family`` adds packs of the caller's own scope to ``pack_id``.
    An invalid argument is answered before any store is opened.

    #147: every branch is pack-scoped now, and the calls below are the
    ``*_scoped`` variants -- ``count_exported_nodes_scoped`` /
    ``export_nodes_scoped``. They take the caller's readable pack set and
    match on ``pack_id`` ALONE; the older ``export_nodes``/
    ``count_exported_nodes`` also matched ``source``/``source_id``, which
    are caller-written and therefore unusable for an access decision (#143).

    #55: pack_id given or not, this always queries the graph store now.
    Before this fix, omitting ``pack_id`` fell back to the doc store
    (``ctx["docs"].list_nodes_scoped``) instead -- a different store than
    ``ontology_get_node`` ever reads, so the two tools could disagree on
    whether a given node_id exists at all, and the doc-store branch
    returned raw, un-normalised rows while the pack_id branch returned the
    ``{node_id, node_type, space, properties}`` shape below. Both problems
    share one cause (two different stores answering two nominally
    equivalent reads) and one fix (one store, one code path). The graph
    store is the canonical choice: ``ontology_get_node`` already only reads
    it, and it already has the scoped single-node AND scoped-list read
    paths this tool needs (``get_node_by_id_scoped``,
    ``export_nodes_scoped``, ``count_exported_nodes_scoped``) -- making the
    doc store canonical instead would mean building an equivalent scoped
    single-node lookup for it first. The data itself can still disagree
    between stores (a node written to the doc store but never reaching the
    graph store, or vice versa) -- that is a separate, out-of-scope defect
    in how writes reach each store, not a defect in these two read tools;
    after this fix a node either shows up in both tools or neither, instead
    of splitting.

    This calls (in this order, matching the code below)
    ``count_exported_nodes_scoped(pack_ids, space=..., no LIMIT)`` first for
    ``total``, THEN ``export_nodes_scoped(pack_ids, space=..., limit=...)``
    for the displayed page. The store pushes ``space`` and ``pack_id`` into
    its SQL ahead of ``limit`` — see the shared contract in
    opencrab/stores/_graph_protocol.py
    — so the returned rows are correct before truncation instead of being
    Python-filtered after (issue #54; same class of bug #62 fixed for
    find_neighbors' pack filter). ``total`` is deliberately NOT
    ``len(nodes)``: that would still be capped at ``limit`` even with the
    pushdown fix, which is the actual bug #54 reported (a caller cannot
    tell "5 of 5 matches" from "5 of 3000 matches, truncated" from the row
    count alone) — count_exported_nodes runs the identical filter with no
    LIMIT so ``total`` is the true match count. This is now also true
    without ``pack_id`` -- before #55, that branch's ``total`` was
    ``len(nodes)`` (doc-store page size, capped at ``limit``), a narrower
    version of the same #54 bug in a different subsystem. The rows come in
    ``node_id`` code point order (#995).

    ``limit=0`` (issue #120): ``export_nodes_scoped`` returns ``[]`` for
    the page, but ``total`` is UNAFFECTED -- ``count_exported_nodes_scoped``
    takes no ``limit`` argument at all, so it still reports the true match
    count even when the caller asked for zero rows back.

    SNAPSHOT CONSISTENCY (audit finding #54-[6]): count_exported_nodes and
    export_nodes are two separate queries, not wrapped in one transaction/
    snapshot. A write landing on the same pack_id/space between them can
    make ``total`` and ``len(nodes)`` momentarily disagree (e.g. a node
    inserted in that gap is counted in ``total`` but missed by the already-
    issued ``export_nodes`` page, or vice versa for a delete). This is a
    deliberate tradeoff, not an oversight: a cross-query transaction for a
    mostly-read MCP tool call is not worth the complexity for a
    momentary, self-correcting inconsistency (the next call reflects
    current state). Callers must not assume ``total`` and ``len(nodes)``
    are always perfectly reconciled under concurrent writes.
    """
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.services.pack_selection import validate_pack_family

    try:
        pack_family = validate_pack_family(pack_family)
        selection = node_listing.parse_selection(where, order_by, direction, _whole(offset))
        limit = _checked_limit(limit)
    except ValueError as exc:
        return {"error": str(exc)}

    ctx = _get_context()
    pack_id = _clean_str(pack_id) if pack_id else None
    return _settled_read(ctx, lambda scope: _list_nodes(ctx, scope, space, pack_id, pack_family, selection, limit))


def _list_nodes(
    ctx: dict[str, Any], scope: frozenset[str], space: str | None, pack_id: str | None,
    pack_family: str | None, selection: node_listing.NodeSelection, limit: int,
) -> dict[str, Any]:
    from opencrab.mcp.tools import _clean_str
    from opencrab.services.pack_selection import narrow_to_named

    cleaned_space = _clean_str(space) if space else None

    # #147: pack_id=None no longer means "no filter" -- it means "every pack
    # I can read". A named pack_id is intersected with that set, so naming
    # someone else's private pack lands on the same empty list as naming a
    # pack_id that was never created (#143 invariant 7).
    effective, _, warnings = narrow_to_named(scope, [pack_id] if pack_id else None, pack_family)

    graph_store = ctx["graph"]
    # True match count, independent of `limit` (issue #54's core
    # requirement -- see this function's docstring).
    total = graph_store.count_exported_nodes_scoped(effective, space=cleaned_space)
    if selection.reads_whole_scope:
        try:
            rows, total = node_listing.select_nodes(
                graph_store, ctx["docs"], effective, cleaned_space, selection, limit, scope_size=total
            )
        except node_listing.ListingRefusedError as exc:
            return {"error": str(exc)}
    elif selection.offset and selection.offset >= total:
        rows = []  # Past the end. The store would read every row to skip it.
    else:
        # Graph store: indexed/native pack_id + space filter → correct rows
        # before limit (every backend implements the same contract, see
        # _graph_protocol.py#export_nodes).
        skip = {"offset": selection.offset} if selection.offset else {}
        rows = graph_store.export_nodes_scoped(effective, limit=limit, space=cleaned_space, **skip)
    raw, decode_errors = _drop_decode_errors(rows)
    # export_nodes returns [{"props": dict, "labels": [str]}, ...]
    # normalise to a stable shape. The space check below is now redundant
    # with the backend's own filter (kept as cheap defense-in-depth) rather
    # than load-bearing.
    nodes: list[dict[str, Any]] = []
    for item in raw:
        props = item.get("props") or {}
        labels = item.get("labels") or []
        node_type = props.get("node_type") or (labels[0] if labels else "")
        n_id = props.get("node_id") or props.get("id", "")
        n_space = props.get("space_id") or props.get("space", "")
        if cleaned_space and n_space != cleaned_space:
            continue
        nodes.append({
            "node_id": n_id,
            "node_type": node_type,
            "space": n_space,
            "properties": public_properties(props),
        })

    response: dict[str, Any] = {
        "nodes": nodes,
        "total": total,
        "space_filter": space,
        "pack_id_filter": pack_id,
        **_pack_choice_fields(pack_family, warnings),
    }
    if decode_errors:
        response["property_decode_error_count"] = decode_errors
    return response


def _basis_missing(edge: dict[str, Any]) -> list[str]:
    """What a causal edge of ``export_edges_scoped`` does not tell about its basis (#1091)."""
    from_space, to_space = (
        node_space(edge[f"{end}_props"].get("space"), (edge.get(f"{end}_labels") or [""])[0]) for end in ("source", "target"))
    return causal.missing(from_space, edge.get("relation") or "", to_space, edge["rel_props"])


def _end_props(props: dict[str, Any]) -> dict[str, Any]:
    """What an edge list of one node tells about an end of an edge (#1340)."""
    return {"id": props.get("id"), "name": node_name(props), "space": props.get("space"), "pack_id": props.get("pack_id")}


@tool(
    "ontology_list_edges",
    {
        "description": (
            "List edges, of a pack or a node if given, ordered by source id, relation and target id. "
            "total counts the returned edges. If truncated is true, read on with offset. "
            "Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "Only edges at this node."},
                "pack_id": {"type": "string", "description": "Optional pack_id filter."},
                "pack_family": {
                    "type": ["string", "null"],
                    "description": "Pack family (see ontology_query), added to pack_id.",
                },
                "limit": {"type": "integer", "description": "Maximum results (default 200).", "default": 200},
                "offset": {"type": "integer", "minimum": 0, "description": "Edges to skip.", "default": 0},
            },
            "required": [],
        },
    },
    details=(
        "List edges, optionally filtered by node_id and pack_id. "
        "node_id keeps the edges that have this node at one end or at both. source_props and target_props then "
        "have only id, name (or null), space and pack_id: read the rest with ontology_get_node. "
        "A node that does not exist, a node that you cannot read and a node without edges give the same "
        "empty list. (#1340) "
        "pack_id keeps the edges that belong to the pack: the edge's own pack_id, or the pack of its "
        "source node when it has none. An end of the edge can be in another readable pack: see "
        "source_props.pack_id and target_props.pack_id (#1297). "
        "Useful for inspecting graph relationships after ingest. "
        "Edges are ordered by source id, relation and target id. total is the number of "
        "returned edges; truncated is true when more edges exist. To read them, add limit to offset. Do not add "
        "total: it can be less than limit, because rows are withheld after the page is cut. "
        "An edge with a version revision (vrev:) at either end is left out (#841). "
        "An edge that says that one thing changes another has basis_missing when its method "
        "or its evidence_ids is absent or not valid (#1091). "
    ) + _DECODE_ERROR_NOTE,
    argument_details={
        "limit": (
            "Maximum results, 0 or more (default 200). 0 returns an "
            "empty page without truncated."
        ),
        "offset": (
            "Number of edges to skip in the order of the list (default 0). Past the end the page is "
            "empty and has no truncated."
        ),
        "pack_family": (
            "Optional pack family, with the rules of ontology_query. "
            "Joined with pack_id (union)."
        ),
    },
    order=6,
    access=AccessTier.READ,
)
def ontology_list_edges(
    pack_id: str | None = None,
    limit: int = 200,
    pack_family: str | None = None,
    node_id: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """List edges, optionally filtered by pack_id or pack_family (#779), and by node_id (#1340).

    #147: routed through ``export_edges_scoped``, not ``export_edges``.
    The scoped predicate requires BOTH endpoints to be in the caller's
    readable set (plus the edge's own pack_id, when it has one) -- an edge
    row carries both endpoints' full properties, so one unreadable endpoint
    would disclose that node. ``export_edges`` matches an edge when any ONE
    of the endpoints' ``pack_id``/``source`` or the edge's own ``pack_id``
    matches. A caller can write ``source``, so that match is not an access
    decision.

    #1297: the whole readable scope decides which edges the caller may see. The named
    packs only choose among them. If they were the scope, an edge to a node of another
    readable pack would be missing without a word.

    #995: one edge more than ``limit`` is read, so ``truncated`` needs no count of
    all edges. It is decided before the rows that do not decode are removed, so it
    is also true when fewer than ``limit`` edges remain.

    #1340: the answer for a ``node_id`` does not tell if the node exists. An edge of it
    has the short ends of ``_end_props``, because a node can have hundreds of edges.
    """
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.services.node_listing import checked_offset
    from opencrab.services.pack_selection import validate_pack_family

    try:
        pack_family = validate_pack_family(pack_family)
        limit = _checked_limit(limit)
        offset = checked_offset(_whole(offset))
    except ValueError as exc:
        return {"error": str(exc)}

    ctx = _get_context()
    pack_id = _clean_str(pack_id) if pack_id else None
    node_id = _clean_str(node_id) if node_id else None
    return _settled_read(
        ctx, lambda scope: _list_edges(ctx["graph"], scope, pack_id, pack_family, limit, node_id, offset))


def _list_edges(
    graph: Any, scope: frozenset[str], pack_id: str | None, pack_family: str | None, limit: int,
    node_id: str | None, offset: int,
) -> dict[str, Any]:
    from opencrab.services.pack_selection import narrow_to_named

    chosen: dict[str, Any] = {"node_id": node_id} if node_id else {}
    effective, _, warnings = narrow_to_named(scope, [pack_id] if pack_id else None, pack_family)
    choice = {f"{name}_filter": value for name, value in chosen.items()} | _pack_choice_fields(pack_family, warnings)
    if offset:
        chosen["offset"] = offset

    # #147: no hasattr() guard around export_edges_scoped, deliberately. The
    # old guard around export_edges was harmless because its fallback was a
    # plain "unavailable" message; here a fallback would mean quietly
    # reverting to the unscoped 5-way-OR path. A backend missing the method
    # is a wiring defect and must surface as one, so AttributeError is
    # re-raised rather than folded into the operational-error branch below.
    try:
        named = bool(pack_id) or pack_family is not None
        rows = graph.export_edges_scoped(
            sorted(scope), limit=limit + 1, owner_packs=effective if named else None, **chosen)
        edges, decode_errors = _drop_decode_errors(rows[:limit])
        hidden = ("source_props", "target_props", "rel_props")
        edges = [
            {k: public_properties(v or {}, edge=k == "rel_props") if k in hidden else v for k, v in e.items()}
            for e in edges
        ]
        for edge in edges:
            if lacking := _basis_missing(edge):
                edge["basis_missing"] = lacking
            if node_id:
                edge["source_props"], edge["target_props"] = map(_end_props, (edge["source_props"], edge["target_props"]))
        response: dict[str, Any] = {
            "edges": edges, "total": len(edges), "pack_id_filter": pack_id, **choice,
        }
        if len(rows) > limit > 0:
            response["truncated"] = True
        if decode_errors:
            response["property_decode_error_count"] = decode_errors
        return response
    except AttributeError:
        raise
    except Exception as exc:
        # Report the real failure instead of falling through to the
        # generic "unavailable" message, which would otherwise mask an
        # operational error as if the store didn't exist at all.
        logger.warning("export_edges_scoped failed: %s", exc)
        return {
            "edges": [], "total": 0,
            "error": safe_tool_error("ontology_list_edges", exc),
            "pack_id_filter": pack_id,
            **choice,
        }
