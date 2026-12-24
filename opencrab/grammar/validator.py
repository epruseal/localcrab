"""
MetaOntology grammar validator.

All node and edge validation goes through this module. It is the single
source of truth for what constitutes a valid ontology operation.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from opencrab.grammar.manifest import META_EDGES, SPACES

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal lookup tables (built once at import time)
# ---------------------------------------------------------------------------

_SPACE_NODE_TYPES: dict[str, set[str]] = {
    space_id: set(spec["node_types"]) for space_id, spec in SPACES.items()
}

# Property "type" names -> Python type(s), sourced from the actual values used
# across opencrab/schemas/types/*.yaml ("string", "int", "float" — no others
# exist today). "float" also accepts plain ints (5 is a valid float). bool is
# a subclass of int in Python, so it is excluded explicitly below rather than
# relying on isinstance() alone.
_PROPERTY_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "int": int,
    "float": (int, float),
}


def _message_token(value: Any) -> str:
    if type(value) is str:
        return value
    try:
        text = str(value)
    except Exception:
        return "<unprintable>"
    return text if type(text) is str else "<unprintable>"


def _safe_reason_token(value: Any) -> str:
    return re.sub(r"[\x00-\x1f\x7f\x85  ]", "?", _message_token(value))[:80]


def _value_matches_type(value: Any, type_name: str) -> bool:
    """True if *value* satisfies declared *type_name*, else False.

    A *type_name* absent from ``_PROPERTY_TYPE_MAP`` (i.e. unknown to this
    validator) always matches — failing closed on an unrecognised type would
    break ingestion for any schema using it, so unknown types are left
    unenforced rather than rejected.
    """
    py_type = _PROPERTY_TYPE_MAP.get(type_name)
    if py_type is None:
        logger.warning(
            "Property type '%s' is not validated -- add it to "
            "_PROPERTY_TYPE_MAP or remove the declaration.",
            type_name,
        )
        return True
    if isinstance(value, bool) and py_type is not bool:
        return False
    return isinstance(value, py_type)

def _is_nullable(spec: dict[str, Any]) -> bool:
    """True if a property spec allows an explicit ``None`` value.

    ``required`` decides whether the KEY must be present. ``nullable`` decides
    whether the VALUE may be ``None``. When a spec does not declare
    ``nullable`` it is derived as ``not required``. An explicit declaration
    always wins over that derivation: the hand-written schemas in
    opencrab/schemas/types/ declare it on every property, mostly as that
    pairing but also as ``required: false, nullable: false`` (an enum field
    with a ``default``). The schemas that pack_registry generates omit the
    key and rely on the derivation.
    So the derivation changes no schema's declared meaning (#49, #106).
    """
    return bool(spec.get("nullable", not spec.get("required", False)))


# Map (from_space, to_space) -> set[relation]
_EDGE_RELATION_MAP: dict[tuple[str, str], set[str]] = {}
for _edge in META_EDGES:
    _key = (_edge["from_space"], _edge["to_space"])
    _EDGE_RELATION_MAP[_key] = set(_edge["relations"])


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


class GrammarValidationError(ValueError):
    """A node grammar rejection with safe summary fields."""

    def __init__(self, message: str, *, reason: tuple[str, str, str, str]) -> None:
        super().__init__(message)
        self.reason = reason


def property_refusal(reason: tuple[str, str, str, str]) -> str:
    """The refusal of a property without its value. The error message quotes the value (#613)."""
    _, field, expected, actual = reason
    return f"property '{field}' does not match the node type schema: expected {expected}, got {actual}"


@dataclass
class ValidationResult:
    """Outcome of a grammar validation check."""

    valid: bool
    error: str | None = None
    reason: tuple[str, str, str, str] | None = None

    def short_error(self) -> str:
        """The first sentence of the error, without the list of the allowed values or a property value."""
        if self.reason is not None and self.reason[0] == "property":
            return property_refusal(self.reason)
        return (self.error or "Validation failed").split(". ")[0].rstrip(".")[:200]

    def raise_if_invalid(self) -> None:
        if not self.valid:
            raise ValueError(self.error or "Validation failed")

    def raise_node_grammar_error(self) -> None:
        if not self.valid:
            if self.reason is None:
                raise ValueError(self.error or "Validation failed")
            raise GrammarValidationError(self.error or "Validation failed", reason=self.reason)

    def __bool__(self) -> bool:
        return self.valid


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_node(
    space_id: str, node_type: str, properties: dict[str, Any] | None = None
) -> ValidationResult:
    """
    Check that *node_type* is a valid type within *space_id*.

    A type that an installed schema pack declares is valid in its own space
    (#1088). When *properties* is given, the same schema read also checks them.

    Parameters
    ----------
    space_id:
        One of the canonical space identifiers (e.g. "subject", "resource").
    node_type:
        The type label for the node (e.g. "User", "Document").

    Returns
    -------
    ValidationResult
        ``.valid`` is True when the combination is allowed.
    """
    if space_id not in _SPACE_NODE_TYPES:
        known = ", ".join(sorted(_SPACE_NODE_TYPES))
        return ValidationResult(
            valid=False,
            error=f"Unknown space '{space_id}'. Known spaces: {known}.",
            reason=("node", "space", "known", _safe_reason_token(type(space_id).__name__)),
        )

    from opencrab.schemas.loader import installed_schema, installed_types, load_type_schema

    known_type = node_type in _SPACE_NODE_TYPES[space_id]
    schema = None if known_type else installed_schema(node_type)
    if not known_type and (schema is None or schema["space"] != space_id):
        allowed = ", ".join(sorted(_SPACE_NODE_TYPES[space_id] | set(installed_types(space_id))))
        return ValidationResult(
            valid=False,
            error=(
                f"Node type '{node_type}' is not valid in space '{space_id}'. "
                f"Allowed types: {allowed}."
            ),
            reason=("node", "node_type", "allowed", _safe_reason_token(type(node_type).__name__)),
        )
    if properties is None:
        return ValidationResult(valid=True)
    return _check_properties(schema or load_type_schema(node_type), properties)


def validate_edge(from_space: str, to_space: str, relation: str) -> ValidationResult:
    """
    Check that *relation* is a valid meta-edge from *from_space* to *to_space*.

    Parameters
    ----------
    from_space:
        Source space identifier.
    to_space:
        Target space identifier.
    relation:
        Relation label (e.g. "owns", "supports").

    Returns
    -------
    ValidationResult
    """
    if from_space not in _SPACE_NODE_TYPES:
        return ValidationResult(
            valid=False,
            error=f"Unknown source space '{from_space}'.",
        )

    if to_space not in _SPACE_NODE_TYPES:
        return ValidationResult(
            valid=False,
            error=f"Unknown target space '{to_space}'.",
        )

    key = (from_space, to_space)
    if key not in _EDGE_RELATION_MAP:
        return ValidationResult(
            valid=False,
            error=(
                f"No meta-edge defined from space '{from_space}' to space '{to_space}'. "
                "Check grammar/manifest.py for valid space pairs."
            ),
        )

    allowed = _EDGE_RELATION_MAP[key]
    if relation not in allowed:
        return ValidationResult(
            valid=False,
            error=(
                f"Relation '{relation}' is not valid from '{from_space}' to '{to_space}'. "
                f"Allowed relations: {', '.join(sorted(allowed))}."
            ),
        )

    return ValidationResult(valid=True)


def get_allowed_relations(from_space: str, to_space: str) -> list[str]:
    """
    Return the list of valid relation labels between two spaces.

    Returns an empty list if no meta-edge exists between those spaces.
    """
    key = (from_space, to_space)
    return sorted(_EDGE_RELATION_MAP.get(key, set()))


def validate_metadata_layer(layer: str, attribute: str) -> ValidationResult:
    """
    Validate that *attribute* belongs to *layer* in ACTIVE_METADATA_LAYERS.
    """
    from opencrab.grammar.manifest import ACTIVE_METADATA_LAYERS

    if layer not in ACTIVE_METADATA_LAYERS:
        known = ", ".join(sorted(ACTIVE_METADATA_LAYERS))
        return ValidationResult(
            valid=False,
            error=f"Unknown metadata layer '{layer}'. Known layers: {known}.",
        )

    allowed = ACTIVE_METADATA_LAYERS[layer]
    if attribute not in allowed:
        return ValidationResult(
            valid=False,
            error=(
                f"Attribute '{attribute}' not in layer '{layer}'. "
                f"Allowed: {', '.join(allowed)}."
            ),
        )

    return ValidationResult(valid=True)


def validate_node_properties(node_type: str, properties: dict[str, Any]) -> ValidationResult:
    """
    Validate node properties against the Type Schema Registry.

    If no schema exists for the node_type, the check always passes
    (schema is optional — not all types need a registered schema).

    Per property the checks are: ``required`` (the key must be present unless
    the spec has a ``default``), ``nullable`` (an explicit ``None`` is
    rejected unless the spec allows it, see ``_is_nullable``), ``enum`` and
    ``type`` (both skipped for a permitted ``None``). Errors keep their
    historical order: missing keys in schema order, then null and enum errors
    in input order, then type errors in input order.

    Parameters
    ----------
    node_type:
        The node type label (e.g. "User", "Document").
    properties:
        The property dict to validate.

    Returns
    -------
    ValidationResult
    """
    from opencrab.schemas.loader import load_type_schema

    return _check_properties(load_type_schema(node_type), properties)


def _check_properties(schema: dict[str, Any] | None, properties: dict[str, Any]) -> ValidationResult:
    if schema is None:
        return ValidationResult(valid=True)

    schema_props: dict[str, Any] = schema.get("properties", {})
    errors: list[str] = []
    reason: tuple[str, str, str, str] | None = None

    # Required field check: key presence only. An explicit None is judged by
    # the nullable check below, not here.
    for field, spec in schema_props.items():
        if spec.get("required", False) and "default" not in spec:
            if field not in properties:
                errors.append(f"Required field '{_message_token(field)}' is missing.")
                reason = reason or ("property", _safe_reason_token(field), "required", "missing")

    # Null and enum value check. An explicit None on a non-nullable field is
    # exactly one error for that field; the enum and type checks below do not
    # add to it. A None on a nullable field skips both checks (#49, #106).
    for field, value in properties.items():
        if field in schema_props:
            spec = schema_props[field]
            if value is None:
                if not _is_nullable(spec):
                    errors.append(
                        f"Field '{_message_token(field)}' must not be null "
                        "(schema declares nullable: false)."
                    )
                    reason = reason or ("property", _safe_reason_token(field), "non-null", "NoneType")
                continue
            allowed = spec.get("enum")
            if allowed is not None and value not in allowed:
                errors.append(
                    f"Field '{_message_token(field)}' must be one of {allowed}, got '{value}'."
                )
                reason = reason or (
                    "property", _safe_reason_token(field), "enum", _safe_reason_token(type(value).__name__),
                )

    # Type check
    for field, value in properties.items():
        if field in schema_props:
            spec = schema_props[field]
            declared_type = spec.get("type")
            if (
                declared_type is not None
                and value is not None
                and not _value_matches_type(value, declared_type)
            ):
                errors.append(
                    f"Field '{_message_token(field)}' must be of type '{_message_token(declared_type)}', "
                    f"got {type(value).__name__} ({value!r})."
                )
                reason = reason or (
                    "property",
                    _safe_reason_token(field),
                    _safe_reason_token(declared_type),
                    _safe_reason_token(type(value).__name__),
                )

    if errors:
        return ValidationResult(valid=False, error="; ".join(errors), reason=reason)
    return ValidationResult(valid=True)


def describe_grammar(space: str | None = None, relation: str | None = None) -> dict[str, Any]:
    """Return the full grammar, or the meanings for a space, a relation, or both.

    The full grammar carries names and structure only, because the meanings
    make it several times longer. MCP, REST, and the CLI all answer from here.
    """
    if space is not None or relation is not None:
        from opencrab.grammar.meanings import describe_meanings

        return describe_meanings(space, relation)

    from opencrab.grammar.manifest import (
        ACTIVE_METADATA_LAYERS,
        GRAMMAR_VERSION,
        IMPACT_CATEGORIES,
        SPACES,
    )
    from opencrab.schemas.loader import installed_types

    installed = installed_types()
    return {
        "version": GRAMMAR_VERSION,
        "spaces": SPACES,
        "meta_edges": META_EDGES,
        "impact_categories": IMPACT_CATEGORIES,
        "active_metadata_layers": ACTIVE_METADATA_LAYERS,
        **({"installed_types": installed} if installed else {}),
    }
