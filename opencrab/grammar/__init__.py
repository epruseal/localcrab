"""MetaOntology grammar: manifest and validator."""

from opencrab.grammar.manifest import (
    ACTIVE_METADATA_LAYERS,
    IMPACT_CATEGORIES,
    META_EDGES,
    SPACES,
)
from opencrab.grammar.validator import (
    get_allowed_relations,
    validate_edge,
    validate_node,
)

__all__ = [
    "SPACES",
    "META_EDGES",
    "IMPACT_CATEGORIES",
    "ACTIVE_METADATA_LAYERS",
    "validate_node",
    "validate_edge",
    "get_allowed_relations",
]
