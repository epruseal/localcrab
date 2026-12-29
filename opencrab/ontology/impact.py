"""
Impact Analysis Engine (I1–I7).

Given a node ID and a change type, this engine analyses which impact
categories are triggered by traversing the MetaOntology graph and
applying heuristic rules based on the node's space and relationships.

Impact categories:
  I1 — Data impact
  I2 — Relation impact
  I3 — Space impact
  I4 — Permission impact
  I5 — Logic impact
  I6 — Cache/index impact
  I7 — Downstream system impact
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from opencrab.grammar import causal
from opencrab.grammar.manifest import IMPACT_CATEGORIES, node_space, space_for_node_type
from opencrab.pack.write_gate import public_properties
from opencrab.stores._graph_protocol import GraphStoreExtended

logger = logging.getLogger(__name__)

# How many rows each response list shows. The engine reads one row more, so it can
# tell that rows are left out without counting them (#994, #995).
AFFECTED_NODE_CAP = 20
NEIGHBOUR_CAP = 50
OUTCOME_CAP = 20
CONCEPT_CAP = 10

_GRAPH_UNAVAILABLE = "graph store is unavailable"

# A node that is absent and a node outside the read scope get the same text (#143
# invariant 7).
_NOT_FOUND = "Node '{}' was not found in the packs that you can read."
_NOT_READ = "Node '{}' could not be read, so it is unknown whether it exists."


def _node_space(node: dict[str, Any]) -> str | None:
    return node_space(node.get("space"), node.get("node_type") or "")


def node_name(props: dict[str, Any]) -> str | None:
    """The first of ``name``, ``title`` and ``label`` that has text, in the order in
    which the text of a search result has them. None when the node has no name.
    A loader can store the id as the name of a node without one. That is not a name."""
    node_id = str(props.get("id") or "").strip()
    for key in ("name", "title", "label"):
        value = props.get(key)
        if isinstance(value, str | int | float) and str(value).strip() not in ("", node_id):
            return str(value)
    return None


def _graph_read_failed(what: str, exc: Exception) -> str:
    """The ``graph_error`` text of a failed read. The caller gets the type name only.
    The cause goes to the log (docs/observability-rules.md)."""
    logger.warning("%s failed: %s", what, exc)
    return f"graph read failed ({type(exc).__name__})"


@dataclass
class ImpactResult:
    """Structured result of an impact analysis.

    ``found`` is None when the node lookup failed. Without a node there are no impact
    categories (#1072). ``to_dict`` leaves the last three fields out when they say
    nothing (#994)."""

    node_id: str
    change_type: str
    space: str | None
    node_type: str | None
    found: bool | None = None
    triggered: list[dict[str, Any]] = field(default_factory=list)
    affected_nodes: list[dict[str, Any]] = field(default_factory=list)
    affected_spaces: list[str] = field(default_factory=list)
    summary: str = ""
    affected_nodes_truncated: bool = False
    affected_spaces_truncated: bool = False
    graph_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        """The response. The nodes do not show their owner (#1068)."""
        nodes = [{**n, "properties": public_properties(n.get("properties") or {})} for n in self.affected_nodes]
        body = {
            "node_id": self.node_id,
            "change_type": self.change_type,
            "found": self.found,
            "space": self.space,
            "node_type": self.node_type,
            "triggered_impacts": self.triggered,
            "affected_nodes": nodes,
            "affected_spaces": self.affected_spaces,
            "summary": self.summary,
        }
        for name in ("affected_nodes_truncated", "affected_spaces_truncated", "graph_error"):
            if getattr(self, name):
                body[name] = getattr(self, name)
        return body


# Map: space → set of impact category IDs always triggered
_SPACE_BASELINE_IMPACTS: dict[str, list[str]] = {
    "subject": ["I1", "I4"],          # subjects affect data and permissions
    "resource": ["I1", "I6"],         # resources affect data and caches
    "evidence": ["I1", "I2", "I5"],   # evidence affects data, relations, logic
    "concept": ["I2", "I5", "I6"],    # concepts affect relations and logic
    "claim": ["I2", "I5"],            # claims affect relations and logic
    "community": ["I2", "I6"],        # communities affect relations and caches
    "outcome": ["I1", "I5", "I7"],    # outcomes affect data, logic, and downstream
    "lever": ["I1", "I5", "I7"],      # levers affect all downstream systems
    "policy": ["I4", "I5"],           # policies affect permissions and logic
}

# Map: change_type → additional impact IDs
_CHANGE_TYPE_IMPACTS: dict[str, list[str]] = {
    "create": ["I2", "I6"],
    "update": ["I1", "I5", "I6"],
    "delete": ["I1", "I2", "I3", "I5", "I6"],
    "permission_change": ["I4", "I5"],
    "relationship_add": ["I2", "I5"],
    "relationship_remove": ["I2", "I3", "I5"],
    "bulk_import": ["I1", "I2", "I3", "I6", "I7"],
}
CHANGE_TYPES = tuple(_CHANGE_TYPE_IMPACTS)

# A lever moves in one of these directions. They are also the relations from a lever to an outcome.
LEVER_DIRECTIONS = ("raises", "lowers", "stabilizes", "optimizes")


def check_change_type(change_type: str) -> str:
    """Return ``change_type``, or raise ``ValueError`` with the known values (#1148)."""
    if change_type not in _CHANGE_TYPE_IMPACTS:
        raise ValueError(f"Invalid change_type '{change_type}'. Valid change types: {', '.join(CHANGE_TYPES)}.")
    return change_type


def _edge_basis(row: dict[str, Any], from_space: str | None, to_space: str | None) -> dict[str, Any]:
    """What a causal edge tells about its basis, and what it does not tell (#1091).

    Empty for another relation, and when the space of an end is unknown."""
    relation, props = row.get("relation_type", ""), row.get("edge_properties") or {}
    if not causal.is_causal(from_space, relation, to_space):
        return {}
    lacking = causal.missing(from_space, relation, to_space, props)
    return {**causal.basis(props), **({"basis_missing": lacking} if lacking else {})}


class ImpactEngine:
    """Analyses the blast radius of ontology changes. It only reads (#1072)."""

    def __init__(self, graph: GraphStoreExtended) -> None:
        self._graph = graph

    def _find(self, node_id: str, pack_ids: list[str], what: str) -> tuple[dict[str, Any] | None, str]:
        """The node in the read scope and the ``graph_error`` text of a failed lookup.

        #147: the scoped lookup, not ``get_node_by_id`` plus a check afterwards. The
        store query applies the pack predicate before its result limit."""
        if not self._graph.available:
            return None, _GRAPH_UNAVAILABLE
        try:
            return self._graph.get_node_by_id_scoped(node_id, pack_ids), ""
        except Exception as exc:
            return None, _graph_read_failed(what, exc)

    def analyse(
        self,
        node_id: str,
        change_type: str = "update",
        depth: int = 2,
        *,
        pack_ids: list[str],
    ) -> ImpactResult:
        """
        Compute the impact of a change to *node_id*.

        Parameters
        ----------
        node_id:
            The ID of the node being changed.
        change_type:
            Nature of the change, one of ``CHANGE_TYPES``. Another value raises ``ValueError``.
        depth:
            Graph traversal depth for finding affected neighbours.
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope. The anchor is
            resolved WITHIN it and the traversal is bounded BY it.

            An anchor outside the scope produces the same response a node
            that does not exist produces, apart from the node_id echoed
            back -- the caller's own input, which tells them nothing they
            did not supply (#143 invariant 7). That
            falls out of the lookup rather than from a special branch:
            ``get_node_by_id_scoped`` returns None for both. A dedicated "not
            permitted" branch would be a second code path free to drift from
            the "not found" one -- and drift here is exactly how existence
            leaks back in.

        Returns
        -------
        ImpactResult
            ``found`` tells whether the node is in the scope. When it is not, the result
            has no categories and no neighbours.
            ``affected_nodes`` holds at most ``AFFECTED_NODE_CAP`` neighbours.
            ``affected_spaces`` and the triggered categories come from the first
            ``NEIGHBOUR_CAP`` neighbours, so a space can come from a neighbour that is
            not listed. The ``*_truncated`` fields tell when more exist in the scope.
            ``graph_error`` tells that a read failed, so an empty list does not mean
            that there are no neighbours. An unreadable node sets none of them.
        """
        result = ImpactResult(
            node_id=node_id,
            change_type=check_change_type(change_type),
            space=None,
            node_type=None,
        )

        node, result.graph_error = self._find(node_id, pack_ids, "Impact engine: node lookup")
        if node is None:
            result.found = None if result.graph_error else False
            result.summary = (_NOT_READ if result.graph_error else _NOT_FOUND).format(node_id)
            return result
        result.found = True
        result.node_type = node.get("node_type")
        result.space = _node_space(node)

        # --- Triggered impact categories ---
        triggered_ids: set[str] = set()

        # Baseline from space
        space_impacts = _SPACE_BASELINE_IMPACTS.get(result.space or "", [])
        triggered_ids.update(space_impacts)

        # Additional from change type
        change_impacts = _CHANGE_TYPE_IMPACTS[change_type]
        triggered_ids.update(change_impacts)

        # Always trigger I1 (data) for any change
        triggered_ids.add("I1")

        result.triggered = [
            cat for cat in IMPACT_CATEGORIES if cat["id"] in triggered_ids
        ]

        # --- Affected neighbouring nodes ---
        try:
            neighbours = self._graph.find_neighbors(
                node_id=node_id,
                direction="both",
                depth=depth,
                limit=NEIGHBOUR_CAP + 1,
                pack_ids=pack_ids,
                include_unpackaged=False,
            )
            result.affected_nodes_truncated = len(neighbours) > AFFECTED_NODE_CAP
            result.affected_spaces_truncated = len(neighbours) > NEIGHBOUR_CAP
            neighbours = neighbours[:NEIGHBOUR_CAP]
            result.affected_nodes = neighbours[:AFFECTED_NODE_CAP]

            # Collect affected spaces
            affected_spaces: set[str] = set()
            if result.space:
                affected_spaces.add(result.space)
            for n in neighbours:
                ns = n.get("properties", {}).get("space")
                if ns:
                    affected_spaces.add(ns)
                # Infer from label
                for lbl in n.get("labels", []):
                    inferred = space_for_node_type(lbl)
                    if inferred:
                        affected_spaces.add(inferred)
            result.affected_spaces = sorted(affected_spaces)

            # If cross-space effects exist, trigger I3 and I7
            if len(result.affected_spaces) > 1:
                if not any(t["id"] == "I3" for t in result.triggered):
                    i3 = next((c for c in IMPACT_CATEGORIES if c["id"] == "I3"), None)
                    if i3:
                        result.triggered.append(i3)
                # Downstream systems if lever or outcome space involved
                if any(s in result.affected_spaces for s in ("lever", "outcome")):
                    if not any(t["id"] == "I7" for t in result.triggered):
                        i7 = next((c for c in IMPACT_CATEGORIES if c["id"] == "I7"), None)
                        if i7:
                            result.triggered.append(i7)
        except Exception as exc:
            result.graph_error = _graph_read_failed("Impact engine: neighbor traversal", exc)

        # --- Build summary ---
        cat_names = [t["name"] for t in result.triggered]
        no_spaces = "unknown (graph read failed)" if result.graph_error else "none detected"
        result.summary = (
            f"Change '{change_type}' on node '{node_id}' "
            f"(space={result.space or 'unknown'}) triggers: {', '.join(cat_names)}. "
            f"Affected spaces: {', '.join(result.affected_spaces) or no_spaces}."
        )

        return result

    def lever_simulate(
        self,
        lever_id: str,
        direction: str,
        magnitude: float,
        *,
        pack_ids: list[str],
    ) -> dict[str, Any]:
        """
        Simulate the downstream effects of moving a lever.

        Parameters
        ----------
        lever_id:
            ID of the Lever node.
        direction:
            One of ``LEVER_DIRECTIONS``.
        magnitude:
            Strength of the lever action, from 0.0 to 1.0. Another value raises ``ValueError``.
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope. A lever
            outside it is treated as absent: ``found`` is false and the lists
            are empty, the same as for an unknown lever_id.

            Relations are read through ``find_by_relations_scoped``,
            which constrains the anchor, the other endpoint AND the edge
            itself inside the query, ahead of ``LIMIT``. A filter here
            would lose rows that the limit already cut.

        The result lists at most ``OUTCOME_CAP`` outcome relations and ``CONCEPT_CAP``
        concepts, in the order of relation and node id (#995).
        ``affected_outcomes`` lists at most ``OUTCOME_CAP`` outcomes that the lever affects
        in a direction that is not known. They have no predicted delta (#1114).
        ``predicted_outcome_changes_truncated``, ``affected_outcomes_truncated`` and
        ``affected_concepts_truncated`` are present and true when more exist in the scope. ``graph_error`` is present when
        the graph could not be read (#994).

        ``found`` is None when the lookup of the node failed. ``is_lever`` is false for a
        node outside the lever space, and then there is no prediction (#1072). It is None
        when the space of the node is unknown; its relations still give a prediction.
        ``predicted_delta`` gives a direction and a relative size, not a measured value.

        The item of a causal edge has the valid ``method`` and ``evidence_ids`` of the edge,
        and ``basis_missing`` names what the edge does not have (#1091). ``note`` counts the
        predictions with something missing.
        """
        if direction not in LEVER_DIRECTIONS:
            raise ValueError(
                f"Invalid direction '{direction}'. "
                f"Valid directions: {', '.join(sorted(LEVER_DIRECTIONS))}."
            )
        if not 0 <= magnitude <= 1:  # NaN also fails this test.
            raise ValueError(f"Invalid magnitude {magnitude}. It must be from 0.0 to 1.0.")

        outcomes: list[dict[str, Any]] = []
        concepts: list[dict[str, Any]] = []
        affected: list[dict[str, Any]] = []
        notes: dict[str, Any] = {}

        lever, graph_error = self._find(lever_id, pack_ids, "Lever simulation: lever lookup")
        if graph_error:
            notes["graph_error"] = graph_error
        node_type = lever.get("node_type") if lever else None
        # None: no node, or a node without a space whose type the base grammar does not have.
        space = _node_space(lever) if lever else None
        is_lever = space == "lever" if space else None

        if lever and is_lever is not False:
            try:
                # Outcome 탐색: lever → (raises|lowers|stabilizes|optimizes) → outcome
                rows = self._graph.find_by_relations_scoped(
                    lever_id, list(LEVER_DIRECTIONS), pack_ids, "out", OUTCOME_CAP + 1
                )
                if len(rows) > OUTCOME_CAP:
                    notes["predicted_outcome_changes_truncated"] = True
                for r in rows[:OUTCOME_CAP]:
                    props = r.get("properties") or {}
                    rel = r.get("relation_type", "")
                    other_type = r.get("node_type") or (r.get("labels") or ["Outcome"])[0]
                    outcomes.append({
                        "node_id": props.get("id", "?"),
                        "node_type": other_type,
                        "name": node_name(props),
                        "relation": rel,
                        "predicted_delta": _predict_delta(direction, rel, magnitude),
                        **_edge_basis(r, space, _node_space({**props, "node_type": other_type})),
                    })

                # lever → affects → concept, outcome. 방향이 없으므로 예측 수치를 내지 않는다(#1114).
                to_outcomes, to_concepts = self._affected_by(lever_id, space, pack_ids)
                if len(to_outcomes) > OUTCOME_CAP:
                    notes["affected_outcomes_truncated"] = True
                if len(to_concepts) > CONCEPT_CAP:
                    notes["affected_concepts_truncated"] = True
                affected += to_outcomes[:OUTCOME_CAP]
                concepts += to_concepts[:CONCEPT_CAP]
            except Exception as exc:
                notes["graph_error"] = _graph_read_failed("Lever simulation: graph query", exc)

        if lever is None:
            note = (_NOT_READ if graph_error else _NOT_FOUND).format(lever_id)
        elif is_lever is False:
            note = f"Node '{lever_id}' is a node of type {node_type}, not a lever. There is no prediction."
        elif is_lever is None:
            note = (f"Node '{lever_id}' of type {node_type} has no space, so it is unknown whether it is a lever. "
                    "The prediction comes from its relations.")
        else:
            note = f"Lever '{lever_id}' moved in direction '{direction}' with magnitude {magnitude:.2f}."
        if unproven := sum("basis_missing" in item for item in outcomes):
            note += (f" {unproven} of the {len(outcomes)} predicted changes come from an edge that does not tell how "
                     "its effect is known or which evidence shows it. basis_missing names what is missing.")

        return {
            "lever_id": lever_id,
            "direction": direction,
            "magnitude": magnitude,
            "found": None if graph_error else lever is not None,
            "node_type": node_type,
            "is_lever": is_lever,
            "predicted_outcome_changes": outcomes,
            "affected_outcomes": affected,
            "affected_concepts": concepts,
            "impact_categories": ["I5", "I7"] if lever and is_lever is not False else [],
            "note": note,
            **notes,
        }

    def _affected_by(
        self, lever_id: str, lever_space: str | None, pack_ids: list[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The outcomes and the other nodes at the end of ``affects``, one more than each cap when more exist.

        The store cuts one list in the order of the node id. So the read goes on until
        both lists are full or the edges end. Neither kind takes the places of the other."""
        limit = OUTCOME_CAP + CONCEPT_CAP + 2
        while True:
            rows = self._graph.find_by_relations_scoped(lever_id, ["affects"], pack_ids, "out", limit)
            outcomes: list[dict[str, Any]] = []
            others: list[dict[str, Any]] = []
            for r in rows:
                props = r.get("properties") or {}
                node_type = r.get("node_type") or (r.get("labels") or ["Concept"])[0]
                space = _node_space({**props, "node_type": node_type})
                (outcomes if space == "outcome" else others).append({
                    "node_id": props.get("id", "?"), "node_type": node_type, "name": node_name(props),
                    **_edge_basis(r, lever_space, space),
                })
            if len(rows) < limit or (len(outcomes) > OUTCOME_CAP and len(others) > CONCEPT_CAP):
                return outcomes[:OUTCOME_CAP + 1], others[:CONCEPT_CAP + 1]
            limit *= 4


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _predict_delta(action_direction: str, edge_relation: str, magnitude: float) -> float:
    """
    Compute a predicted numeric delta for an outcome node.

    Positive delta = increase, negative = decrease.
    """
    direction_sign = {"raises": +1.0, "lowers": -1.0, "stabilizes": 0.0, "optimizes": +0.8}.get(
        action_direction, 0.0
    )
    edge_sign = {"raises": +1.0, "lowers": -1.0, "stabilizes": 0.0, "optimizes": +0.8}.get(
        edge_relation, +1.0
    )
    delta = direction_sign * edge_sign * magnitude
    # Four digits after the point, or four significant digits when that hides the change (#1464). -0.0 becomes 0.0.
    return round(delta, 4) or float(f"{delta:.4g}") + 0.0
