"""``pack_fork`` orchestrator (issue #201, design v7 §5) -- the third write
chokepoint's ONLY caller.

Copies one pack's nodes, edges, sources, and vectors into a brand-new pack
under a fresh ``creating`` registry row, remapping every content id with a
per-call salt (``opencrab.pack.fork_remap``) because identity is not
pack-scoped (#197) and the copy must not collide with the original. Vectors
are imported RAW -- never re-embedded (#200) -- via each backend's own
``export_pack_vectors``/``import_vectors`` pair.

Everything here runs in the strict order design §5 lays out and that
ordering is deliberate, not an optimisation target:

  §5-1  preflight (steps 1-8b)   -- NO registry row, NO writes of any kind.
                                     Every rejection here leaves nothing
                                     behind: zero registry rows, zero graph
                                     anchors.
  §5-2  reservation (steps 9-12) -- ``begin_pack_creation`` claims the new
                                     slug. The delete window is exactly
                                     steps 10-12 (design §12-4): a mapping
                                     collision, a non-empty ``dst``, or an
                                     identity conflict all compensate with a
                                     confirmed DELETE here, before any
                                     writer has been called.
  §5-3  writes (steps 13-17)     -- anchor, then nodes, edges, sources,
                                     vectors, all via ``fork_copy``/
                                     ``origin="server"``. NOTHING deletes the
                                     registry row past this point (design
                                     §6-1) -- a write failure demotes to
                                     ``partial`` instead.
  §5-4  verdict (steps 18-20)    -- tally losses, promote or demote, report.

Two-tier error model (design §6-2), threaded through every step:

  Tier 1 -- the ORIGINAL data was already broken (missing ``props["id"]``,
            grammar-invalid, a legacy alias conflict, a dangling vector
            reference). Reported via ``skipped``/``errors``, execution
            CONTINUES, and it does NOT by itself block promotion to
            ``ready`` -- as long as the completeness floor (§5-1 step 8b,
            ``FORK_MAX_LOSS_RATIO``) holds.
  Tier 2 -- OUR OWN write attempt failed (a ``_fork_leg_ok`` check came back
            False, ``import_vectors`` raised, or the post-write
            reference-integrity check found a mapped id that never landed).
            This HALTS the write phase immediately and demotes the new
            pack's registry row to ``partial``.

``_fork_leg_ok`` (design §6-3) is a POSITIVE check per write kind, never a
negative list -- "does not start with 'error:'" already fail-opened once in
this codebase's history (an incident this function's docstring exists to
not repeat): a status this module has never seen (a typo, a new backend's
new string) reads as success under a negative list and as failure here,
which is the only direction that is safe to be wrong in.

TWO SHAPE CONTRACTS the copy normalises on the way through (issue #201
review round 6, design §18) -- both live here rather than in the stores
because fork is the one caller that legitimately re-tags rows to a new
owner:

  LABELS. ``export_nodes_scoped``'s ``labels`` is not uniform. The Neo4j
    backend's ``upsert_node`` stamps ``_graph_common.GRAPH_BASE_LABEL``
    beside the domain type and export hands back ``labels(n)`` verbatim,
    in an order Cypher does not declare; the SQL and Kuzu backends return
    a bare ``[node_type]``. So no positional read is correct. This module
    resolves the type ONCE in the §5-1 node loop via
    ``_graph_common.domain_labels`` and both later consumers -- the §5-2
    step 12 identity probe and the §5-3 step 14 write -- reuse that value
    through ``seen_node_types`` rather than re-indexing ``labels``. A node
    carrying two or more domain labels rejects the whole fork: the
    destination write stamps exactly one ``node_type``, so no policy can
    reproduce that shape, and picking one of them is not deterministic.
    That judgement runs BEFORE the anchor branch, because a row whose type
    cannot be determined cannot be judged to be the anchor either.

  RETIRED ALIASES. A legacy row may carry only the retired ``pack`` key
    with no ``pack_id``. Copied verbatim it reaches the destination writer,
    which rejects it and turns the whole fork ``partial``. Both preflight
    sites -- the §5-1 edge loop and source loop -- therefore call
    ``pack_tags.strip_retired_keys`` AFTER ``canonicalize_pack_alias``.
    The order is the contract, not a detail: canonicalising first is what
    still classifies "truthy ``pack_id`` beside a different alias" as the
    Tier 1 data defect it is, and stripping first would swallow that
    contradiction -- which is exactly the hole #171 closed. The node axis
    is deliberately left alone (a retired alias cannot reach it; the
    comment at that site is the tripwire if that ever changes). How many
    rows lost an alias is reported as ONE aggregate warning, emitted after
    all four completeness floors and before the reservation; the response
    schema does not grow a key for it.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import secrets
from collections.abc import Callable
from typing import Any

from opencrab.auth import Principal
from opencrab.common.pack_tags import canonicalize_pack_alias, strip_retired_keys
from opencrab.grammar.validator import validate_edge, validate_node, validate_node_properties
from opencrab.pack.fork_remap import (
    REFERENCE_KEYS,
    build_mapping,
    new_salt,
    remap_id,
    remap_props,
    remap_vector_metadata,
    surviving_source_ids,
)
from opencrab.pack.ownership import PACK_ID_BUDGET as _PACK_ID_BUDGET
from opencrab.pack.ownership import PACK_ID_COLUMN_LIMIT as _PACK_ID_COLUMN_LIMIT
from opencrab.pack.ownership import (
    anchor_node_id,
    begin_pack_creation,
    delete_pack_row,
    get_pack,
    mark_pack_partial,
    mark_pack_ready,
    validate_pack_id_format,
)
from opencrab.pack.source_writer import write_source
from opencrab.pack.write_gate import (
    identity_reject_message,
    node_identity_conflict,
    source_identity_conflict,
)
from opencrab.stores._graph_common import domain_labels
from opencrab.stores._source_integrity import SourceCopyState, strict_utf8_digest
from opencrab.stores._vector_base import validate_import_records
from opencrab.versions import fork as vfork
from opencrab.versions.errors import VersionWriteError

logger = logging.getLogger(__name__)

# Test hook. A single SQLite fork calls it right after it opens the preflight read snapshot (#844 W-F02).
_after_snapshot_hook: Callable[[], None] | None = None

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
# Design v7 leaves the CAP values themselves unspecified -- only the
# *mechanism* (CAP+1 read, reject on truncation, constant-memory pack-scoped
# vector pre-count) is normative (§5-1 step 4, H9). These four numbers are a
# judgment call made here, not derived from the design doc: high enough that
# no real single-pack fork should ever hit them, low enough that a CAP+1
# preflight read stays comfortably bounded in memory. An operator who needs
# to fork a larger pack raises these constants; nothing else in the design
# ties a contract to their specific values.
FORK_MAX_NODES = 20_000
FORK_MAX_EDGES = 50_000
FORK_MAX_SOURCES = 10_000
FORK_MAX_VECTORS = 50_000
# Current versions of a versioned pack (#844). Each version copies one revision node and its sources.
FORK_MAX_VERSIONS = 20_000

# Design v7 §5-1 step 8b / §6, verbatim value.
FORK_MAX_LOSS_RATIO = 0.10

# Length budget for the new pack_id (design v7 §3, §13-3): the registry's
# node_id/from_id/to_id columns are VARCHAR(256), and TWO things grow the
# destination pack_id before it reaches them:
#   - ``begin_pack_creation``'s collision suffix, exactly
#     ``f"{pack_id}-{secrets.token_hex(4)}"`` -- 1 (``-``) + 8 (hex) = 9. It
#     is applied to the ORIGINAL slug on every retry, never cumulatively
#     (``ownership._pack_id_candidates``), so 9 is the true worst case.
#   - the anchor prefix, since the pack's own anchor node is written as
#     ``anchor_node_id(pack_id)``. Derived from the ownership convention
#     rather than spelling ``"dataset:"`` again here: a second copy of that
#     string would silently disagree the day the convention changes. No test
#     can kill a mutation back to the literal 8 -- the two are equal under
#     today's convention -- which is a property of deriving, not a gap.
# 정본은 이제 ownership.py 에 있다(#180 -- pack.py 가 상수 하나만 얻으려고
# fork.py 전체를 지연 임포트하는 결합을 없애려고 옮겼다). 이름(``_PACK_ID_BUDGET``/
# ``_PACK_ID_COLUMN_LIMIT``)은 이 모듈의 기존 참조와 tests/test_pack_fork.py:58
# 의 임포트를 위해 `as` 별칭으로 그대로 재수출한다 -- 값도 이름도 바뀌지 않는다.
_DEFAULT_SLUG_SUFFIX = "-fork"


# ---------------------------------------------------------------------------
# §6-3 positive-leg-success checks
# ---------------------------------------------------------------------------


def _leg_ok(status: Any) -> bool:
    """The shared positive-check primitive for graph/docs/sql legs.

    Mirrors ``opencrab.ontology.builder``'s own internal
    ``store_write_succeeded``/``_is_ok`` reading: exactly ``"ok"`` or a
    string that starts with ``"ok ("`` (the decorated ``"ok (id=...)"``
    shape docs/sql legs use). Anything else -- ``"unavailable"``,
    ``"error: ..."``, ``"no match"``, a raised exception's message, a
    backend's brand-new status string this module has never seen -- is NOT
    success. Not a member of a curated failure list; a member of exactly one
    success shape.
    """
    return isinstance(status, str) and (status == "ok" or status.startswith("ok ("))


def _fork_leg_ok(receipt: Any, kind: str) -> bool:
    """Positively confirm that every leg a fork write *attempted* actually
    landed (design §6-3). Never inferred from the absence of an error
    string -- see this module's docstring for the incident that pattern
    caused.

    ``"unavailable"`` is always a failure here: §5-1-3's preflight already
    required graph/docs/vector to all be available before the write phase
    ever starts, so a leg reporting ``"unavailable"`` at write time means
    something changed underneath this call, not a benign deployment shape.
    """
    stores = receipt.get("stores") if isinstance(receipt, dict) else None
    if not isinstance(stores, dict):
        return False
    if kind == "node":
        # fork_copy node write: graph/docs/sql land normally; the vector leg
        # is explicitly turned off (raw-copy contract, #200) and must read
        # back exactly "skipped (raw copy)" -- not "unavailable", not "ok".
        return (
            stores.get("graph") == "ok"
            and _leg_ok(stores.get("docs"))
            and _leg_ok(stores.get("sql"))
            and stores.get("vector") == "skipped (raw copy)"
        )
    if kind == "anchor":
        # The anchor does NOT turn write_vector off -- the new pack needs a
        # real anchor vector, so all four legs must positively succeed.
        return (
            stores.get("graph") == "ok"
            and _leg_ok(stores.get("docs"))
            and _leg_ok(stores.get("sql"))
            and stores.get("vector") == "ok"
        )
    if kind == "edge":
        # Edges have no vector leg. The docs leg ("audited", a Mongo audit
        # record) is deliberately excluded here -- design §6-3 only names
        # graph+sql for edges, and a missing audit entry is not a reason to
        # demote a pack to partial.
        return stores.get("graph") == "ok" and _leg_ok(stores.get("sql"))
    if kind == "source":
        return (
            _leg_ok(stores.get("documents"))
            and stores.get("chromadb") == "skipped (raw copy)"
        )
    raise ValueError(f"_fork_leg_ok: unknown kind {kind!r}")


# ---------------------------------------------------------------------------
# Constant-memory, pack-scoped vector pre-count (design §5-1 step 4, H9)
# ---------------------------------------------------------------------------
# Structurally mirrors opencrab.pack.load._vec_backend's own three-backend
# dispatch (kind literals "sql"/"chroma"/"sqlalchemy", fail-closed None for
# unavailable/unrecognized stores) -- kept local per design's explicit
# instruction ("이 건수 재기는 세 백엔드 공통 헬퍼로 fork 안에 둔다") rather
# than added to load.py, since load.py's own helper answers a different
# question (live id enumeration, unbounded) that this call must NOT reuse:
# a malicious or merely huge public-fork-enabled pack must never make this
# preflight step materialize an unbounded id list or run a whole-collection
# count() (which isn't even pack-scoped).


def _vec_backend(vec: Any) -> tuple[str | None, Any, str | None]:
    if not getattr(vec, "available", False):
        return (None, None, None)
    conn = getattr(vec, "_conn", None) or getattr(vec, "conn", None)
    if conn is not None:
        return ("sql", conn, getattr(vec, "_table", None) or getattr(vec, "table_name", "vectors_kure"))
    collection_handle = getattr(vec, "_collection_handle", None)
    if callable(collection_handle):
        # design §12-5: chroma_store's own snapshot accessor -- taken under
        # its lock so a concurrent reset_collection() swap is never
        # observed half-applied. Prefer it over the raw `_collection`
        # attribute below, which that lock does not protect.
        return ("chroma", collection_handle(), None)
    if hasattr(vec, "_collection"):
        return ("chroma", vec._collection, None)
    engine = getattr(vec, "_engine", None)
    if engine is not None:
        return ("sqlalchemy", engine, getattr(vec, "_table", None) or "vectors")
    return (None, None, None)


def count_pack_vectors_bounded(vec: Any, pack_id: str, cap: int) -> tuple[str, int | None]:
    """Public state+count counterpart of ``_count_pack_vectors``, added for
    #407's read-only diagnostic tool (which needs to tell an EXACT count
    apart from a CAPPED lower bound, not just a bare int).

    Same backend dispatch and same ``COUNT(*)``/bounded-``get(...)`` queries
    as ``_count_pack_vectors`` below -- this function owns the query, and
    ``_count_pack_vectors`` is now a thin wrapper over it, so the two never
    drift into two copies of the same SQL (the exact failure mode
    ``pack_live_counts``'s docstring warns about elsewhere in this package).

    Returns:
    - ``("unknown", None)`` when the backend is unavailable or of an
      unrecognized shape -- fail-closed: a caller that cannot count must
      not treat that as "zero vectors" (the same distinction ``load.py``'s
      ``_live_vec_ids`` draws for the same reason).
    - ``("known", n)`` for an exact count: always for sql/sqlalchemy
      (``COUNT(*)`` never materializes the matched rows, so it is never
      capped), and for chroma when the match count is at most ``cap``.
    - ``("known_at_least", cap + 1)`` when chroma's bounded ``.get(limit=cap
      + 1)`` returned exactly ``cap + 1`` ids -- the true count is
      ">= cap + 1" but unknown beyond that, so reporting it as an exact
      ``cap + 1`` would be a false precision claim.
    """
    kind, handle, table = _vec_backend(vec)
    if kind is None:
        return ("unknown", None)
    if kind == "sql":
        row = handle.execute(
            f"SELECT COUNT(*) FROM {table} WHERE pack_id = ?", (pack_id,)  # noqa: S608
        ).fetchone()
        return ("known", int(row[0]) if row else 0)
    if kind == "chroma":
        result = handle.get(where={"pack_id": pack_id}, limit=cap + 1, include=[])
        ids = result.get("ids") if isinstance(result, dict) else None
        if not isinstance(ids, list):
            return ("unknown", None)
        if len(ids) > cap:
            return ("known_at_least", cap + 1)
        return ("known", len(ids))
    if kind == "sqlalchemy":
        import sqlalchemy

        unit = getattr(vec, "_pg_uow", None)
        with (unit.connection() if unit is not None else handle.connect()) as conn:
            row = conn.execute(
                sqlalchemy.text(f"SELECT COUNT(*) FROM {table} WHERE pack_id = :p"),  # noqa: S608
                {"p": pack_id},
            ).fetchone()
        return ("known", int(row[0]) if row else 0)
    return ("unknown", None)


def _count_pack_vectors(vec: Any, pack_id: str, cap: int) -> int | None:
    """``COUNT(*) WHERE pack_id = ...``, capped, in constant memory.

    Returns the count on success. Returns ``None`` when the backend is
    unavailable or of an unrecognized shape -- fail-closed: a caller that
    cannot count must not treat that as "zero vectors" (the same distinction
    ``load.py``'s ``_live_vec_ids`` draws for the same reason).

    Delegates to ``count_pack_vectors_bounded`` (added for #407) for the
    actual query -- this wrapper only exists so the two ``fork_pack`` call
    sites below keep their original bare-``int | None`` contract (a plain
    ``> FORK_MAX_VECTORS`` / ``!= 0`` check has no use for the state label).
    """
    _state, count = count_pack_vectors_bounded(vec, pack_id, cap)
    return count


# ---------------------------------------------------------------------------
# Small preflight helpers
# ---------------------------------------------------------------------------


def _node_id(record: dict[str, Any]) -> str | None:
    props = record.get("props")
    if not isinstance(props, dict):
        return None
    node_id = props.get("id")
    return node_id if isinstance(node_id, str) and node_id else None


def _source_id(record: dict[str, Any]) -> str | None:
    source_id = record.get("source_id")
    return source_id if isinstance(source_id, str) and source_id else None


# ---------------------------------------------------------------------------
# §5-4 step 18 / §4-A predicates 1-2 (H4): post-write re-read verification
# ---------------------------------------------------------------------------
# Predicate 3 (H5: imported vector ids (new node ids | new source ids)) is
# already guaranteed by construction -- step 17's import_batch only ever
# contains records whose id was already confirmed present in `mapping`'s
# value-space (the §5-1 step 6b classification), and step 17 only runs at
# all once the node/source write loops (14/16) have each completed in full
# without a break, so every id vectors could import was already written as
# a node or source in `dst`. Predicates 1-2 are NOT guaranteed by
# construction in the same way -- they are only as good as remap_props'/
# remap_vector_metadata's own correctness, and the store round-trip
# in between (serialization, a store silently truncating/rewriting a
# value) is exactly the kind of thing a write-time-only check cannot see.
# This is why design names it a SEPARATE re-read step rather than folding
# it into the write loops' own receipt checks.


def _h4_scan(obj: dict[str, Any], mapping_keys: set[str], src_pack: str, *, check_pack_id: bool = False) -> list[str]:
    """Scan ``obj``'s top-level ``REFERENCE_KEYS`` positions (the exact
    domain ``remap_props``/``remap_vector_metadata`` themselves rewrite) for
    a value that is still a source-space id (a key of ``mapping``) or still
    the literal ``src_pack`` string. ``check_pack_id`` additionally checks
    the (non-``REFERENCE_KEYS``) ``pack_id`` position -- design rule 4's own
    verification target, relevant to vector metadata only (node/edge/source
    writers stamp ``pack_id`` fresh from the ``pack_id=dst`` kwarg, never
    from copied data, so they carry no equivalent risk).
    """
    hits: list[str] = []
    for key in REFERENCE_KEYS:
        value = obj.get(key)
        if not isinstance(value, str):
            continue
        if value in mapping_keys:
            hits.append(f"{key}={value!r} (unremapped source-space id)")
        elif value == src_pack:
            hits.append(f"{key}={value!r} (unremapped source pack_id)")
    if check_pack_id:
        pid = obj.get("pack_id")
        if pid == src_pack:
            hits.append(f"pack_id={pid!r} (unremapped source pack_id)")
    return hits


class _ImportShortfallError(Exception):
    """Step 17's import returned fewer ids than it got records. The write unit rolls back."""

    def __init__(self, landed: int, total: int) -> None:
        super().__init__(f"vector import landed only {landed}/{total} records")
        self.landed = landed
        self.total = total


def _import_vectors(
    sql: Any, vector: Any, records: list[dict[str, Any]], *,
    dst: str, incarnation: str | None, principal: Principal,
) -> list[str]:
    """Run step 17's raw vector import.

    With a pinned pack incarnation (a single SQLite store), the import runs in one shared write
    unit (#844). In that unit, the import validates the incarnation and authorizes the fork copy
    again. The vector store then accepts ``dst`` as the owner of the records. When the store
    returns fewer ids than records, ``_ImportShortfallError`` rolls back the whole unit.
    """
    if incarnation is None:
        return vector.import_vectors(records, pack_id=dst)
    from opencrab.pack.write_gate import authorize_fork_copy
    from opencrab.stores.sql_store import shared_write_unit

    shared = sql.shared_file
    with shared_write_unit(sql):
        shared.validate_pack_writes({dst: incarnation})
        shared._uow.requested_pack = dst
        authorize_fork_copy(sql, principal, dst)
        landed = vector.import_vectors(records, pack_id=dst)
        landed_set = set(landed or [])
        missing = [r["id"] for r in records if r["id"] not in landed_set]
        if missing:
            raise _ImportShortfallError(len(landed_set), len(records))
        return landed


def _h4_verify(
    graph: Any, docs: Any, vector: Any, *,
    dst: str, mapping: dict[str, str],
    written_nodes: int, written_edges: int, written_sources: int, written_vectors: int,
    src_pack_id: str,
    version_nodes: set[str] | None = None,
    version_sources: int = 0,
    version_revisions: set[str] | None = None,
    version_edges: int = 0,
) -> list[str]:
    """Re-read the just-written copy and confirm design §4-A predicates 1-2
    against it. Returns a list of hit descriptions (empty = clean). Limits
    are the EXACT counts this call itself just wrote, not the §5-1 CAPs --
    this is re-reading our own bounded output, not untrusted source data.

    ``version_nodes`` are the copied logical targets (#844). Their properties are copied without
    change, so this scan skips them. ``version_sources`` is the number of copied revision sources,
    which the source export also returns. ``version_revisions`` are the copied revisions and
    ``version_edges`` is the number of their edges. With revisions, the edge read also gets the
    edges at revisions, so a general edge to a revision is read again. The scan skips the edges
    from a revision, because the version path copies them without change.
    """
    mapping_keys = set(mapping.keys())
    hits: list[str] = []
    version_nodes = version_nodes or set()
    version_revisions = version_revisions or set()

    if written_nodes:
        for row in graph.export_nodes_scoped([dst], written_nodes + len(version_nodes) + 1):
            props = row.get("props") or {}
            if props.get("id") in version_nodes:
                continue
            hits.extend(_h4_scan(props, mapping_keys, src_pack_id))

    if written_edges:
        edge_rows = (
            graph.export_edges_scoped([dst], written_edges + version_edges + 1, include_revisions=True)
            if version_revisions
            else graph.export_edges_scoped([dst], written_edges + 1)
        )
        for row in edge_rows:
            if _node_id({"props": row.get("source_props") or {}}) in version_revisions:
                continue
            rel_props = row.get("rel_props") or {}
            hits.extend(_h4_scan(rel_props, mapping_keys, src_pack_id))
            for endpoint_key in ("source_props", "target_props"):
                endpoint_id = (row.get(endpoint_key) or {}).get("id")
                if isinstance(endpoint_id, str) and endpoint_id in mapping_keys:
                    hits.append(f"{endpoint_key}.id={endpoint_id!r} (unremapped source-space id)")

    if written_sources:
        for row in docs.list_sources_scoped([dst], written_sources + version_sources + 1):
            # design §12-3: the row's own STRUCTURAL source_id column, not
            # just metadata -- a source whose id itself was never remapped
            # (unlike a node, whose id lives inside props/REFERENCE_KEYS,
            # a source's id is a top-level column `_h4_scan` never looks
            # at).
            row_source_id = row.get("source_id")
            if isinstance(row_source_id, str) and row_source_id in mapping_keys:
                hits.append(f"source_id={row_source_id!r} (unremapped source-space id)")
            metadata = row.get("metadata") or {}
            hits.extend(_h4_scan(metadata, mapping_keys, src_pack_id))

    if written_vectors:
        for row in vector.export_pack_vectors(dst):
            metadata = row.get("metadata") or {}
            hits.extend(_h4_scan(metadata, mapping_keys, src_pack_id, check_pack_id=True))

    return hits


class _RejectedError(Exception):
    """Internal control-flow signal for a preflight/reservation rejection.

    Carries the exact response dict to return -- raised instead of returned
    up through several nested loops so a rejection anywhere in preflight
    (§5-1) unwinds cleanly to one place, before any registry row exists.
    """

    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__(response.get("error"))
        self.response = response


def _reject(message: str, *, hint: str | None = None) -> _RejectedError:
    resp: dict[str, Any] = {"error": message}
    if hint:
        resp["hint"] = hint
    return _RejectedError(resp)


def _declared_limit_reject(detail: str, *, remedy: str = "rename/remove the conflicting id") -> _RejectedError:
    """A #197-declared-limit preflight rejection (design §12-3): every shape
    this covers is one the store itself already accepts on a normal write
    path -- it is only FORKING that cannot be made safe for it, because
    identity is not pack-scoped (#197) and the copy would either collide
    with the destination anchor or lose data non-deterministically. Says so
    explicitly rather than reading like the source data itself is broken.

    The message names #197 as WHERE the identity-scope limit is described, not
    as something to wait for, and it does not state that issue's status --
    code cannot know it. Slot identity is ``node_id`` alone and forking has to
    remap ids; the only thing that clears this rejection is fixing the source
    data, so that is the only remedy the message offers.

    ``remedy`` names the action that actually clears the rejection. It
    defaults to the identity-collision wording every caller but one wants;
    the length branch overrides it because nothing is *colliding* there and
    "rename the conflicting id" would send the caller looking for a clash
    that does not exist.
    """
    return _reject(
        f"{detail}; this shape is supported by the store but cannot be forked: "
        "vector slot identity is not pack-scoped (see #197) -- fix the source "
        f"data ({remedy})",
    )


def _store_contract_violation_reject(detail: str) -> _RejectedError:
    """A preflight rejection for a shape that should be UNREACHABLE via the
    store's own write path (design §12-11 contract 5) -- unlike
    ``_declared_limit_reject``, this is NOT "supported by the store but not
    forkable while identity is not pack-scoped"; it is a sign the store violated its
    own contract (e.g. a duplicate primary key the doc store's schema should
    already have prevented from ever being written). Wording says so
    explicitly rather than reading like an ordinary #197 declared limit.
    """
    return _reject(f"{detail}; this indicates a store contract violation (bug signal)")


# ---------------------------------------------------------------------------
# The orchestrator
# ---------------------------------------------------------------------------


def fork_pack(
    sql: Any,
    graph: Any,
    docs: Any,
    vector: Any,
    hybrid: Any,
    builder: Any,
    *,
    principal: Principal,
    src_pack_id: str,
    new_pack_id: str | None = None,
    title: str | None = None,
    description: str | None = None,
    channel: str = "mcp",
) -> dict[str, Any]:
    """Fork ``src_pack_id`` into a brand-new pack owned by ``principal``.

    A versioned pack in a single SQLite store also gets its current versions (#844). The copy keeps
    the version identity keys and the state, and records ``channel`` on each version transaction.

    Not idempotent (design §7): every call mints a fresh salt and, on
    success, a fresh ``pack_id`` -- retrying a call that already succeeded
    creates a SECOND pack, it does not resume or dedupe the first. There is
    no ``operation_id`` idempotency key (out of scope, design §9).

    Reference rewriting (``fork_remap.remap_props``/``remap_vector_metadata``)
    covers exact top-level scalar values under ``fork_remap.REFERENCE_KEYS``
    only. A reference nested in a dict/list, a composite/non-standard-key
    string, or a value that already pointed outside the source pack is left
    untouched and counted in the response's ``unverified_refs`` instead of
    being (possibly wrongly) rewritten.

    Returns a dict shaped ``{"status": "ok"|"partial", "pack_id": ...,
    "forked_from": ..., "visibility": "private", "copied": {...}, "skipped":
    {...}, "errors": {...}, "unverified_refs": ..., "registry_status_observed":
    ..., "registry_transition_confirmed": ...}`` on completion (design §3's
    schema names both statuses under this one shape -- "partial" adds an
    "error" key and reports actual progress so far, it does not shrink to a
    bare error string), or ``{"error": ..., "hint"?: ...}`` on a
    preflight/reservation rejection that left nothing behind.

    ``copied`` counts LOGICAL units this call itself confirmed every
    required leg of, not physical rows (design §12-5) -- a writer that left
    a leg behind mid-failure, or a chroma batch that partly landed, can
    leave more actual rows in a store than ``copied`` reports; that residue
    is not tracked here and its recovery path is the operator ``delete_pack``
    (design §6-1), not this response.

    ``registry_status_observed``/``registry_transition_confirmed`` (design
    §12-1) report what a post-write registry re-read OBSERVED at the moment
    it ran -- not a live guarantee, a concurrent actor can still move the
    row after this call returns. ``registry_status_observed`` is one of
    ``"ready"``, ``"partial"``, ``"creating"``, ``"missing"``, or
    ``"unknown"`` (the last when the confirming re-read itself failed).
    ``registry_transition_confirmed`` is ``True`` only when that observed
    value matches what this call was trying to leave behind (``"ready"`` on
    ``status: "ok"``, ``"partial"`` on ``status: "partial"``). ``False``
    does not mean the pack is broken -- it means THIS call could not verify
    the transition landed; the recovery path is the same operator
    ``delete_pack`` / re-inspection design §6-1 already names.
    """
    return _fork_with_snapshot(sql, graph, docs, vector, hybrid, builder, principal=principal,
                               src_pack_id=src_pack_id, new_pack_id=new_pack_id, title=title,
                               description=description, channel=channel, snapshot_type=_ReadSnapshot)


def _fork_pg_versions(sql, graph, docs, vector, hybrid, builder, *, principal, src_pack_id,
                      new_pack_id=None, title=None, description=None, channel='mcp'):
    """#847 내부 경로다. 공개 요청은 판본 수집 스냅숏을 고를 수 없다."""
    return _fork_with_snapshot(sql, graph, docs, vector, hybrid, builder, principal=principal,
                               src_pack_id=src_pack_id, new_pack_id=new_pack_id, title=title,
                               description=description, channel=channel, snapshot_type=_VersionSnapshot)


def _fork_with_snapshot(sql, graph, docs, vector, hybrid, builder, *, principal, src_pack_id,
                        new_pack_id, title, description, channel, snapshot_type):
    # ---------------- §5-1 step 2: source pack authorization ----------------
    # #143 invariant 7: nonexistent pack and someone else's private pack
    # return the SAME "pack not found" error. A public-read (not
    # public-fork) pack owned by someone else is already observable via
    # content_pack_list, so it gets its own, more specific message.
    src = get_pack(sql, src_pack_id)
    if (
        src is None
        or src.get("status") != "ready"
        or (src.get("owner_id") != principal.user_id and src.get("visibility") == "private")
    ):
        return {"error": "pack not found", "pack_id": src_pack_id}
    is_owner = src.get("owner_id") == principal.user_id
    if not is_owner and src.get("visibility") != "public-fork":
        return {
            "error": "pack is not fork-enabled",
            "pack_id": src_pack_id,
            "hint": "the owner has not published this pack with visibility=public-fork",
        }

    if channel not in vfork.CHANNELS:
        raise ValueError(f"unsupported channel: {channel!r}")
    snapshot: _ReadSnapshot | None = None
    try:
        snapshot = snapshot_type(sql, graph, docs, vector)
        return _fork_pack_inner(
            sql, graph, docs, vector, hybrid, builder,
            principal=principal, src=src, src_pack_id=src_pack_id,
            new_pack_id=new_pack_id, title=title, description=description,
            snapshot=snapshot, channel=channel,
        )
    except _RejectedError as rejected:
        return rejected.response
    except vfork.VersionForkError as rejected:
        # Raised only in preflight, before the reservation, so no registry row exists.
        return rejected.response()
    finally:
        if snapshot is not None:
            snapshot.close()


class _ReadSnapshot:
    """단일 SQLite 또는 판본 표를 설치한 PostgreSQL의 사전 수집 스냅숏(#844, #881).

    The preflight reads every source pack row in this transaction. A concurrent write that commits
    after the snapshot opens is not in the copy, and the copy has no half of such a write. The
    snapshot closes before the reservation, because the reservation and the writes need the
    connection for their own transactions. Other configurations get no snapshot.
    """

    def __init__(self, sql: Any, graph: Any, docs: Any, vector: Any) -> None:
        from opencrab.stores._single_file import is_single_file

        self.conn: Any = None
        self.pg: Any = None
        self.incarnated = False
        if not is_single_file(sql, graph, docs, vector):
            return
        conn = sql.shared_file.connection()
        if conn.in_transaction:
            raise _reject("pack_fork cannot run inside an open transaction")
        conn.execute("BEGIN")
        try:
            # A deferred BEGIN takes its snapshot at the first read.
            self.incarnated = conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone() is not None
            if _after_snapshot_hook is not None:
                _after_snapshot_hook()
        except BaseException:
            # The caller gets no object to close, so the transaction ends here.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        self.conn = conn

    collected: vfork.Collected | None = None

    def collect_versions(self, stores, readers, pack_id):
        raise vfork.VersionForkError('version_fork_unsupported', 'the source pack has version rows')

    def pg_readers(self, stores: tuple[Any, ...], src: dict, pack_id: str) -> tuple[Any, ...]:
        """공유 저장소를 바꾸지 않고 사전 수집용 사본만 같은 읽기 연결에 묶는다."""
        sql, graph, docs, _vec = stores
        if getattr(getattr(graph, "_dialect", None), "name", None) != "postgres":
            return stores
        from sqlalchemy import text

        from opencrab.versions import pg_schema

        self.pg = graph._engine.connect()
        self.pg.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        schema = graph._schema
        if not pg_schema.tables_present(self.pg, schema):
            self.close()
            return stores
        if any(getattr(store, "_engine", None) is not graph._engine for store in stores) or docs._schema != schema:
            raise _reject("version fork requires a single PostgreSQL store")
        readers = tuple(copy.copy(store) for store in stores)
        for store in readers:
            store._pg_uow = self
        current = get_pack(readers[0], pack_id)
        if not current or any(current.get(k) != src.get(k) for k in ("status", "owner_id", "visibility")):
            raise _RejectedError({"error": "pack not found", "pack_id": pack_id})
        src.update(current)
        row = self.pg.execute(text(
            f"SELECT 1 FROM {pg_schema.quoted(schema)}.logical_targets WHERE pack_id = :p LIMIT 1"),  # noqa: S608
            {"p": pack_id}).fetchone()
        if row is not None:
            self.collect_versions(stores, readers, pack_id)
        if _after_snapshot_hook is not None:
            _after_snapshot_hook()
        return readers

    @contextlib.contextmanager
    def connection(self, *, write: bool = False):
        if write or self.pg is None or not self.pg.in_transaction():
            raise _reject("pack_fork needs an active read snapshot")
        yield self.pg

    def close(self) -> bool:
        """End the snapshot. Returns False when the transaction ended before this call."""
        if self.pg is not None:
            conn, self.pg = self.pg, None
            held = conn.in_transaction()
            conn.close()
            return held
        conn, self.conn = self.conn, None
        if conn is None:
            return True
        held = bool(conn.in_transaction)
        if held:
            conn.execute("ROLLBACK")
        return held


class _VersionSnapshot(_ReadSnapshot):
    """공개 fork와 같은 사전 수집 연결에서 판본과 일반 행을 함께 읽는다."""

    def collect_versions(self, stores, readers, pack_id):
        from opencrab.versions import pg_delete, pg_write

        sql, graph, docs, vec = stores
        pg_write.require_layout(self.pg, pg_write.stores_for_call(graph, docs, vec, sql))
        db = pg_write.Statements(self.pg)
        if db.execute('SELECT count(*) FROM logical_targets WHERE pack_id=?', (pack_id,)).scalar_one() > FORK_MAX_NODES:
            raise _reject(f'pack too large to fork: more than {FORK_MAX_NODES} nodes')
        count = db.execute('SELECT count(*) FROM versions v JOIN version_states s ON s.version_id=v.version_id '
                           'WHERE v.pack_id=? AND s.recorded_to_seq IS NULL', (pack_id,)).scalar_one()
        if count > FORK_MAX_VERSIONS:
            raise _reject(f'pack too large to fork: more than {FORK_MAX_VERSIONS} versions')
        self.collected = vfork.collect_owned(db, pack_id, pg_delete.pack_owned(readers[1], pack_id))


def _verified_source_copy_state(
    docs: Any, source_id: str, text: str
) -> tuple[SourceCopyState | None, str | None]:
    """Return ``(state, None)`` for a verified origin, else ``(None, failure)``.

    A doc store without ``read_source_state_exact`` gets an unknown legacy state
    and ``None``. ``failure`` is ``"state read failed (<exception type>)"`` when a
    read raised. ``failure`` is ``"state mismatch"`` when the first read is not a
    ``SourceCopyState``, the two reads differ, the state id or text differs from
    the record, or a complete state has a digest that differs from the record
    text. The response carries the exception type only; the exception text goes
    to the operator log (#168).
    """
    reader = getattr(docs, "read_source_state_exact", None)
    if not callable(reader):
        return SourceCopyState("legacy", source_id, text, None, False), None
    try:
        first = reader(source_id)
        final = reader(source_id)
    except Exception as exc:  # noqa: BLE001 -- #168: only the type name leaves this function
        logger.error("pack_fork: source state read failed for %r: %s", source_id, exc, exc_info=True)
        return None, f"state read failed ({type(exc).__name__})"
    if not isinstance(first, SourceCopyState) or first != final:
        return None, "state mismatch"
    if final.source_id != source_id or final.text != text:
        return None, "state mismatch"
    if final.complete and final.text_digest != strict_utf8_digest(text):
        return None, "state mismatch"
    return final, None


def _fork_pack_inner(
    sql: Any, graph: Any, docs: Any, vector: Any, hybrid: Any, builder: Any,
    *, principal: Principal, src: dict[str, Any], src_pack_id: str,
    new_pack_id: str | None, title: str | None, description: str | None,
    snapshot: _ReadSnapshot, channel: str,
) -> dict[str, Any]:
    # ---------------- §5-1 step 3: fail-closed availability ----------------
    if not getattr(graph, "available", False):
        raise _reject("graph store unavailable")
    if not getattr(docs, "available", False):
        raise _reject("document store unavailable")
    if not getattr(vector, "available", False) or not (
        hasattr(vector, "export_pack_vectors") and hasattr(vector, "import_vectors")
    ):
        raise _reject("vector store unavailable")

    # #844: in a single SQLite store, every read below runs in one snapshot. The authorization above
    # read the registry through another connection, so the snapshot reads the source row again.
    original_stores = sql, graph, docs, vector
    vcol: vfork.Collected | None = None
    if snapshot.conn is not None:
        row = snapshot.conn.execute(
            "SELECT status, owner_id, visibility, title, description FROM main.packs WHERE pack_id = ?",
            (src_pack_id,),
        ).fetchone()
        if row is None or tuple(row[:3]) != (src.get("status"), src.get("owner_id"), src.get("visibility")):
            raise _RejectedError({"error": "pack not found", "pack_id": src_pack_id})
        # The default title and description of the copy also come from the snapshot.
        src = {**src, "title": row[3], "description": row[4]}
        # Every logical target is a node of the copy. The node cap applies before the collection.
        if vfork.target_count(snapshot.conn, src_pack_id) > FORK_MAX_NODES:
            raise _reject(f"pack too large to fork: more than {FORK_MAX_NODES} nodes")
        if vfork.current_count(snapshot.conn, src_pack_id) > FORK_MAX_VERSIONS:
            raise _reject(f"pack too large to fork: more than {FORK_MAX_VERSIONS} versions")
        vcol = vfork.collect(snapshot.conn, src_pack_id)
    else:
        sql, graph, docs, vector = snapshot.pg_readers(original_stores, src, src_pack_id)
        vcol = snapshot.collected

    # ---------------- §5-1 step 4: CAP+1 reads, vector pre-count ----------------
    nodes = graph.export_nodes_scoped([src_pack_id], FORK_MAX_NODES + 1)
    if len(nodes) > FORK_MAX_NODES:
        raise _reject(f"pack too large to fork: more than {FORK_MAX_NODES} nodes")
    # A versioned pack also reads the edges at revisions. The revision edges are copied with their
    # versions, and a general edge to a revision gets the endpoint of the copied revision.
    edges = graph.export_edges_scoped(
        [src_pack_id], FORK_MAX_EDGES + 1, **({} if vcol is None else {"include_revisions": True})
    )
    if len(edges) > FORK_MAX_EDGES:
        raise _reject(f"pack too large to fork: more than {FORK_MAX_EDGES} edges")
    sources = docs.list_sources_scoped([src_pack_id], FORK_MAX_SOURCES + 1)
    if len(sources) > FORK_MAX_SOURCES:
        raise _reject(f"pack too large to fork: more than {FORK_MAX_SOURCES} sources")
    if vcol is not None:
        # Version rows are copied by the version path. They are not general content, so they are
        # not in the loss ratios below either.
        revision_ids = vcol.owned_nodes - set(vcol.targets)
        nodes = [r for r in nodes if _node_id(r) not in vcol.owned_nodes]
        edges = [r for r in edges if _node_id({"props": r.get("source_props") or {}}) not in revision_ids]
        sources = [r for r in sources if _source_id(r) not in vcol.owned_sources]

    vector_count = _count_pack_vectors(vector, src_pack_id, FORK_MAX_VECTORS)
    if vector_count is None:
        raise _reject("vector store does not support pack-scoped counting")
    if vector_count > FORK_MAX_VECTORS:
        raise _reject(f"pack too large to fork: more than {FORK_MAX_VECTORS} vectors")

    src_anchor = anchor_node_id(src_pack_id)

    # Design §13-9-1: the salt is drawn ONCE, here, because the node loop
    # below needs it to measure each surviving id's remapped length and
    # build_mapping must then remap with the SAME salt -- drawing it twice
    # would measure one length and write another.
    salt = new_salt()
    if vcol is not None:
        vfork.remap(vcol, salt)

    # ---------------- §5-1 steps 5-6: id recovery + grammar/property + ----------------
    # ---------------- alias-conflict validation (all Tier 1)          ----------------
    node_errors: list[str] = []
    edge_errors: list[str] = []
    source_errors: list[str] = []
    skipped_alias_nodes = 0
    # design §18-4: ONE counter for both strip sites (source + edge).
    retired_alias_dropped = 0
    skipped_alias_sources = 0
    skipped_alias_edges = 0

    surviving_nodes_by_id: dict[str, dict[str, Any]] = {}
    surviving_node_ids: set[str] = set()
    src_anchor_seen = 0
    seen_node_types: dict[str, str] = {}
    for record in nodes:
        node_id = _node_id(record)
        if node_id is None:
            node_errors.append("node missing props['id']; skipped (Tier 1)")
            continue
        raw_props = dict(record["props"] or {})
        # Neo4j exports include storage metadata alongside user properties.
        # Read the explicit type before removing those fields, then pass only
        # writer-safe properties downstream; the graph writer stamps the
        # identity columns itself.
        props = {
            key: value
            for key, value in raw_props.items()
            if key not in {"node_type", "node_digest"}
            and not (key == "node_id" and value == node_id)
        }
        record = dict(record)
        record["props"] = props
        labels = record.get("labels") or []
        # design §18-3: `labels` is not uniform across backends and its order
        # is undeclared (Neo4j returns the marker plus the domain type from
        # `labels(n)`; SQL/Kuzu return a single-element `[node_type]`), so the
        # type is read through `domain_labels` here ONCE and every downstream
        # consumer reuses the result via `seen_node_types` rather than
        # re-indexing `labels`.
        domain = domain_labels(labels)
        # The labels are the portable export shape: SQL/Kùzu return one
        # domain label, while Neo4j returns that label plus its marker in an
        # unspecified order.  The optional ``node_type`` field is a storage
        # compatibility field, not a substitute for resolving the exported
        # label shape.  In particular, a marker-only row must remain a
        # missing-type Tier 1 defect instead of silently trusting a stale
        # explicit column value.
        node_type = domain[0] if len(domain) == 1 else None
        if len(domain) >= 2:
            # Decided BEFORE the anchor branch below on purpose: a row whose
            # type cannot be determined cannot be judged "is this the anchor"
            # either. Deliberately NOT `_declared_limit_reject` -- that helper
            # is for shapes the #197 identity-scope limit covers and it
            # prescribes "rename the colliding id", neither of which applies
            # to a multi-label node.
            raise _reject(
                f"node {node_id!r} carries more than one domain label "
                f"({', '.join(repr(name) for name in domain)}); the fork cannot "
                "reproduce that shape because a node write stamps exactly one "
                "node_type, and the export's label order is undeclared so picking "
                "one of them is not deterministic -- collapse it to a single "
                "domain label"
            )
        space = props.get("space")
        if node_id == src_anchor:
            # The source pack's OWN anchor is never copied as an ordinary
            # node -- the new pack gets its own anchor at step 13. Counted
            # explicitly (not assumed to appear exactly once) so the
            # completeness-floor denominator below stays exact regardless
            # of whether export_nodes_scoped happens to include it. Design
            # §12-3: only a STRUCTURALLY genuine anchor (space="resource",
            # node_type="Dataset") counts as the intentional exclusion --
            # anything else sharing this id is a #197-declared-limit
            # rejection below, not a silent drop, because a wrong-shaped
            # row here would otherwise be counted as "intentionally
            # excluded" and vanish from both the copy AND the loss-ratio
            # denominator.
            if space == "resource" and node_type == "Dataset":
                src_anchor_seen += 1
                continue
            raise _declared_limit_reject(
                f"node {node_id!r} shares the pack anchor's id but is not the "
                "anchor itself (space != 'resource' or node_type != 'Dataset')"
            )
        if not node_type or not isinstance(space, str):
            node_errors.append(f"node {node_id!r} missing space/type; skipped (Tier 1)")
            continue
        if node_id in seen_node_types and seen_node_types[node_id] != node_type:
            # design §12-3: which of the two rows "wins" depends on
            # export_nodes_scoped's row order, which is undeclared (no
            # ORDER BY) -- there is no deterministic, lossless way to pick
            # one, so this is a whole-fork rejection, not a Tier 1 drop of
            # either row.
            raise _declared_limit_reject(
                f"node {node_id!r} appears with more than one node_type "
                f"({seen_node_types[node_id]!r} and {node_type!r})"
            )
        seen_node_types[node_id] = node_type
        grammar = validate_node(space, node_type)
        if grammar.valid:
            prop_result = validate_node_properties(node_type, props)
            grammar = prop_result
        if not grammar.valid:
            node_errors.append(f"node {node_id!r} failed grammar validation; skipped (Tier 1)")
            continue
        try:
            canonicalize_pack_alias(props)
        except ValueError:
            skipped_alias_nodes += 1
            continue
        # design §18-4: NO `strip_retired_keys` on the node axis, unlike the
        # source and edge sites below. A retired `pack` alias cannot reach
        # here: `export_nodes_scoped` matches on a node's own TRUTHY
        # `pack_id` property (strictly -- never `source`/`source_id`), so
        # every row this loop sees already has the real key and
        # `canonicalize_pack_alias` above has already reconciled or rejected
        # any alias beside it. This comment is the tripwire: if that
        # predicate ever loosens to admit alias-only rows, this axis needs
        # the same strip the other two got.
        # Design §13-8-1 / §13-9-1: the remap suffix can push an id the store
        # itself accepts past the registry's VARCHAR(256) node_id and
        # edge-endpoint columns. That overflow is made by OUR transform, not
        # by a defect in the source data, so it is NOT a Tier 1 drop --
        # dropping a hub node here would take its edges with it while barely
        # moving the node axis's own loss ratio, and the fork would still
        # promote to `ready` having silently lost both. Reject the whole fork
        # instead, and do it here: before the reservation, so not one registry
        # row is ever created. Measured with remap_id itself rather than a
        # precomputed threshold so a change to the remap shape moves this
        # boundary with it. Checked only for nodes that already survived
        # Tier 1 -- one dropped for grammar or an alias conflict is not
        # copied, so its length cannot overflow anything.
        remapped_len = len(remap_id(node_id, salt))
        if remapped_len > _PACK_ID_COLUMN_LIMIT:
            raise _declared_limit_reject(
                f"node {node_id!r} is {len(node_id)} characters and the fork "
                f"id remap would make it {remapped_len}, past the registry's "
                f"{_PACK_ID_COLUMN_LIMIT}-character node_id limit",
                remedy="shorten the id so it still fits once the remap suffix is appended",
            )
        surviving_nodes_by_id[node_id] = record
        surviving_node_ids.add(node_id)

    surviving_edges: list[dict[str, Any]] = []
    for record in edges:
        from_id = _node_id({"props": record.get("source_props") or {}})
        to_id = _node_id({"props": record.get("target_props") or {}})
        if from_id is None or to_id is None:
            edge_errors.append("edge endpoint missing props['id']; skipped (Tier 1)")
            continue
        # The source pack's own anchor is a permanent, always-surviving
        # endpoint even though it is deliberately excluded from
        # `surviving_node_ids` (it is never copied as an ordinary node --
        # design §4-A rule 2: "매핑의 dataset:{src}→dataset:{dst} 항목은 엣지
        # 끝점 재지정 전용이다"). An edge touching the anchor is not a
        # preflight casualty; it survives here and gets its anchor endpoint
        # repointed to the new anchor at write time via `mapping` (step 10
        # fixes `mapping[src_anchor]` to the real `dst_anchor`). Treating the
        # anchor as absent from survival (as opposed to absent from the
        # node-copy set) would spuriously drop every edge touching it as
        # "endpoint did not survive preflight (Tier 1)" -- exactly the
        # regression T28's reverse-mutation note calls out ("앵커 매핑 제거 →
        # 엣지가 구 앵커를 가리킴").
        from_ok = from_id in surviving_node_ids or from_id == src_anchor
        to_ok = to_id in surviving_node_ids or to_id == src_anchor
        if vcol is not None:
            # #844: a logical target is a copied endpoint. A revision endpoint must be a current
            # revision; `endpoint` rejects the whole fork for any other revision.
            from_ok = from_ok or from_id in vcol.targets
            to_ok = to_ok or vfork.endpoint(vcol, to_id) is not None
        if not from_ok or not to_ok:
            # Dropped because an endpoint node itself did not survive (id
            # missing, grammar-invalid, or alias-conflicted) -- not a defect
            # of the edge record itself, but Tier 1 either way (design §5-1
            # step 6: "그 항목에 종속된 엣지만 Tier 1 로 제외한다").
            edge_errors.append(
                f"edge {from_id!r}->{to_id!r} dropped: endpoint did not survive preflight (Tier 1)"
            )
            continue
        from_space = (record.get("source_props") or {}).get("space")
        to_space = (record.get("target_props") or {}).get("space")
        relation = record.get("relation")
        if not isinstance(from_space, str) or not isinstance(to_space, str) or not relation:
            edge_errors.append(f"edge {from_id!r}->{to_id!r} missing space/relation; skipped (Tier 1)")
            continue
        grammar = validate_edge(from_space, to_space, relation)
        if not grammar.valid:
            edge_errors.append(f"edge {from_id!r}->{to_id!r} failed grammar validation; skipped (Tier 1)")
            continue
        # The target graph writer derives these fields from the endpoint
        # arguments and stores them in dedicated identity columns.  They are
        # present in exports from the target schema, but passing the source
        # values through would make the destination endpoint disagree with
        # them and fail ``normalize_edge_properties``.  Keep only user-owned
        # edge properties for the remap/write path, just as the node axis
        # removes its storage identity fields above.
        rel_props = {
            key: value
            for key, value in (record.get("rel_props") or {}).items()
            if key not in {"from_id", "relation", "to_id", "edge_key", "from_type", "to_type", "edge_digest"}
        }
        try:
            canonicalize_pack_alias(rel_props)
        except ValueError:
            skipped_alias_edges += 1
            continue
        # design §18-4: AFTER canonicalize, never before -- the order is the
        # contract. Canonicalize first is what still classifies "truthy
        # pack_id + mismatched alias" as the Tier 1 data defect it is; strip
        # first would swallow that contradiction silently (that IS #171).
        # Called unconditionally on every surviving row (contract 0); the
        # counter is derived from this call's own result, never a separate scan.
        rel_props_before = len(rel_props)
        rel_props = strip_retired_keys(rel_props)
        if len(rel_props) != rel_props_before:
            retired_alias_dropped += 1
        record = dict(record)
        record["rel_props"] = rel_props
        surviving_edges.append(record)

    surviving_sources: list[dict[str, Any]] = []
    surviving_source_ids_set: set[str] = set()
    seen_source_ids: set[str] = set()
    for record in sources:
        source_id = _source_id(record)
        if source_id is None:
            source_errors.append("source missing source_id; skipped (Tier 1)")
            continue
        if source_id == src_anchor:
            # design §12-3: dropping this source as Tier 1 would silently
            # lose its vector (excluded by the anchor-id vector rule below)
            # while the copy still reports "ok"; copying it would make the
            # copy's source row impersonate the anchor id. Neither is
            # acceptable, so this rejects the whole fork instead.
            raise _declared_limit_reject(
                f"source {source_id!r} shares the pack anchor's id"
            )
        if source_id in seen_source_ids:
            # design §12-11 contract 5: the doc store's PK is source_id, so
            # this is unreachable via the normal SQL-backed store -- reaching
            # it at all is a store contract violation (a bug signal), not a
            # #197-declared limit the store itself otherwise accepts, hence
            # `_store_contract_violation_reject` rather than
            # `_declared_limit_reject`. The `appears more than once` wording
            # is kept verbatim (T59 asserts this exact substring).
            raise _store_contract_violation_reject(
                f"source {source_id!r} appears more than once in this pack"
            )
        seen_source_ids.add(source_id)
        metadata = dict(record.get("metadata") or {})
        try:
            canonicalize_pack_alias(metadata)
        except ValueError:
            skipped_alias_sources += 1
            continue
        # design §18-4: same order contract and same counter as the edge site.
        metadata_before = len(metadata)
        metadata = strip_retired_keys(metadata)
        if len(metadata) != metadata_before:
            retired_alias_dropped += 1
        record = dict(record)
        record["metadata"] = metadata
        surviving_sources.append(record)
        surviving_source_ids_set.add(source_id)

    # #844: the source text and its copy state are read here, in the preflight snapshot, and not at
    # write time. A failed state read still demotes the fork at the write position of that source
    # (step 16), so the response is the same as before.
    source_prepared: dict[str, tuple[str, SourceCopyState | None, str | None]] = {}
    for record in surviving_sources:
        old_id = _source_id(record)
        text = record.get("text") or ""
        if not text:
            # Defense against a backend returning an incomplete row.
            fetched = docs.get_source(old_id) if hasattr(docs, "get_source") else None
            if isinstance(fetched, dict):
                text = fetched.get("text") or ""
        source_state, state_failure = _verified_source_copy_state(docs, old_id, text)
        source_prepared[old_id] = (text, source_state, state_failure)

    # ---------------- §5-1 step 6c: pack-id / content-id namespace guard ----------------
    # Design §14: `_remap_reference_keys` resolves ONE string against TWO
    # namespaces -- the content-id space (the mapping's keys) and the pack-id
    # space (`src_pack`) -- with a fixed branch precedence. Nothing forces
    # those two spaces to be disjoint, and when they are not, the precedence
    # silently picks one meaning. Neither order is right: with mapping-first
    # a legacy pack tag (`metadata["source"] == src_pack`, the shape
    # `load._doc_owner_pred`'s own fallback leg selects on) becomes
    # `{src}~{salt}`; with src_pack-first a genuine reference TO the
    # colliding node becomes the destination pack id. `_h4_scan` cannot see
    # either mistake -- the written value is a mapping VALUE, so it matches
    # neither "still a mapping key" nor "still == src_pack".
    #
    # So remove the premise instead of ranking the meanings: reject the whole
    # fork here, before the reservation, leaving no registry row. Past this
    # point `src_pack_id not in mapping` holds and the two branches are
    # provably disjoint. Checked after Tier 1 and the anchor interception for
    # both axes (an id that will not be copied never becomes a mapping key,
    # so rejecting on it would be over-rejection -- same rule §13-9's length
    # check follows), and O(1) rather than a scan because `src_pack_id` is
    # the only value whose presence as a key changes a rewrite's meaning.
    # #844: the version rows join the same mapping at step 7, so their source ids join the guard.
    version_ids: set[str] = set() if vcol is None else set(vcol.mapping)
    collides = [
        axis for axis, ids in (
            ("node", surviving_node_ids), ("source", surviving_source_ids_set), ("version", version_ids),
        )
        if src_pack_id in ids
    ]
    if collides:
        raise _declared_limit_reject(
            f"{'/'.join(collides)} id {src_pack_id!r} is identical to the pack's own id, so "
            "the fork id remap cannot tell a reference to that content from the pack tag itself"
        )

    # ---------------- §5-1 step 7 (built here; §6b's mapping-before- ----------------
    # ---------------- classification note applies to VECTOR classification, ----------------
    # ---------------- which needs this mapping and therefore runs after it) ----------------
    # `salt` was drawn before the node loop (§13-9-1) -- the same value the
    # length check there measured with.
    # The anchor entry is a PLACEHOLDER here (self-mapped): the real
    # destination pack_id is not known until begin_pack_creation runs in
    # §5-2 step 9. §6b's classification never actually consults this
    # placeholder -- an anchor-id vector record is intercepted by its OWN
    # first-checked rule (skipped.anchor_vector) before the "is this id in
    # the mapping" check ever runs, so the placeholder cannot leak into a
    # decision. Step 10 overwrites this with the real value once it exists.
    mapping = build_mapping(
        surviving_node_ids, surviving_source_ids_set,
        salt=salt, src_anchor=src_anchor, dst_anchor=src_anchor,
    )
    if vcol is not None:
        # General content that refers to a version row gets the id of the copied row.
        mapping.update(vcol.mapping)

    # ---------------- §5-1 step 6b: vector classification (uses mapping) ----------------
    # Positive-check philosophy per record, mirroring _fork_leg_ok's own
    # rule: each vector record is classified into exactly one bucket, first
    # match wins, in this fixed order --
    #   1. skipped.anchor_vector  -- id == src_anchor (excluded from the
    #      loss ratio: the new anchor's own vector replaces it, design §6).
    #   2. skipped.vector_orphans -- id not in mapping (neither a surviving
    #      node nor a surviving source -- points at something preflight
    #      already dropped, or something list_sources_scoped/
    #      export_nodes_scoped never returned).
    #   3. skipped.vector_mistagged -- metadata.pack_id present and != src
    #      (a legacy row that was never actually scoped to this pack).
    #   4. skipped.vector_invalid -- fails the PER-RECORD validity pre-check
    #      below (this module's own mirror of a subset of
    #      _vector_base.validate_import_records' per-record rules, run
    #      BEFORE ever calling import_vectors so a bad record cannot abort
    #      an otherwise-good batch and turn a Tier 1 loss into a Tier 2
    #      failure).
    #   5. skipped.vector_batch_invalid -- fails the BATCH-level
    #      decomposition pass below (duplicate id / non-uniform dimension --
    #      see the 2-pass block right after this loop).
    #   6. otherwise: survives, remapped, added to the import batch.
    exported_vectors = vector.export_pack_vectors(src_pack_id)
    # design §16-3: step 4's pre-count and this export are two SEPARATE
    # reads of the source pack's vectors, not one atomic read -- a
    # concurrent writer (another service instance, or any normal write
    # path landing between the two) can grow the actual export past a cap
    # the count already cleared. Re-checking the export's own length here
    # closes that window; the message matches step 4's cap rejection
    # verbatim since the only contract a caller needs is "the pack is too
    # large to fork" -- the race is this comment's business, not theirs.
    # Limitation: this cannot stop the export call itself from
    # materializing an over-cap batch (the length is only known once the
    # read is done) -- doing that would need a `limit` parameter on every
    # vector backend's `export_pack_vectors`, which is out of this issue's
    # scope; an operator hitting this in practice is the upgrade signal.
    if len(exported_vectors) > FORK_MAX_VECTORS:
        raise _reject(f"pack too large to fork: more than {FORK_MAX_VECTORS} vectors")
    if vcol is not None:
        # #844: revision source vectors go with their versions, without re-embedding.
        version_vectors = [r for r in exported_vectors if isinstance(r, dict) and r.get("id") in vcol.owned_sources]
        exported_vectors = [
            r for r in exported_vectors if not (isinstance(r, dict) and r.get("id") in vcol.owned_sources)
        ]
        vfork.attach_vectors(vcol, version_vectors)
    vector_errors: list[str] = []
    skipped_anchor_vector = 0
    skipped_vector_orphans = 0
    skipped_vector_mistagged = 0
    skipped_vector_invalid = 0
    import_batch: list[dict[str, Any]] = []
    # design §12-2: matches what step 17's real `import_vectors` call will
    # actually pass for THIS backend -- chroma's own `import_vectors` calls
    # `allow_uris=True`; fixing this to False would reject any record
    # carrying a non-None `uris` value that a real fork of a chroma-backed
    # pack must accept.
    allow_uris = _vec_backend(vector)[0] == "chroma"
    for rec in exported_vectors:
        # design §12-2: shape check BEFORE any field access -- pgvector's
        # export can hand back non-dict metadata (see the mistagged check
        # below), and a non-dict RECORD itself, however unlikely, must not
        # crash this loop with an AttributeError on `.get`.
        if not isinstance(rec, dict):
            skipped_vector_invalid += 1
            vector_errors.append(
                f"vector record is not a dict, got {type(rec).__name__}; skipped (Tier 1)"
            )
            continue
        rec_id = rec.get("id")
        if rec_id == src_anchor:
            skipped_anchor_vector += 1
            continue
        if not isinstance(rec_id, str) or rec_id not in mapping:
            skipped_vector_orphans += 1
            continue
        meta = rec.get("metadata")
        # design §12-2: KEY EXISTENCE, not truthiness -- the real validator's
        # own rule is "a present pack_id of None is DIFFERENT, not absent".
        # The `isinstance` guard is load-bearing: a non-dict metadata (str,
        # int -- reachable via pgvector's json.loads of stored jsonb) must
        # not raise from `"pack_id" in meta` / `meta["pack_id"]` here, this
        # loop is still pre-reservation and nothing downstream catches it.
        if isinstance(meta, dict) and "pack_id" in meta and meta["pack_id"] != src_pack_id:
            skipped_vector_mistagged += 1
            continue
        problem = _vector_record_invalid(rec, pack_id=src_pack_id, allow_uris=allow_uris)
        if problem:
            skipped_vector_invalid += 1
            vector_errors.append(f"vector {rec_id!r} invalid, skipped (Tier 1): {problem}")
            continue
        import_batch.append(rec)

    # ---------------- §5-1 step 6b (cont'd): 2-pass batch decomposition ----------------
    # `validate_import_records` (the REAL validator `import_vectors` calls
    # at step 17) has two checks that are BATCH-level, not per-record:
    # duplicate `id` within the batch, and dimensional uniformity across the
    # batch. Design v7 §5-1-6b pins a deterministic 2-pass decomposition so
    # those batch failures become per-record Tier 1 losses HERE, in
    # preflight, instead of surfacing as a step-17 exception that the
    # generic `except Exception` there would misclassify Tier 2 -- demoting
    # an otherwise-successful, already-reserved fork to `partial` over one
    # bad exported record.
    #
    # pass 1 (this loop): walks `import_batch` -- already in
    # `export_pack_vectors`'s own order, since the loop above only ever
    # appends, never reorders or filters out-of-order -- and applies the
    # two batch checks in that fixed order.
    #
    # CONTRACT V-KF (#221 design §5, "vector keep-first"): each vector `id`
    # gets AT MOST ONE slot in the import batch, and the slot goes to the
    # first record that passes BOTH checks -- that is, the first record
    # whose embedding length equals the batch reference dimension. A record
    # dropped here does NOT consume its id: a later record carrying the same
    # id can still take the slot. The single registration point at the
    # bottom of this loop is what expresses that -- `seen_vector_ids.add`
    # runs on the keep path and nowhere else. Do not fold it back into the
    # branches: #221 was filed because the mere ORDERING of these statements
    # was the only thing encoding the contract, and the error message that
    # ordering produced promised a different one.
    #
    # V-KF-0 (where the reference dimension comes from): it is the FIRST
    # record of `import_batch` -- not a majority vote, and not the store's
    # own `_dim`. The first record always takes a slot, since
    # `seen_vector_ids` is empty on that iteration and the duplicate branch
    # cannot fire. See the "intended limit" note after the loop for what
    # follows when that first record is itself the malformed one.
    #
    # V-KF-N (deliberate asymmetry with the real validator -- do NOT
    # "unify"): `validate_import_records` consumes an id UNCONDITIONALLY,
    # right after its own duplicate check and before any dimension check --
    # it is an id-first rule. Pass 1 is not, on purpose. There is no
    # functional contradiction, because pass 1 hands pass 2 only the
    # survivors; but making pass 1 id-first "for consistency with the
    # validator" would re-introduce exactly the rule #221 measured as worse
    # -- it discards ids that DO have a usable record, and every such
    # discard is one more Tier 1 loss in step 8b's completeness floor.
    #
    # Both drops are Tier 1 and share one counter,
    # `skipped.vector_batch_invalid` (mirrors the shape of
    # `vector_orphans`/`vector_mistagged`/`vector_invalid` above; two
    # backend-real failure modes, one counter, since both are "this record
    # collided with the rest of the batch," not two independently
    # meaningful axes).
    skipped_vector_batch_invalid = 0
    seen_vector_ids: set[str] = set()
    reference_dim: int | None = None
    pass1_survivors: list[dict[str, Any]] = []
    for rec in import_batch:
        rec_id = rec["id"]  # guaranteed present/str -- _vector_record_invalid already checked it.
        embedding_len = len(rec.get("embedding") or [])
        if reference_dim is None:
            # V-KF-0: the batch's first record always sets the reference and
            # always survives -- `seen_vector_ids` is empty here, so the
            # duplicate branch below cannot fire on this iteration.
            reference_dim = embedding_len
        reason: str | None = None
        if rec_id in seen_vector_ids:
            reason = (
                "duplicate id within export batch, skipped (Tier 1): an "
                "earlier record already took this id at the batch reference "
                f"dimension {reference_dim}"
            )
        elif embedding_len != reference_dim:
            reason = (
                f"embedding dim {embedding_len} != batch reference dim "
                f"{reference_dim} (from the first surviving record), "
                "skipped (Tier 1)"
            )
        if reason is not None:
            skipped_vector_batch_invalid += 1
            vector_errors.append(f"vector {rec_id!r} {reason}")
            continue
        # V-KF: the id is consumed HERE and only here -- on the keep path.
        seen_vector_ids.add(rec_id)
        pass1_survivors.append(rec)
    import_batch = pass1_survivors

    # Intended limit (design §5-1-6b "의도된 한계 (증폭)"): the reference
    # dimension above is always "whatever the first surviving record's
    # embedding length is" -- there is no independently-known correct
    # dimension to check against instead. The app declares no dimension to
    # chroma (`dim=None` below, always) -- chroma itself pins a collection's
    # dimension at its first insert, but this module never learns it. So if
    # the FIRST record happens to be the one bad-dimension record, every
    # OTHER, perfectly good record in the batch is dropped here as "the
    # mismatch" against that bad reference -- which can push the vector axis
    # past step 8b's completeness floor and reject the whole fork over a
    # single corrupt export row. This is deliberate, not a bug to "improve",
    # and #221's T221-8 pins it as contract rather than accident.
    #
    # Two alternatives were weighed and rejected (#221 design §8):
    #   - a MAJORITY-VOTE reference dimension -- non-deterministic on a tie,
    #     and it would diverge from `validate_import_records`, which applies
    #     the very same "record 0" uniformity rule that pass 2 below will
    #     re-run over the survivors;
    #   - the store's own `getattr(vector, "_dim", None)`. Note this would
    #     NOT diverge from the validator: when a caller passes `dim`, the
    #     validator adds an ABSOLUTE table-dim check ON TOP of its record-0
    #     uniformity check (the two are cumulative, not exclusive), so for
    #     sqlite-vec/pgvector `_dim` is in fact closer to what pass 2
    #     enforces. It is rejected here for a different reason: it is a
    #     behaviour change #221 never asked for, it does nothing for chroma
    #     (no `_dim` attribute), and the drift it would paper over belongs
    #     to issue #232 (neither store reconciles a PRE-EXISTING object's
    #     schema against its own declaration), where it can be fixed at the
    #     source instead of compensated for here.
    #
    # pass 2: re-run the REAL validator over the decomposed survivors to
    # confirm the decomposition actually worked. `pack_id=src_pack_id` (not
    # `dst`, which does not exist until §5-2 step 9) because every
    # surviving record's metadata `pack_id` is still absent-or-`src_pack_id`
    # here -- anything else was already dropped as `vector_mistagged`
    # above; the rewrite to `dst` happens for real at step 17 via
    # `remap_vector_metadata`. `dim`/`allow_uris` mirror exactly what this
    # backend's own `import_vectors` passes internally (sqlite-vec/pgvector:
    # their fixed `self._dim`; chroma: no such attribute, so `getattr(...,
    # None)` naturally yields `None`, matching chroma's own call site,
    # which never passes `dim` at all) -- so pass 2 checks exactly what
    # step 17 will.
    if import_batch:
        vec_kind, _, _ = _vec_backend(vector)
        try:
            validate_import_records(
                import_batch,
                pack_id=src_pack_id,
                dim=getattr(vector, "_dim", None),
                allow_uris=(vec_kind == "chroma"),
            )
        except Exception as exc:
            # Design §5-1-6b: a pass-2 failure means the DECOMPOSITION
            # itself has a defect -- not an original-data Tier 1 loss -- so
            # this refuses the WHOLE preflight rather than reporting a
            # partial loss. Pre-reservation: zero registry rows, zero graph
            # anchors (same guarantee as every other §5-1 rejection).
            #
            # #168: this is a broad `except Exception`, not a narrow catch of
            # one already-reviewed type -- str(exc) here would put whatever
            # `validate_import_records` (or anything it calls) attaches to
            # its message straight into the pack_fork response. Full detail
            # goes to the operator log; the caller gets only the type name.
            logger.error(
                "pack_fork: vector batch decomposition failed re-validation "
                "for src_pack_id=%s: %s", src_pack_id, exc, exc_info=True,
            )
            raise _reject(
                "internal error: vector batch decomposition failed "
                f"re-validation ({type(exc).__name__})"
            ) from exc

    # ---------------- §5-1 step 8: pack_id / slug length budget ----------------
    # An explicitly caller-supplied new_pack_id that is too long is rejected
    # (design §3: silently truncating a name the caller chose on purpose
    # would be surprising -- the caller can just pick a shorter one). The
    # AUTO-GENERATED default is handled differently: design §3 explicitly
    # directs truncating src_pack_id itself so "{src}-fork" always fits,
    # leaving room for both the "-fork" suffix and begin_pack_creation's own
    # collision suffix -- a pack whose only "fault" is a long name must
    # still be forkable via the default path without the caller having to
    # work around it by hand.
    if new_pack_id is not None:
        # An explicitly-supplied empty string is a DECLARED override, not
        # omission -- treating it as "not supplied" would silently fork to
        # the auto-derived name the caller did not ask for (design §17:
        # only `None` means "not supplied"; `is not None` is what actually
        # enforces that, unlike a truthiness check, which conflates "" with
        # omission).
        if not new_pack_id:
            raise _reject(
                "new_pack_id was supplied as an empty string; omit the "
                "argument entirely to derive a name from src_pack_id "
                "instead"
            )
        requested_slug = new_pack_id
        # #180: format (character-set) validation, not just length -- shared
        # with pack_create via ownership.validate_pack_id_format so the two
        # entry points reject the same slugs. `over_length_noun="budget"`
        # preserves the exact "...character budget" wording T26/T50b pin
        # (tests/test_pack_fork.py:2405,2489); the message text and the
        # length check itself are otherwise unchanged from before this fix.
        reason = validate_pack_id_format(
            requested_slug, max_len=_PACK_ID_BUDGET, over_length_noun="budget"
        )
        if reason is not None:
            raise _reject(reason)
    else:
        requested_slug = f"{src_pack_id}{_DEFAULT_SLUG_SUFFIX}"
        if len(requested_slug) > _PACK_ID_BUDGET:
            truncated_len = _PACK_ID_BUDGET - len(_DEFAULT_SLUG_SUFFIX)
            requested_slug = f"{src_pack_id[:truncated_len]}{_DEFAULT_SLUG_SUFFIX}"

    # ---------------- §5-1 step 8b: completeness floor per axis ----------------
    def _check_floor(name: str, total: int, dropped: int) -> None:
        if total == 0:
            return
        if dropped / total > FORK_MAX_LOSS_RATIO:
            raise _reject(
                f"fork rejected: {name} loss ratio {dropped}/{total} exceeds the "
                f"{FORK_MAX_LOSS_RATIO:.0%} completeness floor"
            )

    nodes_dropped = len(nodes) - len(surviving_nodes_by_id) - src_anchor_seen
    nodes_dropped = max(nodes_dropped, 0)
    _check_floor("node", len(nodes), nodes_dropped)
    _check_floor("edge", len(edges), len(edges) - len(surviving_edges))
    _check_floor("source", len(sources), len(sources) - len(surviving_sources))
    vectors_dropped = (
        skipped_vector_orphans + skipped_vector_mistagged
        + skipped_vector_invalid + skipped_vector_batch_invalid
    )
    _check_floor("vector", len(exported_vectors), vectors_dropped)

    # design §18-4 contract 3: exactly once, AFTER all four completeness
    # floors and BEFORE the reservation below. After the floors because a run
    # that ends in `_reject` copies nothing, so "dropped" would not be true of
    # it; before the reservation because this is still the pure-preflight
    # span. Aggregated rather than per-row: every alias dropped here is by
    # definition a name other than the destination pack, so a per-row log
    # would be all noise. `skipped.*` deliberately does not grow a key.
    if retired_alias_dropped:
        logger.warning(
            "pack_fork: dropped %d retired pack alias(es) while copying %s",
            retired_alias_dropped, src_pack_id,
        )

    # #844: the preflight reads end here. A snapshot that ended early gave reads from more than one
    # state, so the fork stops before it reserves anything.
    if not snapshot.close():
        raise _reject("internal error: the preflight read snapshot ended before the reservation")

    # =====================================================================
    # §5-2 reservation (steps 9-12)
    # =====================================================================
    sql, graph, docs, vector = original_stores
    owner_id = principal.user_id
    fork_title = title if title is not None else src.get("title")
    fork_description = description if description is not None else src.get("description")
    # #844: in a single SQLite store with pack incarnations, the reservation INSERT sets the
    # incarnation that this call chose. Every later write and registry change names it, so none of
    # them acts on a row that another actor made under the same pack_id.
    shared = getattr(sql, "shared_file", None) if snapshot.incarnated else None
    incarnation: str | None = None if shared is None else secrets.token_hex(16)
    reservation = None
    try:
        if snapshot.collected is not None:
            from opencrab.versions import pg_fork, pg_write

            stores = pg_write.stores_for_call(graph, docs, vector, sql)
            builder = copy.copy(builder)
            builder._neo4j, builder._mongo, builder._vec, builder._sql = stores.graph, stores.docs, stores.vec, stores.sql
            reservation = pg_fork.Reservation(stores, principal, requested_slug, src_pack_id, fork_title, fork_description)
            dst = reservation.pack
            sql, graph, docs, vector = stores.sql, stores.graph, stores.docs, stores.vec
        else:
            dst = begin_pack_creation(
                sql, owner_id, requested_slug,
                title=fork_title, description=fork_description, forked_from=src_pack_id,
                **({} if incarnation is None else {"incarnation": incarnation}),
            )
    except Exception as exc:
        # #168: this is the same "pack registration failed" leak pattern
        # pack.py's pack_create closes -- str(exc) here would put backend
        # registry text straight into an MCP response. Full detail stays on
        # the operator log; the caller gets only the exception's type name.
        logger.error(
            "pack_fork: begin_pack_creation failed for requested_slug=%s: %s",
            requested_slug, exc, exc_info=True,
        )
        raise _reject(f"pack registration failed ({type(exc).__name__})") from exc

    def _registry_kw() -> dict[str, Any]:
        return {} if incarnation is None else {"incarnation": incarnation}

    def _registry_row() -> dict[str, Any] | None:
        """Re-read the registry row of ``dst``.

        With a pinned incarnation, the read also gets the incarnation in the same statement. A row
        of another incarnation is the row of another actor, even with the same owner and the same
        ``forked_from``. The result then has no owner, so no caller reads it as this reservation.
        """
        if reservation is not None:
            return reservation.row()
        if incarnation is None:
            return get_pack(sql, dst)
        assert shared is not None
        found = shared.connection().execute(
            "SELECT owner_id, forked_from, status, incarnation FROM main.packs WHERE pack_id = ?", (dst,)
        ).fetchone()
        if found is None:
            return None
        if found[3] != incarnation:
            return {"owner_id": None, "forked_from": None, "status": None}
        return {"owner_id": found[0], "forked_from": found[1], "status": found[2]}

    def _compensate_reservation(reason: str) -> _RejectedError:
        """Confirmed (never assumed) compensating delete of the just-reserved
        ``creating`` row (design §12-4). Never raises -- even a failed
        cleanup still returns a well-formed rejection, it just adds an
        operator-inspection note instead of silently claiming success. Never
        promises a later, unguaranteed operator action ("will age-demote").
        """
        try:
            deleted = (reservation.finish(None) if reservation is not None else
                       delete_pack_row(sql, dst, owner_id, only_status=("creating",), **_registry_kw()))
        except Exception:
            deleted = False
        if deleted:
            return _reject(reason)

        requery_ok = True
        row: dict[str, Any] | None = None
        try:
            row = _registry_row()
        except Exception:
            requery_ok = False

        if requery_ok and row is None:
            # Already gone -- either the delete above committed and only its
            # return value was lost, or another actor removed it first. The
            # goal (no reserved row left behind) is already achieved.
            return _reject(reason)
        # design §12-11 contract 3: `get_pack` is ownership-unscoped, so a
        # bare `owner_id` match is not enough to trust this row as OUR
        # reservation -- a same-owner row from a DIFFERENT fork (a different
        # `forked_from`) must not leak its status/pack_id into this neutral
        # cleanup-failure message either.
        if (
            requery_ok
            and row is not None
            and row.get("owner_id") == owner_id
            and row.get("forked_from") == src_pack_id
        ):
            return _reject(
                f"{reason}; the reserved pack {dst!r} could not be cleaned up "
                f"(observed status {row.get('status')!r}); operator inspection required"
            )
        # Someone else's row, a same-owner row from a different fork, or the
        # requery itself failed (should not happen for a fresh reservation,
        # but #143 invariant 7 forbids exposing another owner's row state
        # regardless): one neutral message, no status, no pack_id.
        return _reject(
            f"{reason}; reservation cleanup could not be confirmed; operator inspection required"
        )

    # =====================================================================
    # R1 -- steps 10 (cont'd) through 12: reservation exists, no writer has
    # been called yet, so any rejection here -- expected (mapping collision,
    # non-empty dst, identity conflict) or unexpected (a store raising) --
    # compensates with a DELETE, never a demote (design §12-1). The
    # `except _RejectedError: raise` carve-out matters: every expected
    # rejection below already compensates itself via `_compensate_reservation`
    # before raising, so re-catching it in the generic branch would delete
    # twice and re-wrap `identity_reject_message`'s exact wording into
    # "pre-write check failed: ...".
    # =====================================================================
    try:
        # step 10: fix up the mapping's anchor entry now that dst is known
        # (design §12-11 contract 1: kept as the R1 `try`'s first statements
        # so the region boundary matches §12-1's own description of R1 --
        # both lines are, in practice, incapable of raising (an f-string and
        # a dict assignment), but the boundary itself is what this aligns).
        dst_anchor = anchor_node_id(dst)
        mapping[src_anchor] = dst_anchor

        # step 10 (cont'd, #844): the row under `dst` must still be this reservation. A row that
        # another actor made under the same pack_id has another incarnation, and the compensation
        # below does not delete it.
        if incarnation is not None or reservation is not None:
            reserved = _registry_row()
            if reserved is None or (reserved["owner_id"], reserved["status"], reserved["forked_from"]) != (
                owner_id, "creating", src_pack_id,
            ):
                raise _compensate_reservation("pack registry state inconsistent after reservation")
        if vcol is not None and incarnation is None and reservation is None:
            raise _compensate_reservation("version fork needs the single SQLite pack incarnation")

        # step 10 (cont'd): the destination half of §14's namespace guard.
        # §5-1 step 6c cleared `src_pack_id`; `dst` could not be checked
        # there because it does not exist until the reservation above. If a
        # content id equals it, that string is a mapping KEY, and then
        # `_h4_scan`'s "still a mapping key" predicate fires on a value that
        # rule 3 rewrote CORRECTLY to `dst` -- a clean fork demoted to
        # `partial` on a false positive. Reachable: `new_pack_id` is caller-
        # supplied and `begin_pack_creation` keeps an uncontested slug
        # verbatim. Compensate the reservation rather than demote, so the
        # caller gets the real reason and no row is left behind.
        if dst in mapping:
            raise _compensate_reservation(
                f"the negotiated pack id {dst!r} is identical to a content id in "
                "the source pack; choose a different new_pack_id"
            )

        # step 10 (cont'd): the anchor fix-up above must not have collided
        # with any other mapping value -- design §12-3's four preflight
        # rejections already remove every known cause, so a collision here
        # is a bug signal, not an original-data Tier 1 loss.
        if len(set(mapping.values())) != len(mapping):
            raise _compensate_reservation(
                "internal error: id mapping is not injective after anchor fix-up"
            )

        # step 11: dst must be genuinely empty (defense in depth -- a
        # freshly negotiated unique slug should never already have
        # content). Design §5-2 step 11 names all FOUR axes explicitly
        # ("노드·엣지·소스·벡터가 전부 비어 있을 것") -- the vector check
        # uses the same pack-scoped counter as §5-1 step 4 (cap=1 is
        # enough: any count other than exactly 0, or an inability to count
        # at all, is disqualifying here).
        dst_vector_count = _count_pack_vectors(vector, dst, 1)
        if (
            graph.export_nodes_scoped([dst], 1)
            or graph.export_edges_scoped([dst], 1)
            or docs.list_sources_scoped([dst], 1)
            or dst_vector_count != 0
        ):
            raise _compensate_reservation("pack registry state inconsistent after reservation")

        # step 12: bulk identity-conflict probe over every REMAPPED id,
        # before any writer is called -- the last point at which a
        # rejection can still delete the reservation instead of demoting it
        # (design §6-1: the only delete exception is this pre-writer span
        # of §5-2, steps 10-12).
        for old_id in surviving_node_ids:
            new_id = mapping[old_id]
            record = surviving_nodes_by_id[old_id]
            props = record["props"]
            reason = node_identity_conflict(
                graph, docs, vector,
                space=props.get("space"), node_type=seen_node_types[old_id],
                node_id=new_id, pack_id=dst,
            )
            if reason:
                raise _compensate_reservation(identity_reject_message("node", new_id, reason))
        for old_id in surviving_source_ids_set:
            new_id = mapping[old_id]
            reason = source_identity_conflict(docs, vector, source_id=new_id, pack_id=dst)
            if reason:
                raise _compensate_reservation(identity_reject_message("source", new_id, reason))
        anchor_reason = node_identity_conflict(
            graph, docs, vector, space="resource", node_type="Dataset",
            node_id=dst_anchor, pack_id=dst,
        )
        if anchor_reason:
            raise _compensate_reservation(identity_reject_message("node", dst_anchor, anchor_reason))
        if vcol is not None:
            # #844: the same probe for the version rows. The version write checks them again in its
            # own transaction.
            for target in vcol.targets.values():
                reason = node_identity_conflict(
                    graph, docs, vector, space=target.space, node_type=target.node_type,
                    node_id=target.new, pack_id=dst,
                )
                if reason:
                    raise _compensate_reservation(identity_reject_message("node", target.new, reason))
            for revision in vcol.revisions.values():
                content = revision.content
                assert content is not None
                space = vcol.targets[vcol.copies[revision.version_old].target_old].space
                reason = node_identity_conflict(
                    graph, docs, vector, space=space, node_type=content.node_type,
                    node_id=content.content_id, pack_id=dst,
                )
                if reason:
                    raise _compensate_reservation(identity_reject_message("node", content.content_id, reason))
                for new_source in content.source_ids():
                    reason = source_identity_conflict(docs, vector, source_id=new_source, pack_id=dst)
                    if reason:
                        raise _compensate_reservation(identity_reject_message("source", new_source, reason))
    except _RejectedError:
        raise
    except Exception as exc:
        # #168: a broad `except Exception` around the pre-write identity
        # checks -- `{exc!r}` here would put whatever those checks' own
        # inputs or a library exception attaches to its repr straight into
        # the pack_fork response via `_compensate_reservation`/`_reject`.
        # Full detail goes to the operator log; the caller gets only the
        # type name.
        logger.error(
            "pack_fork: pre-write check raised for pack_id=%s: %s",
            dst, exc, exc_info=True,
        )
        raise _compensate_reservation(
            f"pre-write check failed ({type(exc).__name__})"
        ) from exc

    # =====================================================================
    # §5-3 writes (steps 13-17) -- NOTHING past this point deletes the
    # registry row (design §6-1). Every Tier 2 failure demotes instead.
    # =====================================================================
    tier2_failure: str | None = None
    unverified_refs_total = 0
    # Declared here (before the anchor write can fail) rather than beside
    # each write-phase loop below: design §3's response schema is ONE shape
    # for both "ok" and "partial" ("status": "ok"|"partial" sharing the same
    # "copied"/"skipped"/"errors" fields), so _demote() below must be able to
    # report actual progress -- e.g. "17 of 40 nodes copied before the edge
    # write that failed" -- not just a bare error string. These need to
    # already be bound (even if still 0) the first moment _demote() could
    # possibly be called, which is right after the anchor write.
    written_nodes = 0
    written_edges = 0
    written_sources = 0
    written_vectors = 0
    written_versions = 0
    imported_source_payload: list[dict[str, Any]] = []
    imported_vector_payload: list[dict[str, Any]] = []

    def _copied() -> dict[str, int]:
        copied = {
            "nodes": written_nodes,
            "edges": written_edges,
            "sources": written_sources,
            "vectors": written_vectors,
        }
        if vcol is not None:
            # #844: current versions copied with their revision, sources and vectors.
            copied["versions"] = written_versions
        return copied

    def _demote(reason: str) -> dict[str, Any]:
        """Demote the reservation to ``partial`` and report what the demotion
        itself could confirm about the registry row (design §12-1-2). Never
        raises -- its own reconfirmation read is wrapped too, so every
        caller (R2, R3, and R1's own compensation path is a SEPARATE
        function, ``_compensate_reservation``) gets back a well-formed dict
        no matter what the registry does underneath it.
        """
        try:
            promoted = (reservation.finish('partial') if reservation is not None else
                        mark_pack_partial(sql, dst, owner_id, **_registry_kw()))
        except Exception as exc:
            promoted = False
            logger.warning("pack_fork: mark_pack_partial raised for pack_id=%s: %s", dst, exc)

        if promoted:
            registry_status_observed = "partial"
            registry_transition_confirmed = True
        else:
            logger.warning(
                "pack_fork: mark_pack_partial reported no row updated for pack_id=%s "
                "(row may have moved out of 'creating' concurrently)", dst,
            )
            requery_ok = True
            row: dict[str, Any] | None = None
            try:
                row = _registry_row()
            except Exception as exc:
                requery_ok = False
                logger.warning(
                    "pack_fork: requery after mark_pack_partial failure raised for "
                    "pack_id=%s: %s", dst, exc,
                )
            if not requery_ok:
                registry_status_observed, registry_transition_confirmed = "unknown", False
            elif row is None:
                registry_status_observed, registry_transition_confirmed = "missing", False
            elif row.get("owner_id") == owner_id and row.get("forked_from") == src_pack_id:
                # design §12-11 contract 3: only OUR row's status is trusted
                # -- `get_pack` is ownership-unscoped, so without this
                # predicate a same-slug row another actor now owns (or a
                # same-owner row from a DIFFERENT fork) could be read back
                # here and reported as if it were this call's own row.
                if row.get("status") == "partial":
                    # Another actor (e.g. an operator's
                    # repair_incomplete_packs age-demotion) already made the
                    # same transition.
                    registry_status_observed, registry_transition_confirmed = "partial", True
                else:
                    observed = row.get("status")
                    registry_status_observed = observed if isinstance(observed, str) else "unknown"
                    registry_transition_confirmed = False
            else:
                # The row exists but fails the "is this ours" predicate --
                # its status is not ours to report (#143 invariant 7).
                registry_status_observed, registry_transition_confirmed = "unknown", False

        # design §12-11 contract 2: the residual-list computation below reads
        # `imported_source_payload`/`imported_vector_payload`/`mapping` --
        # already-in-scope data, not I/O -- but a corrupt entry in either
        # payload (or a `surviving_source_ids`/`sorted` regression) must not
        # blow up the whole response. Guarded separately from the registry
        # re-query above: a demotion that already committed must still come
        # back as a well-formed partial response, just with this one field
        # empty and the failure recorded instead of silently dropped.
        try:
            sources_without_vectors = sorted(
                surviving_source_ids(imported_source_payload, mapping)
                - {p["id"] for p in imported_vector_payload}
            )
            demote_source_errors = source_errors
        except Exception as exc:
            # #168: a broad `except Exception` around an internal
            # residual-list computation -- repr(exc) here would put
            # whatever this computation's own inputs or a library
            # exception attaches to its message straight into the
            # pack_fork response's "errors"."sources" field. Full detail
            # goes to the operator log; the caller gets only the type name.
            logger.error(
                "pack_fork: sources_without_vectors computation failed for "
                "pack_id=%s: %s", dst, exc, exc_info=True,
            )
            sources_without_vectors = []
            demote_source_errors = [
                *source_errors,
                f"sources_without_vectors computation failed, reported as "
                f"empty ({type(exc).__name__})",
            ]

        return {
            "status": "partial",
            "pack_id": dst,
            "forked_from": src_pack_id,
            "visibility": "private",
            "error": reason,
            "copied": _copied(),
            "skipped": {
                "nodes_alias_conflict": skipped_alias_nodes,
                "edges_alias_conflict": skipped_alias_edges,
                "sources_alias_conflict": skipped_alias_sources,
                "anchor_vector": skipped_anchor_vector,
                "vector_orphans": skipped_vector_orphans,
                "vector_mistagged": skipped_vector_mistagged,
                "vector_invalid": skipped_vector_invalid,
                "vector_batch_invalid": skipped_vector_batch_invalid,
                "sources_without_vectors": sources_without_vectors,
            },
            "errors": {
                "nodes": node_errors,
                "edges": edge_errors,
                "sources": demote_source_errors,
                "vectors": vector_errors,
            },
            "unverified_refs": unverified_refs_total,
            # Design §12-1-2: what the registry was OBSERVED to be at the
            # moment of this call, not a promise about what it is now -- a
            # concurrent actor can still move it after this read. "observed"
            # is deliberately not "actual" in the field name.
            "registry_status_observed": registry_status_observed,
            "registry_transition_confirmed": registry_transition_confirmed,
        }

    # =====================================================================
    # R2 -- steps 13-18: the writer span. `_RejectedError` never originates
    # here (nothing in this span raises it), but the carve-out is kept for
    # the same reason R1 keeps it: a control-flow signal must never be
    # reread as a write failure. Any OTHER exception -- builder/write_source
    # raising, a store going away mid-write -- demotes to `partial` instead
    # of leaking past this function; the already-written legs are reported
    # via `written_*`, which live outside this try (design §12-1 R2).
    # =====================================================================
    # #844: only a store with pack incarnations takes the pinned value.
    incarnation_kw: dict[str, Any] = {} if incarnation is None else {"_expected_pack_incarnation": incarnation}
    try:
        # step 13: anchor.
        anchor_receipt = builder.add_node(
            space="resource", node_type="Dataset", node_id=dst_anchor,
            properties={
                "pack_id": dst,
                "title": fork_title or "",
                "description": fork_description or "",
                "created_by": "localcrab-mcp:pack_fork",
                "forked_from": src_pack_id,
            },
            pack_id=dst, pack_anchor=True, **incarnation_kw,
        )
        if not _fork_leg_ok(anchor_receipt, "anchor"):
            return _demote("anchor write did not confirm across all stores")

        # step 13b (#844): versions, before the general nodes. A general edge can then point to a
        # copied logical target or revision. Each batch is one version transaction.
        if vcol is not None:
            assert incarnation is not None or reservation is not None
            try:
                for group in vcol.groups:
                    if reservation is not None:
                        written_versions += reservation.group(vcol, group, channel)
                        continue
                    written_versions += vfork.write_group(
                        vcol, group, shared=sql.shared_file, graph=graph, docs=docs, vec=vector, sql=sql,
                        principal=principal, pack=dst, incarnation=incarnation, channel=channel,
                    )
            except VersionWriteError as exc:
                logger.error("pack_fork: version write failed for dst pack_id=%s: %s", dst, exc, exc_info=True)
                tier2_failure = f"version write failed ({exc.error})"
            if written_versions and hybrid is not None:
                try:
                    hybrid.invalidate_bm25_cache()
                except Exception:  # noqa: BLE001 -- the next query rebuilds the cache.
                    pass
            if tier2_failure is None:
                unverified_refs_total += vcol.unverified

        # step 14: nodes.
        for old_id in surviving_node_ids if tier2_failure is None else ():
            record = surviving_nodes_by_id[old_id]
            new_id = mapping[old_id]
            props, unverified = remap_props(
                record["props"], mapping, src_pack=src_pack_id, dst_pack=dst,
            )
            props["id"] = new_id
            node_type = seen_node_types[old_id]
            receipt = builder.add_node(
                space=props.get("space"), node_type=node_type, node_id=new_id,
                properties=props, pack_id=dst, origin="server", fork_copy=True,
                write_vector=False, **incarnation_kw,
            )
            if not _fork_leg_ok(receipt, "node"):
                tier2_failure = f"node {old_id!r} -> {new_id!r} write failed"
                break
            written_nodes += 1
            unverified_refs_total += unverified

        # step 15: edges (only if node writes fully succeeded).
        if tier2_failure is None:
            for record in surviving_edges:
                from_id = _node_id({"props": record.get("source_props") or {}})
                to_id = _node_id({"props": record.get("target_props") or {}})
                new_from = mapping[from_id]
                new_to = mapping[to_id]
                rel_props, unverified = remap_props(
                    record.get("rel_props") or {}, mapping, src_pack=src_pack_id, dst_pack=dst,
                )
                # add_edge takes (from_space, to_space), NOT node types --
                # it resolves the node type itself via internal endpoint
                # lookup on (space, id). Using source_labels/target_labels
                # here (node types) would send add_edge the wrong kind of
                # string entirely and make every edge write fail as
                # "no match", so this must mirror the same
                # source_props["space"]/target_props["space"] extraction
                # already used for the §5-1 step 6 validate_edge() call above.
                from_space = (record.get("source_props") or {}).get("space")
                to_space = (record.get("target_props") or {}).get("space")
                receipt = builder.add_edge(
                    from_space, new_from, record["relation"],
                    to_space, new_to,
                    properties=rel_props, pack_id=dst, origin="server",
                    fork_copy=True, **incarnation_kw,
                )
                if not _fork_leg_ok(receipt, "edge"):
                    tier2_failure = f"edge {from_id!r}->{to_id!r} write failed"
                    break
                written_edges += 1
                unverified_refs_total += unverified

        # step 16: sources.
        if tier2_failure is None:
            for record in surviving_sources:
                old_id = _source_id(record)
                new_id = mapping[old_id]
                meta, unverified = remap_props(
                    record.get("metadata") or {}, mapping, src_pack=src_pack_id, dst_pack=dst,
                )
                text, source_state, state_failure = source_prepared[old_id]
                if source_state is None:
                    tier2_failure = f"source {old_id!r} -> {new_id!r} {state_failure}"
                    break
                receipt = write_source(
                    sql, hybrid, docs, vector, graph=graph,
                    text=text, source_id=new_id, metadata=meta, pack_id=dst,
                    origin="server", fork_copy=True, write_vector=False,
                    # #74: step 14 above already copied this source's TextUnit
                    # node (if it had one) with its ORIGINAL remapped
                    # properties. Letting the source leg build a fresh node
                    # here would overwrite that copy. A source the origin pack
                    # never had a node for stays node-less in the fork too --
                    # a fork copies, it does not backfill.
                    write_graph=False,
                    source_copy_state=source_state,
                    **incarnation_kw,
                )
                if not _fork_leg_ok(receipt, "source"):
                    tier2_failure = f"source {old_id!r} -> {new_id!r} write failed"
                    break
                written_sources += 1
                imported_source_payload.append({"source_id": old_id})
                unverified_refs_total += unverified

        # step 17: vectors -- one raw import_vectors batch, no re-embedding.
        if tier2_failure is None and import_batch:
            records = []
            vector_meta_unverified = 0
            for rec in import_batch:
                new_id = mapping[rec["id"]]
                meta, unverified = remap_vector_metadata(
                    rec.get("metadata") or {}, mapping,
                    src_pack=src_pack_id, dst_pack=dst, owner_id=owner_id,
                )
                vector_meta_unverified += unverified
                new_rec = dict(rec)
                new_rec["id"] = new_id
                new_rec["metadata"] = meta
                records.append(new_rec)
            try:
                with reservation.unit_of_work() if reservation is not None else contextlib.nullcontext():
                    landed_ids = _import_vectors(
                        sql, vector, records, dst=dst, incarnation=incarnation, principal=principal,
                    )
                    if reservation is not None and {r['id'] for r in records} - set(landed_ids or []):
                        raise _ImportShortfallError(len(landed_ids or []), len(records))
            except _ImportShortfallError as exc:
                # #844: the unit rolled back, so no record of the batch is left in the store.
                tier2_failure = str(exc)
            except Exception as exc:
                # #168: a real backend vector-store write call -- str(exc)
                # here would put whatever the store attaches to its message
                # straight into the pack_fork response via `_demote()`. Full
                # detail goes to the operator log; the caller gets only the
                # type name.
                logger.error(
                    "pack_fork: vector import failed for dst pack_id=%s: %s",
                    dst, exc, exc_info=True,
                )
                tier2_failure = f"vector import failed ({type(exc).__name__})"
            else:
                landed_set = set(landed_ids or [])
                missing = [r["id"] for r in records if r["id"] not in landed_set]
                if missing:
                    # H5 (§4-A predicate 3, checked here rather than by re-read):
                    # import_vectors is documented as non-atomic; a partial
                    # batch is a Tier 2 failure, not a Tier 1 loss (design
                    # §6-2, §6-1: this module does NOT attempt a compensating
                    # delete of what did land).
                    tier2_failure = f"vector import landed only {len(landed_set)}/{len(records)} records"
                else:
                    written_vectors = len(records)
                    imported_vector_payload = [{"id": r["id"]} for r in records]
                    # Only counted once the whole batch actually landed --
                    # matches the node/edge/source loops above, which likewise
                    # fold a record's own `unverified` count into the total
                    # only past its own `_fork_leg_ok` check. A batch that
                    # Tier-2-fails here is reported via `_demote()` instead,
                    # whose `unverified_refs_total` correctly excludes it: an
                    # unwritten record's residual-reference count would
                    # misdescribe content that never made it into `copied`.
                    unverified_refs_total += vector_meta_unverified

        # step 18: H4 post-write verification (design §5-4 step 18, §4-A
        # predicates 1-2) -- re-read the copy just written and confirm no
        # source-space id or literal src_pack string survived in a
        # REFERENCE_KEYS/pack_id position. A hit here is OUR write attempt
        # failing to do what it claimed, not an original-data defect -- Tier 2.
        if tier2_failure is None:
            leaked = _h4_verify(
                graph, docs, vector,
                dst=dst, mapping=mapping,
                written_nodes=written_nodes, written_edges=written_edges,
                written_sources=written_sources, written_vectors=written_vectors,
                src_pack_id=src_pack_id,
                version_nodes=set() if vcol is None else {t.new for t in vcol.targets.values()},
                version_sources=0 if vcol is None else len(vcol.new_sources),
                version_revisions=set() if vcol is None else vcol.new_revisions,
                version_edges=0 if vcol is None else vcol.revision_edges,
            )
            if leaked:
                tier2_failure = f"H4 post-write verification found leaked references: {leaked[:5]}"

        if tier2_failure is not None:
            return _demote(tier2_failure)
    except _RejectedError:
        raise
    except Exception as exc:
        # #168: a broad `except Exception` wrapping the entire write span
        # (steps 13-18) -- repr(exc) here would put a backend's own error
        # text straight into the pack_fork response via `_demote()`. Full
        # detail goes to the operator log; the caller gets only the type
        # name.
        logger.error(
            "pack_fork: write phase raised for pack_id=%s: %s",
            dst, exc, exc_info=True,
        )
        return _demote(f"write phase raised ({type(exc).__name__})")

    # =====================================================================
    # R3 -- steps 18b-20: the verdict span. `mark_pack_ready` returning
    # False or raising does NOT immediately demote -- it commits inside its
    # own transaction (ownership.py's `with sql._engine.begin()`), so either
    # signal can mean "committed, only the response was lost" just as easily
    # as "never committed". A fresh registry read decides which one actually
    # happened, and that read is itself wrapped: a raise here means the SAME
    # broken `sql` handle that just made `mark_pack_ready` raise, so it is
    # folded into "could not confirm" rather than left to escape (design
    # §12-1 R3). `_demote` never raises, so every return out of this except
    # clause is well-formed.
    # =====================================================================
    try:
        # step 18b: residual sources-without-vectors report (fork_remap's own
        # helper, comparing the copied-source id set against the imported-vector
        # id set -- both already expressed in dst-space ids).
        sources_survivor_ids = surviving_source_ids(imported_source_payload, mapping)
        vectors_survivor_ids = {p["id"] for p in imported_vector_payload}
        sources_without_vectors = sorted(sources_survivor_ids - vectors_survivor_ids)

        # step 19: promote to ready.
        try:
            finalized = (reservation.finish('ready') if reservation is not None else
                         mark_pack_ready(sql, dst, owner_id, **_registry_kw()))
        except Exception as exc:
            finalized = False
            logger.warning("pack_fork: mark_pack_ready raised for pack_id=%s: %s", dst, exc)

        if not finalized:
            logger.warning(
                "pack_fork: mark_pack_ready reported no row updated for pack_id=%s "
                "(row may have moved out of 'creating' concurrently)", dst,
            )
            requery_ok = True
            requery: dict[str, Any] | None = None
            try:
                requery = _registry_row()
            except Exception as exc:
                requery_ok = False
                logger.warning(
                    "pack_fork: requery after mark_pack_ready failure raised for "
                    "pack_id=%s: %s", dst, exc,
                )
            # design §12-11 contract 3: `get_pack` is ownership-unscoped, so
            # a re-read landing on `status == "ready"` is only trustworthy
            # when the row is confirmed OURS (same owner, same
            # `forked_from`) -- otherwise a same-slug row another actor now
            # owns, or a same-owner row from a DIFFERENT fork, could be
            # misread as this call's own transition landing.
            if not (
                requery_ok
                and requery is not None
                and requery.get("owner_id") == owner_id
                and requery.get("forked_from") == src_pack_id
                and requery.get("status") == "ready"
            ):
                return _demote("could not promote to ready after a fully successful write phase")
            # else: the write DID commit and only the response was lost --
            # fall through to the normal "ok" response below.

        return {
            "status": "ok",
            "pack_id": dst,
            "forked_from": src_pack_id,
            "visibility": "private",
            "copied": _copied(),
            "skipped": {
                "nodes_alias_conflict": skipped_alias_nodes,
                "edges_alias_conflict": skipped_alias_edges,
                "sources_alias_conflict": skipped_alias_sources,
                "anchor_vector": skipped_anchor_vector,
                "vector_orphans": skipped_vector_orphans,
                "vector_mistagged": skipped_vector_mistagged,
                "vector_invalid": skipped_vector_invalid,
                "vector_batch_invalid": skipped_vector_batch_invalid,
                "sources_without_vectors": sources_without_vectors,
            },
            "errors": {
                "nodes": node_errors,
                "edges": edge_errors,
                "sources": source_errors,
                "vectors": vector_errors,
            },
            "unverified_refs": unverified_refs_total,
            "registry_status_observed": "ready",
            "registry_transition_confirmed": True,
        }
    except _RejectedError:
        raise
    except Exception as exc:
        # #168: same rationale as the write phase's equivalent catch --
        # repr(exc) here would put a backend's own error text straight
        # into the pack_fork response via `_demote()`. Full detail goes to
        # the operator log; the caller gets only the type name.
        logger.error(
            "pack_fork: verdict phase raised for pack_id=%s: %s",
            dst, exc, exc_info=True,
        )
        return _demote(f"verdict phase raised ({type(exc).__name__})")


def _vector_record_invalid(record: dict[str, Any], *, pack_id: str, allow_uris: bool) -> str | None:
    """Per-record validity pre-check, run BEFORE any record is ever handed
    to ``import_vectors`` -- design §5-1 step 6b's 2-pass batch-decomposition
    algorithm exists so a single already-broken exported record (Tier 1: it
    was broken before this call ever touched it) cannot raise inside
    ``import_vectors`` and abort the WHOLE batch, which would turn every
    other, perfectly good record in that batch into a Tier 2 failure it does
    not deserve.

    A THIN WRAPPER (design §12-2) over the real per-record validator,
    ``opencrab.stores._vector_base.validate_import_records`` -- not a
    hand-written mirror of its rules. A hand mirror re-diverges from the
    real validator every time the real one gains a check (this module's
    previous mirror missed unknown metadata keys and let
    ``struct.pack("f", 1e40)``'s silent saturation to ``inf`` through, both
    of which the real validator catches). ``pack_id=pack_id`` -- the caller
    passes ``src_pack_id``, since at this point in preflight every surviving
    record's metadata ``pack_id`` is still absent-or-source (anything else
    was already dropped as ``vector_mistagged`` upstream of this call).
    ``allow_uris`` mirrors what THIS backend's own ``import_vectors`` will
    actually pass at step 17 (chroma: True; everything else: False) -- see
    the caller.

    The four exceptions caught below are exactly the ones a single record's
    OWN shape can trigger in the real validator: a shape violation is
    reported as ``ValueError``; ``sorted(unknown)`` over mixed-type keys
    raises ``TypeError``; ``len(embedding)`` over a huge ``Sequence`` (e.g.
    ``range(sys.maxsize + 1)``) can raise ``OverflowError``; formatting a
    deeply-nested value into an error message can raise ``RecursionError``.
    All four mean "this record's data is malformed" -- Tier 1.

    Anything ELSE (``MemoryError``, a ``RuntimeError`` from a validator
    regression, ...) is NOT a data defect -- it is the environment or the
    validator itself breaking -- so it is not folded into a per-record Tier
    1 skip. It escalates to a pre-reservation whole-fork rejection instead
    (raised as ``_RejectedError``, caught by ``fork_pack``): the
    completeness floor exists to absorb systematic original-data loss, not
    to quietly swallow a sporadic internal failure one record at a time.

    TWO checks the real validator also performs are deliberately not run
    per-record here, because neither is decidable from a single record:
    duplicate ``id`` WITHIN the batch, and dimensional uniformity ACROSS the
    batch. These are handled by a SEPARATE, explicit 2-pass step (design
    §5-1-6b) that runs immediately after this function's caller filters
    every candidate record through it: pass 1 walks the already-filtered
    batch in ``export_pack_vectors`` order and gives each id AT MOST ONE
    slot, held by the first record that passes both batch checks -- a
    record dropped by pass 1 does NOT consume its id, so a later record
    with the same id can still take the slot (contract V-KF, #221). The
    reference dimension is the first record's (V-KF-0), and any record
    disagreeing with it is dropped. Pass 2 re-runs the real validator over
    the survivors to confirm the decomposition actually worked. Both pass-1
    drops are Tier 1, counted under ``skipped.vector_batch_invalid`` -- NOT
    deferred to ``import_vectors`` at step 17 the way they used to be, which
    is what let a single duplicate/mismatched record raise inside the real
    batch import and get misclassified Tier 2 by the generic
    ``except Exception`` there, demoting an otherwise-successful,
    already-reserved fork to ``partial`` over an original-data defect that
    was never our own write failing.
    """
    try:
        validate_import_records([record], pack_id=pack_id, allow_uris=allow_uris)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        # Narrow catch of four already-reviewed, per-record-data-shape
        # exception types (see docstring above) -- str(exc) here is the
        # SAME shape as pack.py's other curated-exception-type sites: kept
        # unchanged per design's principle that a narrow catch of a
        # specific, already-reviewed exception type may keep its own
        # message.
        return str(exc)
    except Exception as exc:
        # #168: unlike the narrow catch above, this is a broad
        # `except Exception` -- it means the validator or the environment
        # itself is breaking, not a per-record data defect (see docstring).
        # repr(exc) here would put whatever that failure attaches to its
        # message into the _reject() response the caller receives
        # directly. Full detail goes to the operator log; the caller gets
        # only the type name.
        logger.error(
            "pack_fork: vector record validation raised unexpectedly for "
            "pack_id=%s: %s", pack_id, exc, exc_info=True,
        )
        raise _reject(
            f"internal error: vector record validation raised "
            f"({type(exc).__name__})"
        ) from exc
    return None
