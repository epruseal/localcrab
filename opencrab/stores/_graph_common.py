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

"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from opencrab.common.graph_identity import (
    GraphPropertyValidationError,
    parse_properties_object,
)

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Node-property fields ``HybridQuery.keyword_search()``
# (opencrab/ontology/query.py) matches a keyword against, through the graph
# store's ``search_nodes()`` (_sql_graph_base.py).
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

    REJECTS rather than silently dropping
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
        of PRE-AUTHORIZATION callers this module still has (e.g. the
        benchmarks) -- an authorized read-path caller always passes a concrete (possibly empty)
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
    to already be folded in via ``_merge_space``.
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
    its value). A truthy non-string, e.g. ``{"a": 1}`` or ``5``, is thus no
    space (issue #118).
    """
    return value if isinstance(value, str) and value else None


def _merge_space(props: dict[str, Any], space_id: Any) -> dict[str, Any]:
    """Fold the graph store's ``space_id`` column into a node's properties.

    All supported graph upserts call ``prepare_node()``, which calls
    ``normalize_space()`` before persistence. A valid explicit ``space_id``
    sets a missing ``props["space"]`` and refuses a different one. When the argument is absent, a valid property
    space stays in ``props``. This function is a read-time fallback for legacy
    rows and rows that bypass these upserts. It does not repair stored rows.

    Consumers read the space from props (e.g. ``_resolve_space`` in
    opencrab/pack/neo4j_export.py, which the protocol's export docstring names
    as the shape's consumer), so they silently saw
    nothing: measured 2026-07-29 on a live store, most nodes
    had no ``space`` key, which dropped most of the candidates in the
    BM25 space filter (``ontology/query.py``), emptied the space field in
    ``ontology_list_nodes`` and pack export, and made the graph API fall back to
    "concept".

    Restoring it at read time is exact: on that same store the column was
    non-NULL for every row and never disagreed with ``props["space"]``
    where both were present.

    Precedence: a **truthy, string** ``props["space"]`` wins, so an explicit
    caller-supplied value survives. A falsy one (``""``/``None``) OR a
    non-string one (e.g. an int/dict a caller wrote directly, bypassing
    ``upsert_node``) is treated as absent and the column fills it -- an
    empty or wrong-shaped space is not a meaningful value, and leaving it
    would keep exactly the breakage this exists to fix.

    A write refuses a ``props["space"]`` that differs from ``space_id``
    (#1169), so the precedence matters only for old rows and for rows that a
    script wrote without the graph upserts.

    Returns the input dict unchanged (same object) when there is nothing to
    fold; otherwise a new dict. The input is never mutated, so callers sharing a
    props dict cannot be polluted through this.
    """
    if not space_id or _valid_space(props.get("space")):
        return props
    return {**props, "space": space_id}
