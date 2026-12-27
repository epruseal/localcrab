"""The text that a query result shows for a node (#1068).

The search legs carry the text that the indexes hold: id fragments, names of
properties, the pack, the owner. The ranking, the fold and the source proof use
that text. ``HybridQuery.query`` replaces it here after all of them are done.
The text, the metadata and the proofs come from the same source rows (#1357). For an evidence node
that no source row found, ``HybridQuery.query`` first adds the stored body (#1149), so a
result does not depend on the leg that found it. The dates of a node go to the metadata (#1295).
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from opencrab.common import provenance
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
# The properties with the body of a node that has no ``text`` (#1325), and the ones that only name a place.
_BODY_FIELDS = frozenset({"statement", "description", "summary", "content"})
_PLACE_FIELDS = frozenset({"source", "heading_path"})
# A fingerprint, with or without a name such as ``sha256:`` in front (#1116).
_DIGEST = re.compile(r"(?:[\w-]+:)?[0-9a-fA-F]{32,}")
# A calendar day, alone or with a time after it (#1295). A year or eight digits can be another number.
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?")
# How many source rows ``metadata.parts`` lists (#1357).
_PART_LIMIT = 5


def _place(whole: str, part: str) -> int:
    """Where ``whole`` first says ``part``, or -1 (#1357).

    A word or a number may not go on past the ends of ``part``: "up to 10" is not in "up to 100". The spaces
    around ``part`` say nothing.
    """
    part = part.strip()
    if not part:
        return 0
    start = whole.find(part)
    while start >= 0:
        end = start + len(part)
        if not (start and part[0].isalnum() and whole[start - 1].isalnum()) and not (
            end < len(whole) and part[-1].isalnum() and whole[end].isalnum()
        ):
            return start
        start = whole.find(part, start + 1)
    return -1


@dataclass
class ResultParts:
    """What the legs found for one result, before a merge joins the texts."""

    # Stored source bodies with their proofs, in leg order.
    bodies: list[tuple[str, dict[str, str] | None]] = field(default_factory=list)
    from_node: bool = False
    props: dict[str, Any] | None = None
    # (row id, body) -> the metadata of that row. Two legs can find one row, and two rows can have one body.
    rows: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    # What the hits of the node carry as their metadata, without the source rows.
    node_metadata: dict[str, Any] = field(default_factory=dict)
    node_type: str | None = None
    # The space of the node. A source row with the same id can have another one.
    space: str | None = None
    # The row id and the body of the first hit of the source word search (#1363).
    keyword_row: tuple[str, str] | None = None
    _shown: dict[tuple[int, bool], list[str]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def of_pack(self, pack_id: Any) -> bool:
        """False when a source row is of another pack. A row without a proof tells its pack in its metadata."""
        return (
            all(proof.get("pack_id") == pack_id for _body, proof in self.bodies if proof)
            and all(not row.get("pack_id") or row["pack_id"] == pack_id for row in self.rows.values())
        )

    def all_proven(self) -> bool:
        """True when the store proved each source row. Without that, nobody knows what the row tells."""
        return all(proof for _body, proof in self.bodies)

    def pieces(self, bodies: list[str]) -> list[str]:
        """What the text shows of ``bodies``. A join of source rows alone strips the outside spaces."""
        if self.from_node or len(bodies) < 2:
            return bodies
        return [bodies[0].lstrip(), *(body.rstrip() for body in bodies[1:])]

    def shown_bodies(self, limit: int, *, ranking: bool = False) -> list[str]:
        """The bodies that the result shows. A body inside another one is not shown again.

        The order is the one of the legs. When not all of them fit in ``limit``, the first hit of the
        source word search comes first (#1363), and only what the response shows before the cut hides a
        body. ``ranking`` keeps the text of the rerank server: any substring is a repeat there, and the
        order does not change. Nothing changes the bodies after the first call.
        """
        if (limit, ranking) not in self._shown:
            self._shown[limit, ranking] = self._bodies_for_ranking() if ranking else self._bodies_to_show(limit)
        return self._shown[limit, ranking]

    def _bodies_for_ranking(self) -> list[str]:
        bodies: list[str] = []
        for body, _proof in self.bodies:
            if not any(body in other for other in bodies):
                bodies = [other for other in bodies if other not in body] + [body]
        return bodies

    def _bodies_to_show(self, limit: int) -> list[str]:
        found = list(dict.fromkeys(body for body, _proof in self.bodies))
        sizes = [len(body.strip()) for body in found]
        # The bodies that say each body. Of two that differ only in the spaces around them, the first one stays.
        inside = {
            at: [other for other in range(len(found))
                 if (size < sizes[other] or (size == sizes[other] and other < at)) and _place(found[other], found[at]) >= 0]
            for at, size in enumerate(sizes)
        }
        order = [at for at in inside if not inside[at]]
        if self.cuts([found[at] for at in order], limit):
            order = list(inside)
            if self.keyword_row:
                hit = found.index(self.keyword_row[1])
                # A body that says the hit before the cut stands for it. No other one hides the longest of them.
                first = max((at for at in inside[hit] if _place(found[at], found[hit]) <= limit - sizes[hit]),
                            key=sizes.__getitem__, default=hit)
                order = [first, *(at for at in order if at != first)]
            position = 0
            while position < len(order):
                if self._shown_elsewhere(found, order, position, inside[order[position]], limit):
                    del order[position]
                    position = 0  # The bodies after it moved to the front.
                else:
                    position += 1
        return [found[at] for at in order]

    def _shown_elsewhere(self, found: list[str], order: list[int], position: int, others: list[int], limit: int) -> bool:
        """True when one of ``others`` shows a body before the cut, as far as its own ``position`` would."""
        if not (places := [place for place, at in enumerate(order) if at in others]):
            return False
        body, pieces = found[order[position]], self.pieces([found[at] for at in order])
        starts = [0, *itertools.accumulate(len(piece) + 1 for piece in pieces)]
        size = starts[position + 1] - starts[position]
        seen = min(len(body.strip()), limit - starts[position])
        return seen <= 0 or any(
            starts[place] - (size if place > position else 0) + _place(pieces[place], body) + seen <= limit for place in places
        )

    def cuts(self, bodies: list[str], limit: int) -> bool:
        return len("\n".join(self.pieces(bodies))) > limit

    def visible_bodies(self, limit: int) -> list[str]:
        """The bodies with a part before ``limit``, the length at which the response cuts the text."""
        bodies, start = self.shown_bodies(limit), 0
        out = []
        for body, piece in zip(bodies, self.pieces(bodies)):
            if piece and start < limit:
                out.append(body)
            start += len(piece) + 1
        return out

    def visible_rows(self, limit: int) -> list[tuple[str, dict[str, Any]]]:
        """The id and the metadata of each source row of the visible text, in its order.

        Rows can have one body. The row that the source word search found comes first where its body does.
        """
        rows = list(self.rows.items())
        if self.keyword_row and self.cuts(self.shown_bodies(limit), limit):
            rows.sort(key=lambda row: row[0] != self.keyword_row)
        return [(key, meta) for body in self.visible_bodies(limit) for (key, text), meta in rows if text == body]

    def visible_origins(self, limit: int) -> list[dict[str, Any] | None]:
        """Where each source row of the visible text came from."""
        return [provenance.read(meta, meta.get("pack_id"), key) for key, meta in self.visible_rows(limit)]

    def visible_metadata(self, original: dict[str, Any], limit: int) -> dict[str, Any]:
        """The metadata of the visible rows (#1357, #1362). ``original`` is the merge of all hits, for the ranking.

        A name has the value that every row gives. The node gives a value only for a name that no row tells,
        in the row itself or in its ``provenance`` with another value.
        The values that differ are in ``parts``, row by row. The provenance of the result comes later.
        """
        rows = self.visible_rows(limit)
        if not rows:
            return original
        shared = provenance.same([meta for _, meta in rows])
        told = {name for _, meta in rows for name, value in meta.items() if not provenance.is_empty(value)}
        node = self.node_metadata
        if not self.of_pack(node.get("pack_id") or original.get("pack_id")):
            node = {}
        origins = [provenance.stored(meta) for _, meta in rows]
        values = {
            name: value for name, value in node.items() if name not in told
            and all(provenance.is_empty(place := provenance.new_place(name, origin))
                    or provenance.equal(provenance.as_moved(name, value), place) for origin in origins)
        }
        values.update({name: value for name, value in shared.items()
                       if name not in values or not provenance.is_empty(value)})
        for name in ("pack_id", "node_id"):
            if name in original:
                values[name] = original[name]
        values.pop(provenance.KEY, None)
        out = {name: values[name] for name in original if name in values} | values
        if len(rows) > 1:
            elsewhere = _STRUCTURE_KEYS | {"source_id"} | shared.keys()
            out["parts"] = [
                {"source_id": key, **{
                    name: value for name, value in meta.items() if name not in elsewhere
                    # The page of a row can be in its origin only (#1092).
                    and (isinstance(value, (str, int, float, bool)) or (name == provenance.KEY and provenance.stored(meta)))
                }} for key, meta in rows[:_PART_LIMIT]
            ]
            out.pop("more_parts", None)
            if len(rows) > _PART_LIMIT:
                out["more_parts"] = True
        return out


@dataclass(frozen=True)
class ShownText:
    text: str
    proof: dict[str, str] | None
    # The node could not be read, so ``text`` does not have its content.
    incomplete: bool
    # ``text`` is cut in the node part, and ``ontology_get_node`` can read the node.
    node_has_rest: bool
    # The properties of the node, when they were read or a leg gave them.
    props: dict[str, Any] | None = None
    # The dates of the node that belong into the metadata of the result. ``text`` does not have them.
    dates: dict[str, str] = field(default_factory=dict)
    # The proofs of the source rows that ``text`` does not show whole, when it joins several (#1363).
    # None stands for a body without a proof: nothing tells where its rest is.
    cut_proofs: list[dict[str, str] | None] = field(default_factory=list)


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


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value.strip()) is not None


def _is_date(value: Any) -> bool:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def dates(props: Mapping[str, Any] | None) -> dict[str, str]:
    """The properties of a node that tell a day or a time, with the names of the pack (#1295).

    The value decides, because each pack has its own names. The body properties are not here:
    the text shows them without their names.
    """
    return {
        name: value for name, value in provenance.text_properties(props or {}).items()
        if name not in _STRUCTURE_KEYS and name not in _TEXT_FIELDS and name != provenance.KEY and _is_date(value)
    }


def missing_dates(
    metadata: Mapping[str, Any], parts: ResultParts, props: Mapping[str, Any] | None, limit: int,
) -> dict[str, str]:
    """The dates of the node for which ``metadata`` has no value.

    A source row of another pack can name the same node id, and the dates tell nothing about its text.
    """
    if props is None or not parts.of_pack(props.get("pack_id") or metadata.get("pack_id")):
        return {}
    # A date that differs between rows is absent from the common metadata.
    return {name: value for name, value in dates(props).items()
            if provenance.is_empty(metadata.get(name))
            and all(provenance.is_empty(row.get(name)) for _, row in parts.visible_rows(limit))}


def _value_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, default=str)


def _is_node_id(text: str, node_id: str) -> bool:
    """The pack loader gives a node without a name its id as the name, and a fork keeps that value."""
    return text == node_id or node_id.startswith(text + REMAP_SEP)


def _node_pieces(
    node_id: str, props: dict[str, Any], metadata: dict[str, Any], bodies: list[str], canonical: bool
) -> list[str]:
    """The body values, then the other properties that ``metadata`` does not have.

    A digest, and a document id that the ``canonical`` block has, say nothing to a reader (#1116).
    """
    source = props.get("source")
    pack_id = metadata.get("pack_id") or props.get("pack_id")
    if isinstance(source, str) and (source in provenance.WRITER_NAMES or source == pack_id):
        del props["source"]  # show passes a copy for display only.

    pieces: list[str] = []
    seen = [body.strip() for body in bodies]

    def repeats(text: str) -> bool:
        return len(text) >= _REPEAT_MIN_CHARS and any(text in earlier for earlier in seen)

    for name in _TEXT_FIELDS:
        text = _value_text(props[name]) if isinstance(props.get(name), str) else ""
        if _is_node_id(text, node_id) or _is_digest(text):
            continue
        if text and text not in seen and not repeats(text):
            pieces = [p for p in pieces if len(p) < _REPEAT_MIN_CHARS or p not in text] + [text]
            seen.append(text)
    others = [
        name for name in props
        if name not in _STRUCTURE_KEYS
        and (name not in _TEXT_FIELDS or not isinstance(props[name], str)
             or (_is_digest(props[name]) and props[name].strip() != node_id))
    ]
    listed = [name for name in others if name not in metadata or metadata[name] != props[name]]

    def lines(names: list[str]) -> list[str]:
        out: list[str] = []
        for name in names:
            text = _value_text(props[name]) if props[name] is not None else ""
            # A short value says nothing without its name, so an equal one is not a repeat.
            if text and not repeats(text):
                seen.append(text)
                out.append(f"{name}: {text}")
        return out

    def says_something(name: str) -> bool:
        return not (name == "document_id" and canonical) and not _is_digest(props[name])

    if pieces or bodies:
        return pieces + lines([name for name in listed if says_something(name)])
    # Such a result would have no text at all.
    return lines([name for name in others if says_something(name)]) or lines(others)


def fold_key(node_id: str, props: Mapping[str, Any]) -> str | None:
    """What a result shows of a node without a source body, or None when that does not identify it (#1325).

    It has each property with its name. The shown text is no key: it leaves out a value that is a part of
    another one, and the order of the properties decides which. The dates and the lines that the metadata of
    a result can hold are here, so the leg that found the node changes nothing. Two nodes with one name and
    some short values can be different things: a body property or a long text must be there.
    """
    shown = {
        name: text for name, value in provenance.text_properties(props).items()
        if name not in _STRUCTURE_KEYS and name != "document_id" and value is not None and not _is_digest(value)
        and (text := _value_text(value)) and not (name in _TEXT_FIELDS and _is_node_id(text, node_id))
    }
    if not any(
        name in _BODY_FIELDS or (name not in _PLACE_FIELDS and len(text) >= _REPEAT_MIN_CHARS and len(text.split()) > 1)
        for name, text in shown.items() if isinstance(props[name], str)
    ):
        return None
    return json.dumps(shown, ensure_ascii=False, sort_keys=True)


def origin(
    node_id: str, parts: ResultParts, props: dict[str, Any] | None, pack_id: Any, limit: int
) -> dict[str, Any] | None:
    """Where the shown text came from (#1092): the source rows of that text, then the node (#1149).

    The older names tell an origin only on a source row or an evidence node. On another
    node they can mean something else.
    """
    return provenance.with_node(parts.visible_origins(limit), node_origin(node_id, props, pack_id, parts.space))


def node_origin(
    node_id: str, props: dict[str, Any] | None, pack_id: Any, space: str | None = None
) -> dict[str, Any] | None:
    """The origin that a node gives. ``space`` is the space of the node when ``props`` does not have it."""
    if props is None:
        return None
    if (space or props.get("space")) == "evidence":
        return provenance.read(props, pack_id, node_id)
    return provenance.stored(props) or None


def show(
    node_id: str,
    parts: ResultParts,
    metadata: dict[str, Any],
    read_node: Callable[[], dict[str, Any] | None],
    limit: int,
    canonical: bool = False,
    *,
    ranking: bool = False,
) -> ShownText:
    """Build the text of a result from its source rows and its node.

    ``read_node`` reads the node from the graph. ``limit`` is the length at which
    the response cuts a text. ``canonical`` says that the response names the document
    of the node in its own block. The caller puts the ``dates`` of the answer into ``metadata``.
    Source text comes first. When it fills the limit, no node text follows it, so its proof still
    holds. ``ranking`` gives the text for the rerank server: the dates stay in it, and what the
    response needs for its rows does not change it.
    """
    bodies = parts.shown_bodies(limit, ranking=ranking)
    source_pieces = parts.pieces(bodies)
    source_length = len("\n".join(source_pieces))
    pieces: list[str] = []
    incomplete = readable = False
    props = parts.props
    if parts.from_node and source_length < limit and props is None:
        props = read_node()
        readable = props is not None
        # The index text is all that is left of the node. It is not for a reader,
        # and it holds the id of the owner.
        incomplete = props is None and not bodies
    if not ranking and props and not parts.of_pack(props.get("pack_id") or metadata.get("pack_id")):
        props = None
    told = {} if ranking else missing_dates(metadata, parts, props, limit)
    if source_length < limit and props is not None:
        known = metadata | told
        if not ranking:  # A value of another type, as True for 1, is not told yet.
            known = {name: value for name, value in known.items()
                     if name not in props or provenance.equal(value, props[name])}
        pieces = _node_pieces(node_id, dict(provenance.text_properties(props)), known, bodies, canonical)
    text = "\n".join([*source_pieces, *pieces])
    proof = None
    if len(bodies) == 1 and not pieces:
        # A body inside this one does not count: the text is this body, and so is its proof.
        proofs = [proof for body, proof in parts.bodies if body == bodies[0] and proof is not None]
        if proofs and all(other == proofs[0] for other in proofs):
            proof = proofs[0]
    # The keyword index can have a node that the graph lost. When the node is there, the
    # tool gives its properties of now, also when the index is older.
    node_has_rest = bool(pieces) and len(text) > limit and (readable or read_node() is not None)
    cut_proofs: list[dict[str, str] | None] = []
    if not ranking and proof is None and source_length > limit:
        end = -1
        for body, piece in zip(bodies, source_pieces):
            end += len(piece) + 1
            if end > limit:
                proofs = [evidence for other, evidence in parts.bodies if other == body and evidence]
                cut_proofs += [evidence for i, evidence in enumerate(proofs or [None]) if evidence not in proofs[:i]]
    return ShownText(text, proof, incomplete, node_has_rest, props, told, cut_proofs)
