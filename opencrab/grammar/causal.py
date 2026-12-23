"""What an edge with a causal relation says about its basis (#1091).

A causal relation says that one thing changes another. ``meanings.py`` marks
these relations. Such an edge should tell how that is known (``method``) and
which evidence nodes show it (``evidence_ids``). Both are optional: a write
stores the edge without them and warns. The write, the check before a load,
``packs audit`` and the reads all decide here what is missing.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from opencrab.grammar.meanings import CAUSAL_METHODS, RELATION_MEANINGS

METHOD, EVIDENCE_IDS = "method", "evidence_ids"
MODEL_EXTRACTION = "model_extraction"
# The names of these relations. In another space pair the same name can have no cause in it.
CAUSAL_NAMES = frozenset(
    name for relations in RELATION_MEANINGS.values() for name, entry in relations.items() if entry.get("causal")
)


def is_causal(from_space: str | None, relation: str, to_space: str | None) -> bool:
    if from_space is None or to_space is None:
        return False
    return bool(RELATION_MEANINGS.get((from_space, to_space), {}).get(relation, {}).get("causal"))


def evidence_ids(properties: Mapping[str, Any]) -> list[str]:
    """The ids in ``evidence_ids``, or an empty list when the value is not a list of ids."""
    ids = properties.get(EVIDENCE_IDS)
    if isinstance(ids, list) and all(isinstance(node_id, str) and node_id.strip() for node_id in ids):
        return ids
    return []


def basis(properties: Mapping[str, Any]) -> dict[str, Any]:
    """The valid ``method`` and ``evidence_ids`` of an edge."""
    method, ids = properties.get(METHOD), evidence_ids(properties)
    return {
        **({METHOD: method} if isinstance(method, str) and method in CAUSAL_METHODS else {}),
        **({EVIDENCE_IDS: ids} if ids else {}),
    }


def missing(
    from_space: str | None, relation: str, to_space: str | None, properties: Mapping[str, Any] | None
) -> list[str]:
    """The names that a causal edge does not have or has with a wrong value. Empty for another relation."""
    if not is_causal(from_space, relation, to_space):
        return []
    found = basis(properties or {})
    return [name for name in (METHOD, EVIDENCE_IDS) if name not in found]


def warning(from_space: str, relation: str, to_space: str, lacking: Iterable[str]) -> str:
    """The warning of a write. Edges that lack the same get the same text, so a caller can count them."""
    return (
        f"`{from_space} {relation} {to_space}` says that one thing changes another, and the edge has no valid "
        f"{' and no valid '.join(lacking)}. method is one of {', '.join(CAUSAL_METHODS)}. "
        "evidence_ids is a list of the ids of evidence nodes"
    )


def fold_warnings(warnings: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """(edge, text) once for each text, with the first edge. The text tells how many edges it is about."""
    first: dict[str, str] = {}
    count: Counter[str] = Counter()
    for edge, text in warnings:
        first.setdefault(text, edge)
        count[text] += 1
    return [(edge, text if count[text] == 1 else f"{text} ({count[text]} edges)") for text, edge in first.items()]


class BasisCount:
    """Counts the causal edges of a pack, and those without a basis, for each relation.

    ``limit`` is the number of samples that the caller shows. With 0 there is no sample."""

    def __init__(self, limit: int = 20) -> None:
        self._limit = limit
        self._rows: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add(
        self, source: tuple[str, str | None], relation: str, target: tuple[str, str | None],
        properties: Mapping[str, Any] | None,
    ) -> list[str]:
        """Count one edge between two (id, space) ends. Return what it lacks."""
        (from_id, from_space), (to_id, to_space) = source, target
        if from_space is None or to_space is None or not is_causal(from_space, relation, to_space):
            return []
        lacking = missing(from_space, relation, to_space, properties)
        row = self._rows.setdefault(
            (from_space, relation, to_space), {"edges": 0, "without_method": 0, "without_evidence_ids": 0, "sample": None})
        row["edges"] += 1
        row["without_method"] += METHOD in lacking
        row["without_evidence_ids"] += EVIDENCE_IDS in lacking
        if lacking and row["sample"] is None and self._limit > 0:
            row["sample"] = edge_text(from_id, relation, to_id)
        return lacking

    def report(self) -> list[dict[str, Any]]:
        return [{"relation": " ".join(key), **row} for key, row in sorted(self._rows.items())]


def edge_text(from_id: str, relation: str, to_id: str) -> str:
    return f"{from_id} -[{relation}]-> {to_id}"
