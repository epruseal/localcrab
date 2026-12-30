"""Pack management tools: list/create/ingest content packs.

See graph.py's module docstring for why ``_get_context`` (and, here,
``content_pack_list`` too) is imported at function scope inside handler
bodies rather than at module level: ``patch("opencrab.mcp.tools.<name>")``
patches the attribute on the ``opencrab.mcp.tools`` package object, and only
a late import resolved at call time observes that patched value. This
matters in particular for ``pack_create``/``pack_ingest``'s internal calls to
``content_pack_list`` — even though all three live in this same module, a
bare same-module reference would resolve to this module's own (unpatchable)
global, not the package attribute the tests patch.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Collection, Iterator
from itertools import chain
from typing import Any

from opencrab.common.graph_identity import (
    EdgeIdentityConflict,
    GraphPropertyValidationError,
    GraphReadCapabilityUnavailable,
    NodeIdentityConflict,
)
from opencrab.common.json_walk import reject_nul
from opencrab.common.pack_tags import apply_pack_tag, strip_retired_keys
from opencrab.common.text import slugify
from opencrab.grammar.manifest import SPACES
from opencrab.grammar.validator import GrammarValidationError
from opencrab.observability.error_origin import receipt_text, type_or_action
from opencrab.ontology.property_patch import NODE_FIELDS
from opencrab.pack.fork_remap import (
    DERIVABLE_SOURCE_TYPES,
    SOURCE_NODE_ID_BUDGET,
    TEXT_DIGEST_CHARS,
    derive_text_id,
    own_text_id,
)
from opencrab.pack.request_items import item_problem, request_problems, text_problem
from opencrab.pack.write_gate import (
    CONFLICT_UNVERIFIABLE,
    NODE_STAMPED,
    REJECT_DERIVED_CONFLICT,
    REJECT_EDGE_CONFLICT,
    REJECT_FOREIGN_PACK,
    REJECT_GRAMMAR,
    REJECT_ITEM,
    REJECT_NODE_CONFLICT,
    REJECT_RESERVED_ID,
    REJECT_SOURCE_INPUT,
    SOURCE_STAMPED,
    EdgeSpaceMismatchError,
    IdentityUnverifiableError,
    IdentityWriteRejectedError,
    RelationLimitError,
    derived_conflict_message,
    edge_identity_conflict,
    identity_reject_message,
    is_reserved_id,
    node_conflict_message,
    node_identity_conflict,
    source_identity_conflict,
)
from opencrab.stores import _prepared_embeddings as embeddings

from ._registry import AccessTier, client_error_text, safe_tool_error, tool

logger = logging.getLogger(__name__)


def _reserved_message(kind: str, ident: str) -> str:
    """#808 W-07: a general write cannot use a version-owned id prefix. A resend cannot fix it."""
    return f"{ident}: {kind} id uses a reserved version prefix (reserved_id)"


def _pack_error(ctx: dict[str, Any], slug: str, subject_id: str, message: str,
                *, disclose_status: bool = True) -> dict[str, Any]:
    """A ``pack_create`` failure response that still names the pack (#170).

    Several failure branches deliberately KEEP the registry row (past
    the first content write, the row stays ``creating`` or is
    demoted to ``partial``, never deleted). The caller needs the id of what was kept, and it
    cannot derive it: ``create_pack``'s slug negotiation may have appended a
    random suffix, so the assigned id can differ from the one requested. That
    is why the success path already returns ``pack_id`` -- a failure that
    leaves something behind owes the same.

    ``registry_status`` is READ BACK rather than assumed. These branches have
    just tried a transition that may not have applied (a demotion whose UPDATE
    matched nothing, a re-registration that lost a PK race), and reporting the
    intended status instead of the actual one would hand the caller a claim
    this function never checked.

    The status is disclosed ONLY for a row this caller owns, and ownership is
    checked against what the read back just returned -- not against what the
    branch believed a moment earlier. Every branch that lands here is a
    concurrent-actor branch, so the row occupying this slug at read time can
    be someone else's: the caller's own row went missing and another subject
    claimed the slug, say. Reporting that row's status would disclose a
    stranger's pack, and a ``creating`` one is invisible to every read path,
    so the field would confirm precisely what slug negotiation exists to hide
    -- that the slug is taken (#143 invariant 7). ``get_pack`` is unscoped by
    design, so this is the check that has to make it scoped.

    ``disclose_status=False`` short-circuits that for the branch that already
    established the row is foreign; it changes nothing about the result, only
    the wasted read.

    The status is ``None`` rather than an absent key whenever it is withheld,
    so every failure response from here has one shape. "We could not read it",
    "it is not yours", and "there is no row" are all simply no information,
    and a caller branching on the key's presence would be reading a
    distinction that must not exist.
    """
    from opencrab.pack.ownership import get_pack

    status: str | None = None
    if disclose_status:
        try:
            row = get_pack(ctx["sql"], slug)
        except Exception:  # noqa: BLE001 -- an error path must still answer
            row = None
        if row is not None and row["owner_id"] == subject_id:
            status = row["status"]
    return {"error": message, "pack_id": slug, "registry_status": status}


def _slugify(text: str) -> str:
    """Make a pack id from a title.

    The id keeps Hangul. Without it, every all-Korean title yields the same ``pack``.
    A decomposed title, such as a macOS file name, gives the same id as a composed one (#1457).
    """
    from opencrab.mcp.tools import _clean_str
    from opencrab.ontology.text_cues import join_jamo

    return slugify(join_jamo(_clean_str(text)), allow_hangul=True, fallback="pack")


def _nine_space_hint() -> str:
    """Build a concise 9-space grammar summary from manifest.SPACES."""
    try:
        from opencrab.grammar.manifest import SPACES
        lines = [
            "9-Space MetaOntology grammar (`space` + `node_type` values):",
        ]
        for space_id, spec in SPACES.items():
            types = ", ".join(spec.get("node_types", []))
            desc = spec.get("description", "")
            lines.append(f"  {space_id:<10} — {desc}: {types}")
        lines.append(
            "For the node types of installed schema packs and for valid edge relations between spaces, "
            "call ontology_manifest."
        )
        return "\n".join(lines)
    except Exception:
        return ""


_NINE_SPACE_HINT: str = _nine_space_hint()


# ---------------------------------------------------------------------------
# Cross-pack identity-ownership guard (#146 P1(a))
#
# _ingest_into_pack/pack_create write into several stores keyed by an
# identity the CALLER supplies (node_id / edge endpoints / source_id), not a
# server-generated key. Without this guard, a caller could silently
# overwrite a slot already attributed to a DIFFERENT pack simply by naming
# the same identity from inside their own (writable) destination pack -- an
# upsert with no ownership check (#143 invariant 4). The functions below
# probe every store slot a write will actually touch, using EACH store's own
# conflict key (see GraphStore.get_edge's docstring for why that key differs
# by backend), and refuse the whole item if any slot already belongs to a
# different pack.
#
# Judged on pack_id ALONE -- no owner/visibility lookup (no 3-way OR), and a
# same-owner different pack is refused too (no implicit re-attribution).
# Unavailable stores are skipped (nothing gets written there either, so
# "checked" == "written"); a missing probe method, a raised exception, or a
# non-dict return is fail-closed ("unverifiable"), never silently treated as
# "no conflict". A falsy/absent pack_id at the extracted path is
# unattributed legacy data and passes through untouched -- blocking it would
# break ordinary ingest into packs that predate this guard.
#
# Rejection messages never include the OTHER pack's id, owner, or visibility
# (#143 invariant 7): the only bit that leaks is "this identity is not your
# destination pack's", the same class of leak `pack_create`'s slug-suffix
# collision handling already accepts (see design doc "노출 표면" section).
#
# RACE-FREEDOM DEPENDS ON THE DISPATCH WRITE LOCK. This is a read-then-write
# pair, so two callers ingesting the same previously-absent identity into
# different packs must not both observe "no row". They cannot: dispatch_tool
# runs every `writes=True` handler inside `_write_lock()` (an exclusive flock
# on <data_dir>/write.lock), so the probe and the builder call sit in one
# critical section and the second caller sees the first caller's row. Both
# halves of that -- the writes=True flag and the lock actually being held
# around the handler -- are pinned by tests in tests/test_pack_identity_guard.py
# (PR #177 review round 5); do not drop either without replacing this with a
# conditional/CAS upsert. Residual, unchanged by this guard and shared with
# every other check-then-write here: a file lock does not span hosts, so a
# multi-host deployment against one remote DB is still racy.
# ---------------------------------------------------------------------------

# #148: the identity guard now lives in opencrab/pack/write_gate.py so the
# builder and the source writer enforce it too -- this module only had it
# because #146 built it here first. These stay as thin adapters because the
# call sites below pass a ctx dict, and because the by-id axis moved from
# `get_node_by_id` (LIMIT 1, no ORDER BY -- undefined which row won) to the
# all-rows classification inside the gate.


def _node_probe_conflict(ctx: dict[str, Any], space: str, node_type: str, node_id: str,
                         pack_id: str) -> str | None:
    return node_identity_conflict(
        ctx.get("graph"), ctx.get("docs"), ctx.get("vector"),
        space=space, node_type=node_type, node_id=node_id, pack_id=pack_id,
    )


def _source_probe_conflict(ctx: dict[str, Any], source_id: str, pack_id: str) -> str | None:
    return source_identity_conflict(
        ctx.get("docs"), ctx.get("vector"), source_id=source_id, pack_id=pack_id
    )


def _edge_probe_conflict(ctx: dict[str, Any], from_type: str, from_id: str, relation: str,
                         to_type: str, to_id: str, pack_id: str) -> str | None:
    return edge_identity_conflict(
        ctx.get("graph"), from_type=from_type, from_id=from_id, relation=relation,
        to_type=to_type, to_id=to_id, pack_id=pack_id,
    )


_identity_reject_message = identity_reject_message


def _derivable_source(ctx: dict[str, Any], node_id: str, pack_id: str) -> bool | None:
    """Is ``node_id`` a readable same-pack evidence LogEntry or TextUnit? (#470, #480, #488)

    Only such a node may have text stored next to it under a derived id. Any
    other conflict stays a rejection.

    ``True``: exactly one readable row, a same-pack evidence node of a type in
    ``DERIVABLE_SOURCE_TYPES``.
    ``False``: the answer is final. The call has no pack id, or exactly one
    readable row is another type, space or pack.
    ``None``: cannot tell. The read method is missing or raised, the result is
    not a list of dicts, the list is empty or holds several rows, or the row
    has a property decode error. A resend can succeed after such a result.
    """
    method = getattr(ctx.get("graph"), "get_nodes_by_id", None)
    if not pack_id:
        return False
    if method is None:
        return None
    try:
        rows = method(node_id)
    except Exception:  # noqa: BLE001 -- cannot tell
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    if row.get("property_decode_error"):
        return None
    return (
        row.get("node_type") in DERIVABLE_SOURCE_TYPES
        and row.get("space") == "evidence"
        and row.get("pack_id") == pack_id
    )


def _other_node_holds(ctx: dict[str, Any], source_id: str) -> bool:
    """Does a node of another type have the id of a source (#1166)?

    ``write_source`` replaces a TextUnit of the source, so a conflict on a TextUnit is a
    race and a resend can succeed. It never replaces a node of another type. A read
    that cannot tell gives False.
    """
    try:
        rows = ctx["graph"].get_nodes_by_id(source_id)
    except Exception:  # noqa: BLE001 -- cannot tell
        return False
    return isinstance(rows, list) and len(rows) == 1 and rows[0].get("node_type") not in (None, "TextUnit")


def _id_is_free(ctx: dict[str, Any], node_id: str) -> bool | None:
    """Has the graph no node with this id? ``None`` when it cannot tell (#1184)."""
    try:
        rows = ctx["graph"].get_nodes_by_id(node_id)
    except Exception:  # noqa: BLE001 -- cannot tell
        return None
    return not rows if isinstance(rows, list) else None


def _source_takes_id(source_id: str) -> bool:
    """``write_source`` makes no node for a longer id, so its text does not take the id of a node."""
    return len(source_id) <= SOURCE_NODE_ID_BUDGET


_SEND_THE_TEXT = "correct the node, and send the text with a source_id that no node has"


def _id_is_needed(source_id: str) -> str:
    """Why a text was not written when a node that this request could not store has its id (#1184)."""
    return (
        f"{source_id} (evidence/TextUnit): not written because a node of the same request that was not stored needs "
        f"the id; {_SEND_THE_TEXT}"
    )


def _derived_text_ids(source_id: str, text: str) -> tuple[str | None, str | None]:
    """The two derived ids for a text whose source id is taken, in the order of use (#470, #483)."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:TEXT_DIGEST_CHARS]
    return derive_text_id(source_id), derive_text_id(source_id, digest)


def _free_text_ids(
    ctx: dict[str, Any], pack_id: str, source_id: str, text: str, needed: Collection[str | None],
) -> list[str]:
    """The derived ids that can be built and that no unstored node of the request ``needed`` (#1184).

    An id that another pack has stays: no node of the request can get it, and the write refuses the text there.
    When the owner cannot be read, the id is left to the node.
    """
    return [
        slot for slot in _derived_text_ids(source_id, text)
        if slot is not None and (
            slot not in needed
            or _node_probe_conflict(ctx, "evidence", "TextUnit", slot, pack_id) not in (None, CONFLICT_UNVERIFIABLE)
        )
    ]


def _text_node_props(pack_id: str, text: str, meta: dict[str, Any]) -> dict[str, Any]:
    """The properties of the evidence/TextUnit node of a request text."""
    return {
        "pack_id": pack_id, "text": text,
        **{key: meta[key] for key in ("title", "source") if meta.get(key)},
    }


class _TextUnreadableError(RuntimeError):
    """A node that can hold the text of the request could not be read (#1152)."""


def _same_text_node(
    ctx: dict[str, Any], pack_id: str, source_id: str, node_props: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """The stored TextUnit of this source that already has the request's text (#1152).

    Return its id and its stored properties. The caller writes these properties again, so
    the graph accepts the node and the other stores get what an earlier write missed. A
    node with the request's title comes first. ``None``: no such node.
    Raise ``_TextUnreadableError`` when a node could not be read and no other one has the text.
    """
    found: tuple[str, dict[str, Any]] | None = None
    unread = False
    for slot in (source_id, *_derived_text_ids(source_id, node_props["text"])):
        if slot is None:
            continue
        try:
            rows = ctx["graph"].get_nodes_by_id(slot)
        except Exception:  # noqa: BLE001 -- cannot tell
            unread = True
            continue
        if not isinstance(rows, list) or len(rows) > 1 or any(row.get("property_decode_error") for row in rows):
            unread = True
            continue
        if not rows:
            continue
        kept = dict(rows[0])
        place = (kept.pop("space", None), kept.pop("node_type", None), kept.pop("pack_id", None))
        kept.pop("owner_id", None)  # The write gate sets it again.
        if (
            place != ("evidence", "TextUnit", pack_id)
            or kept.get("text") != node_props["text"]
            or (slot != source_id and kept.get("source_id") != source_id)
        ):
            continue
        # The graph adds id. Put it last for both planned rows and JSONB reads.
        kept["id"] = kept.pop("id", slot)
        if kept.get("title") == node_props.get("title"):
            return slot, kept
        found = found or (slot, kept)
    if found is None and unread:
        raise _TextUnreadableError(source_id)
    return found


class _PlannedRows:
    """The graph as the text of a request sees it: the nodes of the request come first."""

    def __init__(self, graph: Any) -> None:
        self._graph = graph
        self.rows: dict[str, dict[str, Any]] = {}

    def get_nodes_by_id(self, node_id: str) -> list[dict[str, Any]]:
        row = self.rows.get(node_id)
        return self._graph.get_nodes_by_id(node_id) if row is None else [row]


def _content_texts(
    ctx: dict[str, Any], principal: Any, pack_id: str, *,
    nodes: Any, text: str | None, source_id: str | None, metadata: dict[str, Any], text_as_node: bool,
) -> Iterator[list[str]]:
    """``_ingest_into_pack``가 임베딩할 글을 같은 순서로 낸다(#331). 아무것도 쓰지 않는다.

    쓰기와 같은 검사와 같은 읽기로 정한다. 쓰기가 거부할 항목은 건너뛴다. 준비한 뒤에 상태가 바뀌면 쓰기가
    다른 글을 임베딩할 수 있다.
    """
    from opencrab.common.graph_identity import NodeIdentityConflict
    from opencrab.ontology.claim_status import ClaimStatusError
    from opencrab.pack.prepared_write import planned_node
    from opencrab.pack.source_writer import reject_source_nul

    graph = ctx["graph"]
    planned: dict[str, str | None] = {}  # id마다 먼저 쓸 노드의 지문
    seen = _PlannedRows(graph)
    invalid: set[str | None] = set()
    refused: set[str] = set()  # 문법이 거부한 노드의 id
    unsettled: set[str] = set()  # 소유를 읽지 못해 다시 보내야 하는 노드의 id
    for item in nodes or []:
        if item_problem("node", item):
            invalid.add(_item_id(item))
            continue
        try:
            props = dict(item.get("properties") or {})
            apply_pack_tag(props, pack_id)
            node = {**item, "properties": props}
            made, digest = planned_node(graph, principal, pack_id, node, docs=ctx["docs"], vector=ctx.get("vector"))
        except (GrammarValidationError, ClaimStatusError):
            refused.add(item["node_id"])
            continue
        except IdentityUnverifiableError:
            unsettled.add(item["node_id"])
            continue
        except (ValueError, TypeError, NodeIdentityConflict):
            continue
        if reason := _node_probe_conflict(ctx, node["space"], node["node_type"], node["node_id"], pack_id):
            if reason == CONFLICT_UNVERIFIABLE:
                unsettled.add(node["node_id"])
                if made:
                    yield [made]
            continue
        if node["node_id"] not in planned:
            planned[node["node_id"]] = digest
            seen.rows[node["node_id"]] = {**props, "space": node["space"], "node_type": node["node_type"]}
        if made and planned[node["node_id"]] == digest:  # 다르면 앞 노드가 먼저 쓰여 그래프가 이 노드를 거부한다.
            yield [made]

    if not (text and source_id) or is_reserved_id(source_id) or _text_errors(text, source_id, metadata):
        return
    try:
        reject_source_nul(text, metadata, graph, ctx.get("docs"), ctx.get("vector"))
    except ValueError:
        return
    if source_id in (invalid | unsettled) - planned.keys():
        return
    needed = (invalid | refused | unsettled) - planned.keys()
    keeps_id = source_id in needed and _id_is_free(ctx, source_id) is not False
    if not text_as_node and source_id not in planned:
        if not (keeps_id and _source_takes_id(source_id)) and not _source_probe_conflict(ctx, source_id, pack_id):
            yield [text]
        return
    props = _text_node_props(pack_id, text, metadata)

    def made_at(slot: str, slot_props: dict[str, Any]) -> str | None:
        """이 자리에 쓸 때 임베딩할 글. ``None``이면 그래프가 신원 충돌로 거부한다."""
        node = {
            "space": "evidence", "node_type": "TextUnit", "node_id": slot,
            "properties": slot_props if slot == source_id else {**slot_props, "source_id": source_id},
        }
        try:
            made, digest = planned_node(graph, principal, pack_id, node, docs=ctx["docs"], vector=ctx.get("vector"))
        except NodeIdentityConflict:
            return None
        return made if planned.get(slot, digest) == digest else None  # 같은 요청의 노드가 먼저 이 id를 쓴다.

    view = {**ctx, "graph": seen}

    def next_slots() -> list[tuple[str, dict[str, Any]]]:
        """원문 id를 쓰지 못할 때의 자리. 쓰기와 같은 함수로 정한다."""
        derivable = keeps_id or _derivable_source(view, source_id, pack_id)
        if derivable is None:
            return []
        try:
            stored = _same_text_node(view, pack_id, source_id, props)
        except _TextUnreadableError:
            return []
        if stored is not None:
            return [stored]
        return [(slot, props) for slot in _free_text_ids(ctx, pack_id, source_id, text, needed)] if derivable else []

    slots: list[tuple[str, dict[str, Any]]] = next_slots() if keeps_id else [(source_id, props)]
    for slot, slot_props in slots:
        if _node_probe_conflict(ctx, "evidence", "TextUnit", slot, pack_id) not in (None, CONFLICT_UNVERIFIABLE):
            return
        try:
            made = made_at(slot, slot_props)
        except ValueError:
            return
        if made is not None:
            embeddings.expect("text", slot)
            if made:
                yield [made]
            return
        if slot == source_id and len(slots) == 1:  # 원문 id가 충돌했다.
            slots += next_slots()


# The receipt keys that confirm a saved text.
_TEXT_CONFIRMATIONS = ("graph", "docs", "vector", "documents")


def _text_landed(stores: dict[str, Any]) -> bool:
    """True when a store status confirms that the text is saved (#1011).

    The graph status alone is not enough. When the graph commits and then raises, the
    builder finds the node and writes the other stores, but ``graph`` stays an error (#495).
    """
    from opencrab.ontology.builder import store_write_succeeded

    return any(store_write_succeeded(stores, key) for key in _TEXT_CONFIRMATIONS)


def _store_text_under_derived_id(
    ctx: dict[str, Any], pack_id: str, source_id: str, derived_id: str,
    node_props: dict[str, Any], node_errors: list[str], stores: dict[str, Any], final_rejections: list[str],
    *, defer_conflict: bool = False,
    create_load: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Write ``node_props`` as an evidence/TextUnit at ``derived_id`` (#470).

    The write is the ordinary ``add_node`` path. Ownership, the graph
    create-or-verify rule and the doc and vector fan-out do not change. The node
    carries ``source_id`` (the id of the source LogEntry or TextUnit), a key that
    a pack fork remaps. A node at ``source_id`` itself does not carry it (#1152).

    Return ``(outcome, receipt)``. The receipt is the result of ``add_node``, or an
    empty dict when no call returned one. The outcome is one of four values.
    ``"stored"``: the receipt reports no store failures. Optional stores can
    still be unavailable.
    ``"failed"``: ``add_node`` reported a store failure. The graph write may have landed.
    ``"rejected"``: an identity check or an exception refused the item. When a
    resend cannot succeed (#480), the code is added to ``final_rejections``.
    ``"occupied"``: only with ``defer_conflict`` true (#483). The ownership probe
    passed and the graph refused the id with an identity conflict. The function
    then reports nothing, so the caller can try the next slot.
    For the other outcomes the function reports the result in ``node_errors``
    and ``stores["evidence_node"]``. It never raises for a per-item failure.
    """
    from opencrab.ontology.builder import store_write_failures

    props = node_props if derived_id == source_id else {**node_props, "source_id": source_id}
    embeddings.decide("text", derived_id)
    try:
        reason = _node_probe_conflict(ctx, "evidence", "TextUnit", derived_id, pack_id)
        if reason:
            msg = _identity_reject_message("node", source_id, reason)
            node_errors.append(msg)
            stores["evidence_node"] = msg
            if reason != CONFLICT_UNVERIFIABLE:
                final_rejections.append(REJECT_DERIVED_CONFLICT)
            return "rejected", {}
        result = ctx["builder"].add_node(
            space="evidence", node_type="TextUnit", node_id=derived_id,
            properties=props, pack_id=pack_id,
            create_load=create_load,
        )
    except NodeIdentityConflict:
        if defer_conflict:
            return "occupied", {}
        node_errors.append(derived_conflict_message(source_id, derived_id))
        stores["evidence_node"] = "rejected (derived id conflict)"
        logger.warning("_ingest_into_pack: derived id conflict for %s", source_id)
        final_rejections.append(REJECT_DERIVED_CONFLICT)
        return "rejected", {}
    except ValueError as exc:
        node_errors.append(f"{source_id} (evidence/TextUnit): {client_error_text('_ingest_into_pack', exc)}")
        stores["evidence_node"] = f"error: {type_or_action(exc)}"
        final_rejections.extend(_final_codes(exc))
        return "rejected", {}
    except Exception as exc:  # noqa: BLE001 -- per-item report, as the text branch does
        node_errors.append(
            f"{source_id} (evidence/TextUnit): {safe_tool_error('_ingest_into_pack', exc)}"
        )
        stores["evidence_node"] = f"error: {type_or_action(exc)}"
        return "rejected", {}
    receipt = result if isinstance(result, dict) else {}
    failures = store_write_failures(receipt.get("stores") or {})
    if failures:
        node_errors.append(f"{derived_id} (evidence/TextUnit): " + "; ".join(failures))
        stores["evidence_node"] = "; ".join(failures)
        return "failed", receipt
    stores["evidence_node"] = f"ok (derived id for {source_id})"
    return "stored", receipt


def _final_codes(exc: Exception) -> list[str]:
    """The reject code of an exception that the same input always meets, or none (#480, #1158, #1166).

    An exception that is not in this list can come from the state of a store. A
    resend can then succeed.
    """
    if isinstance(exc, IdentityUnverifiableError):
        return []
    for types, code in (
        (IdentityWriteRejectedError, REJECT_FOREIGN_PACK),
        ((GrammarValidationError, EdgeSpaceMismatchError, RelationLimitError), REJECT_GRAMMAR),
        (GraphPropertyValidationError, REJECT_ITEM),
        (EdgeIdentityConflict, REJECT_EDGE_CONFLICT),
    ):
        if isinstance(exc, types):
            return [code]
    return []


def _item_id(item: Any) -> str | None:
    """The id of a node item that the shape check refused, when it has a usable one."""
    node_id = item.get("node_id") if isinstance(item, dict) else None
    return node_id if isinstance(node_id, str) and node_id else None


def _text_errors(text: Any, source_id: Any, metadata: dict[str, Any]) -> list[str]:
    """Why the text of a request cannot be stored as sent (#1166). It reads no store."""
    named = {**{key: value for key, value in metadata.items() if isinstance(value, str)}, "text": text, "source_id": source_id}
    return [f"{name}: {problem}" for name, value in named.items() if (problem := text_problem(value))]


def _refused(receipt: Any) -> str | None:
    """The ``refused`` field of a write receipt (#952)."""
    return receipt.get("refused") if isinstance(receipt, dict) else None


def _warn_dropped_alias(dropped: str | None, kind: str, ident: str) -> None:
    """Surface a retired `pack` alias that disagreed with the destination pack.

    Caller-facing boundary, so the drop is not silent (#171). It is not an
    error: pack_id is authoritative here by construction, and refusing the
    whole write over a redundant legacy key would be a worse trade.
    """
    if dropped is None:
        return
    logger.warning(
        "%s %s: dropped retired 'pack' alias %r that disagreed with the "
        "destination pack_id", kind, ident, dropped,
    )


def _ingest_into_pack(
    pack_id: str,
    *,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    text: str | None = None,
    source_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    text_as_node: bool = True,
    tenant_id: str = "default",
    subject_id: str | None = None,
    create_load: bool = False,
    auto_id: bool = False,
) -> dict[str, Any]:
    """Store caller-supplied nodes/edges and/or embed text, all tagged with pack_id. No server LLM.

    Bills at most one ``ingest`` billing event per call, and none for a call
    that saved nothing (issue #66). With ``text_as_node=False``, the text
    counts only when its documents or vector write landed. It is shared by
    pack_create/pack_ingest so both go through a single instrumentation
    point rather than each needing its own billing call. Uses ``source_id``
    when text was ingested, else falls back to ``pack_id`` (on_ingest's
    signature requires a non-None string).

    Parameters
    ----------
    text_as_node:
        Both branches now produce the same ``evidence/TextUnit`` graph node
        (#74); the flag no longer decides whether the text is visible to
        graph-based features. What it still decides is the rest of the shape.
        If this request also writes a node at the text id, both settings use
        the default path to keep that node and its properties (#1344).

        When True (default), ``text`` goes through ``builder.add_node``
        directly: graph + doc_nodes + vector, the vector carrying the NODE's
        assembled text and node-shaped metadata. ``hybrid.ingest`` and
        ``upsert_source`` are skipped, so there is no ``doc_sources``
        row and the source does not appear in source listings or the
        free-tier source quota.

        When False, the write goes through ``source_writer.write_source``:
        the same graph node plus a ``doc_sources`` row, and the vector
        carries the RAW text with source-shaped metadata. That path also
        declines to create a node for a ``source_id`` too long to survive as
        a node id through a fork remap -- ``add_node`` above has no such
        carve-out.

        With ``text_as_node=True`` the write at ``source_id`` can meet a graph
        identity conflict. The node at that id can be an evidence LogEntry or an
        evidence TextUnit of the same pack. Then the conflict does not by itself
        reject the text (#470, #488). The function leaves that node alone and
        tries two derived TextUnit ids in order (#483). A Codex session puts a
        LogEntry at the id. A Claude session puts its first text, a TextUnit, at
        the id.

        A TextUnit with the same text and metadata does not conflict. The write
        is idempotent and ``evidence_node`` is ``source_id``.

        A stored TextUnit of this source can have the same text and another
        title, source or other properties (#1152). Then the function adds no node. It
        writes that node again with its stored properties, which completes a
        store that an earlier write missed. ``evidence_node`` is that node and
        ``text_ingested`` is True. When the title or the source differs,
        ``warnings`` says that the stored title and source did not change, and
        ``added_nodes`` and the billing do not count the write. When a node that can hold the text
        cannot be read, the function rejects the text and a resend can succeed.

        Slot 1 is ``derive_text_id(source_id)``. When that id is too long to
        build, the function rejects the item with ``node_identity_conflict``.
        Slot 1 can already hold another node or another text after the
        ownership probe passed. Then slot 2 is ``derive_text_id(source_id,
        digest)``. ``digest`` is the first 16 hex of the sha256 of the text.

        When slot 2 is too long to build, the function does not try it. It
        reports the slot 1 conflict as ``derived_id_conflict``. A node of
        another pack at a slot id rejects the text without a further slot. The
        length checks are the ``SOURCE_NODE_ID_BUDGET`` and
        ``NODE_ID_COLUMN_LIMIT`` checks of ``derive_text_id``.

        ``evidence_node`` is the id that holds the text, and
        ``stores["evidence_node"]`` names the original id. A derived TextUnit
        names its source in its ``source_id`` property. A text stored at
        ``source_id`` itself has no such property, and its node id is the
        source. A different node type, space or pack still rejects the item.
        So does a conflict on the final derived id.

        ``text_ingested`` is True only when a store status confirms that the
        text is saved (#1011). A rejected text, a write that failed before a store had
        the text, and a write that was rolled back give False. It can be True
        in a partial result: ``stores`` names the store that failed.

        ``refused`` is in a partial result when a receipt of the builder or of
        the source writer has it (#952). The first value in the order nodes,
        edges, text is reported.

        A node item of the same request can have the id ``source_id``. That
        node can fail to land in the graph with a retryable error. Then the
        function does not store the text, for either value of this flag (#484).

        A text at that id blocks the node: the resend gets a final identity
        conflict. The text error goes to ``node_errors``. ``stores["evidence_node"]``
        is ``"deferred (node with this id not written)"``. When another item
        with that id landed in the graph, the function stores the text as usual.
        A resend that writes the node stores the text by the rules above.
        The text also waits when the shape check refused that node (#1166). That
        refusal is final: the caller corrects the node and sends both again.

        When the grammar refused that node and the graph has no node with the
        id, the text does not take the id either (#1184). With
        ``text_as_node=True`` it goes to the derived ids above, so an old client
        keeps its text. A derived id that an unstored node of the request needs
        is not used. With False, or when no derived id is left, the text is
        refused, and the caller sends it with another id. A source that makes no
        node, because its id is too long, is stored as usual. A corrected node of
        any type then lands, and a text that is already next to it counts as stored.
        The same text without the node stays at the derived id too.

        A partial result carries ``retryable`` and, when it is False,
        ``reject_codes`` (#480). The table "pack_ingest partial 결과의 retryable
        표" in docs/mcp-protocol-compat.md defines both. ``pack_create`` drops
        these keys and ``refused`` from its own response.

        Collapsing the two into one path would change ``added_nodes`` /
        ``evidence_node`` and the vector shape for existing callers, so it is
        deliberately left alone.
    create_load:
        True for the first content load of a pack that is still ``creating``
        (#939). Each write then goes through
        ``write_gate.authorize_create_load``. ``pack_ingest`` into a ``ready``
        pack keeps False.
    auto_id:
        True when the request named no ``source_id`` and the caller made it from
        the text. With ``text_as_node=False`` the text then never replaces
        another text at that id (#1461). ``_auto_source_slot`` has the rules.
    """
    from opencrab.common.graph_identity import (
        GraphSchemaMigrationRequired,
        GraphWriteUnavailable,
        NodeIdentityConflict,
    )
    from opencrab.grammar.causal import fold_warnings
    from opencrab.grammar.validator import validate_edge, validate_node
    from opencrab.mcp.tools import _get_context
    from opencrab.ontology.builder import (
        VECTOR_OF_SOURCE,
        store_write_failures,
        store_write_succeeded,
    )
    from opencrab.ontology.claim_status import ClaimStatusError
    from opencrab.pack.source_writer import reject_source_nul

    ctx = _get_context()
    added_nodes = 0
    added_edges = 0
    node_errors: list[str] = []
    edge_errors: list[str] = []
    warnings: list[str] = []
    edge_warnings: list[tuple[str, str]] = []
    stores: dict[str, Any] = {}
    evidence_node: str | None = None
    # Billing-only signal (issue #66 codex review, findings [4]/[6]): kept
    # deliberately SEPARATE from added_nodes/added_edges below.
    # added_nodes/added_edges require store_write_failures() to see zero
    # failures across ALL stores (graph + every optional one) — that is this
    # tool's own, stricter, pre-existing "did I fully write this" accounting
    # for its response body (added_nodes/node_errors), and changing it would
    # ripple into that response contract for no billing-accuracy reason.
    # Billability only needs the graph store (the system of record) to have
    # landed — the same rule graph.py/harness.py/apply.py already use — so
    # it is computed here independently via store_write_succeeded(), proving
    # the billing gate (`wrote_anything` below) is driven by that one
    # function alone, not by store_write_failures()-derived counters.
    billable_write = False
    # #480: one code per item that failed for a final reason. A resend of the
    # same input cannot fix it. Every other error in a partial result stays
    # retryable. Errors outside the table in docs/mcp-protocol-compat.md
    # propagate and make no partial result.
    final_rejections: list[str] = []
    # #952: the first ``refused`` value of the receipts, in the order nodes, edges, text.
    refused: str | None = None
    # #484: node ids of this request that landed in the graph, and node ids
    # whose graph write failed for a retryable reason. The text must not take
    # an id that a node of this request still needs.
    landed_ids: set[str] = set()
    unsettled_ids: set[str] = set()
    # #1166: the reject code of a node item that is final and can name a node that does not exist.
    refused_nodes: dict[str, str] = {}

    for index, item in enumerate(nodes or []):
        problem = item_problem("node", item)
        if problem:
            node_errors.append(f"nodes[{index}]: {problem}")
            final_rejections.append(REJECT_ITEM)
            if node_id := _item_id(item):
                refused_nodes[node_id] = REJECT_ITEM
            continue
        item_space, item_node_type, item_node_id = item["space"], item["node_type"], item["node_id"]
        try:
            reject_nul("properties", item.get("properties"), ctx.get("graph"), ctx.get("docs"), ctx.get("vector"))
            # Grammar validation BEFORE the probes, not just inside
            # builder.add_node afterwards: no store sees a node_type that the
            # whitelist did not accept. validate_node reads no store, so
            # builder.add_node re-running it is cheap.
            try:
                validate_node(item_space, item_node_type).raise_if_invalid()
            except ValueError as exc:
                # #168: narrow catch around this ONE call only -- its
                # message is built entirely from a static allowed-types list
                # plus the caller's own supplied (invalid) node_type, never
                # backend or filesystem detail. Kept unchanged per design's
                # narrow-catch principle; this is a pre-existing, reviewed
                # caller-facing message, not the broad `except Exception`
                # below that this fix targets.
                node_errors.append(f"{item_node_id}: {exc}")
                final_rejections.append(REJECT_GRAMMAR)
                refused_nodes.setdefault(item_node_id, REJECT_GRAMMAR)
                continue
            if is_reserved_id(item_node_id):
                node_errors.append(_reserved_message("node", item_node_id))
                final_rejections.append(REJECT_RESERVED_ID)
                continue
            reason = _node_probe_conflict(
                ctx, item_space, item_node_type, item_node_id, pack_id
            )
            if reason:
                node_errors.append(
                    _identity_reject_message("node", item_node_id, reason)
                )
                if reason != CONFLICT_UNVERIFIABLE:
                    final_rejections.append(REJECT_FOREIGN_PACK)
                else:
                    unsettled_ids.add(item_node_id)
                continue
            props = dict(item.get("properties") or {})
            _warn_dropped_alias(apply_pack_tag(props, pack_id), "node", item_node_id)
            node_result = ctx["builder"].add_node(
                space=item_space,
                node_type=item_node_type,
                node_id=item_node_id,
                properties=props,
                pack_id=pack_id,
                create_load=create_load,
            )
            # add_node never raises for a per-store failure (see builder.py's
            # module docstring) — it reports "error: ..." inside the returned
            # stores map instead, so a bare try/except here would count a
            # failed write as a success. Inspect the map explicitly.
            node_stores = node_result.get("stores") if isinstance(node_result, dict) else None
            refused = refused or _refused(node_result)
            failures = store_write_failures(node_stores or {})
            if failures:
                node_errors.append(f"{item_node_id}: " + "; ".join(failures))
            else:
                added_nodes += 1
            if store_write_succeeded(node_stores or {}, "graph"):
                billable_write = True
                landed_ids.add(item_node_id)
            else:
                unsettled_ids.add(item_node_id)
        except NodeIdentityConflict as exc:
            # #468: global node identity rejects an id that already names a
            # different node. This is an intended per-item rejection.
            # ontology_add_node and the legacy text branch report it the same
            # way. Log no traceback for it.
            node_errors.append(node_conflict_message(item_node_id, exc))
            final_rejections.append(REJECT_NODE_CONFLICT)
            logger.warning("_ingest_into_pack: node identity conflict for %s", item_node_id)
        except GraphPropertyValidationError as exc:
            node_errors.append(f"{item_node_id}: {client_error_text('_ingest_into_pack', exc)}")
            final_rejections.extend(_final_codes(exc))
            refused_nodes.setdefault(item_node_id, REJECT_ITEM)
        except ClaimStatusError as exc:
            # #1090: the text is a fixed rule, and a resend gets the same answer.
            node_errors.append(f"{item_node_id}: {exc}")
            final_rejections.append(REJECT_GRAMMAR)
            refused_nodes.setdefault(item_node_id, REJECT_GRAMMAR)
        except Exception as exc:
            # #480: the builder's grammar verdict on the node (a property check) is
            # final. Its text can quote a property value, so the generic safe text stays.
            node_errors.append(f"{item_node_id}: {safe_tool_error('_ingest_into_pack', exc)}")
            codes = _final_codes(exc)
            final_rejections.extend(codes)
            if codes:
                refused_nodes.setdefault(item_node_id, codes[0])
            else:
                unsettled_ids.add(item_node_id)

    for index, item in enumerate(edges or []):
        problem = item_problem("edge", item)
        if problem:
            edge_errors.append(f"edges[{index}]: {problem}")
            final_rejections.append(REJECT_ITEM)
            continue
        item_from_space, item_from_id, item_relation = item["from_space"], item["from_id"], item["relation"]
        item_to_space, item_to_id = item["to_space"], item["to_id"]
        try:
            reject_nul("properties", item.get("properties"), ctx.get("graph"))
            # Same ordering rule as the node loop above: `relation` must clear
            # the whitelist before any store sees it.
            try:
                validate_edge(item_from_space, item_to_space, item_relation).raise_if_invalid()
            except ValueError as exc:
                # #168: narrow catch, same rationale as the node loop's
                # equivalent -- the grammar validator's own message, built
                # from a static allowed-relations list plus the caller's own
                # supplied value.
                edge_errors.append(f"{item_from_id}->{item_to_id}: {exc}")
                final_rejections.append(REJECT_GRAMMAR)
                continue
            # #808 9.3: an edge FROM a reserved id is version-owned. An edge TO one is allowed.
            if is_reserved_id(item_from_id):
                edge_errors.append(_reserved_message("edge from", f"{item_from_id}->{item_to_id}"))
                final_rejections.append(REJECT_RESERVED_ID)
                continue

            # Endpoint types are resolved the same way builder.add_edge
            # resolves them (graph.lookup_node_type). A `None` result means
            # the node genuinely does not exist -- since #162,
            # lookup_node_type no longer returns None for "the lookup query
            # itself failed"; it raises GraphReadCapabilityUnavailable
            # instead, which this loop's own narrow `except
            # GraphReadCapabilityUnavailable` below catches and reports
            # through edge_errors (#168: narrowed from a bare `except
            # Exception` -- this exception class's message never embeds
            # backend/driver text, only the node_id/node_type the caller
            # already supplied or owns, so it keeps its own message), failing
            # this edge closed exactly like the other "cannot verify" cases
            # in _foreign_pack. Treating an unresolvable endpoint as "no
            # conflict, skip the probe" would be unsafe regardless: if the
            # underlying fault cleared before builder.add_edge ran its own
            # lookup, the write would proceed there with no pack_id check
            # at all.
            graph_store = ctx.get("graph")
            lookup = getattr(graph_store, "lookup_node_type", None) if graph_store is not None else None
            try:
                from_type = lookup(item_from_id) if lookup is not None else None
                to_type = lookup(item_to_id) if lookup is not None else None
            except GraphReadCapabilityUnavailable as exc:
                edge_errors.append(f"{item_from_id}->{item_to_id}: {receipt_text(exc)}")
                continue
            missing = [
                (space, node_id) for space, node_id, node_type in (
                    (item_from_space, item_from_id, from_type), (item_to_space, item_to_id, to_type),
                ) if node_type is None
            ]
            if missing and lookup is not None:
                # #1166: the same words as the receipt of ``ontology_add_edge``.
                edge_errors.append(
                    f"{item_from_id}->{item_to_id}: no match (missing node: {', '.join(map('/'.join, missing))}); "
                    "write the node first, then send the edge again"
                )
                # The same request writes this node, and it always refuses it.
                final_rejections.extend([refused_nodes[key] for _, key in missing if key in refused_nodes][:1])
                continue
            if missing:
                edge_errors.append(
                    _identity_reject_message(
                        "edge", f"{item_from_id}->{item_to_id}", "unverifiable"
                    )
                )
                continue
            reason = _edge_probe_conflict(
                ctx, from_type, item_from_id, item_relation, to_type, item_to_id, pack_id
            )
            if reason:
                edge_errors.append(
                    _identity_reject_message(
                        "edge", f"{item_from_id}->{item_to_id}", reason
                    )
                )
                if reason != CONFLICT_UNVERIFIABLE:
                    final_rejections.append(REJECT_FOREIGN_PACK)
                continue

            props = dict(item.get("properties") or {})
            _warn_dropped_alias(apply_pack_tag(props, pack_id), "edge", item.get("id") or "?")
            edge_result = ctx["builder"].add_edge(
                from_space=item_from_space,
                from_id=item_from_id,
                relation=item_relation,
                to_space=item_to_space,
                to_id=item_to_id,
                properties=props,
                pack_id=pack_id,
                create_load=create_load,
            )
            # Same as above: a missing edge endpoint is reported as
            # stores["graph"] = "no match (missing node: ...)" without
            # raising, so it must be read out of the stores map too.
            edge_stores = edge_result.get("stores") if isinstance(edge_result, dict) else None
            refused = refused or _refused(edge_result)
            failures = store_write_failures(edge_stores or {})
            if failures:
                edge_errors.append(f"{item_from_id}→{item_to_id}: " + "; ".join(failures))
            else:
                added_edges += 1
            if isinstance(edge_result, dict):
                edge_warnings.extend(("", text) for text in edge_result.get("warnings", []))
            if store_write_succeeded(edge_stores or {}, "graph"):
                billable_write = True
        except (
            EdgeIdentityConflict, IdentityWriteRejectedError, EdgeSpaceMismatchError, RelationLimitError,
            GraphPropertyValidationError,
        ) as exc:
            # The text names the edge of the request (#993) and its endpoints, and never the other pack (#353).
            # Both endpoints passed the owner check before it names their spaces and edges (#1103, #1093).
            edge_errors.append(f"{item_from_id}→{item_to_id}: {client_error_text('_ingest_into_pack', exc)}")
            final_rejections.extend(_final_codes(exc))
            logger.warning(
                "_ingest_into_pack: edge refused for %s -> %s (%s)", item_from_id, item_to_id, type(exc).__name__,
            )
        except Exception as exc:
            edge_errors.append(f"{item_from_id}→{item_to_id}: {safe_tool_error('_ingest_into_pack', exc)}")
            final_rejections.extend(_final_codes(exc))

    text_ingested = False
    text_rejected = False
    # #1184: the ids that a node of this request still needs. The text does not take one of them.
    needed = (refused_nodes.keys() | unsettled_ids) - landed_ids
    # The grammar refused the node with the id of the text, and the graph has no node with it.
    # ``None``: the graph cannot tell.
    keeps_id: bool | None = False
    if text and source_id and source_id not in unsettled_ids and not is_reserved_id(source_id):
        keeps_id = refused_nodes.get(source_id) == REJECT_GRAMMAR and _id_is_free(ctx, source_id)
    text_errors = _text_errors(text, source_id, metadata or {}) if text and source_id else []
    if not text_errors and text and source_id and (text_as_node or source_id in landed_ids):
        try:
            reject_source_nul(text, metadata or {}, ctx.get("graph"), ctx.get("docs"), ctx.get("vector"))
        except ValueError as exc:
            text_errors.append(client_error_text("_ingest_into_pack", exc))
    if text_errors:
        # #1166: the text is stored as sent or not at all.
        node_errors.append("; ".join(text_errors))
        stores["evidence_node"] = "rejected (invalid text)"
        text_rejected = True
        final_rejections.append(REJECT_ITEM)
    elif text and source_id and source_id not in landed_ids and refused_nodes.get(source_id) == REJECT_ITEM:
        # #1166: as below, but the caller must correct the node first.
        node_errors.append(
            f"{source_id} (evidence/TextUnit): not written because the node with "
            "this id in the same request is invalid; correct the node and send both again"
        )
        stores["evidence_node"] = "rejected (node with this id is invalid)"
        text_rejected = True
        final_rejections.append(REJECT_ITEM)
    elif text and source_id and (source_id in unsettled_ids - landed_ids or keeps_id is None):
        # #484: a node of this request with this id did not reach the graph,
        # and a resend can write it. Storing the text now would take the id and
        # make that resend a final identity conflict. The text waits for the
        # resend. See the docstring.
        node_errors.append(
            f"{source_id} (evidence/TextUnit): not written because the node with "
            "this id in the same request was not written; resend the request"
        )
        stores["evidence_node"] = "deferred (node with this id not written)"
    elif text and source_id and is_reserved_id(source_id):
        # #808 W-07: the text would take a version-owned id. Final rejection, nothing written.
        msg = _reserved_message("source", source_id)
        node_errors.append(msg)
        stores["evidence_node"] = msg
        text_rejected = True
        final_rejections.append(REJECT_RESERVED_ID)
    elif text and source_id and keeps_id and not text_as_node and _source_takes_id(source_id):
        # #1184: this branch writes a source row and a node, both with the id ``source_id``.
        node_errors.append(_id_is_needed(source_id))
        stores["evidence_node"] = "rejected (a refused node needs the id)"
        text_rejected = True
        final_rejections.append(REJECT_GRAMMAR)
    elif text and source_id:
        meta = dict(metadata or {})
        _warn_dropped_alias(apply_pack_tag(meta, pack_id), "source", source_id)
        # issue #52 follow-up: the legacy branch below (text_as_node=False)
        # writes this same `meta` into both the vector store (hybrid.ingest)
        # and doc_sources (upsert_source) with no `space` tag, so
        # spaces-filtered queries could never match it. The text_as_node=True
        # branch a few lines down already tags its TextUnit node
        # `space="evidence"` — this is the same kind of content (raw
        # ingested text), so default it to the same space here for
        # consistency, while still letting an explicit caller-supplied
        # `metadata["space"]` (e.g. apps/api/main.py's IngestRequest.metadata,
        # which already passes arbitrary caller metadata straight through)
        # win. Existing rows written before this change remain untagged —
        # see the space-filter warning in HybridQuery.query() and #52's
        # backfill note.
        meta.setdefault("space", "evidence")

        if text_as_node or source_id in landed_ids:
            # Materialise text as a 9-space evidence/TextUnit graph node so it
            # becomes a grammar-compliant first-class node (graph + doc_nodes +
            # vector), all tagged with pack_id.  builder.add_node handles vector
            # embedding internally, so we skip hybrid.ingest / upsert_source
            # to avoid duplicate writes under the same source_id.
            node_props = _text_node_props(pack_id, text, meta)
            # #470: ``text_rejected`` is True when an identity check or the derived id
            # refused the text. A store failure does not set it.
            try:
                reason = _node_probe_conflict(
                    ctx, "evidence", "TextUnit", source_id, pack_id
                )
                if reason:
                    msg = _identity_reject_message("node", source_id, reason)
                    node_errors.append(msg)
                    stores["evidence_node"] = msg
                    text_rejected = True
                    if reason != CONFLICT_UNVERIFIABLE:
                        final_rejections.append(REJECT_FOREIGN_PACK)
                elif keeps_id:
                    raise NodeIdentityConflict("the text does not take the id")
                else:
                    embeddings.decide("text", source_id)
                    evidence_result = ctx["builder"].add_node(
                        space="evidence",
                        node_type="TextUnit",
                        node_id=source_id,
                        properties=node_props,
                        pack_id=pack_id,
                        create_load=create_load,
                    )
                    # Same store-map inspection as the node/edge loops above —
                    # a per-store failure here would otherwise still count as a
                    # successful evidence node.
                    evidence_stores = (
                        evidence_result.get("stores")
                        if isinstance(evidence_result, dict)
                        else None
                    )
                    refused = refused or _refused(evidence_result)
                    text_ingested = _text_landed(evidence_stores or {})
                    if (evidence_stores or {}).get("vector") == VECTOR_OF_SOURCE:
                        warnings.append(
                            f"{source_id}: a source with this id is already stored, so semantic search finds the "
                            "text of that source. If your text is different, send it with another source_id"
                        )
                    failures = store_write_failures(evidence_stores or {})
                    if failures:
                        node_errors.append(
                            f"{source_id} (evidence/TextUnit): " + "; ".join(failures)
                        )
                        stores["evidence_node"] = "; ".join(failures)
                    else:
                        evidence_node = source_id
                        added_nodes += source_id not in landed_ids
                        stores["evidence_node"] = "ok"
                    if store_write_succeeded(evidence_stores or {}, "graph"):
                        billable_write = True
            except NodeIdentityConflict as exc:
                # #468: the id already names a different node. #470, #488: when that
                # node is a same-pack LogEntry or TextUnit, this function writes the
                # text to a new TextUnit under a derived id and leaves that node
                # unchanged.
                # #1184: a node of another type can have the text of an earlier request next to it.
                derivable = keeps_id or _derivable_source(ctx, source_id, pack_id)
                try:
                    stored = None if derivable is None else _same_text_node(ctx, pack_id, source_id, node_props)
                except _TextUnreadableError:
                    derivable, stored = None, None
                blocked = ({source_id} if keeps_id else needed.intersection(_derived_text_ids(source_id, text))) if derivable else set()
                slots = _free_text_ids(ctx, pack_id, source_id, text, needed) if derivable else []
                if stored is None and not slots and blocked:
                    # #1184: the derived id is too long to build, or a node of this request needs it.
                    node_errors.append(_id_is_needed(source_id))
                    stores["evidence_node"] = "rejected (a refused node needs the id)"
                    text_rejected = True
                    if blocked <= refused_nodes.keys():
                        final_rejections.append(min(refused_nodes[key] for key in blocked))
                elif stored is None and not slots:
                    # The marker is fixed. store_write_failures() does not read it
                    # as a failure because it has no "error:" or "no match" prefix.
                    # The caller's id spelling cannot change that.
                    node_errors.append(
                        f"{source_id} (evidence/TextUnit): not written because a node that can have this text could "
                        "not be read; resend the request" if keeps_id else node_conflict_message(source_id, exc)
                    )
                    stores["evidence_node"] = "rejected (node identity conflict)"
                    logger.warning("_ingest_into_pack: node identity conflict for %s", source_id)
                    text_rejected = True
                    # ``None`` means the read could not tell. A derived id too
                    # long to build, or a definite other node, is final.
                    if derivable is not None:
                        final_rejections.append(REJECT_NODE_CONFLICT)
                else:
                    # #483: slot 1 is ``<id>#text``. The graph can refuse slot 1
                    # after the ownership probe passed. Then slot 2 is
                    # ``<id>#text-<digest of the text>``. Each text of a continued
                    # session gets its own TextUnit. A foreign pack at slot 1 stays
                    # a final refusal.
                    # #1152: when a node already has the text, that node is written
                    # again as it is. No other slot is tried.
                    # #1184: a slot that a node of this request still needs is not in ``slots``.
                    slot, slot_props = stored or (slots[0], node_props)
                    settled = len(final_rejections)
                    kept_as_is = stored is not None and (slot in landed_ids or any(
                        slot_props.get(key) != node_props.get(key) for key in ("title", "source")
                    ))
                    outcome, receipt = _store_text_under_derived_id(
                        ctx, pack_id, source_id, slot, slot_props,
                        node_errors, stores, final_rejections, defer_conflict=True, create_load=create_load,
                    )
                    if outcome == "occupied" and stored is None:
                        if len(slots) < 2:
                            node_errors.append(derived_conflict_message(source_id, slot))
                            stores["evidence_node"] = "rejected (derived id conflict)"
                            logger.warning(
                                "_ingest_into_pack: derived id conflict for %s", source_id
                            )
                            final_rejections.append(REJECT_DERIVED_CONFLICT)
                            outcome = "rejected"
                        else:
                            slot = slots[1]
                            outcome, receipt = _store_text_under_derived_id(
                                ctx, pack_id, source_id, slot, node_props,
                                node_errors, stores, final_rejections, create_load=create_load,
                            )
                    text_rejected = outcome == "rejected"
                    if text_rejected and keeps_id and len(final_rejections) > settled:
                        node_errors[-1] += f" (derived id {slot!r}); {_SEND_THE_TEXT}"
                    if outcome in ("stored", "occupied"):
                        evidence_node = slot
                    if outcome == "stored" and not kept_as_is:
                        added_nodes += 1
                    if outcome == "occupied":
                        # The stored node has another owner id, for example.
                        warnings.append(
                            f"{source_id}: node '{slot}' already has this text, but it could not be written "
                            "again, so the other stores were not checked"
                        )
                    if evidence_node is not None and (kept_as_is or outcome == "occupied"):
                        stores["evidence_node"] = "ok (text already stored)"
                    if evidence_node is not None and kept_as_is:
                        warnings.append(
                            f"{source_id}: node '{slot}' already has this text, so no node was added "
                            "and its stored title and source did not change"
                        )
                    derived_stores = receipt.get("stores") or {}
                    refused = refused or _refused(receipt)
                    text_ingested = outcome == "occupied" or _text_landed(derived_stores)
                    if store_write_succeeded(derived_stores, "graph") and not kept_as_is:
                        billable_write = True
            except Exception as exc:
                node_errors.append(f"{source_id} (evidence/TextUnit): {safe_tool_error('_ingest_into_pack', exc)}")
                codes = _final_codes(exc)
                final_rejections.extend(codes)
                text_rejected = bool(codes)
                # Same shape as builder.py's _safe_store_status(exc) -- the
                # exception's type name only, never str(exc) -- kept inline
                # here (not imported) since this is the only pack.py site
                # writing a `stores[...]` marker from a caught exception
                # rather than from a builder.add_node/add_edge return value.
                stores["evidence_node"] = f"error: {type_or_action(exc)}"
        else:
            # Legacy path: through the write_source chokepoint (#148/#74),
            # which now also materialises an evidence/TextUnit graph node
            # ahead of the doc_sources row and the vector -- see
            # opencrab/pack/source_writer.py for why (graph leg first and
            # required, one ownership stamp shared by all three legs).
            asked, title = source_id, meta.get("title")
            kept_node = None
            if auto_id:
                source_id, meta, kept_node, reason = _auto_source_slot(
                    ctx, pack_id, source_id, meta, text, landed_ids | needed
                )
            else:
                reason = _source_probe_conflict(ctx, source_id, pack_id)
            if reason:
                node_errors.append(_identity_reject_message("source", source_id, reason))
                if reason != CONFLICT_UNVERIFIABLE:
                    final_rejections.append(REJECT_FOREIGN_PACK)
            else:
                from opencrab.auth import current_principal
                from opencrab.pack.source_writer import validate_source_input, write_source

                # #74: only these four become a response. NOT `except
                # Exception` like the evidence branch above -- write_source now
                # runs the builder, which re-runs `authorize`, and a registry
                # that went down between the two checks raises a bare
                # RuntimeError. Absorbing that into `node_errors` would report
                # an authorization failure as a partial success. Anything
                # outside this tuple propagates to the dispatcher on purpose.
                #
                # The two graph types are defensive only: write_source turns
                # them into a `stores["graph"]` failure itself, so in the normal
                # flow they never arrive here.
                invalid_input = True
                try:
                    # #662: write_source runs this check too. It reads no store, so a refusal
                    # here is final. A ValueError after it can come from the stores.
                    checked = validate_source_input(
                        meta, source_id=source_id, principal=current_principal(), pack_id=pack_id
                    )
                    reject_source_nul(text, checked, ctx["graph"], ctx["docs"], ctx["vector"])
                    invalid_input = False
                    write_result = write_source(
                        ctx["sql"], ctx["hybrid"], ctx["docs"], ctx["vector"],
                        graph=ctx["graph"],
                        text=text, source_id=source_id,
                        metadata=meta, pack_id=pack_id, create_load=create_load,
                        kept_node=kept_node,
                    )
                except (
                    ValueError,
                    NodeIdentityConflict,
                    GraphSchemaMigrationRequired,
                    GraphWriteUnavailable,
                ) as exc:
                    node_errors.append(f"{source_id} (evidence/TextUnit): {client_error_text('_ingest_into_pack', exc)}")
                    if invalid_input:
                        final_rejections.append(REJECT_SOURCE_INPUT)
                    elif isinstance(exc, NodeIdentityConflict):
                        if _other_node_holds(ctx, source_id):
                            final_rejections.append(REJECT_NODE_CONFLICT)
                    else:
                        final_rejections.extend(_final_codes(exc))
                else:
                    stores.update(write_result.get("stores", {}))

                    # #74: the legacy branch now materialises the same node the
                    # text_as_node=True branch does, so the response must stop
                    # reporting zero. Gated on POSITIVE graph confirmation --
                    # `store_write_failures` treats neither the long-id
                    # carve-out's "skipped (...)" nor a missing key as a
                    # failure, so a negative-list check alone would count a node
                    # that was never written. The second half mirrors the
                    # evidence branch's own "no store failed" rule so the two
                    # `added_nodes` contributions in one response mean the same
                    # thing.
                    write_stores = write_result.get("stores") or {}
                    if store_write_succeeded(write_stores, "graph") and not (
                        store_write_failures(write_stores)
                    ):
                        evidence_node = source_id
                        added_nodes += 1

                    refused = refused or _refused(write_result)
                    text_ingested = _text_landed(write_stores)
                    if not text_ingested and not store_write_failures(write_stores):
                        # #928: a source id too long for a graph node, with no
                        # document store and no vector store. "skipped" and
                        # "unavailable" are not failures, but no store has the text.
                        node_errors.append(f"{source_id}: no store saved the text")
                    if text_ingested and source_id != asked:
                        warnings.append(
                            f"{asked}: this id now has another text, which did not change, so your text is stored "
                            f"at '{source_id}'. To replace a stored text, send its id as source_id"
                        )
                    if text_ingested and (meta.get("title") or "") != (title or ""):
                        warnings.append(f"{source_id}: this id already has this text, so its stored title did not change")

    # #66 codex re-review, findings [4]/[6]: the billing gate must be
    # provably driven by store_write_succeeded() ALONE, not by
    # store_write_failures()-derived counters (added_nodes/added_edges are
    # kept for the tool's own response body — see `billable_write`'s
    # docstring-comment above the node loop — but must not leak into this
    # decision). billable_write already covers every node/edge/evidence-node
    # write via store_write_succeeded(..., "graph"). The text_as_node=False
    # legacy branch now writes a graph node too (via write_source, #74), but
    # this gate deliberately does not look at that key (design v13 §4.9 pins
    # today's billing meaning) -- its own signal is store_write_succeeded()
    # against vector and documents BY NAME (it used to be the key-less form,
    # which meant the same thing back when those were the only two keys in the
    # map; see the block below the gate) — positive confirmation that at least
    # one of the two actually came back a recognized "ok"-prefixed status
    # (see that function's docstring in builder.py for the full success-value
    # inventory this is based on, and why "unavailable" alone must not bill).
    text_stores_failed = bool(store_write_failures(stores))  # for `status` below only
    # #74 pins the two keys this check has always actually seen. Before the
    # graph leg existed, `stores` on this branch held exactly `documents` and
    # `vector`, so the key-less form and this one are the SAME predicate
    # today -- the change preserves the gate rather than altering it. Written
    # out because the graph leg now merges `graph`/`docs`/`sql` into the same
    # map, and a key-less "any store came back ok" would start billing a call
    # whose doc_sources row failed but whose graph node landed. Money gates do
    # not get to change as a side effect.
    legacy_text_landed = text_ingested and not text_as_node and (
        store_write_succeeded(stores, "documents")
        or store_write_succeeded(stores, "vector")
    )
    wrote_anything = billable_write or legacy_text_landed
    if wrote_anything:
        billing_result = ctx["billing"].on_ingest(tenant_id, subject_id, source_id or pack_id)
        if not billing_result.get("ok"):
            # #105: don't repeat the on_node_write/on_query pattern of
            # discarding emit()'s result — surface a failed persist in this
            # module's own log context too, without failing the
            # (already-succeeded) ingest.
            logger.warning(
                "on_ingest billing event failed to persist (pack_id=%s): %s",
                pack_id, billing_result.get("error_summary", "billing_write_failed"),
            )
    ctx["hybrid"].invalidate_bm25_cache()

    # Partial failure = any node/edge write error, or any leftover "error:"/
    # "no match" status sitting in the legacy text-path `stores` dict (vector/
    # documents). pack_create/pack_ingest
    # both build their response as
    # {"status": "ok", ..., **ingest_result} — since ingest_result is spread
    # last, this "status" wins over their literal "ok" and callers get an
    # accurate top-level signal instead of an unconditional "ok".
    status = "partial" if node_errors or edge_errors or text_stores_failed else "ok"

    # #480: a partial result is retryable unless every error is a final
    # rejection. A rejected text puts its diagnostic message into
    # ``stores["evidence_node"]``. That message is not a store failure.
    result_extra: dict[str, Any] = {}
    if status == "partial":
        failure_stores = {
            k: v for k, v in stores.items() if not (text_rejected and k == "evidence_node")
        }
        retryable = (
            len(node_errors) + len(edge_errors) > len(final_rejections)
            or bool(store_write_failures(failure_stores))
        )
        result_extra["retryable"] = retryable
        if not retryable:
            result_extra["reject_codes"] = sorted(set(final_rejections))
        if refused:
            result_extra["refused"] = refused

    return {
        "status": status,
        "pack_id": pack_id,
        "added_nodes": added_nodes,
        "added_edges": added_edges,
        "node_errors": node_errors,
        "edge_errors": edge_errors,
        "stores": stores,
        "text_ingested": text_ingested,
        "evidence_node": evidence_node,
        **({"warnings": told} if (told := [text for _edge, text in fold_warnings(edge_warnings)] + warnings) else {}),
        **result_extra,
    }


_QUERY_DEFAULT_LIMIT = 10


@tool(
    "content_pack_list",
    {
        "description": (
            "List content packs with pack_id, title, node count, is_owner and the UTC times of "
            "creation, last ingest and last change. With query, rank them by keyword relevance. Use "
            "it to find a pack_id. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_nodes": {"type": "integer", "description": (
                    "Only return packs with at least this many nodes, when node counts are known "
                    "(default 0)."
                ), "default": 0},
                "query": {"type": "string", "description": "Optional search text. When given, only packs scoring above zero are returned, ordered by relevance."},
                "limit": {"type": "integer", "description": "Maximum packs to return. Defaults to 10 when `query` is given, unlimited otherwise."},
            },
            "required": [],
        },
    },
    details=(
        "List content packs loaded in the localcrab ontology graph. Returns pack_id, node count, "
        "and display title for each pack, whether you own it (is_owner), and three UTC times: "
        "created_at, ingested_at (last write that put content in) and updated_at (last change of any "
        "kind). null means the time is not known. Your own fork also has forked_from, the pack_id of "
        "its source, which can be deleted or private now. Without `query` this is the full list; with `query` the "
        "packs are filtered and ranked by deterministic keyword relevance (pack_id, title, "
        "description, source label, keywords/tags/category). `total` is the number of returned "
        "packs; `truncated` is true when more packs match."
    ),
    argument_details={
        "min_nodes": "Only return packs with at least this many nodes, when node counts are known (default 0 -- see node_count_known in the response).",
        "limit": (
            "Maximum packs to return, 0 or more. Defaults to 10 when `query` is given, unlimited otherwise. "
            "A negative value is an error (#1299)."
        ),
    },
    order=9,
    access=AccessTier.READ,
)
def content_pack_list(
    min_nodes: int = 0,
    query: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """
    List content packs the caller can see, per the ``packs`` ownership/
    visibility registry.

    #146: the registry (``opencrab.pack.ownership.list_packs_for`` — the
    caller's own packs plus every non-private one, #143 invariant 3) is now
    the SOURCE of this list, not ``graph.list_packs()``'s node-count
    aggregation (#143 acceptance criteria: "graph.list_packs()를 팩 목록의
    권위로 쓰는 호출부가 0건"). A pack registered but not yet graph-loaded
    (e.g. right after ``pack_create``) still shows up; a graph-loaded
    pack_id with no registry row (shouldn't normally happen, but pre-#146
    legacy data before the backfill migration runs) is dropped rather than
    surfaced with no known owner.

    graph.list_packs(0) is consulted only as an AUXILIARY node-count
    source, joined onto the registry rows by pack_id. When the graph store
    is unavailable, or the aggregation call itself raises, node counts are
    simply unknown for every pack in this response (never a partial mix,
    never a top-level error) -- see ``node_count_known``/
    ``min_nodes_applied`` below.

    Response shape
    --------------
    Top-level ``node_count_known`` (bool) and ``min_nodes_applied`` (bool)
    describe the WHOLE response, always both true or both false together:

    - True: graph aggregation succeeded. Each pack's ``node_count`` is a
      real int (0 is a legitimate "no nodes yet" count, not "unknown").
      ``min_nodes`` was applied as a real filter.
    - False: graph unavailable or the aggregation call raised. Each pack's
      ``node_count`` is ``None`` -- "unknown", never guessed at or
      defaulted to 0. ``min_nodes`` is NOT applied (filtering on an unknown
      quantity would be arbitrary) -- every readable pack is returned.

    Each pack also has ``is_owner``, ``created_at``, ``ingested_at`` and
    ``updated_at`` (#504, see ``ownership.origin_fields``), and a fork of the
    caller has ``forked_from`` (#1171). They come from
    the registry row, so the list does not read the content for them.

    Parameters
    ----------
    min_nodes:
        Only return packs with at least this many nodes (default 0). Only
        takes effect when node counts are known -- see above.
    query:
        Optional relevance filter. Every readable registered pack is a
        candidate (not just graph-loaded ones); each is scored with the
        deterministic scorer ``score_packs`` on the pack texts of
        ``load_candidates`` (#91), and packs scoring zero are dropped.
        Ordering is ``(score desc, pack_id asc)``.
    limit:
        Cap on returned packs. Defaults to 10 when ``query`` is given. A negative
        number is an error (#1299).

    NOTE: pack_ingest calls this with NO arguments on purpose — its pack_id
    existence check is an exact membership test against the FULL list a
    caller can see. Passing a query there would shrink the candidate set and
    reject packs that really exist.
    """
    from opencrab.auth import current_principal
    from opencrab.config import get_settings
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.ontology.pack_registry import candidate_titles, load_candidates
    from opencrab.pack.ownership import list_packs_for, origin_fields

    from .graph import _checked_limit

    if limit is not None:
        try:
            limit = _checked_limit(limit)
        except ValueError as exc:
            return {"error": str(exc)}

    ctx = _get_context()
    graph = ctx["graph"]

    principal = current_principal()
    registry_rows = list_packs_for(ctx["sql"], principal)

    # Every backend implements list_packs() as a SQL GROUP BY — see
    # opencrab/stores/_graph_protocol.py.
    # Called unfiltered (0): min_nodes filtering now happens below, against
    # the registry-sourced candidate list, not delegated to the store.
    node_count_known = False
    graph_agg: dict[str, dict[str, Any]] = {}
    if getattr(graph, "available", False):
        try:
            graph_agg = {
                r["pack_id"]: r for r in graph.list_packs(0) if r.get("pack_id")
            }
            node_count_known = True
        except Exception as exc:  # noqa: BLE001 — aggregation is best-effort
            logger.debug("content_pack_list: graph.list_packs() aggregation failed: %s", exc)
            node_count_known = False
    min_nodes_applied = node_count_known

    # Whitespace-only query == no query (an empty filter must not return an
    # empty pack list). This is input normalisation, not term correction.
    query = _clean_str(query).strip() if query else ""
    # A query reads the texts of every pack once, for the titles and for the scores.
    data_dir = get_settings().local_data_dir
    candidates = load_candidates(registry_rows, data_dir, graph) if query else None
    titles = candidate_titles(registry_rows, data_dir, graph, candidates)
    enriched = []
    for row in registry_rows:
        pid = row["pack_id"]
        agg = graph_agg.get(pid)
        if node_count_known:
            node_count = agg["node_count"] if agg else 0
            if node_count < min_nodes:
                continue
        else:
            node_count = None
        enriched.append({
            "pack_id": pid,
            "node_count": node_count,
            "title": titles[pid],
            **origin_fields(row, principal.user_id),
        })

    if not query:
        if node_count_known:
            enriched.sort(key=lambda p: (-p["node_count"], p["pack_id"]))
        else:
            enriched.sort(key=lambda p: p["pack_id"])
        packs = enriched
        total = len(packs)
        response: dict[str, Any] = {
            "total": total,
            "node_count_known": node_count_known,
            "min_nodes_applied": min_nodes_applied,
            "packs": packs,
        }
        if limit is not None and total > limit:
            response["total"] = limit
            response["packs"] = packs[:limit]
            response["truncated"] = True
        return response

    scanned = len(enriched)
    ranked = _rank_packs(query, enriched, candidates or [])
    effective_limit = _QUERY_DEFAULT_LIMIT if limit is None else limit
    truncated = len(ranked) > effective_limit
    if truncated:
        ranked = ranked[:effective_limit]
    response = {
        "total": len(ranked),
        "node_count_known": node_count_known,
        "min_nodes_applied": min_nodes_applied,
        "query": query,
        "scanned": scanned,
        "packs": ranked,
    }
    if truncated:
        response["truncated"] = True
    return response


def _rank_packs(query: str, enriched: list[dict[str, Any]], candidates: list[Any]) -> list[dict[str, Any]]:
    """Score candidate packs against ``query``; deterministic ordering.

    ``enriched`` is content_pack_list's per-pack display list. ``candidates``
    come from ``load_candidates`` (#91).
    """
    from opencrab.ontology.pack_registry import score_packs

    shown = {item["pack_id"]: item for item in enriched}
    # (score desc, pack_id asc) -- same ordering whether node counts are
    # known or not (#146 C: node_count is no longer part of the tie-break,
    # since it can be null).
    return [
        {**shown[info.pack_id], "score": score, "matched": matched}
        for info, score, matched in score_packs(query, [info for info in candidates if info.pack_id in shown])
    ]


def _write_reserved_anchor(
    ctx: dict[str, Any],
    slug: str,
    subject_id: str,
    title: str,
    description: str | None,
    *,
    tool_name: str,
    resumed: bool,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Write the graph anchor of a pack reserved in ``creating``.

    This is the first step of ``_load_reserved_pack``. The function returns
    ``(error, [])`` when the caller must stop without a content load. The
    error is the response to return unchanged. The function returns
    ``(None, anchor_optional_failures)`` when the graph holds the anchor. The
    row is still ``creating`` then.

    The registry rules are the ones in ``pack_create``'s docstring. The
    function deletes the row only on an anchor identity conflict before the
    anchor write. A later failure never deletes the row. It demotes the row
    to ``partial``. A ``resumed`` row can already have content of an earlier
    attempt (#939), so the function neither deletes nor demotes it, and the
    owner can continue it again. ``tool_name`` only sets the prefix of the
    operator log lines.
    """
    from opencrab.mcp.tools import _clean_str
    from opencrab.ontology.builder import store_write_failures, store_write_succeeded
    from opencrab.pack.lifecycle import (
        ANCHOR_ABSENT,
        ANCHOR_GRAPH,
        ANCHOR_OPTIONAL_ONLY,
        anchor_properties,
        anchor_verdict,
        probe_anchor,
    )
    from opencrab.pack.ownership import (
        PACK_STATUS_CREATING,
        anchor_node_id,
        delete_pack_row,
        mark_pack_partial,
    )

    graph = ctx["graph"]
    docs = ctx["docs"]
    vector = ctx["vector"]
    anchor_id = anchor_node_id(slug)

    # #146 P1(a): the slug is only assigned above (registry may have
    # suffixed it on collision), so the anchor identity probe -- same
    # _node_probes 3-way check the node/edge loops use -- has to run here,
    # AFTER registration but BEFORE builder.add_node, so no store is ever
    # written to when the anchor identity is already someone else's.
    anchor_probe_reason = _node_probe_conflict(ctx, "resource", "Dataset", anchor_id, slug)
    if anchor_probe_reason is not None:
        error_msg = _identity_reject_message("node", anchor_id, anchor_probe_reason)
        if resumed:
            return _pack_error(ctx, slug, subject_id, error_msg), []
        # THE ONLY DELETE IN THIS FUNCTION (#170):
        # builder.add_node has not been called yet -- not here, not on any
        # earlier iteration, because this is the first and only anchor
        # write attempt this call makes -- so "no content was written for
        # this pack_id" is proven by control flow, no probe needed. The
        # slug was also reserved by begin_pack_creation a few lines above,
        # in THIS call, so no other request can have written under it
        # either. Both of those stop holding the instant builder.add_node
        # is actually called below, which is why no later branch in this
        # function deletes anything. A resumed row returned above: an earlier
        # call can have written under it.
        try:
            deleted = delete_pack_row(
                ctx["sql"], slug, subject_id, only_status=(PACK_STATUS_CREATING,)
            )
        except Exception:
            deleted = False
        if not deleted:
            # Delete failed outright, or matched zero rows (something else
            # moved this row out of 'creating' between begin_pack_creation
            # and here -- e.g. an operator's manual intervention, since no
            # other code path touches a 'creating' row before the writer
            # runs). Leaving it behind would strand a phantom 'creating'
            # row forever, so demote it instead: a 'partial' row is at
            # least visible to `packs repair-registry`'s reporting, where a
            # stuck 'creating' row is not (repair only acts on rows older
            # than its threshold, but reports both).
            try:
                mark_pack_partial(ctx["sql"], slug, subject_id)
            except Exception:
                logger.warning(
                    tool_name + ": could not demote pack_id=%s after a failed "
                    "compensating delete (identity-conflict branch)", slug,
                )
        return _pack_error(ctx, slug, subject_id, error_msg), []

    anchor_result: dict[str, Any] | None = None
    anchor_exc: Exception | None = None
    # The pack anchor is not billed (#114). It is the pack's own record, not
    # content the caller sent, so ``pack_create`` with no content adds no
    # ``ingest`` event.
    try:
        anchor_result = ctx["builder"].add_node(
            space="resource",
            node_type="Dataset",
            node_id=anchor_id,
            properties=anchor_properties(slug, _clean_str(title), _clean_str(description or "")),
            pack_id=slug,
            pack_anchor=True,
        )
    except Exception as exc:
        anchor_exc = exc
        # #168: `anchor_exc` also drives `graph_landed`'s value below, so
        # this branch keeps storing the exception object itself rather than
        # a pre-formatted string. The caller-facing text is built from it
        # further down (see the `write_detail` assignment) via the type
        # name only -- never str(exc). Log the redacted traceback here.
        logger.error(
            tool_name + ": anchor node write raised for pack_id=%s: %s",
            slug, exc, exc_info=True,
        )

    # ------------------------------------------------------------------
    # PAST THIS POINT, NOTHING IN THIS FUNCTION DELETES THE REGISTRY ROW
    # (#170 -- the rule is stated once, at the top of this
    # function, and enforced here by simply never calling delete_pack_row
    # again). Two reasons a probe-based delete would be unsafe from here
    # on, both measured against this codebase rather than assumed:
    #   (1) "the anchor probe came back absent" has never implied "this
    #       pack has zero content". When this was written the standing
    #       counterexample was load.py's chunk loader writing docs/vector
    #       outside write_gate.authorize; #205 closed that one, but the
    #       implication only ever held as long as EVERY writer was known
    #       and gated, which is a property a future writer can quietly
    #       take away without touching this file.
    #   (2) store_write_succeeded() is fail-closed: a commit followed by a
    #       dropped connection reads as "not landed" even when it landed,
    #       and a slow remote graph backend can still be about to commit
    #       after this function has already decided to act. Deleting on
    #       that ambiguity would delete the registry row out from under a
    #       pack whose anchor lands a moment later -- a graph ORPHAN with
    #       no registry row, exactly the state
    #       read_scope.assert_registry_covers_graph refuses to boot with.
    # Every failure from here on is a 'partial' demotion instead.
    # ------------------------------------------------------------------
    anchor_stores = anchor_result.get("stores") if isinstance(anchor_result, dict) else None
    # Same per-store inspection as _ingest_into_pack: add_node doesn't raise
    # for a per-store failure, it reports "error: ..."/"unavailable" (graph)
    # inside the returned stores map. graph is the system of record, so the
    # positive store_write_succeeded() check is the single source of truth
    # for whether the anchor actually landed -- not just "no error
    # reported".
    graph_landed = anchor_exc is None and store_write_succeeded(anchor_stores or {}, "graph")

    if anchor_exc is not None:
        # #168: the exception was already logged in full at the except site
        # above -- this caller-facing text carries only the type name.
        write_detail = f"anchor node write raised ({type(anchor_exc).__name__})"
    else:
        graph_failures = [
            f for f in store_write_failures(anchor_stores or {}) if f.startswith("graph:")
        ]
        write_detail = "anchor node write did not confirm in graph: " + (
            "; ".join(graph_failures) or "graph write did not succeed"
        )

    if not graph_landed:
        # store_write_succeeded()'s fail-closed reading may simply be
        # wrong -- re-probe the stores directly (the #146 follow-up's
        # "애매한 커밋 후 재조회") before believing "not landed".
        verdict = anchor_verdict(probe_anchor(graph, docs, vector, slug))
        if verdict == ANCHOR_GRAPH:
            # The ambiguous commit actually landed. Join the normal success
            # path below exactly as if store_write_succeeded had said so
            # the first time.
            graph_landed = True
        else:
            # optional-only / absent / unverifiable all take the SAME
            # registry action (mark_pack_partial, never delete) but must
            # give the operator a DISTINGUISHABLE reason.
            if verdict == ANCHOR_OPTIONAL_ONLY:
                probe_detail = (
                    "re-probe found the anchor in an optional store (docs/vector) "
                    "but NOT in graph -- by this system's definition the pack does "
                    "not exist yet"
                )
            elif verdict == ANCHOR_ABSENT:
                probe_detail = "re-probe found the anchor in no store at all"
            else:  # ANCHOR_UNVERIFIABLE
                probe_detail = (
                    "the anchor's landing status could not be verified (graph "
                    "unavailable, or the re-probe itself failed)"
                )
            if resumed:
                return _pack_error(
                    ctx, slug, subject_id,
                    f"{write_detail}. {probe_detail}. {_unfinished_hint(ctx)}",
                ), []
            try:
                mark_pack_partial(ctx["sql"], slug, subject_id)
            except Exception:
                logger.warning(
                    tool_name + ": could not demote pack_id=%s after an "
                    "unconfirmed anchor write (verdict=%s)", slug, verdict,
                )
            return _pack_error(
                ctx, slug, subject_id,
                f"{write_detail}. {probe_detail}. Pack '{slug}' marked "
                f"partial, not deleted. {_PARTIAL_HINT}",
            ), []

    # graph_landed is True here, either from the direct check above or from
    # the re-probe's ANCHOR_GRAPH verdict. Anything left in anchor_stores is
    # optional-store-only -- filtered to exclude any stale "graph:" entry from
    # an ambiguous attempt that the re-probe above has since confirmed.
    return None, [
        f for f in store_write_failures(anchor_stores or {}) if not f.startswith("graph:")
    ]


def _promote_loaded_pack(
    ctx: dict[str, Any],
    slug: str,
    subject_id: str,
    title: str,
    description: str | None,
    *,
    tool_name: str,
) -> dict[str, Any] | None:
    """Make a pack ``ready`` after its content load ended (#939).

    This is the last step of ``_load_reserved_pack``. The function returns
    None when the row is ``ready``, and else the error response. It leaves the
    row ``creating`` when the promotion outcome is unknown. In SQLite, the same
    request then continues the pack.
    """
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.lifecycle import PROBE_PRESENT, probe_anchor
    from opencrab.pack.ownership import (
        PACK_STATUS_CREATING,
        PACK_STATUS_READY,
        _insert_pack,
        get_pack,
        mark_pack_ready,
    )

    try:
        finalized = mark_pack_ready(ctx["sql"], slug, subject_id)
    except Exception:
        # The registry can be briefly unreachable (locked SQLite, a dropped
        # connection) with the content already committed. Letting that
        # propagate would abandon the call OUTSIDE this function's response
        # contract: the caller would get an exception instead of the
        # assigned pack_id -- which after slug suffixing they cannot
        # reconstruct -- while the row sits in 'creating'. Fall into the
        # reconciliation below instead, which re-reads the row and is
        # already written for exactly this question ("the transition's
        # outcome is unknown, what IS the row now?"). If the UPDATE did land
        # before the raise, the re-read sees 'ready' and this call continues
        # normally.
        logger.warning(
            tool_name + ": finalizing pack_id=%s raised; reconciling", slug,
            exc_info=True,
        )
        finalized = False

    if not finalized:
        # mark_pack_ready only matches a row that is STILL 'creating' and
        # STILL owned by subject_id (see its own docstring). Reaching here
        # therefore means either that call raised (above) or another actor
        # moved the row -- no branch above this point deletes or reassigns
        # it, so this function's own control flow never produces the
        # sub-cases below.
        try:
            row = get_pack(ctx["sql"], slug)
        except Exception as exc:
            # #168: str(exc) here would put a registry-read backend error
            # straight into an MCP response. Log the redacted traceback.
            logger.error(
                tool_name + ": get_pack failed while reconciling pack_id=%s "
                "after an anchor write: %s", slug, exc, exc_info=True,
            )
            return _pack_error(
                ctx, slug, subject_id,
                f"could not read the registry row of pack '{slug}' after its content "
                f"load ({type(exc).__name__}), so it is unknown if the pack is ready. "
                "Call content_pack_list first. If it lists the pack, do not send this request "
                f"again. If it does not: {_unfinished_hint(ctx)}",
            )

        if row is None:
            # No delete branch in this design reaches this point (see the
            # comment block above) -- only a manual `DELETE FROM packs` can
            # produce it. The anchor may still be in
            # graph, so re-register to avoid leaving a
            # graph ORPHAN with no registry row -- but ONLY when the graph
            # anchor is POSITIVELY confirmed for THIS slug; an unconfirmed
            # anchor must not be re-registered on a guess. The status is
            # 'creating', not 'ready' (#939): content writes after the row
            # vanished were refused, so the pack can be incomplete.
            try:
                anchor_confirmed = (
                    probe_anchor(ctx["graph"], ctx["docs"], ctx["vector"], slug).get("graph")
                    == PROBE_PRESENT
                )
            except Exception:
                anchor_confirmed = False
            reregistered = False
            if anchor_confirmed:
                try:
                    # PK-safe: if someone else's row already occupies this
                    # exact slug, _insert_pack returns False instead of
                    # overwriting it -- this call never writes into another
                    # subject's pack. That False is kept, not discarded:
                    # "we tried" and "it landed" are different claims and the
                    # message below makes one of them.
                    reregistered = _insert_pack(
                        ctx["sql"], slug, subject_id, _clean_str(title),
                        _clean_str(description or ""), None, status=PACK_STATUS_CREATING,
                    )
                    if not reregistered:
                        # PK conflict: some other row already holds this slug.
                        # Server-side only -- the response below must not say
                        # so (see its comment).
                        logger.warning(
                            tool_name + ": re-registration of orphaned anchor "
                            "pack_id=%s did not land; the slug is already "
                            "held by another row", slug,
                        )
                except Exception:
                    reregistered = False
                    logger.warning(
                        tool_name + ": re-registration of orphaned anchor "
                        "pack_id=%s raised", slug, exc_info=True,
                    )
            # This call cannot attribute the missing row to its own control
            # flow, so it never reports a success.
            return _pack_error(
                ctx, slug, subject_id,
                (
                    f"pack '{slug}'s registry row was missing after its content load "
                    f"(not caused by this call); "
                    + (
                        f"re-registered as unfinished. {_unfinished_hint(ctx)}"
                        if reregistered
                        # "not confirmed to land" rather than "did not
                        # land": one of the two causes is a raised insert,
                        # and an insert that raises after committing DID
                        # land. Same rule the anchor probe and the registry
                        # status already follow here -- not knowing is its
                        # own answer, never the negative one.
                        #
                        # Deliberately silent on WHY, too. The
                        # two causes are a PK conflict and a raised insert,
                        # and naming the first would report that the slug is
                        # occupied -- the one fact slug negotiation exists to
                        # keep out of responses (#143 invariant 7). Saying it
                        # for the raised case would also assert a cause never
                        # checked. Both are distinguished in the server log.
                        else "re-registration was attempted (its graph anchor "
                        "is confirmed present) but was not confirmed to land "
                        "-- see the server log."
                        if anchor_confirmed
                        else "NOT re-registered because its graph anchor could "
                        "not be confirmed present."
                    )
                ),
            )

        if row["owner_id"] != subject_id:
            # Someone else now owns this pack_id row -- never write into
            # it, never demote it (it may be their perfectly healthy pack).
            return _pack_error(
                ctx, slug, subject_id,
                f"pack '{slug}' is no longer owned by this caller after "
                f"its content load; refusing to finalize.",
                disclose_status=False,
            )

        if row["status"] != PACK_STATUS_READY:
            # Still ours but not 'ready'.
            #
            # 'creating' and ours is the state mark_pack_ready's own WHERE
            # matches, so it cannot be a rejection: the attempt above raised
            # before landing. The content is loaded, and in SQLite the same
            # request continues the row (#939). Demoting it here would close that way:
            # a 'partial' row waits for an operator.
            #
            # 'partial' means some other actor -- a repair-pass demotion, an
            # operator -- reached a conclusion with information this call
            # does not have. This branch does not promote the row itself, on
            # purpose, so that conclusion is confirmed rather than overruled.
            if row["status"] == PACK_STATUS_CREATING:
                detail = (
                    "could not be marked ready (the registry write did not go through). "
                    + _unfinished_hint(ctx)
                )
            else:
                detail = (
                    f"was moved to status={row['status']!r} by another "
                    f"process before this call could finalize it"
                )
            return _pack_error(ctx, slug, subject_id, f"pack '{slug}' {detail}")

        # row["status"] == "ready" and it is ours: an operator's --promote
        # already promoted it. Join the success path exactly as if
        # mark_pack_ready had returned True itself.
    return None


def _unfinished_hint(ctx: dict[str, Any]) -> str:
    """What the owner of an unfinished (``creating``) pack can do (#939)."""
    from opencrab.pack.ownership import continues_creations

    if continues_creations(ctx["sql"]):
        return "The pack is unfinished and no read shows it. Send the same request again to continue it."
    return (
        "The pack is unfinished, no read shows it, and this server cannot continue it. Its stored items "
        "keep their ids. First an operator must remove it with delete_pack. Then send the content again "
        "with pack_create, which can assign another pack_id."
    )


#: What the owner can do when the anchor write failed, before any content write (#939).
_PARTIAL_HINT = (
    "None of the content was stored, and no read shows this pack. Send the content again with "
    "pack_create, which assigns another pack_id. An operator can remove this pack with delete_pack."
)


#: The fixed text of a ``pack_create`` with an item that can never be stored (#1166).
_CREATE_REFUSED_ERROR = (
    "no pack was created and nothing was written: correct the items in node_errors and edge_errors, "
    "then send the whole request again"
)

#: The fixed text of a ``pack_create`` whose content was only partly stored (#928).
_CREATE_PARTIAL_ERROR = (
    "the pack was created, but some of its content was not stored; see node_errors, edge_errors "
    "and stores. Do not call pack_create again: correct the failed items and send only them to "
    "pack_ingest with this pack_id"
)


def _titled_text_id(ctx: dict[str, Any], old: str, pack_id: str, title: str, text: str) -> str | None:
    """The id from before #1344 that holds this title and this text: ``old`` or an id derived from it."""
    docs = ctx.get("docs")
    for key in (old, *_derived_text_ids(old, text)):
        if key is None:
            continue
        source = docs.get_source_scoped_exact(key, [pack_id]) if getattr(docs, "available", False) else None
        # The default path stores only a TextUnit.
        node = {} if source else ctx["graph"].get_node_by_id_scoped(key, [pack_id]) or {}
        if source:
            held = source["metadata"].get("title"), source["text"]
        elif (node.get("space"), node.get("node_type")) == ("evidence", "TextUnit"):
            held = node.get("title"), node.get("text")
        elif key == old and not node:
            return None
        else:
            continue
        if held == (title, text):
            return key
    return None


def _framed_text_ids(pack_id: str, title: str | None, text: str) -> Iterator[str]:
    """The ids made from a title and a text, in the order of use (#1344, #1461)."""
    from opencrab.mcp.tools import _clean_str

    framed = json.dumps([_clean_str(title or ""), _clean_str(text)], ensure_ascii=False, separators=(",", ":")).encode()
    while True:
        # No untitled UTF-8 text can start with this byte, even if it contains the same JSON.
        framed = b"\xff" + framed
        yield own_text_id(pack_id, hashlib.sha1(framed).hexdigest())


def _kept_metadata(stored: dict[str, Any], source_id: str) -> dict[str, Any]:
    """The stored metadata of a source for a retry of its text (#1472).

    The server writes the owner and the pack again. An old row can have an id or a space that
    ``validate_source_input`` refuses now (#544, #1169). The retry did not send that value, so it is left out.
    """
    own = (None, "", source_id)
    good = {"source_id": own, "node_id": own, "space": tuple(SPACES)}
    return {k: v for k, v in strip_retired_keys(stored).items()
            if k not in SOURCE_STAMPED and (k not in good or v in good[k])}


def _auto_source_slot(
    ctx: dict[str, Any], pack_id: str, source_id: str, meta: dict[str, Any], text: str, taken: Collection[str],
) -> tuple[str, dict[str, Any], tuple[dict[str, Any] | None, str | None] | None, str | None]:
    """Where ``write_source`` puts a text whose request named no ``source_id``, and with what metadata.

    A caller can correct the text at an automatic id, and then the first request can come
    again. The corrected text stays, and the text of the request goes to the next id (#1461). The
    same request always finds the same id. A stored text that is the same keeps its metadata and the
    properties of its node (#1472). ``taken`` has the ids that nodes of this request have or need.

    Returns the id, the metadata, the ``kept_node`` of ``write_source``, and the reason why the
    write must not run.
    """
    docs, graph = ctx["docs"], ctx["graph"]
    skipped = set(taken) - {source_id}
    for key in chain((source_id,), _framed_text_ids(pack_id, meta.get("title"), text)):
        if key in skipped:
            continue
        skipped.add(key)
        reason = _source_probe_conflict(ctx, key, pack_id)
        if reason:
            return key, meta, None, reason
        try:
            rows = graph.get_nodes_by_id(key)
            if any(
                row.get("node_type") != "TextUnit" or (row.get("pack_id") or pack_id) != pack_id
                or row.get("property_decode_error") for row in rows
            ):
                # ``write_source`` does not replace this node. It refuses the text and gives the reason.
                return key, meta, None, None
            node, digest = (graph.get_node_with_digest(key, node_type="TextUnit") if rows else None) or (None, None)
            source = docs.get_source(key) if getattr(docs, "available", False) else None
            if any(held.get("text") != text for held in (node, source) if held):
                continue
            kept = _kept_metadata(source["metadata"], key) if source else meta
            if not node:
                return key, kept, (None, None), None
            # A write that failed can have reached only the node, so the title of the node is the newest one.
            if (node.get("title") or "") != (kept.get("title") or ""):
                kept = {**kept, "title": node.get("title") or ""}
            # An old node can have a name or a ``node_id`` that the store refuses now. The retry did not send it.
            left_out = {*NODE_STAMPED, *NODE_FIELDS, "node_digest", "space_id", "property_decode_error"}
            props = {k: v for k, v in strip_retired_keys(node).items()
                     if k not in left_out and (k != "node_id" or v == key)}
            return key, kept, (props, digest or None), None
        except Exception as exc:  # noqa: BLE001 -- the text at the id can be another one
            logger.warning("stored text not read error_type=%s", type(exc).__name__)
            return key, meta, None, CONFLICT_UNVERIFIABLE
    raise AssertionError("the ids do not end")


def _text_source_id(
    pack_id: str, title: str | None, text: str | None, ctx: dict[str, Any] | None = None,
) -> str | None:
    """The source id of a request text that names none. A retry gets the same id."""
    from opencrab.mcp.tools import _clean_str

    if not text:
        return None
    title, text = _clean_str(title or ""), _clean_str(text)
    old = own_text_id(pack_id, hashlib.sha1((title + text).encode()).hexdigest())
    if not title:
        return old
    try:
        if ctx is not None and (held := _titled_text_id(ctx, old, pack_id, title, text)):
            return held
    except Exception as exc:  # noqa: BLE001
        # The write checks the owner of its id again. A new id can repeat a text, but it cannot replace one.
        logger.warning("legacy text id not checked error_type=%s", type(exc).__name__)
    return next(_framed_text_ids(pack_id, title, text))


def _holds_only_request_content(
    ctx: dict[str, Any],
    pack_id: str,
    *,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    text: str | None,
    source_id: str | None,
    text_as_node: bool,
) -> bool:
    """Is all content of the unfinished ``pack_id`` also in this request (#939)?

    The check compares the ids of nodes and edges. The pack's anchor does not
    count. A stored text must be the text of this request: the request can put
    its own text under a derived id, so an equal ``source_id`` with another text
    would publish the other text and report no error. A pack that holds anything
    else comes from a different request, and the caller must not continue it. A
    store that is not available raises.
    """
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.ownership import anchor_node_id

    def keys(items: Any, *names: str) -> set[tuple[str, ...]]:
        return {
            tuple(_clean_str(item.get(name, "")) for name in names)
            for item in items or [] if isinstance(item, dict)
        }

    node_ids = {node_id for (node_id,) in keys(nodes, "node_id")}
    node_ids.add(anchor_node_id(pack_id))
    edge_keys = keys(edges, "from_id", "relation", "to_id")
    text = _clean_str(text) if text and source_id else None
    # The ids that ``_ingest_into_pack`` tries for the text, in its order. It
    # goes to the next one only when the graph already has the one before.
    text_ids: list[str | None] = [source_id] if text else []
    if text and source_id and (text_as_node or source_id in node_ids):
        text_ids += _derived_text_ids(source_id, text)
    # A derived id names its source, so the text of another request at that id does not count (#1184).

    graph = ctx["graph"]
    # One row more than the request can explain is enough for a "no".
    stored_nodes = {
        row["props"].get("id"): row
        for row in graph.export_nodes_scoped([pack_id], len(node_ids) + len(text_ids) + 1)
    }
    unexplained = set(stored_nodes) - node_ids
    for text_id in text_ids:
        row = stored_nodes.get(text_id)
        if row is None:
            if text_id in node_ids:  # A node of the request needs the id and was refused (#1184).
                continue
            break
        if row.get("node_type") == "TextUnit" and row["props"].get("text") == text and (
            text_id == source_id or row["props"].get("source_id") == source_id
        ):
            unexplained.discard(text_id)
    if unexplained:
        return False
    stored_edges = graph.export_edges_scoped([pack_id], len(edge_keys) + 1)
    stored_sources = ctx["docs"].list_sources_scoped([pack_id], 2)
    return all(
        (row["source_props"].get("id"), row["relation"], row["target_props"].get("id"))
        in edge_keys
        for row in stored_edges
    ) and all(
        text is not None and (row["source_id"], row["text"]) == (source_id, text)
        for row in stored_sources
    )


def _load_reserved_pack(
    ctx: dict[str, Any],
    slug: str,
    subject_id: str,
    title: str,
    description: str | None,
    load: Callable[[], dict[str, Any]],
    *,
    tool_name: str,
    resumed: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any], list[str]]:
    """Fill a pack reserved in ``creating`` and make it ``ready`` (#170, #584, #939).

    ``pack_create`` and ``pack_ingest(create_if_missing=True)`` share this
    order: anchor, content, ``ready``. No read path shows a ``creating`` pack,
    so a process that ends in between leaves no pack that looks complete. The
    anchor comes first because an edge of the content can name it.

    ``load`` writes the content and returns the ``_ingest_into_pack`` result.
    Items that failed do not keep the pack from ``ready``: the response names
    them, and the owner sends them again with ``pack_ingest``, which needs a
    ``ready`` pack. An exception out of ``load`` gives no such list, so the
    row stays ``creating``, and in SQLite the same request continues it.

    Returns ``(error, ingest_result, anchor_optional_failures)``. When
    ``error`` is not None, it is the response to return unchanged.
    """
    from opencrab.pack.ownership import PACK_STATUS_CREATING

    embeddings.decide("pack", slug)
    error, anchor_failures = _write_reserved_anchor(
        ctx, slug, subject_id, title, description, tool_name=tool_name, resumed=resumed,
    )
    if error is not None:
        return error, {}, []
    try:
        ingest_result = load()
    except Exception as exc:
        # #168: the response carries the type name only; the log has the rest.
        logger.error(
            tool_name + ": content load raised for pack_id=%s: %s", slug, exc, exc_info=True,
        )
        error = _pack_error(
            ctx, slug, subject_id,
            f"the content load of pack '{slug}' stopped ({type_or_action(exc)}).",
        )
        # Another actor can have moved the row. Then the same request does not continue it.
        if error["registry_status"] == PACK_STATUS_CREATING:
            error["error"] += f" {_unfinished_hint(ctx)}"
        return error, {}, []
    error = _promote_loaded_pack(
        ctx, slug, subject_id, title, description, tool_name=tool_name,
    )
    if error is not None:
        # The caller must also see the items of its request that failed, and the warnings of the stored edges.
        error.update({
            key: ingest_result[key]
            for key in ("node_errors", "edge_errors", "warnings") if ingest_result.get(key)
        })
        if anchor_failures:
            error["anchor_errors"] = anchor_failures
    return error, ingest_result, anchor_failures


def _requested_pack_id(title: str, pack_id: str | None) -> tuple[str, dict[str, Any] | None]:
    """The id that ``pack_create`` tries first, or the refusal response. It reads no store."""
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.ownership import PACK_ID_BUDGET, validate_pack_id_format

    if pack_id is not None and not pack_id:
        # #180 후속: 빈 문자열은 "생략"이 아니라 "명시적으로 무효한 값"이다
        # (design-v1.md 는 `is not None` 을 명시 기준으로 뒀고, 형제 진입점
        # `fork_pack` 의 `new_pack_id=""` 도 같은 방식으로 즉시 거부한다).
        return "", {
            "error": "pack_id was supplied as an empty string; omit the "
            "parameter to auto-generate one from title"
        }
    # A long title gives a cut id, as in a fork without a name.
    slug = _clean_str(pack_id) if pack_id else _slugify(title)[:PACK_ID_BUDGET]
    if not slug:
        return "", {"error": "Could not derive a valid pack_id from title."}
    # #180: format/length validation, run before any registry lookup (below) so a rejection
    # never confirms or denies whether that exact slug is already taken (요구 2, 존재 비노출).
    reason = validate_pack_id_format(slug, max_len=PACK_ID_BUDGET)
    if reason is not None:
        return "", {"error": reason}
    return slug, None


def _unfinished_creation(
    ctx: dict[str, Any], owner_id: str, pack_id: str, *,
    nodes: Any, edges: Any, text: str | None, title: str | None, source_id: str | None, text_as_node: bool,
    match: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """The ``creating`` row that this request continues (``ownership.find_interrupted_creation``)."""
    from opencrab.pack.ownership import find_interrupted_creation

    return find_interrupted_creation(
        ctx["sql"], owner_id, pack_id,
        same_load=lambda candidate: _holds_only_request_content(
            ctx, candidate, nodes=nodes, edges=edges, text=text,
            source_id=source_id or _text_source_id(candidate, title, text, ctx), text_as_node=text_as_node,
        ),
        **(match or {}),
    )


def _content_stores(ctx: dict[str, Any]) -> Any:
    from opencrab.pack.ownership import ContentStores

    return ContentStores(ctx["graph"], ctx["docs"], ctx["vector"])


def _creation_plan(
    ctx: dict[str, Any], principal: Any, pack_id: str, title: str, description: str, content: dict[str, Any],
    *, resumed: bool,
) -> Any:
    """The embeddings of ``_load_reserved_pack``: the anchor, then the content (#331).

    A resumed creation continues only the row that the plan found. If another write
    deletes that row, or replaces it, the request is refused.
    """
    from opencrab.pack.lifecycle import anchor_properties
    from opencrab.pack.prepared_write import WritePlan, anchor_texts, read_generation

    embeddings.expect("pack", pack_id)
    anchor = anchor_texts(
        ctx["graph"], principal, pack_id, anchor_properties(pack_id, title, description),
        docs=ctx["docs"], vector=ctx["vector"])
    groups = chain(anchor, _content_texts(ctx, principal, pack_id, **content))
    if not resumed:
        return WritePlan(ctx["vector"], groups)
    return WritePlan(ctx["vector"], groups, read_generation(ctx["sql"], pack_id, must_exist=True))


def _plan_create(
    get_context: Callable[[], dict[str, Any]],
    title: str,
    pack_id: str | None = None,
    description: str | None = None,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    text: str | None = None,
    text_as_node: bool = True,
) -> Any:
    """``pack_create``가 임베딩할 글(#331). 예약이 받을 id를 같은 규칙으로 미리 고른다."""
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.ownership import free_pack_id

    principal = current_principal()
    slug, error = _requested_pack_id(title, pack_id)
    if error is not None or request_problems(nodes, edges, text=text, title=title, description=description):
        return None
    ctx = get_context()
    if not getattr(ctx["graph"], "available", False):
        return None
    names = {"title": _clean_str(title), "description": _clean_str(description or "")}
    unfinished = _unfinished_creation(
        ctx, principal.user_id, slug, nodes=nodes, edges=edges, text=text, source_id=None,
        text_as_node=text_as_node, match=names, title=title,
    )
    target = unfinished["pack_id"] if unfinished else free_pack_id(ctx["sql"], slug, _content_stores(ctx))
    if target is None:
        return None
    return _creation_plan(ctx, principal, target, names["title"], names["description"], {
        "nodes": nodes, "text": text, "source_id": _text_source_id(target, title, text, ctx),
        "metadata": {"title": names["title"], "source": "pack_create"}, "text_as_node": text_as_node,
    }, resumed=unfinished is not None)


@tool(
    "pack_create",
    {
        "description": (
            "Create a new pack from nodes, edges and text. If a call ends without a response, "
            "read the details before you send it again: a retry can make a second pack, and on "
            "PostgreSQL an operator must first remove the unfinished one. ontology_manifest has "
            "the valid values. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Pack title.",
                },
                "pack_id": {
                    "type": "string",
                    "description": "Defaults to a slug of title. A taken ID gets a random suffix.",
                },
                "description": {
                    "type": "string",
                    "description": "Pack description.",
                },
                "nodes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "space": {"type": "string", "description": "MetaOntology space (e.g. 'concept', 'resource')."},
                            "node_type": {"type": "string", "description": "Node type within the space (e.g. 'Entity', 'Document')."},
                            "node_id": {"type": "string", "description": "Stable unique identifier."},
                            "properties": {"type": "object", "description": "Arbitrary key/value node properties."},
                        },
                        "required": ["space", "node_type", "node_id"],
                    },
                },
                "edges": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from_space": {"type": "string"},
                            "from_id": {"type": "string"},
                            "relation": {"type": "string", "description": "Relation label (call ontology_manifest for valid relations per space pair)."},
                            "to_space": {"type": "string"},
                            "to_id": {"type": "string"},
                            "properties": {"type": "object"},
                        },
                        "required": ["from_space", "from_id", "relation", "to_space", "to_id"],
                    },
                },
                "text": {
                    "type": "string",
                    "description": "Store text as an evidence/TextUnit node by default.",
                },
                "text_as_node": {
                    "type": "boolean",
                    "default": True,
                    "description": "False also saves the source and embeds raw text unless nodes use its ID.",
                },
            },
            "required": ["title"],
        },
    },
    details=(
        "Create a new localcrab ontology pack and ingest content into it. "
        "Caller supplies pre-extracted nodes/edges (same shape as ontology_add_node/ontology_add_edge); "
        "the server does NOT call any LLM. pack_id is auto-slugged from title unless provided. "
        "Optional `text` is embedded locally into the vector/doc store (no external API). "
        "The pack becomes readable only after its content is loaded. "
        "If the call ends without a response, it can still be running and no list shows its pack. Wait until "
        "it cannot run any more, then call content_pack_list. If it does not list the pack, "
        "send the same request again: the server continues your unfinished pack and returns resumed=true. "
        "It continues a pack only when the title, description and pack_id are the same and the request "
        "contains all items already stored. Otherwise it creates another pack. "
        "A server on PostgreSQL never continues an unfinished pack. Its stored items keep their ids, so an "
        "operator must remove it before you send the request again. "
        "An operator can remove an unfinished pack with delete_pack. "
        "If the response has an error and registry_status ready, the pack exists but some content was not "
        "stored: send only the failed items to pack_ingest. "
        "An item with an unknown key, a missing key, an id that is not a string, or a value that is not JSON "
        "stops the whole request before a pack exists: put attributes inside properties. node_errors and "
        "edge_errors name each such item.\n\n"
        + _NINE_SPACE_HINT
    ),
    argument_details={
        "title": "The server uses the pack title to generate pack_id if you omit it.",
        "description": "The server stores the pack description on the anchor node.",
        "nodes": "Supply the pre-extracted ontology nodes to add to the pack.",
        "edges": "Supply the pre-extracted ontology edges to add to the pack.",
        "pack_id": (
            "Optional explicit pack_id slug. Auto-slugged from title if omitted. If the id is not "
            "free, the pack gets the id with a random suffix. The response has the id."
        ),
        "text": "Optional raw text. With text_as_node=true, write an evidence/TextUnit node. When source_id names a same-pack evidence LogEntry, or a same-pack evidence TextUnit with other content, use the derived id <source_id>#text before any fork suffix. If <source_id>#text would exceed the id length limit, the server refuses the text with node_identity_conflict. That id can already hold another node or another text after the ownership check passed. Then use <source_id>#text-<digest> instead, where the digest is the first 16 hex of the sha256 of the text. If one of these nodes already has the same text with another title, the server adds no node, keeps the stored title and says so in warnings. A node of another pack at <source_id>#text refuses the text. When the grammar refuses a node of the request with the id source_id, and no node has that id, the text also gets the derived id, so that you can correct the node and send it again. With text_as_node=false the server then refuses the text, unless source_id is too long for a node. If <source_id>#text is occupied and <source_id>#text-<digest> would exceed the id length limit, the server does not try it and refuses the text with derived_id_conflict. The response returns the id in evidence_node.",
        "text_as_node": "Both settings store text as an evidence/TextUnit graph node. True (default) writes graph+doc_nodes+vector with the node's own text; false additionally records a doc_sources row and embeds the raw text instead. If this request writes a node at the text id, both settings use the default path and report the text id in evidence_node. With false, a source_id too long to survive as a node id through a pack fork gets no node (the doc_sources row and vector are still written).",
    },
    order=13,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_create,
)
def pack_create(
    title: str,
    pack_id: str | None = None,
    description: str | None = None,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    text: str | None = None,
    text_as_node: bool = True,
) -> dict[str, Any]:
    """
    Create a new localcrab ontology pack and ingest content into it.

    Caller supplies pre-extracted nodes/edges; the server does NOT call any LLM.
    pack_id is auto-slugged from title unless explicitly provided.
    Optional text becomes an evidence/TextUnit graph node (#74):
    text_as_node=True (default) calls the builder directly, embedding the
    node's own summary text in the vector; text_as_node=False (legacy) goes
    through write_source instead, which writes the same graph node plus a
    doc_sources row and embeds the ORIGINAL text in the vector. That path
    makes no node for a source_id too long to survive a pack fork's id remap
    (the doc_sources row and vector are still written); text_as_node=True has
    no such carve-out. The
    ``ingest`` billing event's subject is the caller's server-derived
    ``current_principal()`` (#145) -- never a client argument; tenant_id
    stays fixed at 'default'.

    Registry lifecycle (#170, #939): the pack_id is reserved
    ``creating`` before any content is written and promoted to ``ready``
    when the content load ended. If the anchor cannot be confirmed
    after ``builder.add_node`` has run, the row is demoted to ``partial``
    -- never deleted. The ONE exception -- the ONLY branch anywhere in this
    function that deletes the registry row -- is an anchor identity
    conflict caught BEFORE ``builder.add_node`` is ever called, where "no
    content exists for this pack" is proven by control flow rather than by
    probing a store a slow remote commit could still be about to fill. See
    that branch's own comment for why no later failure deletes the row.

    A process that ends before that promotion leaves a ``creating`` row, which
    no read path shows. In SQLite, the same request from the same owner then
    continues that pack and adds ``resumed: True`` to the response
    (``ownership.find_interrupted_creation``). In PostgreSQL, the row stays
    until an operator deletes it (``ownership.continues_creations``).

    An optional store (docs or vector) that rejected the anchor, or individual
    nodes/edges that fail during the ingest below, do not keep the row from
    ``ready``. Those are reported in the RESPONSE's ``status``
    field as ``"partial"``, which is a different thing from the registry
    status of the same name. When requested content was not stored, the
    response also has a top-level ``error``, so ``tools/call`` marks it as a
    failure (#928). A failure of only the anchor's optional stores has none.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.pack.ownership import (
        PACK_STATUS_READY,
        anchor_node_id,
        begin_pack_creation,
    )

    principal = current_principal()
    tenant_id = "default"
    subject_id = principal.user_id
    slug, error = _requested_pack_id(title, pack_id)
    if error is not None:
        return error
    problems = request_problems(nodes, edges, text=text, title=title, description=description)
    if problems:
        # #939, #1166: an item with a wrong form is never stored. Refuse the request before the
        # reservation, so that the caller corrects it and sends it again as a whole.
        return {"error": _CREATE_REFUSED_ERROR, **problems}

    ctx = _get_context()
    graph = ctx["graph"]
    # #146 P1(a): reject before the registry row is created -- if the graph
    # (system of record for pack content, and where the identity-ownership
    # probes below read from) is down, there is nothing safe to register.
    # Same precondition pack_ingest already enforces; doing it here too
    # means graph-unavailable can never leave a registry row pointing at a
    # pack that was never actually written (docs/vector/audit partial
    # state with no compensating action needed, because nothing was
    # registered in the first place).
    if not getattr(graph, "available", False):
        return {"error": "graph store unavailable"}

    # #170: two-phase creation. The slug is reserved status='creating' --
    # NOT immediately ready -- so every read path (readable_pack_ids/
    # list_packs_for filter on status='ready') and every write path but this
    # call's own anchor and content writes (write_gate's default
    # allowed_statuses excludes 'creating') treats this pack as if it does not
    # exist yet, until it is
    # promoted or demoted below. Same slug-collision negotiation as
    # create_pack (see begin_pack_creation's docstring): a collision is
    # NEVER reported as an error (#143 invariant 7), so `slug` below may
    # differ from the caller's requested pack_id. The actually-assigned
    # pack_id is always in the response.
    interrupted = _unfinished_creation(
        ctx, subject_id, slug, nodes=nodes, edges=edges, text=text, title=title, source_id=None,
        text_as_node=text_as_node,
        match={"title": _clean_str(title), "description": _clean_str(description or "")},
    )
    try:
        slug = interrupted["pack_id"] if interrupted else begin_pack_creation(
            ctx["sql"],
            owner_id=subject_id,
            pack_id=slug,
            title=_clean_str(title),
            description=_clean_str(description or ""),
            stores=_content_stores(ctx),
        )
    except Exception as exc:
        # #168: str(exc) here would put backend registry text straight into
        # an MCP response (same pattern pack/fork.py's begin_pack_creation
        # call closes). Log the redacted traceback.
        logger.error(
            "pack_create: begin_pack_creation failed for pack_id=%s: %s",
            slug, exc, exc_info=True,
        )
        return {"error": f"pack registration failed ({type_or_action(exc)})"}

    error, ingest_result, anchor_optional_failures = _load_reserved_pack(
        ctx, slug, subject_id, title, description,
        lambda: _ingest_into_pack(
            slug,
            nodes=nodes,
            edges=edges,
            text=text,
            source_id=_text_source_id(slug, title, text, ctx),
            auto_id=True,
            metadata={"title": _clean_str(title), "source": "pack_create"},
            text_as_node=text_as_node,
            tenant_id=tenant_id,
            subject_id=subject_id,
            create_load=True,
        ),
        tool_name="pack_create",
        resumed=interrupted is not None,
    )
    if error is not None:
        return error

    # #480: retryable, reject_codes and refused belong to the pack_ingest contract. The
    # anchor errors below are not part of them, so pack_create does not repeat
    # the keys.
    ingest_result = {
        k: v for k, v in ingest_result.items() if k not in ("retryable", "reject_codes", "refused")
    }
    result = {
        "status": "ok",
        "pack_id": slug,
        "title": _clean_str(title),
        "anchor_node": anchor_node_id(slug),
        **ingest_result,
    }
    if interrupted:
        result["resumed"] = True
    if result["status"] == "partial":
        # #928: the caller asked for content that is not stored. The top-level
        # ``error`` makes both protocol eras send ``isError: true`` (#694).
        result["error"] = _CREATE_PARTIAL_ERROR
        result["registry_status"] = PACK_STATUS_READY
    if anchor_optional_failures:
        # ingest_result's own "status" (spread above) may already be "ok" —
        # force "partial" and surface the anchor's optional-store failures
        # the same way node_errors/edge_errors do, so callers see the pack
        # was created but not every store has the anchor. This alone adds no
        # ``error``: all requested content is stored (#584).
        result["status"] = "partial"
        result["anchor_errors"] = anchor_optional_failures
    return result


def _plan_ingest(
    get_context: Callable[[], dict[str, Any]],
    pack_id: str,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    text: str | None = None,
    title: str | None = None,
    source_id: str | None = None,
    text_as_node: bool = True,
    create_if_missing: bool = False,
    create_title: str | None = None,
) -> Any:
    """``pack_ingest``가 임베딩할 글(#331). 잃은 앵커, 노드, 원문의 순서다."""
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str
    from opencrab.pack.lifecycle import lost_anchor_texts
    from opencrab.pack.ownership import PackNotFoundError, assert_writable, free_pack_id
    from opencrab.pack.prepared_write import WritePlan, read_generation

    principal = current_principal()
    ctx = get_context()
    if not getattr(ctx["graph"], "available", False):
        return None
    requested, pack_id = pack_id, _clean_str(pack_id)

    def content() -> dict[str, Any]:
        # Check access before looking up a legacy id.
        return {
            "nodes": nodes, "text": text, "source_id": source_id or _text_source_id(pack_id, title, text, ctx),
            "metadata": _ingest_metadata(title), "text_as_node": text_as_node,
        }

    try:
        assert_writable(ctx["sql"], principal, pack_id)
    except PackNotFoundError:
        if (
            create_if_missing is not True or not isinstance(requested, str)
            or _creation_problems(nodes, edges, text, title, source_id, create_title)
            or not _creatable(pack_id, nodes, edges, text)
        ):
            return None
        unfinished = _unfinished_creation(
            ctx, principal.user_id, pack_id, nodes=nodes, edges=edges, text=text, title=title,
            source_id=source_id, text_as_node=text_as_node,
        )
        if unfinished is None and free_pack_id(ctx["sql"], pack_id, _content_stores(ctx), exact=True) is None:
            return None
        return _creation_plan(
            ctx, principal, pack_id, *_missing_pack_names(pack_id, create_title, unfinished), content(),
            resumed=unfinished is not None,
        )
    if not (nodes or edges or text):
        return None
    return WritePlan(
        ctx["vector"],
        chain(
            lost_anchor_texts(ctx["sql"], ctx["builder"], pack_id),
            _content_texts(ctx, principal, pack_id, **content()),
        ),
        read_generation(ctx["sql"], pack_id, must_exist=create_if_missing is True),
    )


@tool(
    "pack_ingest",
    {
        "description": (
            "Add nodes, edges or text to a pack that you own. The call fails if the pack does "
            "not exist, unless create_if_missing is true. ontology_manifest has the valid "
            "space, node_type and relation values. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_id": {
                    "type": "string",
                    "description": "Exact destination ID.",
                },
                "create_if_missing": {
                    "type": "boolean",
                    "default": False,
                    "description": "True creates a missing pack as private with this ID.",
                },
                "create_title": {
                    "type": "string",
                    "description": "New pack title only. Defaults to pack_id.",
                },
                "nodes": {
                    "type": "array",
                    "description": "Pre-extracted ontology nodes to add.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "space": {"type": "string"},
                            "node_type": {"type": "string"},
                            "node_id": {"type": "string"},
                            "properties": {"type": "object"},
                        },
                        "required": ["space", "node_type", "node_id"],
                    },
                },
                "edges": {
                    "type": "array",
                    "description": "Pre-extracted ontology edges to add.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from_space": {"type": "string"},
                            "from_id": {"type": "string"},
                            "relation": {"type": "string"},
                            "to_space": {"type": "string"},
                            "to_id": {"type": "string"},
                            "properties": {"type": "object"},
                        },
                        "required": ["from_space", "from_id", "relation", "to_space", "to_id"],
                    },
                },
                "text": {
                    "type": "string",
                    "description": "Store text as an evidence/TextUnit node by default.",
                },
                "text_as_node": {
                    "type": "boolean",
                    "default": True,
                    "description": "False also saves the source and embeds raw text unless nodes use its ID.",
                },
                "title": {
                    "type": "string",
                    "description": "Document title.",
                },
                "source_id": {
                    "type": "string",
                    "description": "Stable text ID. Defaults to a hash of title and text.",
                },
            },
            "required": ["pack_id"],
        },
    },
    details=(
        "Add content into a localcrab ontology pack that you own. "
        "Caller supplies pre-extracted nodes/edges and/or raw text; the server does NOT call any LLM. "
        "Without create_if_missing, the call fails if the pack does not exist. Use pack_create first. "
        "With create_if_missing=true, one call creates a missing pack and ingests into it. "
        "The server creates a pack only when create_if_missing is exactly the boolean true "
        "and pack_id is a string. "
        "It creates the pack only under the requested pack_id and never picks a different id. "
        "A new pack is private. "
        "If you already own a ready pack with that id, the server does not create a pack. "
        "It ingests into the existing pack and returns created=false. "
        "A call without content on that pack gets the usual 'no content provided' error. "
        "If a creation of your pack with that id ended before it finished, send the same request again. "
        "The server continues the pack when the request contains all items already stored. "
        "It keeps the title of the pack and returns created=true and resumed=true. "
        "A server on PostgreSQL never continues an unfinished pack: an operator must remove it with "
        "delete_pack, and then you create the content again with pack_create. "
        "In the other cases the server creates no pack, writes nothing, and gives the same error "
        "as a call without the flag. These cases are a pack of another owner, "
        "a pack of yours in registry status partial, an unfinished pack of yours that the server does "
        "not continue, "
        "an unfinished fork, "
        "a pack of another owner under deletion, an id that leftover content still uses, "
        "an invalid pack_id, and a missing pack with no valid content. "
        "That response is the not-found error, except for a public ready pack of another owner, "
        "which gets PACK_NOT_WRITABLE. "
        "An item of nodes does not change a stored node. node_errors lists a node or text whose id already "
        "names another node, and names the properties that differ when that node is in this pack. "
        "The tool does not write that item. It still processes the rest of the request. "
        "An item with an unknown key, a missing key, an id that is not a string, or a value that is not JSON "
        "is also refused: put attributes inside properties. When the pack must be created, one such "
        "item stops the whole request, and the response names it in node_errors or edge_errors.\n\n"
        + _NINE_SPACE_HINT
    ),
    argument_details={
        "pack_id": "Use the destination pack ID. With create_if_missing=true a new pack gets exactly this ID.",
        "title": "The server stores the document title as metadata.",
        "source_id": "Supply a stable text document ID. If you omit it, the server uses a hash of title and text.",
        "create_if_missing": (
            "Create the pack when it does not exist, then ingest in the same call. "
            "Only the boolean true enables this. "
            "pack_id must be a string. The server uses exactly pack_id and never negotiates another id. "
            "A new pack is private, and the response has created=true. "
            "If you already own a ready pack with that id, the server ingests into it and returns "
            "created=false. The created key appears only when this flag is the boolean true and "
            "the call reaches the ingest. "
            "The server creates nothing and gives the error of a call without the flag for: "
            "a pack of another owner, a pack of yours in registry status partial, an unfinished "
            "pack of yours with items that are not in the request or on PostgreSQL, an unfinished "
            "fork, a pack of another owner "
            "under deletion, an id that leftover content still uses, an invalid pack_id, "
            "and a missing pack with no valid content. "
            "A call without content on your ready pack gets the usual 'no content provided' error. "
            "Valid content is a string text, or nodes or edges as lists of objects, "
            "with at least one of them non-empty. "
            "That response is the not-found error, except PACK_NOT_WRITABLE for a public ready pack "
            "of another owner. "
            "Creation adds no billing event beyond the one for the ingest. "
            "If another request takes the pack_id first, the response is the not-found error. "
            "If the registry insert raises an error, the server reads the row again. "
            "When the row is the one this call wrote, the call continues and can succeed. "
            "Otherwise the response is 'pack registration failed'. "
            "If creation stops after the reservation, the error response names pack_id and "
            "registry_status. No read shows such a pack. In registry_status creating, the error tells "
            "if the same request continues it or an operator must remove it with delete_pack. "
            "In registry_status partial, an operator must remove it "
            "with delete_pack or promote it with 'packs repair-registry --promote'."
        ),
        "create_title": (
            "Title of a new pack. The server uses it only when create_if_missing is exactly "
            "the boolean true and the pack does not exist. Defaults to pack_id. "
            "The new pack gets exactly the requested pack_id, never another id, and is private. "
            "If you already own a ready pack with that id, the server does not create a pack, "
            "ingests into it, and does not change its title. "
            "For a pack of another owner, including one under deletion, the server creates nothing "
            "and gives the same response as a call without create_if_missing. "
            "The 'title' argument stays the document title."
        ),
        "text": "Optional raw text. Materialised as a 9-space evidence/TextUnit graph node by default (text_as_node=true). Use to append conversation content to a loaded pack. If source_id already names an evidence LogEntry of the same pack, or an evidence TextUnit of the same pack with other content, the TextUnit gets the derived id <source_id>#text (before any fork suffix). If <source_id>#text would exceed the id length limit, the server refuses the text with node_identity_conflict. That id can already hold another node or another text after the ownership check passed. Then the TextUnit gets <source_id>#text-<digest>, where the digest is the first 16 hex of the sha256 of the text. If one of these nodes already has the same text with another title, the server adds no node, keeps the stored title and says so in warnings. A node of another pack at <source_id>#text refuses the text. When the grammar refuses a node of the request with the id source_id, and no node has that id, the text also gets the derived id, so that you can correct the node and send it again. With text_as_node=false the server then refuses the text, unless source_id is too long for a node. If <source_id>#text is occupied and <source_id>#text-<digest> would exceed the id length limit, the server does not try it and refuses the text with derived_id_conflict. The response reports the id in evidence_node.",
        "text_as_node": "Both settings store text as an evidence/TextUnit graph node. True (default) writes graph+doc_nodes+vector with the node's own text; false additionally records a doc_sources row and embeds the raw text instead. If this request writes a node at the text id, both settings use the default path and report the text id in evidence_node. With false, a source_id too long to survive as a node id through a pack fork gets no node (the doc_sources row and vector are still written). With false and no source_id, the text does not replace another text at its automatic id: the server stores it at another id and warnings names both ids. Resending the same text without source_id keeps node properties and source metadata. To correct a stored text, send its id as source_id with false.",
    },
    order=14,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_ingest,
)
def pack_ingest(
    pack_id: str,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    text: str | None = None,
    title: str | None = None,
    source_id: str | None = None,
    text_as_node: bool = True,
    create_if_missing: bool = False,
    create_title: str | None = None,
) -> dict[str, Any]:
    """
    Add content into an EXISTING localcrab ontology pack, or create it first
    when ``create_if_missing is True`` (#584).

    Caller supplies pre-extracted nodes/edges; the server does NOT call any LLM.
    Optional text becomes an evidence/TextUnit graph node (#74):
    text_as_node=True (default) calls the builder directly, embedding the
    node's own summary text in the vector. text_as_node=False (legacy) goes
    through write_source instead, which writes the same graph node plus a
    doc_sources row and embeds the ORIGINAL text in the vector. That path
    makes no node for a source_id too long to survive a pack fork's id remap
    (the doc_sources row and vector are still written); text_as_node=True has
    no such carve-out.
    Without ``create_if_missing=True``, the call fails if the pack does not
    exist (use pack_create first).
    The ``ingest`` billing event's subject is the caller's server-derived
    ``current_principal()`` (#145) -- never a client argument; tenant_id
    stays fixed at 'default'.

    #146: existence is no longer checked via a ``content_pack_list()`` scan
    (that read path is scoped to what the caller can WRITE-then-READ, but
    graph.list_packs() membership was never ownership -- any reader in the
    readable set could write into a pack they don't own). ``assert_writable``
    is the same registry-authority check ``pack_publish`` already uses:
    owner-only, with the two-exception existence-leak contract (#143
    invariant 7) unchanged.

    **Behaviour change**: an authenticated caller could previously ingest
    into anyone else's PUBLIC pack (only readable-set membership was
    checked, not ownership). Now only the owner can write -- #143 invariant
    4 ("쓰기는 소유자만") enforced here for the first time, not a
    regression.

    #584 ``create_if_missing``: the existing flow runs first and is not
    changed. Only a ``PackNotFoundError`` with the flag set to the boolean
    True goes to ``_create_and_ingest``. That path gives the same not-found
    response, and writes nothing, for every case where the flag must not
    create a pack: another owner's row, an unfinished row that this request
    does not continue, a pending
    deletion, an invalid id, and a call without content. A ready pack of the
    caller takes the existing path and the response adds ``created: False``.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, assert_writable

    principal = current_principal()
    subject_id = principal.user_id
    # The creation path needs the argument as sent: `_clean_str` turns a
    # non-string (JSON null, false, 41) into "None"/"False"/"41".
    requested_pack_id = pack_id
    pack_id = _clean_str(pack_id)

    ctx = _get_context()
    graph = ctx["graph"]
    # Reject before any store write is attempted -- if the graph (system of
    # record for pack content) is down, there is nothing safe to write.
    if not getattr(graph, "available", False):
        return {"error": "graph store unavailable"}

    try:
        assert_writable(ctx["sql"], principal, pack_id)
    except PackNotFoundError:
        # #143 invariant 7: identical response for "doesn't exist at all"
        # and "exists but it's someone else's private pack" -- existence of
        # a private pack must not be observable to non-owners.
        not_found = {
            "error": "pack not found; use pack_create first",
            "pack_id": pack_id,
        }
        # `is True`, not truthiness: a string "true" or 1 keeps today's answer.
        if create_if_missing is not True or not isinstance(requested_pack_id, str):
            return not_found
        return _create_and_ingest(
            ctx,
            pack_id,
            subject_id,
            not_found,
            nodes=nodes,
            edges=edges,
            text=text,
            title=title,
            source_id=source_id,
            text_as_node=text_as_node,
            create_title=create_title,
        )
    except PackForbiddenError:
        # A visible (public) pack owned by someone else -- existence is
        # already observable (content_pack_list), so this can safely say
        # more than "not found".
        return {
            "error": "PACK_NOT_WRITABLE: not the pack owner",
            "pack_id": pack_id,
            # Ingest itself has no fork-aware variant -- forking (pack_fork,
            # #201) always lands in a brand-new pack the caller owns, it
            # does not let a non-owner ingest into someone else's existing
            # pack. So the hint below still points at the same workflow it
            # always has: this pack stays READABLE (it is public), so a
            # caller can query it and build their own pack from what they
            # need.
            "hint": (
                "this pack is readable but not writable by you; "
                "create your own with pack_create and ingest into that"
            ),
        }

    if not (nodes or edges or text):
        return {
            "error": "no content provided: supply at least one of nodes, edges, or text"
        }

    # #194: auto-create anchor if missing for ready packs that have lost it
    # (legacy migration packs, manual deletion, or dumps that never contained
    # dataset:{pack_id}). Best-effort, does not block ingest on failure.
    try:
        from opencrab.pack.lifecycle import ensure_anchor

        ensure_anchor(
            ctx["sql"],
            ctx["builder"],
            ctx["graph"],
            ctx["docs"],
            ctx["vector"],
            pack_id,
            apply=True,
        )
    except Exception:
        pass

    ingest_result = _pack_ingest_content(
        ctx,
        pack_id,
        subject_id,
        nodes=nodes,
        edges=edges,
        text=text,
        title=title,
        source_id=source_id,
        text_as_node=text_as_node,
    )
    result = {"status": "ok", "pack_id": pack_id, **ingest_result}
    if create_if_missing is True:
        result["created"] = False
    return result


def _pack_ingest_content(
    ctx: dict[str, Any],
    pack_id: str,
    subject_id: str,
    *,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    text: str | None,
    title: str | None,
    source_id: str | None,
    text_as_node: bool,
    create_load: bool = False,
) -> dict[str, Any]:
    """The ``pack_ingest`` write step, shared by its existing-pack path and its
    ``create_if_missing`` path (#584) so that both derive the same source id
    and record the same metadata."""
    return _ingest_into_pack(
        pack_id,
        nodes=nodes,
        edges=edges,
        text=text,
        source_id=source_id or _text_source_id(pack_id, title, text, ctx),
        metadata=_ingest_metadata(title),
        text_as_node=text_as_node,
        tenant_id="default",
        subject_id=subject_id,
        create_load=create_load,
        auto_id=not source_id,
    )


def _creatable(pack_id: str, *content: Any) -> bool:
    """Does the request name a valid pack id and give any content (#584)?

    ``request_problems`` checks the form of the content.
    """
    from opencrab.pack.ownership import PACK_ID_BUDGET, validate_pack_id_format

    return any(content) and validate_pack_id_format(pack_id, max_len=PACK_ID_BUDGET) is None


def _creation_problems(
    nodes: Any, edges: Any, text: Any, title: Any, source_id: Any, create_title: Any,
) -> dict[str, list[str]]:
    """The wrong items and texts of a request that must create its pack. A title that is no string is ignored."""
    return request_problems(
        nodes, edges, text=text, title=title, source_id=source_id,
        create_title=create_title if isinstance(create_title, str) else None,
    )


def _missing_pack_names(
    pack_id: str, create_title: Any, unfinished: dict[str, Any] | None
) -> tuple[str, str]:
    """The title and description of a pack that ``create_if_missing`` makes. A continued
    pack keeps those of its row. A non-string title is ignored rather than converted into one."""
    from opencrab.mcp.tools import _clean_str

    if unfinished:
        return unfinished["title"] or pack_id, unfinished["description"] or ""
    return (_clean_str(create_title) if isinstance(create_title, str) else "") or pack_id, ""


def _ingest_metadata(title: str | None) -> dict[str, Any]:
    """The metadata that ``pack_ingest`` records with its text."""
    return {"title": title or "", "source": "pack_ingest"}


def _create_and_ingest(
    ctx: dict[str, Any],
    pack_id: str,
    subject_id: str,
    not_found: dict[str, Any],
    *,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    text: str | None,
    title: str | None,
    source_id: str | None,
    text_as_node: bool,
    create_title: str | None,
) -> dict[str, Any]:
    """Create ``pack_id`` for ``subject_id`` and ingest into it (#584).

    ``pack_ingest`` calls this only after ``assert_writable`` raised
    ``PackNotFoundError`` and only when ``create_if_missing is True``. The
    caller passes its own not-found response as ``not_found``.

    ``pack_ingest`` also calls it only when the ``pack_id`` it received was a
    string. Otherwise the converted id ("None", "41") would become a pack.

    The function returns ``not_found`` unchanged, and writes nothing, in these
    cases:

    - the request gives no content;
    - an item or a text of the request has a wrong form. The response then adds
      ``node_errors`` and ``edge_errors`` (#1166). They come from the request only;
    - the id fails the ``pack_create`` explicit-id format check;
    - the registry has a row under the id, or the registry read fails. The one
      exception is, in SQLite, the caller's own ``creating`` row that no fork reserved and
      that holds only content of this request: an earlier creation ended
      before it finished, and this call continues it with the title and
      description of the row (#939);
    - a store still has content with the id as its tag (#776, #920);
    - the INSERT finds the id taken, by a row or by a pending delete record.

    So the flag never tells a caller more than the plain call does about
    another owner's pack or a pending deletion (#143 invariant 7).

    After the reservation, the lifecycle is the one ``pack_create``
    runs (``_load_reserved_pack``). Its error response goes back
    unchanged. A new pack is private, and its description is empty. The
    ingest bills once through ``_ingest_into_pack``; the creation adds no
    billing event. Optional-store anchor failures go to ``anchor_errors``
    and do not change ``status``.

    ``dispatch_tool`` runs ``pack_ingest`` inside ``_write_lock()``, so the
    ``assert_writable`` read, the reservation, and the ingest of one call do
    not interleave with another writer in the same deployment. The lock
    does not span hosts.
    """
    from opencrab.pack.ownership import reserve_exact_pack_id

    problems = _creation_problems(nodes, edges, text, title, source_id, create_title)
    if problems or not _creatable(pack_id, nodes, edges, text):
        return {**not_found, **problems}

    interrupted = _unfinished_creation(
        ctx, subject_id, pack_id, nodes=nodes, edges=edges, text=text, title=title, source_id=source_id,
        text_as_node=text_as_node,
    )
    new_title, new_description = _missing_pack_names(pack_id, create_title, interrupted)
    try:
        reserved = interrupted is not None or reserve_exact_pack_id(
            ctx["sql"], subject_id, pack_id, title=new_title, description="",
            stores=_content_stores(ctx),
        )
    except Exception as exc:
        # #168: the response carries the type name only; the log has the rest.
        logger.error(
            "pack_ingest: reserving pack_id=%s raised: %s", pack_id, exc, exc_info=True,
        )
        return {"error": f"pack registration failed ({type_or_action(exc)})"}
    if not reserved:
        return not_found

    error, ingest_result, anchor_optional_failures = _load_reserved_pack(
        ctx, pack_id, subject_id, new_title, new_description,
        lambda: _pack_ingest_content(
            ctx,
            pack_id,
            subject_id,
            nodes=nodes,
            edges=edges,
            text=text,
            title=title,
            source_id=source_id,
            text_as_node=text_as_node,
            create_load=True,
        ),
        tool_name="pack_ingest",
        resumed=interrupted is not None,
    )
    if error is not None:
        return error
    result = {
        "status": "ok",
        "pack_id": pack_id,
        **ingest_result,
        "created": True,
    }
    if interrupted:
        result["resumed"] = True
    if anchor_optional_failures:
        result["anchor_errors"] = anchor_optional_failures
    return result


@tool(
    "pack_publish",
    {
        "description": (
            "Set who can read a pack that you own: only you, everyone, or everyone with the "
            "right to copy it with pack_fork. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_id": {
                    "type": "string",
                    "description": "Pack to change visibility for.",
                },
                "visibility": {
                    "type": "string",
                    "enum": ["private", "public-read", "public-fork"],
                    "description": "New visibility.",
                },
            },
            "required": ["pack_id", "visibility"],
        },
    },
    details=(
        "Set a content pack's visibility. Owner-only. `visibility` is one of: "
        "private (default — only the owner can see or use it), "
        "public-read (anyone can read/query it), or "
        "public-fork (same read access as public-read; other users can "
        "also fork it with pack_fork into a new private pack that they "
        "own). Other users can fork only a public-fork pack. The owner "
        "can fork their own pack at any visibility."
    ),
    order=16,
    # WRITE, not ADMIN: publishing is an owner-scoped operation on the
    # caller's own pack (assert_writable gates it) -- remote principals
    # must be able to publish what they own (#150's tier semantics).
    access=AccessTier.WRITE,
    writes=True,
)
def pack_publish(pack_id: str, visibility: str) -> dict[str, Any]:
    """
    Set a pack's visibility (#146). Owner-only — the caller's server-derived
    ``current_principal()`` (#145) must own ``pack_id``, never a client
    argument.

    #143 invariant 7 (existence must not leak): a pack_id that doesn't
    exist at all, and a private pack owned by someone else, both return the
    identical "pack not found" error — indistinguishable to the caller. A
    pack that IS visible (public-read/public-fork) but owned by someone
    else returns a distinct "not the pack owner" error instead, since that
    pack's existence is already observable to anyone (e.g. via
    content_pack_list).

    ``public-fork`` vs ``public-read`` (PR #177 review round 7, updated for
    #201): ``public-fork`` RECORDS the owner's intent to allow forking and
    is what ``pack_fork`` checks (a non-owner caller can only fork a pack
    whose visibility is exactly ``public-fork``, not merely
    ``public-read``). Setting it does not itself change read access -- both
    values grant the same read scope; forking is what ``public-fork``
    additionally unlocks, via the ``pack_fork`` tool (issue #201).

    The value STAYS in ``VISIBILITIES`` -- it is part of the parent auth
    design's data model, not a dead enum to be pruned.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError
    from opencrab.pack.ownership import set_visibility as _set_visibility
    from opencrab.stores._single_file import refused_field

    ctx = _get_context()
    principal = current_principal()
    pack_id = _clean_str(pack_id)
    visibility = _clean_str(visibility)

    try:
        pack = _set_visibility(ctx["sql"], principal, pack_id, visibility)
    except ValueError as exc:
        return {"error": client_error_text("pack_publish", exc)}
    except PackNotFoundError:
        return {"error": "pack not found", "pack_id": pack_id}
    except PackForbiddenError:
        return {
            "error": "not the pack owner",
            "pack_id": pack_id,
            # This pack stays READABLE (it is public) even though the
            # caller cannot change its visibility. If it is also
            # public-fork, pack_fork is the workflow that actually applies
            # here; otherwise the caller can query it and build their own
            # pack from what they need.
            "hint": (
                "this pack is readable but not writable by you; "
                "fork it with pack_fork if it is public-fork, or "
                "create your own with pack_create and ingest into that"
            ),
        }
    except Exception as exc:  # noqa: BLE001
        # #952: ``refused`` says that the state of the pack stopped the change.
        return {"error": safe_tool_error("pack_publish", exc), **refused_field(exc)}

    return {"status": "ok", "pack_id": pack["pack_id"], "visibility": pack["visibility"]}


def _plan_pack_fork(
    get_context: Callable[[], dict[str, Any]],
    pack_id: str,
    new_pack_id: str | None = None,
    title: str | None = None,
    description: str | None = None,
) -> Any:
    from opencrab.auth import current_principal
    from opencrab.pack.fork import plan_fork

    if _name_problems(new_pack_id=new_pack_id, title=title, description=description):
        return None
    ctx = get_context()
    return plan_fork(
        ctx["sql"], ctx["graph"], ctx["vector"], docs=ctx["docs"], principal=current_principal(),
        **_fork_arguments(pack_id, new_pack_id, title, description),
    )


def _name_problems(**names: str | None) -> list[str]:
    """Why a name of the new pack cannot be stored as sent, in the words of ``pack_create`` (#1184)."""
    return request_problems(None, None, **names).get("node_errors", [])


def _fork_arguments(
    pack_id: str, new_pack_id: str | None, title: str | None, description: str | None
) -> dict[str, Any]:
    """The arguments of ``fork_pack`` from the request. None must stay None, so
    ``fork_pack`` can tell "not supplied, inherit from source" apart from "supplied
    as an explicit empty override" (design §3)."""
    from opencrab.mcp.tools import _clean_str

    return {
        "src_pack_id": _clean_str(pack_id),
        **{
            name: None if value is None else _clean_str(value)
            for name, value in (
                ("new_pack_id", new_pack_id), ("title", title), ("description", description),
            )
        },
    }


@tool(
    "pack_fork",
    {
        "description": (
            "Copy a public-fork pack, or your own pack, into a new pack that you own. NOT "
            "idempotent: a call sent again after success creates a second pack. Details: "
            "tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_id": {
                    "type": "string",
                    "description": "Existing pack_id to fork from. Must be your own pack, or another owner's pack published with visibility=public-fork.",
                },
                "new_pack_id": {
                    "type": "string",
                    "description": (
                        "Optional pack_id of the new pack. Defaults to \"{pack_id}-fork\". A value "
                        "that is too long is rejected."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": "Optional title for the new pack. Defaults to the source pack's own title if omitted.",
                },
                "description": {
                    "type": "string",
                    "description": "Optional description for the new pack. Defaults to the source pack's own description if omitted.",
                },
            },
            "required": ["pack_id"],
        },
    },
    details=(
        "Copy a public-fork-enabled pack's nodes, edges, sources, and "
        "vectors into a brand-new pack you own. Vectors are copied raw "
        "(never re-embedded). Two documented limitations: (1) NOT "
        "idempotent -- retrying a call that already succeeded creates a "
        "SECOND pack, it does not resume or dedupe the first; (2) "
        "reference rewriting only covers exact top-level scalar "
        "references (e.g. a node's own 'id', a doc's 'source_id'). A "
        "property with another name, a list and an object keep their "
        "values, except the `evidence_ids` of a causal edge. "
        "`unverified_refs` counts the values of the copied nodes "
        "and edges that are still an id of the source pack, also inside "
        "lists and objects, and `unverified_refs_by_property` gives the "
        "count for each property name (the 20 largest): write the new "
        "ids there. On "
        "success or partial completion, response is `{\"status\": "
        "\"ok\"|\"partial\", \"pack_id\", \"forked_from\", "
        "\"visibility\", \"copied\", \"skipped\", \"errors\", "
        "\"unverified_refs\", \"unverified_refs_by_property\", "
        "\"registry_status_observed\", "
        "\"registry_transition_confirmed\"}`; `\"partial\"` additionally "
        "carries an \"error\" describing what stopped the write phase, "
        "with \"copied\" reporting the number of logical units this "
        "call itself confirmed every required leg of (not raw row "
        "counts). `registry_status_observed` is what a post-write "
        "registry re-read observed (one of \"ready\"/\"partial\"/"
        "\"creating\"/\"missing\"/\"unknown\"); `registry_transition_"
        "confirmed` is true only when that matches the status this "
        "call was trying to leave behind -- false means the outcome "
        "could not be verified, not that it failed. In a single "
        "SQLite store, a versioned pack also gets the current state of "
        "each version with its revision, sources, and vectors, and "
        "`copied.versions` gives their number. Past states and past "
        "revisions are not copied. A reference that the copy cannot "
        "resolve stops the fork before it writes anything "
        "(`version_fork_unresolved_reference`). A pack that would lose "
        "more than 10% of its nodes, edges, sources or vectors is not "
        "copied, and the error gives the first rows and the reasons. "
        "Other users do not get `forked_from`; your own "
        "`content_pack_list` has it. The default `new_pack_id`, a copied "
        "title or description, and a name that you wrote in an id or a "
        "text can still show them the name of the source pack. An id that "
        "`pack_ingest` or `pack_create` made from the pack_id "
        "(`<pack_id>:doc:...`) gets the new pack_id, but not when the text "
        "has versions."
    ),
    argument_details={
        "new_pack_id": "Optional explicit pack_id slug for the new pack. Auto-derived from pack_id (as \"{pack_id}-fork\") if omitted. Unlike pack_create, an explicitly supplied value that is too long is rejected rather than truncated.",
    },
    order=17,
    access=AccessTier.WRITE,
    writes=True,
    plan=_plan_pack_fork,
)
def pack_fork(
    pack_id: str,
    new_pack_id: str | None = None,
    title: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """
    Fork ``pack_id`` into a brand-new pack owned by the caller (#201).

    ``pack_id`` must be readable AND fork-enabled: either the caller's own
    pack, or someone else's published with ``visibility="public-fork"``.
    #143 invariant 7 applies exactly as it does elsewhere in this module --
    a nonexistent ``pack_id`` and someone else's PRIVATE pack return the
    identical "pack not found" error. A pack that IS visible
    (public-read/public-fork) but simply not fork-enabled (public-read
    only) returns its own, more specific error, since that pack's existence
    is already observable via content_pack_list.

    The new pack always starts ``visibility="private"`` (the same default
    every ``pack_create`` call gets) regardless of the source pack's own
    visibility -- forking does not inherit or propagate visibility.

    Two limitations, also stated in the tool description surfaced to
    callers:

    - **Not idempotent.** Every call mints a fresh id-remapping salt and,
      on success, a fresh ``pack_id``. Retrying a call that already
      succeeded creates a SECOND, independent pack -- it never resumes or
      dedupes the first. There is no ``operation_id`` idempotency key.
    - **Reference rewriting is best-effort.** Only exact top-level scalar
      values under a small fixed set of reference-shaped keys (id/source_id/
      document_id/etc.) are remapped to the new pack's id-space. Every
      other value is left untouched. ``unverified_refs`` counts the values
      that are still an id of the source pack (#1171).

    See ``opencrab.pack.fork.fork_pack`` for the full write-phase contract
    (two-tier error model, completeness floor, H4 post-write verification).
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _get_context
    from opencrab.pack import fork as _fork

    if problems := _name_problems(new_pack_id=new_pack_id, title=title, description=description):
        return {"error": "; ".join(problems)}
    principal = current_principal()
    ctx = _get_context()
    return _fork.fork_pack(
        ctx["sql"], ctx["graph"], ctx["docs"], ctx["vector"], ctx["hybrid"], ctx["builder"],
        principal=principal,
        **_fork_arguments(pack_id, new_pack_id, title, description),
    )


@tool(
    "pack_diagnose_residue",
    {
        "description": (
            "Check whether a pack that shows no nodes is really empty or still has other content. "
            "Counts nodes, edges, sources, documents and vectors. Read-only. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_id": {
                    "type": "string",
                    "description": "Pack to diagnose. Must be readable by you (your own pack, or a non-private one).",
                },
            },
            "required": ["pack_id"],
        },
    },
    details=(
        "Read-only diagnostic for one of your readable packs (issue #407). "
        "`content_pack_list`'s node_count=0 only confirms graph nodes are "
        "absent -- it says nothing about doc_sources, doc_nodes, or vector "
        "residue, so a ready pack with node_count=0 could be either harmless "
        "registry hygiene or genuine data-loss residue from a partial write. "
        "This tool counts all five axes (graph nodes, graph edges, "
        "doc_sources, doc_nodes, vectors) and reports one of four "
        "classifications: not_candidate (not a residue candidate at all -- "
        "unreadable/nonexistent/non-ready, or the graph already has nodes), "
        "confirmed_empty (every axis confirmed zero -- hygiene, not loss, "
        "NOT an automatic deletion candidate), content_residue (graph is "
        "empty but another axis has confirmed data -- potential loss, cause "
        "not attributed), or incomplete_observation (at least one axis could "
        "not be counted, so no empty/residue verdict can be trusted yet). "
        "Never deletes, repairs, or modifies anything."
    ),
    order=19,
    access=AccessTier.READ,
)
def pack_diagnose_residue(pack_id: str) -> dict[str, Any]:
    """
    Per-axis residue diagnosis for ONE readable pack (#407).

    Authorization boundary (#143 invariant 7, same as ``pack_publish``/
    ``pack_fork`` above): membership in ``readable_pack_ids`` -- ready AND
    (owned by the caller OR not private) -- is checked FIRST, and every
    excluded case (pack does not exist, exists but not ready/``creating``/
    ``partial``, or exists and ready but private and owned by someone else)
    returns the IDENTICAL ``classification="not_candidate"``/``axes=None``
    response with ZERO backend count calls. Never ``get_pack()`` (unscoped,
    documented as not-access-control) for this check.

    See ``opencrab.pack.diagnostics`` for the full per-axis state contract
    (``known``/``unknown``/``not_applicable``) and the
    four-classification evidence rule.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _clean_str, _get_context
    from opencrab.pack.diagnostics import classify, diagnose_pack
    from opencrab.pack.ownership import readable_pack_ids

    ctx = _get_context()
    principal = current_principal()
    pack_id = _clean_str(pack_id)

    if pack_id not in readable_pack_ids(ctx["sql"], principal):
        return {"pack_id": pack_id, "classification": classify(False, {}), "axes": None}

    return diagnose_pack(pack_id, graph=ctx["graph"], docs=ctx["docs"], vec=ctx["vector"])
