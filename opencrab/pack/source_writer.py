"""The source-text writer: the second of the two write chokepoints (#148, #74).

``OntologyBuilder`` covers graph node/edge writes. Source text used to bypass
it entirely -- ``HybridQuery.ingest`` writes only the vector (its own comment
says so: "Doc-store mutations happen outside ingest() today"), and the
``doc_sources`` row was a separate ``docs.upsert_source`` call at every site
that ingests text: REST ``/api/ingest``, the CLI, ``pack_ingest``'s
``text_as_node=False`` path, and ``pack_fork``.

Four sites, two calls each, and the ownership stamp landing on only one of
them is how the free-tier quota came to depend on a key (``metadata.user_id``)
that no server-side code was responsible for setting. #148 made the pair one
call with one stamp.

#74 added the third leg. Text ingested here was reaching the vector and the
doc store but never the graph, so it was invisible to every graph-based
feature -- ``ontology_get_node`` answered ``found: false`` for a source the
same server had just confirmed it stored. Only ``pack_ingest``'s
``text_as_node=True`` branch materialised the ``evidence/TextUnit`` node, so
the same data was stored differently depending on which surface wrote it.
This module now writes that node for every source, which is what makes the
four sites agree.

Order matters, and it changed with #74. The graph leg runs FIRST and is
REQUIRED: when the node does not land, neither the doc row nor the vector is
written. That is ``OntologyBuilder.add_node``'s own rule ("a doc/vector row
with no graph node is invisible to every pack-scoped read"), and writing the
optional stores anyway is precisely the half-stored state #74 reports. It also
has to lead because the builder's ownership guard raises: behind the doc
write, a rejected node would leave a committed row behind a 422.

Between the two optional legs the doc row still leads. An early #148 draft
wrote the vector first and skipped the doc row when the vector failed, which
silently turned ingest into a no-op on any deployment without a vector store
-- ``ingest()`` returns ``{"vector": "unavailable"}`` there rather than
raising.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

from opencrab.common import provenance
from opencrab.common.graph_identity import (
    GraphSchemaMigrationRequired,
    GraphWriteUnavailable,
    NodeIdentityConflict,
    prepare_node,
)
from opencrab.common.json_walk import reject_nul
from opencrab.common.pack_tags import canonicalize_pack_alias
from opencrab.grammar.manifest import SPACES
from opencrab.observability.db_errors import redacted_chain_text
from opencrab.observability.error_origin import receipt_text, type_or_action
from opencrab.ontology.builder import (
    REGISTRY_NOT_WRITTEN,
    SKIPPED_GRAPH_WRITE_FAILED,
    discard_failed_vector,
    store_write_succeeded,
    validate_node_input,
)
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET
from opencrab.pack.ownership import record_pack_write
from opencrab.pack.write_gate import (
    SOURCE_STAMPED,
    authorize,
    authorize_create_load,
    authorize_fork_copy,
    identity_rejection,
    node_identity_conflict,
    source_identity_conflict,
    stamp,
)
from opencrab.stores._json import dump_props
from opencrab.stores._pg_uow import common_pg_uow
from opencrab.stores._prepared_embeddings import embedded_first
from opencrab.stores._single_file import (
    REFUSED_GRAPH_UNAVAILABLE,
    PackWriteRejectedError,
    RollbackOnlyError,
    is_single_file,
    refused_field,
)
from opencrab.stores._source_integrity import SourceCopyState, source_copy_context
from opencrab.stores.sql_store import shared_write_unit

logger = logging.getLogger(__name__)

# Sources carry no space of their own, and the FTS space filter drops anything
# without one. Only the pack ingest path used to fill this in, so REST-ingested
# text was invisible to a space-filtered query (#52/#110). Filled here so every
# source path gets it.
_DEFAULT_SPACE = "evidence"

# The graph shape a source is materialised as (#74). Pinned rather than derived
# from the caller's ``metadata["space"]``: ``TextUnit`` exists only in the
# ``evidence`` space in the grammar manifest, and ``pack_ingest``'s
# ``text_as_node=True`` branch already hardcodes exactly this pair. The vector
# and doc rows keep whatever space the caller asked for -- that is the source's
# own space, and it is a different axis from the node's.
_SOURCE_NODE_SPACE = "evidence"
_SOURCE_NODE_TYPE = "TextUnit"

# Graph statuses this module assigns itself, i.e. not copied from a builder
# receipt. ``store_write_succeeded`` recognises neither as success, which is
# what both of them mean.
_GRAPH_SKIPPED_FORK = "skipped (raw copy)"
_GRAPH_SKIPPED_LONG_ID = "skipped (id exceeds the node id limit after fork remap)"
_SKIPPED_GRAPH_FAILED = SKIPPED_GRAPH_WRITE_FAILED


def _check_display_node_id(
    meta: Mapping[str, Any], *, source_id: str, origin: str
) -> None:
    """Refuse a client-supplied ``metadata.node_id`` that is not this source's id (#544).

    Search shows ``metadata.node_id or source_id`` as a hit's node id. A client
    value that differs therefore points the hit at a node that does not exist,
    or at another node, and a follow-up graph read returns the wrong object.
    This module writes the source's own node under ``source_id`` (#74), so a
    client has nothing else to name. The check is not an existence probe: it
    reads no store, so it cannot reveal another pack's nodes.

    A falsy value (``None``, ``""``) already falls back to ``source_id`` at
    display time, so it is not refused. ``origin="server"`` is a replay of a row
    this server wrote, and ``pack_fork`` copies chunk rows whose ``node_id``
    legitimately names their owning node.
    """
    claimed = meta.get("node_id")
    if origin == "client" and claimed and claimed != source_id:
        raise ValueError(
            f"{source_id}: metadata.node_id must equal the source id "
            "(the source is stored as the graph node of that id)"
        )


def check_source_metadata(metadata: Mapping[str, Any], *, source_id: str) -> dict[str, Any]:
    """The client metadata with its ``source_id`` and ``space`` in the form that every store reads (#1169).

    The vector has the id of the source, and a search result shows the metadata of the document. A
    different ``source_id`` thus names a source that does not exist. A ``space`` that is no space name
    is in no filtered search. A null or empty ``source_id`` and a null ``space`` count as omitted.
    Raises ``ValueError``. Reads no store and no pack, so a caller can run it before every other check.
    """
    meta = dict(metadata)
    if "source_id" in meta:
        if meta["source_id"] not in (None, "", source_id):
            raise ValueError(
                f"{source_id}: metadata.source_id must equal the source id; "
                "put the origin of the text in metadata.provenance.source_ref"
            )
        meta["source_id"] = source_id
    if meta.get("space") is None:
        meta["space"] = _DEFAULT_SPACE
    elif meta["space"] not in tuple(SPACES):
        raise ValueError(f"{source_id}: metadata.space must be the name of a space: {', '.join(SPACES)}")
    return meta


def validate_source_input(
    metadata: Mapping[str, Any] | None,
    *,
    source_id: str,
    principal: Any,
    pack_id: str,
    origin: str = "client",
) -> dict[str, Any]:
    """The checks of ``write_source`` that read no store, and the stamped metadata.

    Stamps the server-owned identity keys, fills the default space, refuses a
    separate display ``node_id`` (#544), a wrong ``source_id`` or ``space`` of a
    client (#1169) and a ``pack`` alias that disagrees with ``pack_id`` (#171). Raises ``ValueError`` and writes nothing.
    ``write_source`` and ``preflight_source_write`` both run this one function,
    so the two cannot disagree on what a request must look like.
    """
    from opencrab.versions.owned import reject_reserved

    # 판본 소유 id의 접두사는 판본 쓰기만 쓴다(#808 계약 W-07).
    reject_reserved(source_id)
    meta = stamp(
        metadata, principal=principal, pack_id=pack_id, keys=SOURCE_STAMPED,
        origin=origin,
    )
    if origin == "client":
        meta = check_source_metadata(meta, source_id=source_id)
    else:
        meta.setdefault("space", _DEFAULT_SPACE)
    _check_display_node_id(meta, source_id=source_id, origin=origin)

    # #171 ownership-tag invariant, checked BEFORE the first write. `pack` is
    # not a reserved boundary key, so a client can still send it; leaving the
    # check to the vector leg means the doc row is already committed when it
    # fires.
    canonicalize_pack_alias(meta)
    # #948: the document store serializes the metadata with this function, but only
    # after the graph write. A value that it refuses must stop the write here.
    try:
        dump_props(meta)
    except (TypeError, ValueError):
        raise ValueError("metadata must contain only values that JSON can represent") from None
    return meta


def reject_source_nul(text: str, meta: Mapping[str, Any], *stores: Any) -> None:
    """Reject U+0000 before the first write if a destination cannot store it."""
    reject_nul("text", text, *stores)
    reject_nul("metadata.title", meta.get("title"), *stores)
    reject_nul("metadata", meta, *stores)


def source_write_confirmed(stores: Mapping[str, Any]) -> bool:
    """True when a store has the text of the source (#948).

    The document store has it. In a deployment without a document store, the vector
    store has it. The graph status is not a part of the answer: ``write_source`` writes
    no text after a graph failure, and a skipped graph node is not a failure.
    """
    from opencrab.ontology.builder import store_write_succeeded

    return store_write_succeeded(stores, "documents") or (
        stores.get("documents") == "unavailable" and store_write_succeeded(stores, "vector")
    )


def _node_leg_skipped(source_id: str, rows: list[dict[str, Any]] | None) -> bool:
    """True when the graph leg creates no node for this id (the long-id carve-out).

    An id past the budget cannot survive as a node id through a fork remap, and
    tests/test_pack_fork.py's T77 pins that a source-only id of that length must
    NOT make a pack unforkable. So do not CREATE a node for it.

    The ``rows == []`` half is not decoration. The carve-out is "do not
    create", not "do not look": a node for a long id can already exist
    (pack_ingest's text_as_node=True has no length check, and a fork of a
    budget-length source produces one). Skipping the update there would leave
    the graph on the old text while the doc row moved to the new one -- the
    divergence this whole leg exists to prevent. ``_existing_node_rows``
    returns None for "cannot tell", and ``None == []`` is False, so every
    uncertain answer falls through to the normal path and fails closed there.
    """
    return len(source_id) > SOURCE_NODE_ID_BUDGET and rows == []


def source_node_fields(
    record: Mapping[str, Any], pack_id: str, space: str, node_type: str, properties: Mapping[str, Any],
) -> set[str]:
    """Return only the fields that this source supplies to its mirror."""
    if (space, node_type) != (_SOURCE_NODE_SPACE, _SOURCE_NODE_TYPE) or properties.get("text") != record["text"]:
        return set()
    return set(_source_node_props(record["text"], record["metadata"], pack_id))


def _source_node_props(text: str, meta: Mapping[str, Any], pack_id: str) -> dict[str, Any]:
    """The properties of the ``TextUnit`` node that mirrors a source.

    ``_graph_leg`` and ``preflight_source_write`` both call this, so the
    preflight judges the same properties that the graph write receives.
    """
    node_props: dict[str, Any] = {"pack_id": pack_id, "text": text}
    for key in ("title", "source"):
        if meta.get(key):
            node_props[key] = meta[key]
    if origin := provenance.stored(meta):
        node_props[provenance.KEY] = origin
    return node_props


def _docs_available(docs: Any) -> bool:
    return bool(getattr(docs, "available", False))


def _existing_node_rows(graph: Any, source_id: str) -> list[dict[str, Any]] | None:
    """Every graph row for ``source_id``, or ``None`` when that cannot be told.

    ``None`` is "cannot tell", NOT "no node" -- the distinction is the whole
    point. ``get_nodes_by_id`` calls ``_require_available()`` and returns ``[]``
    only on a genuine no-match, so an unavailable store raises rather than
    answering. ``get_node_digest`` is unusable here for a related reason: it
    returns ``None`` both for a genuinely absent row and for one whose digest
    cannot be computed, collapsing "absent" and "cannot say" into one value
    -- treating "cannot say" as "absent" is how the carve-out below would
    silently start writing graph-less sources again. (``lookup_node_type``
    no longer has this problem since #162 -- it raises
    ``GraphReadCapabilityUnavailable`` for "cannot say" instead of returning
    ``None`` -- but it answers a different question, node type, not row
    existence, so it still would not fit here.)

    The ``isinstance`` check mirrors ``write_gate._check_by_id_axis``, which
    guards the same method the same way: a double returning ``None``/``{}``/
    ``()`` must not read as an empty result.
    """
    if graph is None or not getattr(graph, "available", False):
        return None
    method = getattr(graph, "get_nodes_by_id", None)
    if method is None:
        return None
    try:
        rows = method(source_id)
    except Exception:  # noqa: BLE001 -- any failure means "cannot tell"
        return None
    return rows if isinstance(rows, list) else None


def _node_digest(
    graph: Any, source_id: str, rows: list[dict[str, Any]] | None
) -> str | None:
    """CAS token for an existing ``TextUnit`` row, or ``None``.

    ``None`` sends ``add_node`` down its plain-insert path, where the store's
    own digest comparison rejects a mismatch. That is the correct disposition
    for every ``None`` case here: no row, a row of another type, a backend
    without the method, or a read that failed.

    The token is read only for an existing row of THIS type. All three
    backends filter ``get_node_digest`` on node_type, so ``if rows`` has the
    same result today. The check keeps the shape the design states, so a
    future backend without that filter cannot send the digest of another type
    into the update path. ``_graph_leg`` and ``preflight_source_write`` both
    call this function, so they cannot disagree about the path the write takes.
    """
    if not (
        rows is not None
        and len(rows) == 1
        and rows[0].get("node_type") == _SOURCE_NODE_TYPE
    ):
        return None
    getter = getattr(graph, "get_node_digest", None)
    if getter is None:
        return None
    try:
        return getter(source_id, node_type=_SOURCE_NODE_TYPE) or None
    except Exception:  # noqa: BLE001 -- see docstring
        return None


def write_source(
    sql: Any,
    hybrid: Any,
    docs: Any,
    vector: Any,
    *,
    graph: Any,
    text: str,
    source_id: str,
    metadata: Mapping[str, Any] | None = None,
    pack_id: str,
    origin: Literal["client", "server"] = "client",
    fork_copy: bool = False,
    create_load: bool = False,
    kept_node: tuple[Mapping[str, Any] | None, str | None] | None = None,
    write_vector: bool = True,
    write_graph: bool = True,
    source_copy_state: SourceCopyState | None = None,
    _atomic_inner: bool = False,
    _precomputed_vectors: Any = None,
    _expected_pack_incarnation: str | None = None,
) -> dict[str, Any]:
    """Write one source's graph node, doc row and vector under one ownership stamp.

    Returns a receipt shaped like the builder's: ``{"source_id", "metadata",
    "stores": {...}}``. Since #74 that map carries five keys, not two:
    ``graph``/``docs``/``sql`` come from the node write (``docs`` is the
    doc_nodes row, NOT this module's own ``documents``, which is the
    doc_sources row) and ``documents``/``vector`` from the source legs.
    *Store* failures are
    reported in ``stores`` rather than raised, matching the #158 contract that
    callers read the receipt.

    Rejections are different and DO raise: a caller who is not the pack owner,
    a source_id already attributed elsewhere, or a payload that violates the
    ownership-tag invariant. Those happen before anything is written, so the
    caller gets an exception and no partial row -- which is why the alias check
    below runs here rather than being left to ``HybridQuery.ingest``. That
    method raises it too, but it runs AFTER the doc row is committed, and an
    earlier version of this function let exactly that through: a 422 to the
    client with the doc row already persisted.

    ``pack_id`` is keyword-REQUIRED. A source with no pack is outside every
    pack-scoped read (#143 invariant 5), so "no pack" must not be expressible.

    ``origin="server"`` (design v7 §4-C-1) is for the same reason ``add_node``
    has it: a copied source carries the ORIGINAL owner's ``user_id`` and the
    SOURCE pack's ``pack_id`` in its metadata, both of which differ from the
    forker's own values -- ``origin="client"`` (the default) would reject
    that as forged identity. ``pack_fork`` is the only intended caller.

    ``metadata["node_id"]`` (#544): under ``origin="client"`` it must be absent,
    falsy or equal to ``source_id``; any other value raises ``ValueError`` before
    anything is written. Only ``origin="server"`` replays may carry a separate
    value (a copied chunk row names its owning node).

    ``fork_copy`` (design v7 §4-C-2) routes authorization through
    ``write_gate.authorize_fork_copy`` instead of ``authorize``, widening the
    allowed status to a pack's own fork-reserved ``creating`` window -- see
    that function's docstring. Everything else, including the identity guard
    and the stamp, is unchanged.

    ``create_load`` (#939) routes authorization through
    ``write_gate.authorize_create_load``, for the first content load of a pack
    that ``pack_create`` or ``pack_ingest(create_if_missing=True)`` reserved.

    ``kept_node``: the properties of the node that already has this text, and the CAS token of the same read (#1472).
    The write gives the node these properties, and not the ones of ``metadata``. ``(None, None)``: the caller found
    no node at the id, so the write does not replace one that came after that.

    ``write_vector`` (design v7 §4-C-3), default True, skips the vector leg
    entirely when False and records ``"skipped (raw copy)"`` under
    ``stores["vector"]``. That key is the source's own vector leg. The status
    of the node write's vector leg never reaches this receipt (``_graph_leg``). Fork
    sets this False because ``hybrid.ingest`` re-embeds, which issue #200
    forbids for a fork; the original vector is imported raw elsewhere instead.

    ``source_copy_state``, default None, is a backend state that the caller
    verified. When it is not None, a doc store stores a complete state for this
    write only when the state says complete and its text and digest equal the
    written text and digest. When ``source_copy_state`` is None, ``write_source``
    sets no context.

    A doc-store *error* stops the vector write: a vector row pointing at a
    source that failed to record is an orphan no read path can hydrate. A doc
    store that is merely *unavailable* does not -- that is a deployment shape,
    not a failure, and refusing there would break vector-only deployments the
    same way the earlier vector-first ordering broke doc-only ones.
    """
    if not write_graph and not fork_copy:
        # `write_graph=False` is the fork's raw-copy opt-out and nothing else
        # (#74). Without this guard a single ordinary call re-creates exactly
        # the defect this work closed: doc_sources row + vector, no graph node,
        # invisible to every graph-based read. A caller-inventory test can only
        # spot a literal in this repository -- the invariant has to hold at
        # runtime, for a value passed in a variable and for callers outside the
        # tree.
        #
        # Raised here, before `authorize`, for the same reason `add_node`
        # refuses `pack_anchor` with `fork_copy` before its own gate: a request
        # that does not make sense must not learn the pack's authorization
        # state first.
        raise ValueError(
            "write_graph=False is the fork raw-copy path and requires "
            "fork_copy=True; an ordinary source write must materialise its "
            "graph node"
        )

    if create_load and fork_copy:
        raise ValueError("create_load and fork_copy are mutually exclusive")

    principal = _principal()

    # Owner-only (#143 invariant 4). `sql` is a REQUIRED positional, not an
    # optional one: an authorize that runs "when the caller happens to pass a
    # store" is fail-open, which is the pattern this work already had to walk
    # back once (see pack/load.py's _require_bound_principal).
    if fork_copy:
        pack_row = authorize_fork_copy(sql, principal, pack_id)
    elif create_load:
        pack_row = authorize_create_load(sql, principal, pack_id)
    else:
        pack_row = authorize(sql, principal, pack_id)

    # A source_id is a global slot on both sinks -- the doc store upserts on
    # source_id with no pack predicate, and every vector store keys on the id
    # alone -- so writing someone else's id silently takes their row.
    meta = check_source(
        docs, vector, text=text, source_id=source_id, metadata=metadata, principal=principal, pack_id=pack_id,
        origin=origin, write_vector=write_vector, graph=graph if write_graph else None,
    )

    required = [sql, graph, docs]
    if vector is not None:
        required.append(vector)
    pg_uow = common_pg_uow(*required)
    if not _atomic_inner and (pg_uow is not None or is_single_file(*required)):
        shared = sql.shared_file
        incarnation = _expected_pack_incarnation
        if incarnation is None and shared is not None:
            incarnation = shared.pack_incarnation(pack_id)
        if write_vector and getattr(hybrid, "_vector", None) is not vector:
            raise RuntimeError("hybrid vector differs from shared vector store")
        if write_vector and getattr(hybrid, "_doc_store", None) is not docs:
            raise RuntimeError("hybrid doc store differs from shared doc store")
        active = pg_uow.active if pg_uow is not None else shared.in_unit_of_work
        if active and write_vector and vector is not None:
            raise RuntimeError("source vector must be prepared before the shared unit")
        prepared = None
        if write_vector and vector is not None and vector.available:
            try:
                prepared = vector.prepare_upsert_vectors([text])
            except Exception as exc:
                # #906: 임베딩 백엔드의 문장은 경로, 호스트, URL을 담을 수 있다. 정제한 연쇄만
                # 싣고 추적은 싣지 않는다.
                logger.warning("Source embedding preparation failed: %s", redacted_chain_text(exc))
                return {"source_id": source_id, "metadata": meta, "stores": {
                    "graph": "error: rolled back", "docs": "error: rolled back",
                    "sql": REGISTRY_NOT_WRITTEN, "documents": "error: rolled back",
                    "vector": f"error: {type_or_action(exc)}",
                }}
        output = None
        try:
            manager = pg_uow.unit_of_work() if pg_uow is not None else shared_write_unit(sql)
            with manager:
                if pg_uow is not None:
                    pg_uow.lock_pack(pack_id, graph=graph)
                if incarnation is not None:
                    shared.validate_pack_writes({pack_id: incarnation})
                    shared._uow.requested_pack = pack_id
                output = write_source(
                    sql, hybrid, docs, vector, graph=graph, text=text, source_id=source_id,
                    metadata=metadata, pack_id=pack_id, origin=origin, fork_copy=fork_copy,
                    create_load=create_load, kept_node=kept_node,
                    write_vector=write_vector, write_graph=write_graph,
                    source_copy_state=source_copy_state, _atomic_inner=True,
                    _precomputed_vectors=prepared, _expected_pack_incarnation=incarnation,
                )
                statuses = output["stores"]
                skipped_graph = statuses.get("graph") in (_GRAPH_SKIPPED_FORK, _GRAPH_SKIPPED_LONG_ID)
                mandatory = ["documents"]
                if not skipped_graph:
                    mandatory.extend(("graph", "docs"))
                if write_vector and vector is not None:
                    mandatory.append("vector")
                if any(not store_write_succeeded(statuses, key) for key in mandatory):
                    (pg_uow if pg_uow is not None else shared).mark_rollback_only()
                    _mark_source_rolled_back(statuses)
                    output.pop("vector_id", None)
        except PackWriteRejectedError as exc:
            return {"source_id": source_id, "metadata": meta, "stores": {
                "graph": "error: rolled back", "docs": "error: rolled back",
                "sql": REGISTRY_NOT_WRITTEN, "documents": "error: rolled back",
                "vector": "error: rolled back",
            }, **refused_field(exc)}
        except RollbackOnlyError:
            if output is None:
                raise
            _mark_source_rolled_back(output["stores"])
            output.pop("vector_id", None)
        return output

    with embedded_first(vector if write_vector and not _atomic_inner else None, [text]):
        return _write_source_legs(
            sql, hybrid, docs, vector, graph=graph, text=text, source_id=source_id, meta=meta,
            pack_id=pack_id, pack_row=pack_row, origin=origin, fork_copy=fork_copy,
            create_load=create_load, kept_node=kept_node,
            write_vector=write_vector, write_graph=write_graph, source_copy_state=source_copy_state,
            _atomic_inner=_atomic_inner, _precomputed_vectors=_precomputed_vectors,
            _expected_pack_incarnation=_expected_pack_incarnation,
        )


def check_source(
    docs: Any, vector: Any, *, text: str, source_id: str, metadata: Mapping[str, Any] | None,
    principal: Any, pack_id: str, origin: Literal["client", "server"] = "client",
    write_vector: bool = True, graph: Any = None,
) -> dict[str, Any]:
    """임베딩하기 전에 원문을 거부하는 검사 셋이다. 저장할 메타데이터를 돌려준다."""
    reason = source_identity_conflict(docs, vector, source_id=source_id, pack_id=pack_id)
    if reason:
        raise identity_rejection("source", source_id, reason)
    meta = validate_source_input(
        metadata, source_id=source_id, principal=principal, pack_id=pack_id, origin=origin,
    )
    reject_source_nul(text, meta, graph, docs, vector if write_vector else None)
    return meta


def _write_source_legs(
    sql: Any,
    hybrid: Any,
    docs: Any,
    vector: Any,
    *,
    graph: Any,
    text: str,
    source_id: str,
    meta: dict[str, Any],
    pack_id: str,
    pack_row: dict[str, Any],
    origin: Literal["client", "server"],
    fork_copy: bool,
    create_load: bool,
    kept_node: tuple[Mapping[str, Any] | None, str | None] | None,
    write_vector: bool,
    write_graph: bool,
    source_copy_state: SourceCopyState | None,
    _atomic_inner: bool,
    _precomputed_vectors: Any,
    _expected_pack_incarnation: str | None,
) -> dict[str, Any]:
    """검사를 마친 원문을 저장소마다 차례로 쓴다. 실패는 영수증에 적는다."""
    receipt: dict[str, Any] = {"source_id": source_id, "metadata": meta, "stores": {}}

    # --- graph leg (#74), FIRST ---------------------------------------------
    # The graph is the system of record for a node, exactly as
    # `OntologyBuilder.add_node` already states for its own writes: a doc/vector
    # row with no graph node is invisible to every graph-based read, which is
    # the defect this leg closes. So it leads, and when it does not land the
    # doc and vector legs do not run at all.
    #
    # It also has to run before the doc row for a second reason: the builder's
    # ownership guard RAISES. Behind the doc write, a rejected node would leave
    # a committed doc row behind a 422 -- the exact shape this module's
    # docstring already had to walk back once for the alias check.
    if not _graph_leg(
        receipt, graph, docs, sql, vector,
        text=text, source_id=source_id, meta=meta, pack_id=pack_id,
        origin=origin, fork_copy=fork_copy, create_load=create_load, write_graph=write_graph,
        kept_node=kept_node,
        expected_pack_incarnation=_expected_pack_incarnation,
    ):
        receipt["stores"]["documents"] = _SKIPPED_GRAPH_FAILED
        receipt["stores"]["vector"] = _SKIPPED_GRAPH_FAILED
        return receipt

    doc_failed = False
    if _docs_available(docs):
        try:
            if source_copy_state is not None:
                with source_copy_context(source_copy_state):
                    created = docs.upsert_source(source_id, text, meta)
            else:
                created = docs.upsert_source(source_id, text, meta)
            receipt["stores"]["documents"] = f"ok (id={created or source_id})"
        except Exception as exc:  # noqa: BLE001 -- reported, not raised (#158)
            # #168: this receipt's stores map flows straight into an MCP
            # response (pack.py's legacy ingest path) -- str(exc) here would
            # put a doc-store backend's own error text there. Log the redacted traceback.
            # Return only the type name.
            logger.warning(
                "doc-store upsert_source failed for source_id=%s: %s",
                source_id, exc, exc_info=True,
            )
            receipt["stores"]["documents"] = f"error: {type_or_action(exc)}"
            doc_failed = True
    else:
        receipt["stores"]["documents"] = "unavailable"

    if doc_failed:
        receipt["stores"]["vector"] = "skipped (source record failed)"
        return receipt

    if store_write_succeeded(receipt["stores"], "documents"):
        record_pack_write(sql, pack_id, ingested=True, row=pack_row)

    if not write_vector:
        # design v7 §4-C-3: fork imports the original vector raw elsewhere;
        # re-embedding it here would violate #200. Recorded explicitly so
        # `_fork_leg_ok` (opencrab/pack/fork.py) can require exactly this
        # value rather than treating an untouched "unavailable" as
        # equivalent.
        receipt["stores"]["vector"] = "skipped (raw copy)"
        return receipt

    # `ingest` mutates the mapping it is handed (it sets `source_id` on it), so
    # the doc row above and the vector below deliberately share one dict: the
    # two must not drift apart.
    try:
        if _atomic_inner and _precomputed_vectors is not None:
            vector_result = hybrid.ingest(
                text=text, source_id=source_id, metadata=meta,
                _precomputed_vectors=_precomputed_vectors,
            )
        else:
            vector_result = hybrid.ingest(text=text, source_id=source_id, metadata=meta)
    except Exception as exc:  # noqa: BLE001 -- store failure, reported (#158)
        # #168: same rationale as the doc-store catch above.
        # #906: 이 호출이 임베딩을 하므로 기록에는 정제한 연쇄만 싣고 추적은 싣지 않는다.
        logger.warning(
            "vector store ingest failed for source_id=%s: %s",
            source_id, redacted_chain_text(exc),
        )
        vector_result = {"stores": {"vector": f"error: {type_or_action(exc)}"}}
    receipt["stores"].update(vector_result.get("stores") or {})
    if store_write_succeeded(receipt["stores"], "vector"):
        record_pack_write(sql, pack_id, ingested=True, row=pack_row)
    elif str(receipt["stores"].get("vector")).startswith("error:") and store_write_succeeded(
        receipt["stores"], "documents"
    ):
        # 원문을 저장하지 못했으면 옛 벡터가 맞다.
        discard_failed_vector(vector, source_id, pack_id, text)
    if "vector_id" in vector_result:
        receipt["vector_id"] = vector_result["vector_id"]
    return receipt


def _mark_source_rolled_back(statuses: dict[str, Any]) -> None:
    for key, status in statuses.items():
        if store_write_succeeded({key: status}, key):
            statuses[key] = "error: rolled back"


def preflight_source_write(
    docs: Any,
    vector: Any,
    graph: Any,
    *,
    text: str,
    source_id: str,
    metadata: Mapping[str, Any] | None,
    principal: Any,
    pack_id: str,
) -> None:
    """Raise what ``write_source`` raises for this request. Write nothing (#661).

    ``pack_id`` is a throwaway id with the shape of a new default pack id.
    ``resolve_write_pack(admit=...)`` calls this function BEFORE it inserts the
    registry row of the new default pack. A rejected request then leaves no
    row. The new pack belongs to the caller and has the ready status, so this
    function does not repeat ``authorize``. The caller did not enter
    ``principal_scope`` yet, so ``principal`` is a parameter. The checks follow
    the order of ``write_source``:

    1. the source slot of another pack (``source_identity_conflict``),
    2. the checks that read no store (``validate_source_input``),
    3. the checks of ``add_node`` that read no store (``validate_node_input``),
    4. the node slot of another pack (``node_identity_conflict``),
    5. the property normalisation that the graph store runs at the start of its
       own write (``prepare_node``), when the graph is available,
    6. the refusal of the graph store for an existing node row, when the write
       cannot use the CAS path (see below).

    Steps 3 to 6 do not run for the over-budget id that the graph leg skips.
    No row can carry the throwaway id. Every identity check therefore gives the
    same answer for this id as for the id that ``ensure_default_pack`` stores.

    Step 6: the properties of this request carry a pack id that no stored row
    has, so their digest never equals the digest of a stored row. When a node
    row exists and ``_node_digest`` returns no CAS token, the write takes the
    plain insert path. The store then raises ``NodeIdentityConflict`` with the
    text that this function uses. A user with a pack gets the same answer for a row that the
    caller does not own. The plain insert accepts a row of the caller with
    equal content.

    Known differences from the write:

    - On the CAS path, a damaged incident edge fails the write. The SQL store
      raises ``GraphMigrationConflict``, and ``add_node`` records it in the
      receipt (REST status 500). This function does not read incident edges.
    - Some outcomes are not deterministic. This function and the write read
      the stores in separate reads, so a transient read failure in the write
      can refuse after the pack row exists. The CLI uses two separate lock
      sections. A writer outside ``write_lock`` can change a slot or create the
      default pack between the check and the insert. Then the check can also
      refuse a request that the write accepts.
    - The CLI also writes the anchor row of the new pack before ``write_source``
      runs. A rejection that only the write finds leaves that row too.
    - The graph store checks that it can write before it runs ``prepare_node``
      and before it compares a node row. In that degraded state a user with a
      pack gets an error receipt. This function raises for an invalid body or
      an existing node row.
    """
    meta = check_source(
        docs, vector, graph=graph, text=text, source_id=source_id, metadata=metadata, principal=principal, pack_id=pack_id,
    )
    rows = _existing_node_rows(graph, source_id)
    if _node_leg_skipped(source_id, rows):
        return
    props = validate_node_input(
        _source_node_props(text, meta, pack_id),
        space=_SOURCE_NODE_SPACE, node_type=_SOURCE_NODE_TYPE,
        principal=principal, pack_id=pack_id, origin="client",
    )
    reason = node_identity_conflict(
        graph, docs, vector, space=_SOURCE_NODE_SPACE, node_type=_SOURCE_NODE_TYPE,
        node_id=source_id, pack_id=pack_id,
    )
    if reason:
        raise identity_rejection("node", source_id, reason)
    if graph is not None and getattr(graph, "available", False):
        prepare_node(_SOURCE_NODE_TYPE, source_id, props, _SOURCE_NODE_SPACE)
    if rows and _node_digest(graph, source_id, rows) is None:
        raise NodeIdentityConflict(f"node identity conflict: {source_id}")


def _graph_leg(
    receipt: dict[str, Any],
    graph: Any,
    docs: Any,
    sql: Any,
    vector: Any,
    *,
    text: str,
    source_id: str,
    meta: dict[str, Any],
    pack_id: str,
    origin: str,
    fork_copy: bool,
    create_load: bool,
    kept_node: tuple[Mapping[str, Any] | None, str | None] | None,
    write_graph: bool,
    expected_pack_incarnation: str | None = None,
) -> bool:
    """Materialise the source as an ``evidence/TextUnit`` node.

    Returns True when the doc and vector legs may proceed. That is NOT the same
    as "a node was written": the two opt-outs below are deliberate skips, not
    failures, and both let the source through.

    Rejections raise, matching this module's existing contract and running
    before any store is touched:

    - ``ValueError`` (grammar, schema, ownership-tag, foreign identity)
    - ``NodeIdentityConflict`` (the id is a different logical node, or a CAS
      raced) -- REST maps it to 422 exactly as ``/api/nodes`` already does
    - the authorization exceptions, which are NEVER absorbed: the builder
      re-runs ``authorize``, and a registry that went down between the two
      checks raises a bare ``RuntimeError`` from ``write_gate.authorize``.

    Only ``GraphSchemaMigrationRequired`` and ``GraphWriteUnavailable`` are
    turned into a receipt status. Catching by a wider class (``RuntimeError``,
    ``Exception``) would swallow that registry failure and the identity
    conflict along with it. The narrow pair is safe because neither is an
    ancestor of ``PackNotFoundError`` (LookupError), ``PackForbiddenError``
    (PermissionError), ``ValueError`` or ``NodeIdentityConflict`` -- it is the
    inheritance graph that makes the boundary hold, not a claim that the set of
    exceptions escaping ``add_node`` is finite (it is not).
    """
    from opencrab.ontology.builder import OntologyBuilder, store_write_succeeded

    if not write_graph:
        # `pack_fork` copies nodes itself, before the sources (its step 14 vs
        # step 16), and with the ORIGINAL remapped properties. Writing the node
        # again from here would overwrite that copy with a freshly built one.
        # Recorded rather than silently omitted, mirroring `add_node`'s own
        # `write_vector=False` wording.
        receipt["stores"]["graph"] = _GRAPH_SKIPPED_FORK
        return True

    rows = _existing_node_rows(graph, source_id)

    if _node_leg_skipped(source_id, rows):
        # See `_node_leg_skipped`: no node is created for an over-budget id.
        receipt["stores"]["graph"] = _GRAPH_SKIPPED_LONG_ID
        return True

    # Properties are REPLACED, not merged (design v13 §4.2). The node is a
    # projection of the source, so it mirrors the latest source write: a
    # re-ingest whose metadata has no `title` leaves a node with no `title`.
    # A retry of the same text corrects nothing, so its caller gives the
    # properties and the token of one read (#1472).
    node_props, digest = kept_node or (None, _node_digest(graph, source_id, rows))
    if node_props is None:
        node_props = _source_node_props(text, meta, pack_id)
    builder = OntologyBuilder(graph, docs, sql, vec=vector)
    try:
        node_receipt = builder.add_node(
            space=_SOURCE_NODE_SPACE,
            node_type=_SOURCE_NODE_TYPE,
            node_id=source_id,
            properties=dict(node_props),
            pack_id=pack_id,
            origin=origin,
            fork_copy=fork_copy,
            create_load=create_load,
            # The vector for this id is written once, by `hybrid.ingest` below,
            # with the SOURCE's metadata (user_id/source_id/space). The
            # builder's own vector leg would overwrite that same id with the
            # node summary text and node-shaped metadata. `pack_ingest`'s
            # text_as_node=True branch makes the mirror-image call for the same
            # reason.
            write_vector=False,
            # The CAS token of an existing row of this type (see `_node_digest`).
            _expected_current_digest=digest,
            _expected_pack_incarnation=expected_pack_incarnation,
        )
    except (GraphSchemaMigrationRequired, GraphWriteUnavailable) as exc:
        # Operational failure of the system of record -- reported, not raised,
        # so the #158 "callers read the receipt" contract keeps holding. A
        # store that is merely legacy/partial or has lost its write capability
        # is a deployment state, not a client error.
        receipt["stores"]["graph"] = f"error: {receipt_text(exc)}"
        receipt["refused"] = REFUSED_GRAPH_UNAVAILABLE
        return False

    node_stores = node_receipt.get("stores") or {}
    for key, status in node_stores.items():
        # The builder's vector leg is off, so its status is always "skipped (raw
        # copy)". ``stores["vector"]`` of this receipt is the SOURCE's vector
        # leg, which runs after this one. The node status must not stand in for
        # it. Every other key is meaningful: `graph`, `docs` (the doc_nodes row, NOT this
        # module's `documents`, which is the doc_sources row) and `sql`.
        if key != "vector":
            receipt["stores"][key] = status
    return store_write_succeeded(node_stores, "graph")


def _principal() -> Any:
    from opencrab.auth import current_principal

    return current_principal()
