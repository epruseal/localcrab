"""Canonical graph identity and write-intent primitives.

This module deliberately contains no database code.  All graph backends use
the same byte representation before comparing rows or producing a receipt.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeAlias


class NodeIdentityConflict(RuntimeError):  # noqa: N818 - public domain exception name
    """A global node id is already used for another logical node."""


class StoredNodeDiffersError(NodeIdentityConflict):
    """The pack of this write already has the node, with other content (#1170).

    The message names what differs and has no value. ``node_conflict`` makes it.
    """


class EdgeIdentityConflict(RuntimeError):  # noqa: N818 - public domain exception name
    """A global edge key is already used for another logical edge."""


class GraphSchemaMigrationRequired(RuntimeError):  # noqa: N818 - public domain exception name
    """The graph database is legacy or cannot be classified safely."""


class GraphWriteUnavailable(RuntimeError):  # noqa: N818 - public domain exception name
    """The graph backend is not available for writes."""


class GraphReadCapabilityUnavailable(RuntimeError):  # noqa: N818 - public domain exception name
    """The backend has no qualified read capability."""


class GraphPropertyValidationError(ValueError):  # noqa: N818 - public domain exception name
    """A graph node/edge property or identity field fails this module's own
    shape/identity validation (reserved key, non-JSON value, empty identity
    field, a lone UTF-16 surrogate, and similar) -- see this module's
    docstring: "no database code", so every raise site in this module is the
    codebase's own data-shape check, never backend or wire-protocol text.
    This holds whether the checked value came straight from a caller or was
    read back from a backend for a digest/receipt comparison (this module
    does not distinguish the two, and its message never repeats the
    offending value).

    #168 (Fix G) narrows ``OntologyBuilder.add_node``/``add_edge``'s
    graph-write except-tuple to re-raise exactly this type (not bare
    ``ValueError``), so a validation failure keeps stopping the whole
    write and surfacing its own safe, fixed-string message -- the same
    contract ``opencrab/pack/load.py``'s ``except ValueError: skip`` and
    ``opencrab/mcp/tools/graph.py``'s ``except ValueError: valid=False``
    already depend on. An unrelated bare ``ValueError`` from a store or its
    driver is NOT this type, so it still falls through to the generic
    per-store failure path instead of being conflated with a validation
    rejection.

    ``names``는 예약된 이름이라 거부한 속성의 이름이다. 호출자가 지은 이름은 들어가지 않는다. 문장의 끝에 붙고
    적재 요약이 읽는다(#1168, #1169).
    """

    def __init__(self, *args: object, names: Iterable[str] = ()) -> None:
        self.names = tuple(names)
        if self.names:
            quoted = ", ".join(map(repr, self.names))
            args = (f"{args[0]} {quoted}: the graph writes it, so put your value under another name",)
        super().__init__(*args)


_NODE_TYPE_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def is_valid_node_type_label(value: Any) -> bool:
    """True iff ``value`` is a syntactically legal node-type label.

    A legal label is a non-empty string of letters, digits, and
    underscores, starting with a letter or underscore.
    ``lookup_node_type()`` (#162, codex review round 2) uses
    this to catch a truthy-but-malformed stored ``node_type`` (an int, or
    a string containing spaces or punctuation) before it reaches a caller
    that trusts the declared ``str | None`` contract -- such a value is a
    data-integrity fault, not a legitimate type, and must raise
    ``GraphReadCapabilityUnavailable`` rather than propagate as itself and
    later blow up as a raw ``TypeError``/``ValueError`` somewhere
    downstream (``OntologyBuilder.add_edge`` -> ``get_node``/
    ``upsert_edge``), which would surface to a REST caller as a
    misleading client-side error instead of the intended graph-unavailable
    receipt.
    """
    return isinstance(value, str) and bool(_NODE_TYPE_LABEL_RE.fullmatch(value))


class GraphMigrationFixtureOnlyError(RuntimeError):
    """Graph migration apply is restricted to disposable fixtures."""


class GraphMigrationConflict(RuntimeError):  # noqa: N818 - public domain exception name
    """A migration source, plan, target, or ledger identity no longer matches."""


class GraphPropertyCorruptionError(RuntimeError):  # noqa: N818 - public domain exception name
    """A stored graph node/edge ``properties`` column does not decode to a
    JSON object (#402): malformed JSON, a JSON array/scalar, duplicate
    object keys, NaN/Infinity, or any other shape ``parse_properties_object``
    rejects. Raised by single-identity graph reads (``get_node``/
    ``get_edge``/digests/upsert-time re-verification) instead of the old
    ``_as_dict``/``decode_properties`` silent ``{}`` collapse, which made a
    corrupted row indistinguishable from a legitimately empty one and let a
    damaged row silently pass pack-ownership checks (see
    ``opencrab/pack/write_gate.py``). Same message-safety rule as
    ``GraphPropertyValidationError``: never repeats the offending value or
    another pack's data in the message.
    """


class FrozenDict(Mapping[str, Any]):
    """Recursively immutable JSON object used by public graph receipts."""

    __slots__ = ("_items", "_data", "_hash")

    def __init__(self, values: Mapping[str, Any] | None = None) -> None:
        source = {} if values is None else dict(values)
        if any(not isinstance(key, str) for key in source):
            raise GraphPropertyValidationError("graph properties object keys must be strings")
        self._data = {key: freeze_json(value) for key, value in source.items()}
        self._items = tuple(sorted(self._data.items(), key=lambda item: item[0]))
        self._hash = hash(self._items)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        return self._hash

    def __repr__(self) -> str:
        return f"FrozenDict({dict(self._items)!r})"

    def to_dict(self) -> dict[str, Any]:
        return thaw_json(self)


FrozenValue: TypeAlias = None | bool | int | float | str | FrozenDict | tuple[Any, ...]


def freeze_json(value: Any) -> FrozenValue:
    """Copy and recursively freeze a JSON-compatible value."""
    _validate_json(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, FrozenDict):
        return value
    if isinstance(value, Mapping):
        return FrozenDict(value)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item) for item in value)
    raise GraphPropertyValidationError("graph properties must contain JSON values")


def thaw_json(value: Any) -> Any:
    """Return a recursive defensive copy suitable for a caller or JSON encoder."""
    if isinstance(value, FrozenDict) or isinstance(value, Mapping):
        return {str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    if isinstance(value, list):
        return [thaw_json(item) for item in value]
    return value


def _check_string(value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise GraphPropertyValidationError("graph identity fields must be non-empty strings")
    return value


def _validate_json(
    value: Any, *, _seen: set[int] | None = None, _allow_surrogates: bool = False,
) -> None:
    """Validate the intentionally narrow JSON value grammar.

    ``dict`` and ``list`` values can be cyclic in Python even though JSON
    cannot represent cycles.  Reject those graphs explicitly so an invalid
    caller value produces the same controlled validation error as every other
    unsupported value instead of recursing until the interpreter raises.
    """
    if value is None or isinstance(value, (bool, str, int)):
        if isinstance(value, str) and not _allow_surrogates:
            try:
                value.encode("utf-8")  # rejects lone surrogates
            except UnicodeError as exc:
                raise GraphPropertyValidationError("graph properties must not contain lone surrogate code points") from exc
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise GraphPropertyValidationError("graph properties must contain finite JSON values")
        return
    if isinstance(value, FrozenDict) or isinstance(value, Mapping) or isinstance(value, (list, tuple)):
        seen = _seen if _seen is not None else set()
        marker = id(value)
        if marker in seen:
            raise GraphPropertyValidationError("graph properties must not contain cycles")
        seen.add(marker)
        try:
            if isinstance(value, (list, tuple)):
                for item in value:
                    _validate_json(item, _seen=seen, _allow_surrogates=_allow_surrogates)
            else:
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise GraphPropertyValidationError("graph properties object keys must be strings")
                    try:
                        if not _allow_surrogates:
                            key.encode("utf-8")
                    except UnicodeError as exc:
                        raise GraphPropertyValidationError(
                            "graph properties object keys must not contain lone surrogate code points"
                        ) from exc
                    _validate_json(item, _seen=seen, _allow_surrogates=_allow_surrogates)
        finally:
            seen.remove(marker)
        return
    raise GraphPropertyValidationError("graph properties must contain JSON values")


def canonical_json_bytes(value: Any) -> bytes:
    """Return the stable UTF-8 JSON encoding used by graph digests."""
    _validate_json(value)
    return json.dumps(
        thaw_json(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


class PropertyDecodeDepthError(GraphPropertyValidationError):
    """JSON 디코더가 중첩 깊이를 처리하지 못했다."""


def parse_properties_object(
    value: Any, *, _classify_decode_depth: bool = False, _allow_surrogates: bool = False,
) -> dict[str, Any]:
    """Decode a stored graph-properties value without accepting duplicate keys.

    ``_classify_decode_depth``는 공유 원본 getter의 직접 디코더 오류만 분류한다.

    Only pack export accepts lone surrogates. It escapes them in the archive.

    SQLite returns JSON text while PostgreSQL and the native graph drivers
    may already return a mapping.  Provenance plans must observe the same
    object on every backend, so malformed JSON, non-objects, and duplicate
    object keys fail closed instead of being coerced to ``{}``.
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            value = bytes(value).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GraphPropertyValidationError("malformed graph properties") from exc
    if isinstance(value, Mapping):
        obj = thaw_json(value)
        _validate_json(obj, _allow_surrogates=_allow_surrogates)
        return obj
    if not isinstance(value, str) or not value:
        raise GraphPropertyValidationError("malformed graph properties")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, item in items:
            if key in out:
                raise GraphPropertyValidationError("duplicate graph property")
            out[key] = item
        return out

    try:
        parsed = json.loads(value, object_pairs_hook=pairs)
    except RecursionError as exc:
        if not _classify_decode_depth:
            raise
        raise PropertyDecodeDepthError("graph property JSON exceeds decoder depth") from exc
    except (TypeError, ValueError, UnicodeError) as exc:
        raise GraphPropertyValidationError("malformed graph properties") from exc
    if not isinstance(parsed, dict):
        raise GraphPropertyValidationError("malformed graph properties")
    _validate_json(parsed, _allow_surrogates=_allow_surrogates)
    return parsed


def normalize_node_properties(node_id: str, properties: dict[str, Any]) -> dict[str, Any]:
    node_id = _check_string(node_id)
    if not isinstance(properties, dict):
        raise GraphPropertyValidationError("malformed graph node properties")
    # ``node_id`` was historically copied into the JSON properties by graph
    # callers.  It is now the dedicated global key, but accepting an equal
    # legacy copy preserves those callers and does not create an ambiguity.
    # A disagreeing copy is still rejected before any database access.
    if "node_id" in properties and properties["node_id"] != node_id:
        raise GraphPropertyValidationError("reserved graph property", names=("node_id",))
    # #402 finding 1: a fresh write must never define this store's synthetic
    # decode-corruption marker key, or it would later collide with the
    # marker a read path synthesizes for a genuinely corrupted row. Safe to
    # add straight to this reserved set (unlike normalize_edge_properties'
    # reserved set, which stays a plain function-call check further down in
    # this module) because normalize_node_properties has exactly one caller
    # in the whole codebase, prepare_node(), and prepare_node() is called
    # only from write paths -- no read path (get_node, get_nodes_by_id)
    # calls either function, so this never changes how an already-stored
    # row -- old or new -- is read.
    reserved = {"node_type", "node_digest", "space_id", "property_decode_error"}
    if found := reserved.intersection(properties):
        raise GraphPropertyValidationError("reserved graph property", names=sorted(found))
    supplied = properties.get("id")
    if "id" in properties and supplied != node_id:
        raise GraphPropertyValidationError("reserved graph property", names=("id",))
    out = dict(properties)
    out["id"] = node_id
    _validate_json(out)
    return out


def normalize_space(space_id: Any, properties: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    if space_id is not None and (not isinstance(space_id, str) or not space_id):
        # Existing callers use None for absent space; all other values are
        # malformed rather than silently changing the digest.
        raise GraphPropertyValidationError("graph identity fields must be non-empty strings")
    prop_space = properties.get("space")
    if space_id is None:
        refused = prop_space is not None and not isinstance(prop_space, str)
    else:
        # #1169: the graph would keep the space of the node, and the document and the vector the other value.
        refused = "space" in properties and prop_space != space_id
    if refused:
        raise GraphPropertyValidationError("reserved graph property", names=("space",))
    effective = space_id if space_id is not None else (prop_space or None)
    out = dict(properties)
    if effective is None:
        out.pop("space", None)
    else:
        out["space"] = effective
    return effective, out


def without_other_space(properties: Any, space_id: Any) -> Any:
    """저장된 행이나 파일의 속성을 다시 쓰기 전에, 노드의 공간과 다른 ``space``를 뺀 사본이다(#1169).

    클라이언트의 값은 ``normalize_space``가 거부한다. 이미 있는 행은 거부하면 잃으므로 그 값만 뺀다. 글도
    null도 아닌 값은 빼지 않는다. 그런 행은 전부터 거부한다.
    """
    if not space_id or not isinstance(properties, dict) or properties.get("space", space_id) == space_id:
        return properties
    if not isinstance(properties["space"], str | None):
        return properties
    return {key: value for key, value in properties.items() if key != "space"}


def canonical_node_digest(node_type: str, space_id: str | None, properties: dict[str, Any]) -> str:
    node_type = _check_string(node_type)
    if space_id is not None:
        _check_string(space_id)
    payload = {"node_type": node_type, "space_id": space_id, "properties": properties}
    return hashlib.sha256(b"opencrab.issue80.node.v1\0" + canonical_json_bytes(payload)).hexdigest()


def prepare_node(node_type: str, node_id: str, properties: dict[str, Any], space_id: str | None = None) -> tuple[str, dict[str, Any], str | None, str]:
    node_type = _check_string(node_type)
    node_id = _check_string(node_id)
    props = normalize_node_properties(node_id, properties)
    effective_space, props = normalize_space(space_id, props)
    digest = canonical_node_digest(node_type, effective_space, props)
    return node_type, props, effective_space, digest


_MAX_NAMES = 5
_MAX_NAME_CHARS = 60


def different_properties(stored: Mapping[str, Any], sent: Mapping[str, Any], names: Iterable[str]) -> str:
    """The names in ``names`` whose stored and sent values differ, as text without values (#1170).

    The bytes of the digest decide, so 1 and 1.0 differ. Each name has quotes, so an empty name
    or a name with a comma stays readable. A long list ends with the number of the names left
    out. The text is empty when nothing differs.
    """
    def encoded(properties: Mapping[str, Any], name: str) -> bytes | None:
        try:
            return canonical_json_bytes(properties[name]) if name in properties else None
        except (TypeError, ValueError):
            return b""  # A damaged stored value. No JSON value has these bytes.

    found = sorted(name for name in set(names) if encoded(stored, name) != encoded(sent, name))
    shown = [repr(name if len(name) <= _MAX_NAME_CHARS else name[:_MAX_NAME_CHARS] + "...") for name in found[:_MAX_NAMES]]
    more = f" and {len(found) - _MAX_NAMES} more" if len(found) > _MAX_NAMES else ""
    return ", ".join(shown) + more


def _label(value: Any) -> str:
    """A stored space or type for a message. A damaged value is not repeated."""
    if value is None:
        return "no space"
    return value if is_valid_node_type_label(value) and len(value) <= _MAX_NAME_CHARS else "(unreadable)"


def node_conflict(
    node_id: str, stored: tuple[str, str | None, Mapping[str, Any]], sent: tuple[str, str | None, Mapping[str, Any]],
) -> NodeIdentityConflict:
    """The refusal of a node write whose id is stored with other content (#1170).

    ``stored`` and ``sent`` are ``(node_type, space, properties)``. Only a node that has the
    pack id of the write gets the detail. For any other node the text stays fixed, so the
    answer tells nothing about a node of another pack.
    """
    (stored_type, stored_space, old), (sent_type, sent_space, new) = stored, sent
    if not new.get("pack_id") or old.get("pack_id") != new["pack_id"]:
        return NodeIdentityConflict(f"node identity conflict: {node_id}")
    parts = [f"{node_id}: this pack already has this node"]
    if (stored_type, stored_space) != (sent_type, sent_space):
        parts.append(f"it is stored as {_label(stored_space)}/{_label(stored_type)}")
    if names := different_properties(old, new, (old.keys() | new.keys()) - {"space"}):
        parts.append(f"these properties differ: {names}")
    parts.append("this item was not written. Use ontology_update_node to change editable properties.")
    return StoredNodeDiffersError("; ".join(parts))


def normalize_edge_properties(
    from_id: str, relation: str, to_id: str, properties: dict[str, Any] | None,
    *, reject_reserved_marker: bool = False,
) -> dict[str, Any]:
    from_id = _check_string(from_id)
    relation = _check_string(relation)
    to_id = _check_string(to_id)
    if properties is None:
        properties = {}
    if not isinstance(properties, dict):
        raise GraphPropertyValidationError("malformed graph edge properties")
    # #402 finding 1: unlike normalize_node_properties, this function is
    # also called from read/re-validation paths (get_edge, get_edge_digest,
    # and several digest-recompute/inventory helpers that re-normalize an
    # already-stored row's properties for comparison). Adding the marker
    # key straight to a reserved set here would turn reading an
    # already-stored, pre-fix row into a new failure instead of a
    # write-time rejection (proved by execution). So this check is opt-in,
    # passed True only from the small number of genuine write call sites
    # (upsert_edge, update_edge, the batch variants, and the migration
    # write paths); every read/re-validation call site leaves this at its
    # default False and is therefore provably unaffected.
    if reject_reserved_marker and "property_decode_error" in properties:
        raise GraphPropertyValidationError("reserved graph property", names=("property_decode_error",))
    out = dict(properties)
    for key, expected in (("from_id", from_id), ("relation", relation), ("to_id", to_id)):
        if key in out and out[key] != expected:
            raise GraphPropertyValidationError("reserved graph property", names=(key,))
        out[key] = expected
    for key in ("edge_key", "from_type", "to_type", "edge_digest"):
        if key in out:
            raise GraphPropertyValidationError("reserved graph property", names=(key,))
    if "pack_id" in out and out["pack_id"] is not None and (not isinstance(out["pack_id"], str) or not out["pack_id"]):
        raise GraphPropertyValidationError("malformed graph edge owner")
    _validate_json(out)
    return out


def canonical_edge_digest(from_id: str, relation: str, to_id: str, from_type: str, to_type: str, properties: dict[str, Any]) -> str:
    payload = {
        "from_id": _check_string(from_id), "relation": _check_string(relation), "to_id": _check_string(to_id),
        "from_type": _check_string(from_type), "to_type": _check_string(to_type), "properties": properties,
    }
    return hashlib.sha256(b"opencrab.issue80.edge.v1\0" + canonical_json_bytes(payload)).hexdigest()


def validate_digest(value: str, *, edge: bool = False) -> str:
    import re
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise GraphPropertyValidationError("malformed edge digest" if edge else "malformed node digest")
    return value


@dataclass(frozen=True)
class NodeWriteReceipt:
    operation: str
    node_id: str
    node_type: str
    space_id: str | None
    properties: dict[str, Any]
    digest: str

    def __post_init__(self) -> None:
        frozen = freeze_json(self.properties)
        if not isinstance(frozen, FrozenDict):
            raise GraphPropertyValidationError("graph receipt properties must be an object")
        object.__setattr__(self, "properties", frozen)


@dataclass(frozen=True)
class EdgeWriteReceipt:
    operation: str
    from_id: str
    relation: str
    to_id: str
    from_type: str
    to_type: str
    properties: dict[str, Any]
    digest: str

    def __post_init__(self) -> None:
        frozen = freeze_json(self.properties)
        if not isinstance(frozen, FrozenDict):
            raise GraphPropertyValidationError("graph receipt properties must be an object")
        object.__setattr__(self, "properties", frozen)


@dataclass(frozen=True)
class ProvenanceWriteReceipt:
    kind: str
    key: str | tuple[str, str, str]
    operation: str
    before_digest: str
    after_digest: str
    rowcount: int


@dataclass(frozen=True)
class ProvenanceBatchReceipt:
    target_fingerprint_before: str
    target_fingerprint_after: str
    records: tuple[ProvenanceWriteReceipt, ...]


@dataclass(frozen=True, order=True)
class LegacyNodeKey:
    node_type: str
    node_id: str


@dataclass(frozen=True)
class PropertyNormalizationIssue:
    record_kind: Literal["node", "edge"]
    source_key: str
    field: str
    raw_values: FrozenDict
    reason: str


@dataclass(frozen=True)
class LegacyNodeRow:
    key: LegacyNodeKey
    space_id: str | None
    pack_id: str | None
    raw_properties: bytes | FrozenValue
    normalized_properties: FrozenDict | None
    property_error: str | None
    normalization_issues: tuple[PropertyNormalizationIssue, ...]
    digest: str

    def __post_init__(self) -> None:
        raw = self.raw_properties
        object.__setattr__(self, "raw_properties", bytes(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else freeze_json(raw))
        if self.normalized_properties is not None:
            object.__setattr__(self, "normalized_properties", FrozenDict(self.normalized_properties))
        object.__setattr__(self, "normalization_issues", tuple(self.normalization_issues))


@dataclass(frozen=True)
class LegacyEdgeRow:
    from_key: LegacyNodeKey
    relation: str
    to_key: LegacyNodeKey
    raw_properties: bytes | FrozenValue
    normalized_properties: FrozenDict | None
    property_error: str | None
    normalization_issues: tuple[PropertyNormalizationIssue, ...]
    digest: str

    def __post_init__(self) -> None:
        raw = self.raw_properties
        object.__setattr__(self, "raw_properties", bytes(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else freeze_json(raw))
        if self.normalized_properties is not None:
            object.__setattr__(self, "normalized_properties", FrozenDict(self.normalized_properties))
        object.__setattr__(self, "normalization_issues", tuple(self.normalization_issues))


@dataclass(frozen=True)
class GraphInventory:
    schema_state: Literal["fresh", "legacy", "target", "partial"]
    nodes: tuple[LegacyNodeRow, ...]
    edges: tuple[LegacyEdgeRow, ...]
    normalization_issues: tuple[PropertyNormalizationIssue, ...]
    source_fingerprint: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", tuple(self.nodes))
        object.__setattr__(self, "edges", tuple(self.edges))
        object.__setattr__(self, "normalization_issues", tuple(self.normalization_issues))


@dataclass(frozen=True)
class ExplicitRename:
    source: LegacyNodeKey
    source_digest: str
    target_node_id: str
    target_node_type: str
    target_space_id: str | None
    target_pack_id: str | None


@dataclass(frozen=True)
class ExplicitMerge:
    sources: tuple[tuple[LegacyNodeKey, str], ...]
    target_node_id: str
    target_node_type: str
    target_space_id: str | None
    target_pack_id: str | None

    def __post_init__(self) -> None:
        if isinstance(self.sources, (list, tuple)):
            object.__setattr__(self, "sources", tuple(self.sources))


@dataclass(frozen=True)
class PropertyResolution:
    source: LegacyNodeKey
    source_property: str
    source_value: FrozenValue
    target_property: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_value", freeze_json(self.source_value))


@dataclass(frozen=True)
class MigrationPlanPayload:
    source_fingerprint: str
    mapping_fingerprint: str
    canonical_mappings: tuple[FrozenDict, ...]
    planned_target_node_fingerprint: str
    planned_target_edge_fingerprint: str
    collision_results: tuple[FrozenDict, ...]
    dedup_results: tuple[FrozenDict, ...]
    edge_loss: int
    property_loss: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "canonical_mappings", tuple(FrozenDict(item) for item in self.canonical_mappings))
        object.__setattr__(self, "collision_results", tuple(FrozenDict(item) for item in self.collision_results))
        object.__setattr__(self, "dedup_results", tuple(FrozenDict(item) for item in self.dedup_results))


@dataclass(frozen=True)
class DryRunMigrationRequest:
    expected_source_fingerprint: str
    mappings: tuple[ExplicitRename | ExplicitMerge, ...]
    property_resolutions: tuple[PropertyResolution, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.mappings, (list, tuple)):
            object.__setattr__(self, "mappings", tuple(self.mappings))
        if isinstance(self.property_resolutions, (list, tuple)):
            object.__setattr__(self, "property_resolutions", tuple(self.property_resolutions))


@dataclass(frozen=True)
class ApplyMigrationRequest:
    request_id: str
    expected_source_fingerprint: str
    plan_bytes: bytes
    plan_sha256: str
    backup_path: Path
    backup_sha256: str

    def __post_init__(self) -> None:
        if isinstance(self.plan_bytes, (bytes, bytearray, memoryview)):
            object.__setattr__(self, "plan_bytes", bytes(self.plan_bytes))


MigrationRequest = DryRunMigrationRequest | ApplyMigrationRequest


@dataclass(frozen=True)
class MigrationReceiptPayload:
    request_id: str | None
    phase: Literal["dry_run", "apply"]
    request_digest: str
    source_fingerprint: str
    mapping_fingerprint: str
    plan_sha256: str
    target_fingerprint_before: str
    target_fingerprint_after: str
    mapping_result: tuple[FrozenDict, ...]
    edge_loss: int
    property_loss: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "mapping_result", tuple(FrozenDict(item) for item in self.mapping_result))


@dataclass(frozen=True)
class MigrationReceipt:
    request_id: str | None
    phase: Literal["dry_run", "apply"]
    request_digest: str
    source_fingerprint: str
    mapping_fingerprint: str
    plan_sha256: str
    plan_bytes: bytes
    target_fingerprint_before: str
    target_fingerprint_after: str
    mapping_result: tuple[FrozenDict, ...]
    edge_loss: int
    property_loss: int
    receipt_sha256: str
    canonical_bytes: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_bytes", bytes(self.plan_bytes))
        object.__setattr__(self, "canonical_bytes", bytes(self.canonical_bytes))
        object.__setattr__(self, "mapping_result", tuple(freeze_json(item) for item in self.mapping_result))

    def to_canonical_payload(self) -> MigrationReceiptPayload:
        return MigrationReceiptPayload(
            request_id=self.request_id,
            phase=self.phase,
            request_digest=self.request_digest,
            source_fingerprint=self.source_fingerprint,
            mapping_fingerprint=self.mapping_fingerprint,
            plan_sha256=self.plan_sha256,
            target_fingerprint_before=self.target_fingerprint_before,
            target_fingerprint_after=self.target_fingerprint_after,
            mapping_result=self.mapping_result,
            edge_loss=self.edge_loss,
            property_loss=self.property_loss,
        )


def decode_raw_properties(value: Any, *, jsonb: bool = False) -> tuple[bytes | FrozenValue, FrozenDict | None, str | None]:
    """Decode one stored graph property value while retaining parse failures."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw: bytes | FrozenValue = bytes(value)
        try:
            parsed = parse_properties_object(raw)
        except ValueError:
            return raw, None, "malformed_json"
        return raw, FrozenDict(parsed), None
    if isinstance(value, str) and jsonb:
        # psycopg drivers decode JSONB before returning it: an object becomes a
        # mapping and an array becomes a list at the Python level already.  Any
        # string arriving here therefore never was a JSONB object/array as far
        # as the driver is concerned -- it is either a JSON string scalar the
        # column legitimately stored, or a corrupted column value that merely
        # happens to look like JSON.  Do not re-parse it to decide which: a
        # successful parse only proves the text is syntactically valid JSON, not
        # that this column ever held an object.  Report it as a non-object
        # scalar either way and let the caller reject it.
        return value, None, "jsonb_non_object_scalar"
    if isinstance(value, str):
        raw = value.encode("utf-8", errors="surrogatepass")
        try:
            parsed = parse_properties_object(value)
        except ValueError as exc:
            message = str(exc)
            if "duplicate" in message:
                return raw, None, "duplicate_object_key"
            return raw, None, "malformed_json"
        return raw, FrozenDict(parsed), None
    if isinstance(value, Mapping):
        try:
            frozen = freeze_json(value)
            return frozen, FrozenDict(value), None
        except ValueError:
            try:
                raw = freeze_json(dict(value))
            except ValueError:
                raw = repr(dict(value))
            return raw, None, "malformed_object"
    if isinstance(value, (list, tuple)):
        return freeze_json(value), None, "jsonb_non_object_array" if jsonb else "json_array"
    try:
        raw = freeze_json(value)
    except ValueError:
        raw = repr(value)
    return raw, None, "jsonb_non_object_scalar" if jsonb else "json_scalar"


def canonical_plan_bytes(plan: MigrationPlanPayload) -> bytes:
    """Encode a request-independent migration plan payload."""
    value = {
        "source_fingerprint": plan.source_fingerprint,
        "mapping_fingerprint": plan.mapping_fingerprint,
        "canonical_mappings": thaw_json(plan.canonical_mappings),
        "planned_target_node_fingerprint": plan.planned_target_node_fingerprint,
        "planned_target_edge_fingerprint": plan.planned_target_edge_fingerprint,
        "collision_results": thaw_json(plan.collision_results),
        "dedup_results": thaw_json(plan.dedup_results),
        "edge_loss": plan.edge_loss,
        "property_loss": plan.property_loss,
    }
    return canonical_json_bytes(value)


def plan_sha256(plan_bytes: bytes) -> str:
    return hashlib.sha256(b"opencrab.issue80.migration-plan.v1\0" + bytes(plan_bytes)).hexdigest()


def canonical_receipt_bytes(payload: MigrationReceiptPayload) -> bytes:
    value = {
        "request_id": payload.request_id,
        "phase": payload.phase,
        "request_digest": payload.request_digest,
        "source_fingerprint": payload.source_fingerprint,
        "mapping_fingerprint": payload.mapping_fingerprint,
        "plan_sha256": payload.plan_sha256,
        "target_fingerprint_before": payload.target_fingerprint_before,
        "target_fingerprint_after": payload.target_fingerprint_after,
        "mapping_result": thaw_json(payload.mapping_result),
        "edge_loss": payload.edge_loss,
        "property_loss": payload.property_loss,
    }
    return canonical_json_bytes(value)


def receipt_sha256(receipt_bytes: bytes) -> str:
    return hashlib.sha256(b"opencrab.issue80.migration-receipt.v1\0" + bytes(receipt_bytes)).hexdigest()
