"""Exact reads of a node list by property value and order (#583).

``ontology_list_nodes`` checks its arguments here before it opens a store, and
reads through ``select_nodes`` when a call gives ``where`` or ``order_by``. The
rules of equality and order are in ``GraphStoreExtended.select_nodes_scoped``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# The order by the time at which this store last wrote the node document.
UPDATED_AT = "$updated_at"
# A sorted or filtered read parses every node of the scope. Above this number of
# nodes the call is refused: on a small device it would hold the disk for long.
MAX_SCOPE_NODES = 100_000
MAX_CONDITIONS = 20
_INT64 = 2**63


class ListingRefusedError(ValueError):
    """A read that the stores cannot serve. The text is for the caller."""


@dataclass(frozen=True)
class NodeSelection:
    where: dict[str, Any] = field(default_factory=dict)
    order_by: str | None = None
    descending: bool = True
    offset: int = 0

    @property
    def reads_whole_scope(self) -> bool:
        return bool(self.where) or self.order_by is not None


def _check_text(value: str, what: str) -> None:
    if "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value):
        raise ValueError(f"{what} must not hold U+0000 or a lone surrogate")


def _check_name(name: Any, what: str) -> None:
    if not isinstance(name, str) or not name:
        raise ValueError(f"{what} must be a non-empty property name")
    _check_text(name, what)
    # The JSON path of SQLite has no escape for these.
    if any(ch in '"\\' or ch < " " for ch in name):
        raise ValueError(f"{what} must not hold a quote, a backslash or a control character")
    if name.startswith("$"):
        raise ValueError(f"{what} must not start with '$'. order_by also takes {UPDATED_AT}")


def checked_offset(offset: Any) -> int:
    """``offset`` of a list tool, or ``ValueError`` with its rule."""
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset < _INT64:
        raise ValueError("offset must be an integer of at least 0 and less than 2**63")
    return offset


def parse_selection(where: Any, order_by: Any, direction: Any, offset: Any) -> NodeSelection:
    """The checked arguments, or ``ValueError`` with the rule that one of them breaks."""
    conditions = {} if where is None else where
    if not isinstance(conditions, dict):
        raise ValueError("where must be an object of property names and values")
    if len(conditions) > MAX_CONDITIONS:
        raise ValueError(f"where takes at most {MAX_CONDITIONS} properties")
    for name, value in conditions.items():
        _check_name(name, "a where key")
        if isinstance(value, str):
            _check_text(value, "a where value")
        elif not isinstance(value, (bool, int, float)):
            raise ValueError("a where value must be a string, a number or a boolean")
        # NaN fails this comparison too.
        elif not -_INT64 <= value < _INT64:
            raise ValueError("a where number must be at least -2**63 and less than 2**63")
    if order_by is not None and order_by != UPDATED_AT:
        _check_name(order_by, "order_by")
    if direction not in ("desc", "asc"):
        raise ValueError("direction must be 'desc' or 'asc'")
    return NodeSelection(dict(conditions), order_by, direction == "desc", checked_offset(offset))


def _instant(text: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def select_nodes(
    graph: Any, docs: Any, pack_ids: list[str], space: str | None, selection: NodeSelection,
    limit: int, *, scope_size: int,
) -> tuple[list[dict[str, Any]], int]:
    """(page, number of matches) in the shape of ``export_nodes_scoped``.

    ``scope_size`` is the number of nodes before ``where``."""
    if scope_size > MAX_SCOPE_NODES:
        raise ListingRefusedError(
            f"where and order_by read every node of the scope. This scope has {scope_size} nodes and"
            f" the maximum is {MAX_SCOPE_NODES}. Narrow it with pack_id, pack_family or space."
        )
    if selection.order_by != UPDATED_AT:
        return graph.select_nodes_scoped(
            pack_ids, limit, space, where=selection.where, order_by=selection.order_by,
            descending=selection.descending, offset=selection.offset,
        )
    if docs is None or not getattr(docs, "available", True):
        raise ListingRefusedError(f"{UPDATED_AT} needs the document store, which is not available")
    # The graph and the documents can be in two files or two databases, so no
    # statement can join them. A document counts for a node only when its pack,
    # space and id are all equal: its own key is (space, id), without the pack.
    keys = sorted(graph.list_node_keys_scoped(pack_ids, space, where=selection.where), key=lambda k: k[2:])
    ids: dict[str, list[str]] = {}
    for _pack_id, node_space, node_id, _node_type in keys:
        if node_space is not None:
            ids.setdefault(node_space, []).append(node_id)
    written: dict[tuple[str | None, str | None, str], datetime] = {}
    for node_space, node_ids in ids.items():
        for pack_id, node_id, text in docs.list_node_updated_at(node_space, node_ids):
            when = _instant(text)
            if when is not None:
                written[pack_id, node_space, node_id] = when
    dated = [k for k in keys if k[:3] in written]
    # A reversed sort keeps the id order of equal times.
    dated.sort(key=lambda k: written[k[:3]], reverse=selection.descending)
    ordered = dated + [k for k in keys if k[:3] not in written]
    page = [k[2:] for k in ordered[selection.offset:selection.offset + max(limit, 0)]]
    rows = graph.export_nodes_by_id_scoped(pack_ids, [k[0] for k in page], space, where=selection.where)
    return [rows[key] for key in page if key in rows], len(ordered)
