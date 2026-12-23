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

from opencrab.grammar.manifest import IMPACT_CATEGORIES, space_for_node_type
from opencrab.pack.write_gate import public_properties
from opencrab.stores._graph_protocol import GraphStoreExtended
from opencrab.stores.sql_store import SQLStore

logger = logging.getLogger(__name__)

# How many rows each response list shows. The engine reads one row more, so it can
# tell that rows are left out without counting them (#994, #995).
AFFECTED_NODE_CAP = 20
NEIGHBOUR_CAP = 50
OUTCOME_CAP = 20
CONCEPT_CAP = 10

_GRAPH_UNAVAILABLE = "graph store is unavailable"


def _graph_read_failed(what: str, exc: Exception) -> str:
    """The ``graph_error`` text of a failed read. The caller gets the type name only.
    The cause goes to the log (docs/observability-rules.md)."""
    logger.warning("%s failed: %s", what, exc)
    return f"graph read failed ({type(exc).__name__})"


@dataclass
class ImpactResult:
    """Structured result of an impact analysis.

    ``to_dict`` leaves the last three fields out when they say nothing, so a
    complete result has the same keys as before (#994)."""

    node_id: str
    change_type: str
    space: str | None
    node_type: str | None
    triggered: list[dict[str, Any]] = field(default_factory=list)
    affected_nodes: list[dict[str, Any]] = field(default_factory=list)
    affected_spaces: list[str] = field(default_factory=list)
    summary: str = ""
    affected_nodes_truncated: bool = False
    affected_spaces_truncated: bool = False
    graph_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        body = {
            "node_id": self.node_id,
            "change_type": self.change_type,
            "space": self.space,
            "node_type": self.node_type,
            "triggered_impacts": self.triggered,
            "affected_nodes": self.affected_nodes,
            "affected_spaces": self.affected_spaces,
            "summary": self.summary,
        }
        for name in ("affected_nodes_truncated", "affected_spaces_truncated", "graph_error"):
            if getattr(self, name):
                body[name] = getattr(self, name)
        return body

    def public_dict(self) -> dict[str, Any]:
        """The response of a read. ``to_dict`` is the stored record and keeps the owner (#1068)."""
        nodes = [{**n, "properties": public_properties(n.get("properties") or {})} for n in self.affected_nodes]
        return {**self.to_dict(), "affected_nodes": nodes}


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


class _LeverOutOfScopeError(Exception):
    """Internal control-flow signal: the lever is outside the read scope.

    Raised and caught inside ``lever_simulate`` only. Its whole job is to
    reach the same empty-result state an unknown lever_id reaches, without a
    parallel branch that could later be given different behaviour.
    """


class ImpactEngine:
    """Analyses the blast radius of ontology changes."""

    def __init__(self, graph: GraphStoreExtended, sql: SQLStore) -> None:
        self._graph = graph
        self._sql = sql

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
            Nature of the change (create, update, delete, permission_change, etc.).
        depth:
            Graph traversal depth for finding affected neighbours.
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope. The anchor is
            resolved WITHIN it and the traversal is bounded BY it.

            An anchor outside the scope produces the same response a node
            that does not exist produces, apart from the node_id echoed
            back -- the caller's own input, which tells them nothing they
            did not supply (#143 invariant 7). That
            falls out of the two lookups rather than from a special branch:
            ``get_node_by_id_scoped`` returns None for both, and
            ``find_neighbors`` returns [] for both (its anchor must pass the
            same pack filter). A dedicated "not permitted" branch would be a
            second code path free to drift from the "not found" one -- and
            drift here is exactly how existence leaks back in.

        Returns
        -------
        ImpactResult
            ``affected_nodes`` holds at most ``AFFECTED_NODE_CAP`` neighbours.
            ``affected_spaces`` and the triggered categories come from the first
            ``NEIGHBOUR_CAP`` neighbours, so a space can come from a neighbour that is
            not listed. The ``*_truncated`` fields tell when more exist in the scope.
            ``graph_error`` tells that a read failed, so an empty list does not mean
            that there are no neighbours. An unreadable node sets none of them.
        """
        result = ImpactResult(
            node_id=node_id,
            change_type=change_type,
            space=None,
            node_type=None,
        )

        # --- Discover node space and type ---
        if self._graph.available:
            try:
                # #147: the scoped lookup, not get_node_by_id plus a Python
                # check afterwards. The pack predicate has to run in the
                # store query before its result limit is applied.
                node = self._graph.get_node_by_id_scoped(node_id, pack_ids)
                if node:
                    result.node_type = node.get("node_type")
                    result.space = (
                        node.get("space")
                        or space_for_node_type(result.node_type or "")
                    )
            except Exception as exc:
                result.graph_error = _graph_read_failed("Impact engine: node lookup", exc)
        else:
            result.graph_error = _GRAPH_UNAVAILABLE

        # --- Triggered impact categories ---
        triggered_ids: set[str] = set()

        # Baseline from space
        space_impacts = _SPACE_BASELINE_IMPACTS.get(result.space or "", [])
        triggered_ids.update(space_impacts)

        # Additional from change type
        change_impacts = _CHANGE_TYPE_IMPACTS.get(change_type, ["I1", "I2"])
        triggered_ids.update(change_impacts)

        # Always trigger I1 (data) for any change
        triggered_ids.add("I1")

        result.triggered = [
            cat for cat in IMPACT_CATEGORIES if cat["id"] in triggered_ids
        ]

        # --- Affected neighbouring nodes ---
        if self._graph.available:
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

        # --- Persist to SQL ---
        if self._sql.available:
            try:
                self._sql.save_impact(node_id, change_type, result.to_dict())
            except Exception as exc:
                logger.debug("Impact engine: SQL persist error: %s", exc)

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
            "raises", "lowers", "stabilizes", or "optimizes".
        magnitude:
            Numeric strength of the lever action (0.0–1.0 scale recommended).
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope. A lever
            outside it is treated as absent, producing the same empty
            outcome/concept lists an unknown lever_id produces.

            Relations are read through ``find_by_relations_scoped``,
            which constrains the anchor, the other endpoint AND the edge
            itself inside the query, ahead of ``LIMIT``. There is no Python
            post-filter here any more, and there cannot be a useful one:
            ``find_by_relations`` never returns edge properties, so a caller
            has no way to see that an edge belongs to a pack it may not
            read. Moving the whole rule into the store also removed the
            limit-then-filter recall loss the post-filter had.

        The result lists at most ``OUTCOME_CAP`` outcome relations and ``CONCEPT_CAP``
        concepts, in the order of relation and node id (#995).
        ``predicted_outcome_changes_truncated`` and ``affected_concepts_truncated`` are
        present and true when more exist in the scope. ``graph_error`` is present when
        the graph could not be read (#994).
        """
        valid_directions = {"raises", "lowers", "stabilizes", "optimizes"}
        if direction not in valid_directions:
            raise ValueError(
                f"Invalid direction '{direction}'. "
                f"Valid directions: {', '.join(sorted(valid_directions))}."
            )

        outcomes: list[dict[str, Any]] = []
        concepts: list[dict[str, Any]] = []
        notes: dict[str, Any] = {}

        if not self._graph.available:
            notes["graph_error"] = _GRAPH_UNAVAILABLE
        else:
            try:
                # #147: gate on the anchor first. An unreadable lever must
                # look exactly like an absent one, and an absent one reaches
                # the same empty lists by returning no relations.
                anchor = self._graph.get_node_by_id_scoped(lever_id, pack_ids)
                if anchor is None:
                    raise _LeverOutOfScopeError

                # Outcome 탐색: lever → (raises|lowers|stabilizes|optimizes) → outcome
                _lever_relations = ["raises", "lowers", "stabilizes", "optimizes"]
                rows = self._graph.find_by_relations_scoped(
                    lever_id, _lever_relations, pack_ids, "out", OUTCOME_CAP + 1
                )
                if len(rows) > OUTCOME_CAP:
                    notes["predicted_outcome_changes_truncated"] = True
                for r in rows[:OUTCOME_CAP]:
                    props = r.get("properties") or {}
                    rel = r.get("relation_type", "")
                    outcomes.append({
                        "node_id": props.get("id", "?"),
                        "node_type": r.get("node_type") or (r.get("labels") or ["Outcome"])[0],
                        "relation": rel,
                        "predicted_delta": _predict_delta(direction, rel, magnitude),
                    })

                # Concept 탐색: lever → affects → concept
                rows = self._graph.find_by_relations_scoped(
                    lever_id, ["affects"], pack_ids, "out", CONCEPT_CAP + 1
                )
                if len(rows) > CONCEPT_CAP:
                    notes["affected_concepts_truncated"] = True
                for r in rows[:CONCEPT_CAP]:
                    props = r.get("properties") or {}
                    concepts.append({
                        "node_id": props.get("id", "?"),
                        "node_type": r.get("node_type") or (r.get("labels") or ["Concept"])[0],
                    })
            except _LeverOutOfScopeError:
                # Not an error: the lever is not readable, so it has no
                # readable relations. Same state as an unknown lever_id.
                pass
            except Exception as exc:
                notes["graph_error"] = _graph_read_failed("Lever simulation: graph query", exc)

        sim_result: dict[str, Any] = {
            "lever_id": lever_id,
            "direction": direction,
            "magnitude": magnitude,
            "predicted_outcome_changes": outcomes,
            "affected_concepts": concepts,
            "impact_categories": ["I5", "I7"],
            "confidence": min(0.95, 0.5 + magnitude * 0.45),
            "note": (
                f"Lever '{lever_id}' moved in direction '{direction}' "
                f"with magnitude {magnitude:.2f}."
            ),
            **notes,
        }

        # Persist
        if self._sql.available:
            try:
                self._sql.save_simulation(lever_id, direction, magnitude, sim_result)
            except Exception as exc:
                logger.debug("Lever simulation SQL persist error: %s", exc)

        return sim_result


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
    return round(direction_sign * edge_sign * magnitude, 4)
