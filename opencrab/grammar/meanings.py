"""
Meanings and standard terms for the MetaOntology grammar.

``manifest.py`` owns the structure: which node types a space holds and which
relations a space pair accepts. This module owns what those names mean. The
same relation name can mean different things in different space pairs, so the
key of a relation is the pair and the name together.

A standard term is present only where its published definition fits. A space has
one only if it fits every node type of the space. ``resource`` has none because
a ``CrawlRun`` is a ``prov:Activity`` and a ``Document`` is a ``prov:Entity``:
PROV declares the two disjoint. If a node type has its own term, that term wins.
Support is not citation, so the relations that give reasons have no CiTO term:
every CiTO relation also says that one end cites the other.

Stored nodes and edges do not carry these terms. An exporter reads them here.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.grammar.manifest import GRAMMAR_VERSION, META_EDGES, SPACES, all_relations

PREFIXES: dict[str, str] = {
    "dcat": "http://www.w3.org/ns/dcat#",
    "dcterms": "http://purl.org/dc/terms/",
    "foaf": "http://xmlns.com/foaf/0.1/",
    "pav": "http://purl.org/pav/",
    "prov": "http://www.w3.org/ns/prov#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "schema": "https://schema.org/",
    "skos": "http://www.w3.org/2004/02/skos/core#",
}

# The meaning of a space is its description in the manifest.
SPACE_TERMS: dict[str, str] = {
    "subject": "prov:Agent",
    "evidence": "prov:Entity",
}


def _entry(meaning: str, term: str | None = None, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"meaning": meaning}
    if term is not None:
        entry["standard"] = term
    return {**entry, **extra}


# The optional fields of the ``provenance`` object of a chunk or an evidence node (#1092).
# ``opencrab.common.provenance`` owns their form.
PROVENANCE_MEANINGS: dict[str, dict[str, Any]] = {
    "source_ref": _entry("The address or the identifier of the original, such as a URL or ``doi:10.1000/ab.1``.", "prov:wasDerivedFrom"),
    "location": _entry("The place in the original: page, section, or character range.", "prov:atLocation"),
    "retrieved_at": _entry("The time when the original was fetched.", "pav:retrievedOn"),
    "extracted_by": _entry("The tool or the model that took the text out, with its version.", "prov:wasGeneratedBy"),
    "source_version": _entry("The version of the original: number, change time, or hash.", "pav:version"),
}

NODE_TYPE_MEANINGS: dict[str, dict[str, Any]] = {
    # subject
    "User": _entry("One person who acts or holds permissions.", "prov:Person"),
    "Team": _entry("A group of people who act together, or a role that such a group fills."),
    "Org": _entry(
        "An organization, institution, or other body that acts under one name.",
        note="A pack load also stores here an actor that fits no other type, such as an author.",
    ),
    "Agent": _entry("A software agent that acts for a person or on its own.", "prov:SoftwareAgent"),
    # resource
    "Project": _entry("A planned piece of work with its own goal and its own artifacts.", "foaf:Project"),
    "Document": _entry("A work that people read, such as a report, a law, a web page, or a manual.", "prov:Entity"),
    "File": _entry("One stored file, identified by its place and not by its content.", "prov:Entity"),
    "Dataset": _entry("A collection of data that is published or kept as one unit.", "dcat:Dataset"),
    "Tool": _entry("A program or an instrument that a subject uses to do work."),
    "API": _entry("An interface that a program calls."),
    "CrawlRun": _entry("One execution of a collection job.", "prov:Activity"),
    # evidence
    "TextUnit": _entry("A passage of source text, kept as it was written."),
    "LogEntry": _entry("A record of one event, such as a log line or one turn of a conversation."),
    "Evidence": _entry("An observation or a quotation that can support or contradict a claim."),
    # concept
    "Entity": _entry("A named thing in the domain, such as a product, a place, or a part."),
    "Concept": _entry("An idea or a term that the domain defines.", "skos:Concept"),
    "Topic": _entry("A subject area under which other material is grouped.", "skos:Concept"),
    "Class": _entry("A set whose members are individual things and not narrower ideas.", "rdfs:Class"),
    # claim
    "Claim": _entry("A statement that evidence can support or contradict."),
    "Covariate": _entry("A claim about how one measured variable goes with another, with its coefficient."),
    "CollectionCompleteness": _entry("A claim about how complete a data collection run is."),
    # community
    "Community": _entry("A group of related concepts or actors, such as a graph cluster or a user group."),
    "CommunityReport": _entry("A written summary of one community."),
    # outcome
    "Outcome": _entry("A result that someone wants or observes."),
    "KPI": _entry("An outcome that is measured by a defined indicator."),
    "Risk": _entry("An unwanted outcome that can occur."),
    # lever
    "Lever": _entry("A value or a mode that someone can set in order to change an outcome."),
    # policy
    "Policy": _entry("A rule or a principle that governs what is allowed or required."),
    "Sensitivity": _entry("A sensitivity level that decides how material must be handled."),
    "ApprovalRule": _entry("A rule that names an action and the approval that it needs."),
}

# How somebody knows that one end of a causal edge changes the other: the values of its ``method`` (#1091).
CAUSAL_METHODS: dict[str, str] = {
    "experiment": "Somebody changed the one and saw the other change.",
    "data_analysis": "An analysis of data that nobody changed on purpose.",
    "source_claim": "The source says so, and gives no experiment or analysis.",
    "model_extraction": "A model took the relation out of a text, and nobody checked it.",
}
CAUSAL_BASIS: dict[str, Any] = {
    "method": {"meaning": "How it is known that the source changes the target.", "values": CAUSAL_METHODS},
    "evidence_ids": {"meaning": "A list of the ids of the evidence nodes that show it."},
}

# (from_space, to_space) -> relation -> meaning. The sentence names both
# ends by their spaces, and the source is ``from_space``. An entry says ``transitive`` only where it is certain.
# ``causal`` marks a relation that says that the source changes the target (#1091).
# The term of ``subclass_of`` depends on the node types of both ends, so it is a
# list with conditions. A pair that no condition covers has no term.
RELATION_MEANINGS: dict[tuple[str, str], dict[str, dict[str, Any]]] = {
    ("subject", "resource"): {
        "owns": _entry("The subject owns the resource or is its author."),
        "member_of": _entry("The subject is a member of the resource, such as a project."),
        "manages": _entry("The subject runs the resource day to day, with or without owning it."),
        "can_view": _entry("The subject is allowed to read the resource."),
        "can_edit": _entry("The subject is allowed to change the resource."),
        "can_execute": _entry("The subject is allowed to run the resource."),
        "can_approve": _entry("The subject is allowed to approve changes to the resource."),
    },
    ("resource", "evidence"): {
        "contains": _entry("The resource has the evidence as a part of its content.", "dcterms:hasPart"),
        "derived_from": _entry(
            "The resource was made from the evidence, and not only cites it.", "prov:wasDerivedFrom"
        ),
        "logged_as": _entry("The evidence is the log record of the resource."),
    },
    ("evidence", "concept"): {
        "mentions": _entry("The evidence names the concept but is not mainly about it.", "schema:mentions"),
        "describes": _entry("The evidence is about the concept and says what it is or does.", "schema:about"),
        "exemplifies": _entry("The evidence is an example of the concept."),
    },
    ("evidence", "claim"): {
        "supports": _entry("The evidence is a reason to believe the claim."),
        "contradicts": _entry("The evidence is a reason to doubt the claim."),
        "timestamps": _entry("The evidence shows when the claim held or was made."),
    },
    ("evidence", "resource"): {
        "cites": _entry(
            "The evidence points to the resource, as a link or an attachment does.",
            "dcterms:references",
            note="Set the edge property 'kind' to 'link' or 'attachment', or to a list of both. "
            "If the evidence is a part of the resource, use `resource contains evidence`.",
        ),
    },
    ("evidence", "subject"): {
        "mentions": _entry(
            "The evidence names the subject without a claim about it.",
            "schema:mentions",
            note="If the subject produced the evidence or the evidence shows that the subject exists, "
            "use `subject evidenced_by evidence`.",
        ),
    },
    ("claim", "lever"): {
        "parameterized_by": _entry("The claim uses the value of the lever in a decision or an action."),
    },
    ("policy", "lever"): {
        "constrains": _entry("The policy sets the range that the lever may take."),
    },
    ("evidence", "policy"): {
        "contradicts": _entry("The evidence is a reason to doubt or reject the policy."),
    },
    ("concept", "concept"): {
        "related_to": _entry(
            "The two concepts are connected in a way that no other relation of this pair names, in either direction."
        ),
        "subclass_of": _entry(
            "The source concept is a narrower kind of the target concept.",
            standard=[
                {"from_type": ["Class"], "to_type": ["Class"], "term": "rdfs:subClassOf", "transitive": True},
                {"from_type": ["Concept", "Topic"], "to_type": ["Concept", "Topic"], "term": "skos:broader"},
            ],
        ),
        "part_of": _entry("The source concept is a component of the target concept.", "dcterms:isPartOf"),
        "influences": _entry("A change in the source concept changes the target concept.", causal=True),
        "depends_on": _entry("The source concept needs the target concept in order to work or to hold.", "dcterms:requires"),
    },
    ("concept", "outcome"): {
        "contributes_to": _entry("The concept helps to bring about the outcome.", causal=True),
        "constrains": _entry("The concept limits how far the outcome can go."),
        "predicts": _entry("The concept is an early sign of the outcome, but not always its cause."),
        "degrades": _entry("The concept makes the outcome worse.", causal=True),
        "can_derive_metric": _entry("The value of the outcome can be computed from the concept, such as a data column."),
    },
    ("resource", "concept"): {
        "mentions": _entry("The resource names or covers the concept.", "schema:mentions"),
        "has_column": _entry("The resource is a table or a dataset, and the concept is one of its columns."),
    },
    ("lever", "outcome"): {
        "raises": _entry("Turning the lever up raises the value of the outcome.", causal=True),
        "lowers": _entry("Turning the lever up lowers the value of the outcome.", causal=True),
        "stabilizes": _entry("The lever makes the value of the outcome vary less.", causal=True),
        "optimizes": _entry(
            "The lever moves the outcome toward its target.",
            note="If the direction is known, use `lever raises outcome` or `lever lowers outcome`.",
            causal=True,
        ),
        "affects": _entry(
            "The lever changes the outcome, but in which direction is not known.",
            note="If the direction is known, use `lever raises outcome`, `lever lowers outcome` or "
            "`lever stabilizes outcome`.",
            causal=True,
        ),
    },
    ("lever", "concept"): {
        "affects": _entry("The lever changes the state of the concept.", causal=True),
    },
    ("claim", "concept"): {
        "describes": _entry("The claim is about the concept.", "schema:about"),
    },
    ("community", "resource"): {
        "clusters": _entry("The community has the resource as a member."),
        "summarizes": _entry("The community, or its report, summarizes the resource."),
    },
    ("community", "concept"): {
        "clusters": _entry("The community has the concept as a member."),
        "summarizes": _entry("The community, or its report, summarizes the concept."),
    },
    ("policy", "resource"): {
        "protects": _entry("The policy keeps the resource safe from harm or misuse."),
        "classifies": _entry("The policy puts the resource in a class, such as a sensitivity level."),
        "restricts": _entry("The policy limits how the resource may be used."),
    },
    ("policy", "subject"): {
        "permits": _entry("The policy allows the subject to act."),
        "denies": _entry("The policy forbids the subject to act."),
        "requires_approval": _entry("The policy makes the subject get approval before it acts."),
    },
    ("claim", "outcome"): {
        "supports": _entry(
            "The claim gives a reason to expect or accept the outcome.",
            note="If the source is an observation, use `evidence supports claim`.",
        ),
    },
    ("claim", "policy"): {
        "complies_with": _entry("What the claim states follows the policy.", "dcterms:conformsTo"),
    },
    ("community", "evidence"): {
        "evidenced_by": _entry("The evidence shows that the community exists or is described correctly."),
    },
    ("concept", "claim"): {
        "guided_by": _entry("The claim tells how to use or apply the concept."),
        "measured_by": _entry("The claim is the criterion by which the concept is judged."),
    },
    ("concept", "community"): {
        "serves": _entry("The concept exists for the use of the community."),
    },
    ("concept", "evidence"): {
        "evidenced_by": _entry("The evidence shows that the concept exists or is described correctly."),
    },
    ("concept", "lever"): {
        "has_variant": _entry("The lever is one of the variants in which the concept comes."),
        "measured_by": _entry("The value of the lever is the measure of the concept."),
    },
    ("concept", "resource"): {
        "governs": _entry("The concept decides how the resource is organized or used."),
        "has_markup": _entry("The resource holds the markup of the concept, such as the HTML of a component."),
        "has_style": _entry("The resource holds the style of the concept, such as the CSS of a component."),
        "measured_by": _entry("The resource holds the measure or the standard by which the concept is judged."),
    },
    ("lever", "evidence"): {
        "evidenced_by": _entry("The evidence shows that the lever exists or works as described."),
    },
    ("outcome", "evidence"): {
        "evidenced_by": _entry("The evidence shows that the outcome occurred or was set as a goal."),
    },
    ("policy", "community"): {
        "protects": _entry("The policy keeps the members of the community safe from harm."),
    },
    ("policy", "evidence"): {
        "cites": _entry("The policy refers to the evidence.", "dcterms:references"),
        "supports": _entry(
            "The policy is supported by the evidence, so the evidence is what supports.",
            note="If the policy only refers to the evidence, use `policy cites evidence`.",
        ),
    },
    ("policy", "outcome"): {
        "ensures": _entry("The policy exists in order to bring about the outcome."),
    },
    ("resource", "claim"): {
        "states": _entry("The resource says the claim in its own content."),
    },
    ("resource", "lever"): {
        "has_mode": _entry("The lever is a mode in which the resource can be used."),
    },
    ("resource", "policy"): {
        "defines": _entry("The resource is where the policy is laid down."),
    },
    ("subject", "claim"): {
        "governs": _entry("The subject is responsible for the claim and can change it."),
    },
    ("subject", "concept"): {
        "defines": _entry("The subject decides what the concept means."),
        "has_component": _entry("The subject, such as a design system, has the concept as a component.", "dcterms:hasPart"),
    },
    ("subject", "lever"): {
        "measured_by": _entry("The value of the lever is the measure of the subject."),
    },
    ("subject", "outcome"): {
        "targets": _entry("The subject has the outcome as a goal."),
    },
    ("subject", "policy"): {
        "governs": _entry("The subject is responsible for the policy and can change it."),
    },
    ("subject", "evidence"): {
        "evidenced_by": _entry(
            "The evidence shows that the subject exists, acted, or produced it.",
            note="If the evidence only names the subject, use `evidence mentions subject`.",
        ),
    },
    ("subject", "subject"): {
        "has_category": _entry("The target subject is the category to which the source subject belongs."),
        "has_domain": _entry("The target subject is the domain in which the source subject acts."),
    },
    ("concept", "policy"): {
        "governs": _entry("The concept decides what the policy covers or how it is applied."),
    },
    ("policy", "concept"): {
        "scopes": _entry("The policy applies within the domain that the concept names."),
    },
    ("resource", "resource"): {
        "cites": _entry("The source resource refers to the target resource.", "dcterms:references"),
    },
}


class GrammarNameError(ValueError):
    """A lookup named a space or a relation that the grammar does not have.

    ``allowed`` maps each wrong argument to the names that it accepts. The text
    holds only names of the grammar, so every caller can show it as it is.
    """

    code = "unknown_grammar_name"

    def __init__(self, allowed: dict[str, list[str]]) -> None:
        self.allowed = allowed
        super().__init__(" ".join([
            *(f"Unknown {arg}. Use one of: {', '.join(names)}." for arg, names in allowed.items()),
            "Data stored with an older grammar can have a name that is not in this list.",
        ]))

    def payload(self) -> dict[str, Any]:
        return {"error": ErrorName(self.code), "detail": str(self), "allowed": self.allowed}


def _terms(value: Any) -> Iterator[str]:
    """Every standard term in a piece of the answer."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("standard", "term") and isinstance(item, str):
                yield item
            else:
                yield from _terms(item)
    elif isinstance(value, list):
        for item in value:
            yield from _terms(item)


def describe_meanings(space: str | None = None, relation: str | None = None) -> dict[str, Any]:
    """Return the meanings for one space, one relation name, or the relations that match both.

    Two known names that no space pair joins give an empty ``relations`` list.
    """
    known = {"space": list(SPACES), "relation": all_relations()}
    given = {"space": space, "relation": relation}
    wrong = {arg: known[arg] for arg, name in given.items() if name is not None and name not in known[arg]}
    if wrong:
        raise GrammarNameError(wrong)

    answer: dict[str, Any] = {}
    if space is not None:
        from opencrab.schemas.loader import installed_types

        answer["space"] = {"name": space, "meaning": SPACES[space]["description"]}
        if space in SPACE_TERMS:
            answer["space"]["standard"] = SPACE_TERMS[space]
        answer["space"]["node_types"] = [
            {"name": name, **NODE_TYPE_MEANINGS[name]} for name in SPACES[space]["node_types"]
        ]
        if installed := installed_types(space):
            answer["space"]["installed_types"] = installed
    if space == "evidence" and relation is None:
        answer["provenance"] = PROVENANCE_MEANINGS
    answer["relations"] = [
        {
            "from_space": edge["from_space"],
            "to_space": edge["to_space"],
            "relation": name,
            **RELATION_MEANINGS[edge["from_space"], edge["to_space"]][name],
        }
        for edge in META_EDGES
        if space is None or space in (edge["from_space"], edge["to_space"])
        for name in edge["relations"]
        if relation is None or name == relation
    ]
    if any(entry.get("causal") for entry in answer["relations"]):
        answer["causal_edge_properties"] = CAUSAL_BASIS
    used = {term.split(":", 1)[0] for term in _terms(answer)}
    prefixes = {prefix: iri for prefix, iri in PREFIXES.items() if prefix in used}
    return {"version": GRAMMAR_VERSION, "prefixes": prefixes, **answer}
