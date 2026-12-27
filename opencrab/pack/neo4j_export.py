"""Export a graph store snapshot into OpenCrab Pack v1 JSONL.

The source is the SQLite or PostgreSQL graph. ``neo4j`` in the module, the
function and the ``neo4j/opencrab_ingest.jsonl`` path is a Pack v1 name that
readers of the ZIP depend on. No Neo4j server or driver takes part.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Canonical id/serialisation helpers live in opencrab.common.ids now; these
# aliases keep the historical module-private names (and their importers) working
# with byte-identical output.
from opencrab.common.ids import canonical_json as _stable_json
from opencrab.common.ids import stable_id as _sha_id
from opencrab.pack.write_gate import public_properties


def _clean_props(value: Any) -> dict[str, Any]:
    """Return ``value`` itself when it is a dict, else ``{}``."""
    return value if isinstance(value, dict) else {}


def _node_id(props: dict[str, Any]) -> str:
    for key in ("id", "node_id", "uuid"):
        value = props.get(key)
        if value:
            return str(value)
    return _sha_id("neo4j-node", props)


def _edge_id(payload: dict[str, Any]) -> str:
    props = _clean_props(payload.get("properties"))
    for key in ("id", "edge_id", "uuid"):
        value = props.get(key)
        if value:
            return str(value)
    return _sha_id("neo4j-edge", payload)


def _resolve_space(props: dict[str, Any]) -> str:
    return props.get("space") or props.get("ontology_space") or ""


def display_label(props: dict[str, Any], node_id: str) -> str:
    return props.get("label") or props.get("name") or props.get("title") or node_id


def evidence_refs(props: dict[str, Any]) -> list[Any]:
    return props.get("evidence_refs") or props.get("evidence_ids") or []


def _normalise_node(row: dict[str, Any]) -> dict[str, Any]:
    """Normalise an ``export_nodes_scoped`` row into OpenCrab Pack v1 shape."""
    props = _clean_props(row.get("props"))
    labels = list(row.get("labels") or [])
    node_id = _node_id(props)
    return {
        "kind": "node",
        "payload": {
            "id": node_id,
            "label": display_label(props, node_id),
            "space": _resolve_space(props),
            "node_type": props.get("node_type") or props.get("type") or (labels[0] if labels else ""),
            "labels": labels,
            "properties": public_properties(props),
            "evidence_refs": evidence_refs(props),
        },
    }


def _normalise_edge(row: dict[str, Any]) -> dict[str, Any]:
    """Normalise an ``export_edges_scoped`` row into OpenCrab Pack v1 shape."""
    source_props = _clean_props(row.get("source_props"))
    target_props = _clean_props(row.get("target_props"))
    rel_props = _clean_props(row.get("rel_props"))
    payload = {
        "from_id": _node_id(source_props),
        "to_id": _node_id(target_props),
        "from_space": _resolve_space(source_props),
        "to_space": _resolve_space(target_props),
        "relation": str(row.get("relation") or rel_props.get("relation") or "").lower(),
        "properties": rel_props,
        "confidence": rel_props.get("confidence"),
        "evidence_refs": evidence_refs(rel_props),
        "source_labels": row.get("source_labels") or [],
        "target_labels": row.get("target_labels") or [],
    }
    # The fallback id includes the original properties.
    payload["id"] = _edge_id(payload)
    payload["properties"] = public_properties(rel_props, edge=True)
    return {"kind": "edge", "payload": payload}


def _read_up_to(read: Any, pack_ids: list[str], limit: int | None) -> tuple[list[dict[str, Any]], bool]:
    """The rows and whether the limit left rows out.

    One more row than the limit tells it. A later count can differ, because
    another process can change the store between the two reads.
    """
    if limit is None or limit < 0:
        return read(pack_ids, sys.maxsize), False
    rows = read(pack_ids, limit + 1)
    return rows[:limit], len(rows) > limit


def export_neo4j_opencrab_ingest(
    graph: Any,
    output_path: str | Path,
    *,
    pack_id: str | None = None,
    node_limit: int | None = None,
    edge_limit: int | None = None,
    scope: frozenset[str],
) -> dict[str, Any]:
    """Export the stored graph into OpenCrab Pack v1 ingest JSONL.

    The output is meant to be stored at `neo4j/opencrab_ingest.jsonl` inside a
    pack.

    ``scope`` is REQUIRED (#147) -- the caller's readable pack set
    (``opencrab.pack.read_scope.read_scope``). With ``pack_id`` given, the
    export is narrowed to that one id via ``opencrab.pack.read_scope.narrow``
    (so a scope-less id behaves exactly like an unknown one -- an empty
    export, not an error that would confirm the id exists). Without a
    ``pack_id`` the export covers the caller's whole scope.

    Uses ``export_nodes_scoped``/``export_edges_scoped``, never
    ``export_nodes``/``export_edges``: the plain node export matches a node by
    ``pack_id``, ``source`` OR ``source_id``, and the plain edge export matches
    an edge by either endpoint's ``pack_id``/``source`` OR its own ``pack_id``.
    A caller can write ``source`` and ``source_id``, so the plain pair cannot
    decide what a caller is allowed to export (#147).

    Without a limit the export has every row (#1008). When a limit leaves rows
    out, the status also has ``truncated``, ``total_nodes``, ``total_edges``
    and ``edges_without_nodes``. The last value counts the edges that the file
    does not have because an endpoint is not in the file.
    """
    if not getattr(graph, "available", False):
        raise RuntimeError("Graph store is not available.")

    from opencrab.pack.read_scope import narrow

    if pack_id is not None:
        effective_pack_ids, _dropped = narrow(scope, [pack_id])
    else:
        effective_pack_ids = sorted(scope)

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    # export_nodes_scoped()/export_edges_scoped() return the same row shape
    # as export_nodes()/export_edges(), so the JSONL this produces stays
    # byte-identical in shape to the pre-#147 export -- only which rows are
    # eligible changes.
    node_rows, nodes_cut = _read_up_to(graph.export_nodes_scoped, effective_pack_ids, node_limit)
    edge_rows, edges_cut = _read_up_to(graph.export_edges_scoped, effective_pack_ids, edge_limit)

    truncated: dict[str, Any] = {}
    node_ids: set[str] | None = None
    if nodes_cut:
        node_ids = {_node_id(_clean_props(row.get("props"))) for row in node_rows}
    if nodes_cut or edges_cut:
        truncated = {"truncated": True, "total_nodes": graph.count_exported_nodes_scoped(effective_pack_ids),
                     "total_edges": graph.count_exported_edges_scoped(effective_pack_ids), "edges_without_nodes": 0}

    node_count = 0
    edge_count = 0
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        for row in node_rows:
            handle.write(_stable_json(_normalise_node(row)) + "\n")
            node_count += 1
        for row in edge_rows:
            edge = _normalise_edge(row)
            if node_ids is not None and not {edge["payload"]["from_id"], edge["payload"]["to_id"]} <= node_ids:
                truncated["edges_without_nodes"] += 1
                continue
            handle.write(_stable_json(edge) + "\n")
            edge_count += 1

    status = {
        "status": "ok",
        "pack_id": pack_id,
        "output": str(output),
        "nodes": node_count,
        "edges": edge_count,
        "exported_at": datetime.now(UTC).isoformat(),
        **truncated,
    }
    output.with_name("export_status.json").write_text(_stable_json(status) + "\n", encoding="utf-8")
    return status
