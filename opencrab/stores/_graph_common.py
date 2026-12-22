"""
Shared pack-filter predicates + JSONB coercion + identifier validation for the
graph and doc stores.

VERBATIM-IDENTICAL SOURCES (diffed byte-for-byte before extraction — no
inter-copy differences found, no parameterisation needed):
    - ``_node_pack_id`` / ``_node_passes`` / ``_edge_passes``:
      opencrab/stores/local_graph_store.py (~30-75) and
      opencrab/stores/pg_graph_store.py (~74-107).
    - ``_as_dict``: opencrab/stores/pg_graph_store.py (~110) and
      opencrab/stores/pg_doc_store.py (~79).
    - ``IDENT_RE``: the identical ``^[A-Za-z_][A-Za-z0-9_]*$`` pattern
      previously duplicated as pg_graph_store._SCHEMA_IDENT_RE,
      pg_doc_store._SCHEMA_IDENT_RE, pg_vector_store._IDENT_RE, and
      sqlite_vec_store._IDENT_RE.

C3 UPDATE: opencrab/stores/kuzu_graph_store.py originally re-implemented the
    pack-filter 3-rule policy INLINE in ``find_neighbors()`` /
    ``_find_neighbors_1hop()``, on the assumption that its Cypher result rows
    didn't carry a standalone node/edge properties dict shaped for these
    helpers. Verification found ``_parse()`` (opencrab/stores/_json.py)
    already returns a plain dict for both, so no restructuring was needed —
    the module now imports and calls ``_node_passes``/``_edge_passes``
    directly. This also fixed two real divergences the inline copy had from
    the policy below: it compared a node's raw ``pack_id`` (no ``str()``
    cast, so a numeric pack_id failed a string ``pack_ids`` filter) and
    treated a falsy pack_id (e.g. ``""``) as a real foreign pack_id (always
    excluded) instead of "no pack_id" (governed by ``include_unpackaged``).
    See tests/test_store_seams_misc.py::TestKuzuPackFilterEquivalence.
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from opencrab.common.graph_identity import (
    GraphPropertyValidationError,
    parse_properties_object,
)

logger = logging.getLogger(__name__)

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Node-property fields ``HybridQuery.keyword_search()``
# (opencrab/ontology/query.py) matches a keyword against on the Local/PG/Kuzu
# path. Shared by every graph-store backend's ``search_nodes()``
# (_sql_graph_base.py, kuzu_graph_store.py) so those two implementations'
# field lists can't drift apart (issue #86). Documented (not declared as an
# actual member -- see that Protocol's docstring for why) in the GAP TABLE
# of ``search_nodes``'s Protocol, _graph_protocol.py. query.py's own Neo4j
# Cypher CONTAINS branch does NOT import this constant -- it still hardcodes
# a 3-field subset (name/description/text, missing title/label/summary),
# a pre-existing Local/Kuzu-vs-Neo4j field-list mismatch tracked separately
# as issue #129, out of this issue's scope.
#
# ALSO THE WHITELIST for ``search_nodes(..., fields=...)`` (issue #86 bot
# finding): the SQL backend interpolates each field name directly into a
# JSON-path expression (``_dialect.json_get``), so an unvalidated
# caller-supplied field is a SQL injection vector -- see
# ``_validate_search_fields`` below, which every ``search_nodes()``
# implementation calls before using ``fields`` for anything.
KEYWORD_SEARCH_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "text",
    "title",
    "label",
    "summary",
)

_KEYWORD_SEARCH_FIELDS_SET = frozenset(KEYWORD_SEARCH_FIELDS)


def _validate_search_fields(fields: tuple[str, ...]) -> None:
    """Reject any ``search_nodes(..., fields=...)`` value not in
    ``KEYWORD_SEARCH_FIELDS`` (issue #86 bot finding, P2/injection):
    ``_sql_graph_base.py``'s ``search_nodes`` interpolates each field name
    straight into a JSON path via ``self._dialect.json_get`` with no
    escaping, so a crafted field like ``"x')) LIKE '%' OR 1=1) --"``
    rewrites the WHERE clause and comments out ``LIMIT``, returning every
    row regardless of the caller's requested limit -- the exact asymmetry
    flagged: ``keyword`` was already a bound parameter (safe), ``fields``
    was raw string interpolation (not).

    Called by both SQL and Kuzu ``search_nodes()`` even though Kuzu's own
    use of ``fields`` (a plain ``dict.get(f)`` lookup, never interpolated
    into Cypher text) has no injection surface of its own -- this keeps a
    bad ``fields`` argument failing the SAME way (a loud ``ValueError``) on
    every backend instead of "SQL error/wrong rows" on one and
    "silently ignored" on another. REJECTS rather than silently dropping
    unknown fields: dropping would change a caller's result set with no
    signal about why, which is worse than a loud, immediate failure.

    The only current caller (``HybridQuery.keyword_search``) never
    overrides the default ``KEYWORD_SEARCH_FIELDS``, so this validation is
    a no-op on that path today -- it exists to keep a future caller from
    reopening the hole, not to fix an exploited path.
    """
    invalid = [f for f in fields if f not in _KEYWORD_SEARCH_FIELDS_SET]
    if invalid:
        raise ValueError(
            f"search_nodes: fields must be a subset of KEYWORD_SEARCH_FIELDS "
            f"{KEYWORD_SEARCH_FIELDS}; got unsupported field(s) {invalid!r}"
        )


def _node_pack_id(props: dict[str, Any]) -> str | None:
    """Top-level lookup mirroring the unified provenance helper.

    Imported lazily to avoid an import cycle (pack_provenance imports nothing
    from opencrab.stores, but keep this file dependency-light).
    """
    pid = props.get("pack_id") if isinstance(props, dict) else None
    if pid:
        return str(pid)
    return None


def pack_tag_value(pack_id: str) -> int | float | None:
    """The stored value other than text that a read shows as ``pack_id``.

    ``_node_pack_id`` returns ``str(value)``, so the number ``5`` reads as the
    pack ``"5"``, and ``true`` reads as ``"True"``. The number ``0`` reads as
    no pack. An existence check must find the same tags (#776).

    A store must compare the value with its type. The text tag ``"1.1"`` is a
    different pack from ``"1.10"``. Numbers compare by value, so ``5`` also
    finds ``5.0``. The check then answers "in use" for a free id, which is the
    safe direction, and only for a tag that is not text.
    """
    if pack_id == "True":
        return True
    try:
        number: int | float = int(pack_id)
        if number.bit_length() <= 63:  # no store has a wider integer type
            return number or None
    except ValueError:
        pass
    try:
        number = float(pack_id)
    except ValueError:
        return None
    return number if number and math.isfinite(number) else None


def pack_tag_where(dialect: Any, col: str, pack_id: str, *, safe: bool = False) -> tuple[str, dict[str, Any]]:
    """WHERE fragment and binds for "the ``pack_id`` tag in ``col`` reads as
    ``pack_id``" (#776, #920). The graph and the document stores share it.

    The text comparison uses the bare extraction, so the pack index of the
    table serves it. Malformed JSON then raises. ``safe`` skips such a row and
    does not use the index (see ``SqlDialect.json_get_safe``).
    """
    raw = (dialect.json_get_safe if safe else dialect.json_get)(col, "pack_id")
    as_text = dialect.json_truthy_text(col, "pack_id")
    params: dict[str, Any] = {"pack_tag": pack_id}
    match = f"{raw} = :pack_tag"
    value = pack_tag_value(pack_id)
    if value is not None and dialect.name == "postgres":
        # ``->>`` gives text and drops the type, so the value needs a jsonb comparison.
        match += f" OR {col}->'pack_id' = CAST(:pack_tag_value AS jsonb)"
        params["pack_tag_value"] = json.dumps(value)
    elif value is not None:
        match += f" OR {raw} = :pack_tag_value"
        params["pack_tag_value"] = value
    if dialect.name != "postgres" and (isinstance(value, float) or pack_id in ("Inf", "-Inf")):
        # SQLite writes a number with 15 digits, and a number too large for a double as
        # ``Inf``. So a search reads such a stored number under another text than its value
        # gives. No index serves this part.
        match += f" OR {as_text} = :pack_tag"
    return f"({match}) AND {as_text} IS NOT NULL", params


def _node_passes(
    props: dict[str, Any],
    pack_set: set[str] | None,
    include_unpackaged: bool,
) -> bool:
    """``pack_set`` empty-vs-absent (issue #147 §3.4(a)): ``None`` and an
    empty ``set()``/``frozenset()`` used to be treated identically ("no
    filter", both returned True unconditionally) -- that collapse is
    exactly the read-path authorization gap issue #147 closes. The two
    values now mean opposite things:
      - ``pack_set is None``: no filter at all. Reserved for the small set
        of PRE-AUTHORIZATION callers this module still has (e.g.
        ``rebac.py``'s policy traversal, #143-frozen) -- an authorized
        read-path caller always passes a concrete (possibly empty)
        collection, so ``None`` is never reachable from an authorized
        caller.
      - ``pack_set`` is an empty collection: a principal who cannot read
        ANY pack. Must return False for every node, not True -- the old
        ``if not pack_set: return True`` fail-open behaviour is exactly
        what let a brand-new user with zero readable packs see the entire
        graph.
    """
    if pack_set is None:
        return True
    if not pack_set:
        return False
    pid = _node_pack_id(props)
    if pid is None:
        return include_unpackaged
    return pid in pack_set


def _edge_passes(
    edge_props: dict[str, Any],
    src_passes: bool,
    dst_passes: bool,
    pack_set: set[str] | None,
) -> bool:
    """Apply the agreed edge filter rules.

    Rules (see plan §4):
      1. edge.pack_id in pack_set        -> pass (endpoints still must pass)
      2. edge.pack_id not in pack_set    -> always exclude
      3. edge has no pack_id             -> only pass when both endpoints pass

    ``pack_set`` empty-vs-absent: see ``_node_passes``'s docstring -- the
    same ``None`` (no filter) vs empty-collection (nothing passes)
    distinction applies here (issue #147 §3.4(a)).
    """
    if pack_set is None:
        return True
    if not pack_set:
        return False
    edge_pid = _node_pack_id(edge_props) if isinstance(edge_props, dict) else None
    if edge_pid is not None:
        if edge_pid not in pack_set:
            return False
        return src_passes and dst_passes
    return src_passes and dst_passes


def _space_passes(props: dict[str, Any], space_set: set[str] | None) -> bool:
    """Strict space-membership check (issue #52).

    Unlike the pack filter, there is no "include unspaced" escape hatch here
    — this mirrors the BM25 (``bm25.py``'s ``doc.get("space") not in
    spaces``) and vector (``sqlite_vec_store.py``) legs, which both treat a
    missing/foreign space as a hard exclude. ``props["space"]`` is expected
    to already be folded in via ``_merge_space`` for the SQL/Kuzu backends
    (native on Neo4jStore).
    """
    if not space_set:
        return True
    return props.get("space") in space_set


def _as_dict(value: Any) -> dict[str, Any]:
    """psycopg2 auto-decodes JSONB into dict/list; tolerate str/None too.

    Kept byte-for-byte as-is (#402): this lenient, corruption-swallowing
    decode is still correct for the handful of call sites that deliberately
    never distinguish "empty" from "malformed" (cluster D, see
    ``_target_graph_matches_plan``). Every call site that feeds a pack-
    authorization or identity decision must use ``decode_properties`` below
    instead, never this function.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def decode_properties(value: Any) -> tuple[dict[str, Any], bool]:
    """Decode a stored graph node/edge ``properties`` column as ``(props,
    corrupted)`` (#402).

    Unlike ``_as_dict``, a malformed value is never silently collapsed to an
    indistinguishable ``{}`` -- ``corrupted`` is ``True`` whenever the stored
    value is not a valid JSON object (malformed JSON, a JSON array/scalar,
    duplicate object keys, NaN/Infinity, or an empty string), and callers
    that feed pack-ownership or identity decisions must treat that case as
    fail-closed (raise, or exclude the row) rather than as "no properties".

    ``None`` is not corruption -- it decodes to ``({}, False)`` (matches the
    existing ``tests/test_graph_common.py`` fixed expectations for the
    pre-existing ``_as_dict(None) == {}`` case).

    This branch stays defensive. The ``properties``/``metadata`` columns use
    ``NOT NULL DEFAULT '{}'`` on SQLite and PG (#402 rev.6 audit). That rule
    excludes a stored SQL ``NULL`` value on both backends. On PG, that rule
    does not exclude a JSONB scalar ``null`` in the column. The driver can
    decode that value to Python ``None`` before this function runs.

    This function treats that value as empty properties, not as corrupted.
    Issue #416, not this issue, decides whether this function should mark
    that value as corrupted.

    A ``dict`` value is returned as-is
    (identity preserved, no defensive copy) with ``corrupted=False``.
    Anything else is validated through ``parse_properties_object`` -- no new
    parsing logic, reusing the parser already used at write time.
    디코더나 후속 검증이 재귀 한도를 넘으면 기존 손상 반환을 사용한다.
    """
    if value is None:
        # properties/metadata 컬럼은 SQLite와 PG 양쪽 다 NOT NULL DEFAULT '{}'다
        # (#402 rev.6 실측). 이 제약은 저장된 SQL NULL만 배제한다. PG에서는 JSONB
        # null 스칼라를 드라이버가 Python None으로 바꿔 이 분기까지 넘길 수 있다.
        # 이 함수는 그 값을 빈 속성으로 처리하고 손상으로 표시하지 않는다.
        # 그 처리를 바꿀지는 #416의 범위다. 여기서는 다루지 않는다. 방어적
        # 분기로 유지한다.
        return {}, False
    if isinstance(value, dict):
        return value, False
    try:
        return parse_properties_object(value), False
    except (GraphPropertyValidationError, RecursionError):
        return {}, True


def _valid_space(value: Any) -> str | None:
    """The only value shape ``_space_passes`` (below) actually treats as a
    usable space identifier: a non-empty ``str`` (it does ``props.get(
    "space") in space_set``, a set of caller-supplied strings -- anything
    else, e.g. an int/dict/list/bool, can never be in that set regardless of
    its value). Used by both ``_normalize_space`` and ``_merge_space`` so a
    value the WRITE side considers "real" is exactly the same one the READ
    side does -- issue #118 codex review [3]: before this, both used bare
    Python truthiness on ``props.get("space")`` directly, which agreed on
    falsy-vs-truthy but not on TYPE (a truthy non-string, e.g. ``{"a": 1}``
    or ``5``, would have been treated as "a real space" by one code path's
    truthiness check while never matching anything at the actual filtering
    layer) -- and it keeps ``_normalize_space`` from ever writing a
    non-string value into the ``space_id`` TEXT column, which risked a PG
    bind-type error even where SQLite would have silently tolerated it.
    """
    return value if isinstance(value, str) and value else None


def _normalize_space(props: dict[str, Any], space_id: str | None) -> tuple[dict[str, Any], str | None]:
    """Reconcile a node's two space representations BEFORE a write lands
    (issue #118), so ``space_id`` (the column SQL/Cypher predicates filter
    on) and ``props["space"]`` can never diverge for any node written
    through ``upsert_node``/``upsert_nodes_batch`` again. Shared by
    ``_sql_graph_base.py`` (SQLite + PG), ``kuzu_graph_store.py``, and
    ``neo4j_store.py`` -- issue #118 codex review [2]: before this, Neo4j's
    own inline ``if space_id: props["space"] = space_id`` (explicit argument
    wins) and this function's precedence (JSON wins, matching ``_merge_space``
    below) picked DIFFERENT winners for the same conflicting input, so the
    same ``upsert_node(..., properties={"space": "B"}, space_id="A")`` call
    landed as space "B" on SQL/Kuzu but space "A" on Neo4j -- a cross-backend
    inconsistency worse than the single-store divergence this function
    exists to close. All three backends now call this one function, so they
    cannot drift again.

    PRECEDENCE: the explicit ``space_id`` ARGUMENT wins when it is a valid,
    truthy string -- not ``props["space"]``. This is the reverse of
    ``_merge_space``'s read-time fallback (still JSON-wins, see below) and
    is a deliberate choice, not an oversight: an explicit ``space=`` the
    caller passed to ``upsert_node`` is the least-surprising authority --
    silently letting an incidental key in an arbitrary ``properties`` dict
    override it is not. It is also what Neo4j already did (the actual
    precedent named in the issue), so this makes SQL/Kuzu match Neo4j
    instead of the other way around. Re-measured live 2026-08-06 (see PR
    description) across every combination the two values can disagree on
    (not just "both present and different" -- also JSON-truthy/column-NULL,
    the case codex review [1] pointed out the first measurement missed): 0
    of 252,604 graph_nodes actually diverge either way, so flipping the
    precedence does not touch any existing data.
    tests/test_graph_protocol_contract.py::TestExportCarriesSpace's
    ``test_explicit_props_space_is_not_overwritten_by_column`` pinned the
    OLD precedence and was renamed/flipped to
    ``test_explicit_space_id_argument_overwrites_props_space`` alongside
    this change (same file's ``TestSingleNodeReadsCarrySpace`` had a second,
    ``get_node``-level copy of the same old pin, flipped too).

    WARNING, NOT SILENT DISCARD (codex review [2]): when both sides are
    valid, truthy, and DIFFERENT, the losing value is not just dropped --
    it's logged, since a caller passing conflicting values for the same
    node is itself a sign of a bug somewhere upstream worth surfacing.

    Returns ``(props, space_id)`` -- ``props`` is the input dict unchanged
    (same object) unless a value needs folding in (matching ``_merge_space``'s
    own mutation contract); ``space_id`` is the effective value to persist,
    ALWAYS either ``None`` or a non-empty ``str`` (never a passthrough of a
    caller's invalid, e.g. non-string, argument -- see ``_valid_space``).

    SCOPE: this closes the divergence for every write going through
    ``upsert_node``/``upsert_nodes_batch``/Neo4jStore's own ``upsert_node``
    from here on. It does NOT retroactively fix rows already divergent
    before this shipped (measured 0 live, so nothing to backfill), and it
    does NOT cover writers that bypass these methods entirely -- two
    scripts (``scripts/build_nemotron_personas_korea_pack.py``,
    ``scripts/migrate_sqlite_to_pg.py``) INSERT into ``graph_nodes``
    directly (codex review [4]/[7]); left as-is per that review (a
    follow-up, not this fix's scope), noted here so this docstring does not
    overstate the invariant's reach.
    # ponytail: SQL/Cypher predicates (find_neighbors, export_nodes,
    # count_exported_nodes, _scan_space_matching) still filter on the raw
    # space_id column, not an effective-space expression -- a row written
    # out-of-band (the two scripts above, a direct DB edit, a restored
    # backup) could still be divergent and still starve a LIMIT-bound query
    # the way issue #118 describes. Upgrade path if that ever measures
    # nonzero again: either re-run the backfill query above, or push
    # COALESCE(NULLIF(json_extract(properties,'$.space'),''), space_id) into
    # the predicate (measured cost on this store's live 250k-row table: an
    # indexed `space_id = ?` SEARCH at ~2.5ms became a full `SCAN` at
    # ~439ms -- 173x -- so pair it with a second index on the JSON
    # expression, not a bare COALESCE wrap, if it's ever needed).
    """
    sid = _valid_space(space_id)
    pspace = _valid_space(props.get("space"))
    if sid and pspace and sid != pspace:
        logger.warning(
            "upsert_node: space_id=%r and properties['space']=%r disagree for "
            "node_id=%r; space_id (the explicit argument) wins.",
            sid, pspace, props.get("id"),
        )
    if sid:
        if pspace == sid:
            return props, sid
        return {**props, "space": sid}, sid
    if pspace:
        return props, pspace
    return props, None


def _merge_space(props: dict[str, Any], space_id: Any) -> dict[str, Any]:
    """Fold the graph store's ``space_id`` column into a node's properties.

    All supported graph upserts call ``prepare_node()``, which calls
    ``normalize_space()`` before persistence. A valid explicit ``space_id``
    sets ``props["space"]``. When the argument is absent, a valid property
    space stays in ``props``. This function is a read-time fallback for legacy
    rows and rows that bypass these upserts. It does not repair stored rows.

    Consumers read the space from props (e.g. ``_resolve_space`` in
    opencrab/pack/neo4j_export.py, which the protocol's export docstring names
    as the shape's consumer), so on the SQL/Kuzu backends they silently saw
    nothing: measured 2026-07-29 on a live store, 206,817 of 248,304 nodes
    (83.3%) had no ``space`` key, which dropped 88% of the candidates in the
    BM25 space filter (``ontology/query.py``), emptied the space field in
    ``ontology_list_nodes`` and pack export, and made the graph API fall back to
    "concept".

    Restoring it at read time is exact: on that same store the column was
    non-NULL for all 248,304 rows and never disagreed with ``props["space"]``
    where both were present.

    Precedence: a **truthy, string** ``props["space"]`` wins, so an explicit
    caller-supplied value survives. A falsy one (``""``/``None``) OR a
    non-string one (e.g. an int/dict a caller wrote directly, bypassing
    ``upsert_node``) is treated as absent and the column fills it -- an
    empty or wrong-shaped space is not a meaningful value, and leaving it
    would keep exactly the breakage this exists to fix. (issue #118 codex
    review [3]: this used to be a bare ``props.get("space")`` truthiness
    check, which agreed with ``_normalize_space``'s on falsy-vs-truthy but
    not on type -- ``_valid_space`` is now the single shared definition of
    "a real space value" both functions use, so a write-time and read-time
    judgement of the same row can no longer disagree just because one
    checked the type and the other didn't.)

    NOTE this is the OPPOSITE precedence from ``_normalize_space`` (which
    makes the ``space_id`` argument win) -- deliberate, not a leftover: this
    function's job is to be a read-time SAFETY NET for rows this fix cannot
    retroactively touch (written before it shipped, or by a script that
    bypasses ``upsert_node`` -- see ``_normalize_space``'s docstring
    "SCOPE"), so it keeps favoring whatever a human is most likely to have
    intentionally put in the JSON by hand. For every row written through
    ``upsert_node``/``upsert_nodes_batch`` after this fix, ``space_id`` and
    ``props["space"]`` are identical by construction, so this function's
    choice of winner never actually matters for them either way.

    Returns the input dict unchanged (same object) when there is nothing to
    fold; otherwise a new dict. The input is never mutated, so callers sharing a
    props dict cannot be polluted through this.
    """
    if not space_id or _valid_space(props.get("space")):
        return props
    return {**props, "space": space_id}


# ---------------------------------------------------------------------------
# Label shape (design §18-3, issue #201)
# ---------------------------------------------------------------------------

#: The marker label ``Neo4jStore.upsert_node``'s ``MERGE`` stamps on EVERY node
#: alongside its domain type -- see the ``MERGE (n:OpenCrabNode:{node_type} ...)``
#: literal there. It is a storage-layer artefact, never a node's domain type, so
#: any consumer that wants the type must filter it out (``domain_labels`` below).
#: Named here rather than in ``neo4j_store`` because the CONSUMERS live outside
#: that module and this file is already the backend-shared shape helper's home.
GRAPH_BASE_LABEL = "OpenCrabNode"


def domain_labels(labels: Any) -> list[str]:
    """The domain type labels in *labels*, i.e. everything except
    :data:`GRAPH_BASE_LABEL`, in the input's own order.

    Exists because ``export_nodes_scoped``'s ``labels`` is NOT uniform across
    backends: the SQL and Kuzu stores return a single-element ``[node_type]``,
    while Neo4j returns ``labels(n)`` -- the marker plus the domain type, in an
    order Cypher does not declare. So neither ``labels[0]`` nor ``labels[-1]``
    is a correct way to read a node's type, and a consumer that needs the type
    must ask this function instead.

    Filters the marker ONLY. A label that is not a known node type is still a
    domain label here (callers decide what to do with an unrecognised type);
    dropping it would silently turn a two-label node into a one-label node and
    hide exactly the ambiguity callers need to see.

    Returns a new list; the input is never mutated. A ``None``/empty input
    yields ``[]``.
    """
    return [label for label in (labels or []) if label != GRAPH_BASE_LABEL]
