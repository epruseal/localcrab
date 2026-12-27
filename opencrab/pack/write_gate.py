"""The single write gate: reject client identity, authorize, stamp (#148).

Every client-reachable write in this codebase now passes through one of two
writers -- ``OntologyBuilder`` (graph node/edge fan-out) and
``opencrab.pack.source_writer`` (doc source + vector) -- and both call the
functions here. There is deliberately one implementation of "whose write is
this and which pack does it land in", because enumerating call sites is the
mistake this work kept repeating: every hand-written list of "places to
guard" missed at least one (headers guarded, body missed; ``cli.py serve``
guarded, ``python -m`` missed; REST guarded, MCP missed).

Two layers, and they are NOT the same rule:

* :func:`reject_boundary_identity` -- **external request boundaries only**
  (the MCP dispatcher, REST handlers). Reserved identity keys are refused
  whatever their value. A client has no business naming who it is.
* :func:`stamp` -- **every writer**, internal callers included. Server-derived
  values are assigned; a *client* payload disagreeing with them is refused.
  Internal callers (the pack loader replaying its own dump) get the server
  value written over theirs instead, because their payload is data this
  server previously wrote, not a claim about identity.

``created_by`` is deliberately NOT stamped. In this codebase it is a
provenance sentinel, not an identity: ``pack_create`` writes
``"localcrab-mcp"`` and ``opencrab/pack/load.py`` decides whether a node is a
pack anchor by testing ``created_by == 'title-backfill'``. Assigning the
principal over it would silently break that decision. The principal stamp is
``owner_id``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, Literal

from opencrab.common.graph_identity import NodeIdentityConflict, StoredNodeDiffersError
from opencrab.common.pack_anchor import without_fork_source
from opencrab.pack.fork_remap import OWNER_KEYS
from opencrab.pack.ownership import PACK_STATUS_CREATING, PACK_STATUS_READY
from opencrab.pack.schema import has_unknown_degree

if TYPE_CHECKING:
    from opencrab.auth import Principal

# Keys the gate assigns, per sink. They differ because the sinks store
# ownership in different places: node/edge ownership is read off
# ``properties``, while a doc source's owner is ``metadata.user_id`` -- the
# only key the free-tier quota (`_count_user_sources`) and the source-owner
# check (`_source_owner`) in apps/api/main.py ever look at.
NODE_STAMPED = ("pack_id", "owner_id")
EDGE_STAMPED = ("pack_id",)
SOURCE_STAMPED = ("pack_id", "user_id")

# Identity a request may never carry, at any value. Superset of the stamped
# keys: `tenant_id`/`subject_id`/`created_by` are not stamped by the gate but
# are still refused from outside, because accepting them lets a caller author
# audit provenance.
BOUNDARY_REJECTED = (
    "tenant_id",
    "subject_id",
    "created_by",
    "owner_id",
    "user_id",
)

# Payload dicts whose contents are caller-authored and end up persisted.
_PAYLOAD_KEYS = ("properties", "metadata")


class IdentityWriteRejectedError(ValueError):
    """기존 저장소의 신원을 확인하지 못했거나 소유자가 다르다."""


class IdentityUnverifiableError(IdentityWriteRejectedError):
    """The owner of the stored row cannot be read (#952). The request can be correct."""


class EdgeSpaceMismatchError(ValueError):
    """A declared endpoint space is not the space of the stored node (#1103)."""


class RelationLimitError(ValueError):
    """The edge would exceed a maximum that the type schema of an endpoint declares (#1093)."""


class ClientIdentityFieldError(ValueError):
    """A request carried server-owned identity, or contradicted it."""


def boundary_identity_violations(value: Any, path: str = "") -> list[str]:
    """Find reserved identity keys inside any nested properties/metadata dict.

    Walks the whole argument structure rather than checking the call sites
    that exist today. A walk cannot miss a site it has never heard of; a
    hand-maintained list of sites demonstrably can, and did, repeatedly.
    """
    found: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            here = f"{path}.{key}" if path else str(key)
            if key in _PAYLOAD_KEYS and isinstance(sub, dict):
                found += [f"{here}.{k}" for k in BOUNDARY_REJECTED if k in sub]
            found += boundary_identity_violations(sub, here)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found += boundary_identity_violations(item, f"{path}[{i}]")
    return found


def reject_boundary_identity(value: Any) -> None:
    """Raise if an external request carries reserved identity keys.

    Call at request boundaries BEFORE any server default is filled in --
    otherwise the server's own value is what gets rejected.
    """
    violations = boundary_identity_violations(value)
    if violations:
        raise ClientIdentityFieldError(
            "server-derived identity fields cannot be supplied by the caller: "
            + ", ".join(sorted(violations))
        )


def stamp(
    payload: Mapping[str, Any] | None,
    *,
    principal: Principal,
    pack_id: str,
    keys: Iterable[str],
    origin: Literal["client", "server"] = "client",
) -> dict[str, Any]:
    """Return a copy of ``payload`` carrying the server's values for ``keys``.

    ``origin="client"`` (the default) refuses a payload that already carries
    one of ``keys`` with a *different* value -- silently overwriting it would
    let a caller believe its value was accepted. An equal value passes: it is
    indistinguishable from the server's own, so there is nothing to refuse.
    That equality rule is what lets server-side callers which legitimately
    pre-fill ``pack_id`` (``opencrab/pack/normalize.py``, ``pack_create``'s
    anchor) keep working without a bypass door.

    ``origin="server"`` overwrites instead. Used only for payloads this
    server previously wrote and is now replaying -- the pack loader's dump
    round-trip, where a node's ``owner_id`` came from a past REST write and
    refusing it would fail the reload of the server's own data.

    MUST run before any pack-tag normalisation (``apply_pack_tag`` rewrites
    ``pack_id`` to the target pack in place, so a gate running after it can
    no longer see what the caller actually asked for).
    """
    server_values = {
        "pack_id": pack_id,
        "owner_id": principal.user_id,
        "user_id": principal.user_id,
    }
    out = dict(payload or {})
    for key in keys:
        expected = server_values[key]
        if origin == "client" and key in out and out[key] != expected:
            # The text goes to the caller, so it has no value (#613).
            raise ClientIdentityFieldError(
                f"{key} is set by the server and cannot be supplied with a different value"
            )
        out[key] = expected
    return out


def public_properties(props: Mapping[str, Any], *, edge: bool = False) -> dict[str, Any]:
    """A copy of stored properties or metadata without the id of the owner and an unknown ``degree``.

    A read response does not carry the owner (#1068): ``content_pack_list`` tells ownership
    as ``is_owner``. A node with ``degree`` 0 can have edges, because the loader wrote 0
    when the producer gave no value (#1155). The loader never wrote it to an edge.
    The anchor of an old fork loses the name of its source pack (#1171).
    """
    props = without_fork_source(props)
    hidden = {*OWNER_KEYS, "degree"} if not edge and has_unknown_degree(props) else OWNER_KEYS
    return {key: value for key, value in props.items() if key not in hidden}


def authorize(
    sql: Any,
    principal: Principal,
    pack_id: str,
    *,
    allowed_statuses: tuple[str, ...] = (PACK_STATUS_READY,),
    snapshot: Any = None,
) -> dict[str, Any]:
    """Owner-only write authorization for ``pack_id``.

    Thin pass-through to ``assert_writable`` so writers depend on the gate
    rather than reaching into the registry themselves. Raises
    ``PackNotFoundError`` for a missing pack, for a pack whose ``status`` is
    not in ``allowed_statuses`` (#170), AND for someone else's private pack
    (#143 invariant 7 -- all three must be indistinguishable), and
    ``PackForbiddenError`` for a visible, status-eligible pack owned by
    someone else.

    ``allowed_statuses`` defaults to ready-only. Lifecycle-readiness
    checking lives HERE, at the gate, rather than at each tool boundary
    (``pack_ingest``, ``ontology_add_node``, REST ``/api/nodes``, ...) --
    this module's own docstring already records why: a hand-maintained list
    of "places to guard" has missed one every time this codebase tried it.
    Putting the default here means every writer that goes through
    ``authorize`` is ready-only unless it explicitly widens the set,
    instead of depending on every future call site remembering to check
    status itself. Exactly three places widen it for writers today, and each
    narrows the opening back down some other way (the delete entries have
    their own gate, :func:`authorize_delete`):

    - ``OntologyBuilder.add_node``'s ``pack_anchor`` path, to
      ``('creating',)`` -- restricted to that pack's own anchor node by a
      shape check that runs before this call.
    - :func:`authorize_fork_copy`, also to ``('creating',)`` -- restricted
      to rows a fork reserved, by requiring ``forked_from``.
    - :func:`authorize_create_load`, also to ``('creating',)`` -- restricted
      to rows that no fork reserved (#939).

    ``add_node``'s ``_allow_ready_anchor`` is NOT a fourth: it passes the
    ready-only default back explicitly rather than widening anything.

    Fails closed when the registry is unreachable: without it there is no
    way to decide ownership, and "cannot check" must never mean "allowed".
    """
    if not getattr(sql, "available", False):
        raise RuntimeError(
            "pack registry unavailable; refusing the write (ownership cannot "
            "be verified)"
        )
    from opencrab.pack.ownership import assert_writable

    if snapshot is not None:
        return assert_writable(sql, principal, pack_id, allowed_statuses=allowed_statuses, snapshot=snapshot)
    return assert_writable(sql, principal, pack_id, allowed_statuses=allowed_statuses)


def authorize_delete(sql: Any, principal: Principal, pack_id: str) -> dict[str, Any]:
    """Owner-only authorization for the pack DELETE entries (#434):
    ``delete_pack``.

    The third opening of the write gate, and the only one that widens the
    status set for an owner alone. ``delete_pack`` is the operator recovery
    path for the residue of a failed fork or ingest, and that residue lives
    in ``creating`` / ``partial`` packs, which the ready-only default would
    hide even from the owner.

    - No row, OR a non-ready pack that ``principal`` does not own (whatever
      its visibility), OR a private pack owned by someone else ->
      ``PackNotFoundError``. An incomplete pack stays unobservable to
      everyone but its owner (#170, #143 invariant 7).
    - A ready, non-private pack owned by someone else ->
      ``PackForbiddenError`` (same as :func:`authorize`).
    - Owned by ``principal``, any status -> returns the row.

    Fails closed when the registry is unreachable, like :func:`authorize`.
    """
    if not getattr(sql, "available", False):
        raise RuntimeError(
            "pack registry unavailable; refusing the delete (ownership cannot "
            "be verified)"
        )
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, get_pack

    # One registry read decides every branch. A second read (for example via
    # ``assert_writable``) would let a row change between the two reads turn
    # the mask below into ``PackForbiddenError`` for an incomplete pack.
    row = get_pack(sql, pack_id)
    if row is None:
        raise PackNotFoundError(pack_id)
    if row["owner_id"] == principal.user_id:
        return row
    if row["status"] != PACK_STATUS_READY or row["visibility"] == "private":
        raise PackNotFoundError(pack_id)
    raise PackForbiddenError(pack_id)


def authorize_fork_copy(sql: Any, principal: Principal, pack_id: str) -> dict[str, Any]:
    """``pack_fork``'s bulk copy into a ``creating`` pack (design v7 §4-C-2).

    Same owner-only rule as :func:`authorize`, with ``allowed_statuses``
    widened to ``('creating',)`` alone: content must land inside the
    reservation window, because "raise to ready first, then write" is wrong
    twice over -- it makes an observably partial copy visible in between,
    and once ``ready`` the row can no longer be demoted (``mark_pack_partial``
    is ``WHERE status='creating'``).

    That widening alone would also let any owner write into ANY ``creating``
    pack of their own -- including one ``pack_create`` still has in flight.
    Requiring ``forked_from`` closes that: ``pack_create``'s ``creating``
    rows never carry it, only rows ``begin_pack_creation(..., forked_from=src)``
    reserved by a fork do. This is what stops the widening from becoming a
    general "write into any creating pack" door. ``pack_create`` has its own
    opening for its own rows, :func:`authorize_create_load`.

    Raises ``ValueError``, NOT ``PackNotFoundError``: everyone who reaches
    this line has already passed ``authorize``'s owner check, so there is
    nothing left to hide from them -- answering "pack not found" about the
    caller's own pack they just reserved would mislead debugging instead of
    protecting anything.
    """
    row = authorize(sql, principal, pack_id, allowed_statuses=(PACK_STATUS_CREATING,))
    if not row.get("forked_from"):
        raise ValueError(
            "fork_copy is permitted only on a pack reserved by pack_fork"
        )
    return row


def authorize_create_load(sql: Any, principal: Principal, pack_id: str) -> dict[str, Any]:
    """The first content load of ``pack_create`` and
    ``pack_ingest(create_if_missing=True)`` into a ``creating`` pack (#939).

    The row becomes ``ready`` only after this load. A process that ends during
    the load leaves a ``creating`` row, which no read path shows.

    This function is the counterpart of :func:`authorize_fork_copy`. It has
    the same owner-only rule and the same ``('creating',)`` status, and it
    refuses the rows that a fork reserved. It raises ``ValueError`` for those
    rows, for the reason that :func:`authorize_fork_copy` gives.
    """
    row = authorize(sql, principal, pack_id, allowed_statuses=(PACK_STATUS_CREATING,))
    if row.get("forked_from"):
        raise ValueError(
            "create_load is permitted only on a pack reserved by pack_create"
        )
    return row


# ---------------------------------------------------------------------------
# Identity slot classification
# ---------------------------------------------------------------------------

ByIdVerdict = Literal["own", "foreign", "unattributed", "absent", "unverifiable"]


def classify_by_id_rows(rows: Any, pack_id: str) -> ByIdVerdict:
    """Classify every row sharing a ``node_id`` against the target pack.

    Takes ALL rows (``GraphStoreExtended.get_nodes_by_id``), never one.
    A qualified graph target has one row per global node_id; the plural probe
    still fails closed when it encounters duplicate legacy or corrupt rows.

    - any row carries ``property_decode_error`` (#402: its ``pack_id`` could
      not be decoded, so it is indistinguishable from "no pack_id" without
      this marker) -> ``unverifiable``, checked ACROSS ALL ROWS FIRST and
      taking priority over every other verdict -- otherwise an "own" or
      "foreign" row appearing earlier in scan order would short-circuit the
      loop before the corrupted row is ever reached, making the verdict
      depend on row order (design.md §3.2 control 5: a decode error on ANY
      row must never read as "own" nor as plain "foreign" just because
      another row happened to resolve first)
    - any row already in ``pack_id`` -> ``own`` (this is the owner updating
      their node; the exact typed slot probe remains authoritative)
    - else any row attributed elsewhere -> ``foreign``, INCLUDING when
      unattributed rows are mixed in (fail-closed: that mix is exactly the
      case ``LIMIT 1`` used to let through)
    - rows exist but none carry a pack_id -> ``unattributed`` (legacy data,
      not yet migrated)
    - no rows -> ``absent``
    """
    if not isinstance(rows, list):
        raise TypeError(f"expected a list of rows, got {type(rows).__name__}")
    if not rows:
        return "absent"
    seen_foreign = False
    seen_own = False
    seen_corrupted = False
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError(f"expected row mappings, got {type(row).__name__}")
        if row.get("property_decode_error"):
            seen_corrupted = True
            continue
        row_pack = row.get("pack_id")
        if row_pack == pack_id:
            seen_own = True
        elif row_pack:
            seen_foreign = True
    if seen_corrupted:
        return "unverifiable"
    if seen_own:
        return "own"
    return "foreign" if seen_foreign else "unattributed"


def by_id_conflict(rows: Any, pack_id: str) -> bool:
    """True when the by-id axis says this write would take a foreign slot,
    or (#402) cannot be verified at all -- a decode error must fail closed,
    same direction as a confirmed foreign slot."""
    return classify_by_id_rows(rows, pack_id) in ("foreign", "unverifiable")


def normalize_tags(tags: MutableMapping[str, Any]) -> None:
    """Apply the retired-alias invariant (#159/#171) after stamping.

    Kept here so the ordering -- stamp first, normalise second -- lives next
    to the reason for it (see :func:`stamp`).
    """
    from opencrab.common.pack_tags import canonicalize_pack_alias

    canonicalize_pack_alias(tags)


# ---------------------------------------------------------------------------
# Identity slot guard
# ---------------------------------------------------------------------------
#
# Promoted here from opencrab/mcp/tools/pack.py, where #146 first built it for
# pack_create/pack_ingest only. #148 gives every write an explicit pack_id --
# including ontology_add_node and REST /api/nodes, which had none before -- and
# that opens a re-attribution path the moment the guard is missing: node
# identity is NOT qualified by pack on any backend (graph and vector stores
# key content by global node_id; sqlite-vec's upsert deletes by node_id with
# no pack predicate), so writing a node_id that
# already lives in someone else's pack silently takes their slot.
#
# A probe is (store, method, args, path-to-pack_id-in-result).

_Probe = tuple[Any, str, tuple[Any, ...], tuple[str, ...]]

CONFLICT_FOREIGN = "foreign"
CONFLICT_UNVERIFIABLE = "unverifiable"


def _extract(result: Any, path: tuple[str, ...]) -> Any:
    """The value at ``path``. A missing or null step is None.

    Raises ``TypeError`` when a step is not an object. Such a row is damaged, and a
    damaged row must not read as a row without an owner (#952).
    """
    value: Any = result
    for key in path:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise TypeError(f"expected an object, got {type(value).__name__}")
        value = value.get(key)
    return value


def _check_probes(pack_id: str, probes: list[_Probe]) -> str | None:
    """Every probe's slot against ``pack_id``.

    ``None`` when no conflict (including probes skipped because their store is
    absent/unavailable). ``"unverifiable"`` -- fail-closed -- when a probe
    method is missing, raises, or returns a shape we do not recognise: being
    unable to check must never read as "no conflict". ``"foreign"`` when a
    truthy extracted value differs from ``pack_id``; a falsy one is
    unattributed legacy data and passes.
    """
    return next((reason for probe in probes if (reason := _check_probe(pack_id, probe)[0])), None)


def _check_probe(pack_id: str, probe: _Probe) -> tuple[str | None, Any]:
    """The conflict of one probe, and the row that it read when there is no conflict."""
    store, method_name, args, path = probe
    if store is None or not getattr(store, "available", False):
        return None, None
    method = getattr(store, method_name, None)
    if method is None:
        return CONFLICT_UNVERIFIABLE, None
    try:
        result = method(*args)
        value = _extract(result, path)
    except Exception:  # noqa: BLE001 -- any failure is "cannot verify"
        return CONFLICT_UNVERIFIABLE, None
    if result is None:
        return None, None
    if result.get("property_decode_error"):
        return CONFLICT_UNVERIFIABLE, None
    if value and value != pack_id:
        return CONFLICT_FOREIGN, None
    return None, result


def _check_source(docs: Any, source_id: str, pack_id: str) -> str | None:
    """The conflict with the source that has this id. It fails closed like ``_check_probe`` (#1401).

    An old row can name its pack only in ``source``, so the owner follows ``ownership.source_owner``.
    """
    from opencrab.pack.ownership import source_owner

    reason, row = _check_probe(pack_id, (docs, "get_source", (source_id,), ("metadata", "pack_id")))
    if reason or row is None:
        return reason
    owner = source_owner(row.get("metadata") or {})
    return CONFLICT_FOREIGN if owner and owner != pack_id else None


def _check_by_id_axis(graph: Any, node_id: str, pack_id: str) -> tuple[str | None, bool]:
    """The type-agnostic axis, over ALL rows sharing ``node_id``. Also tells if this pack has the node.

    Deliberately NOT ``get_node_by_id``: the plural probe can detect duplicate
    rows left by a legacy or externally corrupted graph, while a single-row
    lookup cannot. Qualified targets normally return exactly one row.
    """
    if graph is None or not getattr(graph, "available", False):
        return None, False
    method = getattr(graph, "get_nodes_by_id", None)
    if method is None:
        return CONFLICT_UNVERIFIABLE, False
    try:
        rows = method(node_id)
    except Exception:  # noqa: BLE001
        return CONFLICT_UNVERIFIABLE, False
    try:
        verdict = classify_by_id_rows(rows, pack_id)
    except TypeError:
        return CONFLICT_UNVERIFIABLE, False
    if verdict == "foreign":
        return CONFLICT_FOREIGN, False
    if verdict == "unverifiable":
        return CONFLICT_UNVERIFIABLE, False
    return None, verdict == "own"


def node_identity_conflict(
    graph: Any, docs: Any, vector: Any, *, space: str, node_type: str,
    node_id: str, pack_id: str,
) -> str | None:
    """Would writing this node take a slot attributed to another pack?

    Five slots, all mandatory. The exact ``(node_type, node_id)`` graph slot
    keeps the strict rule; the type-agnostic axis also checks all rows for
    legacy/corrupt data. Knowing the graph slot is ours proves nothing about the
    doc and vector slots -- the builder overwrites those in the same call,
    keyed by ``(space, node_id)`` and by ``node_id`` alone.

    A source owns the vector slot of its id also while that slot is empty. A new node must
    not take it (#1401). A node that this pack already has takes nothing, so its rewrite
    does not read the source, also when the type changes.
    """
    reason = _check_probes(pack_id, [
        (graph, "get_node", (node_type, node_id), ("pack_id",)),
        (docs, "get_node_doc", (space, node_id), ("properties", "pack_id")),
        (vector, "get_by_id", (node_id,), ("metadata", "pack_id")),
    ])
    if reason:
        return reason
    reason, own = _check_by_id_axis(graph, node_id, pack_id)
    return reason if reason or own else _check_source(docs, node_id, pack_id)


def edge_identity_conflict(
    graph: Any, *, from_type: str, from_id: str, relation: str, to_type: str,
    to_id: str, pack_id: str,
) -> str | None:
    """Keyed by the backend's own upsert conflict key (see GraphStore.get_edge).
    Edge sql-registry and audit rows have no pack_id column to guard."""
    return _check_probes(pack_id, [
        (graph, "get_edge", (from_type, from_id, relation, to_type, to_id), ("pack_id",)),
    ])


def source_identity_conflict(
    docs: Any, vector: Any, *, source_id: str, pack_id: str
) -> str | None:
    """Check the source, vector and node documents with this source id.

    The builder checks the graph but only checks its own document space.
    A document in another space can still own the id without a vector (#1345).
    """
    reason = _check_source(docs, source_id, pack_id) or _check_probes(pack_id, [
        (vector, "get_by_id", (source_id,), ("metadata", "pack_id")),
    ])
    if reason or not getattr(docs, "available", False):
        return reason
    try:
        if source_id in docs.foreign_node_ids([source_id], pack_id, graph=False):
            return CONFLICT_FOREIGN
    except Exception:  # noqa: BLE001
        return CONFLICT_UNVERIFIABLE
    return None


# #480: codes for items that a resend of the same input cannot fix. The
# ``reject_codes`` field of a partial ingest result lists them.
REJECT_NODE_CONFLICT = "node_identity_conflict"
REJECT_EDGE_CONFLICT = "edge_identity_conflict"
REJECT_DERIVED_CONFLICT = "derived_id_conflict"
REJECT_FOREIGN_PACK = "foreign_pack_identity"
REJECT_GRAMMAR = "grammar_rejected"
# #808 W-07: a general write used a version-owned id prefix.
REJECT_RESERVED_ID = "reserved_id"
# #662: ``source_writer.validate_source_input`` refused the metadata of a text.
REJECT_SOURCE_INPUT = "invalid_source_input"
# #1166: the shape of an item or a text is wrong (``request_items``).
REJECT_ITEM = "invalid_item"


def is_reserved_id(value: Any) -> bool:
    """True when ``value`` uses a version-owned id prefix (#808 W-07, 9.3).

    General writers ask the gate, not the version package, so the external
    entries keep no import of the version write function (S-10)."""
    from opencrab.versions.owned import is_reserved

    return is_reserved(value)


def node_conflict_message(ident: str, exc: NodeIdentityConflict) -> str:
    """Report one item the graph rejected because its id already names a
    different node (#468).

    When this pack has the node, the text is the one of ``ontology_add_node``: it names
    what differs, without a value (#1170). Otherwise the wording is fixed and carries no
    store detail."""
    if isinstance(exc, StoredNodeDiffersError):
        return str(exc)
    return f"{ident}: node id already names a different node; this item was not written"


def derived_conflict_message(ident: str, derived: str) -> str:
    """Report text whose derived TextUnit id already names a different node or
    different content (#470). The graph rejection does not say which, so the
    wording does not either."""
    return (
        f"{ident}: derived id {derived} already names a different node or "
        "different content; this item was not written"
    )


def identity_reject_message(kind: str, ident: str, reason: str) -> str:
    """Fixed wording -- #143 invariant 7 means this must NEVER name the other
    pack's id, owner, title, or visibility."""
    if reason == CONFLICT_UNVERIFIABLE:
        return f"{ident}: cannot verify existing ownership on this backend"
    if kind == "edge":
        return (f"{ident}: edge identity is already attributed to a different pack; "
                "only that pack can write this edge again")
    if kind == "endpoint":
        return (f"{ident}: this node is already attributed to a different pack; an edge and both of its nodes "
                "must be in one pack. Use a node of this pack, or write the edge in the pack that has both nodes")
    if kind == "source":
        return f"{ident}: source identity is already attributed to a different pack"
    return f"{ident}: identity is already attributed to a different pack"


def identity_rejection(kind: str, ident: str, reason: str) -> IdentityWriteRejectedError:
    """The exception for the reason that an identity probe returned."""
    error = IdentityUnverifiableError if reason == CONFLICT_UNVERIFIABLE else IdentityWriteRejectedError
    return error(identity_reject_message(kind, ident, reason))


def edge_space_mismatch(declared: tuple[str, str], ids: tuple[str, str],
                        real: tuple[str | None, str | None]) -> EdgeSpaceMismatchError | None:
    """The refusal when a declared space is not the space of the node (#1103).

    An endpoint whose space is not known passes. A stored space that is not in the
    grammar is not quoted, because the text can hold any stored value."""
    from opencrab.grammar.manifest import SPACES

    wrong = [f"node {node_id!r} is in " + (f"space {space!r}" if space in SPACES else "a space that is not in the grammar")
             + f", not {said!r}"
             for said, node_id, space in zip(declared, ids, real, strict=True) if space is not None and space != said]
    if not wrong:
        return None
    hint = ("; from_id and to_id look swapped" if declared[0] != declared[1] and real == declared[::-1] else "")
    return EdgeSpaceMismatchError(f"edge not written: {'; '.join(wrong)}{hint}")


def _count_stored(stored: Mapping[tuple[str, str, str], Any], node_id: str, rule: Any, pack_id: str) -> int:
    """The edges of ``related_nodes`` that count for one requirement of ``node_id``, as in ``packs audit``."""
    from opencrab.grammar.manifest import node_space
    from opencrab.pack.gates.relations import is_own_row

    return sum(edge.get("pack_id") == node.get("pack_id") == pack_id
               and node_space(node.get("space"), kind) == rule.space
               and not is_own_row(source if target == node_id else target, kind)
               for (source, _relation, target), (edge, kind, node) in stored.items())


def count_related(graph: Any, node_id: str, rule: Any, pack_id: str) -> int:
    """The number of stored edges in ``pack_id`` that count for one requirement of a node (#1090)."""
    return _count_stored(graph.related_nodes(node_id, rule.relations, out=rule.direction == "out"), node_id, rule, pack_id)


def relation_limit_warnings(graph: Any, key: tuple[str, str, str], types: tuple[str, str],
                            spaces: tuple[str | None, str | None], pack_id: str) -> list[str]:
    """Compare a new edge with the maximum numbers that the types of its end nodes declare (#1093).

    Returns a warning for each exceeded ``warn`` item and raises
    ``RelationLimitError`` for a ``reject`` item. An edge that is stored already
    adds nothing. Only edges and nodes of ``pack_id`` count, and revision nodes and
    anchors do not, as in ``packs audit``.
    The caller checks that both end nodes are in that pack.
    """
    from opencrab.grammar.requirements import REJECT, requirements_of
    from opencrab.pack.gates.relations import is_own_row

    from_id, relation, to_id = key
    warnings, refused = [], []
    if is_own_row(from_id, types[0]) or is_own_row(to_id, types[1]):
        return warnings
    for direction, node_id, node_type, other in (("out", from_id, types[0], spaces[1]), ("in", to_id, types[1], spaces[0])):
        for rule in requirements_of(node_type):
            if rule.max is None or not rule.matches(relation, direction, other):
                continue
            stored = graph.related_nodes(node_id, rule.relations, out=direction == "out")
            if key in stored:
                continue
            count = _count_stored(stored, node_id, rule, pack_id)
            if count >= rule.max:
                text = f"a {node_type} has {rule}, and node {node_id!r} has {count} already"
                (refused if rule.severity == REJECT else warnings).append(text)
    if refused:
        raise RelationLimitError(f"edge not written: {'; '.join(refused)}")
    return warnings


def resolved_endpoint(
    graph: Any, node_type: str, node_id: str, pack_id: str
) -> tuple[str | None, dict[str, Any] | None]:
    """Is the endpoint row the writer will actually attach to foreign?

    Checks the exact typed row that the caller's ``lookup_node_type`` resolved.
    Global node identity makes that row the only valid endpoint in a qualified
    target; legacy duplicate rows are rejected by the schema gate before a
    writer can attach an edge.

    Returns the conflict, and the row when there is no conflict.
    """
    return _check_probe(pack_id, (graph, "get_node", (node_type, node_id), ("pack_id",)))
