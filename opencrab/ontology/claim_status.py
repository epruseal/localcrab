"""The status of a ``Claim``: the allowed changes and the evidence that ``promoted`` needs (#1090).

``Claim.yaml`` declares the names of the status and its default. A claim without a
status is a candidate. A stored claim changes its status only through
``OntologyBuilder.set_claim_status``. A client cannot write a new claim as
``promoted``, because only a stored edge shows that the claim has evidence. The
pack loader, a fork and a move do not use these rules: a file, or the original
pack, decides the status there.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

CLAIM = "Claim"
CANDIDATE, VALIDATED, PROMOTED, REJECTED = "candidate", "validated", "promoted", "rejected"
# The changes that are allowed. The same status again is always allowed.
NEXT: dict[str, tuple[str, ...]] = {
    CANDIDATE: (VALIDATED, REJECTED),
    VALIDATED: (PROMOTED, REJECTED),
    PROMOTED: (REJECTED,),
    REJECTED: (CANDIDATE,),
}
FILE_WINS = (
    "A pack that is loaded from files gets the status of its file at the next load. "
    "Write the status in the file too, to keep it."
)
STALE = "the claim changed after it was read; read it again and retry"
SEND_AGAIN = "Not every store has the new status. Send the same request again."


class ClaimStatusError(ValueError):
    """The request breaks a rule of the claim status. Nothing was written."""


class ClaimNotFoundError(ClaimStatusError):
    """No node with this id is in a pack that the caller can read."""


class ClaimStatusConflictError(ClaimStatusError):
    """The stored claim does not allow this change now."""


def status_of(properties: Mapping[str, Any]) -> Any:
    """The status of a claim with these properties. A claim without one is a candidate."""
    status = properties.get("status")
    return CANDIDATE if status is None else status


def show_status(metadata: MutableMapping[str, Any], node_type: Any, properties: Mapping[str, Any] | None) -> None:
    """Put the status of the claim with these stored properties into the metadata of its search result.

    A candidate gets no new key. The metadata can hold the ``status`` of a source with the same
    id, which says nothing about the claim, so the claim decides. ``properties`` is None when the
    query did not read the node.
    """
    if node_type != CLAIM or properties is None:
        return
    status = properties.get("status")
    if status is None:
        metadata.pop("status", None)
    elif status != CANDIDATE or "status" in metadata:
        metadata["status"] = status


def is_promoted(node_type: Any, properties: Mapping[str, Any] | None) -> bool:
    return node_type == CLAIM and (properties or {}).get("status") == PROMOTED


def refuse_new_promoted(node_type: str, properties: Mapping[str, Any] | None) -> None:
    """Refuse a claim that a client writes as ``promoted``."""
    if is_promoted(node_type, properties):
        raise ClaimStatusError(
            "a new claim cannot be promoted: write it as a candidate, link evidence to it with supports, "
            "and then set its status to validated and to promoted"
        )


def check_name(status: Any) -> None:
    if not isinstance(status, str) or status not in NEXT:
        raise ClaimStatusError(f"status must be one of {', '.join(NEXT)}")


def check_change(before: Any, after: str) -> None:
    """Refuse a change that ``NEXT`` does not have."""
    if before == after:
        return
    allowed = NEXT.get(before) if isinstance(before, str) else None
    if allowed is None:
        raise ClaimStatusConflictError("the stored status of the claim is not one of the schema")
    if after not in allowed:
        raise ClaimStatusConflictError(f"a {before} claim cannot become {after}; it can become {' or '.join(allowed)}")


def evidence_rules() -> list[Any]:
    """The items of the ``relations`` section of the schema that ask for evidence (#1093)."""
    from opencrab.grammar.requirements import requirements_of

    return [rule for rule in requirements_of(CLAIM) if rule.asks_evidence]


def check_evidence(graph: Any, node_id: str, pack_id: str) -> None:
    """Refuse a promotion when the stored graph does not have the evidence that the schema asks for."""
    from opencrab.pack.write_gate import count_related

    lacking = [str(rule) for rule in evidence_rules() if count_related(graph, node_id, rule, pack_id) < rule.min]
    if lacking:
        raise ClaimStatusConflictError(
            f"a promoted claim needs {'; '.join(lacking)} in the same pack: add the edge, then send this again")
