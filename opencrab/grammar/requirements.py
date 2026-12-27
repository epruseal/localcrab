"""What a node type requires of its edges (#1093).

A type schema declares the requirements in its ``relations`` section. Each item
names relations, a direction, the space of the other node, and a minimum or a
maximum number of edges. Relations and directions are those of the stored
graph. The pack check before a load, ``packs audit`` and the write of one edge
all read the requirements here, so one declaration decides for all three.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from opencrab.grammar.manifest import SPACES, space_for_node_type
from opencrab.grammar.validator import validate_edge

logger = logging.getLogger(__name__)

WARN, REJECT = "warn", "reject"
_KEYS = {"relation", "direction", "space", "min", "max", "severity"}


@dataclass(frozen=True)
class Requirement:
    """One item of a ``relations`` section. An edge matches on the first three fields."""

    relations: tuple[str, ...]
    direction: str
    space: str
    min: int = 0
    max: int | None = None
    severity: str = WARN

    def __str__(self) -> str:
        arrow = "to" if self.direction == "out" else "from"
        limits = [f"at least {self.min}"] if self.min else []
        limits += [f"at most {self.max}"] if self.max is not None else []
        return f"{' and '.join(limits)} {' or '.join(self.relations)} {arrow} {self.space}"

    def matches(self, relation: str, direction: str, space: str | None) -> bool:
        return direction == self.direction and space == self.space and relation in self.relations

    @property
    def asks_evidence(self) -> bool:
        return self.space == "evidence" and self.min > 0

    def met_by(self, count: int) -> bool:
        return count >= self.min and (self.max is None or count <= self.max)


class SchemaItemError(ValueError):
    """Keep a fixed log reason separate from details for the caller."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(detail or reason)
        self.reason = reason


def parse_requirement(space: str, item: Any) -> Requirement:
    """Return one declared item for a type of *space*, or raise ValueError with the reason."""
    if not isinstance(item, dict):
        raise SchemaItemError("an item must be a mapping")
    if unknown := sorted(str(key) for key in item.keys() - _KEYS):
        raise SchemaItemError("unknown key", f"unknown key(s): {', '.join(unknown)}")
    names = item.get("relation")
    names = [names] if isinstance(names, str) else names
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        raise SchemaItemError("relation must be a name or a list of names")
    direction, other, severity = item.get("direction"), item.get("space"), item.get("severity", WARN)
    if direction not in ("in", "out"):
        raise SchemaItemError("direction must be in or out")
    if not isinstance(other, str) or other not in SPACES:
        raise SchemaItemError("space must be a space of the grammar")
    if severity not in (WARN, REJECT):
        raise SchemaItemError(f"severity must be {WARN} or {REJECT}")
    ends = (space, other) if direction == "out" else (other, space)
    if wrong := [name for name in names if not validate_edge(*ends, name).valid]:
        raise SchemaItemError("unknown relation", f"the grammar has no relation {', '.join(wrong)} from {ends[0]} to {ends[1]}")
    low, high = item.get("min", 0), item.get("max")
    if type(low) is not int or low < 0 or not (high is None or (type(high) is int and high >= max(low, 1))):
        raise SchemaItemError("min and max must be whole numbers, and max must be at least 1 and not below min")
    if low == 0 and high is None:
        raise SchemaItemError("min or max must be set")
    return Requirement(tuple(dict.fromkeys(names)), direction, other, low, high, severity)


def requirements_of(node_type: str) -> tuple[Requirement, ...]:
    """Return what *node_type* requires. A type without a section has that of the basic type of its space.

    A bad item in a file is logged and skipped, so that it does not stop a write or a check.
    """
    from opencrab.pack.schema import SPACE_DEFAULT_TYPE
    from opencrab.schemas.loader import load_type_schema

    space = space_for_node_type(node_type)
    if space is None:
        return ()
    section = (load_type_schema(node_type) or {}).get("relations")
    if section is None:
        section = (load_type_schema(SPACE_DEFAULT_TYPE[space][1]) or {}).get("relations")
    if not isinstance(section, list):
        if section is not None:
            logger.warning("Schema of %r: relations is not a list; it is not checked.", node_type)
        return ()
    found = []
    for item in section:
        try:
            found.append(parse_requirement(space, item))
        except ValueError as exc:
            reason = exc.reason if isinstance(exc, SchemaItemError) else type(exc).__name__
            logger.warning("Schema of %r: a relations item is not checked: %s", node_type, reason)
    return tuple(found)
