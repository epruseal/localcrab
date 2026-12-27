"""
Ontology Builder.

High-level API for adding nodes and edges to the multi-store ontology.
Validates against the MetaOntology grammar before writing to any store.
Writes to the graph, document and (optionally) vector stores in
a best-effort fan-out pattern — individual store failures are logged but do
not abort the operation. The graph is the exception: it is the system of
record, so a graph write that did not land stops the other legs (#495, see
``OntologyBuilder.add_node``). The ``stores`` map in the response keys results by
role (``graph``/``docs``/``sql``/``vector``), not by backend product, so the
status is meaningful regardless of the backend in use. ``sql`` always reads
``REGISTRY_NOT_WRITTEN``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opencrab.common.graph_identity import (
    EdgeIdentityConflict,
    GraphPropertyValidationError,
    GraphReadCapabilityUnavailable,
    GraphSchemaMigrationRequired,
    GraphWriteUnavailable,
    NodeIdentityConflict,
    canonical_edge_digest,
    canonical_node_digest,
    normalize_edge_properties,
    prepare_node,
)
from opencrab.common.pack_tags import LEGACY_PACK_ALIAS_KEY, canonicalize_pack_alias
from opencrab.common.timefmt import now_iso
from opencrab.grammar import causal
from opencrab.grammar.manifest import node_space
from opencrab.grammar.validator import property_refusal, validate_edge, validate_node
from opencrab.observability.db_errors import redacted_chain_text
from opencrab.observability.error_origin import receipt_text, type_or_action
from opencrab.ontology import claim_status, property_patch
from opencrab.pack.ownership import in_open_unit, record_pack_write
from opencrab.pack.request_items import item_problem, text_problem
from opencrab.pack.write_gate import (
    CONFLICT_FOREIGN,
    CONFLICT_UNVERIFIABLE,
    EDGE_STAMPED,
    NODE_STAMPED,
    IdentityUnverifiableError,
    authorize,
    authorize_create_load,
    authorize_fork_copy,
    edge_identity_conflict,
    edge_space_mismatch,
    identity_rejection,
    node_identity_conflict,
    relation_limit_warnings,
    resolved_endpoint,
    stamp,
)
from opencrab.stores._graph_protocol import GraphStoreExtended
from opencrab.stores._pg_uow import common_pg_uow
from opencrab.stores._prepared_embeddings import embedded_first, missing_under_lock
from opencrab.stores._single_file import (
    PackWriteRejectedError,
    RollbackOnlyError,
    is_single_file,
    refused_field,
)
from opencrab.stores.sql_store import SQLStore, shared_write_unit
from opencrab.versions.owned import is_reserved, reject_reserved, version_owned_now

logger = logging.getLogger(__name__)

# #495: receipt statuses for the legs after a graph write that did not land.
# SKIPPED: the graph positively does not hold this write. UNKNOWN: the graph
# could not be asked. UNKNOWN keeps the "error: " prefix on purpose, so that
# store_write_failures() lists the missing legs for a caller that later
# confirms the graph through its own re-probe (pack_create's anchor path).
SKIPPED_GRAPH_WRITE_FAILED = "skipped (graph write failed)"
GRAPH_STATE_UNKNOWN = "error: graph state unknown"
# 감사 행은 그래프가 이번에 저장한 쓰기에만 남긴다(#946, #1078). 남기지 않은 까닭이다.
AUDIT_GRAPH_UNCONFIRMED = "skipped (graph write not confirmed)"
AUDIT_EDGE_UNCHANGED = "skipped (edge unchanged)"
AUDIT_MISSING_NODE = "skipped (missing node)"
# The pack loader records the load, not each row (#1197).
AUDIT_PACK_LOAD = "skipped (pack load)"
# 노드와 엣지의 등록부(ontology_nodes, ontology_edges)에는 쓰지 않는다(#635). 읽는 곳이 없고, 그래프와 어긋나면
# 진단과 삭제를 방해했다. 표와 옛 행은 남는다. 응답의 모양을 지키려고 ``sql``은 남긴다.
REGISTRY_NOT_WRITTEN = "skipped (registry not written)"
# 같은 팩의 원문이 그 id의 벡터 칸을 쓴다(#529, #1165). 노드의 글로 바꾸지 않는다.
VECTOR_OF_SOURCE = "skipped (the source with this id owns the vector)"


def _safe_store_status(exc: Exception) -> str:
    """Per-store write-failure marker for the `stores` receipt map.

    Never embeds `str(exc)` -- only the exception's type name, a static
    Python identifier, never backend/driver text, a path, or an object
    repr. Keeps the literal `"error: "` prefix (colon included) the OLD
    `f"error: {exc}"` shape used: `store_write_failures()` (this module)
    detects a per-store failure via `status.startswith("error:")`, and
    changing that prefix would silently stop this new failure shape from
    being recognized there. 독립 호출의 경고는 기존 예외 정보를 유지한다.
    예외: 임베딩 준비 실패와 벡터 쓰기 실패의 경고는 예외 형 연쇄만 싣는다(#906).
    로더 내부 표식이 켜진 경로는 고정 사유 코드만 기록한다.
    ``OperatorActionError``는 이 저장소가 쓴 고정 문장이므로 형 이름 뒤에 싣는다(#947).
    """
    return f"error: {type_or_action(exc)}"


def vector_hold(docs: Any, node_id: str, pack_id: str) -> str | None:
    """이 노드의 벡터를 쓰지 않을 까닭. 영수증의 ``vector``에 적는 상태이고, 써도 되면 ``None``이다(#1165).

    같은 팩의 원문이 그 id를 쓰면 칸은 원문의 것이다. 원문을 읽지 못하면 원문이 있는지 모르므로 쓰지 않고
    실패로 적는다. 그래프와 문서의 쓰기는 막지 않는다. 문서 저장소가 없는 구성에는 원문도 없다.
    """
    from opencrab.pack.ownership import same_pack_source

    if docs is None:
        return None
    try:
        return VECTOR_OF_SOURCE if same_pack_source(docs, node_id, pack_id) else None
    except Exception as exc:  # noqa: BLE001 -- 원문이 없다고 볼 수 없다.
        logger.warning("node vector not written, source read failed: %s", type_or_action(exc))
        return _safe_store_status(exc)


def discard_failed_vector(vec: Any, node_id: str, pack_id: str, text: str) -> None:
    """저장한 글이 바뀌었는데 벡터를 쓰지 못한 칸에서 옛 글의 벡터를 지운다(#1358).

    입력 파일에 있는 행은 다음 증분 적재가 채운다. 도구로 쓴 행은 같은 요청을 다시 보내야 채워진다.
    ``text``를 저장한 뒤에만 부른다. 단일 파일과 한 거래로 쓰는 PostgreSQL은 거래를 되돌리므로 건드리지 않는다.
    """
    if is_single_file(vec) or common_pg_uow(vec) is not None:
        return
    try:
        vector = vec.get_by_id(node_id)
        if vector is not None and vector["document"] != text:
            vec.delete([node_id], pack_id=pack_id)
    except Exception:  # noqa: BLE001 -- 원래 쓰기의 오류만 보고한다.
        pass


def node_vector_metadata(space: str, node_id: str, pack_id: str) -> dict[str, Any]:
    """노드 벡터의 메타데이터. ``space``는 공간으로 거르는 질의가 읽는다(#51)."""
    return {"pack_id": pack_id, "source": pack_id, "node_id": node_id, "space": space}


def _edge_receipt(from_space: str, from_id: str, relation: str, to_space: str, to_id: str) -> dict[str, Any]:
    return {
        "from": {"space": from_space, "id": from_id},
        "relation": relation,
        "to": {"space": to_space, "id": to_id},
        "receipt_id": f"rcpt_{uuid.uuid4().hex[:12]}",
        "receipt_ts": now_iso(),
        "stores": {},
    }


def _unavailable_node_stores() -> dict[str, str]:
    return {
        "graph": "unavailable", "docs": "skipped (graph unavailable)", "sql": REGISTRY_NOT_WRITTEN,
        "vector": "skipped (graph unavailable)", "audit": "skipped (graph unavailable)",
    }


def _unavailable_edge_stores() -> dict[str, str]:
    return {"graph": "unavailable", "docs": "skipped (graph unavailable)", "sql": REGISTRY_NOT_WRITTEN}


def _stamped_edge_properties(
    properties: dict[str, Any] | None, *, principal: Any, pack_id: str, origin: str
) -> dict[str, Any]:
    """``add_edge``가 그래프에 넘기는 속성. ``unchanged_edges``도 같은 값으로 견준다."""
    props = stamp(
        properties, principal=principal, pack_id=pack_id, keys=EDGE_STAMPED,
        origin=origin,
    )
    canonicalize_pack_alias(props)          # #171 — see add_node
    return props


def validate_node_input(
    properties: dict[str, Any] | None,
    *,
    space: str,
    node_type: str,
    principal: Any,
    pack_id: str,
    origin: str,
    patch: bool = False,
) -> dict[str, Any]:
    """The checks of ``add_node`` that read no store, and the stamped properties (#661).

    ``add_node`` runs this before its first probe. ``preflight_source_write``
    runs the same function, so a caller that has to refuse a request before it
    creates a pack row cannot disagree with the write about the checks in
    this function.
    Raises ``ValueError`` and writes nothing.
    """
    # Stamping must run BEFORE canonicalize_pack_alias (#148): that helper
    # rewrites pack tags in place, so a stamp running after it can no longer see
    # what the caller asked for and a forged pack_id would pass silently.
    # `stamp` returns a NEW dict, so the caller's properties stay unchanged.
    props = stamp(
        properties, principal=principal, pack_id=pack_id, keys=("pack_id",) if patch else NODE_STAMPED,
        origin=origin,
    )

    # Ownership-tag invariant (#171): a row cannot carry `pack` and a truthy
    # `pack_id` with different values. This is the funnel every graph/doc/vector
    # node write reaches (MCP, REST, pack ingest, pack loader), so the check
    # belongs here rather than in each entry point.
    # Only an unchanged patch can still carry a stored alias.
    if not patch:
        canonicalize_pack_alias(props)

    # Grammar validation FIRST -- before any probe. `node_type` is
    # caller-controlled on the REST /api/nodes and MCP ontology_add_node
    # paths, so no store may see a value the whitelist did not accept.
    # Validation is pure and cheap; it belongs in front.
    check = validate_node(space, node_type, props)
    if patch and not check.valid:
        # The full grammar error can quote a stored value that the caller did not send.
        if check.reason and check.reason[0] == "property":
            if check.reason[2] == "required":
                raise ValueError(f"Required field '{check.reason[1]}' is missing.")
            raise ValueError(property_refusal(check.reason))
        raise ValueError("The stored node type or space is invalid. Check the installed schemas.")
    check.raise_node_grammar_error()
    return props


def refuse_new_node(
    space: str, node_type: str, node_id: str, properties: dict[str, Any] | None, *, principal: Any, pack_id: str,
) -> None:
    """새 팩에 쓰는 클라이언트의 노드를 ``add_node``가 저장소를 읽지 않고 거부할 것이면 그 예외를 낸다(#1169).

    ``resolve_write_pack``의 ``admit``이 기본 팩을 만들기 전에 부른다.
    """
    reject_reserved(node_id)
    props = validate_node_input(
        properties, space=space, node_type=node_type, principal=principal, pack_id=pack_id, origin="client")
    claim_status.refuse_new_promoted(node_type, props)


def refuse_absent_promoted(graph: Any, node_type: str, node_id: str, props: dict[str, Any], pack_id: str) -> None:
    """Refuse a ``promoted`` claim of a client that this pack does not have (#1090).

    The identity rule decides for a node that this pack has: the same claim again succeeds. A node
    of another pack gets the answer of an absent one. When the graph cannot be read, the answer is
    not known, so the exception is the one for an owner that cannot be read (#1184).
    """
    if not claim_status.is_promoted(node_type, props):
        return
    try:
        stored = graph.get_node_by_id_scoped(node_id, [pack_id]) is not None
    except Exception as exc:  # noqa: BLE001 -- the write is refused, so nothing is lost
        logger.warning("graph node read failed for %s: %s", node_id, type_or_action(exc))
        raise identity_rejection("node", node_id, CONFLICT_UNVERIFIABLE) from None
    if not stored:
        claim_status.refuse_new_promoted(node_type, props)


def refuse_new_edge(
    from_space: str, from_id: str, relation: str, to_space: str, properties: dict[str, Any] | None,
    *, principal: Any, pack_id: str,
) -> None:
    """``refuse_new_node``의 엣지 쪽이다. 끝점이 있는지는 보지 않는다."""
    validate_edge(from_space, to_space, relation).raise_if_invalid()
    reject_reserved(from_id)
    _stamped_edge_properties(properties, principal=principal, pack_id=pack_id, origin="client")


def node_write_conflict(
    graph: Any, node_type: str, node_id: str, props: dict[str, Any], space: str
) -> NodeIdentityConflict | None:
    """그래프가 이 노드를 신원 충돌로 거부하면 그 예외다. 임베딩하기 전에 읽어 본다(#331).

    읽기로 판정할 수 없으면 ``None``이다. 판정은 그래프 쓰기가 다시 한다.
    """
    if graph is None or not graph.available:
        return None
    try:
        # 쓰기를 받지 않는 그래프는 그 이유를 먼저 알린다. 그 오류는 그래프 쓰기가 낸다.
        found = graph.node_write_conflict(node_type, node_id, props, space)
    except Exception:  # noqa: BLE001 -- 그래프 쓰기가 같은 오류를 정해진 자리에서 낸다.
        return None
    return found if isinstance(found, NodeIdentityConflict) else None


@dataclass(frozen=True)
class StoredNode:
    """The properties to write and the digest of the original graph row."""

    node_id: str
    node_type: str
    space: str
    pack_id: str
    properties: dict[str, Any]
    digest: str

    def text(self) -> str:
        from opencrab.ontology.bm25 import _node_text

        return _node_text({"node_id": self.node_id, "node_type": self.node_type, "properties": self.properties})


@dataclass(frozen=True)
class ClaimStatusChange(StoredNode):
    before: str
    after: str


@dataclass(frozen=True)
class NodePropertyChange(StoredNode):
    changed: dict[str, Any]
    source: bool


def _node_copies_saved(stores: dict[str, Any]) -> bool:
    return store_write_succeeded(stores, "docs") and (
        stores.get("vector") == VECTOR_OF_SOURCE or store_write_succeeded(stores, "vector"))


def _missed_node_store(stores: dict[str, Any]) -> bool:
    """An unavailable store also needs a retry."""
    return bool(store_write_failures(stores)) or not _node_copies_saved(stores)


class OntologyBuilder:
    """Coordinates multi-store writes for ontology nodes and edges."""

    def __init__(
        self,
        graph: GraphStoreExtended,
        docs: Any,
        sql: SQLStore,
        vec: Any = None,
    ) -> None:
        self._graph = graph
        self._docs = docs
        self._sql = sql
        self._vec = vec  # Optional vector store — if provided, add_node embeds each node

    @staticmethod
    def _raise_graph_gate(exc: RuntimeError) -> None:
        if str(exc) in {
            "graph schema requires issue80 migration before writes",
            "graph schema is unavailable: migration required",
        }:
            raise exc

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------

    def add_node(
        self,
        space: str,
        node_type: str,
        node_id: str,
        properties: dict[str, Any] | None = None,
        *,
        pack_id: str,
        origin: str = "client",
        pack_anchor: bool = False,
        fork_copy: bool = False,
        create_load: bool = False,
        write_vector: bool = True,
        _allow_ready_anchor: bool = False,
        _expected_current_digest: str | None = None,
        _atomic_inner: bool = False,
        _precomputed_vector: Any = None,
        _expected_pack_incarnation: str | None = None,
        _loader_write: bool = False,
        _row_audit: bool = True,
        _audit_details: dict[str, Any] | None = None,
        _vector_hold: str | None = None,
        _patch: bool = False,
    ) -> dict[str, Any]:
        """
        Add a node in all stores.

        The same content again is a success and completes a store that an earlier call
        missed. A stored node with other content is refused with ``NodeIdentityConflict``
        and does not change (#1170). The pack loader replaces one with
        ``_expected_current_digest``.

        ``origin="server"`` is for replaying data this server previously wrote
        -- the pack loader restoring its own dump. A dump can carry an
        ``owner_id`` stamped by a past server (or by the same server before a
        re-init under a new user); treating that as a forged client value
        rejects the node and silently drops it from the reload. An authorized
        call that reaches this write overwrites it with the current principal.
        This parameter does not require an incremental `same` row to write,
        converge owner stamps, or transfer pack ownership. Every
        client-reachable path keeps the default.

        ``pack_anchor`` (#170) opts into writing ONE
        specific node: the pack's own graph anchor. When True, the call must
        ALSO be shaped exactly like that anchor write -- ``space ==
        "resource"``, ``node_type == "Dataset"``, and ``node_id ==
        ownership.anchor_node_id(pack_id)`` -- or it raises ``ValueError``
        before authorization even runs. This parameter opens nothing else:
        not a second node in the same ``creating`` pack, not any node in a
        ``partial`` pack (those never reach this branch's
        ``allowed_statuses``).

        Three call sites pass it, and they do not all write in the same
        lifecycle window:

        - ``pack_create`` (``opencrab/mcp/tools/pack.py``) -- ``creating``,
          the first write of the creation, before the content load (#939).
        - ``fork_pack`` (``opencrab/pack/fork.py``, #201) -- ``creating``
          too, also before it copies the content.
        - ``ensure_anchor`` (``opencrab/pack/lifecycle.py``, #194) --
          ``ready``, rebuilding an anchor an already-published pack lost.
          It is the only caller that sets ``_allow_ready_anchor``.

        Everything else -- including the pack loader and every ordinary
        ``ontology_add_node``/REST call -- leaves it at the default False.

        ``_allow_ready_anchor`` (#194) is internal, and it does NOT widen
        the gate: it swaps this branch's ``creating``-only status set for
        ``authorize``'s own default of ``ready``. It exists so that an
        anchor write says out loud which lifecycle window it belongs to,
        rather than reading as an ordinary write that happens to land on an
        anchor-shaped node. ``ensure_anchor`` gates on ``ready`` before it
        ever gets here, so no other status is reachable through it.

        ``fork_copy`` (design v7 §4-C-2) is the second, narrower, opt-in:
        when True, authorization goes through
        ``write_gate.authorize_fork_copy`` instead of ``authorize``, which
        widens the allowed status to the pack's own ``creating`` window
        (and only when that row was reserved BY a fork -- see that
        function's docstring). Everything else about the write --
        identity guard, stamping, grammar validation, the "graph
        unavailable => write nothing" contract -- is unchanged. The only
        intended caller is ``opencrab/pack/fork.py``.

        ``create_load`` (#939) is the same kind of opt-in for the first
        content load of ``pack_create`` and
        ``pack_ingest(create_if_missing=True)``. Authorization goes through
        ``write_gate.authorize_create_load``. The only intended caller is
        ``_ingest_into_pack`` in ``opencrab/mcp/tools/pack.py``.

        When a source of the same pack has this id, the vector of the id is
        the vector of the source (#529). Then the graph and the document
        are written, and ``stores["vector"]`` is
        ``VECTOR_OF_SOURCE``. This is not a failure. When the source cannot be
        read, the vector is not written and its status is an error (#1165).
        ``_vector_hold`` is for a caller that made this check: the status to
        report, or ``""`` when the vector can be written.

        ``write_vector`` (design v7 §4-C-3), default True, is not a gate
        opt-in: when False the vector leg is skipped entirely and the receipt
        records ``"skipped (raw copy)"`` under ``stores["vector"]`` instead
        of attempting a write. It exists because this leg unconditionally
        calls ``upsert_texts`` -- which re-embeds -- and issue #200
        forbids re-embedding a fork; fork imports the original vectors raw
        instead and sets this to False only on its own node-copy call
        (never on the anchor write, which needs a fresh embedding for its
        own title/description).

        Graph failure (#495). When the graph leg does not return "ok", the
        builder asks the graph whether it holds exactly this write
        (``get_node_digest`` against the ``prepare_node`` digest):

        - held (the commit landed, then the call raised): the doc and
          vector legs run as usual; ``stores["graph"]`` keeps its
          "error: ..." status. The audit leg reads ``AUDIT_GRAPH_UNCONFIRMED``
          and writes no row (#946).
        - not held: those three legs read ``SKIPPED_GRAPH_WRITE_FAILED`` and
          nothing else is written.
        - unknown (the read raised, or the store has no digest read): those
          three legs read ``GRAPH_STATE_UNKNOWN`` and nothing else is written.

        Accepted window (lead ruling on #495): a reclassify that commits,
        then raises, and whose digest read also fails, leaves the graph on
        the new type and the doc row on the old one. The receipt carries
        ``GRAPH_STATE_UNKNOWN``. ``scripts/reconcile_doc_graph_nodes.py``
        diagnosis lists the id as ``node_type_mismatch``. To recover, resend
        the write with the CURRENT graph digest as
        ``_expected_current_digest``: the graph accepts it idempotently and
        the doc leg runs. A resend with the old digest is refused by the
        CAS check and writes nothing. A pack loader rerun reads the digest
        again, so it recovers the same way.

        Parameters
        ----------
        space:
            MetaOntology space identifier (e.g. "subject", "resource").
        node_type:
            Node type label (e.g. "User", "Document").
        node_id:
            Stable unique identifier for the node.
        properties:
            Arbitrary key/value properties for the node.

        Returns
        -------
        dict with operation status and node data.

        Raises
        ------
        ValueError
            If the space/node_type combination is invalid, or (when
            ``pack_anchor=True``) the call does not match the pack's own
            anchor shape.
        """
        from opencrab.auth import current_principal
        from opencrab.pack.ownership import (
            PACK_STATUS_CREATING,
            PACK_STATUS_READY,
            anchor_node_id,
        )

        # The gate, in this order and no other (#148). Stamping must run
        # BEFORE canonicalize_pack_alias: that helper rewrites pack tags in
        # place, so a stamp running after it can no longer see what the caller
        # actually asked for and a forged pack_id would pass silently.
        # `stamp` returns a NEW dict -- unlike the pre-#148 code this no longer
        # mutates the caller's properties.
        principal = current_principal()
        if create_load and (pack_anchor or fork_copy):
            # Same rule as the pair below: one opening for each call.
            raise ValueError(
                "create_load is mutually exclusive with pack_anchor and fork_copy"
            )
        if pack_anchor and fork_copy:
            # These two opt-ins are mutually exclusive, and the combination
            # only became expressible when #194 and #201 landed in the same
            # function -- nothing has ever exercised it. Refusing beats
            # picking a winner, because the dispatch below would let the
            # anchor branch shadow `fork_copy` silently, and the gate it
            # shadows (`authorize_fork_copy`) is the STRICTER of the two:
            # it additionally requires the row to carry `forked_from`. A
            # future caller adding the fork opt-in "for consistency" to
            # fork's own anchor write would drop that requirement with no
            # signal at all. The reverse pairing needs no guard: when
            # `pack_anchor` is False the fork branch wins, and it is the
            # narrower gate, so what gets dropped fails closed.
            #
            # Raised here, before authorization, for the same reason as the
            # shape check below: a request that does not make sense must not
            # learn the pack's authorization state first.
            raise ValueError(
                "pack_anchor and fork_copy are mutually exclusive: a fork's "
                "own anchor write goes through the anchor path (#170), its "
                "content copy through the fork path (#201)"
            )
        if pack_anchor:
            # Shape check BEFORE authorize (#170): a caller whose request
            # doesn't even look like an anchor write must not learn anything
            # about the pack's authorization state first. Checked against
            # this call's OWN pack_id only -- never another pack's -- so the
            # error message cannot leak anything about a different pack.
            expected_node_id = anchor_node_id(pack_id)
            mismatches = []
            if space != "resource":
                mismatches.append(f"space must be 'resource', got {space!r}")
            if node_type != "Dataset":
                mismatches.append(f"node_type must be 'Dataset', got {node_type!r}")
            if node_id != expected_node_id:
                mismatches.append("node_id does not match this pack's anchor id")
            if mismatches:
                raise ValueError(
                    "pack_anchor=True requires this pack's own anchor node "
                    "shape: " + "; ".join(mismatches)
                )
            if _allow_ready_anchor:
                # `ready` ONLY -- deliberately not `ready` plus `creating`.
                # #201 opened `creating` to fork's bulk copy but bolted a
                # `forked_from` requirement onto it precisely so that the
                # opening could not become a general "write into any
                # creating pack of mine" door. Letting this branch accept
                # `creating` would reopen exactly that door for the anchor
                # node, with no equivalent requirement, and nothing needs
                # it: `ensure_anchor` refuses every non-`ready` pack before
                # it reaches this call.
                pack_row = authorize(
                    self._sql,
                    principal,
                    pack_id,
                    allowed_statuses=(PACK_STATUS_READY,),
                )
            else:
                pack_row = authorize(self._sql, principal, pack_id, allowed_statuses=(PACK_STATUS_CREATING,))
        elif fork_copy:
            pack_row = authorize_fork_copy(self._sql, principal, pack_id)
        elif create_load:
            pack_row = authorize_create_load(self._sql, principal, pack_id)
        else:
            pack_row = authorize(self._sql, principal, pack_id)
        # 판본 소유 id의 접두사는 판본 쓰기만 쓴다(#808 계약 W-07).
        reject_reserved(node_id)
        props = validate_node_input(
            properties, space=space, node_type=node_type,
            principal=principal, pack_id=pack_id, origin=origin, patch=_patch,
        )
        if origin == "client":
            refuse_absent_promoted(self._graph, node_type, node_id, props, pack_id)

        # Identity slot guard (#146, promoted to the gate in #148). Node
        # identity is not qualified by pack on any backend, so writing an id
        # that already lives in another pack takes that pack's slot. Checked
        # here rather than at each entry point because every one of them --
        # MCP, REST, CLI, the loader, crabharness -- lands on this call.
        reason = node_identity_conflict(
            self._graph, self._docs, self._vec,
            space=space, node_type=node_type, node_id=node_id, pack_id=pack_id,
        )
        if reason:
            if _patch and reason == CONFLICT_FOREIGN and self._graph.get_node_digest(node_id) != _expected_current_digest:
                raise NodeIdentityConflict(property_patch.STALE_NODE)
            raise identity_rejection("node", node_id, reason)

        embeds = write_vector and not _atomic_inner and self._vec is not None and self._vec.available
        if embeds and _expected_current_digest is None and (
            conflict := node_write_conflict(self._graph, node_type, node_id, props, space)
        ):
            raise conflict
        from opencrab.ontology.bm25 import _node_text

        text = _node_text({"node_id": node_id, "node_type": node_type, "properties": props})
        # A patch already checked the source under the write lock, including for empty text.
        if not _patch and _vector_hold is None and embeds and text.strip():
            _vector_hold = vector_hold(self._docs, node_id, pack_id)
        if _vector_hold:
            write_vector = embeds = False
        if _patch and embeds and text.strip() and missing_under_lock(self._vec, text):
            raise NodeIdentityConflict(property_patch.STALE_NODE)

        required = [self._graph, self._docs, self._sql]
        if self._vec is not None:
            required.append(self._vec)
        pg_uow = common_pg_uow(*required)
        if not _atomic_inner and (pg_uow is not None or is_single_file(*required)):
            shared = self._sql.shared_file
            incarnation = _expected_pack_incarnation
            if incarnation is None and shared is not None:
                incarnation = shared.pack_incarnation(pack_id)
            active = pg_uow.active if pg_uow is not None else shared.in_unit_of_work
            if active and write_vector:
                raise RuntimeError("builder vector must be prepared before the shared unit")
            prepared = None
            if write_vector and self._vec is not None and self._vec.available:
                if text.strip():
                    try:
                        prepared = self._vec.prepare_upsert_vectors([text])
                    except Exception as exc:
                        if _loader_write:
                            logger.warning("노드 쓰기 %s/%s/%s reason=embedding_preparation_failed", space, node_type, node_id)
                        else:
                            # #906: 임베딩 백엔드의 문장은 경로, 호스트, URL을 담을 수 있다. 예외 형 연쇄만
                            # 싣고 추적은 싣지 않는다.
                            logger.warning("Node embedding preparation failed: %s", redacted_chain_text(exc))
                        return {
                            "node_id": node_id, "space": space, "node_type": node_type,
                            "properties": props, "receipt_id": f"rcpt_{uuid.uuid4().hex[:12]}",
                            "receipt_ts": now_iso(),
                            "stores": {"graph": "error: rolled back", "docs": "error: rolled back",
                                       "sql": REGISTRY_NOT_WRITTEN, "audit": "error: rolled back",
                                       "vector": _safe_store_status(exc)},
                        }
            output = None
            try:
                manager = pg_uow.unit_of_work() if pg_uow is not None else shared_write_unit(self._sql, safe_log=_loader_write)
                with manager:
                    if pg_uow is not None:
                        pg_uow.lock_pack(pack_id, graph=self._graph)
                    if _loader_write and shared is not None:
                        shared.require_write_layout(
                            node_indexes=True, docs=self._docs, graph=self._graph, vec=self._vec,
                        )
                    if incarnation is not None:
                        shared.validate_pack_writes({pack_id: incarnation})
                        shared._uow.requested_pack = pack_id
                    output = self.add_node(
                        space, node_type, node_id, properties, pack_id=pack_id, origin=origin,
                        pack_anchor=pack_anchor, fork_copy=fork_copy, create_load=create_load,
                        write_vector=write_vector, _vector_hold=_vector_hold, _patch=_patch,
                        _allow_ready_anchor=_allow_ready_anchor,
                        _expected_current_digest=_expected_current_digest,
                        _atomic_inner=True, _precomputed_vector=prepared,
                        _expected_pack_incarnation=incarnation,
                        _loader_write=_loader_write, _row_audit=_row_audit, _audit_details=_audit_details,
                    )
                    stores = output["stores"]
                    mandatory = ["graph", "docs"]
                    if _patch:
                        mandatory.append("audit")
                    if self._vec is not None and write_vector:
                        mandatory.append("vector")
                    if any(not store_write_succeeded(stores, key) and not (
                        key == "vector" and stores.get(key) == "skipped (no text)"
                    ) for key in mandatory):
                        (pg_uow if pg_uow is not None else shared).mark_rollback_only()
                        for key, status in stores.items():
                            if store_write_succeeded({key: status}, key):
                                stores[key] = "error: rolled back"
            except PackWriteRejectedError as exc:
                return {
                    "node_id": node_id, "space": space, "node_type": node_type,
                    "properties": props, "receipt_id": f"rcpt_{uuid.uuid4().hex[:12]}",
                    "receipt_ts": now_iso(),
                    "stores": {**dict.fromkeys(("graph", "docs", "audit", "vector"), "error: rolled back"),
                               "sql": REGISTRY_NOT_WRITTEN},
                    **refused_field(exc),
                }
            except RollbackOnlyError:
                if output is None:
                    raise
                for key, status in output["stores"].items():
                    if store_write_succeeded({key: status}, key):
                        output["stores"][key] = "error: rolled back"
            return output

        embeds = embeds and bool(text.strip()) and self._graph is not None and self._graph.available
        with embedded_first(self._vec if embeds else None, [text]):
            return self._write_node_legs(
                principal, space, node_type, node_id, props, text, pack_id=pack_id, pack_row=pack_row,
                pack_anchor=pack_anchor, write_vector=write_vector, _vector_hold=_vector_hold, _patch=_patch,
                _expected_current_digest=_expected_current_digest, _atomic_inner=_atomic_inner,
                _precomputed_vector=_precomputed_vector, _loader_write=_loader_write, _row_audit=_row_audit,
                _audit_details=_audit_details,
            )

    def _write_node_legs(
        self,
        principal: Any,
        space: str,
        node_type: str,
        node_id: str,
        props: dict[str, Any],
        text: str,
        *,
        pack_id: str,
        pack_row: dict[str, Any],
        pack_anchor: bool,
        write_vector: bool,
        _vector_hold: str | None,
        _patch: bool,
        _expected_current_digest: str | None,
        _atomic_inner: bool,
        _precomputed_vector: Any,
        _loader_write: bool,
        _row_audit: bool,
        _audit_details: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """검사를 마친 노드를 저장소마다 차례로 쓴다. 실패는 영수증에 적는다."""
        receipt_id = f"rcpt_{uuid.uuid4().hex[:12]}"
        receipt_ts = now_iso()

        output: dict[str, Any] = {
            "node_id": node_id,
            "space": space,
            "node_type": node_type,
            "properties": props,
            "receipt_id": receipt_id,
            "receipt_ts": receipt_ts,
            "stores": {},
        }

        # Graph is the system of record. When it is down, refuse the whole
        # write instead of fanning out to the optional stores (#146 follow-up):
        # a doc/vector row with no graph node is invisible to graph reads
        # (BM25 still finds the doc row) and has to be reconciled by hand. Returned as a receipt
        # rather than raised so the #158 contract ("callers read the receipt")
        # keeps holding.
        if self._graph is None or not self._graph.available:
            output["stores"] = _unavailable_node_stores()
            return output

        # --- Graph write ---
        if self._graph is not None and self._graph.available:
            try:
                if _expected_current_digest is None:
                    node_props = self._graph.upsert_node(
                        node_type=node_type,
                        node_id=node_id,
                        properties=props,
                        space_id=space,
                    )
                else:
                    # A pack reload can legitimately reclassify a node owned
                    # by that same pack.  Global node identity makes
                    # delete-then-upsert unsafe, so use the graph's CAS
                    # reclassification primitive while retaining the normal
                    # document/vector fan-out below.
                    node_props = self._graph.reclassify_node(
                        node_id,
                        expected_current_digest=_expected_current_digest,
                        new_type=node_type,
                        new_properties=props,
                        new_space_id=space,
                    )
                output["stores"]["graph"] = "ok"
                output["node_data"] = node_props
            except (
                NodeIdentityConflict,
                EdgeIdentityConflict,
                GraphSchemaMigrationRequired,
                GraphWriteUnavailable,
                GraphPropertyValidationError,
            ):
                raise
            except RuntimeError as exc:
                self._raise_graph_gate(exc)
                if _loader_write:
                    logger.warning("노드 쓰기 %s/%s/%s reason=graph_write_failed", space, node_type, node_id)
                else:
                    logger.warning("Graph node write failed for %s: %s", node_id, exc)
                output["stores"]["graph"] = _safe_store_status(exc)
            except Exception as exc:
                if _loader_write:
                    logger.warning("노드 쓰기 %s/%s/%s reason=graph_write_failed", space, node_type, node_id)
                else:
                    logger.warning("Graph node write failed for %s: %s", node_id, exc)
                output["stores"]["graph"] = _safe_store_status(exc)
        else:
            output["stores"]["graph"] = "unavailable"

        # #495: a graph write that did not land stops the other legs, unless
        # the graph holds this exact write anyway (ambiguous commit). See the
        # "Graph failure" section of this method's docstring.
        if output["stores"]["graph"] != "ok":
            held = self._graph_holds_node(node_type, node_id, props, space, _safe_log=_loader_write)
            if held is not True:
                leg = SKIPPED_GRAPH_WRITE_FAILED if held is False else GRAPH_STATE_UNKNOWN
                output["stores"].update(dict.fromkeys(("docs", "audit", "vector"), leg), sql=REGISTRY_NOT_WRITTEN)
                return output

        # --- Document write ---
        # #375: the doc-row write (upsert_node_doc) and the audit log write
        # (log_event) used to share this one try block, so a log_event-only
        # failure overwrote an already-successful doc write's status to
        # "error" -- corrupting stores["docs"] for every downstream reader
        # (store_write_failures(), load.py's n_new/n_chg and stale-row
        # cleanup gating, pack.py's added_nodes/partial). The nested
        # try/except/else below keeps the exact control flow this code had
        # before (log_event is still attempted only when upsert_node_doc
        # succeeds) and only splits which store the failure attaches to.
        if self._docs is not None and self._docs.available:
            try:
                doc_id = self._docs.upsert_node_doc(space, node_type, node_id, props)
            except Exception as exc:
                if _loader_write:
                    logger.warning("노드 쓰기 %s/%s/%s reason=doc_write_failed", space, node_type, node_id)
                else:
                    logger.warning("Document node write failed for %s: %s", node_id, exc)
                output["stores"]["docs"] = _safe_store_status(exc)
                output["stores"]["audit"] = "skipped (doc write failed)"
            else:
                # store_write_succeeded() (below in this module) only
                # recognizes exactly "ok" or the "ok (...)" shape (status ==
                # "ok" or status.startswith("ok (")) as success — keep the
                # literal "ok (" (space + open-paren included) if this
                # format ever changes, or this status silently stops being
                # billed.
                output["stores"]["docs"] = f"ok (id={doc_id})"
                try:
                    if output["stores"]["graph"] != "ok":
                        output["stores"]["audit"] = AUDIT_GRAPH_UNCONFIRMED
                    elif not _row_audit:
                        output["stores"]["audit"] = AUDIT_PACK_LOAD
                    else:
                        self._docs.log_event(
                            "node_upsert",
                            subject_id=principal.user_id,
                            details={"space": space, "node_type": node_type, "node_id": node_id, "pack_id": pack_id,
                                     **(_audit_details or {})},
                        )
                        output["stores"]["audit"] = "ok"
                except Exception as exc:
                    logger.warning("Audit log write failed for %s: %s", node_id, exc)
                    output["stores"]["audit"] = _safe_store_status(exc)
        else:
            output["stores"]["docs"] = "unavailable"
            output["stores"]["audit"] = "unavailable"

        output["stores"]["sql"] = REGISTRY_NOT_WRITTEN

        # --- Vector write ---
        if _vector_hold:
            output["stores"]["vector"] = _vector_hold
        elif not write_vector:
            # design v7 §4-C-3: fork's raw node copy imports the original
            # embedding itself later (no re-embedding, #200) -- this leg
            # must not run for that call. Recorded, not silently skipped,
            # so `_fork_leg_ok` (opencrab/pack/fork.py) can require exactly
            # this value rather than treating an untouched "unavailable" as
            # equivalent.
            output["stores"]["vector"] = "skipped (raw copy)"
        elif self._vec is not None and self._vec.available:
            try:
                if text.strip():
                    # `pack_id`가 단일 소유 키다. 폐기한 별칭 `pack`을 보지 않는다(#159).
                    meta = node_vector_metadata(space, node_id, str(props.get("pack_id") or ""))
                    if _atomic_inner and _precomputed_vector is not None:
                        self._vec.upsert_precomputed([text], [meta], [node_id], _precomputed_vector)
                    else:
                        self._vec.upsert_texts(texts=[text], ids=[node_id], metadatas=[meta])
                    output["stores"]["vector"] = "ok"
                elif _patch:
                    self._vec.delete([node_id], pack_id=pack_id)
                    output["stores"]["vector"] = "ok (deleted)"
                else:
                    output["stores"]["vector"] = "skipped (no text)"
            except Exception as exc:
                # 저장된 노드가 이번에 바뀌었을 때만 옛 벡터가 틀린다. 내용이 같으면 속성의 차례가 다르거나
                # 포크가 복사한 벡터여서 글자가 달라도 맞는 벡터다.
                if _expected_current_digest is not None and (
                    prepare_node(node_type, node_id, props, space)[3] != _expected_current_digest
                ):
                    discard_failed_vector(self._vec, node_id, pack_id, text)
                if _loader_write:
                    logger.warning("노드 쓰기 %s/%s/%s reason=vector_write_failed", space, node_type, node_id)
                else:
                    # #906: 이 쓰기가 임베딩을 하므로 임베딩 실패도 여기로 온다. 예외 형 연쇄만 싣는다.
                    logger.warning("Vector node write failed for %s: %s", node_id, redacted_chain_text(exc))
                output["stores"]["vector"] = _safe_store_status(exc)
        else:
            output["stores"]["vector"] = "unavailable"

        if any(store_write_succeeded(output["stores"], key) for key in ("graph", "docs", "vector")):
            # The anchor is the record of the pack itself, not content of it (#504).
            record_pack_write(self._sql, pack_id, ingested=not pack_anchor, row=pack_row)
        logger.info("Node added: %s/%s (%s)", space, node_id, node_type)
        return output

    def _stored_node(self, node_id: str, *, expected: str | None = None) -> StoredNode:
        """Read one visible node and retain only the identity fields that the writer supplied."""
        from opencrab.auth import current_principal
        from opencrab.pack.read_scope import read_scope

        principal = current_principal()
        row = self._graph.get_node_by_id_scoped(node_id, sorted(read_scope(self._sql, principal)))
        if row is None:
            if expected is not None:
                raise NodeIdentityConflict(property_patch.STALE_NODE)
            raise property_patch.NodeNotFoundError(property_patch.NO_NODE)
        if row.get("property_decode_error"):
            raise ValueError("cannot change unreadable node properties")
        node_type = row["node_type"]
        pack_id = str(row.get("pack_id") or "")
        authorize(self._sql, principal, pack_id)
        scoped = {k: v for k, v in row.items() if k != "node_type"}
        digest = self._graph.get_node_digest(node_id)
        if not digest or (expected is not None and digest != expected):
            raise NodeIdentityConflict(property_patch.STALE_NODE)
        if digest != canonical_node_digest(node_type, row.get("space"), scoped):
            # The scoped read hides a legacy property behind the type column.
            raw = self._graph.get_node(node_type, node_id)
            if raw is None or "node_type" not in raw:
                raise NodeIdentityConflict(property_patch.STALE_NODE)
            scoped["node_type"] = raw["node_type"]
            if digest != canonical_node_digest(node_type, row.get("space"), scoped):
                raise NodeIdentityConflict(property_patch.STALE_NODE)
        space = node_space(scoped.get("space"), node_type)
        if not space:
            raise ValueError("cannot determine the stored node space")
        if self._docs is None or not self._docs.available:
            raise IdentityUnverifiableError("Cannot verify the stored node document or source.")
        doc = self._docs.get_node_doc(space, node_id) or {}
        if doc.get("property_decode_error"):
            raise ValueError("cannot change unreadable node properties")
        given = doc.get("properties") or {}
        properties = {key: value for key, value in scoped.items() if key not in ("id", "space") or key in given}
        return StoredNode(node_id, node_type, space, pack_id, properties, digest)

    def node_property_change(
        self, node_id: str, values: dict[str, Any] | None, remove: list[str] | None, *,
        expected: str | None = None, expected_source: bool | None = None,
    ) -> NodePropertyChange:
        """Check the complete result before preparing the embedding and again under the write lock."""
        from opencrab.auth import current_principal
        from opencrab.pack.ownership import anchor_node_id, same_pack_source_record
        from opencrab.pack.source_writer import source_node_fields

        values = {} if values is None else values
        remove = [] if remove is None else remove
        property_patch.check_patch(values, remove, property_patch.NODE_FIELDS)
        if text_problem(node_id) or not node_id:
            raise ValueError("node_id must be a nonempty string")
        if self._graph is None or not self._graph.available:
            raise GraphWriteUnavailable("node update requires the graph store")
        node = self._stored_node(node_id, expected=expected)
        if node_id.startswith("vrev:"):
            raise ValueError("A recorded revision cannot change. Use ontology_record_versions to record a new revision.")
        if is_reserved(node_id):
            raise ValueError("You cannot edit this version-owned node.")
        if node_id == anchor_node_id(node.pack_id):
            raise ValueError(
                "Use opencrab packs set-title for the registry title and description. "
                "To change the anchor text, edit the pack file and run an incremental load."
            )
        if version_owned_now(self._graph, {node_id}):
            raise ValueError("A version owns this node. Use ontology_record_versions.")
        names = values.keys() | set(remove)
        if node.node_type == claim_status.CLAIM and "status" in names:
            raise ValueError("Use ontology_set_claim_status to change the status of a Claim.")
        try:
            record = same_pack_source_record(self._docs, node_id, node.pack_id)
            if record is not None and not isinstance(record.get("text"), str):
                raise ValueError("unreadable source text")
        except Exception as exc:
            raise IdentityUnverifiableError("Cannot verify the source of the stored node.") from exc
        source = record is not None
        if expected_source is not None and source != expected_source:
            raise NodeIdentityConflict(property_patch.STALE_NODE)
        if record is not None and names & source_node_fields(record, node.pack_id, node.space, node.node_type, node.properties):
            raise ValueError("The source controls these properties. Send the source again with pack_ingest.")
        item = {"node_id": node_id, "node_type": node.node_type, "space": node.space}
        props, changed = property_patch.apply_patch("node", item, node.properties, values, remove)
        if changed and LEGACY_PACK_ALIAS_KEY in props:
            changed[LEGACY_PACK_ALIAS_KEY] = props.pop(LEGACY_PACK_ALIAS_KEY)
        if changed and "node_type" in props:
            changed["node_type"] = props.pop("node_type")
        if problem := item_problem("node", {**item, "properties": props}):
            raise ValueError(problem)
        props = validate_node_input(
            props, space=node.space, node_type=node.node_type, principal=current_principal(),
            pack_id=node.pack_id, origin="server", patch=True,
        )
        return NodePropertyChange(node_id, node.node_type, node.space, node.pack_id, props, node.digest, changed, source)

    def update_node_properties(
        self, node_id: str, set: dict[str, Any] | None = None, unset: list[str] | None = None,
    ) -> dict[str, Any]:
        """Compare the first digest and write all stores again, even for an unchanged retry."""
        from opencrab.pack.prepared_write import planned_node_update

        try:
            plan = planned_node_update()
            change = self.node_property_change(
                node_id, set, unset, expected=plan.digest if plan else None, expected_source=plan.source if plan else None,
            )
        except GraphWriteUnavailable:
            return {"stores": _unavailable_node_stores()}
        receipt = self.add_node(
            change.space, change.node_type, node_id, change.properties, pack_id=change.pack_id, origin="server",
            _expected_current_digest=change.digest, _patch=True,
            _vector_hold=VECTOR_OF_SOURCE if change.source else None,
            _audit_details={"changed": sorted(change.changed)},
        )
        result = {key: value for key, value in receipt.items() if key not in ("properties", "node_data")}
        if graph_write_failed(receipt["stores"]):
            return result
        result.update(pack_id=change.pack_id, changed=change.changed)
        if not change.changed:
            result["unchanged"] = True
        if _missed_node_store(receipt["stores"]):
            retry = "Not every store has the new properties. Send the same request again."
            if _node_copies_saved(receipt["stores"]) and not store_write_succeeded(receipt["stores"], "audit"):
                retry = "All properties were saved, but the audit entry failed. A retry cannot recover the original changed names."
            result.update(partial=True, retry=retry)
        return result

    def claim_status_change(self, node_id: str, status: str) -> ClaimStatusChange:
        """Read a stored claim and check the change of its status (#1090). It writes nothing.

        ``set_claim_status`` checks the evidence of a promotion, because that check needs the
        write lock. The digest is read before the properties: when the node changes after
        that, the write finds another digest and refuses.
        """
        from opencrab.auth import current_principal
        from opencrab.pack.read_scope import read_scope

        claim_status.check_name(status)
        principal = current_principal()
        # A node of a pack that the caller cannot read gives the answer of an absent node.
        row = self._graph.get_node_by_id_scoped(node_id, sorted(read_scope(self._sql, principal)))
        if row is None:
            raise claim_status.ClaimNotFoundError("no claim with this node_id")
        if is_reserved(node_id):
            raise claim_status.ClaimStatusError("a recorded revision does not change")
        if row["node_type"] != claim_status.CLAIM:
            raise claim_status.ClaimStatusError("only a node of the type Claim has this status")
        authorize(self._sql, principal, str(row.get("pack_id") or ""))
        digest = self._graph.get_node_digest(node_id)
        stored = self._graph.get_node(claim_status.CLAIM, node_id)
        if stored is None or not digest:
            raise claim_status.ClaimStatusConflictError("the stored claim cannot be read; read it again and retry")
        pack_id = str(stored.get("pack_id") or "")
        before = claim_status.status_of(stored)
        claim_status.check_change(before, status)
        space = stored.get("space") or "claim"
        # The graph adds the id and the space to the properties. The document has them only when the writer gave them.
        row = self._docs.get_node_doc(space, node_id) or {}
        given = row.get("properties") or {}
        properties = {key: value for key, value in stored.items() if key not in ("id", "space") or key in given}
        if before != status:
            properties["status"] = status
        return ClaimStatusChange(
            node_id=node_id, node_type=claim_status.CLAIM, before=before, after=status, space=space, pack_id=pack_id,
            properties=properties, digest=digest,
        )

    def set_claim_status(self, node_id: str, status: str) -> dict[str, Any]:
        """Change the status of a stored claim, and nothing else of it (#1090).

        Call it with the write lock held. The same status again writes the documents and the
        vector again, so a request that some store refused can be sent again. Returns the
        receipt of ``add_node`` with ``previous_status``, ``status`` and notes for the caller.
        Raises ``ClaimStatusError`` when a rule refuses the change, and ``NodeIdentityConflict``
        when the claim changed after it was read. Then nothing was written.
        """
        change = self.claim_status_change(node_id, status)
        if change.before != change.after and change.after == claim_status.PROMOTED:
            claim_status.check_evidence(self._graph, node_id, change.pack_id)
        receipt = self.add_node(
            change.space, claim_status.CLAIM, node_id, change.properties, pack_id=change.pack_id, origin="server",
            _expected_current_digest=change.digest,
            _audit_details={"status_from": change.before, "status_to": change.after},
        )
        stores = receipt["stores"]
        landed = not graph_write_failed(stores)
        missed = _missed_node_store(stores)
        return {
            "node_id": node_id, "pack_id": change.pack_id, "previous_status": change.before,
            "status": change.after if landed else change.before,
            "receipt_id": receipt["receipt_id"], "receipt_ts": receipt["receipt_ts"], "stores": stores,
            **({"refused": receipt["refused"]} if "refused" in receipt else {}),
            **({"partial": True, "retry": claim_status.SEND_AGAIN} if landed and missed else {}),
            "note": claim_status.FILE_WINS,
        }

    def _graph_holds_node(
        self, node_type: str, node_id: str, props: dict[str, Any], space: str, *, _safe_log: bool = False
    ) -> bool | None:
        """#495: does the graph hold exactly this node write? True/False, or
        None when the graph cannot be asked. Both qualified stores compute
        their stored digest with ``prepare_node``, so the comparison is exact."""
        getter = getattr(self._graph, "get_node_digest", None)
        if getter is None or not callable(getter):
            return None
        try:
            expected = prepare_node(node_type, node_id, props, space)[3]
            return getter(node_id, node_type=node_type) == expected
        except Exception as exc:  # noqa: BLE001 -- unknown is the answer
            if _safe_log:
                logger.warning("노드 확인 %s/%s/%s reason=graph_digest_unavailable", space, node_type, node_id)
            else:
                logger.warning("graph digest read failed for %s: %s", node_id, exc)
            return None

    # ------------------------------------------------------------------
    # Edges
    # ------------------------------------------------------------------

    def update_edge_properties(
        self, from_id: str, relation: str, to_id: str,
        set: dict[str, Any] | None = None, unset: list[str] | None = None,
    ) -> dict[str, Any]:
        """Patch an existing edge under the write lock. Only the caller receives the previous values."""
        from opencrab.auth import current_principal
        from opencrab.pack.read_scope import read_scope

        values = {} if set is None else set
        remove = [] if unset is None else unset
        property_patch.check_patch(values, remove, property_patch.EDGE_FIELDS)
        key = (from_id, relation, to_id)
        if any(text_problem(part) or not part for part in key):
            raise ValueError("from_id, relation and to_id must be nonempty strings")
        if self._graph is None or not self._graph.available:
            return {"stores": _unavailable_edge_stores()}
        principal = current_principal()
        scope = read_scope(self._sql, principal)
        edges, nodes = self._graph.get_edges_with_endpoints([key], read_only=True)
        if key not in edges or from_id not in nodes or to_id not in nodes:
            raise property_patch.EdgeNotFoundError(property_patch.NO_EDGE)
        from_type, to_type, stored = edges[key]
        source, target = nodes[from_id], nodes[to_id]
        for props in (stored, source[1], target[1]):
            owner = props.get("pack_id")
            if not isinstance(owner, str) or owner not in scope or props.get("property_decode_error"):
                raise property_patch.EdgeNotFoundError(property_patch.NO_EDGE)
        pack_id = stored["pack_id"]
        authorize(self._sql, principal, pack_id)
        for endpoint_id, endpoint in ((from_id, source), (to_id, target)):
            if endpoint[1]["pack_id"] != pack_id:
                raise identity_rejection("endpoint", endpoint_id, CONFLICT_FOREIGN)
        from_space = node_space(source[1].get("space"), source[0])
        to_space = node_space(target[1].get("space"), target[0])
        if (
            not from_space or not to_space or (from_type, to_type) != (source[0], target[0])
            or not validate_edge(from_space, to_space, relation)
        ):
            raise ValueError(property_patch.INCONSISTENT_EDGE)
        item = {"from_id": from_id, "relation": relation, "to_id": to_id,
                "from_space": from_space, "to_space": to_space}
        before = normalize_edge_properties(*key, stored)
        updated, changed = property_patch.apply_patch("edge", item, before, values, remove)
        digest = canonical_edge_digest(*key, from_type, to_type, before)
        if digest == canonical_edge_digest(*key, from_type, to_type, updated):
            receipt = _edge_receipt(from_space, from_id, relation, to_space, to_id)
            receipt["stores"] = {"graph": "ok", "docs": AUDIT_EDGE_UNCHANGED, "sql": REGISTRY_NOT_WRITTEN}
            receipt["unchanged"] = True
        else:
            if LEGACY_PACK_ALIAS_KEY in updated:
                changed[LEGACY_PACK_ALIAS_KEY] = updated.pop(LEGACY_PACK_ALIAS_KEY)
            receipt = self.add_edge(
                from_space, from_id, relation, to_space, to_id, updated, pack_id=pack_id, origin="server", replace_own=True,
                _expected_current_digest=digest, _audit_details={"changed": sorted(changed)},
            )
            if graph_write_failed(receipt["stores"]):
                return receipt
        receipt["changed"] = changed
        if lacking := causal.missing(from_space, relation, to_space, updated):
            receipt["warnings"] = [causal.warning(from_space, relation, to_space, lacking)]
        return receipt

    def add_edge(
        self,
        from_space: str,
        from_id: str,
        relation: str,
        to_space: str,
        to_id: str,
        properties: dict[str, Any] | None = None,
        *,
        pack_id: str,
        origin: str = "client",
        fork_copy: bool = False,
        create_load: bool = False,
        replace_own: bool = False,
        _expected_current_digest: str | None = None,
        _audit_details: dict[str, Any] | None = None,
        _atomic_inner: bool = False,
        _loader_write: bool = False,
        _row_audit: bool = True,
        _expected_pack_incarnation: str | None = None,
    ) -> dict[str, Any]:
        """
        Add a directed edge between two nodes.

        Validates the (from_space, to_space, relation) triple against
        the MetaOntology grammar before writing.

        Parameters
        ----------
        from_space:
            Source node's space.
        from_id:
            Source node's ID.
        relation:
            Relation label (must be valid for the given space pair).
        to_space:
            Target node's space.
        to_id:
            Target node's ID.
        properties:
            Optional edge properties.
        origin:
            See add_node. "server" is for the pack loader replaying its own
            dump. Today it is a no-op on this path -- EDGE_STAMPED is only
            ("pack_id",) and pack/normalize.py's apply_pack_tag has already
            overwritten that value upstream, so the client rule passes anyway.
            Passed for symmetry, and so the meaning does not change silently
            if owner_id is ever added to EDGE_STAMPED.
        fork_copy:
            See ``add_node``'s ``fork_copy`` -- same widened authorization
            (``write_gate.authorize_fork_copy``), same restriction to the
            pack's own fork-reserved ``creating`` window. There is no
            vector leg on an edge, so no ``write_vector`` counterpart here.
        create_load:
            See ``add_node``'s ``create_load`` (#939).
        replace_own:
            The loader replays an edge with server origin. A property change
            supplies ``_expected_current_digest`` and skips insertion entirely.
            During replay, when the edge slot already holds an edge with
            different properties, ``upsert_edge`` raises
            ``EdgeIdentityConflict``. With ``replace_own`` the builder then
            reads the stored digest and writes the new properties through
            the graph's ``update_edge`` CAS. ``update_edge`` re-checks, inside
            its transaction, the endpoint types, that the stored edge belongs
            to ``pack_id``, and that the digest still matches. The slot
            check refuses an edge of another pack with ``ValueError`` before
            any write. An edge without ``pack_id`` and a digest that changed
            since the read stay ``EdgeIdentityConflict``. The replacement
            overwrites all properties of the stored edge. The result then
            carries ``"replaced": True``. A pack write reaches
            ``update_edge`` only through this branch, and ``authorize`` has
            already run when it is reached.

        Returns
        -------
        dict with operation status.

        Raises
        ------
        ValueError
            If the edge relation is invalid for the given spaces, a given space
            is not the space of the stored node (``EdgeSpaceMismatchError``), or
            ``replace_own`` is combined with ``origin="client"`` or
            ``fork_copy``. Also when a client edge exceeds a maximum that the
            type schema of an endpoint declares with ``severity: reject``
            (``RelationLimitError``). With ``warn`` the edge is stored and the
            result has ``warnings``.
        """
        edge_result = validate_edge(from_space, to_space, relation)
        edge_result.raise_if_invalid()
        # 예약 id에서 나가는 엣지는 판본 쓰기만 쓴다. 도착이 예약 id인 엣지는 막지 않는다(#808 계약 9.3절).
        reject_reserved(from_id)
        if _expected_current_digest is not None and not replace_own:
            raise ValueError("an expected edge digest requires replace_own")
        if replace_own and (origin != "server" or fork_copy or create_load):
            raise ValueError(
                "replace_own requires a server write outside a fork or pack creation"
            )

        from opencrab.auth import current_principal

        # See add_node: gate first, alias normalisation second (#148).
        principal = current_principal()
        if create_load and fork_copy:
            raise ValueError("create_load and fork_copy are mutually exclusive")
        if fork_copy:
            pack_row = authorize_fork_copy(self._sql, principal, pack_id)
        elif create_load:
            pack_row = authorize_create_load(self._sql, principal, pack_id)
        else:
            pack_row = authorize(self._sql, principal, pack_id)
        props = _stamped_edge_properties(properties, principal=principal, pack_id=pack_id, origin=origin)
        required = (self._graph, self._docs, self._sql)
        pg_uow = common_pg_uow(*required)
        if not _atomic_inner and (pg_uow is not None or is_single_file(*required)):
            shared = self._sql.shared_file
            incarnation = _expected_pack_incarnation
            if incarnation is None and shared is not None:
                incarnation = shared.pack_incarnation(pack_id)
            output = None
            try:
                with self._edge_write_unit(pack_id, incarnation, safe_log=_loader_write):
                    output = self.add_edge(
                        from_space, from_id, relation, to_space, to_id, properties,
                        pack_id=pack_id, origin=origin, fork_copy=fork_copy,
                        create_load=create_load, replace_own=replace_own, _atomic_inner=True,
                        _expected_current_digest=_expected_current_digest, _audit_details=_audit_details,
                        _loader_write=_loader_write, _row_audit=_row_audit,
                    )
                    if not store_write_succeeded(output["stores"], "graph"):
                        (pg_uow if pg_uow is not None else shared).mark_rollback_only()
            except PackWriteRejectedError as exc:
                return {
                    **_edge_receipt(from_space, from_id, relation, to_space, to_id),
                    "stores": {"graph": "error: rolled back", "docs": "error: rolled back", "sql": REGISTRY_NOT_WRITTEN},
                    **refused_field(exc),
                }
            except RollbackOnlyError:
                if output is None:
                    raise
                if store_write_succeeded(output["stores"], "graph"):
                    output["stores"]["graph"] = "error: rolled back"
                if output["stores"].get("docs") == "audited":
                    output["stores"]["docs"] = "error: rolled back"
            if not store_write_succeeded(output["stores"], "graph"):
                output.pop("warnings", None)
            return output
        output = _edge_receipt(from_space, from_id, relation, to_space, to_id)

        # See add_node: graph down means the whole write is refused, not
        # fanned out to the optional stores (#146 follow-up).
        if self._graph is None or not self._graph.available:
            output["stores"] = _unavailable_edge_stores()
            return output

        # Resolve real node types from whichever graph store is available.
        # Every backend exposes lookup_node_type(node_id) (see
        # opencrab/stores/_graph_protocol.py), so sqlite mode no longer flattens
        # edge labels to a per-space default.
        #
        # lookup_node_type has a three-state contract (#162): it returns the
        # type when the endpoint exists, None when it genuinely does not
        # (a legitimate "no match" this function already handles below), and
        # raises GraphReadCapabilityUnavailable when it cannot tell the
        # difference (store down, or a matched row with a malformed type).
        # That third case used to come back as a bare None too, which this
        # function could not distinguish from "absent" -- it wrote the edge
        # against a guessed per-space default type instead of refusing the
        # write. Because graph_edges' primary key includes from_type/to_type,
        # such a row could not be corrected by re-running the ingest -- it
        # stayed as a permanent dangling edge typed as the space's first node
        # type (resource -> Project, subject -> User). Both endpoints are now
        # checked, and a missing one yields "no match"; an unavailable one
        # refuses the whole write (below), never a guessed type.
        #
        # getattr stays a soft check even though the Protocol declares this
        # method on every backend: Protocol is structurally checked only
        # via isinstance, which nothing in this codebase does, so a test
        # double or a future backend that omits lookup_node_type would
        # otherwise die with a bare AttributeError instead of the same
        # fail-closed "graph unavailable" response every other gap here
        # produces.
        lookup = (
            getattr(self._graph, "lookup_node_type", None) if self._graph is not None else None
        )
        if lookup is None or not callable(lookup):
            output["stores"] = {
                "graph": "unavailable (lookup_node_type not implemented)",
                "docs": "skipped (graph unavailable)",
                "sql": REGISTRY_NOT_WRITTEN,
            }
            return output
        try:
            from_type = lookup(from_id)
            to_type = lookup(to_id)
        except GraphReadCapabilityUnavailable as exc:
            output["stores"] = {
                "graph": f"unavailable (endpoint type lookup failed: {receipt_text(exc)})",
                "docs": "skipped (graph unavailable)",
                "sql": REGISTRY_NOT_WRITTEN,
            }
            return output
        except Exception as exc:
            # #168: `lookup_node_type`'s three-state contract (#162) only
            # documents `GraphReadCapabilityUnavailable` as its "cannot tell"
            # case -- an untyped exception (a driver-internal error, a
            # malformed row a backend didn't wrap) is not one of the three
            # documented states, and letting it propagate raw would put
            # backend/driver text straight into an MCP response. Full detail
            # goes to the operator log; the caller gets only the same
            # curated `GraphReadCapabilityUnavailable` shape this function
            # already uses for its documented "cannot tell" case.
            if _loader_write:
                logger.warning("엣지 확인 %s/%s-%s->%s/%s reason=endpoint_lookup_failed",
                               from_space, from_id, relation, to_space, to_id)
            else:
                logger.error(
                    "lookup_node_type raised an undocumented exception type "
                    "resolving an edge endpoint: %s: %s", type(exc).__name__, exc,
                    exc_info=True,
                )
            output["stores"] = {
                "graph": "unavailable (endpoint type lookup failed: "
                "lookup_node_type: unexpected failure resolving endpoint type)",
                "docs": "skipped (graph unavailable)",
                "sql": REGISTRY_NOT_WRITTEN,
            }
            return output
        missing = [
            f"{space}/{nid}"
            for space, nid, ntype in (
                (from_space, from_id, from_type),
                (to_space, to_id, to_type),
            )
            if ntype is None
        ]
        if missing and _expected_current_digest is not None:
            raise EdgeIdentityConflict(property_patch.STALE_EDGE)

        # #148: an edge may not straddle packs. export_edges_scoped needs BOTH
        # endpoints in scope, so a reader of only the edge's own pack can never
        # see a cross-pack edge -- refuse it instead of writing it.
        # Unattributed endpoints pass (legacy data predates pack attribution).
        #
        # Check the RESOLVED typed rows, not a guessed type-agnostic result.
        # Global node identity makes each resolved id the only valid endpoint
        # in a qualified graph target.
        #
        # #1103: the grammar check above used the spaces that the caller declared.
        # The same rows give the real spaces. Both owners are checked first, so the
        # refusal never tells the space of a node of another pack.
        if not missing:
            spaces: list[str | None] = []
            owners = []
            for endpoint_type, endpoint_id in ((from_type, from_id), (to_type, to_id)):
                reason, row = resolved_endpoint(self._graph, endpoint_type, endpoint_id, pack_id)
                if _expected_current_digest is not None and (
                    reason == CONFLICT_FOREIGN or (reason is None and (row or {}).get("pack_id") != pack_id)
                ):
                    raise EdgeIdentityConflict(property_patch.STALE_EDGE)
                if reason:
                    raise identity_rejection("endpoint", endpoint_id, reason)
                spaces.append(node_space((row or {}).get("space"), endpoint_type))
                owners.append((row or {}).get("pack_id"))
            mismatch = edge_space_mismatch((from_space, to_space), (from_id, to_id), (spaces[0], spaces[1]))
            if mismatch:
                raise mismatch

        # The edge's own slot, keyed by the backend's upsert conflict key --
        # which is (from_type, from_id, relation, to_type, to_id), the REAL
        # node types. This probe must therefore run AFTER the lookup above.
        # An earlier version passed the ontology *spaces* ("resource") where
        # the types ("Document") belong, so `get_edge` matched nothing, the
        # probe passed, and the write below -- which uses the resolved types --
        # could overwrite an existing edge and reattribute it to another pack.
        if not missing:
            reason = edge_identity_conflict(
                self._graph, from_type=from_type, from_id=from_id,
                relation=relation, to_type=to_type, to_id=to_id, pack_id=pack_id,
            )
            if reason == CONFLICT_FOREIGN and _expected_current_digest is not None:
                raise EdgeIdentityConflict(property_patch.STALE_EDGE)
            if reason:
                raise identity_rejection("edge", from_id, reason)

        # #1093: the maximum of the type schemas. The loader and the fork write with
        # origin "server" and are not checked: an incremental load writes the new edge
        # before it removes the old one, so a refusal here would lose both.
        warnings: list[str] = []
        if not missing and origin == "client" and owners == [pack_id, pack_id]:
            warnings = relation_limit_warnings(
                self._graph, (from_id, relation, to_id), (from_type, to_type), (spaces[0], spaces[1]), pack_id)
        # #1091: a causal edge should tell its basis. A fork copies the edge of another writer.
        if origin == "client" and not fork_copy and (lacking := causal.missing(from_space, relation, to_space, props)):
            warnings.append(causal.warning(from_space, relation, to_space, lacking))

        # --- Graph write ---
        edge_changed = True
        if missing:
            # Endpoint node absent -> refuse the write instead of inventing a type.
            logger.warning(
                "edge %s -[%s]-> %s skipped: endpoint node(s) not found: %s",
                from_id, relation, to_id, ", ".join(missing),
            )
            output["stores"]["graph"] = f"no match (missing node: {', '.join(missing)})"
            output["missing_nodes"] = missing
        elif self._graph is not None and self._graph.available:
            try:
                # A patch must never insert an edge that disappeared after the read.
                expected = _expected_current_digest
                if expected is None:
                    try:
                        ok = self._graph.upsert_edge(
                            from_type, from_id, relation, to_type, to_id, props, return_receipt=True)
                        edge_changed = getattr(ok, "operation", None) != "idempotent"
                    except EdgeIdentityConflict:
                        if not replace_own:
                            raise
                        # Use the conflicting edge's digest as the expected value.
                        # update_edge checks the digest and owner pack again in its transaction.
                        expected = self._graph.get_edge_digest(
                            from_id, relation, to_id, from_type=from_type, to_type=to_type,
                        )
                        if expected is None:
                            raise
                if expected is not None:
                    ok = self._graph.update_edge(
                        from_type, from_id, relation, to_type, to_id, props,
                        expected_current_digest=expected, owner_pack_id=pack_id,
                    )
                    output["replaced"] = bool(ok)
                output["stores"]["graph"] = "ok" if ok else "no match"
            except (
                NodeIdentityConflict,
                EdgeIdentityConflict,
                GraphSchemaMigrationRequired,
                GraphWriteUnavailable,
                GraphPropertyValidationError,
            ):
                raise
            except RuntimeError as exc:
                self._raise_graph_gate(exc)
                if _loader_write:
                    logger.warning("엣지 쓰기 %s/%s-%s->%s/%s reason=graph_write_failed", from_space, from_id, relation, to_space, to_id)
                else:
                    logger.warning("Graph edge write failed: %s", exc)
                output["stores"]["graph"] = _safe_store_status(exc)
            except Exception as exc:
                if _loader_write:
                    logger.warning("엣지 쓰기 %s/%s-%s->%s/%s reason=graph_write_failed", from_space, from_id, relation, to_space, to_id)
                else:
                    logger.warning("Graph edge write failed: %s", exc)
                output["stores"]["graph"] = _safe_store_status(exc)
        else:
            output["stores"]["graph"] = "unavailable"

        output["stores"]["sql"] = REGISTRY_NOT_WRITTEN

        # --- Audit log write ---
        # Only an edge that this call stored gets a row (#946, #1078). A graph store
        # that does not report the operation counts as "stored".
        audit_skip: str | None = None
        if missing:
            audit_skip = AUDIT_MISSING_NODE
        elif output["stores"]["graph"] != "ok":
            audit_skip = AUDIT_GRAPH_UNCONFIRMED
        elif not edge_changed:
            audit_skip = AUDIT_EDGE_UNCHANGED
        elif not _row_audit:
            audit_skip = AUDIT_PACK_LOAD
        if self._docs.available and audit_skip is not None:
            output["stores"]["docs"] = audit_skip
        elif self._docs.available:
            try:
                self._docs.log_event(
                    "edge_upsert",
                    subject_id=principal.user_id,
                    details={
                        "from_space": from_space,
                        "from_id": from_id,
                        "relation": relation,
                        "to_space": to_space,
                        "to_id": to_id,
                        "pack_id": pack_id,
                        **(_audit_details or {}),
                    },
                )
                # Deliberately not "ok"-prefixed: store_write_succeeded()
                # does NOT recognize "audited" as success (see its
                # docstring) — an edge's docs status is an audit log entry,
                # not a stored copy of the edge.
                output["stores"]["docs"] = "audited"
            except Exception as exc:
                logger.warning("Audit log write failed: %s", exc)
                output["stores"]["docs"] = _safe_store_status(exc)
        else:
            output["stores"]["docs"] = "unavailable"

        if warnings and output["stores"]["graph"] == "ok":
            output["warnings"] = warnings
        # An edge that the graph already held is not a change (#504).
        if edge_changed and store_write_succeeded(output["stores"], "graph"):
            record_pack_write(self._sql, pack_id, ingested=True, row=pack_row)
        logger.info("Edge added: %s/%s -[%s]-> %s/%s", from_space, from_id, relation, to_space, to_id)
        return output

    @contextmanager
    def _edge_write_unit(self, pack_id: str, incarnation: str | None, *, safe_log: bool) -> Iterator[None]:
        """엣지를 쓰는 단위를 열고 팩을 잠그거나 세대와 삭제 예약을 확인한다. 저장소마다 파일이 다르면 열 것이 없다."""
        required = (self._graph, self._docs, self._sql)
        pg_uow = common_pg_uow(*required)
        if pg_uow is not None:
            with pg_uow.unit_of_work():
                pg_uow.lock_pack(pack_id, graph=self._graph)
                yield
        elif is_single_file(*required):
            shared = self._sql.shared_file
            with shared_write_unit(self._sql, safe_log=safe_log):
                if incarnation is not None:
                    shared.validate_pack_writes({pack_id: incarnation})
                    shared._uow.requested_pack = pack_id
                yield
        else:
            yield

    def unchanged_edges(
        self,
        edges: Sequence[tuple[str, str, str, str, str, dict[str, Any]]],
        *,
        pack_id: str,
        _expected_pack_incarnation: str | None = None,
    ) -> list[bool]:
        """``add_edge(origin="server")``가 "같은 엣지가 이미 있다"로 끝낼 엣지를 묶음 하나로 찾는다(#1078).

        ``edges``는 ``(from_space, from_id, relation, to_space, to_id, properties)``이고, 답은 같은 순서다. 쓰지
        않는다. ``add_edge``가 여는 단위 안에서 읽으므로, 다시 만들어졌거나 지워지는 중인 팩과 쓸 수 없는
        그래프는 여기서도 걸린다. 참은 ``add_edge``의 검사를 모두 통과한 엣지뿐이다. 확인하지 못하면 거짓이고
        호출자가 ``add_edge``로 보낸다. 답은 읽은 때의 것이다. 같은 묶음에서 먼저 보낸 엣지의 뒤 행은 호출자가
        가린다. 등록부는 보지 않는다. 단일 SQLite의 세대와 삭제 예약은 ``_expected_pack_incarnation``을 줄 때만 견준다.

        단위를 열지 못하거나 읽기가 실패하면 모두 거짓이다. 호출자가 연 단위 안이면 예외로 끝난다. 그 단위는
        이미 커밋할 수 없다.
        """
        from opencrab.auth import current_principal

        unsure = [False] * len(edges)
        read = getattr(self._graph, "get_edges_with_endpoints", None)
        # 문법에 없는 관계는 읽지 않는다. 드라이버가 받지 못하는 글자가 들어 있을 수 있다.
        keys = [None if is_reserved(from_id) or not validate_edge(from_space, to_space, relation)
                else (from_id, relation, to_id) for from_space, from_id, relation, to_space, to_id, _props in edges]
        if not any(keys) or not callable(read):
            return unsure
        principal = current_principal()
        joined = in_open_unit(self._sql)
        try:
            with self._edge_write_unit(pack_id, _expected_pack_incarnation, safe_log=True):
                authorize(self._sql, principal, pack_id)
                stored, nodes = read(key for key in keys if key is not None)
        except Exception as exc:  # noqa: BLE001 -- add_edge가 행마다 같은 오류를 정해진 자리에서 낸다.
            if joined:
                raise
            logger.warning("엣지 묶음 확인 실패 reason=unchanged_edges_unread error_type=%s", type(exc).__name__)
            return unsure

        def unchanged(key, declared, properties) -> bool:
            if key not in stored:
                return False
            (from_id, relation, to_id), held = key, stored[key]
            ends = nodes.get(from_id), nodes.get(to_id)
            if None in ends:
                return False
            for space, (node_type, props) in zip(declared, ends, strict=True):
                if node_space(props.get("space"), node_type) not in (None, space):
                    return False
                if props.get("property_decode_error") or (props.get("pack_id") or pack_id) != pack_id:
                    return False
            try:
                given = normalize_edge_properties(
                    from_id, relation, to_id,
                    _stamped_edge_properties(properties, principal=principal, pack_id=pack_id, origin="server"),
                    reject_reserved_marker=True)
                kept = normalize_edge_properties(from_id, relation, to_id, held[2])
                # 지문에 유형과 소유 팩이 들어 있다. 같으면 그 둘도 같다.
                return (canonical_edge_digest(from_id, relation, to_id, ends[0][0], ends[1][0], given)
                        == canonical_edge_digest(from_id, relation, to_id, held[0], held[1], kept))
            except (TypeError, ValueError):
                return False

        return [unchanged(key, (edge[0], edge[3]), edge[5]) for key, edge in zip(keys, edges, strict=True)]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def store_write_failures(stores: dict[str, Any]) -> list[str]:
    """Return ``"{store}: {status}"`` entries for statuses that mean the
    write did NOT actually happen: ``"error: ..."`` (store threw) or
    ``"no match"`` / ``"no match (missing node: ...)"`` (edge endpoint
    missing, or the graph upsert matched nothing). ``"unavailable"`` and
    ``"skipped (...)"`` on the optional stores (docs/vector) are NOT
    failures — those are expected when a store isn't configured or was
    deliberately skipped after a sibling failure.

    ``graph`` is different: it is the system of record, so ``"unavailable"``
    there means the write landed nowhere that counts, even if optional
    stores went through. That combination is rare in a real deployment
    (graph is always configured), but the contract of this function is
    "did the write actually happen", so an unavailable graph store must
    count as a failure too. This matches both the bare ``"unavailable"``
    status and the decorated ``"unavailable (...)"`` shapes ``add_edge``
    assigns when the endpoint-type lookup itself cannot answer (#162:
    ``"unavailable (lookup_node_type not implemented)"``, ``"unavailable
    (endpoint type lookup failed: ...)"``) -- a codex review on #162's PR
    caught the exact-match version of this check missing those decorated
    forms, which let ``pack/load.py::load_edges`` count a refused edge
    write as ``ok``.

    Callers that only check ``add_node``/``add_edge`` for a raised exception
    (see the module docstring: individual store failures are swallowed and
    reported here, not raised) must call this on the returned ``stores`` map
    to know whether the write actually succeeded everywhere it matters. The
    pack loaders use ``load_write_failures()`` instead (#1023).

    DIAGNOSTIC, not authoritative for billing: this is a NEGATIVE list — "no
    recognized failure string" is its pass condition, which is fail-open for
    any status shape it doesn't recognize (missing key, non-string value, a
    status this function was never taught). It exists for building
    human-readable error messages (``node_errors``/``edge_errors``/
    ``anchor_errors`` entries) where under-reporting an unrecognized status
    is an acceptable cost. Money-critical "did this actually get billable"
    decisions must use ``store_write_succeeded()`` below instead — issue #66's
    codex review is exactly the story of a billing gate built on this
    negative-list shape being fail-open (see ``graph_write_failed``'s history
    in git blame, and pack.py's legacy text-ingest gate, both now converted).
    """
    failures = []
    for store, status in stores.items():
        if not isinstance(status, str):
            continue
        if status.startswith("error:") or status.startswith("no match"):
            failures.append(f"{store}: {status}")
        elif store == "graph" and (status == "unavailable" or status.startswith("unavailable (")):
            failures.append(f"{store}: {status}")
    return failures


def store_write_succeeded(stores: dict[str, Any], key: str | None = None) -> bool:
    """The single authoritative "did a write actually happen" check for
    money-critical (billing) decisions in this codebase. POSITIVE
    confirmation only: everything except a recognized success status is
    "not confirmed" — a missing key, a non-string value, a missing/non-dict
    ``stores``, or any status this function doesn't recognize. Never guess
    "probably fine" for a receipt shape this function doesn't recognize
    (issue #66's codex review: a fail-open "no known failure -> bill" check
    let malformed/incomplete receipts and ``"unavailable"`` optional-store
    statuses get billed for writes that landed nowhere).

    A status counts as success iff it is EXACTLY ``"ok"`` or matches the
    decorated shape ``"ok (...)"`` (starts with ``"ok ("``) — the two, and
    only two, real shapes ``OntologyBuilder.add_node``/``add_edge`` (this
    module) and ``HybridQuery.ingest`` (``opencrab/ontology/query.py``)
    actually assign, as of issue #66's 5th codex round:

      recognized as success (this is the whole contract, not a prefix
      guess — a bare ``startswith("ok")`` was tried in the 4th round and
      rejected for being wider than the real values: it would silently
      have billed a future ``"okay"``/``"ok-error: ..."`` status too):
        "ok"                     — graph node/edge write
        f"ok (id={doc_id})"    — document write (add_node)
        f"ok (id={vector_id})"   — vector write (query.py ingest())

      NOT recognized as success (on purpose):
        "audited"                 — edge audit log (builder.py
                                     add_edge). This IS a real, positive
                                     confirmation that the edge write
                                     happened (log_event succeeded) — but it
                                     is deliberately excluded here anyway,
                                     because every current edge-billing
                                     caller (graph.py#ontology_add_edge,
                                     harness.py, apply.py) uses
                                     key="graph", which never reads the
                                     "docs" entry at all — "audited"
                                     therefore has zero effect on any real
                                     billing decision today. Recognizing it
                                     would only matter for a future
                                     key=None caller that scans an edge's
                                     stores map, and nobody has decided
                                     whether an edge should be billable off
                                     of its audit log alone (vs. its graph
                                     write) — so it stays unrecognized
                                     until that decision is made on purpose,
                                     not inherited for free.
        "skipped (no text)"       — neither success nor failure.
        "skipped (missing node)"
        "unavailable" / "error: ..." / "no match..." — recognized failures.

    CONTRACT (enforced by convention, not code): any new success status
    added to this codebase MUST be exactly "ok" or "ok (...)" , or every
    caller of this function silently stops billing it — and conversely, a
    new FAILURE status must NOT start with "ok " (with a trailing space)
    or it would be misread as success. See the "ok (id=...)" assignment
    sites in this file and in query.py's ``ingest()`` — each carries a
    one-line pointer back to this contract.

    key:
        ``"graph"`` (or any specific store key) checks only that store —
        this is what a node/edge write's billing decision needs, since the
        graph store is the system of record and an optional-store-only
        success (e.g. only ``docs`` came back ``"ok"``, ``graph`` did not)
        must NOT count as a landed write. ``None`` (default) checks whether
        ANY store in the map succeeded — this is what a write with no
        single system-of-record store needs, e.g. pack.py's legacy
        text-ingest path, which never touches ``graph`` at all and can land
        in either the vector store or the doc store.
    """

    def _is_ok(status: Any) -> bool:
        # Exactly "ok", or the decorated "ok (...)" shape — NOT a bare
        # startswith("ok") prefix, which would also (wrongly) accept a
        # future "okay"/"ok-error: ..." status. isinstance() short-circuits
        # before .startswith() ever runs on a non-string value (None, a
        # dict, ...), so a malformed status can't raise here — a billing
        # decision must never blow up the write it's judging.
        return isinstance(status, str) and (status == "ok" or status.startswith("ok ("))

    if not isinstance(stores, dict):
        return False
    if key is not None:
        return _is_ok(stores.get(key))
    return any(_is_ok(status) for status in stores.values())


def graph_write_failed(stores: dict[str, Any]) -> bool:
    """True unless ``stores`` (an add_node/add_edge result's ``"stores"``
    map) POSITIVELY confirms the write landed in the graph store — the
    system of record. Thin wrapper over ``store_write_succeeded(stores,
    "graph")`` — see that function's docstring for the fail-closed
    contract this relies on.

    Optional-store status (docs/vector) is irrelevant here on purpose —
    an optional-store-only failure still means the write landed (the entity
    exists and is queryable), matching the same "graph failed = hard
    failure, optional-store-only failed = partial success" split
    ``opencrab/mcp/tools/pack.py#pack_create`` already applies to its anchor
    node write.
    """
    return not store_write_succeeded(stores, "graph")


# #925, #927: OntologyBuilder reports a failed store as a status string and does
# not raise. A caller that finds graph_write_failed() true sends this fixed text
# with the store statuses: the two MCP tools in a top-level "error" key, the REST
# node and edge writes in "detail", and the two promotion applies (#613) in an
# "errors" entry. The text says "did not confirm": after a commit-then-raise
# (#495) the row can exist. It never quotes a store status or an exception.
GRAPH_WRITE_NOT_CONFIRMED = (
    "the graph store did not confirm this write; see stores for the status of each store"
)


# ---------------------------------------------------------------------------
# Per-operation required stores (issue #163)
# ---------------------------------------------------------------------------

# Which stores a write of each kind must POSITIVELY land in before a caller
# may count it as written. Issue #163: ``store_write_succeeded()`` judges one
# receipt but never declared which store an operation actually requires, so
# every caller re-invented that decision (or skipped it).
#
# CHANGING THIS TABLE IS A CROSS-FILE DECISION: the billing gates in
# opencrab/mcp/tools/graph.py, opencrab/mcp/tools/harness.py,
# opencrab/mcp/tools/pack.py and crabharness/crabharness/apply.py hardcode the
# equivalent "graph" policy via graph_write_failed()/store_write_succeeded(...,
# "graph") and are deliberately NOT routed through here (see #163: "전역 기본
# 의미는 바꾸지 않는다 — 다른 소비자(과금 등)에 영향이 있다"). The two policies
# are pinned as equivalent by tests/test_store_receipt_callers.py. graph.py also
# marks the tool result as a failure with the same gate (#925), harness.py and
# apply.py count and report the promoted items with it (#613), and
# apps/api/main.py uses it for the status code and the metering of a node or edge
# write (#927). Edit this table only together with a decision about those five
# call sites.
REQUIRED_STORES: dict[str, frozenset[str]] = {
    "node": frozenset({"graph"}),
    "edge": frozenset({"graph"}),
    # HybridQuery.ingest() (opencrab/ontology/query.py) ONLY — pack/load.py's
    # chunk loading is a separate (ok, err) contract that requires both the
    # vector and the doc store, so this mapping does not apply there.
    "chunk": frozenset({"vector"}),
}

NOT_APPLICABLE_STATUSES: frozenset[str] = frozenset({"audited"})


def is_not_applicable_status(status: Any) -> bool:
    """True for a status that is neither a failure nor a confirmed write.

    Today that is exactly ``"audited"`` — ``add_edge``'s audit-log
    entry above: the ``log_event`` succeeded, but an audit entry is not a
    stored copy of the edge, so it can never stand in for the edge's own
    write confirmation.

    SCOPE (deliberate, narrow): this classifies a status on a store OUTSIDE
    the operation's required set, for reports that want three buckets
    (landed / not-applicable / failed) instead of two.
    ``store_write_succeeded_for()`` does NOT consult it: an ``"audited"``
    status on a REQUIRED store is not success, and treating it as one is
    exactly the confusion issue #163 reports (``graph_ok=True,
    docs_audited=False, all_required_graph_docs=False``). Non-str input
    returns False.
    """
    return isinstance(status, str) and status in NOT_APPLICABLE_STATUSES


def store_write_succeeded_for(stores: Any, kind: str) -> bool:
    """POSITIVE confirmation that a ``kind`` write landed in EVERY store that
    kind requires (``REQUIRED_STORES``). Thin, fail-closed composition over
    ``store_write_succeeded(stores, key)`` — it inherits that function's
    "exactly 'ok' or 'ok (...)'" success contract, including its safety on
    non-str statuses (None/int/dict all read as not-confirmed).

    kind:
        A key of ``REQUIRED_STORES``. Anything else — an unknown string, or a
        non-str (incl. unhashable list/dict, which would otherwise raise
        TypeError from the dict lookup) — raises ``ValueError``. A typo'd
        kind must never silently read as either success or failure.

    Returns False (never raises) when ``stores`` is not a dict, matching
    ``store_write_succeeded``'s treatment of malformed receipts.

    A kind whose required set is empty returns False (fail-closed).
    Unreachable with today's table; pinned by test so a future empty entry
    cannot become a free "yes".
    """
    if not isinstance(kind, str) or kind not in REQUIRED_STORES:
        raise ValueError(
            f"unknown write kind: {kind!r} (known: {sorted(REQUIRED_STORES)})"
        )
    required = REQUIRED_STORES[kind]
    if not required:
        return False
    if not isinstance(stores, dict):
        return False
    return all(store_write_succeeded(stores, key) for key in required)


# ---------------------------------------------------------------------------
# Loader receipts (issue #1023)
# ---------------------------------------------------------------------------

# Stores that a pack loader needs, and the other stores that the builder reports
# for the same write. This table is not REQUIRED_STORES: billing needs only the
# graph, but a loader must also see a node whose document row was not written.
_LOAD_STORES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "node": (("graph", "docs"), ("audit", "sql", "vector")),
    "edge": (("graph",), ("docs", "sql")),
}


def _is_absent_leg(status: Any) -> bool:
    """True when an optional store did not write and that is not a failure."""
    return isinstance(status, str) and (
        status in ("unavailable", "skipped")
        or status.startswith(("unavailable (", "skipped ("))
        or is_not_applicable_status(status)
    )


def load_write_failures(receipt: Any, kind: str) -> list[tuple[str, str]]:
    """Return ``(store, status)`` for each store that stops a pack loader from
    counting this write as ``ok``. An empty list means ``ok``.

    A required store passes only when ``store_write_succeeded()`` confirms it.
    Another store also passes when it reports ``unavailable``, ``skipped`` or
    ``audited``. Everything else fails: an unknown status, a status that is not a
    string, and a store that the receipt does not name. ``store_write_failures()``
    is open for those shapes because it only builds messages.

    ``receipt`` is the return value of ``add_node`` or ``add_edge``. ``kind`` is
    ``"node"`` or ``"edge"``.
    """
    required, others = _LOAD_STORES[kind]
    stores = receipt.get("stores") if isinstance(receipt, dict) else None
    if not isinstance(stores, dict):
        stores = {}
    failures = []
    for store in dict.fromkeys((*required, *others, *stores)):
        status = stores.get(store, "missing from the receipt")
        if store_write_succeeded({store: status}, store):
            continue
        if store not in required and _is_absent_leg(status):
            continue
        failures.append((store, str(status)))
    return failures

