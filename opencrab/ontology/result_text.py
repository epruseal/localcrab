"""The text that a query result shows for a node (#1068).

The search legs carry the text that the indexes hold: id fragments, names of
properties, the pack, the owner. The ranking, the fold and the source proof use
that text. ``HybridQuery.query`` replaces it here after all of them are done.
A result that only source rows found keeps its text and its proof.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from opencrab.common.pack_tags import RETIRED_KEYS
from opencrab.ontology.bm25 import _TEXT_FIELDS
from opencrab.pack.fork_remap import OWNER_KEYS, REMAP_SEP

# The result has these outside ``text``, or a reader does not need them.
_STRUCTURE_KEYS = frozenset(
    {"id", "node_id", "node_type", "space", "space_id", "pack_id", "degree", *OWNER_KEYS}
) | RETIRED_KEYS
# The metadata that ``OntologyBuilder`` writes with the vector of a node. ``space`` is
# absent on an old row.
_NODE_VECTOR_KEYS = frozenset({"pack_id", "source", "node_id", "space"})
# A long value that is part of a text above it is not shown again. A shorter one can
# be in that text by chance, so only an equal text hides it.
_REPEAT_MIN_CHARS = 40


@dataclass
class ResultParts:
    """What the legs found for one result, before a merge joins the texts."""

    # Stored source bodies with their proofs, in leg order.
    bodies: list[tuple[str, dict[str, str] | None]] = field(default_factory=list)
    from_node: bool = False
    props: dict[str, Any] | None = None


@dataclass(frozen=True)
class ShownText:
    text: str
    proof: dict[str, str] | None
    # The node could not be read, so ``text`` does not have its content.
    incomplete: bool
    # ``text`` is cut in the node part, and ``ontology_get_node`` can read the node.
    node_has_rest: bool


def is_node_document(row_id: Any, metadata: Mapping[str, Any]) -> bool:
    """True when a vector row holds the index text of a node, not a source body.

    The metadata has the keys that the vector of a node has, and no other. The id at
    the start of the text is no sign: a fork copies the text with the old id, and a
    source body can start with its own id.

    Known limit: a chunk of a pack file has the same keys when it has no
    ``document_id`` and its metadata has only its own id as ``node_id``. The caller
    asks this only when the source proof cannot be read.
    """
    return (
        isinstance(row_id, str)
        and metadata.get("node_id") == row_id
        and "source" in metadata
        and _NODE_VECTOR_KEYS.issuperset(metadata)
    )


def _value_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, default=str)


def _node_pieces(
    node_id: str, props: dict[str, Any], metadata: dict[str, Any], bodies: list[str]
) -> list[str]:
    """The body values, then the other properties that ``metadata`` does not have."""
    pieces: list[str] = []
    seen = [body.strip() for body in bodies]

    def repeats(text: str) -> bool:
        return len(text) >= _REPEAT_MIN_CHARS and any(text in earlier for earlier in seen)

    for name in _TEXT_FIELDS:
        text = _value_text(props[name]) if isinstance(props.get(name), str) else ""
        # The pack loader gives a node without a name its id as the name, and a fork
        # keeps that value.
        if text == node_id or node_id.startswith(text + REMAP_SEP):
            continue
        if text and text not in seen and not repeats(text):
            pieces = [p for p in pieces if len(p) < _REPEAT_MIN_CHARS or p not in text] + [text]
            seen.append(text)
    others = [
        name for name in props
        if name not in _STRUCTURE_KEYS and (name not in _TEXT_FIELDS or not isinstance(props[name], str))
    ]
    listed = [name for name in others if name not in metadata or metadata[name] != props[name]]
    # Such a result would have no text at all.
    if not pieces and not bodies:
        listed = others
    for name in listed:
        text = _value_text(props[name]) if props[name] is not None else ""
        # A short value says nothing without its name, so an equal one is not a repeat.
        if text and not repeats(text):
            seen.append(text)
            pieces.append(f"{name}: {text}")
    return pieces


def show(
    node_id: str,
    parts: ResultParts,
    metadata: dict[str, Any],
    read_node: Callable[[], dict[str, Any] | None],
    limit: int,
) -> ShownText:
    """Build the text of a result that a node leg found.

    ``read_node`` reads the node from the graph. ``limit`` is the length at which
    the response cuts a text. Source text stays first and unchanged. When it fills
    the limit, no node text follows it, so its proof still holds.
    """
    bodies: list[str] = []
    for body, _proof in parts.bodies:
        if not any(body in other for other in bodies):
            bodies = [other for other in bodies if other not in body] + [body]
    source_length = len("\n".join(bodies))
    pieces: list[str] = []
    incomplete = readable = False
    if source_length < limit:
        props = parts.props
        if props is None:
            props = read_node()
            readable = props is not None
            # The index text is all that is left of the node. It is not for a reader,
            # and it holds the id of the owner.
            incomplete = props is None and not bodies
        if props is not None:
            pieces = _node_pieces(node_id, props, metadata, bodies)
    text = "\n".join([*bodies, *pieces])
    proof = None
    if len(bodies) == 1 and not pieces:
        # A body inside this one does not count: the text is this body, and so is its proof.
        proofs = [proof for body, proof in parts.bodies if body == bodies[0] and proof is not None]
        if proofs and all(other == proofs[0] for other in proofs):
            proof = proofs[0]
    # The keyword index can have a node that the graph lost. When the node is there, the
    # tool gives its properties of now, also when the index is older.
    node_has_rest = bool(pieces) and len(text) > limit and (readable or read_node() is not None)
    return ShownText(text, proof, incomplete, node_has_rest)
