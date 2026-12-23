"""
MetaOntology OS — canonical grammar manifest.

This module is the single source of truth for all space definitions,
meta-edge relationship grammar, impact categories, and active metadata
layers.
"""

from typing import Any

# ---------------------------------------------------------------------------
# Grammar versioning
# ---------------------------------------------------------------------------

GRAMMAR_VERSION = "1.4.0"

# ---------------------------------------------------------------------------
# Spaces
# Each space has a description and the canonical node types it can contain.
# ---------------------------------------------------------------------------

SPACES: dict[str, dict[str, Any]] = {
    "subject": {
        "description": "Actors and agents that have intentions and permissions.",
        "node_types": ["User", "Team", "Org", "Agent"],
    },
    "resource": {
        "description": "Artifacts and tools that subjects act upon.",
        "node_types": ["Project", "Document", "File", "Dataset", "Tool", "API", "CrawlRun"],
    },
    "evidence": {
        "description": "Raw observations, logs, and empirical records.",
        "node_types": ["TextUnit", "LogEntry", "Evidence"],
    },
    "concept": {
        "description": "Abstract knowledge: entities, categories, and topics.",
        "node_types": ["Entity", "Concept", "Topic", "Class"],
    },
    "claim": {
        "description": "Assertions derived from evidence.",
        "node_types": ["Claim", "Covariate", "CollectionCompleteness"],
    },
    "community": {
        "description": "Clusters of related concepts or actors.",
        "node_types": ["Community", "CommunityReport"],
    },
    "outcome": {
        "description": "Measurable results, performance indicators, and risks.",
        "node_types": ["Outcome", "KPI", "Risk"],
    },
    "lever": {
        "description": "Control variables that influence outcomes.",
        "node_types": ["Lever"],
    },
    "policy": {
        "description": "Rules governing access, classification, and approval.",
        "node_types": ["Policy", "Sensitivity", "ApprovalRule"],
    },
}

# ---------------------------------------------------------------------------
# Meta-Edges
# Defines which relations are valid between spaces.
# ---------------------------------------------------------------------------

META_EDGES: list[dict[str, Any]] = [
    {
        "from_space": "subject",
        "to_space": "resource",
        "relations": ["owns", "member_of", "manages", "can_view", "can_edit", "can_execute", "can_approve"],
        "description": "Subjects hold permissions and roles over resources.",
    },
    {
        "from_space": "resource",
        "to_space": "evidence",
        "relations": ["contains", "derived_from", "logged_as"],
        "description": "Resources produce or reference evidence.",
    },
    {
        "from_space": "evidence",
        "to_space": "concept",
        "relations": ["mentions", "describes", "exemplifies"],
        "description": "Evidence surfaces conceptual knowledge.",
    },
    {
        "from_space": "evidence",
        "to_space": "claim",
        "relations": ["supports", "contradicts", "timestamps"],
        "description": "Evidence grounds or challenges claims.",
    },
    {
        "from_space": "claim",
        "to_space": "lever",
        "relations": ["parameterized_by"],
        "description": "주장은 Lever의 값을 판정이나 행동에 쓴다.",
    },
    {
        "from_space": "policy",
        "to_space": "lever",
        "relations": ["constrains"],
        "description": "정책은 Lever의 허용 범위를 정한다.",
    },
    {
        "from_space": "evidence",
        "to_space": "policy",
        "relations": ["contradicts"],
        "description": "증거는 정책을 반박한다.",
    },
    {
        "from_space": "concept",
        "to_space": "concept",
        "relations": ["related_to", "subclass_of", "part_of", "influences", "depends_on"],
        "description": "Inter-concept knowledge graph edges.",
    },
    {
        "from_space": "concept",
        "to_space": "outcome",
        "relations": ["contributes_to", "constrains", "predicts", "degrades", "can_derive_metric"],
        "description": "Concepts have causal or correlative links to outcomes.",
    },
    # Added for external ingestion paths: source documents (resource) reference concepts
    # via keyword-extraction (mentions) and structural schema edges (has_column).
    {
        "from_space": "resource",
        "to_space": "concept",
        "relations": ["mentions", "has_column"],
        "description": "Resources reference or structure conceptual knowledge.",
    },
    {
        "from_space": "lever",
        "to_space": "outcome",
        "relations": ["raises", "lowers", "stabilizes", "optimizes", "affects"],
        "description": "Levers directly control outcome values.",
    },
    {
        "from_space": "lever",
        "to_space": "concept",
        "relations": ["affects"],
        "description": "Levers influence conceptual state.",
    },
    {
        "from_space": "community",
        "to_space": "concept",
        "relations": ["clusters", "summarizes"],
        "description": "Communities aggregate conceptual structure.",
    },
    {
        "from_space": "policy",
        "to_space": "resource",
        "relations": ["protects", "classifies", "restricts"],
        "description": "Policies govern resource access and classification.",
    },
    {
        "from_space": "policy",
        "to_space": "subject",
        "relations": ["permits", "denies", "requires_approval"],
        "description": "Policies define what subjects are allowed to do.",
    },
    # Added for external ingestion paths
    {
        "from_space": "claim",
        "to_space": "outcome",
        "relations": ["supports"],
        "description": "Claims support or predict outcomes.",
    },
    {
        "from_space": "claim",
        "to_space": "policy",
        "relations": ["complies_with"],
        "description": "Claims assert compliance with policies.",
    },
    {
        "from_space": "community",
        "to_space": "evidence",
        "relations": ["evidenced_by"],
        "description": "Communities are grounded in evidence.",
    },
    {
        "from_space": "concept",
        "to_space": "claim",
        "relations": ["guided_by", "measured_by"],
        "description": "Concepts are guided by or measured against claims.",
    },
    {
        "from_space": "concept",
        "to_space": "community",
        "relations": ["serves"],
        "description": "Concepts serve communities.",
    },
    {
        "from_space": "concept",
        "to_space": "evidence",
        "relations": ["evidenced_by"],
        "description": "Concepts are grounded in evidence.",
    },
    {
        "from_space": "concept",
        "to_space": "lever",
        "relations": ["has_variant", "measured_by"],
        "description": "Concepts are realized as or measured by levers.",
    },
    {
        "from_space": "concept",
        "to_space": "resource",
        "relations": ["governs", "has_markup", "has_style", "measured_by"],
        "description": "Concepts reference, govern, or measure resource artifacts.",
    },
    {
        "from_space": "lever",
        "to_space": "evidence",
        "relations": ["evidenced_by"],
        "description": "Levers are grounded in evidence.",
    },
    {
        "from_space": "outcome",
        "to_space": "evidence",
        "relations": ["evidenced_by"],
        "description": "Outcomes are grounded in evidence.",
    },
    {
        "from_space": "policy",
        "to_space": "community",
        "relations": ["protects"],
        "description": "Policies protect communities.",
    },
    {
        "from_space": "policy",
        "to_space": "evidence",
        "relations": ["cites", "supports"],
        "description": "Policies cite or are supported by evidence.",
    },
    {
        "from_space": "policy",
        "to_space": "outcome",
        "relations": ["ensures"],
        "description": "Policies ensure outcomes.",
    },
    {
        "from_space": "resource",
        "to_space": "claim",
        "relations": ["states"],
        "description": "Resources make explicit claims.",
    },
    {
        "from_space": "resource",
        "to_space": "lever",
        "relations": ["has_mode"],
        "description": "Resources define operational modes as levers.",
    },
    {
        "from_space": "resource",
        "to_space": "policy",
        "relations": ["defines"],
        "description": "Resources define policies.",
    },
    {
        "from_space": "subject",
        "to_space": "claim",
        "relations": ["governs"],
        "description": "Subjects govern claims.",
    },
    {
        "from_space": "subject",
        "to_space": "concept",
        "relations": ["defines", "has_component"],
        "description": "Subjects define or compose concepts.",
    },
    {
        "from_space": "subject",
        "to_space": "lever",
        "relations": ["measured_by"],
        "description": "Subjects are measured by levers.",
    },
    {
        "from_space": "subject",
        "to_space": "outcome",
        "relations": ["targets"],
        "description": "Subjects target outcomes.",
    },
    {
        "from_space": "subject",
        "to_space": "policy",
        "relations": ["governs"],
        "description": "Subjects govern policies.",
    },
    {
        "from_space": "subject",
        "to_space": "evidence",
        "relations": ["evidenced_by"],
        "description": "Subjects are grounded in evidence.",
    },
    {
        "from_space": "subject",
        "to_space": "subject",
        "relations": ["has_category", "has_domain"],
        "description": "Subjects are categorized or grouped.",
    },
    {
        "from_space": "concept",
        "to_space": "policy",
        "relations": ["governs"],
        "description": "Concepts govern policies.",
    },
    {
        "from_space": "policy",
        "to_space": "concept",
        "relations": ["scopes"],
        "description": "Policies scope conceptual domains.",
    },
    {
        "from_space": "resource",
        "to_space": "resource",
        "relations": ["cites"],
        "description": "Resources cite other resources (e.g. a law cites its implementing text).",
    },
    {
        "from_space": "evidence",
        "to_space": "resource",
        "relations": ["cites"],
        "description": "Evidence points to a resource by a link or an attachment.",
    },
    {
        "from_space": "evidence",
        "to_space": "subject",
        "relations": ["mentions"],
        "description": "Evidence names a subject.",
    },
    {
        "from_space": "claim",
        "to_space": "concept",
        "relations": ["describes"],
        "description": "Claims are about concepts.",
    },
    {
        "from_space": "community",
        "to_space": "resource",
        "relations": ["clusters", "summarizes"],
        "description": "Communities group and summarize resources.",
    },
]

# ---------------------------------------------------------------------------
# Impact Categories (I1–I7)
# Used by the impact analysis engine to categorize change propagation.
# ---------------------------------------------------------------------------

IMPACT_CATEGORIES: list[dict[str, str]] = [
    {
        "id": "I1",
        "name": "Data impact",
        "question": "What data values or records change?",
    },
    {
        "id": "I2",
        "name": "Relation impact",
        "question": "What relationships or edges in the graph are affected?",
    },
    {
        "id": "I3",
        "name": "Space impact",
        "question": "Which ontology spaces are touched by this change?",
    },
    {
        "id": "I4",
        "name": "Permission impact",
        "question": "Which access permissions or ReBAC policies change?",
    },
    {
        "id": "I5",
        "name": "Logic impact",
        "question": "Which business rules or inference chains are invalidated?",
    },
    {
        "id": "I6",
        "name": "Cache/index impact",
        "question": "Which caches, indexes, or materialized views must be refreshed?",
    },
    {
        "id": "I7",
        "name": "Downstream system impact",
        "question": "Which external systems or integrations are affected?",
    },
]

# ---------------------------------------------------------------------------
# Active Metadata Layers
# Orthogonal metadata dimensions applied to any node or edge.
# ---------------------------------------------------------------------------

ACTIVE_METADATA_LAYERS: dict[str, list[str]] = {
    "existence": ["identity", "provenance", "lineage"],
    "quality": ["confidence", "freshness", "completeness"],
    "relational": ["dependency", "sensitivity", "maturity"],
    "behavioral": ["usage", "mutation", "effect"],
}

# ---------------------------------------------------------------------------
# Convenience helpers
# ---------------------------------------------------------------------------


def all_node_types() -> list[str]:
    """Return a flat list of all canonical node types across all spaces."""
    types: list[str] = []
    for space in SPACES.values():
        types.extend(space["node_types"])
    return types


def all_relations() -> list[str]:
    """Return a flat de-duplicated list of all valid relation labels."""
    relations: set[str] = set()
    for edge in META_EDGES:
        relations.update(edge["relations"])
    return sorted(relations)


# Each type of the grammar belongs to one space.
NODE_TYPE_SPACE: dict[str, str] = {
    node_type: space_id for space_id, spec in SPACES.items() for node_type in spec["node_types"]
}


def space_for_node_type(node_type: object) -> str | None:
    """Return the space of a node type of the grammar or of an installed schema pack, or None."""
    if not isinstance(node_type, str):
        return None
    if node_type in NODE_TYPE_SPACE:
        return NODE_TYPE_SPACE[node_type]
    from opencrab.schemas.loader import installed_schema

    schema = installed_schema(node_type)
    return schema["space"] if schema else None


def node_space(stored: object, node_type: str) -> str | None:
    """The space of a node: the stored space, or the space of its type when none is stored."""
    return stored if isinstance(stored, str) and stored else space_for_node_type(node_type)
