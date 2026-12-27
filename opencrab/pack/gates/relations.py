"""What the nodes of a pack lack in edges, before a load and after it (#1093).

``RequirementCount`` counts edges against the requirements of the type schemas
(``opencrab.grammar.requirements``). ``count_rows`` fills it from the rows of a
pack file, and ``packs audit`` fills it from the stored graph. Both give the
same nodes when a new pack, or a full replacement, loads with no failed and no
skipped row. An incremental load can leave old edges, which only the audit sees.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opencrab.auth import Principal
from opencrab.common.graph_identity import normalize_edge_properties, prepare_node
from opencrab.grammar.causal import BasisCount
from opencrab.grammar.requirements import Requirement, requirements_of
from opencrab.ontology.builder import validate_node_input
from opencrab.ontology.claim_status import is_promoted
from opencrab.pack.gates.chunk_bindings import is_hashable
from opencrab.pack.normalize import edge_properties, resolve_edge, transform_node
from opencrab.pack.ownership import anchor_node_id
from opencrab.versions.schema import RESERVED_PREFIXES

End = tuple[str, str, str | None]  # id, node type, space

_LOADER = Principal(user_id="loader", is_local=True, disabled=False)


def is_own_row(node_id: str, node_type: str | None) -> bool:
    """True for a node that the store makes itself: a revision node or the anchor of a pack.

    No requirement counts it or judges it. No file declares it. A node of another type
    can have an id that starts like that of an anchor (#1090).
    """
    return node_id.startswith(RESERVED_PREFIXES) or (node_type == "Dataset" and node_id.startswith(anchor_node_id("")))


@dataclass
class _Tally:
    rule: Requirement
    edges: Counter[str] = field(default_factory=Counter)  # node id, only of nodes with a matching edge
    unmet: int = 0
    samples: list[str] = field(default_factory=list)


class RequirementCount:
    """Counts the edges that the requirements of their end nodes name.

    The caller gives each edge once, and only an edge of the same pack as both
    of its nodes. It then judges the nodes that it wants to judge.
    """

    def __init__(self, limit: int = 20) -> None:
        self.limit = limit
        self._types: dict[str, list[_Tally]] = {}
        self._judged: Counter[str] = Counter()
        self.promoted: list[str] = []  # the promoted claims that ``count_rows`` read (#1090)
        self.basis = BasisCount(limit)  # the causal edges that ``count_rows`` read (#1091)

    def _tallies(self, node_type: str) -> list[_Tally]:
        """One count reads the schema of a type once."""
        if node_type not in self._types:
            self._types[node_type] = [_Tally(rule) for rule in requirements_of(node_type)]
        return self._types[node_type]

    def requirements(self, node_type: str) -> list[Requirement]:
        return [tally.rule for tally in self._tallies(node_type)]

    def add_edge(self, relation: str, source: End, target: End) -> None:
        if is_own_row(*source[:2]) or is_own_row(*target[:2]):
            return
        for direction, (node_id, node_type, _space), other in (("out", source, target), ("in", target, source)):
            for tally in self._tallies(node_type):
                if tally.rule.matches(relation, direction, other[2]):
                    tally.edges[node_id] += 1

    def unmet(self, node_id: str, node_type: str) -> list[Requirement]:
        """Return the requirements that the node does not meet."""
        if is_own_row(node_id, node_type):
            return []
        return [tally.rule for tally in self._tallies(node_type) if not tally.rule.met_by(tally.edges[node_id])]

    def judge(self, node_id: str, node_type: str) -> list[Requirement]:
        """Return the requirements that the node does not meet, and put them in the report."""
        if is_own_row(node_id, node_type):
            return []
        self._judged[node_type] += 1
        lacking = self.unmet(node_id, node_type)
        for tally in self._tallies(node_type):
            if tally.rule in lacking:
                tally.unmet += 1
                if len(tally.samples) < self.limit:
                    tally.samples.append(node_id)
        return lacking

    def report(self) -> list[dict[str, Any]]:
        """Return one entry for each requirement of the judged types."""
        return [
            {"node_type": node_type, "requires": str(tally.rule), "severity": tally.rule.severity,
             "nodes": self._judged[node_type], "unmet": tally.unmet, "samples": tally.samples}
            for node_type, tallies in sorted(self._types.items()) if self._judged[node_type] for tally in tallies
        ]


def _stored_node(row: Any) -> tuple[End, dict[str, Any]] | None:
    """The node that the loader stores for a row and its properties, or None when it refuses the row.

    The loader also refuses the id of a revision node. ``is_own_row`` leaves it out of every count.
    """
    try:
        space, node_type, node_id, props = transform_node("pack", row)
        # The two pure checks of the write. The first one also adds the owner that a type can require.
        props = validate_node_input(props, space=space, node_type=node_type, principal=_LOADER, pack_id="pack", origin="server")
        prepare_node(node_type, node_id, props, space)
    except Exception:  # noqa: BLE001 -- the loader counts any error of a row as a row that it did not store
        return None
    return (node_id, node_type, space), props


def _stored_edge(row: Any, nodes: dict[str, End]) -> tuple[End, str, End, dict[str, Any]] | None:
    """The edge that the loader stores for a row with its properties, or None when it refuses the row.

    The grammar is not checked here. A requirement names only triples of the
    grammar, so an edge outside the grammar matches none.
    """
    try:
        label = row.get("label") or row.get("relation") or ""
        source = nodes[row.get("source_id") or row.get("from_id")]
        target = nodes[row.get("target_id") or row.get("to_id")]
        from_space, relation, to_space, turned = resolve_edge(label, source[2], target[2])
        if turned:
            source, target = target, source
        props = edge_properties("pack", row, label, from_space, to_space)
        props = normalize_edge_properties(source[0], relation, target[0], props, reject_reserved_marker=True)
    except Exception:  # noqa: BLE001 -- as in _stored_node
        return None
    return source, relation, target, props


def count_rows(nodes: Iterable[Any], edges: Iterable[Any]) -> tuple[RequirementCount, dict[str, End]]:
    """Count the edges that the loader stores, and return the nodes that it stores by id.

    The functions of the loader decide on the names, the directions and the
    refused rows. A refused first row also blocks later rows with that id.
    Equal edges count once.
    """
    stored: dict[str, End] = {}
    count = RequirementCount()
    seen_ids = set()
    for row in nodes:
        if not isinstance(row, dict):
            continue
        node_id = row.get("id")
        if not is_hashable(node_id) or node_id in seen_ids:
            continue
        seen_ids.add(node_id)
        if (found := _stored_node(row)) is None:
            continue
        node, props = found
        stored[node[0]] = node
        if is_promoted(node[1], props):
            count.promoted.append(node[0])
    seen = set()
    for row in edges:
        if (edge := _stored_edge(row, stored)) is None:
            continue
        source, relation, target, props = edge
        if (key := (source[0], relation, target[0])) not in seen:
            seen.add(key)
            count.add_edge(relation, source, target)
            count.basis.add((source[0], source[2]), relation, (target[0], target[2]), props)
    return count, stored


def count_version_edges(path: Path | str, stored: dict[str, End], basis: BasisCount) -> None:
    """Count the causal edges of the revisions that ``versions load`` stores from a pack file (#1091).

    ``stored`` gives the nodes of ``nodes.jsonl``. The load stops at the first line that it
    refuses, and so does this count. Two items with the same content id are one revision.
    """
    from opencrab.pack import load_versions
    from opencrab.versions.errors import VersionWriteError
    from opencrab.versions.request import parse_batch

    spaces = {node_id: node[2] for node_id, node in stored.items()}
    revisions: set[str] = set()
    try:
        lines = load_versions._read_lines(path)
        load_versions._common_build(lines)
        for _number, raw in lines:
            items = [item for item in parse_batch(load_versions._batch("pack", raw)).items if item.op == "record"]
            for item in items:
                spaces[item.logical_id] = item.space
                if item.content is not None:
                    spaces[item.content.content_id] = item.space
            for item in items:
                if item.content is None or item.content.content_id in revisions:
                    continue
                revisions.add(item.content.content_id)
                for relation, to_id, props in item.content.edges:
                    basis.add((item.content.content_id, item.space), relation, (to_id, spaces.get(to_id)), props)
    except (FileNotFoundError, VersionWriteError, ValueError, RecursionError):
        return  # the load also stops for a text that is not UTF-8 or JSON that is too deep
