"""Check and apply changes to the top-level properties of a stored graph item."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opencrab.common.graph_identity import GraphPropertyValidationError, canonical_json_bytes
from opencrab.common.pack_tags import LEGACY_PACK_ALIAS_KEY
from opencrab.pack.request_items import item_problem, text_problem
from opencrab.pack.write_gate import BOUNDARY_REJECTED, reject_boundary_identity

NOT_WRITABLE = "PACK_NOT_WRITABLE: not the pack owner"
NO_NODE = "no node with this node_id"
STALE_NODE = "The node changed. Please read it again and retry."
NODE_FIELDS = {"id", "space", "node_type"}
NO_EDGE = "no edge with these endpoints and relation"
STALE_EDGE = "The edge changed. Please read it again and retry."
INCONSISTENT_EDGE = (
    "The stored edge and its endpoints have inconsistent types or spaces. "
    "Run packs audit because retrying cannot fix this."
)
_RESERVED = {"pack_id", LEGACY_PACK_ALIAS_KEY, "property_decode_error", *BOUNDARY_REJECTED}
EDGE_FIELDS = {"from_id", "relation", "to_id", "from_type", "to_type", "edge_key", "edge_digest"}


class NodeNotFoundError(ValueError):
    """The caller cannot read this node."""


class EdgeNotFoundError(ValueError):
    """The caller cannot read this edge and both endpoints."""


def check_patch(values: dict[str, Any], remove: list[str], reserved: set[str]) -> None:
    """Check both lists of names before reading the graph."""
    if not isinstance(values, dict) or not isinstance(remove, list):
        raise ValueError("set must be an object and unset must be an array")
    if not values and not remove:
        raise ValueError("give at least one property in set or unset")
    if any(text_problem(name) or not name.strip() for name in (*values, *remove)):
        raise ValueError("property names must be nonempty strings")
    reject_boundary_identity({"properties": values})
    blocked = (values.keys() | set(remove)) & (_RESERVED | reserved)
    if blocked.intersection(BOUNDARY_REJECTED):
        raise ValueError("set and unset cannot change identity or reserved properties")
    if blocked:
        raise GraphPropertyValidationError("reserved graph property", names=sorted(blocked))
    if not values.keys().isdisjoint(remove):
        raise ValueError("a property cannot appear in both set and unset")


def apply_patch(
    kind: str, item: dict[str, Any], stored: dict[str, Any], values: dict[str, Any], remove: list[str],
    stored_form: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the new properties and the previous value of each change. A new name has no previous value.

    ``stored_form`` is the method of the graph store. The stored values are already in that form.
    """
    if problem := item_problem(kind, {**item, "properties": values}):
        raise ValueError(problem)
    values = stored_form(values)
    updated = stored | values
    changed = {
        name: stored.get(name) for name, value in values.items()
        if name not in stored or canonical_json_bytes(stored[name]) != canonical_json_bytes(value)
    }
    for name in remove:
        if name in updated:
            changed[name] = updated.pop(name)
    return updated, changed
